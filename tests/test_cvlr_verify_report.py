"""A draft stamps when every rule it declares is accounted for.

No cargo and no Prover. The report is a stand-in, and the stamp is the digest
of the draft and its markings.
"""

from pathlib import Path
from types import SimpleNamespace

import pytest

from composer.authoring.state import checked_digest
from composer.cargo.sbf import Built, SbfRun
from composer.cargo.session import CompileFailed
from composer.prover.core import ProverReport, RunFailed, _report_without_analysis
from composer.prover.ptypes import (
    Counterexample,
    GeneratedKind,
    IncompleteCheck,
    RulePath,
    RuleResult,
    UserAssertion,
)
from composer.spec.cvlr.conf import TunableConf
from composer.spec.cvlr.prover import BuildRejected, Checked, SubmissionFailed
from composer.spec.cvlr.state import PROVER_VALIDATION_KEY, tuning_history
from composer.spec.cvlr.tuning import SummaryDirective
from composer.spec.cvlr.verify import VerifyRules

_DRAFT = "#[rule]\nfn rule_a() {}\n#[rule]\nfn rule_b() {}\n"
_LINK = "https://prover.certora.com/jobStatus/1/abc"


def _state(draft: str | None = _DRAFT) -> dict:
    return {
        "messages": [],
        "curr_spec": draft,
        "skipped": [],
        "expected_failures": {},
        "summaries": [],
        "vfs": {},
        "version_history": [],
        "prover_settings": TunableConf(),
        "validations": {},
        "required_validations": [PROVER_VALIDATION_KEY],
        "property_rules": [],
        "rule_subjects": [],
        "failed": None,
        "budget_curtailed": False,
    }


def _tool(draft: str | None = _DRAFT) -> VerifyRules:
    return VerifyRules(state=_state(draft), tool_call_id="tc")  # type: ignore[arg-type]


def _deps(chain: str = "solana"):
    """All ``_report`` reads off its deps: the chain, which picks the recipes it attaches."""
    return SimpleNamespace(target=SimpleNamespace(chain=chain))


def _report(
    *pairs: tuple[str, str], incomplete: dict[str, IncompleteCheck] | None = None
) -> ProverReport:
    return ProverReport(
        raw_rule_status={RulePath(name): status for name, status in pairs},  # type: ignore[misc]
        result_str="rules",
        link=_LINK,
        certora_run_stdout="",
        incomplete={RulePath(name): check for name, check in (incomplete or {}).items()},
    )


@pytest.mark.asyncio
async def test_every_declared_rule_verified_stamps_the_draft():
    tool = _tool()
    out = await tool._report(
        Checked(build=None, report=_report(("rule_a", "VERIFIED"), ("rule_b", "VERIFIED"))),  # type: ignore[arg-type]
        _deps(),  # type: ignore[arg-type]
        declared=("rule_a", "rule_b"),
    )

    history = tuning_history(tool.state)  # type: ignore[arg-type]
    assert out.update["validations"] == {
        PROVER_VALIDATION_KEY: checked_digest(tool.state, history)  # type: ignore[arg-type]
    }
    assert out.update["prover_link"] == _LINK
    assert "stamped" in out.update["messages"][0].content
    assert out.update["last_verdicts"].rules == ("rule_a", "rule_b")


@pytest.mark.asyncio
async def test_a_failing_rule_does_not_stamp():
    out = await _tool()._report(
        Checked(build=None, report=_report(("rule_a", "VERIFIED"), ("rule_b", "VIOLATED"))),  # type: ignore[arg-type]
        _deps(),  # type: ignore[arg-type]
        declared=("rule_a", "rule_b"),
    )

    assert "validations" not in out.update
    assert out.update["prover_link"] == _LINK
    assert "rule_b" in out.update["messages"][0].content


@pytest.mark.asyncio
async def test_a_missing_verdict_does_not_stamp():
    out = await _tool()._report(
        Checked(build=None, report=_report(("rule_a", "VERIFIED"))),  # type: ignore[arg-type]
        _deps(),  # type: ignore[arg-type]
        declared=("rule_a", "rule_b"),
    )

    assert "validations" not in out.update
    assert "rule_b" in out.update["messages"][0].content


@pytest.mark.asyncio
async def test_a_rejected_build_reports_the_compiler_and_does_not_stamp():
    rejected = BuildRejected(
        build=SimpleNamespace(verdict=CompileFailed(diagnostics="error[E0425]: cannot find", exit_code=1))  # type: ignore[arg-type]
    )

    out = await _tool()._report(rejected, _deps(), declared=("rule_a",))  # type: ignore[arg-type]

    assert "E0425" in out.update["messages"][0].content
    assert "validations" not in out.update


@pytest.mark.asyncio
async def test_a_rule_stopped_by_the_provers_own_assertion_is_reported_apart():
    """A loop bound is the prover's limit, not a finding about the program."""
    assertion = "Unwinding condition in a loop. Try increasing the unwinding bound."
    out = await _tool()._report(
        Checked(
            build=None,  # type: ignore[arg-type]
            report=_report(
                ("rule_a", "VERIFIED"),
                ("rule_b", "VIOLATED"),
                incomplete={"rule_b": IncompleteCheck(GeneratedKind.LOOP_UNWINDING, assertion)},
            ),
        ),
        _deps(),  # type: ignore[arg-type]
        declared=("rule_a", "rule_b"),
    )

    assert "validations" not in out.update
    assert f"rule_b: {assertion}" in out.update["messages"][0].content
    assert out.update["last_verdicts"].incomplete == ["rule_b"]


