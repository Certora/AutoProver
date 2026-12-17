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
from pathlib import Path
from typing import Any, Callable, Literal, Protocol, Sequence, TypedDict, override

from langchain_core.tools import BaseTool
import logging

from langgraph.graph.state import CompiledStateGraph

from pydantic import BaseModel, Field

from graphcore.graph import (
    CacheMarker,
    PromptInput,
    RawPromptInput,
    SummaryConfig,
    tool_state_update,
)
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
    ValidationStamper,
)
from composer.authoring.tools import FocusPolicy, gated_give_up_tool, give_up_tool, skip_tools
from composer.diagnostics.budget import (
    BudgetExceeded,
    budget_monitor,
    budget_pressure,
    constraint_sort_to_noun,
    raise_budget_exceeded,
)
from composer.llm.types import CacheLevel
from composer.spec.context import CacheKey, CvlrGeneration, CvlrJudge, WorkflowContext
from composer.spec.cvlr.anchor_surface import read_surface
from composer.spec.cvlr.editor import EditingJudgeHost, ProgramEditing, editor_tools
from composer.spec.cvlr.example import WorkedExample, worked_example
from composer.spec.cvlr.harness import GeneratedHarness
from composer.spec.cvlr.reference import HarnessShim
from composer.spec.cvlr.scaffold import HARNESS_DIR
from composer.spec.cvlr.soroban_tokens import modelled
from composer.spec.cvlr.state import (
    CVLR_JUDGE_KEY,
    FEEDBACK,
    FEEDBACK_STAMPER,
    PROVER_VALIDATION_KEY,
    CvlrGenerationInput,
    CvlrGenerationState,
    HarnessAssumptions,
    PropertyRuleMapping,
    RuleSubject,
    check_cvlr_completion,
    harness_assumptions,
    tuning_history,
    validate_property_rules,
    validate_rule_subjects,
)
from composer.spec.cvlr.vacuity import vacuity_analyzer
from composer.spec.cvlr.author_tools import ExpectRuleFailure, ExpectRulePassage
from composer.spec.guidance import CvlrInvariantGuidance
from composer.spec.cvlr.verify import VERIFY_TOOL, HarnessTarget, VerifyDeps, gate_tools
from composer.kb.kb_context import with_cvlr_context, with_cvlr_soroban_context
from composer.spec.gen_types import TemplateInstantiation, TypedTemplate
from composer.spec.graph_builder import run_to_completion
from composer.spec.feedback import VfsJudgeInput, VfsJudgeState
from composer.spec.service_host import ServiceHost
from composer.spec.source.munge.edit_store import applied_edits
from composer.spec.source.munge.tool_names import EDIT_HISTORY_LOG
from composer.spec.source.munge.vfs_diff import diff_against_baseline
from graphcore.graph import Builder
from composer.spec.solana.model import SolanaComponentInstance
from composer.spec.soroban.model import SorobanComponentInstance
from composer.spec.system_model import component_context
from composer.spec.types import Curtailed, PropertyFormulation, PropertyTitle, RuleName
from composer.templates.loader import load_jinja_template
from composer.pipeline.ptypes import GaveUp
from composer.ui.tool_display import ToolDisplay, suppress_ack, tool_display

type BatchHarnessResult = GeneratedHarness | Curtailed[GeneratedHarness] | GaveUp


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
    #: Rules the verifying build listed, sorted. ``None`` until a build has listed them.
    listed_rules: tuple[str, ...] | None = None


