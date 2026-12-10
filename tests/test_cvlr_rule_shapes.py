from composer.spec.cvlr.harness import GeneratedHarness
from composer.spec.cvlr.rule_shapes import RuleShape, rule_shapes, with_rule_shapes
from composer.spec.cvlr.state import RuleSubject
from composer.spec.source.report.collect import Verdict
from composer.spec.source.report.schema import Outcome, RuleName, StandIn

_HARNESS = r'''
//! A probe reaches `cvlr_satisfy!(true)` once the call succeeds. (Not code.)
use cvlr::prelude::*;

fn reach_after(ok: bool) {
    cvlr_assume!(ok);
    cvlr_satisfy!(true);
}

fn check_gate(mode: u8) {
    let msg = "{ unbalanced in a string";
    cvlr_assert!(mode < 4);
}

#[rule]
pub fn rule_plain() {
    // cvlr_satisfy!(true) in a comment does not count
    let c = '{';
    check_gate(nondet());
}

#[rule]
pub fn probe_direct() -> () {
    cvlr_satisfy!(true);
}

#[rule]
pub fn probe_via_helper() {
    reach_after(nondet());
}

macro_rules! gate_rules {
    ($($name:ident => $mode:expr),* $(,)?) => {
        $(
            #[rule]
            pub fn $name() {
                check_gate($mode);
            }
        )*
    };
}

gate_rules! {
    rule_gate_m01 => 1,
    rule_gate_m02 => 2,
    rule_gate_m03 => 3,
}

macro_rules! witness_rule {
    ($name:ident, $x:expr) => {
        #[rule]
        pub fn $name() {
            reach_after($x);
        }
    };
}

witness_rule!(rule_witness_a, true);
witness_rule!(rule_witness_b, false);

macro_rules! lonely {
    ($name:ident) => {
        #[rule]
        pub fn $name() { check_gate(0); }
    };
}

lonely!(rule_lonely);

macro_rules! not_a_rule_macro {
    ($x:expr) => { cvlr_satisfy!($x) };
}

cvlr_rules! {
    name: "solvency",
    spec: cvlr_spec! { assert: |s| s.ok() },
    bases: [base_deposit, base_withdraw],
}
'''

_RULES = {
    "rule_plain", "probe_direct", "probe_via_helper",
    "rule_gate_m01", "rule_gate_m02", "rule_gate_m03",
    "rule_witness_a", "rule_witness_b", "rule_lonely",
    "solvency_deposit", "solvency_withdraw",
}


def test_a_rule_reaching_satisfy_directly_or_through_a_helper_is_a_satisfy_rule():
    shapes = rule_shapes(_HARNESS, _RULES)
    assert shapes["probe_direct"] == RuleShape(kind="satisfy", family=None)
    assert shapes["probe_via_helper"] == RuleShape(kind="satisfy", family=None)


def test_satisfy_in_a_comment_and_brackets_in_literals_are_ignored():
    assert rule_shapes(_HARNESS, _RULES)["rule_plain"] == RuleShape(kind="assert", family=None)


def test_rules_a_macro_generates_share_its_family():
    shapes = rule_shapes(_HARNESS, _RULES)
    for name in ("rule_gate_m01", "rule_gate_m02", "rule_gate_m03"):
        assert shapes[name] == RuleShape(kind="assert", family="gate_rules")
    for name in ("rule_witness_a", "rule_witness_b"):
        assert shapes[name] == RuleShape(kind="satisfy", family="witness_rule")


def test_a_macro_that_generates_one_rule_is_no_family():
    assert rule_shapes(_HARNESS, _RULES)["rule_lonely"] == RuleShape(kind="assert", family=None)


def test_cvlr_rules_names_its_family_and_strips_the_base_prefix():
    shapes = rule_shapes(_HARNESS, _RULES)
    assert shapes["solvency_deposit"] == RuleShape(kind="assert", family="solvency")
    assert shapes["solvency_withdraw"] == RuleShape(kind="assert", family="solvency")


def test_a_rule_the_scanner_cannot_place_is_left_out():
    assert "rule_elsewhere" not in rule_shapes(_HARNESS, _RULES | {"rule_elsewhere"})


def test_with_rule_shapes_stamps_kind_family_and_stand_in():
    harness = GeneratedHarness(
        commentary="",
        harness=_HARNESS,
        rule_subjects=[
            RuleSubject(rule="rule_plain", function="crate::gate"),
            RuleSubject(rule="probe_direct", function="crate::execute", reason="[3003] in execute"),
        ],
        declared_rules=sorted(_RULES),
    )
    verdicts = {
        RuleName("rule_plain"): Verdict(Outcome.GOOD),
        RuleName("probe_direct"): Verdict(Outcome.GOOD),
        RuleName("rule_gate_m01"): Verdict(Outcome.BAD),
        RuleName("rule_elsewhere"): Verdict(Outcome.GOOD),
    }

    out = with_rule_shapes(harness, verdicts)

    assert (out["rule_plain"].kind, out["rule_plain"].stand_in) == ("assert", None)
    assert out["probe_direct"].kind == "satisfy"
    assert out["probe_direct"].stand_in == StandIn(
        function="crate::execute", reason="[3003] in execute"
    )
    assert (out["rule_gate_m01"].family, out["rule_gate_m01"].outcome) == ("gate_rules", Outcome.BAD)
    assert out["rule_elsewhere"].kind is None
