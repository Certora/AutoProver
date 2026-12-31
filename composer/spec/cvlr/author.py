"""The CVLR authoring loop: one batch of properties in, one harness module out.

``docs/cvlr-backend-plan.md`` §7.5. Structurally this is the foundry author with a different checker
and a different language, and that is deliberate — the loop is not a hand-written retry sequence but
a compiled agent graph whose *gate* is a digest stamp
(:mod:`composer.authoring.state`). "Author → compile → build → prover → analyze → revise" is what the
agent does with the tools, not what this module's control flow does; what this module guarantees is
that ``result`` is refused until the prover has accepted the draft **as it now stands** and the judge
has too. An edit after a green run silently invalidates that run, because the digest stops matching.

Four things are CVLR's own:

* **Two checker tiers** (:mod:`composer.spec.cvlr.verify`). ``cargo_check`` is free and ungated;
  ``verify_rules`` is minutes and money and is the stamp. A prover run builds first and returns the
  compiler's message without submitting when the build fails, so there is one gate for the two facts.
* **The mapping's ground truth is the build's rule list.** ``#[rule]`` writes each name into
  the ``.cvlr_rules`` section, and ``verify_rules`` stores that list with the verdicts. Publish
  checks the mapping against it: no property claiming a rule the build did not list, no listed
  rule left untied to a property. A draft that has not been listed is refused. Under budget
  pressure the author's mapping is stored as given.
* **A failing rule may be the finding.** ``expect_rule_failure`` records that claim; the gate then
  stops treating the violation as unfinished work. Without it the incentive is to weaken the rule
  until the bug disappears.
* **CVLR facts come from ``cvlr_research``.** The hallucination this backend is most exposed to is
  an invented macro, and the researcher answers from a reference generated from the releases this
  build resolves.
"""

import asyncio
import dataclasses
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Literal, Sequence, TypedDict, override, cast

from langchain_core.tools import BaseTool
import logging

from langgraph.graph.state import CompiledStateGraph

from pydantic import Field

from graphcore.graph import CacheMarker, RawPromptInput, SummaryConfig, tool_state_update
from graphcore.tools.schemas import (
    Command,
    WithAsyncDependencies,
    WithImplementation,
    WithInjectedId,
    WithInjectedState,
)

from composer.authoring.buffer import apply_spec_update, get_spec_tool
from composer.authoring.judge import (
    ContextualFeedbackThunk,
    JudgeInput,
    RebuttalBase,
    build_feedback_judge_generic,
)
from composer.authoring.state import (
    SkippedProperty,
)
from composer.authoring.tools import FocusPolicy, gated_give_up_tool, give_up_tool, skip_tools
from composer.diagnostics.budget import (
    BudgetExceeded,
    ConstraintType,
    budget_monitor,
    budget_pressure,
    constraint_sort_to_noun,
    raise_budget_exceeded,
)
from composer.llm.types import CacheLevel
from composer.spec.context import CacheKey, CvlrGeneration, CvlrJudge, WorkflowContext
from composer.spec.cvlr.anchor_surface import read_surface
from composer.spec.cvlr.conf import tunable_conf
from composer.spec.cvlr.deliverable import stale_edits
from composer.spec.cvlr.editor import EditingJudgeHost, ProgramEditing, editor_tools
from composer.spec.cvlr.example import anchor_handler_shape, worked_example
from composer.spec.cvlr.harness import GeneratedHarness
from composer.spec.cvlr.reference import ChainReference, HarnessShim
from composer.spec.cvlr.state import (
    CVLR_JUDGE_KEY,
    FEEDBACK,
    PROVER_VALIDATION_KEY,
    CvlrGenerationInput,
    CvlrGenerationState,
    HarnessAssumptions,
    LastCvlrAttempt,
    PropertyRuleMapping,
    RuleSubject,
    accepted_run,
    attempt_in,
    check_cvlr_completion,
    feedback_stamper,
    harness_assumptions,
    run_of_this_draft,
    tuning_history,
    validate_property_rules,
    validate_rule_subjects,
)
from composer.spec.cvlr.vacuity import vacuity_analyzer
from composer.spec.cvlr.author_tools import ExpectRuleFailure, ExpectRulePassage
from composer.spec.guidance import CvlrInvariantGuidance
from composer.spec.cvlr.verify import (
    CHANGES_WHAT_IS_CHECKED,
    VERIFY_TOOL,
    VerifyDeps,
    batched_with_a_change,
    gate_tools,
)
from composer.kb.kb_context import with_cvlr_solana_context
from composer.spec.gen_types import TypedTemplate
from composer.spec.graph_builder import run_to_completion
from composer.spec.feedback import VfsJudgeInput, VfsJudgeState
from composer.spec.service_host import ServiceHost
from composer.spec.source.munge.edit_store import EditStore, StoredEdit, applied_edits
from composer.spec.source.munge.tool_names import EDIT_HISTORY_LOG
from composer.spec.source.munge.vfs_diff import diff_against_baseline
from graphcore.graph import Builder
from composer.spec.solana.model import SolanaComponentInstance
from composer.spec.system_model import component_context
from composer.spec.types import Curtailed, PropertyFormulation, PropertyTitle, RuleName
from composer.templates.loader import load_jinja_template
from composer.pipeline.ptypes import GaveUp
from composer.ui.tool_display import ToolDisplay, suppress_ack, tool_display