@dataclasses.dataclass
class FeedbackDependencies:
    thunk: ContextualFeedbackThunk[Rebuttal, JudgeContext]
    stamper: ValidationStamper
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

    If a prior-round suggestion was tried and provably does not work, put it in ``rebuttals`` with
    concrete evidence. An empty list is the expected default.
    """

    rebuttals: list[Rebuttal] = Field(
        default_factory=list,
        description="Optional rebuttals to specific pieces of prior-round feedback.",
    )

    @override
    async def run(self) -> Command | str:
        draft = self.state["curr_spec"]
        if draft is None:
            return "No harness written yet — put a draft first."
        if budget_pressure():
            return (
                "Good? False\nFeedback The feedback judge was not run due to budget constraints. "
                "See the system alert: feedback approval is no longer required for this task."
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
            last = self.state.get("last_verdicts")
            listed_rules = None if last is None else last.rules
            verdict = await deps.thunk(
                JudgeContext(
                    assumptions=assumptions,
                    vfs=vfs,
                    version_history=list(history),
                    listed_rules=listed_rules,
                ),
                draft,
                skipped,
                self.rebuttals,
                self.tool_call_id,
            )
            message = f"Good? {verdict.good}\nFeedback {verdict.feedback}"
            if not verdict.good:
                return message
            stamp = deps.stamper(self.state, tuning_history(self.state))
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

    ``example`` is the worked invocation example rendered against *this* program (see
    :mod:`composer.spec.cvlr.example`). ``None`` leaves the prompt's stand-in program in place,
    which is what a run with no analyzed component gets.

    ``conf`` is the prover configuration this unit's submissions run under, shown rather than
    described. The prompt used to paraphrase three of its settings in hand-written prose, which was
    both incomplete — nothing said what the loop bound *is*, while the same section asked the author
    to report when the bound was too low — and free to drift from the dict it described.
    """

    module: str
    example: WorkedExample | None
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


def _rules_sentence(listed: tuple[str, ...] | None) -> str:
    """The rule list a build stored, or the fact that none has."""
    if listed is None:
        return "The rules in this draft have not been listed by a build."
    if not listed:
        return "It declares these rules: none"
    return "It declares these rules: " + ", ".join(sorted(listed))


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
    prompts: "CvlrPrompts",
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
        return builder.with_initial_prompt(prompts.context(prompts.judge_task.render_to))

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
        apply_system=lambda b: prompts.judge_system.render_to(b.with_sys_prompt_template),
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

    ``property_rules`` is checked against the rules the verifying build listed — every non-skipped
    property must be demonstrated by at least one, and every listed rule must be tied back to a
    property. A draft whose rules have not been listed is refused.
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
        "the rule calls, or the program function a stand-in replaces. Set `reason` only for a "
        "stand-in: why the program function itself could not be called."
    )

    @override
    async def run(self) -> Command | str:
        if (err := check_cvlr_completion(self.state)) is not None:
            return err
        draft = self.state["curr_spec"]
        assert draft is not None, "check_cvlr_completion rejects an unwritten draft"
        if not budget_pressure():
            # In the wrap-up window the gates are lifted and the declared mapping is accepted as
            # given. Outside it, the list stored with the verifying run is the ground truth.
            last = self.state.get("last_verdicts")
            declared = None if last is None else last.rules
            if declared is None:
                return (
                    "The rules in this draft have not been listed by a build. "
                    "Run verify_rules before publishing."
                )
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


# ---------------------------------------------------------------------------
# Per-chain prompts
# ---------------------------------------------------------------------------
#
# The loop is chain-neutral; what each agent is told, and the unit type its component context
# renders from, are not. Each chain binds the same four prompts from its own templates (Solana's at
# the top level, Soroban's under ``soroban/``).


@component_context
class _SorobanCvlrJudgeParams(TypedDict):
    """:class:`_CvlrJudgeParams` over a Soroban unit."""

    properties: list[PropertyFormulation]
    context: SorobanComponentInstance | None
    sort: Literal["existing"]
    program: str


@component_context
class SorobanCvlrPropertyGenParams(TypedDict):
    """:class:`CvlrPropertyGenParams` over a Soroban unit."""

    context: SorobanComponentInstance | None
    properties: list[PropertyFormulation]
    program: str
    module: str
    cvlr_versions: str
    sort: Literal["existing"]
    focused: bool


class SorobanCvlrAuthorSystemParams(CvlrVersionParams):
    """The Soroban author's system prompt. No ``example``: the worked example is rendered from an
    Anchor surface, and there is no ``#[contractimpl]`` surface reader yet.

    ``token_model`` names the token clients the scaffold pointed at the in-process model
    (:mod:`composer.spec.cvlr.soroban_tokens`), each as the module the contract names and the file
    that names it. Empty when the contract calls no token the scaffold recognized.
    """

    module: str
    conf: dict
    token_model: list[str]


