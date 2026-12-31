"""The gate tools.

``cargo_check`` compiles the draft on the host and is not a stamp.
``verify_rules`` builds it for the chain, submits the rules the build listed,
and stamps the draft when every one of them is accounted for. A rule marked
as an expected failure is left out of that check. A build that fails
reports the compiler error and submits nothing
(:class:`~composer.spec.cvlr.prover.BuildRejected`).

On this backend a failing rule is often a finding: the property holds as
written and the program violates it. The marking records that claim.
"""

import asyncio
from dataclasses import dataclass, field, replace
import logging
from collections.abc import Awaitable, Callable, Collection, Container, Sequence
from contextlib import asynccontextmanager
from pathlib import Path
from typing import AsyncIterator, Mapping, TypedDict, override

from elftools.common.exceptions import ELFError
from langchain_core.messages import AIMessage
from langchain_core.tools import BaseTool
from prover_output_utility import ProverOutputAPI
from prover_output_utility.exceptions import ProverAPIError
from prover_output_utility.models import JobStatus
from pydantic import Field

from graphcore.graph import LLM, CacheManager, tool_return, tool_state_update
from graphcore.tools.schemas import (
    Command,
    WithAsyncDependencies,
    WithInjectedId,
    WithInjectedState,
)

from composer.cargo.features import CargoFeature
from composer.cargo.sbf import Built, SbfRun
from composer.cargo.session import CargoSession, CompileFailed, CompileRun, Compiled
from composer.cargo.symbols import SymbolsUnavailable, nearest, prover_function_names, unmatched
from composer.kb.kb_context import (
    CVLR_SOLANA_RECIPES,
    AlertSymptom,
    ErrorSymptom,
    GeneratedSymptom,
    JobSymptom,
    StatusSymptom,
    Symptom,
    TimeoutSymptom,
    pushed_recipes,
)
from composer.prover.core import (
    CexHandler,
    JobFailed,
    ProverFailure,
    ProverOptions,
    ProverReport,
    TrivialFanoutCexHandler,
    results_api_for,
)
from composer.prover.ptypes import (
    AnalysisErrorKind,
    GeneratedKind,
    IncompleteCheck,
    PropertyViolation,
    RuleResult,
    StatusCodes,
    classify_violation,
)
from composer.prover.accounting import RunAccounting
from composer.prover.results import (
    OUT_OF_RESOURCES,
    AlertReport,
    StaticAnalysis,
    UnreadableAlertReport,
)
from composer.prover.conf import SelectRules
from composer.spec.cvlr.conf import (
    DEFAULT_FEATURE,
    CollectUnsatCore,
    tunable_conf,
)
from composer.spec.cvlr.manifest import ManifestCorrupt, ManifestMissing, rule_names_in_elf
from composer.spec.cvlr.prover import (
    BuildRejected,
    Checked,
    CvlrOutcome,
    Prepared,
    Submission,
    SubmissionFailed,
    build_for_submission,
    run_submission,
    write_submission,
)
from composer.spec.cvlr.harness import HarnessModule
from composer.spec.cvlr.author_tools import AdjustProverConfig, SummarizeForProver
from composer.spec.cvlr.externals import (
    ExternalFunctions,
    ExternalWarnings,
    external_warnings,
    grouped,
)
from composer.spec.cvlr.scaffold import SPECS_DIR
from composer.spec.cvlr.state import (
    PROVER_STAMPER,
    CvlrGenerationState,
    LastVerdicts,
    tuning_history,
    checked_program_digest,
    run_of_this_draft,
)
from composer.spec.cvlr.tree import SharedTree, UnitEdits
from composer.spec.cvlr.tuning import SummaryDirective, TuningFiles
from composer.spec.gen_types import TypedTemplate
from composer.spec.source.munge.tool_names import COMMIT_EDIT, REVERT_TO_EDIT
from composer.spec.cvlr.vacuity import VacuityAnalyzer, render_answer, rule_core
from composer.spec.source.cex_capture import CexAnalysisStore
from composer.spec.source.report_prover import fetch_unsat_cores
from composer.spec.types import CheckName
from composer.templates.loader import load_jinja_template
from composer.ui.tool_display import tool_display

_log = logging.getLogger(__name__)


class _InertSummary(TypedDict):
    pattern: str
    suggestions: tuple[str, ...]


class _InertSummariesParams(TypedDict):
    #: How many directives the unit has, of which ``missed`` matched no symbol.
    total: int
    missed: list[_InertSummary]


_InertSummaries = TypedTemplate[_InertSummariesParams]("cvlr/inert_summaries.j2")


class _IncompleteRule(TypedDict):
    name: str
    assertion: str | None


class _VerdictsParams(TypedDict):
    """Each list holds sorted rule names, except where noted. An empty list leaves its note out."""

    #: Marked expected-to-fail, and verified.
    marked_verified: list[str]
    #: Marked expected-to-fail, and violated on their own assertion.
    marked_violated: list[str]
    #: Stopped on an assertion the Prover generated.
    incomplete: list[_IncompleteRule]
    #: The bodies of the recipes pushed on the kinds among ``incomplete`` and the codes of the
    #: run's errors, each once.
    recipes: list[str]
    #: Listed by the build, with no verdict in the report.
    unverdicted: list[str]
    #: Violated on their own assertion, unmarked.
    property_failures: list[str]
    #: Timed out, errored, failed sanity, or were skipped.
    unfinished: list[str]
    #: Runs in a row with a timed-out rule, ending with this one; 0 leaves the note out.
    timeout_streak: int
    stamped: bool


class _ExternalFunctionsParams(TypedDict):
    functions: ExternalFunctions


