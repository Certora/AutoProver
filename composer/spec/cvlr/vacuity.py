"""Explaining a vacuous CVLR rule from the unsat core the prover wrote for it.

The CVLR counterpart of :mod:`sanity_analyzer`, which does this for CVL: an unsat core in, a
structured account of why no execution reaches the end of the rule out, produced by an agent reading
the core against the source. What differs is where the core comes from and what it is a core *of*.
The Prover writes a core for whatever check its solver proves, the vacuity check included, but a
Solana vacuity check need not reach the solver: where every path to its ``satisfy`` runs through a
loop the bound cannot finish, the presolver reduces the program to a single no-op, and nothing is
left to take a core of. So the core comes from rerunning the rule with the vacuity check off, under
which a vacuous rule verifies, and it is the core of that proof
(:class:`~composer.spec.cvlr.conf.CollectUnsatCore`): of the rule's assertion, not of the
``satisfy`` after it.

That makes one fact about the core decidable without an agent, and it is the most useful one:
whether the proof needed the rule's own assertion (:func:`core_finding`). If it did not, the
assumptions contradict each other or the program, and the core names them. If it did, the
assumptions are not what makes the rule vacuous — which is the case the author's usual move,
weakening them, cannot fix.
"""

import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, NotRequired, TypedDict

from langchain_core.tools import BaseTool
from langgraph.graph import MessagesState
from langgraph.graph.state import CompiledStateGraph
from pydantic import BaseModel, Field

from composer.io.context import run_to_completion
from composer.prover.conf import Conf, dump_conf
from composer.spec.core_analysis import format_core_analysis
from composer.spec.cvlr.tuning import SummaryDirective, render_layer
from composer.spec.gen_types import TypedTemplate
from composer.spec.graph_builder import bind_standard
from composer.spec.service_host import ModelProvider
from composer.spec.util import uniq_thread_id
from composer.templates.loader import load_jinja_template
from composer.tools.thinking import RoughDraftState, get_rough_draft_tools
from graphcore.graph import FlowInput
from graphcore.tools.vfs import VFSState

#: An assertion in the core, with the meta lines the printer writes under it:
#: ``[in UC] 66: ASSERT B548:bool [assertion failed] (…)`` then ``  [cmd] tac.assert.id: 100001``.
_CORE_ASSERT = re.compile(r"^\[in UC\]\s+\d+:\s+ASSERT\b.*(?:\n  \[.*)*", re.MULTILINE)

#: What marks a ``cvlr_assert!``. The Prover's own checks (``Cannot overflow``, loop unwinding, an
#: unresolved CPI) are ``ASSERT`` lines too, and some of them carry a ``snippet.cmd := Assert``
#: annotation like the rule's; only the rule's carry this meta, which Prover 8.20.0 added.
_USER_ASSERT_META = "  [cmd] cvl.user.defined.assert:"


@dataclass(frozen=True)
class AssertionInCore:
    """The proof needed one of the rule's assertions, so the path to it is live."""

    #: The core's ``ASSERT`` lines, one per assertion in it, each carrying its source location.
    lines: tuple[str, ...]


@dataclass(frozen=True)
class AssertionNotInCore:
    """The core is unsatisfiable without the assertion, so its constraints cut off every path."""


type CoreFinding = AssertionInCore | AssertionNotInCore


class _FindingParams(TypedDict):
    #: The rule's assertions in the core, as their ``ASSERT`` lines. Empty when none is.
    in_core: list[str]


class _AnswerParams(_FindingParams):
    #: The analyst's report, formatted.
    analysis: str
    #: How many of the rule's other cores were not read.
    unread: int
    #: The diagnostic run.
    link: str


class _AnalystInputParams(_FindingParams):
    rule: str
    #: The conf the rule was reported vacuous under, as the prover reads it.
    conf: str
    #: The unit's own summaries, rendered as a tuning layer, if it added any.
    summaries: str | None
    harness: str
    core: str


_Finding = TypedTemplate[_FindingParams]("cvlr/vacuity_finding.j2")
_Answer = TypedTemplate[_AnswerParams]("cvlr/vacuity_answer.j2")
_AnalystInput = TypedTemplate[_AnalystInputParams]("cvlr/vacuity_input.j2")


