"""Marking a rule records the marking and nothing else.

The prover stamp covers the markings, so a marking changed after a green run leaves that run's
stamp stale. Only ``verify_rules`` stamps the draft again.
"""

from composer.authoring.state import check_completion, checked_digest, make_verdict_stamper
from composer.spec.cvlr.author_tools import ExpectRuleFailure, ExpectRulePassage
from composer.spec.cvlr.conf import TunableConf
from composer.spec.cvlr.state import PROVER_VALIDATION_KEY, tuning_history

DRAFT = "#[rule] pub fn rule_a() {}\n#[rule] pub fn rule_b() {}\n"
PRE_STATE = "any deposit followed by a fee change"
ACTORS = "any depositor signs; no authority is involved"
NARROW_VALUES = "none: the path reads only u64 balances"


def _state(**extra) -> dict:
    return {
        "messages": [],
        "curr_spec": DRAFT,
        "expected_failures": {},
        "skipped": [],
        "summaries": [],
        "vfs": {},
        "version_history": [],
        "prover_settings": TunableConf(),
        "required_validations": [PROVER_VALIDATION_KEY],
        "validations": {},
        "property_rules": [],
        "rule_subjects": [],
        "failed": None,
        "budget_curtailed": False,
        **extra,
    }


def _stamped(state: dict) -> dict:
    """``state`` as a green run on it leaves it."""
    stamp = checked_digest(state, tuning_history(state))  # type: ignore[arg-type]
    return {**state, "validations": {PROVER_VALIDATION_KEY: stamp}}


def _applied(state: dict, marking: dict[str, str]) -> dict:
    marked = {**state["expected_failures"], **marking}
    return {**state, "expected_failures": {k: v for k, v in marked.items() if v}}


def _complete(state: dict) -> bool:
    stamper = make_verdict_stamper(PROVER_VALIDATION_KEY)
    return check_completion(state, [stamper], tuning_history(state)) is None  # type: ignore[arg-type]


def _mark(
    state: dict,
    reason: str = "the program underflows",
    pre_state: str = PRE_STATE,
    actors: str = ACTORS,
    narrow_values: str = NARROW_VALUES,
):
    return ExpectRuleFailure(
        state=state,
        tool_call_id="tc",
        rule_name="rule_b",
        reason=reason,
        pre_state=pre_state,
        actors=actors,
        narrow_values=narrow_values,
    ).run()


def test_marking_a_rule_records_it_and_stamps_nothing():
    out = _mark(_state())

    assert list(out.update["expected_failures"]) == ["rule_b"]
    assert "validations" not in out.update
    assert "verify_rules" in str(out.update["messages"][0].content)


def test_a_marking_added_after_a_green_run_leaves_its_stamp_stale():
    state = _stamped(_state())
    assert _complete(state)

    out = _mark(state)

    assert not _complete(_applied(state, out.update["expected_failures"]))


def test_withdrawing_a_marking_after_a_green_run_leaves_its_stamp_stale():
    state = _stamped(_state(expected_failures={"rule_b": "the program underflows"}))
    assert _complete(state)

    out = ExpectRulePassage(state=state, tool_call_id="tc", rule_name="rule_b").run()

    assert out.update["expected_failures"] == {"rule_b": ""}
    assert "validations" not in out.update
    assert not _complete(_applied(state, out.update["expected_failures"]))


def test_a_marking_needs_a_reason():
    out = _mark(_state(), reason=" ")

    assert "expected_failures" not in out.update


def test_a_marking_records_every_answer_with_the_reason():
    out = _mark(_state())

    assert out.update["expected_failures"]["rule_b"] == (
        "the program underflows\n"
        f"Pre-state reached by: {PRE_STATE}\n"
        f"Who acts: {ACTORS}\n"
        f"Narrow values: {NARROW_VALUES}"
    )


def test_a_marking_without_a_reachable_pre_state_is_refused():
    out = _mark(_stamped(_state()), pre_state="  ")

    assert "expected_failures" not in out.update
    assert "validations" not in out.update
    assert "invariant" in str(out.update["messages"][0].content)


def test_a_marking_that_does_not_say_who_acts_is_refused():
    out = _mark(_state(), actors=" ")

    assert "expected_failures" not in out.update
    assert "trusted party" in str(out.update["messages"][0].content)


def test_a_marking_that_does_not_check_narrow_values_is_refused():
    """A narrow field can read back outside its type in the Prover's memory model, so a
    violation that depends on one is not yet a defect."""
    out = _mark(_state(), narrow_values=" ")

    assert "expected_failures" not in out.update
    assert "64-bit cell" in str(out.update["messages"][0].content)


def test_every_blank_answer_is_named_in_one_refusal():
    out = _mark(_state(), pre_state="", actors="", narrow_values="")

    assert "expected_failures" not in out.update
    refusal = str(out.update["messages"][0].content)
    assert "invariant" in refusal and "trusted party" in refusal and "64-bit cell" in refusal


def test_the_author_cannot_omit_an_answer():
    schema = ExpectRuleFailure.as_tool("expect_rule_failure").args_schema.model_json_schema()
    assert {"reason", "pre_state", "actors", "narrow_values"} <= set(schema["required"])


def test_the_questions_say_when_not_to_mark():
    """A refusal reaches only an author who left the answer blank."""
    fields = ExpectRuleFailure.as_tool("expect_rule_failure").args_schema.model_json_schema()["properties"]
    for name in ("pre_state", "narrow_values"):
        assert "do not mark the rule" in fields[name]["description"]


def test_withdrawing_a_marking_that_is_not_there_changes_nothing():
    out = ExpectRulePassage(state=_state(), tool_call_id="tc", rule_name="rule_b").run()

    assert "expected_failures" not in out.update
    assert "not marked" in str(out.update["messages"][0].content)