_Verdicts = TypedTemplate[_VerdictsParams]("cvlr/verdicts.j2")
_ExternalFunctions = TypedTemplate[_ExternalFunctionsParams]("cvlr/external_functions.j2")


class BuildPermit:
    """Held from staging until the prover reports the job link, or until the slot ends.

    Staging goes through the permit, so no draft is staged without it.
    """

    def __init__(self, target: "HarnessTarget") -> None:
        self._target = target
        self._held = False

    async def acquire(self) -> None:
        await self._target.build_sem.acquire()
        self._held = True

    def release(self) -> None:
        """A second call does nothing."""
        if self._held:
            self._held = False
            self._target.build_sem.release()

    async def stage(
        self,
        draft: str,
        summaries: Sequence[SummaryDirective] = (),
        overlay: Mapping[str, str] = {},
    ) -> "StagedUnit":
        """Write the draft, the summaries, and this unit's program edits into the tree.

        ``summaries`` is rewritten even when empty, so a dropped directive leaves
        the file the conf names. Returns what builds the staged unit.
        """
        self.require_held()
        target = self._target
        target.tuning.write(tuple(summaries))
        await target.tree.reconcile(
            target.unit.module,
            UnitEdits(module_path=target.module_path, draft=draft, overlay=overlay),
        )
        return StagedUnit(self, target)

    def require_held(self) -> None:
        if not self._held:
            raise RuntimeError("the build permit is not held")


class StagedUnit:
    """A unit's draft in the tree, under the permit that staged it.

    Every build of the draft goes through it, so none runs before staging or
    after the permit is released, and all of them run in the target's session.
    """

    def __init__(self, permit: BuildPermit, target: "HarnessTarget") -> None:
        self._permit = permit
        self._target = target

    async def check(self) -> CompileRun:
        """Compile on the host target."""
        self._permit.require_held()
        target = self._target
        return await target.session.check(
            manifest_dir=target.package_dir, features=target.features
        )

    async def check_without_the_unit(self) -> CompileRun:
        """Compile with the harness in and this unit's feature off, so that what its program edits
        gate on the feature takes the other half.

        Not the deployed build, which has the harness off too. Preflight compiled this feature set
        before any edit, so a failure here is an edit's doing.
        """
        self._permit.require_held()
        target = self._target
        return await target.session.check(
            manifest_dir=target.package_dir, features=(DEFAULT_FEATURE,)
        )

    async def build_for_submission(self, submission: Submission) -> SbfRun:
        self._permit.require_held()
        return await build_for_submission(self._target.session, submission)

    async def prepare(self, build: SbfRun, submission: Submission, *, into: Path) -> Prepared:
        """Write the conf that verifies ``build``, bound to the session that built it."""
        self._permit.require_held()
        session = self._target.session
        return Prepared(session, build, await write_submission(session, submission, into=into))


@dataclass(frozen=True)
class HarnessTarget:
    """Where a draft is staged so the crate compiles with it.

    Staging writes the file ``specs/mod.rs`` declares for :attr:`unit`
    (:meth:`composer.spec.cvlr.harness.CvlrArtifactStore.declare_modules`).
    Every unit shares ``tree`` and ``build_sem``.
    """

    session: CargoSession
    package: str
    package_root: Path
    tuning: TuningFiles
    #: The module name the tree keys edits by, and the cargo feature that selects
    #: this unit.
    unit: HarnessModule
    #: The run's one working copy, shared by every unit.
    tree: SharedTree
    #: Held across staging, the local cargo invocation, and, for a submission,
    #: the Prover's rebuild and upload. Released before the cloud job. A
    #: sibling's files are behind its own feature.
    build_sem: asyncio.Semaphore

    def __post_init__(self) -> None:
        # The conf names this file, including when the unit has no summaries yet.
        self.tuning.ensure_composite()

    @property
    def module_path(self) -> Path:
        return self.package_root / SPECS_DIR / self.unit.artifact_file

    @property
    def features(self) -> tuple[CargoFeature, ...]:
        """Features for every build of this unit: the harness, and this unit's module."""
        return (DEFAULT_FEATURE, self.unit.feature)

    @property
    def package_dir(self) -> Path:
        """The package directory relative to the session workdir.

        That relative path is how a build is told which package to compile.
        """
        return self.package_root.relative_to(self.session.workdir)

    @asynccontextmanager
    async def build_slot(self) -> AsyncIterator[BuildPermit]:
        """Serialize staging and the cargo invocation that follows it.

        Cargo's build-directory lock already serializes the builds. A build
        waiting on that lock still holds its sandbox grants, so the permit
        queues them here. A submission holds the permit longer
        (:func:`_stage_and_submit`).
        """
        permit = BuildPermit(self)
        await permit.acquire()
        try:
            yield permit
        finally:
            permit.release()


class _RunAccounting(RunAccounting):
    """Accounts for the run, and releases ``permit`` when the Prover reports the
    job's link, which is after the upload.

    Separate from :class:`_CaptureCallbacks` because a submission with no
    analysis store still spends prover time.
    """

    def __init__(self, permit: BuildPermit) -> None:
        super().__init__()
        self._permit = permit

    @override
    async def on_prover_link(self, link: str) -> None:
        self._permit.release()
        await super().on_prover_link(link)


