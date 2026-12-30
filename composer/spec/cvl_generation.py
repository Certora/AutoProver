"""
CVL generation agent: generates CVL specifications for security properties.

Parameterized by:
- env: GenerationEnv — bundles input, builders, capabilities, and tools
- with_memory: whether to persist memory across runs
"""

from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Callable, Literal, NotRequired, override, Awaitable, Any
from collections.abc import Sequence

from pydantic import BaseModel, Field

from langchain_core.tools import BaseTool

from langgraph.types import Command
from langgraph.graph import MessagesState
from langgraph.graph.state import CompiledStateGraph

from graphcore.graph import FlowInput, tool_state_update, tool_return
from graphcore.tools.schemas import WithInjectedState, WithInjectedId, WithAsyncDependencies

from composer.authoring.judge import PropertyFeedbackProtocol, RebuttalBase
from composer.authoring.state import (
    AuthoringExtra, MappingVocab, SkippedProperty, spec_digest, validate_check_mapping,
)
from composer.authoring.tools import skip_tools as _skip_pair
from composer.spec.context import (
    WorkflowContext, CacheKey, CVLGeneration, CVLJudge,
)
from composer.spec.guidance import ERC20TokenGuidance, UnresolvedCallGuidance
from composer.spec.types import CheckName, PropertyTitle, RuleName
from composer.spec.source.munge.edit_store import AppliedEdit
from composer.spec.source.report.collect import RuleNote
from composer.spec.graph_builder import run_to_completion
from composer.cvl.tools import put_cvl_raw, put_cvl, get_cvl, edit_cvl
from composer.ui.tool_display import tool_display
from composer.diagnostics.budget import budget_pressure

CVL_JUDGE_KEY = CacheKey[CVLGeneration, CVLJudge]("judge")


# ---------------------------------------------------------------------------
# Feedback types
# ---------------------------------------------------------------------------

class PropertyRuleMapping(BaseModel):
    """The rules/invariants in the spec that verify a given property."""
    property_title: PropertyTitle = Field(description="The unique snake_case title of the property (from the batch listing) that these rules verify")
    rules: list[RuleName] = Field(description="The names of the rules/invariants in the spec that verify this property")
    spec_file: str = Field(description="Project-relative spec file (`<component>/<buffer>.spec`, relative to the specs dir) whose rules verify this property")

class Rebuttal(RebuttalBase):
    """A rebuttal to a specific piece of feedback from a prior round, backed by evidence.

    File a rebuttal when a prior-round suggestion was tried and provably does not work —
    a typecheck error, a persistent counterexample, a CVL construct that does not parse,
    etc. Do NOT file rebuttals for feedback you merely disagree with; address those by
    revising the spec.
    """
    buffer: str = Field(
        description=(
            "The name of the review unit whose feedback this rebuts — a buffer name, or "
            '"skips_review" for the shared skip review. Each unit is reviewed by its own judge, so a '
            "rebuttal reaches only that unit's judge; file it under the unit the prior-round feedback "
            "was about."
        )
    )
    evidence_type: Literal[
        "typecheck_failure",
        "counterexample",
        "manual_citation",
        "reasoned",
    ] = Field(
        description=(
            "The basis of the rebuttal. Empirical types (`typecheck_failure`, "
            "`counterexample`, `manual_citation`) carry more weight than `reasoned`; "
            "only use `reasoned` when you genuinely cannot produce tool output or a "
            "manual citation."
        )
    )


def _output_link(link: str | None) -> str | None:
    """Rewrite a prover ``/jobStatus/`` URL to its ``/output/`` view; local result dirs (and
    ``None``) pass through unchanged."""
    return link.replace("/jobStatus/", "/output/") if link else None
