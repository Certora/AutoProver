from composer.spec.cvlr.harness import GeneratedHarness
from composer.spec.cvlr.pipeline import _with_rule_subjects
from composer.spec.cvlr.state import RuleSubject
from composer.spec.source.report.collect import Verdict
from composer.spec.source.report.schema import Outcome, RuleName, StandIn


def test_verdicts_carry_the_family_and_stand_in_the_author_declared():
    harness = GeneratedHarness(
        commentary="",
        harness="",
        rule_subjects=[
            RuleSubject(rule="rule_gate_m01", function="crate::gate", family="gate_rules"),
            RuleSubject(rule="rule_exec", function="crate::execute", reason="[3003] in execute"),
        ],
    )
    verdicts = {
        RuleName("rule_gate_m01"): Verdict(Outcome.BAD, line=4),
        RuleName("rule_exec"): Verdict(Outcome.GOOD),
        RuleName("rule_unlisted"): Verdict(Outcome.GOOD),
    }

    out = _with_rule_subjects(harness, verdicts)

    gate = out[RuleName("rule_gate_m01")]
    assert (gate.family, gate.stand_in, gate.outcome, gate.line) == (
        "gate_rules", None, Outcome.BAD, 4
    )
    assert out[RuleName("rule_exec")].stand_in == StandIn(
        function="crate::execute", reason="[3003] in execute"
    )
    assert out[RuleName("rule_unlisted")] == verdicts[RuleName("rule_unlisted")]