class _CaptureCallbacks(_RunAccounting):
    """Stores analyses of violated rules for the report.

    The handler explains every violated rule to the author, including an
    unwound loop bound. This callback records evidence. An
    :class:`IncompleteCheck` is not evidence about the program. Recording one
    would let a later pass treat the prover's limit as a bug in the program.
    """

    def __init__(self, store: CexAnalysisStore, permit: BuildPermit) -> None:
        super().__init__(permit)
        self._store = store

    @override
    async def on_prover_result(self, results: dict[str, RuleResult]) -> None:
        # This run replaces analyses for the rules it covers. Clearing them
        # before the handler writes new ones keeps a rule that failed earlier
        # and passes now out of the report.
        await super().on_prover_result(results)
        for rule_name in {r.path.rule for r in results.values()}:
            try:
                await self._store.forget_rule(rule_name)
            except Exception:
                _log.exception("cvlr: failed to clear stale cex analyses for %s", rule_name)
        for result in results.values():
            if (untraced := result.untraced_violation) is None:
                continue
            try:
                await self._store.record_untraced(result.path, untraced)
            except Exception:
                _log.exception("cvlr: failed to capture the violation of %s", result.name)

    @override
    async def on_analysis_complete(self, rule: RuleResult, explanation: str) -> None:
        cex = rule.counterexample
        match PropertyViolation() if cex is None else classify_violation(cex):
            case IncompleteCheck(kind=kind):
                _log.info(
                    "cvlr: %s came back violated on an assertion the prover generated (%s), so it "
                    "is not recorded as evidence about the program",
                    rule.name,
                    kind,
                )
            case PropertyViolation():
                # A capture failure must not fail the run. The verdict is already in hand.
                try:
                    await self._store.record(rule.path, explanation, rule.cex_dump)
                except Exception:
                    _log.exception("cvlr: failed to capture cex analysis for %s", rule.name)


class AuthorModel:
    """The author's model, including the tools the author's graph binds.

    A counterexample analysis continues the author's conversation. It has to
    use the author's tools, system prompt, and settings. Those come first in
    the request, and a difference misses the provider's prompt cache.

    The graph binds the model when it is built, after the tools that need it
    exist. The author calls :meth:`bind` once the graph exists.
    """

    def __init__(self) -> None:
        self._bound: tuple[LLM, CacheManager] | None = None

    def bind(self, llm: LLM, cache_marker: CacheManager) -> None:
        """``cache_marker`` marks the end of the shared conversation, so that the analyses of one
        report read it from the cache instead of each writing it."""
        self._bound = (llm, cache_marker)

    def handler(self, state: CvlrGenerationState) -> CexHandler:
        if self._bound is None:
            raise RuntimeError("counterexample analysis ran before the author's graph was built")
        llm, cache_marker = self._bound
        return TrivialFanoutCexHandler(
            llm,
            state,
            summarization_threshold=None,
            cache_marker=cache_marker,
            instructions="cvlr/cex_instructions.j2",
        )


@dataclass(frozen=True)
class CexAnalysis:
    """Explains a violated rule and stores that explanation.

    Built per unit. The handler is built per call: it reads the author's
    current conversation, and it uses the author's model. It never summarizes
    the report: the author reads each error's ``[NNNN]`` text whole, and a
    violation may be a finding rather than something to fix.
    """

    store: CexAnalysisStore
    model: AuthorModel = field(default_factory=AuthorModel)

    def handler(self, state: CvlrGenerationState) -> CexHandler:
        return self.model.handler(state)

    def callbacks(self, permit: BuildPermit) -> "_CaptureCallbacks":
        return _CaptureCallbacks(self.store, permit)


@dataclass(frozen=True)
class VerifyDeps:
    """What ``verify_rules`` needs beyond the draft."""

    target: HarnessTarget
    submission: Submission
    #: The directory :func:`composer.spec.cvlr.prover.write_submission` writes into.
    #: Outside the tree. The confined build can write the tree, so the conf and
    #: the build script must not live there.
    submission_dir: Path
    prover_opts: ProverOptions
    analysis: CexAnalysis

    @property
    def unit_submission(self) -> Submission:
        """The unit's submission, compiling this unit's module.

        :attr:`HarnessTarget.features` is ``certora`` plus this unit's feature, the
        same set ``cargo_check`` builds with. The submission's own default is only
        ``certora``, and ``specs/mod.rs`` gates this unit's module on its feature,
        so a build that kept the default would compile the staged file out.
        """
        return replace(self.submission, features=self.target.features)

    def submission_for(self, state: CvlrGenerationState, rules: Sequence[str]) -> Submission:
        """The unit's submission, checking ``rules`` under the current prover settings.

        The settings come from state. A submission built earlier would send the old
        settings, while :func:`~composer.spec.cvlr.conf.conf_history` is what the
        stamp records.
        """
        return replace(
            self.unit_submission,
            rules=SelectRules(tuple(rules)),
            settings=state["prover_settings"],
        )


#: The share of a timed-out rule's branching or nonlinear operations, in percent, at which one
#: function is taken to be where its time goes. Provisional: in the klend timeouts on record, the
#: 256-bit division inside a `uint_types` stand-in held 44–65 % and the handler logic the rules
#: were about at most 28 %, one program and a handful of correlated jobs. Placed near the low edge
#: of that gap because a recipe sent in vain costs a few KB of text and one missed costs prover
#: rounds. The timeout log line below is what to move it by.
DOMINANT_SHARE = 40


#: The base-2 exponent of a timed-out rule's path count at or below which, with no dominant function
#: and some nonlinear operations, the rule is taken to be held by a small nonlinear core: a proof to
#: split (recipe K17) rather than paths to cut. Provisional, from klend's timeouts: the rules a lemma
#: split then verified stood at 2^15-2^44 paths with 8-28 nonlinear operations, the handler-level
#: rules a stand-in was the lever for at 2^117 and up, and a rule that a mock took from 2^84 to 2^27
#: sat between. A rule with none times out on its memory, not its arithmetic: klend's
#: loss-socialization and farm rules at 2^50-2^65 paths had none, and chains of 200-2000 memory
#: updates, and no lemma split applied to them.
FEW_PATHS_LOG2 = 64