def _in_core(finding: CoreFinding) -> list[str]:
    match finding:
        case AssertionInCore(lines=lines):
            return list(lines)
        case AssertionNotInCore():
            return []


def analyst_input(
    *,
    rule: str,
    finding: CoreFinding,
    core: str,
    harness: str,
    conf: Conf,
    summaries: tuple[SummaryDirective, ...],
) -> str:
    """The message the analyst starts from: the finding, the conf, the unit's summaries, the
    harness and the core."""
    return _AnalystInput.bind({
        "rule": rule,
        "in_core": _in_core(finding),
        "conf": dump_conf(conf).rstrip("\n"),
        "summaries": render_layer(summaries).rstrip("\n") if summaries else None,
        "harness": harness,
        "core": core,
    }).render_to(load_jinja_template)


def render_finding(finding: CoreFinding) -> str:
    """What ``finding`` means and where to look next, on its own."""
    return _Finding.bind({"in_core": _in_core(finding)}).render_to(load_jinja_template)


def render_answer(finding: CoreFinding, analysis: str, *, unread: int, link: str) -> str:
    """``explain_vacuity``'s answer: what ``finding`` means and where to look next, which the
    analyst is told too, then the analyst's report."""
    return _Answer.bind({
        "in_core": _in_core(finding),
        "analysis": analysis,
        "unread": unread,
        "link": link,
    }).render_to(load_jinja_template)


def core_finding(core: str) -> CoreFinding:
    """Whether ``core`` — an ``UnsatCoreTAC`` dump — includes the rule's own assertion."""
    lines = tuple(
        found[0].splitlines()[0].strip()
        for found in _CORE_ASSERT.finditer(core)
        if _USER_ASSERT_META in found[0]
    )
    return AssertionInCore(lines) if lines else AssertionNotInCore()


@dataclass(frozen=True)
class RuleCore:
    """The one core analyzed out of those a run wrote for a rule."""

    core: str
    finding: CoreFinding
    #: How many of the rule's other cores were not read.
    unread: int


def rule_core(cores: Sequence[str]) -> RuleCore | None:
    """The core to analyze, out of every core the run wrote for the rule.

    The Prover writes ``-numOfUnsatCores`` (default 1) minimal cores per checked program, each a
    different core of the same proof, numbered from 0. ``-unsatCoresForAllAsserts`` does not add
    cores; it keeps the Prover's own assertions in the analysis rather than trivializing them. A
    core without the rule's assertion settles :func:`core_finding`'s question: the constraints in
    it are unsatisfiable on their own. So it is preferred. A core with the assertion is only
    evidence, since another minimal core of the same proof may do without it.

    That holds only while every core is of the same check. It is: without ``multi_assert_check``,
    which :data:`~composer.spec.cvlr.conf.BASE_CONF` does not set, the Prover checks all of a rule's
    assertions as one subrule, ``<rule>-Assertions``. With it, each assertion and the Prover's own
    checks would be separate programs, and their cores could not be compared like this.
    """
    if not cores:
        return None
    unread = len(cores) - 1
    findings = [(core, core_finding(core)) for core in cores]
    core, finding = next(
        ((core, finding) for core, finding in findings if isinstance(finding, AssertionNotInCore)),
        findings[0],
    )
    return RuleCore(core=core, finding=finding, unread=unread)


class VacuityMitigation(BaseModel):
    config_changes: list[tuple[str, str]] = Field(
        description="If the fix is a change to the prover configuration, the keys and values to "
        "set. Only `loop_iter`, `optimistic_loop`, `recursion_bound` and `optimistic_recursion` "
        "are the author's to change."
    )


