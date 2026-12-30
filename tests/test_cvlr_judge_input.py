"""What the feedback judge is shown beyond the draft, and why the draft is not enough.

``docs/cvlr-backend-plan.md`` §7.6. The judge's system prompt has always told it to weigh the
author's summaries — *"unlike a mirror it leaves no trace in the harness source, only a
justification you have to weigh"* — and the judge was never given one. ``input_parts`` builds its
input from the draft, the skips and the rebuttals, and a summary appears in none of those. The rule
list is not in the draft either: a build stores it, and the lift appends it. Edits to the program
made the same gap worse in kind rather than in degree: the judge reviews a harness while the
program underneath it has been edited, and nothing said so.

The instruments are per-invocation state, so the fix is the judge's ``input_lift`` — the one
callback that sees the caller's context. These tests pin the two halves separately: what
:class:`HarnessAssumptions` says, and that lifting it *adds* to the judge's input rather than
replacing what ``input_parts`` built.

No cargo, no network, no prover, no model.
"""

import dataclasses

from composer.authoring.judge import JudgeInput
from composer.spec.cvlr.author import JudgeContext, with_assumptions
from composer.prover.results import UnreadableAlertReport
from composer.spec.cvlr.externals import ExternalWarnings
from composer.spec.cvlr.conf import (
    InlineRecursion,
    OptimisticLoop,
    OptimisticRecursion,
    TunableConf,
)
from composer.spec.cvlr.state import (
    HarnessAssumptions,
    LastVerdicts,
    checked_program_digest,
    harness_assumptions,
)
from composer.spec.source.munge.edit_store import AppliedEdit
from composer.spec.cvlr.tuning import SummaryDirective
from composer.spec.types import CheckName

_DISPLAY = SummaryDirective(
    pattern="^<vault::VaultError as core::fmt::Display>::fmt$",
    why="[3308] on the #[error_code] Display impl; no property asserts over an error message",
    types=("r0:num",),
)
_PANIC = AppliedEdit(
    edit_id="e1",
    executive_summary="early_panic on apply_withdrawal in programs/vault/src/lib.rs",
    why_sound="[3308] on the checked_sub error construction; no property here is about rejection",
)


def _text(assumptions: HarnessAssumptions) -> str:
    return "\n".join(assumptions.briefing())


# ---------------------------------------------------------------------------------------------
# what the briefing says


def test_a_summary_reaches_the_judge_with_the_argument_for_it():
    """The pattern alone would let the judge see *that* something was summarized. Whether it was
    sound is an argument, and the `why` is the only place that argument exists."""
    briefing = _text(HarnessAssumptions(summaries=(_DISPLAY,), edits=()))
    assert _DISPLAY.pattern in briefing
    assert _DISPLAY.why in briefing


def test_every_type_the_summary_names_is_shown():
    """The types say which locations the stand-in writes. Every other store is dropped, which is
    what the judge has to weigh."""
    shaped = SummaryDirective(pattern="^f$", why="w", types=("r0:num", "(*i64)(r1+8):ptr_heap"))
    briefing = _text(HarnessAssumptions(summaries=(shaped,), edits=()))
    assert "r0:num" in briefing
    assert "(*i64)(r1+8):ptr_heap" in briefing


def test_an_edit_reaches_the_judge_with_the_editors_account_and_argument():
    briefing = _text(HarnessAssumptions(summaries=(), edits=(_PANIC,)))
    assert _PANIC.executive_summary in briefing
    assert _PANIC.why_sound in briefing


def test_both_kinds_appear_when_both_were_used():
    briefing = _text(HarnessAssumptions(summaries=(_DISPLAY,), edits=(_PANIC,)))
    assert _DISPLAY.pattern in briefing and "apply_withdrawal" in briefing


def test_having_used_neither_is_stated_rather_than_left_silent():
    """The case that has to be carried and looks like it does not. The system prompt instructs the
    judge to weigh the summaries; silence answers that with "go and find them", and the tuning
    files it would find hold the scaffold's canonical directives and every sibling unit's — none of
    which this author added."""
    briefing = _text(HarnessAssumptions(summaries=(), edits=()))
    assert briefing.strip()
    assert "No points-to summaries" in briefing
    assert "`optimistic_loop` off" in briefing


_LOOPS_FINISH = TunableConf(
    loop_iter=3,
    optimistic_loop=OptimisticLoop(
        why="bound 2 reported iteration 3 and bound 3 reported iteration 4, in transfer's Vec build"
    ),
)


def test_optimistic_loop_reaches_the_judge_with_the_bound_and_the_argument_for_it():
    """The setting conditions every verdict in the unit and is written only in the conf, which
    the judge never reads. What it assumes is "every loop finishes within the bound", so the
    bound is shown with it, and the author's account is the only thing to weigh it against."""
    briefing = _text(HarnessAssumptions(summaries=(), edits=(), settings=_LOOPS_FINISH))
    assert "`optimistic_loop`" in briefing
    assert "loop bound of 3" in briefing
    assert _LOOPS_FINISH.optimistic_loop is not None
    assert _LOOPS_FINISH.optimistic_loop.why in briefing
    assert "no points-to summaries" not in briefing