#: Runs in a row with a timed-out rule before the verdict note says to stop restating: the first
#: draft and two restatements. In the vault tutorial's cloud run (5bb6e2c7) the author restated the
#: same handler-level rules through ten more timed-out runs.
TIMEOUT_STREAK_WARNING = 3


def timeout_streak(status: Mapping[str, StatusCodes], previous: LastVerdicts | None) -> int:
    """How many runs in a row, ending with this one, had a rule time out."""
    if "TIMEOUT" not in status.values():
        return 0
    return (previous.timeout_streak if previous is not None else 0) + 1


def symptoms(report: ProverReport) -> set[Symptom]:
    """What in ``report`` a recipe can be pushed on."""
    found: set[Symptom] = {
        GeneratedSymptom(generated=check.kind)
        for check in report.incomplete.values()
        if isinstance(check.kind, GeneratedKind)
    }
    found |= {
        ErrorSymptom(error=message.code)
        for messages in report.errors.values()
        for message in messages
        if isinstance(message.code, AnalysisErrorKind)
    }
    if isinstance(report.alerts, AlertReport):
        found |= {
            AlertSymptom(alert=message.code)
            for message in report.alerts.analysis_messages()
            if isinstance(message.code, AnalysisErrorKind)
        }
    if "SANITY_FAILED" in report.raw_rule_status.values():
        found.add(StatusSymptom(status="SANITY_FAILED"))
    if not report.halted and "TIMEOUT" in report.raw_rule_status.values():
        found.add(StatusSymptom(status="TIMEOUT"))
    if any(isinstance(stats.phase, StaticAnalysis) for stats in report.statistics.values()):
        found.add(TimeoutSymptom(timeout="static analysis"))
    for path, stats in report.statistics.items():
        dominant = stats.top_share is not None and stats.top_share >= DOMINANT_SHARE
        if dominant:
            found.add(TimeoutSymptom(timeout="dominant function"))
        elif (
            not report.halted
            and not isinstance(stats.phase, StaticAnalysis)
            and (log2 := stats.path_count_log2) is not None
            and log2 <= FEW_PATHS_LOG2
            and stats.nonlinear_ops != 0
        ):
            found.add(TimeoutSymptom(timeout="few paths"))
        # Read back after a benchmark to move DOMINANT_SHARE: which timeouts were told, and at
        # what share, against whether a stand-in for that function then cleared them.
        _log.info(
            "cvlr timeout statistics: rule=%s top_share=%s dominant=%s: %s",
            path.pprint(), stats.top_share, dominant, stats.render(),
        )
    if report.halted:
        found.add(JobSymptom(job="halted"))
    return found


def failure_symptoms(failure: ProverFailure) -> set[Symptom]:
    """What in a run with no report a recipe can be pushed on."""
    match failure:
        case JobFailed(status=status, alerts=alerts) if status is JobStatus.HALTED or any(
            alert.type == OUT_OF_RESOURCES for alert in alerts
        ):
            return {JobSymptom(job="halted")}
        case _:
            return set()


def _verdicts_note(
    status: Mapping[str, StatusCodes],
    incomplete: Mapping[str, IncompleteCheck],
    expected_failures: Container[str],
    unexcused: Sequence[str],
    unverdicted: list[str],
    *,
    symptoms: Collection[Symptom] = (),
    stamped: bool,
    timeout_streak: int = 0,
) -> str:
    """The author's notes on this run's verdicts, or an empty string when there are none."""
    ordered = sorted(incomplete.items())
    return _Verdicts.bind({
        "timeout_streak": timeout_streak if timeout_streak >= TIMEOUT_STREAK_WARNING else 0,
        "marked_verified": [name for name in unexcused if status[name] == "VERIFIED"],
        "marked_violated": sorted(
            name
            for name, code in status.items()
            if name in expected_failures and code == "VIOLATED" and name not in incomplete
        ),
        "incomplete": [{"name": name, "assertion": stopped.assertion} for name, stopped in ordered],
        "recipes": pushed_recipes(CVLR_SOLANA_RECIPES, symptoms),
        "unverdicted": unverdicted,
        "property_failures": [
            name for name in unexcused if status[name] == "VIOLATED" and name not in incomplete
        ],
        "unfinished": [
            name for name in unexcused if status[name] not in ("VERIFIED", "VIOLATED")
        ],
        "stamped": stamped,
    }).render_to(load_jinja_template).strip()


def externals_note(warnings: ExternalWarnings) -> str | None:
    """Text for the author about functions this run treated as external, or None.

    Not a gate. The starting configuration leaves most platform code external, and the author
    cannot add inlining directives. The note leads with the functions that may write through
    their arguments, since a rule over what they write reads arbitrary values. It tells the author
    how to summarize one that writes less, and, where the program's own code makes the call, how
    to bound the value with a stand-in.

    Inlining that platform code is often worse. Stake activation loops once
    per epoch over a sysvar, in ``f64``, and the rule comes back vacuous on
    the unwinding assertion.
    """
    if not warnings.messages:
        return None
    _log.info("prover treated functions as external:\n%s", "\n".join(warnings.messages))
    return _ExternalFunctions.bind({"functions": grouped(warnings)}).render_to(
        load_jinja_template
    )


def analysis_alerts_note(report: ProverReport) -> str | None:
    """The coded alerts no rule's errors carry, for the author, or None.

    A Prover that raises one of those codes as a warning encodes the rules anyway, so the code is
    in no rule's errors and the author would not otherwise see it.
    """
    if not isinstance(report.alerts, AlertReport):
        return None
    in_errors = {message.code for messages in report.errors.values() for message in messages}
    warned = [m.text for m in report.alerts.analysis_messages() if m.code not in in_errors]
    if not warned:
        return None
    return "The Prover also warned, for this job as a whole:\n" + "\n".join(warned)