_SorobanJudgeTemplate = TypedTemplate[_SorobanCvlrJudgeParams]("soroban/cvlr_feedback_prompt.j2")
_SorobanJudgeSystemTemplate = TypedTemplate[CvlrVersionParams](
    "soroban/cvlr_property_judge_system_prompt.j2"
)
_SorobanPropertyGenSysTemplate = TypedTemplate[SorobanCvlrAuthorSystemParams](
    "soroban/cvlr_property_generation_system_prompt.j2"
)
_SorobanPropertyGenTemplate = TypedTemplate[SorobanCvlrPropertyGenParams](
    "soroban/cvlr_property_generation_prompt.j2"
)


def render_soroban_author_system(params: SorobanCvlrAuthorSystemParams) -> str:
    """:func:`render_author_system`'s Soroban peer, for the skill's reference text."""
    return _SorobanPropertyGenSysTemplate.bind(params).render_to(load_jinja_template)


def render_soroban_judge_system(params: CvlrVersionParams) -> str:
    """:func:`render_judge_system`'s Soroban peer, for the skill's reference text."""
    return _SorobanJudgeSystemTemplate.bind(params).render_to(load_jinja_template)


def _no_context(prompt: PromptInput) -> PromptInput:
    return prompt


@dataclasses.dataclass(frozen=True)
class CvlrPrompts:
    """The four prompts one batch renders, bound for one chain."""

    author_system: TemplateInstantiation
    author_task: TemplateInstantiation
    judge_system: TemplateInstantiation
    judge_task: TemplateInstantiation
    #: Wraps both initial prompts in the chain's knowledge bundle, the one
    #: :data:`~composer.kb.kb_context.CVLR_BUNDLES` holds for it: the same bundle whose recipes
    #: ``get_cvlr_recipe`` serves and ``verify_rules`` pushes. Each is written for one Prover, so a
    #: chain without its own gets none rather than another's.
    context: Callable[[PromptInput], PromptInput] = _no_context


class CvlrPromptBuilder[U](Protocol):
    """Binds a chain's four prompts for one batch. ``package_root`` is the crate inside the working
    tree, for rendering a worked example from the program's own declarations; ``conf`` is the
    prover configuration the unit's submissions start from. ``shim`` is the run's harness module
    for a framework no CVLR chain crate covers (Solana only). ``focused`` says the batch is a
    prioritized run's focus (:class:`CvlrPropertyGenParams`)."""

    def __call__(
        self,
        component: U | None,
        props: list[PropertyFormulation],
        *,
        program: str,
        module: str,
        cvlr_versions: str,
        caveats: Sequence[str],
        conf: dict,
        package_root: Path,
        shim: HarnessShim | None,
        focused: bool,
    ) -> CvlrPrompts: ...


def solana_prompts(
    component: SolanaComponentInstance | None,
    props: list[PropertyFormulation],
    *,
    program: str,
    module: str,
    cvlr_versions: str,
    caveats: Sequence[str],
    conf: dict,
    package_root: Path,
    shim: HarnessShim | None,
    focused: bool,
) -> CvlrPrompts:
    """A framework program (``shim``) gets no worked example: the example is an Anchor handler's,
    and its names would be read off a program that has no accounts struct or ``Context``."""
    return CvlrPrompts(
        author_system=_PropertyGenSysTemplate.bind(
            {
                "module": module,
                "cvlr_versions": cvlr_versions,
                "caveats": list(caveats),
                "example": (
                    worked_example(component, props, read_surface(package_root))
                    if component and shim is None
                    else None
                ),
                "conf": conf,
                "shim": shim,
            }
        ),
        author_task=_PropertyGenTemplate.bind(
            {
                "context": component,
                "properties": props,
                "program": program,
                "module": module,
                "cvlr_versions": cvlr_versions,
                "sort": "existing",
                "focused": focused,
            }
        ),
        judge_system=_JudgeSystemTemplate.bind(
            {"cvlr_versions": cvlr_versions, "caveats": list(caveats)}
        ),
        judge_task=_JudgeTemplate.bind(
            {"properties": props, "context": component, "sort": "existing", "program": program}
        ),
        context=with_cvlr_context,
    )