@pytest.mark.asyncio
async def test_a_submission_without_results_does_not_stamp():
    out = await _tool()._report(
        SubmissionFailed(build=None, failure=RunFailed("the cloud job failed")),  # type: ignore[arg-type]
        _deps(),  # type: ignore[arg-type]
        declared=("rule_a",),
    )

    assert "cloud job failed" in out.update["messages"][0].content
    assert "validations" not in out.update


@pytest.mark.asyncio
async def test_unreadable_symbols_are_said_rather_than_left_as_a_match():
    tool = _tool()
    tool.state["summaries"] = [SummaryDirective(pattern="^foo$", why="formatting", types=("r0:num",))]
    build = SbfRun(
        duration_ms=1,
        verdict=Built(manifest=SimpleNamespace(artifact=Path("/nonexistent/prog.so"))),  # type: ignore[arg-type]
        confined=True,
    )

    out = await tool._report(
        Checked(build=build, report=_report(("rule_a", "VERIFIED"), ("rule_b", "VERIFIED"))),
        _deps(),  # type: ignore[arg-type]
        declared=("rule_a", "rule_b"),
    )

    content = out.update["messages"][0].content
    assert "could not be read" in content
    assert "stamped" in content


@pytest.mark.asyncio
async def test_no_draft_is_not_submitted():
    out = await _tool(None).run()

    assert out == "No harness written yet — put a draft first."


def test_a_report_without_analysis_leaves_out_the_counterexample():
    """A dump per violated rule would flood the context of whoever reads the report."""
    violated = RuleResult(
        path=RulePath(rule="rule_b"),
        counterexample=Counterexample(trace="<the-whole-trace/>", origin=UserAssertion()),
        status="VIOLATED",
    )
    assert _report_without_analysis([violated]) == "rule_b: VIOLATED"


_FRAME_WARNING = (
    '[6002] Function "kamino_lending::request_elevation_group" uses at least 4400 bytes of stack, '
    "more than the 4096-byte frame it was compiled for, and it passes arguments on the stack "
    "(rule_a, rule_b)"
)


def _warned_report(**overrides) -> ProverReport:
    from composer.prover.results import AlertReport

    report = _report(("rule_a", "VERIFIED"), ("rule_b", "VERIFIED"))
    report.alerts = AlertReport((_FRAME_WARNING, _FRAME_WARNING, "an uncoded alert"))
    for name, value in overrides.items():
        setattr(report, name, value)
    return report


def test_a_coded_alert_is_read_once_and_an_uncoded_one_is_not():
    from composer.prover.ptypes import AnalysisErrorKind
    from composer.prover.results import AlertReport

    messages = AlertReport((_FRAME_WARNING, _FRAME_WARNING, "an uncoded alert")).analysis_messages()
    assert [m.code for m in messages] == [AnalysisErrorKind.STACK_FRAME_OVERFLOW]


def test_a_frame_warning_with_every_rule_verified_pushes_k19():
    from composer.kb.kb_context import CVLR_RECIPES, AlertSymptom, recipes_pushed_on
    from composer.prover.ptypes import AnalysisErrorKind
    from composer.spec.cvlr.verify import symptoms

    found = symptoms(_warned_report())
    assert AlertSymptom(alert=AnalysisErrorKind.STACK_FRAME_OVERFLOW) in found
    assert [r.id for r in recipes_pushed_on(CVLR_RECIPES, found)] == ["K19"]


@pytest.mark.asyncio
async def test_a_frame_warning_reaches_the_author_with_its_recipe():
    out = await _tool()._report(
        Checked(build=None, report=_warned_report()),  # type: ignore[arg-type]
        _deps(),  # type: ignore[arg-type]
        declared=("rule_a", "rule_b"),
    )

    text = out.update["messages"][0].content
    assert text.count(_FRAME_WARNING) == 1
    assert "an uncoded alert" not in text
    assert "### K19." in text


@pytest.mark.asyncio
@pytest.mark.parametrize("chain, pushed, withheld", [("solana", "K12", "S1"), ("soroban", "S1", "K12")])
async def test_a_vacuous_rule_reaches_the_author_with_its_own_chains_recipe(chain, pushed, withheld):
    """``verify_rules`` is one tool on both chains, and a recipe is written for one Prover."""
    out = await _tool()._report(
        Checked(build=None, report=_report(("rule_a", "SANITY_FAILED"), ("rule_b", "VERIFIED"))),  # type: ignore[arg-type]
        _deps(chain),  # type: ignore[arg-type]
        declared=("rule_a", "rule_b"),
    )

    text = out.update["messages"][0].content
    assert f"### {pushed}." in text
    assert f"### {withheld}." not in text


@pytest.mark.asyncio
@pytest.mark.parametrize("chain, pushed, withheld", [("solana", "K9", "S3"), ("soroban", "S3", "K9")])
async def test_a_halted_job_with_no_report_reaches_the_author_with_its_own_chains_recipe(
    chain, pushed, withheld
):
    from composer.prover.cloud import JobStatus
    from composer.prover.core import JobFailed

    out = await _tool()._report(
        SubmissionFailed(build=None, failure=JobFailed(status=JobStatus.HALTED, link=_LINK)),  # type: ignore[arg-type]
        _deps(chain),  # type: ignore[arg-type]
        declared=("rule_a",),
    )

    text = out.update["messages"][0].content
    assert f"### {pushed}." in text
    assert f"### {withheld}." not in text


def test_a_code_some_rule_already_ended_in_is_not_repeated_from_the_alerts():
    from composer.prover.ptypes import AnalysisErrorKind, ProverMessage
    from composer.spec.cvlr.verify import analysis_alerts_note

    errored = {
        RulePath("rule_a"): [ProverMessage(AnalysisErrorKind.STACK_FRAME_OVERFLOW, _FRAME_WARNING)]
    }
    assert analysis_alerts_note(_warned_report(errors=errored)) is None
    assert analysis_alerts_note(_warned_report()) is not None