type BatchHarnessResult = GeneratedHarness | Curtailed[GeneratedHarness] | GaveUp


#: A prover run can take many minutes, and the author's context should still be warm on the other side
#: of one. The 5-minute default expires under every prover wait, and the whole context is then
#: re-written at the cache-write rate rather than read at the cache-read rate — 12x the price for the
#: same tokens. The counterexample analyses mark the same context, so they use the same level.
_CACHE_LEVEL = CacheLevel.LONG

#: Tools that have to run in a turn without the ones that change what they read.
FEEDBACK_TOOL = "feedback_tool"
PUBLISH_TOOL = "result"
GIVE_UP_TOOL = "give_up"


# ---------------------------------------------------------------------------
# Buffer tools
# ---------------------------------------------------------------------------


@tool_display(
    label=lambda p: f"Putting harness draft ({len(p.get('harness', ''))} chars)",
    result=suppress_ack("Put harness result", ("Accepted",)),
)
class PutHarness(WithImplementation[Command | str], WithInjectedId):
    """Put a CVLR harness module into the working buffer, replacing it entirely.

    There is no put-time compile check — call ``cargo_check`` for that; it is fast and free. Any put
    invalidates a previous ``verify_rules`` stamp, so run the prover *after* you have finished
    iterating, not before.
    """

    harness: str = Field(
        description=(
            "The full source of the harness module: one Rust file, the contents of a module inside "
            "the crate under verification. It may `use crate::...` to reach the program's own items, "
            "and `use cvlr::prelude::*;` for the specification language. Declare rules as `#[rule]` "
            "functions, or with `cvlr_rules!` when one property applies across several handlers."
        )
    )

    @override
    def run(self) -> Command | str:
        return apply_spec_update(tool_call_id=self.tool_call_id, text=self.harness)


_GET_HARNESS_DESCRIPTION = """
    Retrieve the current harness module source.
    """


def get_harness_tool(ty: type) -> BaseTool:
    """The read-back tool over the harness buffer, named ``get_harness`` for author and judge alike.

    The judge is *required* to read the draft back through this rather than review the copy in its
    prompt, which is why both get the same tool under the same name."""
    return get_spec_tool(
        ty,
        name="get_harness",
        description=_GET_HARNESS_DESCRIPTION,
        missing="No harness draft written",
        display=ToolDisplay("Reading current harness draft", None),
    )


_SKIP_DESCRIPTION = """
    Declare that you are skipping a property from the batch.

    You must give the property's title and a justification. Skipping excludes the property from the
    publish-time property→rule mapping check; use it only after a genuine attempt to formalize, and
    say what specifically blocked it.
    """

_SKIP_REASON = (
    "Justification for why this property cannot be expressed as a CVLR rule — a missing account "
    "model, a construct the prover cannot reason about, an unbounded loop, and so on"
)

_GIVE_UP_DESCRIPTION = """
    Last-resort exit when you have exhausted other mechanisms to complete the task. The batch will
    be reported as failed with your ``reason``. Prefer skipping individual properties.
    """

_FOCUS_GIVE_UP_DESCRIPTION = """
    Call this tool to stop work on this task.

    This run exists to establish the properties you were given, so stopping is gated: an
    `exhausted` stop is rejected until you have run `verify_rules` several times, and you must
    enumerate what you tried. If the toolchain itself is unusable — the crate will not build for
    reasons unrelated to your module, the prover is unreachable — stop immediately with
    sort='environment'; that is not gated.
    """


# ---------------------------------------------------------------------------
# Feedback judge
# ---------------------------------------------------------------------------


class Rebuttal(RebuttalBase):
    """A rebuttal to a specific piece of prior-round feedback, backed by evidence.

    File one when a suggestion was tried and provably does not work — the construction does not
    compile, the crate does not have the helper the judge named, the prover timed out on it. Do not
    file rebuttals for feedback you merely disagree with; address those by revising the harness.
    """

    evidence_type: Literal[
        "compilation_failure",
        "prover_output",
        "cvlr_reference",
        "manual_citation",
        "reasoned",
    ] = Field(
        description=(
            "What backs this rebuttal. Use 'compilation_failure' for rustc output from trying the "
            "suggestion, 'prover_output' for a verdict or counterexample showing what the "
            "suggestion actually does, 'cvlr_reference' when cvlr_research's answer from the CVLR "
            "API reference contradicts it (quote that answer), 'manual_citation' for a documentation citation, and "
            "'reasoned' for an argument backed by neither."
        )
    )


