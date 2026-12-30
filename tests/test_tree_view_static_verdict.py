"""A rule the Prover decides by static analysis alone keeps its verdict in the parse.

Such a rule arrives in the tree view as a bare root: a status, an output file, and no children.
A satisfy rule whose branch is statically unreachable is one.
"""

from pathlib import Path

import pytest

from langchain_core.messages import HumanMessage

from composer.prover import core
from composer.prover.agentic_analyzer import AgenticCexHandler
from composer.prover.core import CexHandler, TrivialFanoutCexHandler
from composer.prover.ptypes import Counterexample, RulePath, RuleResult, UserAssertion
from composer.prover.results import RuleNodeModel, flatten_tree_view_root, trace_shape

STATIC = "The rule result was successfully determined without running SMT solver (i.e. solely by static analysis)"


def _static_root(status: str) -> RuleNodeModel:
    return RuleNodeModel.model_validate({
        "name": "rule_decided_statically",
        "output": ["rule_output_2.json"],
        "children": [],
        "status": status,
        "nodeType": "ROOT",
        "errors": [{"severity": "info", "message": STATIC}],
    })


def _parsed(status: str) -> RuleResult:
    (result,) = flatten_tree_view_root(Path("."), _static_root(status), trace_shape("evm"))
    return result


@pytest.mark.parametrize("status", ["VIOLATED", "VERIFIED"])
def test_a_statically_decided_rule_keeps_its_verdict(status):
    result = _parsed(status)
    assert (result.path.rule, result.status) == ("rule_decided_statically", status)


def test_a_statically_violated_rule_says_why_it_has_no_trace():
    violated = _parsed("VIOLATED").untraced_violation
    assert violated is not None and STATIC in violated
    assert _parsed("VERIFIED").untraced_violation is None
    assert _traced("other").untraced_violation is None


@pytest.mark.parametrize("reported, says_satisfy", [
    ({"isSatisfyRule": True}, True),
    ({"isSatisfyRule": False}, False),
    ({"isSatisfyRule": None}, False),
    ({}, False),
])
def test_an_untraced_violation_says_it_is_a_satisfy_when_the_prover_does(reported, says_satisfy):
    root = RuleNodeModel.model_validate(_static_root("VIOLATED").model_dump(
        exclude={"isSatisfyRule"}) | reported)
    (result,) = flatten_tree_view_root(Path("."), root, trace_shape("evm"))
    assert result.is_satisfy is reported.get("isSatisfyRule")
    violated = result.untraced_violation
    assert violated is not None and STATIC in violated
    assert ("no execution reaches its witness" in violated) is says_satisfy


def test_a_sanity_check_under_a_violated_rule_does_not_replace_its_verdict():
    root = _static_root("VIOLATED")
    sanity = RuleNodeModel.model_validate({
        "name": "rule_not_vacuous", "output": [], "children": [], "status": "VERIFIED",
        "nodeType": "SANITY", "errors": [],
    })
    (result,) = flatten_tree_view_root(
        Path("."), root.model_copy(update={"children": [sanity]}), trace_shape("evm")
    )
    assert result.status == "VIOLATED"
    assert result.untraced_violation is not None and STATIC in result.untraced_violation


def test_a_violated_assert_whose_output_has_no_call_trace_keeps_the_provers_messages(tmp_path):
    (tmp_path / "rule_output_2.json").write_text("{}")
    failed_assert = RuleNodeModel.model_validate({
        "name": "assert", "output": [], "children": [], "status": "VIOLATED",
        "nodeType": "VIOLATED_ASSERT", "errors": [],
    })
    root = _static_root("VIOLATED").model_copy(update={"children": [failed_assert]})
    (result,) = flatten_tree_view_root(tmp_path, root, trace_shape("evm"))
    assert result.untraced_violation is not None and STATIC in result.untraced_violation


def _traced(rule: str) -> RuleResult:
    return RuleResult(
        path=RulePath(rule=rule),
        counterexample=Counterexample(trace="<cex/>", origin=UserAssertion()),
        status="VIOLATED",
    )


class _Callbacks:
    def __init__(self) -> None:
        self.started: list[str] = []
        self.completed: dict[str, str] = {}

    async def on_analysis_start(self, rule: RuleResult) -> None:
        self.started.append(rule.name)

    async def on_analysis_complete(self, rule: RuleResult, explanation: str) -> None:
        self.completed[rule.name] = explanation


def _handler(kind: str, analyzed: list[str], monkeypatch: pytest.MonkeyPatch) -> CexHandler:
    """A handler of ``kind`` whose model calls are replaced by a record of the rules they were
    asked about, and then fail. A handler survives one failed analysis, so only the record says
    whether it asked."""
    state = {"messages": [HumanMessage("write rules")]}
    match kind:
        case "agentic":
            handler = AgenticCexHandler(builder=None, report_store=None, recursion_limit=1)  # type: ignore[arg-type]

            async def per_rule(*, instance: RuleResult, **_):
                analyzed.append(instance.name)
                raise RuntimeError("no model")

            monkeypatch.setattr(handler, "_run_per_rule", per_rule)
            return handler
        case _:
            async def analyze(llm, messages, rule: RuleResult, tool_call_id: str, **_: object) -> str:
                analyzed.append(rule.name)
                raise RuntimeError("no model")

            monkeypatch.setattr(core, "analyze_cex_raw", analyze)
            return TrivialFanoutCexHandler(
                llm=None,  # type: ignore[arg-type]
                state=state,  # type: ignore[arg-type]
                cache_marker=(lambda block: {**block, "cached": True}) if kind == "cached" else None,  # type: ignore[arg-type]
            )


_KINDS = ["fanout", "cached", "agentic"]


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", _KINDS)
async def test_a_violation_without_a_trace_is_reported_and_not_analyzed(kind, tmp_path, monkeypatch):
    analyzed: list[str] = []
    callbacks = _Callbacks()

    report = await _handler(kind, analyzed, monkeypatch).analyze(
        [_parsed("VIOLATED")], "call", callbacks, tmp_path
    )

    assert STATIC in report
    assert "yielded no results" not in report
    assert analyzed == callbacks.started == []
    assert callbacks.completed == {}


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", _KINDS)
async def test_only_the_traced_violations_of_a_run_are_analyzed(kind, tmp_path, monkeypatch):
    (tmp_path / "inputs" / ".certora_sources").mkdir(parents=True)
    analyzed: list[str] = []
    callbacks = _Callbacks()

    report = await _handler(kind, analyzed, monkeypatch).analyze(
        [_parsed("VIOLATED"), _traced("a"), _traced("b")], "call", callbacks, tmp_path
    )

    assert STATIC in report
    assert sorted(analyzed) == sorted(callbacks.started) == ["a", "b"]