class VacuityAnalysis(BaseModel):
    """The shape of :class:`sanity_analyzer.analysis.SanityAnalysisResult`, for a CVLR rule."""

    issue_type: str = Field(
        description='Category of the cause, like "Rule Assumptions", "Handler Always Fails", '
        '"Model Assumptions", "Prover Configuration", or "Not a Contradiction".'
    )
    mitigation_options: list[VacuityMitigation] = Field(
        description="Fixes expressible as configuration changes, and only those the core shows are "
        "needed — not contingencies. Empty when the fix is of another form, which is the usual case."
    )
    short_summary: str = Field(description="A short summary of the issue and possible fixes.")
    root_cause: str = Field(
        description="""Explanation of the root cause of the issue of the form:
[Brief title describing the main issue]
[2-3 sentence summary of what keeps every execution from reaching the end of the rule]"""
    )
    detailed_analysis: str = Field(
        description="""Textual analysis giving more details about the issue in the form:
### 1. **The Problematic Constraint Sequence**
[Trace through the [in UC] commands, naming the Rust each comes from]

### 2. **Why No Execution Reaches the End of the Rule**
[Explain the contradiction, or, when the assertion is in the core, what after it cuts the path off]"""
    )
    solution: str = Field(
        description="""Explanation of how to solve the issue of the form:
## Solution: [Title of the recommended fix]
[Detailed explanation of how to fix the issue, including:]
- Rule changes if needed
- `loop_iter` / `optimistic_loop` / `recursion_bound` / `optimistic_recursion` changes, with the rationale for each value
- Summaries, or changes to how the program is compiled for verification, if needed"""
    )

    def format(self) -> str:
        return format_core_analysis("Vacuity Analysis", self)


class _VacuityInput(FlowInput, RoughDraftState, VFSState):
    pass


class _VacuityST(MessagesState, RoughDraftState, VFSState):
    result: NotRequired[VacuityAnalysis]


_CompiledVacuityGraph = CompiledStateGraph[_VacuityST, None, _VacuityInput, Any]


def _wrote_draft(s: _VacuityST, _: object) -> str | None:
    if not s.get("drafted"):
        return "You must write a rough draft before delivering your analysis"
    return None


@dataclass(frozen=True)
class VacuityAnalyzer:
    """The compiled analyzer graph plus how a call into it is run."""

    graph: _CompiledVacuityGraph
    recursion_limit: int

    async def explain(
        self,
        *,
        rule: str,
        finding: CoreFinding,
        core: str,
        harness: str,
        conf: Conf,
        summaries: tuple[SummaryDirective, ...],
        vfs: dict[str, str],
        within_tool: str | None,
    ) -> VacuityAnalysis:
        """``vfs`` is the unit's edits to the program, which the analyzer's source tools read
        through: the core is of the edited program. ``summaries`` are the unit's own, which the
        run applied on top of the starting ones."""
        state = await run_to_completion(
            graph=self.graph,
            context=None,
            description=f"Vacuity analysis: {rule}",
            thread_id=uniq_thread_id("cvlr-vacuity"),
            recursion_limit=self.recursion_limit,
            input=_VacuityInput(
                input=[
                    analyst_input(
                        rule=rule,
                        finding=finding,
                        core=core,
                        harness=harness,
                        conf=conf,
                        summaries=summaries,
                    )
                ],
                drafted=False,
                memory=None,
                vfs=vfs,
            ),
            within_tool=within_tool,
        )
        assert "result" in state
        return state["result"]


def vacuity_analyzer(
    models: ModelProvider, tools: tuple[BaseTool, ...], *, recursion_limit: int
) -> VacuityAnalyzer:
    """The analyzer, reading the program through ``tools``. The harness is given to it inline.

    ``tools`` are the author's own source and reference tools: the analyzer has to map core commands
    back to the same Rust the author reads, and to the CVLR crates the harness calls into. The source
    tools must read the VFS from the calling graph's state, as
    :attr:`~composer.spec.source.live_explorer.LiveEditTools.read_tools` do, since the unit's overlay
    is seeded into the analyzer's state. Not ``LiveEditTools.explorer`` or ``doc_tool``: those key a
    cache by the state's ``version_history``, which the analyzer does not have.

    On the heavy tier, as the counterexample analysis is: tracing a core back to the assumption that
    cuts off every path is reasoning, not retrieval.
    """
    graph = (
        bind_standard(models.builder_heavy(), _VacuityST, validator=_wrote_draft)
        .with_input(_VacuityInput)
        .with_tools(tools)
        .with_tools(get_rough_draft_tools(_VacuityST))
        .with_sys_prompt_template("cvlr_vacuity_system_prompt.j2")
        .with_initial_prompt_template("cvlr_vacuity_prompt.j2")
        .compile_async()
    )
    return VacuityAnalyzer(graph=graph, recursion_limit=recursion_limit)
