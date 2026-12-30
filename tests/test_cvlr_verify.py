"""``verify_rules``, driven as the author calls it.

No cargo and no Prover: the build, the section read, the conf write, and the
submission are stand-ins. The stamp is the digest of the draft and its markings. A submission
holds the build permit until the job's link arrives, and not through the cloud
job.
"""

import asyncio
import dataclasses
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from langchain_core.messages import AIMessage, ToolMessage
from prover_output_utility.models import JobStatus

from composer.authoring.state import (
    SkippedProperty,
    check_completion,
    checked_digest,
)
from composer.cargo.sbf import Built, SbfRun
from composer.cargo.session import CompileFailed
from composer.diagnostics.timing import RunSummary, install_run_summary
from composer.prover.conf import SelectRules
from composer.prover.core import JobFailed, ProverFailure, ProverReport, RunFailed
from composer.prover.results import OUT_OF_RESOURCES, ErrorAlert
from composer.prover.ptypes import (
    Counterexample,
    GeneratedKind,
    IncompleteCheck,
    RulePath,
    RuleResult,
    UnknownKind,
    UserAssertion,
)
from composer.prover.results import AlertReport, UnreadableAlertReport
from composer.spec.cvlr import verify as verify_mod
from composer.spec.cvlr.conf import TunableConf
from composer.spec.cvlr.env_paths import PathDialect
from composer.spec.cvlr.externals import ExternalWarnings
from composer.spec.cvlr.harness import HarnessModule
from composer.spec.cvlr.manifest import ManifestCorrupt, ManifestMissing
from composer.spec.cvlr.prover import Checked, Submission, SubmissionFailed
from composer.spec.cvlr.state import (
    FEEDBACK,
    PROVER_STAMPER,
    PROVER_VALIDATION_KEY,
    feedback_stamper,
    tuning_history,
)
from composer.spec.cvlr.tree import ProjectSource, SharedTree
from composer.spec.cvlr.tuning import SummaryDirective, TuningFiles
from composer.spec.cvlr.verify import (
    BuildPermit,
    CargoCheck,
    CexAnalysis,
    ExplainVacuity,
    HarnessTarget,
    AuthorModel,
    CexAnalysis,
    StagedUnit,
    VerifyDeps,
    VerifyRules,
    gate_tools,
)

pytestmark = pytest.mark.asyncio

_DRAFT = "#[rule]\nfn rule_a() {}\n#[rule]\nfn rule_b() {}\n"
_LINK = "https://prover.certora.com/jobStatus/1/abc"
_LOOP = IncompleteCheck(
    GeneratedKind.LOOP_UNWINDING, "Unwinding condition in a loop. Try increasing the unwinding bound."
)
_BUILT = SbfRun(duration_ms=1, verdict=Built(manifest=SimpleNamespace(artifact=Path("/w/prog.so"))), confined=True)  # type: ignore[arg-type]


def _checked(
    *pairs: tuple[str, str],
    incomplete: dict[str, IncompleteCheck] | None = None,
    alerts: AlertReport | UnreadableAlertReport | None = None,
) -> Checked:
    report = ProverReport(
        raw_rule_status={RulePath(name): status for name, status in pairs},  # type: ignore[misc]
        result_str="rules",
        link=_LINK,
        certora_run_stdout="",
        incomplete={RulePath(name): check for name, check in (incomplete or {}).items()},
        **({} if alerts is None else {"alerts": alerts}),
    )
    return Checked(build=_BUILT, report=report)


@dataclasses.dataclass
class _Gate:
    """The gate's stand-ins. Each test replaces what it is about."""

    deps: VerifyDeps
    build: SbfRun = _BUILT
    names: set[str] | Exception = dataclasses.field(default_factory=lambda: {"rule_a", "rule_b"})
    outcome: Any = dataclasses.field(default_factory=lambda: _checked(("rule_a", "VERIFIED"), ("rule_b", "VERIFIED")))
    written: list[Submission] = dataclasses.field(default_factory=list)

    state: dict[str, Any] = dataclasses.field(default_factory=lambda: {
        "messages": [],
        "skipped": [],
        "expected_failures": {},
        "summaries": [],
        "vfs": {},
        "version_history": [],
        "prover_settings": TunableConf(),
        "validations": {},
        "required_validations": [PROVER_VALIDATION_KEY],
        "expected_failures": {},
        "property_rules": [],
        "rule_subjects": [],
        "failed": None,
        "budget_curtailed": False,
    })

    async def verify(self, draft: str | None = _DRAFT) -> Any:
        state = {**self.state, "curr_spec": draft}
        tool = VerifyRules.bind(self.deps).as_tool("verify_rules")
        return await tool.ainvoke(
            {"name": tool.name, "args": {"state": state}, "id": "tc", "type": "tool_call"}
        )

    @property
    def sem(self) -> asyncio.Semaphore:
        return self.deps.target.build_sem