class GeneratedCVL(BaseModel):
    commentary: str
    skipped: list[SkippedProperty] = Field(default_factory=list)
    property_rules: list[PropertyRuleMapping] = Field(default_factory=list)
    # The base prover config (state["config"]) at completion, persisted so a cache hit
    # (which skips the prover) can still reconstruct certora/confs. None for pre-existing
    # cache entries or runs where no config was established.
    config: dict | None = Field(default=None)
    # The last prover-run link (URL or local results dir), persisted for the report and so a
    # cache hit retains it. None when the prover never produced a link.
    final_link: str | None = Field(default=None)
    # (run link, the spec it verified) for every run whose results compose the buffers at their final
    # digests, newest first; empty when no run-target buffer has a completed run. Rule-striping runs a
    # buffer's rules across several jobs, so this holds all of them.
    run_link_specs: list[tuple[str, str]] = Field(default_factory=list)
    # The author's working copy at completion: the edited source files the proof
    # actually ran against (empty when no edits were applied — always the case
    # outside the editing-enabled source pipeline), and the provenance of each
    # applied edit in application order. A cache hit replays these along with
    # the spec, so the proof's source view is never silently lost.
    vfs: dict[str, str] = Field(default_factory=dict)
    applied_edits: list[AppliedEdit] = Field(default_factory=list)
    # Every run whose results count for this spec, newest first, as raw job links. Completion
    # may be reached piecemeal — a scoped run covering the rules a full run left unproved — so
    # the last link alone does not account for every rule. Empty for a cache entry written
    # before the field existed, or when no run produced a link.
    covering_links: list[str] = Field(default_factory=list)
    # The per-buffer specs the run proved: buffer name -> its CVL text. A name may contain "/" (a subdir
    # under the component's spec dir) — that is its file-path stem. Empty for a cache entry written
    # before the field existed.
    spec_files: dict[str, str] = Field(default_factory=dict)
    # The names in ``spec_files`` that are verification entrypoints — each is delivered with its own
    # ``.conf``; the rest are imported by them, not run directly.
    entrypoint_specs: list[str] = Field(default_factory=list)

    def property_checks(self) -> list[tuple[PropertyTitle, list[RuleName]]]:
        """Property title -> the CVL rule names that verify it (the report's `ReportableResult`
        adapter; pairs with the structurally-shared ``skipped`` field)."""
        return [(m.property_title, m.rules) for m in self.property_rules]

    def unestablished_parts(self) -> dict[PropertyTitle, str]:
        return {}

    def rule_notes(self) -> dict[RuleName, RuleNote]:
        return {}
    
    @property
    def artifact_text(self) -> str:
        """The per-buffer specs concatenated under headers, as one text."""
        return "\n\n".join(
            f"// ===== {name} =====\n{cvl.rstrip()}" for name, cvl in self.spec_files.items()
        )

    @property
    def output_link(self) -> str | None:
        """The prover run's ``/output/`` link, rewritten from the raw ``/jobStatus/`` job URL;
        ``None`` when no run link was produced. Drives the report's ``run_link``."""
        return _output_link(self.final_link)

    @property
    def covering_output_links(self) -> list[str]:
        """``covering_links`` in ``/output/`` form, newest first. What the report reads verdicts
        from. Empty when no run accounts for this spec, which the publish gate does not admit:
        completion needs a run against the published state."""
        return [l for link in self.covering_links if (l := _output_link(link)) is not None]


# ---------------------------------------------------------------------------
# Completion validation
# ---------------------------------------------------------------------------

class CVLGenerationExtra(AuthoringExtra):
    property_rules: list[PropertyRuleMapping]


#: How the CVL author words its publish-time mapping. The source author supplies a ``ran`` set
#: from the typechecker's declaration list (see ``declared_rules_at``), so its mapping is checked
#: in both directions; a caller with no prover run behind it passes none and gets the
#: coverage-only check.
_CVL_MAPPING = MappingVocab(
    check_noun="rule", field_name="property_rules",
    ran_source="the prover's typecheck of your spec",
)


def validate_property_rules(
    property_rules: list[PropertyRuleMapping],
    skipped: list[SkippedProperty],
    titles: list[PropertyTitle],
    known_rules: set[str] | None = None
) -> str | None:
    """Validate the property->rules mapping declared at completion time. ``titles`` is the batch's
    full set of property titles; returns None if valid, else one message enumerating all problems."""
    # ``None`` means the caller has no ground truth (no prover run covered this state); an
    # EMPTY set means the prover typechecked the spec and found nothing declared. Those are
    # different answers, and collapsing them would let a publish claiming a nonexistent rule
    # through on the second one.
    return validate_check_mapping(
        [(m.property_title, m.rules) for m in property_rules], skipped, titles, _CVL_MAPPING,
        ran=None if known_rules is None else [CheckName(it) for it in known_rules],
    )