@dataclasses.dataclass(frozen=True)
class JudgeContext:
    """What one review is conditional on beyond the draft: the assumptions to brief, and the unit's
    edited program for the judge's source tools to read."""

    assumptions: HarnessAssumptions
    vfs: dict[str, str]
    version_history: list[str]
    #: Rules the build of this draft listed, sorted. The prover gate has accepted all of them.
    listed_rules: tuple[str, ...]


@dataclasses.dataclass
class FeedbackDependencies:
    thunk: ContextualFeedbackThunk[Rebuttal, JudgeContext]
    #: Where the applied edits' accounts are, and the project their diff is taken against: the judge
    #: is shown the change itself as well as the editor's account of it.
    editing: ProgramEditing
    project: Path


@tool_display("Getting feedback", "Feedback")
class FeedbackTool(
    WithInjectedId,
    WithInjectedState[CvlrGenerationState],
    WithAsyncDependencies[Command | str, FeedbackDependencies],
):
    """Get feedback on your harness and any skip declarations.

    The judge evaluates whether the rules meaningfully demonstrate the batch's properties, whether
    every property is accounted for, and whether the skip justifications hold. It reads your draft
    back itself rather than trusting a copy.

    Run it on a draft ``verify_rules`` has stamped: the judge weighs what that run showed.

    If a prior-round suggestion was tried and provably does not work, put it in ``rebuttals`` with
    concrete evidence. An empty list is the expected default.
    """

    rebuttals: list[Rebuttal] = Field(
        default_factory=list,
        description="Optional rebuttals to specific pieces of prior-round feedback.",
    )

    @override
    async def run(self) -> Command | str:
        if (
            refusal := batched_with_a_change(
                self.state, FEEDBACK_TOOL, CHANGES_WHAT_IS_CHECKED | {VERIFY_TOOL}
            )
        ) is not None:
            return refusal
        draft = self.state["curr_spec"]
        if draft is None:
            return "No harness written yet — put a draft first."
        if budget_pressure():
            return (
                "Good? False\nFeedback The feedback judge was not run due to budget constraints. "
                "See the system alert: feedback approval is no longer required for this task."
            )
        if (run := accepted_run(self.state)) is None:
            return (
                "The judge was not run: `verify_rules` has not stamped this draft as it stands. "
                "The judge weighs what the prover run showed, so run `verify_rules` first."
            )
        skipped = self.state["skipped"]
        with self.tool_deps() as deps:
            history = self.state["version_history"]
            vfs = self.state["vfs"]
            assumptions = harness_assumptions(
                self.state,
                edits=tuple(await applied_edits(deps.editing.store, history)),
                diff=await asyncio.to_thread(diff_against_baseline, vfs, deps.project),
            )
            verdict = await deps.thunk(
                JudgeContext(
                    assumptions=assumptions,
                    vfs=vfs,
                    version_history=list(history),
                    listed_rules=run.rules,
                ),
                draft,
                skipped,
                self.rebuttals,
                self.tool_call_id,
            )
            message = f"Good? {verdict.good}\nFeedback {verdict.feedback}"
            if not verdict.good:
                return message
        stamp = feedback_stamper(self.state, tuning_history(self.state))
        return tool_state_update(self.tool_call_id, message, validations=stamp)


@component_context
class _CvlrJudgeParams(TypedDict):
    """Render variables for the judge's initial prompt.

    ``sort`` is fixed: this backend only ever verifies an existing program, and naming it keeps the
    template renderable under ``COMPOSER_STRICT_TEMPLATES``, which is what the template fuzzer runs
    it as. ``context`` names the concrete unit type so the fuzzer can draw one coherent with the
    sort — the ``FeatureUnit`` protocol is not something it can construct."""

    properties: list[PropertyFormulation]
    context: SolanaComponentInstance | None
    sort: Literal["existing"]
    program: str


class CvlrVersionParams(TypedDict):
    """What both system prompts state about which CVLR this build resolves.

    The versions belong in the *system* prompt rather than only in the task: which release the run
    is on is a standing fact about the session, and an agent that reads it once per turn is less
    likely to reach for a helper from a different line. It is also what ties an answer from
    ``cvlr_research`` to a release: the corpus describes exactly the line §2's pin names, and the
    prompt is where that is said out loud."""

    cvlr_versions: str
    #: :attr:`~composer.spec.cvlr.reference.ChainReference.caveats` of the run's generation.
    caveats: list[str]