def _target(tmp_path: Path) -> HarnessTarget:
    return HarnessTarget(
        session=SimpleNamespace(workdir=tmp_path),  # type: ignore[arg-type]
        package="p",
        package_root=tmp_path,
        tuning=TuningFiles(envs_dir=tmp_path / "envs", dialect=PathDialect(), unit="deposits"),
        unit=HarnessModule("deposits"),
        tree=SharedTree(pristine=tmp_path / "project", root=tmp_path / "build", source=ProjectSource(roots=())),
        build_sem=asyncio.Semaphore(1),
    )


def _bound_model() -> AuthorModel:
    """Bound to a stand-in: the handler is built before every submission, and the submission is
    a stand-in too, so nothing calls the model."""
    model = AuthorModel()
    model.bind(SimpleNamespace(), lambda block: block)  # type: ignore[arg-type]
    return model


@pytest.fixture
def gate(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> _Gate:
    install_run_summary(RunSummary())
    g = _Gate(
        VerifyDeps(
            target=_target(tmp_path),
            submission=Submission(manifest_path=Path("p/Cargo.toml"), stem="unit", msg="m"),
            submission_dir=tmp_path / "submissions",
            prover_opts=None,  # type: ignore[arg-type]
            analysis=CexAnalysis(store=None, model=_bound_model()),  # type: ignore[arg-type]
        )
    )

    async def stage(self, _draft, _summaries, _overlay):
        assert g.sem.locked(), "staged outside the build permit"
        return StagedUnit(self, g.deps.target)

    async def build(_session, _submission):
        return g.build

    def names(_so):
        if isinstance(g.names, Exception):
            raise g.names
        return g.names

    async def write(_session, submission, *, into):
        g.written.append(submission)
        return into / "unit.conf"

    async def run_submission(*_args, **_kwargs):
        return g.outcome

    monkeypatch.setattr(BuildPermit, "stage", stage)
    monkeypatch.setattr(verify_mod, "build_for_submission", build)
    monkeypatch.setattr(verify_mod, "rule_names_in_elf", names)
    monkeypatch.setattr(verify_mod, "write_submission", write)
    monkeypatch.setattr(verify_mod, "run_submission", run_submission)
    return g


def _text(out: Any) -> str:
    return out.content if isinstance(out, ToolMessage) else out.update["messages"][0].content


async def test_every_listed_rule_verified_stamps_the_draft(gate: _Gate):
    out = await gate.verify()

    state = {**gate.state, "curr_spec": _DRAFT}
    assert out.update["validations"] == {
        PROVER_VALIDATION_KEY: checked_digest(state, tuning_history(state))  # type: ignore[arg-type]
    }
    assert out.update["last_verdicts"].link == _LINK
    assert "stamped" in _text(out)


async def test_the_conf_names_the_section_and_selects_the_units_feature_and_settings(gate: _Gate):
    """The section, not the draft, names the rules. The submission default is only `certora`,
    which compiles the unit's module out. The settings are the unit's current ones."""
    gate.state["prover_settings"] = TunableConf(loop_iter=4)
    gate.names = {"rule_balance_conserved", "rule_only_authority_withdraws"}
    gate.outcome = _checked()

    await gate.verify()

    [submission] = gate.written
    assert submission.rules == SelectRules(("rule_balance_conserved", "rule_only_authority_withdraws"))
    assert submission.features == ("certora", "certora_unit_deposits")
    assert submission.settings == TunableConf(loop_iter=4)


@pytest.mark.parametrize(
    ("outcome", "said"),
    [
        pytest.param(
            _checked(("rule_a", "VERIFIED"), ("rule_b", "VIOLATED")),
            "are not marked as expected failures: rule_b.",
            id="a rule failed",
        ),
        pytest.param(_checked(("rule_a", "VERIFIED")), "No verdict came back for: rule_b.", id="a rule has no verdict"),
    ],
)
async def test_a_listed_rule_that_did_not_verify_does_not_stamp(gate: _Gate, outcome: Checked, said: str):
    gate.outcome = outcome

    out = await gate.verify()

    assert "validations" not in out.update
    assert out.update["last_verdicts"].link == _LINK
    assert said in _text(out)


async def test_a_rule_stopped_by_the_provers_own_assertion_is_reported_apart(gate: _Gate):
    """A loop bound is the prover's limit, not a finding about the program."""
    gate.outcome = _checked(("rule_a", "VERIFIED"), ("rule_b", "VIOLATED"), incomplete={"rule_b": _LOOP})

    out = await gate.verify()

    assert "validations" not in out.update
    assert f"rule_b: {_LOOP.assertion}" in _text(out)
    assert "### K4. A loop the bound does not finish" in _text(out)


async def test_a_kind_this_version_does_not_know_does_not_stamp_when_marked(gate: _Gate):
    gate.state["expected_failures"] = {"rule_b": "the program underflows"}
    new = IncompleteCheck(UnknownKind("someKindAddedLater"), "a bound the Prover added later")
    gate.outcome = _checked(("rule_a", "VERIFIED"), ("rule_b", "VIOLATED"), incomplete={"rule_b": new})

    out = await gate.verify()

    assert "validations" not in out.update
    assert "rule_b: a bound the Prover added later" in _text(out)


async def test_a_limit_without_advice_of_its_own_is_reported_by_its_message(gate: _Gate):
    cpi = IncompleteCheck(GeneratedKind.UNRESOLVED_CPI, "CPI call could not be resolved")
    gate.outcome = _checked(("rule_a", "VERIFIED"), ("rule_b", "VIOLATED"), incomplete={"rule_b": cpi})

    out = await gate.verify()

    assert "validations" not in out.update
    assert "rule_b: CPI call could not be resolved" in _text(out)
    assert "### K4. A loop the bound does not finish" not in _text(out)


async def test_a_rule_marked_before_its_first_run_is_stamped_by_that_run(gate: _Gate):
    """A defect found by tracing the program needs no run before the marking."""
    gate.state["expected_failures"] = {"rule_b": "the program underflows"}
    gate.outcome = _checked(("rule_a", "VERIFIED"), ("rule_b", "VIOLATED"))

    out = await gate.verify()

    assert "validations" in out.update
    assert "not marked as expected failures" not in _text(out)


async def test_a_marked_rule_that_fails_is_to_be_checked_against_its_marking(gate: _Gate):
    """The run may violate the assertion for a reason other than the one the marking gives."""
    gate.state["expected_failures"] = {"rule_b": "the program underflows"}
    gate.outcome = _checked(("rule_a", "VIOLATED"), ("rule_b", "VIOLATED"))

    out = await gate.verify()

    assert "marked as expected failures and failed their property: rule_b." in _text(out)
    assert "not marked as expected failures: rule_a." in _text(out)


@pytest.mark.parametrize(
    "outcome",
    [
        pytest.param(_checked(("rule_a", "VERIFIED"), ("rule_b", "VERIFIED")), id="verified"),
        pytest.param(_checked(("rule_a", "VERIFIED"), ("rule_b", "TIMEOUT")), id="no verdict"),
        pytest.param(
            _checked(("rule_a", "VERIFIED"), ("rule_b", "VIOLATED"), incomplete={"rule_b": _LOOP}),
            id="stopped by the prover's own assertion",
        ),
    ],
)
async def test_a_marked_rule_that_did_not_fail_its_property_has_no_counterexample_to_check(
    gate: _Gate, outcome: Checked
):
    gate.state["expected_failures"] = {"rule_b": "the program underflows"}
    gate.outcome = outcome

    assert "failed their property: rule_b" not in _text(await gate.verify())


async def test_a_marked_rule_stopped_by_the_provers_own_assertion_does_not_stamp(gate: _Gate):
    gate.state["expected_failures"] = {"rule_b": "the program underflows"}
    gate.outcome = _checked(
        ("rule_a", "VERIFIED"),
        ("rule_b", "VIOLATED"),
        incomplete={"rule_b": _LOOP},
    )

    out = await gate.verify()

    assert "validations" not in out.update
    assert "expect_rule_failure does not account for" in _text(out)


async def test_a_timeout_is_not_excused_by_a_marking(gate: _Gate):
    gate.state["expected_failures"] = {"rule_b": "the program underflows"}
    gate.outcome = _checked(("rule_a", "VERIFIED"), ("rule_b", "TIMEOUT"))

    out = await gate.verify()

    assert "validations" not in out.update
    assert "rule_b" in _text(out)
    assert "not marked as expected failures" not in _text(out)


async def test_unreadable_symbols_are_said_rather_than_left_as_a_match(gate: _Gate):
    gate.state["summaries"] = [SummaryDirective(pattern="^foo$", why="formatting", types=("r0:num",))]

    out = await gate.verify()

    assert "could not be read" in _text(out)
    assert "stamped" in _text(out)


async def test_only_the_external_function_alerts_are_reported(gate: _Gate):
    warning = "The following functions are neither inlined nor summarized. [solana_program::program::invoke]"
    gate.outcome = _checked(
        ("rule_a", "VERIFIED"),
        ("rule_b", "VERIFIED"),
        alerts=AlertReport((warning, "an unrelated alert", warning)),
    )

    out = await gate.verify()

    assert "solana_program::program::invoke" in _text(out)
    assert "an unrelated alert" not in _text(out)
    assert out.update["last_verdicts"].external_functions == ExternalWarnings((warning,))


async def test_the_external_functions_that_may_write_are_reported_first(gate: _Gate):
    """An external sort leaves its slice arbitrary, so a rule about sortedness can fail where the
    program is correct. Listed among drop glue and error formatting, the sort is easy to miss."""
    sort = "core::slice::sort::shared::smallsort::insertion_sort_shift_left_0"
    drop = "core::ptr::drop_in_place<solana_account_info::AccountInfo>"
    fmt = "<anchor_lang::error::ErrorCode as core::fmt::Display>::fmt"
    warning = f"The following functions are neither inlined nor summarized. [{fmt}, {drop}, {sort}]"
    gate.outcome = _checked(
        ("rule_a", "VERIFIED"), ("rule_b", "VERIFIED"), alerts=AlertReport((warning,))
    )

    note = _text(await gate.verify())

    writes = note.index("may write through their arguments")
    assert writes < note.index(sort) < note.index("Drop glue") < note.index(drop) < note.index(fmt)
    assert "may write everything its pointer arguments reach" in note


async def test_every_external_function_reaches_the_note(gate: _Gate):
    names = (
        "core::panicking::assert_failed",
        "<anchor_lang::error::ProgramErrorWithOrigin as core::cmp::PartialEq>::eq",
        "sol_try_find_program_address",
    )
    listed = f"The following functions are neither inlined nor summarized. [{', '.join(names)}]"
    odd = "The following functions are neither inlined nor summarized, but the list moved"
    gate.outcome = _checked(
        ("rule_a", "VERIFIED"), ("rule_b", "VERIFIED"), alerts=AlertReport((listed, odd))
    )

    note = _text(await gate.verify())

    assert all(name in note for name in names)
    assert odd in note
    assert note.index("Panics") < note.index(names[0])


async def test_an_unreadable_alert_report_is_not_reported_as_no_externals(gate: _Gate):
    gate.outcome = _checked(
        ("rule_a", "VERIFIED"),
        ("rule_b", "VERIFIED"),
        alerts=UnreadableAlertReport(),
    )

    out = await gate.verify()

    assert "could not be read" in _text(out)
    assert out.update["last_verdicts"].external_functions == UnreadableAlertReport()


async def test_a_marked_rule_that_verified_does_not_stamp(gate: _Gate):
    """The marking claims a defect this run did not show, so the draft is not ready to publish."""
    gate.state["expected_failures"] = {"rule_b": "the program underflows"}

    out = await gate.verify()

    assert "validations" not in out.update
    assert "marked as expected failures but VERIFIED: rule_b" in _text(out)
    assert "did not reach a property verdict" not in _text(out)


async def test_a_submission_without_results_does_not_stamp(gate: _Gate):
    gate.outcome = SubmissionFailed(build=_BUILT, failure=RunFailed("the cloud job failed"))

    out = await gate.verify()

    assert "cloud job failed" in _text(out)
    assert "validations" not in out.update
    assert not gate.sem.locked()


_HALTED = JobFailed(JobStatus.HALTED, "L")
_TIMED_OUT = JobFailed(JobStatus.FAILED, "L", (ErrorAlert(OUT_OF_RESOURCES, "global timeout"),))
_CRASHED = JobFailed(JobStatus.FAILED, "L", (ErrorAlert("General", "NullPointerException"),))


@pytest.mark.parametrize(
    ("failure", "pushed"),
    [
        pytest.param(_HALTED, True, id="halted"),
        pytest.param(_TIMED_OUT, True, id="out-of-resources"),
        pytest.param(_CRASHED, False, id="crashed"),
        pytest.param(RunFailed("certoraRun raised"), False, id="run-failed"),
    ],
)
async def test_a_job_that_hit_its_limit_with_no_verdicts_gets_the_halted_job_recipe(
    gate: _Gate, failure: ProverFailure, pushed: bool
):
    """The common way a job halts is with no verdicts at all, so this is where K9 is needed most."""
    gate.outcome = SubmissionFailed(build=_BUILT, failure=failure)

    out = await gate.verify()

    assert failure.render() in _text(out)
    assert ("### K9." in _text(out)) is pushed


@pytest.mark.parametrize(
    ("build", "names", "said"),
    [
        pytest.param(
            SbfRun(duration_ms=1, verdict=CompileFailed(diagnostics="error[E0425]: cannot find", exit_code=1), confined=True),
            set(),
            "E0425",
            id="rejected build",
        ),
        pytest.param(_BUILT, ManifestMissing("no section"), "no `.cvlr_rules` section", id="missing section"),
        pytest.param(_BUILT, ManifestCorrupt("bad record", offset=12), "offset 12", id="corrupt section"),
        pytest.param(_BUILT, set(), "nothing to submit", id="empty section"),
    ],
)
async def test_nothing_is_written_or_stamped_and_the_permit_is_freed(
    gate: _Gate, build: SbfRun, names: set[str] | Exception, said: str
):
    gate.build, gate.names = build, names

    out = await gate.verify()

    assert said in _text(out)
    assert "nothing was submitted" in _text(out).lower() or "nothing to submit" in _text(out)
    assert gate.written == []
    assert not gate.sem.locked()


async def test_no_draft_is_not_submitted(gate: _Gate):
    out = await gate.verify(None)

    assert _text(out) == "No harness written yet — put a draft first."


async def test_the_permit_is_held_until_the_upload_and_not_through_the_cloud_job(
    gate: _Gate, monkeypatch: pytest.MonkeyPatch
):
    uploaded, cloud_done = asyncio.Event(), asyncio.Event()
    held_during_local_phase: list[bool] = []

    async def run_submission(_prepared, *, callbacks, **_kwargs):
        held_during_local_phase.append(gate.sem.locked())
        await callbacks.on_prover_link(_LINK)
        uploaded.set()
        await cloud_done.wait()
        return gate.outcome

    monkeypatch.setattr(verify_mod, "run_submission", run_submission)

    first = asyncio.create_task(gate.verify())
    await uploaded.wait()

    assert held_during_local_phase == [True], "a sibling could replace the .so being uploaded"
    # The job is still in the cloud, and a sibling can build now.
    async with asyncio.timeout(1):
        async with gate.deps.target.build_slot():
            pass

    cloud_done.set()
    assert "stamped" in _text(await first)
    assert not gate.sem.locked()


async def test_releasing_a_permit_twice_releases_it_once(tmp_path: Path):
    """Releasing twice must not leave an extra permit for another unit to take."""
    target = _target(tmp_path)
    sem = target.build_sem
    permit = BuildPermit(target)
    await permit.acquire()
    permit.release()
    permit.release()
    await sem.acquire()
    assert sem.locked(), "the semaphore was over-released"


async def test_a_released_permit_does_not_stage(tmp_path: Path):
    """A submission releases its permit at upload. A sibling may be building by then."""
    async with _target(tmp_path).build_slot() as permit:
        permit.release()
        with pytest.raises(RuntimeError):
            await permit.stage("// draft\n", (), {})


async def test_a_released_permit_does_not_build(tmp_path: Path):
    """What staging returned keeps no build alive past the permit."""
    target = _target(tmp_path)
    async with target.build_slot() as permit:
        staged = StagedUnit(permit, target)
        permit.release()
        with pytest.raises(RuntimeError):
            await staged.check()


async def test_a_marking_after_the_run_stamps_without_another_submission(gate: _Gate):
    gate.outcome = _checked(("rule_a", "VERIFIED"), ("rule_b", "VIOLATED"))
    first = await gate.verify()
    gate.state["last_verdicts"] = first.update["last_verdicts"]
    gate.state["expected_failures"] = {"rule_b": "the program underflows"}

    out = await gate.verify()

    state = {**gate.state, "curr_spec": _DRAFT}
    assert out.update["validations"] == {
        PROVER_VALIDATION_KEY: checked_digest(state, tuning_history(state))  # type: ignore[arg-type]
    }
    assert "nothing was submitted" in _text(out)
    assert len(gate.written) == 1


async def test_a_skip_recorded_beside_the_run_stales_only_the_judges_stamp(gate: _Gate):
    """A run checks the same rules whichever properties are skipped, so its stamp holds and the
    next ``verify_rules`` submits nothing. The judge accepted the skips, so its stamp goes stale."""
    gate.outcome = _checked(("rule_a", "VERIFIED"), ("rule_b", "VERIFIED"))
    first = await gate.verify()
    stamped = {**gate.state, "curr_spec": _DRAFT, "validations": first.update["validations"]}
    stamped["validations"] |= feedback_stamper(stamped, tuning_history(stamped))  # type: ignore[arg-type]
    skipped = {
        **stamped,
        "skipped": [SkippedProperty(property_title="fee_is_bounded", reason="times out alone")],
    }
    history = tuning_history(skipped)

    prover_only = {**skipped, "required_validations": [PROVER_VALIDATION_KEY]}
    judge_only = {**skipped, "required_validations": [FEEDBACK]}
    assert check_completion(prover_only, [PROVER_STAMPER], history) is None  # type: ignore[arg-type]
    assert check_completion(judge_only, [feedback_stamper], history) is not None  # type: ignore[arg-type]

    gate.state["last_verdicts"] = first.update["last_verdicts"]
    gate.state["skipped"] = skipped["skipped"]
    out = await gate.verify()

    assert "nothing was submitted" in _text(out)
    assert len(gate.written) == 1


async def test_a_marking_of_a_rule_the_build_did_not_list_does_not_stamp(gate: _Gate):
    """A rule marked and then renamed leaves a claim about the program with no rule behind it."""
    gate.state["expected_failures"] = {"rule_renamed": "the program underflows"}
    first = await gate.verify()
    assert "validations" not in first.update
    assert "name no rule the build listed" in _text(first) and "rule_renamed" in _text(first)

    # The rules are the same until the draft changes, so running it again would not help.
    gate.state["last_verdicts"] = first.update["last_verdicts"]
    again = await gate.verify()
    assert "rule_renamed" in (again if isinstance(again, str) else _text(again))
    assert len(gate.written) == 1

    gate.state["expected_failures"] = {}
    assert "stamped" in _text(await gate.verify())
    assert len(gate.written) == 1


@pytest.mark.parametrize(
    ("tool", "other"),
    [
        (VerifyRules, "put_harness"),
        (CargoCheck, "put_harness"),
        (ExplainVacuity, "put_harness"),
        (ExplainVacuity, "verify_rules"),
    ],
)
async def test_a_gate_tool_is_refused_in_one_turn_with_a_change_to_what_it_reads(gate: _Gate, tool, other):
    calls = [{"name": other, "args": {}, "id": "c0"}]
    state = {**gate.state, "curr_spec": _DRAFT, "messages": [AIMessage(content="", tool_calls=calls)]}
    fields = {"rule": "rule_a"} if tool is ExplainVacuity else {}
    answer = await tool(state=state, tool_call_id="tc", **fields).run()
    assert isinstance(answer, str) and f"same turn as `{other}`" in answer


async def test_a_draft_edited_since_the_run_is_submitted_again(gate: _Gate):
    gate.outcome = _checked(("rule_a", "VERIFIED"), ("rule_b", "VIOLATED"))
    first = await gate.verify()
    gate.state["last_verdicts"] = first.update["last_verdicts"]
    gate.state["expected_failures"] = {"rule_b": "the program underflows"}

    await gate.verify(_DRAFT + "// edited\n")

    assert len(gate.written) == 2


async def test_a_marked_incomplete_check_is_submitted_again(gate: _Gate):
    gate.outcome = _checked(
        ("rule_a", "VERIFIED"),
        ("rule_b", "VIOLATED"),
        incomplete={"rule_b": _LOOP},
    )
    first = await gate.verify()
    gate.state["last_verdicts"] = first.update["last_verdicts"]
    gate.state["expected_failures"] = {"rule_b": "the program underflows"}

    await gate.verify()

    assert len(gate.written) == 2
