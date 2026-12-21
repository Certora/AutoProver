"""A rule the Prover decides by static analysis alone keeps its verdict in the parse.

Such a rule arrives in the tree view as a bare root: a status, an output file, and no children.
A satisfy rule whose branch is statically unreachable is one.
"""

from pathlib import Path

import pytest

from composer.prover.agentic_analyzer import AgenticCexHandler
from composer.prover.core import TrivialFanoutCexHandler
from composer.prover.ptypes import RuleResult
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


class _Callbacks:
    def __init__(self) -> None:
        self.started: list[str] = []
        self.completed: dict[str, str] = {}

    async def on_analysis_start(self, rule: RuleResult) -> None:
        self.started.append(rule.name)

    async def on_analysis_complete(self, rule: RuleResult, explanation: str) -> None:
        self.completed[rule.name] = explanation


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "handler",
    [
        TrivialFanoutCexHandler(llm=None, state={"messages": []}),  # type: ignore[arg-type]
        AgenticCexHandler(builder=None, report_store=None, recursion_limit=1),  # type: ignore[arg-type]
    ],
    ids=["fanout", "agentic"],
)
async def test_a_violation_without_a_trace_is_reported_and_not_analyzed(handler, tmp_path):
    """The handlers have no model, so asking one for an analysis fails."""
    (tmp_path / "inputs" / ".certora_sources").mkdir(parents=True)
    callbacks = _Callbacks()
    violated = _parsed("VIOLATED")

    report = await handler.analyze([violated], "call", callbacks, tmp_path)

    assert STATIC in report
    assert "yielded no results" not in report
    assert callbacks.started == [violated.name]
    assert callbacks.completed == {violated.name: violated.untraced_violation}