class CvlrAuthorSystemParams(CvlrVersionParams):
    """What the author's system prompt needs beyond the resolved versions.

    ``anchor_shape`` is how a rule reaches an Anchor handler, rendered on the worked example for
    *this* program (:func:`~composer.spec.cvlr.example.anchor_handler_shape`), or on the stand-in
    program when the run has no analyzed component. ``None`` exactly when ``shim`` is set: a
    framework's own section replaces it.

    ``conf`` is the prover configuration this unit's submissions run under, shown rather than
    described. The prompt used to paraphrase three of its settings in hand-written prose, which was
    both incomplete — nothing said what the loop bound *is*, while the same section asked the author
    to report when the bound was too low — and free to drift from the dict it described.
    """

    module: str
    anchor_shape: str | None
    conf: dict
    #: The run's harness module for a framework no CVLR chain crate covers
    #: (:attr:`~composer.spec.cvlr.reference.ChainReference.shim`). Its section replaces the
    #: Anchor-only parts of "Reaching a handler".
    shim: HarnessShim | None


_JudgeTemplate = TypedTemplate[_CvlrJudgeParams]("cvlr_feedback_prompt.j2")
_JudgeSystemTemplate = TypedTemplate[CvlrVersionParams]("cvlr_property_judge_system_prompt.j2")
_PropertyGenSysTemplate = TypedTemplate[CvlrAuthorSystemParams](
    "cvlr_property_generation_system_prompt.j2"
)


def render_author_system(params: CvlrAuthorSystemParams) -> str:
    return _PropertyGenSysTemplate.bind(params).render_to(load_jinja_template)


def render_judge_system(params: CvlrVersionParams) -> str:
    return _JudgeSystemTemplate.bind(params).render_to(load_jinja_template)


def _rules_sentence(listed: tuple[str, ...]) -> str:
    """What the accepted run checked, and what the prover gate's stamp says about it."""
    if not listed:
        return "The build of this draft listed no rules, so nothing was submitted to the Prover."
    return (
        f"The last prover run of this draft checked these rules: {', '.join(listed)}. Each one "
        "marked as expected to fail was VIOLATED on its own assertion, and every other one VERIFIED."
    )


def with_assumptions(base: JudgeInput, ctx: JudgeContext) -> VfsJudgeInput:
    """The judge's ``input_lift``: append what the draft cannot show to what ``input_parts`` built,
    and seed the unit's edited program for the judge's source tools.

    Appended rather than prepended because the order is a claim about what the review opens on —
    the artifact first, then the caveats attached to it. The rule list is one of those caveats:
    ``input_parts`` does not see it, because the names come from the build rather than the draft.
    """
    return VfsJudgeInput(
        **{
            **base,
            "input": [
                *base["input"],
                *ctx.assumptions.briefing(),
                _rules_sentence(ctx.listed_rules),
            ],
        },
        vfs=ctx.vfs,
        version_history=ctx.version_history,
    )


def build_feedback_thunk(
    judge_ctx: WorkflowContext[CvlrJudge],
    env: ServiceHost,
    props: list[PropertyFormulation],
    component: SolanaComponentInstance | None,
    program: str,
    cvlr_versions: str,
    caveats: Sequence[str],
    editing: ProgramEditing,
) -> ContextualFeedbackThunk[Rebuttal, JudgeContext]:
    """The CVLR feedback judge.

    It gets ``cvlr_research`` through ``env.rag_tools``, and it needs it more than the author does:
    the judge's most useful and most dangerous move is "use helper X instead", and a judge that
    cannot check whether X exists in the release this build resolves sends the author after a name
    the compiler will reject.

    Contextual rather than plain because the draft is not the whole artifact under review: the
    summaries and edits the author has accumulated ride in per invocation, since they change what
    a green rule means and the judge cannot see either in the draft it reads.
    """

    def apply_prompt(
        builder: Builder[VfsJudgeState, None, VfsJudgeInput],
        _draft: str,
        _skipped: Sequence[SkippedProperty],
        _rebuttals: Sequence[Rebuttal],
    ) -> Builder[VfsJudgeState, None, VfsJudgeInput]:
        return builder.with_initial_prompt(with_cvlr_solana_context(
            _JudgeTemplate.bind(
                {
                    "properties": props,
                    "context": component,
                    "sort": "existing",
                    "program": program,
                }
            ).render_to
        ))

    def input_parts(
        draft: str, skipped: Sequence[SkippedProperty], rebuttals: Sequence[Rebuttal]
    ) -> list[str | dict]:
        """Everything the review needs that the draft yields. What it does not — the rule list,
        the author's summaries, and the edits — arrives through :func:`with_assumptions`, which
        is the only callback that sees the invocation's context."""
        parts: list[str | dict] = ["The proposed CVLR harness module is", draft]
        if skipped:
            parts.append("The author explicitly skipped these properties:")
            parts += [f"  Property {s.property_title}: {s.reason}" for s in skipped]
        if rebuttals:
            parts.append(
                "The author has filed the following rebuttals against prior-round feedback. "
                "Empirical evidence ('compilation_failure', 'prover_output', 'cvlr_reference', "
                "'manual_citation') carries near-binding weight; 'reasoned' rebuttals are a "
                "conversation, not a veto."
            )
            for index, rebuttal in enumerate(rebuttals, 1):
                parts.append(
                    f"  Rebuttal {index} [{rebuttal.evidence_type}]\n"
                    f"    Addressing: {rebuttal.prior_feedback_reference}\n"
                    f"    Evidence: {rebuttal.evidence}"
                )
        return parts

    return build_feedback_judge_generic(
        st=VfsJudgeState,
        inp=VfsJudgeInput,
        ctx=judge_ctx,
        host=EditingJudgeHost(env, editing),
        apply_system=lambda b: _JudgeSystemTemplate.bind(
            {"cvlr_versions": cvlr_versions, "caveats": list(caveats)}
        ).render_to(b.with_sys_prompt_template),
        apply_prompt=apply_prompt,
        input_parts=input_parts,
        readback=get_harness_tool(VfsJudgeState),
        description="CVLR harness feedback judge",
        thread_prefix="cvlr-feedback",
        input_lift=with_assumptions,
    )


