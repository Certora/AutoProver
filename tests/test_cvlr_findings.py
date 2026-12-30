"""What a violated CVLR rule leaves behind for the report, and what the author is told about it.

A rule can come back VIOLATED with a counterexample attached and still say nothing about the
program, because the assertion it broke is one the prover generated when it ran out of loop bound.
The distinction is made before the evidence is stored: a reader of the store would write up the
prover's own limit as a bug in the program.
"""

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from langgraph.store.memory import InMemoryStore

from composer.diagnostics.timing import RunSummary, install_run_summary
from composer.prover.core import ProverReport, TrivialFanoutCexHandler
from composer.prover.ptypes import (
    GeneratedKind,
    IncompleteCheck,
    RulePath,
    RuleResult,
    StatusCodes,
)
from composer.prover.results import SOLANA_TRACE, counterexample
from composer.spec.cvlr.verify import (
    AuthorModel,
    BuildPermit,
    CexAnalysis,
    _CaptureCallbacks,
    _verdicts_note,
    symptoms,
)
from composer.spec.source.cex_capture import CexAnalysisStore, UntracedViolation
from composer.templates.loader import load_jinja_template

FIXTURES = Path(__file__).parent / "data" / "solana_cex"


def _unmarked(block: dict) -> dict:
    return block


def _idle_permit() -> BuildPermit:
    """A permit nothing acquired. These callbacks never see a link, so it is never released."""
    return BuildPermit(SimpleNamespace(build_sem=asyncio.Semaphore(1)))  # type: ignore[arg-type]


def _store() -> CexAnalysisStore:
    return CexAnalysisStore(store=InMemoryStore(), namespace=("cvlr_cex", "t"))


def _violated(rule: str, fixture: Path) -> RuleResult:
    """A violated rule carrying a real Solana counterexample."""
    return RuleResult(
        path=RulePath(rule=rule),
        counterexample=counterexample(json.loads(fixture.read_text()), SOLANA_TRACE),
        status="VIOLATED",
    )


_REAL_VIOLATION = FIXTURES / "assertion_failed" / "rule_output.json"
_LOOP_BOUND = FIXTURES / "loop_unwinding" / "Reports" / "treeView" / "rule_output_2.json"


@pytest.mark.asyncio
async def test_a_property_violation_is_kept_as_evidence():
    store = _store()
    rule = _violated("rule_withdraw_fee_collector_vault_aliasing", _REAL_VIOLATION)
    await _CaptureCallbacks(store, _idle_permit()).on_analysis_complete(rule, "the collector aliases the vault")

    records = await store.for_rule("rule_withdraw_fee_collector_vault_aliasing")
    assert [r.analysis for r in records] == ["the collector aliases the vault"]
    kept = records[0].counterexample
    assert kept is not None
    # The rendered element, values and all: this is what the findings model reads.
    assert "vault_lamports_before - vault_lamports_after: '99'" in kept
    assert "<assert>assertion failed</assert>" in kept


@pytest.mark.asyncio
async def test_a_loop_bound_the_prover_could_not_discharge_is_not_kept_as_evidence():
    """The gate this phase needed. This rule is VIOLATED, it has a counterexample, and there is no
    bug: the prover stopped. Recorded as evidence it becomes a written-up finding against the
    program."""
    store = _store()
    rule = _violated("rule_deposit_credits_exactly_the_amount", _LOOP_BOUND)
    await _CaptureCallbacks(store, _idle_permit()).on_analysis_complete(rule, "the loop needs a higher bound")

    assert await store.for_rule("rule_deposit_credits_exactly_the_amount") == []


@pytest.mark.asyncio
async def test_a_fresh_run_supersedes_what_an_earlier_iteration_captured():
    """A rule that failed in iteration 1 and passes in iteration 2 must not survive into the report
    as a current failure. The clear fires on ``on_prover_result``, which the runner calls before the
    handler analyzes anything."""
    store = _store()
    callbacks = _CaptureCallbacks(store, _idle_permit())
    rule = _violated("rule_withdraw_fee_collector_vault_aliasing", _REAL_VIOLATION)
    await callbacks.on_analysis_complete(rule, "first pass")
    assert await store.for_rule("rule_withdraw_fee_collector_vault_aliasing")

    passing = RuleResult(
        path=RulePath(rule="rule_withdraw_fee_collector_vault_aliasing"),
        counterexample=None,
        status="VERIFIED",
    )
    await callbacks.on_prover_result({passing.name: passing})
    assert await store.for_rule("rule_withdraw_fee_collector_vault_aliasing") == []


@pytest.mark.asyncio
async def test_a_violation_without_a_counterexample_is_captured_as_the_provers_own():
    """Nothing analyzes it, so the run's results are where it is captured."""
    store = _store()
    untraced = RuleResult(
        path=RulePath(rule="rule_unreachable_branch"),
        counterexample=None,
        status="VIOLATED",
        error_messages=["decided by static analysis"],
    )
    await _CaptureCallbacks(store, _idle_permit()).on_prover_result({untraced.name: untraced})

    (record,) = await store.for_rule("rule_unreachable_branch")
    assert isinstance(record, UntracedViolation)
    assert "decided by static analysis" in record.prover_report