def soroban_prompts(
    component: SorobanComponentInstance | None,
    props: list[PropertyFormulation],
    *,
    program: str,
    module: str,
    cvlr_versions: str,
    caveats: Sequence[str],
    conf: dict,
    package_root: Path,
    shim: HarnessShim | None,
    focused: bool,
) -> CvlrPrompts:
    """No Soroban reference set carries a ``shim``, which is for Solana framework programs."""
    if shim is not None:
        raise ValueError(f"a Soroban run has no harness shim, got {shim!r}")
    return CvlrPrompts(
        author_system=_SorobanPropertyGenSysTemplate.bind(
            {
                "module": module,
                "cvlr_versions": cvlr_versions,
                "caveats": list(caveats),
                "conf": conf,
                "token_model": [
                    f"`{site.name}` in `{site.path.relative_to(package_root).as_posix()}`"
                    for site in modelled(package_root, package_root / HARNESS_DIR)
                ],
            }
        ),
        author_task=_SorobanPropertyGenTemplate.bind(
            {
                "context": component,
                "properties": props,
                "program": program,
                "module": module,
                "cvlr_versions": cvlr_versions,
                "sort": "existing",
                "focused": focused,
            }
        ),
        judge_system=_SorobanJudgeSystemTemplate.bind(
            {"cvlr_versions": cvlr_versions, "caveats": list(caveats)}
        ),
        judge_task=_SorobanJudgeTemplate.bind(
            {"properties": props, "context": component, "sort": "existing", "program": program}
        ),
        context=with_cvlr_soroban_context,
    )


_log = logging.getLogger(__name__)

class LastCvlrAttempt(BaseModel):
    """What a unit carries out of one run and into the next.

    The peer of ``cvl_generation._LastAttemptCache`` and of the EVM author's ``_LastAttemptEdits``
    together, because a CVLR draft is not self-contained: the rules call handlers the program's
    *edits* made reachable, so a draft restored without them does not compile. The edits are carried
    as their edit-store ids, and the working copy is restored as the store's snapshot of the last
    one — every id in the store was reviewed and compiled before it got there.
    """

    spec: str
    version_history: list[str] = []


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



async def _remember_attempt(
    ctx: WorkflowContext[CvlrGeneration],
    graph: CompiledStateGraph[CvlrGenerationState, None, CvlrGenerationInput, Any],
    tid: str,
) -> None:
    """Cache this unit's draft and the edits it was written against, for the next run.

    Reads the graph's last checkpoint rather than the returned state, because the interesting case
    is the one that did not return: a budget cut raises out of ``run_to_completion``, and the draft
    it was holding is only in the checkpoint.

    A curtailed unit may *fill* an empty slot but never *replace* an occupied one. The wrap-up
    order has it delete every rule it cannot stand behind, so its last draft is often a fraction of
    what it held, and writing that over a fuller draft from an earlier run loses work that was never
    reconsidered. Seeding an empty slot is the case the cache exists for and cannot regress anything.

    Never raises. This runs in a ``finally`` on a path that may already be unwinding a budget
    failure, and losing the cache is worse than losing nothing only if it also loses the original
    error.
    """
    try:
        state = await graph.aget_state({"configurable": {"thread_id": tid}})
        values = state.values
        draft = values.get("curr_spec")
        if not draft:
            return
        slot = ctx.child(LAST_ATTEMPT_KEY)
        if values.get("budget_curtailed") and await slot.cache_get(LastCvlrAttempt) is not None:
            _log.info("cvlr: curtailed draft not cached; a fuller one is already held")
            return
        await slot.cache_put(
            LastCvlrAttempt(spec=draft, version_history=list(values.get("version_history", ())))
        )
    except Exception:
        _log.warning("cvlr: could not cache this unit's draft for a later run", exc_info=True)