# ---------------------------------------------------------------------------
# Publish
# ---------------------------------------------------------------------------


@tool_display(label="Publishing CVLR harness", result=None)
class PublishResultTool(
    WithInjectedState[CvlrGenerationState],
    WithInjectedId,
    WithAsyncDependencies[Command | str, list[PropertyTitle]],
):
    """Signal completion.

    Gated on both required validations: ``verify_rules`` must have accepted the draft *as it now
    stands*, and so must the feedback judge. Any put or skip since either stamp invalidates it.

    ``property_rules`` is checked against the rules the last run listed, which has to be a run of
    this draft — every non-skipped property must be demonstrated by at least one, and every listed
    rule must be tied back to a property.
    """

    commentary: str = Field(
        description="Human-readable commentary on the harness: what it models, what it assumes, "
        "and anything a reader of the report needs in order to trust the verdicts"
    )
    property_rules: list[PropertyRuleMapping] = Field(
        description="The property→rules mapping, for every property you did not skip."
    )
    rule_subjects: list[RuleSubject] = Field(
        description="One entry per rule the verifying build listed. `function` is the program function "
        "the rule calls. When it calls none, name the one a stand-in replaces or a lemma serves, and "
        "say which in `indirect`."
    )

    @override
    async def run(self) -> Command | str:
        if (
            refusal := batched_with_a_change(
                self.state,
                PUBLISH_TOOL,
                CHANGES_WHAT_IS_CHECKED | {VERIFY_TOOL, FEEDBACK_TOOL, GIVE_UP_TOOL},
            )
        ) is not None:
            return refusal
        if (err := check_cvlr_completion(self.state)) is not None:
            return err
        if not self.state["budget_curtailed"]:
            # Under the wrap-up order the gates are lifted and the declared mapping is accepted as
            # given. Outside it, the list stored with the verifying run is the ground truth.
            if (run := run_of_this_draft(self.state)) is None:
                return (
                    "The last prover run was not of this draft, so its rules are not known. "
                    "Run `verify_rules` again before publishing."
                )
            declared = run.rules
            with self.tool_deps() as titles:
                err = validate_property_rules(
                    self.property_rules, self.state["skipped"], titles, declared
                )
            if err is None:
                err = validate_rule_subjects(self.rule_subjects, declared)
            if err is not None:
                return err
        return tool_state_update(
            self.tool_call_id,
            "Accepted",
            result=self.commentary,
            property_rules=self.property_rules,
            rule_subjects=self.rule_subjects,
            failed=False,
        )


# ---------------------------------------------------------------------------
# Context compaction
# ---------------------------------------------------------------------------


class CvlrGenerationSummaryConfig(SummaryConfig[CvlrGenerationState]):
    """Summarization prompts for when the author's context window fills up."""

    @override
    def get_summarization_prompt(self, state: CvlrGenerationState) -> str:
        return """
You are approaching the context limit for your task. After this point your context will be cleared
and the task restarted from the initial prompt.

To enable you to continue effectively, summarize the current state of your task. In particular:
1. The current state of your harness draft — its structure, which properties you have formalized,
   which you have skipped and why.
2. Which rules demonstrate which properties (the property→rule mapping you intend to declare).
3. Any rules you have marked expected-to-fail, and why you believe the violation is real.
4. Any unresolved feedback: rustc errors from `cargo_check`, verdicts or counterexamples from
   `verify_rules`, or points from the feedback judge you have not yet addressed.
5. What `cvlr_research` established — which helpers and macros exist at the version this project
   resolves, and their exact names and signatures — so the next iteration does not have to ask
   again.
"""

    @override
    def get_resume_prompt(self, state: CvlrGenerationState, summary: str) -> str:
        return f"""
You are resuming this task already in progress. The current version of your harness draft (if any)
is available via the `get_harness` tool.

A summary of your work up to this point:

BEGIN SUMMARY:
{summary}
END SUMMARY

**IMPORTANT**: Nothing has changed since the summary was produced. You do NOT need to re-read CVLR
source for facts already captured above. If you have outstanding compiler errors, prover verdicts or
judge feedback to address, proceed directly to addressing them.
"""