def test_a_raised_loop_bound_alone_is_nothing_to_weigh():
    """The bound is sound with `optimistic_loop` off: too low a bound fails the rule rather than
    passing it. So it does not make a verdict conditional on anything."""
    briefing = _text(HarnessAssumptions(summaries=(), edits=(), settings=TunableConf(loop_iter=6)))
    assert "No points-to summaries" in briefing
    assert "`optimistic_loop` off" in briefing
    assert "6" not in briefing



def test_optimistic_recursion_reaches_the_judge_with_the_bound_and_the_argument_for_it():
    why = "bound 2 and bound 4 both stopped on the recursion bound in the tree's lookup"
    settings = TunableConf(recursion=InlineRecursion(4, OptimisticRecursion(why=why)))
    briefing = _text(HarnessAssumptions(summaries=(), edits=(), settings=settings))
    assert "`optimistic_recursion` is on, recursion bound of 4" in briefing
    assert why in briefing
    assert "No points-to summaries" not in briefing


def test_a_raised_recursion_bound_alone_is_nothing_to_weigh():
    settings = TunableConf(recursion=InlineRecursion(3))
    briefing = _text(HarnessAssumptions(summaries=(), edits=(), settings=settings))
    assert "No points-to summaries" in briefing
    assert "`optimistic_recursion` off" in briefing


def test_recursive_functions_reach_the_judge_under_their_own_label():
    warning = (
        "The following recursive functions are not inlined. They are treated as external. "
        "[tree::lookup_0]"
    )
    briefing = _text(HarnessAssumptions(
        summaries=(), edits=(), external_functions=ExternalWarnings((warning,))
    ))
    assert "Recursive, not inlined: tree::lookup_0" in briefing

def test_the_last_runs_external_functions_reach_the_judge():
    """A verdict over an external call is conditional on writes the model dropped, and nothing in
    the draft, the summaries or the edits shows it."""
    external = ExternalWarnings(("anchor_lang::system_program::transfer",))
    briefing = _text(HarnessAssumptions(summaries=(), edits=(), external_functions=external))
    assert external.messages[0] in briefing and "treated as external" in briefing
    assert "no points-to summaries" not in briefing
    state = {"curr_spec": "// draft\n", "skipped": [], "summaries": [], "expected_failures": {},
             "prover_settings": TunableConf(), "version_history": []}
    run = LastVerdicts(
        status={}, incomplete=[], unverdicted=[], rules=(), link=None, external_functions=external,
        checked=checked_program_digest(state),  # type: ignore[arg-type]
    )
    assert harness_assumptions({**state, "last_verdicts": run}).external_functions == external  # type: ignore[arg-type]
    # Another draft's run says nothing about this one.
    stale = {**state, "last_verdicts": run, "curr_spec": "// another\n"}
    assert harness_assumptions(stale).external_functions == ExternalWarnings()  # type: ignore[arg-type]


def test_the_judge_sees_a_panic_the_path_goes_on_past():
    panic = "core::panicking::assert_failed"
    external = ExternalWarnings((f"The following functions are neither inlined nor summarized. [{panic}]",))
    briefing = _text(HarnessAssumptions(summaries=(), edits=(), external_functions=external))
    assert f"Panics the Prover does not end the path at: {panic}" in briefing


def test_the_judge_sees_which_external_functions_may_write():
    sort = "core::slice::sort::stable::driftsort_main_0"
    drop = "core::ptr::drop_in_place<solana_account_info::AccountInfo>"
    external = ExternalWarnings((
        f"The following functions are neither inlined nor summarized. [{drop}, {sort}]",
        f"The following functions are neither inlined nor summarized. [{sort}]",
    ))
    briefing = _text(HarnessAssumptions(summaries=(), edits=(), external_functions=external))
    assert briefing.count(sort) == 1
    assert briefing.index("May write what their arguments reach") < briefing.index(sort)
    assert f"Drop glue: {drop}" in briefing


def test_an_unreadable_alert_report_reaches_the_judge_as_unknown():
    """Silence would read as a run that treated nothing as external."""
    briefing = _text(
        HarnessAssumptions(summaries=(), edits=(), external_functions=UnreadableAlertReport())
    )
    assert "could not be read" in briefing
    assert "no points-to summaries" not in briefing


def test_an_expected_failure_reaches_the_judge_with_its_reason():
    """The judge is told to weigh each expected-to-fail marking as a claim the program is defective,
    and the marking is state, not source. Unshown, a judge on the vault benchmark blocked a draft
    for not marking a rule the author had already marked, and cost a round to say so."""
    rule = CheckName("rule_collect_fee_must_not_spend_share_backing_assets")
    reason = "process_collect_fee pays the recorded fee without bounding it by the surplus"
    state = {"summaries": [], "expected_failures": {rule: reason}, 
             "prover_settings": TunableConf()}
    briefing = _text(harness_assumptions(state))  # type: ignore[arg-type]
    assert rule in briefing and reason in briefing
    assert "expected to fail" in briefing