@pytest.mark.asyncio
async def test_capturing_evidence_does_not_replace_the_accounting():
    """Capturing counterexamples still records the prover call.

    ``_CaptureCallbacks`` overrides ``on_prover_result``, which is also where
    the wall-clock tally is taken.
    """
    summary = RunSummary()
    install_run_summary(summary)
    idle = BuildPermit(SimpleNamespace(build_sem=asyncio.Semaphore(1)))  # type: ignore[arg-type]
    callbacks = _CaptureCallbacks(CexAnalysisStore(store=InMemoryStore(), namespace=("t",)), idle)

    await callbacks.on_prover_run([])
    await callbacks.on_prover_result({})

    assert summary.prover_total_calls == 1


def test_counterexamples_are_explained_on_the_authors_bound_model():
    """Counterexample analysis uses the model the author's graph bound.

    There is no default. The handler is unavailable until that model is bound.
    """
    from langchain_core.language_models.fake_chat_models import FakeListChatModel

    analysis = CexAnalysis(store=CexAnalysisStore(store=InMemoryStore(), namespace=("t",)))
    state = {"messages": []}
    with pytest.raises(RuntimeError, match="before the author's graph was built"):
        analysis.handler(state)  # type: ignore[arg-type]

    bound = FakeListChatModel(responses=["x"])
    analysis.model.bind(bound, _unmarked)
    handler = analysis.handler(state)  # type: ignore[arg-type]
    assert isinstance(handler, TrivialFanoutCexHandler)
    assert handler.llm is bound
    assert handler.cache_marker is _unmarked


def test_the_analysis_does_not_offer_to_change_the_program():
    """The shared instructions are written for an author who can fix the implementation. This one
    cannot: a program that is defective is a finding."""
    model = AuthorModel()
    model.bind(SimpleNamespace(), _unmarked)  # type: ignore[arg-type]
    handler = model.handler({"messages": []})  # type: ignore[arg-type]
    assert isinstance(handler, TrivialFanoutCexHandler)
    asked = " ".join(load_jinja_template(handler.instructions, rule_name="rule_x").split())
    assert "rule_x" in asked
    assert "marked as an expected failure" in asked
    assert "Do NOT use any tools" in asked


def _report_note(report: ProverReport) -> str:
    """The note ``verify_rules`` writes for ``report`` when nothing is marked expected-to-fail."""
    status = report.rule_outcomes()
    incomplete = {path.rule: check for path, check in report.incomplete.items()}
    return _verdicts_note(
        status, incomplete, (), sorted(status), [], symptoms=symptoms(report), stamped=False
    )


def _report(status: dict[str, StatusCodes], **fields) -> ProverReport:
    return ProverReport(
        raw_rule_status={RulePath(rule=name): code for name, code in status.items()},
        result_str="",
        link="L",
        certora_run_stdout="",
        **fields,
    )


def _note(**incomplete: IncompleteCheck) -> str:
    return _report_note(
        _report(
            {name: "VIOLATED" for name in incomplete},
            incomplete={RulePath(rule=name): check for name, check in incomplete.items()},
        )
    )


def test_the_gate_gives_each_kind_its_remedy_once():
    note = _note(
        a=IncompleteCheck(GeneratedKind.LOOP_UNWINDING, "Unwinding condition in a loop"),
        b=IncompleteCheck(GeneratedKind.CANNOT_OVERFLOW, "Cannot overflow: computing TAC map index"),
        c=IncompleteCheck(GeneratedKind.CANNOT_OVERFLOW, "Cannot overflow: inferred pointer"),
    )
    assert note.count("### K4.") == 1
    assert note.count("### K5.") == 1
    assert "expect_rule_failure" in note


def test_the_gate_pushes_the_vacuity_recipe_on_a_sanity_failure():
    assert "### K12." in _report_note(_report({"r": "SANITY_FAILED", "s": "VERIFIED"}))


def test_the_gate_pushes_the_timeout_recipe_on_a_rule_that_ran_out_of_its_own_time():
    assert "### K8." in _report_note(_report({"r": "TIMEOUT", "s": "VERIFIED"}))
    assert "### K8." not in _report_note(_report({"r": "VERIFIED"}))


def test_the_cvlr_author_reads_the_prover_report_whole() -> None:
    """An error's ``[NNNN]`` text and its ``source:`` chain reach the author only through the
    report, and a summarized report rewrites every violation as something to fix."""
    model = AuthorModel()
    model.bind(SimpleNamespace(), _unmarked)  # type: ignore[arg-type]
    handler = CexAnalysis(store=_store(), model=model).handler({"messages": []})  # type: ignore[arg-type]
    assert isinstance(handler, TrivialFanoutCexHandler)
    assert handler.summarization_threshold is None