async def inert_summaries_note(directives: tuple[str, ...], artifact: Path) -> str | None:
    """A note when a summary directive matches no function in ``artifact``, or when the names
    cannot be read.

    A summary is a regex over demangled names. One that matches nothing changes nothing, and the
    prover reports no diagnostic. A symbol the compiler inlined away is absent from the build, so
    no spelling of it matches.

    Returns None when there is nothing to check or every directive matched. An unreadable symbol
    table is a sentence, not silence: silence reads as every directive matching.
    """
    if not directives:
        return None
    try:
        symbols = await prover_function_names(artifact)
    except (SymbolsUnavailable, ELFError, OSError):
        _log.warning("could not read symbols to check summary directives", exc_info=True)
        return (
            "The build's function names could not be read, so summary directives "
            "were not checked against them."
        )
    missed = unmatched(directives, symbols)
    if not missed:
        return None
    return _InertSummaries.bind({
        "total": len(directives),
        "missed": [
            {"pattern": pattern, "suggestions": nearest(pattern, symbols)} for pattern in missed
        ],
    }).render_to(load_jinja_template)


def unaccounted(
    status: Mapping[str, StatusCodes],
    expected_failures: Mapping[CheckName, str],
    incomplete: Container[str],
) -> list[str]:
    """Rules whose verdict does not match what the markings say.

    An unmarked rule is accounted for when it verified. A marked rule is
    accounted for when it is ``VIOLATED`` on its own assertion. An incomplete
    check, a timeout, an error, a sanity failure, and a skip stay unaccounted,
    and so does a marked rule that verified.
    """

    def accounted(name: str, code: StatusCodes) -> bool:
        if name in expected_failures:
            return code == "VIOLATED" and name not in incomplete
        return code == "VERIFIED"

    # The names reach the author's notes; sorted, they read the same whatever order the report gave.
    return sorted(name for name, code in status.items() if not accounted(name, code))


def accounted_for(last: LastVerdicts, expected_failures: Mapping[CheckName, str]) -> bool:
    """Whether every rule the build listed has a verdict the markings account for, and every marking
    is of a rule it listed."""
    return (
        not last.unverdicted
        and not unaccounted(last.status, expected_failures, last.incomplete)
        and not stray_markings(last.rules, expected_failures)
    )


def stray_markings(
    rules: Collection[str], expected_failures: Mapping[CheckName, str]
) -> list[str]:
    """Markings that name no rule the build listed: one renamed or removed since, or a misspelling.

    Each would be published as a claim that the program is defective, with no rule behind it.
    """
    return sorted(expected_failures.keys() - set(rules))


def _stray_note(stray: Sequence[str]) -> str:
    return (
        "These markings name no rule the build listed, so this draft cannot be stamped: "
        f"{', '.join(stray)}. Withdraw each with `expect_rule_passage`, and mark the rule again "
        "under its current name if it is still expected to fail."
    )


def _unverdicted(declared: Sequence[str], status: Mapping[str, StatusCodes]) -> list[str]:
    """Rules the build listed that the report gave no verdict for.

    The verdict roll-up only sees rules the report names. A missing rule would
    otherwise leave "every rule is accounted for" true.
    """
    return sorted(set(declared) - status.keys())


#: The author's tools whose result changes what a gate tool stages, submits or judges: the draft,
#: the program's edits, the summaries, the prover settings, the markings and the skips.
CHANGES_WHAT_IS_CHECKED = frozenset({
    "put_harness",
    COMMIT_EDIT,
    REVERT_TO_EDIT,
    "summarize_for_prover",
    "adjust_prover_config",
    "expect_rule_failure",
    "expect_rule_passage",
    "record_skip",
    "unskip_property",
})


def batched_with_a_change(
    state: CvlrGenerationState, tool: str, changes: frozenset[str]
) -> str | None:
    """The refusal for ``tool`` called in the same turn as one of ``changes``, the tools that change
    what it reads, or ``None``.

    Every call in one turn runs against the state the turn started from, concurrently. Run anyway,
    ``tool`` would read the draft from before the change and report on it as the current one.
    """
    messages = state["messages"]
    if not messages or not isinstance(last := messages[-1], AIMessage):
        return None
    changing = sorted({call["name"] for call in last.tool_calls} & changes)
    if not changing:
        return None
    named = ", ".join(f"`{name}`" for name in changing)
    return (
        f"`{tool}` was not run: it was called in the same turn as {named}. The calls in one "
        f"turn all start from the state before any of them, so `{tool}` would have read the "
        f"draft without that change. Call `{tool}` again in a turn of its own."
    )


@tool_display("Compiling the harness", "Compile")
class CargoCheck(
    WithInjectedState[CvlrGenerationState],
    WithInjectedId,
    WithAsyncDependencies[Command | str, HarnessTarget],
):
    """Compile the current draft against the program, for the chain's target, without building.

    Takes seconds and does not submit a job. Call it after every edit. It
    catches an unknown macro, a wrong signature, or a misused derive before a
    prover run.

    It does not catch errors only the chain build reports. It does not replace
    ``verify_rules``.
    """

    @override
    async def run(self) -> Command | str:
        if (refusal := batched_with_a_change(self.state, "cargo_check", CHANGES_WHAT_IS_CHECKED)) is not None:
            return refusal
        draft = self.state["curr_spec"]
        if draft is None:
            return "No harness written yet — put a draft first."
        with self.tool_deps() as target:
            async with target.build_slot() as permit:
                staged = await permit.stage(draft, self.state["summaries"], self.state["vfs"])
                run = await staged.check()
        match run.verdict:
            case Compiled():
                return tool_return(
                    self.tool_call_id,
                    f"Compiled in {run.duration_ms}ms.",
                )
            case CompileFailed(diagnostics=diagnostics):
                return tool_return(
                    self.tool_call_id,
                    f"Does not compile:\n{diagnostics}",
                )