def test_no_marking_is_said_rather_than_left_out():
    """Silence would read as "go and look", and there is nowhere in the draft to look."""
    briefing = _text(HarnessAssumptions(summaries=(), edits=()))
    assert "No rule is marked as expected to fail." in briefing


def test_optimistic_loop_is_read_from_the_state_the_tool_writes():
    state = {"summaries": [], "expected_failures": {}, "prover_settings": _LOOPS_FINISH}
    assert harness_assumptions(state).settings == _LOOPS_FINISH  # type: ignore[arg-type]


# ---------------------------------------------------------------------------------------------
# reading it off the author's state


def test_the_assumptions_are_read_from_the_state_the_tools_write():
    state = {"summaries": [_DISPLAY], "expected_failures": {}, "prover_settings": TunableConf()}
    assumptions = harness_assumptions(state, edits=(_PANIC,), diff="@@ diff")  # type: ignore[arg-type]
    assert assumptions.summaries == (_DISPLAY,)
    assert assumptions.edits == (_PANIC,)
    assert assumptions.diff == "@@ diff"


def test_a_run_that_used_neither_instrument_reads_as_empty():
    assert harness_assumptions({"summaries": [], "expected_failures": {}, "prover_settings": TunableConf()}) == HarnessAssumptions((), ())  # type: ignore[arg-type]


# ---------------------------------------------------------------------------------------------
# the lift


def _ctx(assumptions: HarnessAssumptions) -> JudgeContext:
    return JudgeContext(
        assumptions=assumptions, vfs={"p.rs": "x"}, version_history=["e1"], listed_rules=("rule_a", "rule_b")
    )


def _base() -> JudgeInput:
    return JudgeInput(
        input=["The proposed CVLR harness module is", "fn r() {}"],
        curr_spec="fn r() {}",
        memory=None,
        drafted=False,
    )


def test_the_briefing_is_added_to_the_judges_input_rather_than_replacing_it():
    """The failure this guards is silent in the direction that matters: a lift that returned only
    the briefing would leave the judge reviewing summaries with no draft, and the judge reads the
    draft back with `get_harness` anyway — so it would produce a plausible review and nobody would
    see that the input had been emptied."""
    lifted = with_assumptions(_base(), _ctx(HarnessAssumptions(summaries=(_DISPLAY,), edits=())))
    assert lifted["input"][:2] == _base()["input"]
    assert any(_DISPLAY.pattern in str(part) for part in lifted["input"])


def test_the_rest_of_the_judges_input_survives_the_lift():
    lifted = with_assumptions(_base(), _ctx(HarnessAssumptions((), ())))
    assert lifted["curr_spec"] == "fn r() {}"
    assert lifted["drafted"] is False


def test_the_judges_source_tools_read_the_units_edited_program():
    """The judge reads the program through the unit's overlay, so a verdict is about the code the
    prover verified rather than the code as shipped."""
    lifted = with_assumptions(_base(), _ctx(HarnessAssumptions((), ())))
    assert lifted["vfs"] == {"p.rs": "x"}
    assert lifted["version_history"] == ["e1"]


def test_the_briefing_lands_after_what_input_parts_built():
    """Ordering is a claim about what the judge reads first: the artifact under review, then the
    caveats on it. Reversed, the review opens on a list of symbol patterns with no context."""
    base = _base()
    lifted = with_assumptions(base, _ctx(HarnessAssumptions(summaries=(_DISPLAY,), edits=())))
    assert lifted["input"][: len(base["input"])] == base["input"]
    assert _DISPLAY.pattern in "\n".join(map(str, lifted["input"][len(base["input"]) :]))


def test_the_judge_is_told_what_the_accepted_run_checked():
    """The verdicts are in no other part of its input, and it is asked to weigh the markings."""
    last = str(with_assumptions(_base(), _ctx(HarnessAssumptions((), ())))["input"][-1])
    assert "rule_a, rule_b" in last
    assert "expected to fail was VIOLATED" in last


def test_the_judge_is_told_when_nothing_was_submitted():
    ctx = dataclasses.replace(_ctx(HarnessAssumptions((), ())), listed_rules=())
    assert "nothing was submitted" in str(with_assumptions(_base(), ctx)["input"][-1])


def test_the_judge_is_shown_the_diff_and_not_only_a_description():
    """A description is the editor's account of its own work; the diff is the work."""
    diff = '+#[cfg_attr(feature = "unit_vault", cvlr::early_panic)]'
    briefing = _text(HarnessAssumptions(summaries=(), edits=(_PANIC,), diff=diff))
    assert diff in briefing
    assert _PANIC.executive_summary in briefing