class CVLGenerationInput(FlowInput, CVLGenerationExtra):
    pass


class CVLGenerationState(MessagesState, CVLGenerationExtra):
    result: NotRequired[str]


class _LastAttemptCache(BaseModel):
    cvl: str

LAST_ATTEMPT_KEY = CacheKey[CVLGeneration, _LastAttemptCache]("last_attempt")

DESCRIPTION = "CVL generation"

type FeedbackToolImpl = Callable[
    [str, list[SkippedProperty], list[Rebuttal], str],
    Awaitable[PropertyFeedbackProtocol],
]
"""``(cvl, skipped, rebuttals, within_tool) -> PropertyFeedback``. ``within_tool``
is the calling feedback tool's ``tool_call_id``, plumbed through to the
sub-graph's ``run_to_completion`` so its UI panel anchors under the parent
tool widget."""

@dataclass
class FeedbackServices:
    """Runtime dependencies of the property-management tool suite, bound into
    the tools at construction time (``WithAsyncDependencies``) by whoever
    assembles the generation graph — the natspec author, the source author."""
    feedback_thunk: FeedbackToolImpl
    # The batch's property titles (unique, enforced at extraction). Used to validate that
    # the titles named by record_skip / unskip_property / the result mapping refer to real
    # properties, and to check every non-skipped property is mapped.
    titles: list[PropertyTitle]

FEEDBACK_VALIDATION_KEY = "feedback"

class FeedbackToolBase[ST: CVLGenerationState](WithInjectedState[ST], WithInjectedId, ABC):
    """
    Receive feedback on your CVL and any skip declarations.
    The judge will evaluate coverage (all properties accounted for)
    and the validity of any skip justifications.

    If a prior-round suggestion from the judge was tried and provably does not work,
    file it in `rebuttals` with concrete evidence (typecheck error text, counterexample
    summary, manual citation). Do NOT file rebuttals for feedback you merely disagree
    with — address those by revising the spec. An empty rebuttal list is the expected
    default; only populate it when you have ground-truth evidence against a prior point.
    """
    rebuttals: list[Rebuttal] = Field(
        default_factory=list,
        description=(
            "Optional rebuttals to specific pieces of prior-round feedback. Each entry "
            "identifies the prior point being rebutted, classifies the evidence "
            "(`typecheck_failure` / `counterexample` / `manual_citation` / `reasoned`), "
            "and supplies the concrete evidence text. Empirical types outweigh reasoned "
            "ones with the judge. Leave empty if you have nothing to rebut."
        ),
    )

    @abstractmethod
    async def _get_feedback(
        self, spec: str, skipped: list[SkippedProperty]
    ) -> PropertyFeedbackProtocol:
        """Invoke the judge. Subclasses own how the judge is reached and what
        extra context (if any) rides along with the invocation."""
        ...

    @abstractmethod
    def _version_history(self) -> Sequence[str]:
        """The applied-edit history a good verdict's stamp is bound to, so the
        stamp goes stale if the source is edited afterwards. Pipelines without
        source editing return ()."""
        ...

    async def run(self) -> Command:
        st = self.state
        spec = st["curr_spec"]
        if spec is None:
            return tool_return(self.tool_call_id, "No spec put yet")
        if budget_pressure():
            # Don't launch a judge that would be terminated on its first
            # monitor tick; the author's budget warning already tells it
            # feedback approval is no longer required.
            return tool_return(
                self.tool_call_id,
                "Good? False\nFeedback The feedback judge was not run due to budget "
                "constraints. See the system alert: feedback approval is no longer "
                "required for this task.",
            )
        skipped = st["skipped"]
        t = await self._get_feedback(spec, skipped)
        msg = f"Good? {t.good}\nFeedback {t.feedback}"
        if t.good:
            digest = spec_digest(spec, skipped, self._version_history())
            return tool_state_update(
                self.tool_call_id, msg,
                validations={FEEDBACK_VALIDATION_KEY: digest},
            )
        return tool_state_update(self.tool_call_id, msg)


