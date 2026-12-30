"""What the author and the judge of a unit are told about claims proved in Lean."""

from composer.authoring.judge import JudgeInput
from composer.spec.cvlr.author import JudgeContext, with_assumptions
from composer.spec.cvlr.lean_notes import author_note, judge_note
from composer.spec.cvlr.state import HarnessAssumptions
from composer.spec.source.report.schema import ClaimRestated, LeanAttempt

_PROVED = LeanAttempt(
    property_title="no_overmint", claim="rounds down", left_out="the handler",
    functions=["crate::math::mul_div"],
    doubt=ClaimRestated(first_claim="is exact", counterexample="a = 3"),
)


def test_nothing_is_said_when_nothing_is_proved():
    assert author_note([]) is None
    assert judge_note([]) is None


def test_both_see_the_claim_and_what_it_leaves_open():
    for note in (author_note([_PROVED]), judge_note([_PROVED])):
        assert note is not None
        for part in ("no_overmint", "rounds down", "the handler", "mul_div", "a = 3"):
            assert part in note


def test_the_judge_is_told_with_the_draft():
    base = JudgeInput(input=["draft"], curr_spec="", memory=None, drafted=False)
    context = JudgeContext(
        assumptions=HarnessAssumptions((), ()), vfs={}, version_history=[],
        settled_in_lean=[_PROVED],
    )
    lifted = with_assumptions(base, context)
    assert lifted["input"][0] == "draft"
    assert "proved these claims in Lean" in str(lifted["input"][-1])