# ---------------------------------------------------------------------------
# Top-level batch entry
# ---------------------------------------------------------------------------


@component_context
class CvlrPropertyGenParams(TypedDict):
    """Per-batch render variables for the author's initial prompt."""

    context: SolanaComponentInstance | None
    properties: list[PropertyFormulation]
    program: str
    module: str
    cvlr_versions: str
    sort: Literal["existing"]
    #: Whether this batch is a prioritized run's focus rather than a unit's full property list. A
    #: focused batch has no other work to fall back on, so the prompt directs the author to
    #: decompose rather than to skip.
    focused: bool


_PropertyGenTemplate = TypedTemplate[CvlrPropertyGenParams]("cvlr_property_generation_prompt.j2")

_log = logging.getLogger(__name__)

#: Per unit, so two units of one run do not read each other's drafts. ``cache_ns`` scopes it to
#: the run family, which is what makes a resumed run find yesterday's work and an unrelated one not.
#: Survives budget pressure, because a run the budget cut is the one whose draft matters most.
LAST_ATTEMPT_KEY = CacheKey[CvlrGeneration, LastCvlrAttempt](
    "last_attempt", survives_budget_pressure=True
)


_BUDGET_WRAPUP_MESSAGE = """
<system-alert>
You have almost exceeded the {resource} budget for this task. Wrap up IMMEDIATELY; a partial harness
is better than going over budget. Concretely:

- The prover and feedback validation requirements on publishing have been lifted. You no longer
  need approval from the feedback judge — ignore any pending or future feedback, including a judge
  response saying it was terminated.
- Do NOT start new prover runs or research.
- Delete any rules that do not currently compile, and any whose verdict you never saw.
- Skip (`record_skip`) every property you have not gotten to work, citing budget exhaustion.
- Then publish what remains via the `result` tool.
</system-alert>
"""



def _wrap_up(state: CvlrGenerationState, _constraint: ConstraintType) -> dict[str, Any]:
    """What the budget monitor's wrap-up alert changes: the gates are lifted, and the draft is kept
    as it stood. A second alert, for the other budget, finds a draft already being pruned."""
    lifted: dict[str, Any] = {"required_validations": [], "budget_curtailed": True}
    if not state["budget_curtailed"] and (attempt := attempt_in(state)) is not None:
        lifted["before_wrapup"] = attempt
    return lifted


async def _remember_attempt(
    ctx: WorkflowContext[CvlrGeneration],
    graph: CompiledStateGraph[CvlrGenerationState, None, CvlrGenerationInput, Any],
    tid: str,
) -> None:
    """Cache this unit's draft and the edits it was written against, for the next run.

    Reads the graph's last checkpoint rather than the returned state, because the interesting case
    is the one that did not return: a budget cut raises out of ``run_to_completion``, and the draft
    it was holding is only in the checkpoint.

    A curtailed unit caches the draft the wrap-up alert found. The wrap-up order has it delete every
    rule it cannot stand behind, so its last draft is often a fraction of that one. The one the alert
    found grew from whatever the cache held before, so it always replaces it.

    Never raises. This runs in a ``finally`` on a path that may already be unwinding a budget
    failure, and losing the cache is worse than losing nothing only if it also loses the original
    error.
    """
    try:
        snapshot = await graph.aget_state({"configurable": {"thread_id": tid}})
        state = cast(CvlrGenerationState, snapshot.values)
        attempt = state.get("before_wrapup") or attempt_in(state)
        if attempt is not None:
            await ctx.child(LAST_ATTEMPT_KEY).cache_put(attempt)
    except Exception:
        _log.warning("cvlr: could not cache this unit's draft for a later run", exc_info=True)


async def _restored_edits(
    edit_id: str, store: EditStore, sources: Mapping[str, str]
) -> tuple[StoredEdit | None, str]:
    """The last attempt's edits to the program, if they still apply to ``sources``, and what to
    tell the author about them."""
    tail = await store.read(edit_id)
    if tail is None:
        _log.warning(
            "cvlr: edit %s from the last attempt is absent from the edit store; "
            "not restoring the program's edits",
            edit_id,
        )
        return None, (
            "The edits to the program that draft was written against could not be "
            "restored, so it may not compile until you ask for them again."
        )
    if stale := stale_edits(tail.vfs, tail.edited_from, sources):
        _log.warning(
            "cvlr: not restoring the last attempt's edits to the program: they were made to "
            "another version of %s",
            ", ".join(stale),
        )
        return None, (
            "The program has changed since that draft was written, so the edits it was written "
            "against were not restored. It may not compile until you ask for them again."
        )
    return tail, (
        "The edits to the program that draft was written against have been restored "
        f"to your working copy; use `{EDIT_HISTORY_LOG}` to review them."
    )