def _unread(err: ManifestMissing | ManifestCorrupt) -> str:
    """What the author is told when the built ``.so`` did not list its rules."""
    if isinstance(err, ManifestMissing):
        return (
            "The .so has no `.cvlr_rules` section, so the rules were not listed. "
            "Nothing was submitted."
        )
    if err.offset is None:
        return "The `.cvlr_rules` section could not be read. Nothing was submitted."
    return (
        f"The `.cvlr_rules` section could not be read at offset {err.offset}. "
        "Nothing was submitted."
    )


async def _stage_and_submit(
    deps: VerifyDeps,
    state: CvlrGenerationState,
    draft: str,
    submission: Submission,
    *,
    accounting: Callable[[BuildPermit], _RunAccounting],
    tool_call_id: str,
    choose: Callable[[set[str], Path], Awaitable[Submission | Command | str]] | None = None,
    analyze: bool = True,
) -> CvlrOutcome | Command | str:
    """Stage ``draft`` with the unit's summaries and edits, build it, and submit what ``choose`` returns.

    ``choose`` sees the rule names in the ``.so``, and the ``.so`` itself, which it
    may read only until it returns. It returns the submission to write, or the
    answer to give instead. An answer, or a missing or unreadable
    section, writes no conf.

    Every SBF build of the crate writes the same ``.so``. ``run_submission``
    rebuilds it into the shared target directory and uploads it. A sibling's
    build in between would replace that ``.so`` with one built for the
    sibling's feature (:func:`composer.spec.cvlr.prover.prepare_submission`).
    The build permit is held from staging until the job's link arrives, after
    the upload, or until ``run_submission`` returns without a link. The
    prover's rebuild happens under that permit, so it lists the same rules and
    the section is not read again.

    The cloud job is not covered. A sibling that stages during it compiles
    behind its own feature.

    When ``analyze`` is true, the counterexample handler is built from
    ``deps.analysis`` after the conf is written, immediately before
    :func:`run_submission`. Building it reads the author's model, so a run that
    returns earlier never builds one. ``explain_vacuity`` passes false: that
    job reads an unsat core, and a violated rule is rendered as its status.
    """
    async with deps.target.build_slot() as permit:
        staged = await permit.stage(draft, state["summaries"], state["vfs"])
        build = await staged.build_for_submission(submission)
        if not isinstance(build.verdict, Built):
            return BuildRejected(build)
        artifact = build.verdict.manifest.artifact
        try:
            names = rule_names_in_elf(artifact)
        except ManifestCorrupt as err:
            # The offset, not the section. A bad record's payload is not a log line.
            _log.warning("could not read .cvlr_rules in %s at offset %s", artifact, err.offset)
            return _unread(err)
        except ManifestMissing as err:
            return _unread(err)
        chosen = (
            await choose(names, artifact)
            if choose is not None
            else _submission_for_listed(submission, names)
        )
        if not isinstance(chosen, Submission):
            return chosen
        prepared = await staged.prepare(build, chosen, into=deps.submission_dir)
        outcome = await run_submission(
            prepared,
            prover_opts=deps.prover_opts,
            callbacks=accounting(permit),
            cex=deps.analysis.handler(state) if analyze else None,
            tool_call_id=tool_call_id,
        )
    return outcome


def _submission_for_listed(submission: Submission, names: set[str]) -> Submission | str:
    """``submission`` narrowed to ``names``, or a note that there is nothing to send.

    Callers that already know which rules to check pass their own ``choose``.
    This is the one used when they do not.
    """
    if not names:
        return (
            "The build listed no rules, so nothing was submitted. A rule is a `#[rule]` "
            "function or a `cvlr_rules!` invocation."
        )
    return replace(submission, rules=SelectRules(tuple(names)))