async def batch_cvlr_generation(
    ctx: WorkflowContext[CvlrGeneration],
    *,
    props: list[PropertyFormulation],
    prompts: CvlrPrompts,
    env: ServiceHost,
    description: str,
    target: HarnessTarget,
    verify: VerifyDeps,
    editing: ProgramEditing,
    program_editing: bool,
    focus: FocusPolicy | None = None,
) -> BatchHarnessResult:
    """Author one harness module covering ``props``.

    The graph ends when the agent calls ``result`` (publish) or ``give_up``. Both ``verify_rules``
    and the feedback judge must have stamped the *current* buffer for ``result`` to be accepted.

    ``target`` and ``verify`` are the caller's: they carry the shared cargo session, the run's one
    working tree and where this unit's draft is staged. One tree for every unit, because each unit's
    module is behind its own cargo feature and a module a build does not compile cannot break it
    (``docs/who-edits-the-program.md`` §14).

    ``editing`` is the run's program-editing kit, whose source tools every agent of this unit reads
    the program through, so that each reads this unit's edits and no sibling's. ``program_editing``
    decides whether the author also gets the tools that make edits; see
    :attr:`~composer.spec.cvlr.chains.CvlrChain.program_editing`.

    ``focus`` is a prioritized run's: the properties ``record_skip`` refuses until the budget orders
    a wrap-up, and the ``verify_rules`` floor under an ``exhausted`` give-up. ``prompts`` must have
    been bound with ``focused`` set to match, so the author is told what the tools enforce.

    CVLR itself is not mounted here. The author and the judge both reach it through
    ``cvlr_research`` in ``env.rag_tools`` (``docs/cvlr-api-docs-plan.md`` §5), which is the one
    place the ordering between the generated API reference and the hand-written manual is applied.
    """
    titles = [p.title for p in props]
    judge_ctx = ctx.child(CVLR_JUDGE_KEY)
    feedback_deps = FeedbackDependencies(
        thunk=build_feedback_thunk(judge_ctx, env, prompts, editing),
        stamper=FEEDBACK_STAMPER,
        editing=editing,
        project=target.tree.pristine,
    )
    live = editing.live
    source_tools = (*live.read_tools, live.explorer, live.doc_tool)

    sys_prompt: list[RawPromptInput | type[CacheMarker]] = [prompts.author_system.render_to]
    editing_tools = editor_tools(ctx, env, target=target, editing=editing) if program_editing else []

    builder = (
        # "long" cache: a prover run can take many minutes, and the author's context should still be
        # warm on the other side of one. The 5-minute default expires under every prover wait, and
        # the whole context is then re-written at the cache-write rate rather than read at the
        # cache-read rate — 12x the price for the same tokens.
        env.builder_heavy(cache_level=CacheLevel.LONG)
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
                *editing_tools,
                FeedbackTool.bind(feedback_deps).as_tool("feedback_tool"),
                PublishResultTool.bind(titles).as_tool("result"),
                give_up_tool(
                    name="give_up",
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
        .inject(lambda b: b.with_initial_prompt(prompts.context(prompts.author_task.render_to)))
        .with_summary_config(CvlrGenerationSummaryConfig())
        .with_monitor(
            budget_monitor(
                warning_message=lambda _s, c: _BUDGET_WRAPUP_MESSAGE.format(
                    resource=constraint_sort_to_noun(c)
                ),
                state_transformer=lambda _s, _c: {
                    "required_validations": [],
                    "budget_curtailed": True,
                },
                on_overbudget=raise_budget_exceeded,
            )
        )
    )
    graph = builder.compile_async()
    verify.analysis.model.bind(builder.build_async()[1])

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
            tail = await editing.store.read(last.version_history[-1])
            if tail is None:
                _log.warning(
                    "cvlr: edit %s from the last attempt is absent from the edit store; "
                    "not restoring the program's edits",
                    last.version_history[-1],
                )
            else:
                restored_history = list(last.version_history)
                restored_vfs = tail.vfs
                resumed_input.append(
                    "The edits to the program that draft was written against have been restored "
                    f"to your working copy; use `{EDIT_HISTORY_LOG}` to review them."
                )
        resumed_input.append(
            "Only the draft and the program's edits carry over. Skips, expected failures, "
            "summaries and your memory start empty: record again the ones the draft still needs."
        )
        _log.info(
            "cvlr: %s resumes from its last draft with %d program edit(s); its skips, expected "
            "failures, summaries and memory start empty",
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
    last = res_state.get("last_verdicts")
    listed = None if last is None else last.rules
    generated = GeneratedHarness(
        commentary=res_state["result"],
        harness=draft,
        skipped=res_state["skipped"],
        property_rules=res_state["property_rules"],
        rule_subjects=res_state["rule_subjects"],
        summaries=res_state["summaries"],
        applied_edits=await applied_edits(editing.store, res_state["version_history"]),
        vfs=res_state["vfs"],
        declared_rules=[RuleName(r) for r in listed or ()],
        settings=res_state["prover_settings"],
        final_link=res_state.get("prover_link"),
    )
    if res_state["budget_curtailed"]:
        # Published under lifted gates: hand it back as an explicitly unreliable partial.
        return Curtailed(generated)
    return generated