@tool_display("Getting feedback", "Feedback")
class VanillaFeedbackTool(
    FeedbackToolBase[CVLGenerationState],
    WithAsyncDependencies[Command, FeedbackServices],
):
    __doc__ = FeedbackToolBase.__doc__

    @override
    async def _get_feedback(
        self, spec: str, skipped: list[SkippedProperty]
    ) -> PropertyFeedbackProtocol:
        with self.tool_deps() as svc:
            return await svc.feedback_thunk(spec, skipped, self.rebuttals, self.tool_call_id)

    @override
    def _version_history(self) -> Sequence[str]:
        return ()

def cvl_guidance_tools() -> list[BaseTool]:
    """The dependency-free CVL *guidance* tools — no spec-writing tools. Used by the buffer-authoring
    agent, which writes CVL through the buffer tools (put_buffer / edit_buffer) rather than put_cvl."""
    return [
        ERC20TokenGuidance.as_tool("erc20_guidance"),
        UnresolvedCallGuidance.as_tool("unresolved_call_guidance"),
    ]


def static_tools() -> list[BaseTool]:
    """The dependency-free CVL authoring tools — the single-``curr_spec`` writing tools plus guidance.
    The property-management suite (feedback / skip tools) is NOT here — it carries runtime deps; see
    :func:`skip_tools` and :class:`FeedbackToolBase`."""
    return [
        put_cvl, put_cvl_raw,
        get_cvl(CVLGenerationState),
        edit_cvl(CVLGenerationState),
        *cvl_guidance_tools(),
    ]


_SKIP_DESCRIPTION = """
    Declare that you are skipping a property from the batch.
    You must provide the property's title and a justification.
    The feedback judge will evaluate whether your justification is valid.
    Only use this after genuinely attempting to formalize the property.
    """

_SKIP_REASON = "Justification for why this property cannot be formalized"


def skip_tools(
    titles: list[PropertyTitle],
    *,
    protected: Sequence[PropertyTitle] = (),
) -> list[BaseTool]:
    """The skip-management pair, bound to the batch's property titles. ``protected`` names the
    titles ``record_skip`` must refuse."""
    return _skip_pair(
        titles,
        skip_description=_SKIP_DESCRIPTION,
        skip_reason=_SKIP_REASON,
        protected=protected,
    )


def property_tools(
    services: FeedbackServices,
    *,
    protected: Sequence[PropertyTitle] = (),
) -> list[BaseTool]:
    """The full property-management suite with the vanilla feedback tool.
    Callers with a custom feedback tool (e.g. the editor-aware source author)
    bind their own :class:`FeedbackToolBase` subclass and use
    :func:`skip_tools` directly.

    ``protected`` is forwarded to the skip pair — a caller reaching its skip tools through
    here must be able to protect a focus just as one calling :func:`skip_tools` directly can,
    or the ban silently depends on which branch built the suite."""
    return [
        VanillaFeedbackTool.bind(services).as_tool("feedback_tool"),
        *skip_tools(services.titles, protected=protected),
    ]


async def run_cvl_generator[S: CVLGenerationState, I: CVLGenerationInput](
    ctx: WorkflowContext[CVLGeneration],
    d: CompiledStateGraph[S, None, I, Any],
    in_state: I,
    description: str,
    skip_mnemonic: bool = False
) -> S:
    input_copy = in_state["input"].copy()
    last_attempt = await ctx.child(LAST_ATTEMPT_KEY).cache_get(_LastAttemptCache)
    in_state_copy = in_state.copy()
    if last_attempt is not None:
        input_copy.append("Your last working draft on this task is below; it has been automatically placed into your working CVL buffer.")
        input_copy.append(last_attempt.cvl)
        in_state_copy["curr_spec"] = last_attempt.cvl
    in_state_copy["input"] = input_copy
    tid : str
    desc : str
    if not skip_mnemonic:
        tid, mnem = await ctx.thread_and_mnemonic()
        desc = f"{description} ({mnem})"
    else:
        tid = ctx.thread_id
        desc = description
    try:
        r = await run_to_completion(
            d,
            in_state_copy,
            thread_id=tid,
            context=None,
            description=desc,
            recursion_limit=ctx.recursion_limit,
        )
        return r
    finally:
        last_state = (await d.aget_state({"configurable": {"thread_id": ctx.thread_id}})).values
        curr = last_state.get("curr_spec")
        if curr is not None:
            await ctx.child(LAST_ATTEMPT_KEY).cache_put(_LastAttemptCache(cvl=curr))