@tool_display("Running the Solana Prover", "Prover")
class VerifyRules(
    WithInjectedState[CvlrGenerationState],
    WithInjectedId,
    WithAsyncDependencies[Command | str, VerifyDeps],
):
    """Build the program with the harness and check its rules with the Certora Solana Prover.

    This takes minutes and spends prover time. Get ``cargo_check`` green first.
    When every rule the build listed is accounted for, it stamps that draft.

    A failing rule is not always a bad rule. If it exposes a real defect, mark
    it with ``expect_rule_failure`` and say why. Marked rules are excluded from
    this gate, so a run can finish with a real violation still in it. When the
    last run of this same draft is accounted for under the current markings,
    the draft is stamped and nothing is submitted.
    """

    @override
    async def run(self) -> Command | str:
        if (refusal := batched_with_a_change(self.state, VERIFY_TOOL, CHANGES_WHAT_IS_CHECKED)) is not None:
            return refusal
        draft = self.state["curr_spec"]
        if draft is None:
            return "No harness written yet — put a draft first."
        history = tuning_history(self.state)
        last = run_of_this_draft(self.state)
        if last is not None:
            if stray := stray_markings(last.rules, self.state["expected_failures"]):
                return _stray_note(stray)
            if not last.rules:
                return self._nothing_to_submit()
        if last is not None and accounted_for(last, self.state["expected_failures"]):
            return tool_state_update(
                self.tool_call_id,
                "The last prover run of this draft is accounted for under the current markings, "
                "so nothing was submitted. This draft is stamped.",
                validations=PROVER_STAMPER(self.state, history),
            )
        with self.tool_deps() as deps:
            listed: list[str] = []
            inert: str | None = None

            async def choose(names: set[str], artifact: Path) -> Submission | Command | str:
                nonlocal inert
                listed[:] = sorted(names)
                if not names:
                    return self._nothing_to_submit()
                inert = await self._inert_summaries(artifact)
                # A conf with no `rule` entry makes the cloud job end in FAILED, with no
                # report. The section holds only this unit's rules: the build enables only
                # this unit's feature.
                return deps.submission_for(self.state, listed)

            outcome = await _stage_and_submit(
                deps,
                self.state,
                draft,
                deps.unit_submission,
                accounting=deps.analysis.callbacks,
                tool_call_id=self.tool_call_id,
                choose=choose,
            )
            if not isinstance(outcome, (BuildRejected, SubmissionFailed, Checked)):
                return outcome
            return await self._report(outcome, deps, declared=tuple(listed), inert=inert)

    def _nothing_to_submit(self) -> Command | str:
        """The build listed no rules.

        This tool does not know the batch, so it cannot tell whether every
        property is skipped. If nothing is skipped, the draft is unfinished and
        is not stamped. Otherwise the prover gate is satisfied: there is nothing
        to submit. ``result`` still requires every property to be skipped or
        mapped to a listed rule, and the judge still has to accept the skips. The empty list is stored with the stamp, so publish sees a
        listing rather than a draft that was never built.
        """
        if not self.state["skipped"]:
            return (
                "The build listed no rules and no property is skipped, so there is nothing to "
                "submit. A rule is a `#[rule]` function or a `cvlr_rules!` invocation."
            )
        if stray := stray_markings((), self.state["expected_failures"]):
            return _stray_note(stray)
        history = tuning_history(self.state)
        return tool_state_update(
            self.tool_call_id,
            "The build listed no rules, so nothing was submitted, and the prover gate is "
            "satisfied. Publishing this needs every property in the batch skipped: `result` "
            "refuses one that is neither skipped nor mapped to a rule. The judge still has to "
            "accept your skip reasons, so make each one name what blocked it.",
            validations=PROVER_STAMPER(self.state, history),
            last_verdicts=LastVerdicts(
                status={},
                incomplete=[],
                unverdicted=[],
                checked=checked_program_digest(self.state),
                rules=(),
                link=None,
                external_functions=ExternalWarnings(),
            ),
        )

    async def _inert_summaries(self, artifact: Path) -> str | None:
        directives = tuple(d.pattern for d in self.state["summaries"])
        if not directives:
            return None
        return await inert_summaries_note(directives, artifact)

    async def _report(
        self,
        outcome: CvlrOutcome,
        deps: VerifyDeps,
        *,
        declared: Sequence[str],
        inert: str | None,
    ) -> Command | str:
        expected = self.state["expected_failures"]
        match outcome:
            case BuildRejected():
                return tool_return(self.tool_call_id, _build_failure(outcome))
            case SubmissionFailed(failure=failure):
                said = [f"The prover run did not produce results: {failure.render()}"]
                if inert is not None:
                    said.append(inert)
                said.extend(pushed_recipes(CVLR_SOLANA_RECIPES, failure_symptoms(failure)))
                return tool_return(self.tool_call_id, "\n\n".join(said))
            case Checked(report=report):
                status = report.rule_outcomes()
                incomplete = {path.rule: check for path, check in report.incomplete.items()}
                unverdicted = _unverdicted(declared, status)
                externals: ExternalWarnings | UnreadableAlertReport
                match report.alerts:
                    case UnreadableAlertReport() as unreadable:
                        externals = unreadable
                        externals_said = (
                            "The alert report could not be read, so the functions this run "
                            "treated as external are unknown."
                        )
                    case AlertReport() as alerts:
                        externals = external_warnings(alerts)
                        externals_said = externals_note(externals)
                last = LastVerdicts(
                    status=status,
                    incomplete=sorted(incomplete),
                    unverdicted=unverdicted,
                    checked=checked_program_digest(self.state),
                    rules=tuple(sorted(declared)),
                    link=report.link,
                    external_functions=externals,
                    timeout_streak=timeout_streak(status, self.state.get("last_verdicts")),
                )
                stamped = accounted_for(last, expected)
                lines = [report.result_str]
                if inert is not None:
                    lines.append(inert)
                if (warned := analysis_alerts_note(report)) is not None:
                    lines.append(warned)
                note = _verdicts_note(
                    status,
                    incomplete,
                    expected,
                    unaccounted(status, expected, incomplete),
                    unverdicted,
                    symptoms=symptoms(report),
                    stamped=stamped,
                    timeout_streak=last.timeout_streak,
                )
                if note:
                    lines.append(note)
                if stray := stray_markings(last.rules, expected):
                    lines.append(_stray_note(stray))
                if externals_said is not None:
                    lines.append(externals_said)
                validations = {}
                if stamped:
                    validations = {
                        "validations": PROVER_STAMPER(self.state, tuning_history(self.state))
                    }
                return tool_state_update(
                    self.tool_call_id,
                    "\n\n".join(lines),
                    last_verdicts=last,
                    **validations,
                )


def _build_failure(rejected: BuildRejected) -> str:
    # Nothing was submitted. The message is the compiler's text from the verdict. Only a failed
    # build has any. Both tiers report a failure as `CompileFailed`.
    verdict = rejected.build.verdict
    said = (
        verdict.diagnostics if isinstance(verdict, CompileFailed) else "no diagnostics were captured"
    )
    return f"The chain build failed, so nothing was submitted:\n{said}"


@dataclass(frozen=True)
class VacuityDeps:
    """What ``explain_vacuity`` needs beyond the gate's own dependencies."""

    verify: VerifyDeps
    analyzer: VacuityAnalyzer
    #: Deferred because constructing the client logs in.
    results: Callable[[], ProverOutputAPI]