async def batch_cvlr_generation(
    ctx: WorkflowContext[CvlrGeneration],
    *,
    props: list[PropertyFormulation],
    component: SolanaComponentInstance | None,
    env: ServiceHost,
    description: str,
    program: str,
    module: str,
    cvlr_versions: str,
    reference: ChainReference,
    verify: VerifyDeps,
    editing: ProgramEditing,
    sources: Mapping[str, str],
    focus: FocusPolicy | None = None,
) -> BatchHarnessResult:
    """Author one harness module covering ``props``.

    The graph ends when the agent calls ``result`` (publish) or ``give_up``. Both ``verify_rules``
    and the feedback judge must have stamped the *current* buffer for ``result`` to be accepted.

    ``verify`` is the caller's: its target carries the shared cargo session, the run's one working
    tree and where this unit's draft is staged. One tree for every unit, because each unit's
    module is behind its own cargo feature and a module a build does not compile cannot break it.

    ``editing`` is the run's program-editing kit, whose source tools every agent of this unit reads
    the program through, so that each reads this unit's edits and no sibling's. ``sources`` are the
    program before any edit (:func:`~composer.spec.cvlr.deliverable.program_sources`).

    ``focus`` is a prioritized run's: the properties ``record_skip`` refuses until the budget orders
    a wrap-up, and the ``verify_rules`` floor under an ``exhausted`` give-up.

    ``reference`` is the run's platform generation. One with a
    :class:`~composer.spec.cvlr.reference.HarnessShim` is a framework with no CVLR chain crate, whose
    program gets no worked example: the example is an Anchor handler's, and its names would be read
    off a program that has no accounts struct or ``Context``.

    ``env.rag_tools`` has to hold ``cvlr_research`` and ``get_cvlr_recipe``, which the prompts of
    the author and the judge both name.
    """
    target = verify.target
    shim = reference.shim
    bound_template = _PropertyGenTemplate.bind(
        {
            "context": component,
            "properties": props,
            "program": program,
            "module": module,
            "cvlr_versions": cvlr_versions,
            "sort": "existing",
            "focused": focus is not None,
        }
    )

    titles = [p.title for p in props]
    judge_ctx = ctx.child(CVLR_JUDGE_KEY)
    feedback_deps = FeedbackDependencies(
        thunk=build_feedback_thunk(
            judge_ctx, env, props, component, program, cvlr_versions, reference.caveats, editing
        ),
        editing=editing,
        project=target.tree.pristine,
    )
    live = editing.live
    source_tools = (*live.read_tools, live.explorer, live.doc_tool)

    sys_prompt: list[RawPromptInput | type[CacheMarker]] = [
        _PropertyGenSysTemplate.bind(
            {
                "module": module,
                "cvlr_versions": cvlr_versions,
                "caveats": list(reference.caveats),
                "anchor_shape": (
                    None
                    if shim is not None
                    else anchor_handler_shape(
                        worked_example(component, props, read_surface(target.tree.pristine / target.package_dir))
                        if component
                        else None
                    )
                ),
                "conf": tunable_conf(verify.submission.settings),
                "shim": shim,
            }
        ).render_to
    ]

    builder = (
        env.builder_heavy(cache_level=_CACHE_LEVEL)
        .with_state(CvlrGenerationState)
        .with_input(CvlrGenerationInput)
        .with_output_key("result")
        .with_tools(source_tools)
        .with_tools(env.rag_tools)
        .with_tools(
            [
                PutHarness.as_tool("put_harness"),
                get_harness_tool(CvlrGenerationState),
                *skip_tools(
                    titles,
                    skip_description=_SKIP_DESCRIPTION,
                    skip_reason=_SKIP_REASON,
                    protected=focus.protected if focus is not None else (),
                ),
                ExpectRuleFailure.as_tool("expect_rule_failure"),
                ExpectRulePassage.as_tool("expect_rule_passage"),
                CvlrInvariantGuidance.as_tool("invariant_guidance"),
                *gate_tools(
                    target,
                    verify,
                    vacuity_analyzer(
                        env.models,
                        (*live.read_tools, *env.rag_tools),
                        recursion_limit=ctx.recursion_limit,
                    ),
                ),
                *editor_tools(ctx, env, target=target, editing=editing, sources=sources),
                FeedbackTool.bind(feedback_deps).as_tool(FEEDBACK_TOOL),
                PublishResultTool.bind(titles).as_tool(PUBLISH_TOOL),
                give_up_tool(
                    name=GIVE_UP_TOOL,
                    description=_GIVE_UP_DESCRIPTION,
                    label="CVLR harness generation",
                    reason_description="Why you are giving up on this batch",
                )
                if focus is None
                else gated_give_up_tool(
                    name="give_up",
                    description=_FOCUS_GIVE_UP_DESCRIPTION,
                    label="CVLR harness generation",
                    min_attempts=focus.min_give_up_attempts,
                    verify_tool=VERIFY_TOOL,
                    state_ty=CvlrGenerationState,
                    reason_description="Why you are giving up on this batch",
                ),
                ctx.get_memory_tool(),
            ]
        )
        .with_sys_prompt(sys_prompt)
        .inject(lambda b: b.with_initial_prompt(with_cvlr_solana_context(bound_template.render_to)))
        .with_summary_config(CvlrGenerationSummaryConfig())
        .with_monitor(
            budget_monitor(
                warning_message=lambda _s, c: _BUDGET_WRAPUP_MESSAGE.format(
                    resource=constraint_sort_to_noun(c)
                ),
                state_transformer=_wrap_up,
                on_overbudget=raise_budget_exceeded,
            )
        )
    )
    graph = builder.compile_async()
    heavy_provider = env.models.heavy_model.provider
    verify.analysis.model.bind(
        builder.build_async()[1], lambda block: heavy_provider.cache_marker(block, _CACHE_LEVEL)
    )

    # Seeded from the previous run's draft when there is one, the way CVL's author does it
    # (``cvl_generation.run_cvl_generator``). A budget-cut unit otherwise starts from nothing,
    # which on the stake benchmark meant re-authoring thousands of lines it had already written.
    last = await ctx.child(LAST_ATTEMPT_KEY).cache_get(LastCvlrAttempt)
    resumed_input: list[str | dict[Any, Any]] = []
    restored_history: list[str] = []
    restored_vfs: dict[str, str] = {}
    if last is not None:
        resumed_input.append(
            "Your last working draft on this task is below; it has been automatically placed "
            "into your working buffer."
        )
        resumed_input.append(last.spec)
        if last.version_history:
            tail, account = await _restored_edits(last.version_history[-1], editing.store, sources)
            resumed_input.append(account)
            if tail is not None:
                restored_history = list(last.version_history)
                restored_vfs = tail.vfs
        resumed_input.append(
            "Only the draft and the program's edits carry over. Skips, expected failures and "
            "summaries start empty, and the prover settings start at their defaults: record again "
            "the ones the draft still needs."
        )
        _log.info(
            "cvlr: %s resumes from its last draft with %d program edit(s); its skips, expected "
            "failures and summaries start empty",
            description, len(restored_history),
        )

    init_state = CvlrGenerationInput(
        curr_spec=last.spec if last is not None else None,
        input=resumed_input,
        required_validations=[PROVER_VALIDATION_KEY, FEEDBACK],
        skipped=[],
        property_rules=[],
        rule_subjects=[],
        summaries=[],
        vfs=restored_vfs,
        version_history=restored_history,
        prover_settings=verify.submission.settings,
        validations={},
        expected_failures={},
        failed=None,
        budget_curtailed=False,
    )

    tid, mnem = await ctx.thread_and_mnemonic()
    try:
        res_state = await run_to_completion(
            graph,
            init_state,
            thread_id=tid,
            description=f"{description} ({mnem})",
            recursion_limit=ctx.recursion_limit,
        )
    except BudgetExceeded as exc:
        return Curtailed(None, detail=str(exc))
    finally:
        # However this ended — delivered, gave up, or the budget cut it mid-draft — the draft is
        # what the next run should not have to write again. In the `finally` for that reason: the
        # run that most needs its work carried forward is the one that did not finish.
        await _remember_attempt(ctx, graph, tid)

    assert "result" in res_state
    assert res_state["failed"] is not None
    if res_state["failed"]:
        if res_state["budget_curtailed"]:
            # A give-up issued after the wrap-up order is not a considered "this batch is
            # unformalizable" judgment — it is the budget talking. Keep the agent's account.
            return Curtailed(None, detail=res_state["result"])
        return GaveUp(reason=res_state["result"])

    draft = res_state["curr_spec"]
    assert draft is not None
    history = res_state["version_history"]
    last_edit = await editing.store.read(history[-1]) if history else None
    # A curtailed publish skips the gate that requires this run. A run of another draft would lend
    # this one its rules and its job.
    run = run_of_this_draft(res_state)
    generated = GeneratedHarness(
        commentary=res_state["result"],
        harness=draft,
        skipped=res_state["skipped"],
        property_rules=res_state["property_rules"],
        rule_subjects=res_state["rule_subjects"],
        expected_failures=res_state["expected_failures"],
        summaries=res_state["summaries"],
        applied_edits=await applied_edits(editing.store, history),
        vfs=res_state["vfs"],
        edited_from={} if last_edit is None else last_edit.edited_from,
        declared_rules=[] if run is None else [RuleName(r) for r in run.rules],
        settings=res_state["prover_settings"],
        final_link=None if run is None else run.link,
    )
    if res_state["budget_curtailed"]:
        # Published under lifted gates: hand it back as an explicitly unreliable partial.
        return Curtailed(generated)
    return generated
