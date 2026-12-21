"""A rule the Prover decides by static analysis alone keeps its verdict in the parse.

Such a rule arrives in the tree view as a bare root: a status, an output file, and no children.
A satisfy rule whose branch is statically unreachable is one.
"""

from pathlib import Path

import pytest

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


@pytest.mark.parametrize("app", ["evm", "solana"])
@pytest.mark.parametrize("status", ["VIOLATED", "VERIFIED"])
def test_a_statically_decided_rule_keeps_its_verdict(app, status):
    results = list(flatten_tree_view_root(Path("."), _static_root(status), trace_shape(app)))
    assert [(r.path.rule, r.status) for r in results] == [("rule_decided_statically", status)]