@tool_display(lambda p: f"Explaining why `{p['rule']}` is vacuous", "Vacuity")
class ExplainVacuity(
    WithInjectedState[CvlrGenerationState],
    WithInjectedId,
    WithAsyncDependencies[str, VacuityDeps],
):
    """Explain why a rule ``verify_rules`` reported vacuous (``SANITY_FAILED``).

    Reruns that one rule of your current draft with the vacuity check off and unsat cores on — about
    as long as an ordinary run — and has an analyst read the core against your harness and the
    program. The answer starts with whether the rule's own assertion is in the core, and what that
    says about where to look.

    Use it on a rule that came back ``SANITY_FAILED``, before changing the rule. It stamps nothing.
    """

    rule: str = Field(
        description="The name of the rule in your draft: a `#[rule]` function, or one `cvlr_rules!` "
        "generates."
    )

    @override
    async def run(self) -> str:
        if (refusal := batched_with_a_change(self.state, "explain_vacuity", CHANGES_WHAT_IS_CHECKED | {VERIFY_TOOL})) is not None:
            return refusal
        draft = self.state["curr_spec"]
        if draft is None:
            return "No harness written yet — put a draft first."
        last = run_of_this_draft(self.state)
        if last is None:
            return (
                "verify_rules has not run this draft under its current summaries, edits and "
                "settings, so there is no vacuity verdict to explain. Run verify_rules first."
            )
        match last.status.get(self.rule):
            case "SANITY_FAILED":
                pass
            case None:
                return (
                    f"The last verify_rules run gave no verdict for `{self.rule}`. explain_vacuity "
                    "explains a rule that run reported SANITY_FAILED."
                )
            case status:
                return (
                    f"The last verify_rules run reported `{self.rule}` {status}, not "
                    "SANITY_FAILED, so there is no vacuity to explain."
                )
        with self.tool_deps() as deps:
            verify = deps.verify
            submission = replace(
                verify.submission_for(self.state, (self.rule,)),
                purpose=CollectUnsatCore(),
                # Its own conf file: the unit's is part of the deliverable.
                stem=f"{verify.submission.stem}_unsat_core",
                msg=f"{verify.submission.msg} - unsat core: {self.rule}",
            )

            async def choose(names: set[str], _artifact: Path) -> Submission | str:
                # The `.so` just built, not a list stored from an earlier run.
                # A draft edited since that run is not judged against its names.
                if self.rule not in names:
                    listed = ", ".join(sorted(names)) or "none"
                    return f"The build listed no rule `{self.rule}`. It listed: {listed}."
                return submission

            outcome = await _stage_and_submit(
                verify,
                self.state,
                draft,
                submission,
                accounting=_RunAccounting,
                tool_call_id=self.tool_call_id,
                analyze=False,
                choose=choose,
            )
            if not isinstance(outcome, (BuildRejected, SubmissionFailed, Checked)):
                assert isinstance(outcome, str)
                return outcome
            match outcome:
                case BuildRejected():
                    return _build_failure(outcome)
                case SubmissionFailed(failure=failure):
                    return f"The diagnostic run did not produce results: {failure.render()}"
                case Checked(report=report):
                    pass
            match report.rule_outcomes().get(self.rule):
                case None:
                    return (
                        f"The diagnostic run's report does not name `{self.rule}`, so there is no "
                        f"verdict for it and no unsat core to read. The run: {report.link}"
                    )
                case "VERIFIED":
                    pass
                case status:
                    return (
                        f"With the vacuity check off, `{self.rule}` did not verify ({status}), so "
                        "there is no proof and no unsat core to read. Run verify_rules and read "
                        f"what it reports for the rule. The diagnostic run: {report.link}"
                    )
            try:
                cores = await asyncio.to_thread(
                    lambda: fetch_unsat_cores(deps.results(), report.link, self.rule)
                )
            except (ProverAPIError, OSError) as err:
                _log.warning(
                    "explain_vacuity: reading the cores of %s failed", report.link, exc_info=True
                )
                return (
                    f"`{self.rule}` verified with the vacuity check off, but its unsat core could "
                    f"not be read ({err}), so there is nothing to analyze. The run: {report.link}"
                )
            chosen = rule_core(cores)
            if chosen is None:
                return (
                    f"`{self.rule}` verified with the vacuity check off, but the run wrote no unsat "
                    f"core for it, so there is nothing to analyze. The run: {report.link}"
                )
            finding = chosen.finding
            analysis = await deps.analyzer.explain(
                rule=self.rule,
                finding=finding,
                core=chosen.core,
                harness=draft,
                conf=tunable_conf(self.state["prover_settings"]),
                summaries=tuple(self.state["summaries"]),
                vfs=self.state["vfs"],
                within_tool=self.tool_call_id,
            )
            return render_answer(
                finding, analysis.format(), unread=chosen.unread, link=report.link
            )


#: The tool that submits the draft to the prover: what a focused author's give-up gate counts.
VERIFY_TOOL = "verify_rules"


def gate_tools(
    target: HarnessTarget, deps: VerifyDeps, analyzer: VacuityAnalyzer
) -> list[BaseTool]:
    """The gate tools, and the tool that changes what they check.

    No tool here edits the program. The author gets ``code_editor`` and the
    edit-history tools, bound with the rest of its tools.
    """
    return [
        CargoCheck.bind(target).as_tool("cargo_check"),
        VerifyRules.bind(deps).as_tool(VERIFY_TOOL),
        ExplainVacuity.bind(
            VacuityDeps(deps, analyzer, lambda: results_api_for(deps.prover_opts))
        ).as_tool("explain_vacuity"),
        SummarizeForProver.bind(target.tuning).as_tool("summarize_for_prover"),
        AdjustProverConfig.as_tool("adjust_prover_config"),
    ]
