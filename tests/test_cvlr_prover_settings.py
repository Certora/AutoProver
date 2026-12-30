"""``adjust_prover_config``: the prover settings the author may move.

The list is closed. With ``optimistic_loop`` off, the loop bound decides how the prover spends its
time. ``optimistic_loop`` decides what a green verdict means, and with it on the loop bound is part
of that meaning. It is on the list because the sound remedies for a loop whose trip count the
analysis cannot fix run out before the problem does. The recursion bound and
``optimistic_recursion`` are the same pair for recursive calls. A ``rule_sanity`` downgrade and the
other prover flags are not on it.
"""

from typing import Annotated, TypedDict

from langgraph.graph import START, StateGraph

from composer.spec.cvlr.author_tools import AdjustProverConfig
from composer.spec.cvlr.conf import (
    InlineRecursion,
    OptimisticLoop,
    OptimisticLoopOff,
    OptimisticRecursion,
    OptimisticRecursionOff,
    SettingsEdit,
    TunableConf,
    merge_settings,
    tunable_conf,
)
from composer.spec.cvlr.state import feedback_stamper, tuning_history

DRAFT = "#[rule] pub fn rule_a() {}\n"
WHY = "tried bounding the operands first"


def _state(settings: TunableConf = TunableConf()) -> dict:
    return {
        "messages": [],
        "curr_spec": DRAFT,
        "expected_failures": {},
        "skipped": [],
        "property_rules": [],
        "rule_subjects": [],
        "summaries": [],
        "vfs": {},
        "version_history": [],
        "prover_settings": settings,
        "required_validations": [],
        "validations": {},
        "failed": None,
        "budget_curtailed": False,
    }


def _adjust(state: dict, *, why: str = WHY, **fields):
    return AdjustProverConfig(state=state, tool_call_id="tc", why=why, **fields).run()


def _settings_after(state: dict, out) -> TunableConf:
    """The settings once the state's reducer has applied what the call wrote."""
    assert not isinstance(out, str), out
    return merge_settings(state["prover_settings"], out.update["prover_settings"])


def test_raising_the_loop_bound_sets_it():
    state = _state()
    out = _adjust(state, loop_iter=4)
    assert _settings_after(state, out).loop_iter == 4


def test_the_loop_bound_is_not_capped():
    """The CVL backend's ``loop_iter`` (``composer/tools/prover.py``) is a plain int steered by
    prose, not a ceiling. A bound the author cannot exceed would turn a cost trade into a refusal."""
    state = _state()
    out = _adjust(state, loop_iter=9)
    assert _settings_after(state, out).loop_iter == 9


def test_a_loop_bound_below_one_is_refused():
    out = _adjust(_state(), loop_iter=0)
    assert isinstance(out, str) and "not a bound" in out


def test_a_setting_that_is_already_what_you_asked_for_is_refused():
    out = _adjust(_state(), loop_iter=2)
    assert isinstance(out, str) and "already 2" in out


def test_optimistic_loop_goes_on_and_the_whole_conf_comes_back():
    state = _state()
    out = _adjust(state, optimistic_loop=True)
    # The setting keeps the call's `why`: the judge weighs the setting by it.
    assert _settings_after(state, out) == TunableConf(optimistic_loop=OptimisticLoop(why=WHY))
    assert '"optimistic_loop": true' in out.update["messages"][0].content


def test_optimistic_loop_already_on_is_refused():
    state = _state(TunableConf(optimistic_loop=OptimisticLoop(why=WHY)))
    out = _adjust(state, optimistic_loop=True)
    assert isinstance(out, str) and "already on" in out


def test_a_new_reason_for_optimistic_loop_replaces_the_old_one_and_keeps_the_prover_stamp():
    """The judge may reject the reason and not the setting."""
    state = _state(TunableConf(optimistic_loop=OptimisticLoop(why="w")))
    out = _adjust(state, optimistic_loop=True)
    after = _settings_after(state, out)
    assert after == TunableConf(optimistic_loop=OptimisticLoop(why=WHY))
    assert tuning_history(state) == tuning_history({**state, "prover_settings": after})
    assert "only the reason changed" in out.update["messages"][0].content


def test_a_bound_moved_under_optimistic_loop_carries_the_new_reason():
    """The bound is what the setting assumes, so the reason the judge reads has to be about it."""
    state = _state(TunableConf(optimistic_loop=OptimisticLoop(why="w")))
    out = _adjust(state, loop_iter=5)
    assert _settings_after(state, out) == TunableConf(
        loop_iter=5, optimistic_loop=OptimisticLoop(why=WHY)
    )


def test_optimistic_loop_goes_off_and_takes_its_reason_with_it():
    state = _state(TunableConf(optimistic_loop=OptimisticLoop(why="w")))
    out = _adjust(state, optimistic_loop=False)
    assert _settings_after(state, out) == TunableConf()


def test_two_settings_in_one_call_both_land():
    state = _state()
    out = _adjust(state, loop_iter=4, optimistic_loop=True)
    assert _settings_after(state, out) == TunableConf(
        loop_iter=4, optimistic_loop=OptimisticLoop(why=WHY)
    )


def test_one_refused_setting_lands_neither():
    """The optimistic-loop change is refused, so the loop bound must not have landed."""
    state = _state()
    out = _adjust(state, loop_iter=4, optimistic_loop=False)
    assert isinstance(out, str) and "already off" in out
    assert state["prover_settings"] == TunableConf()


def test_turning_optimistic_loop_on_without_a_reason_is_refused():
    out = _adjust(_state(), optimistic_loop=True, why="  ")
    assert isinstance(out, str) and "non-empty `why`" in out


def test_a_loop_bound_change_without_a_reason_is_refused():
    """A bound is part of what a verdict means once ``optimistic_loop`` is on."""
    out = _adjust(_state(), loop_iter=4, why="")
    assert isinstance(out, str) and "non-empty `why`" in out


def test_a_loop_bound_change_that_turns_optimistic_loop_off_still_requires_a_reason():
    on = TunableConf(optimistic_loop=OptimisticLoop(why="w"))
    state = _state(on)
    out = _adjust(state, loop_iter=4, optimistic_loop=False, why="")
    assert isinstance(out, str) and "non-empty `why`" in out
    assert state["prover_settings"] == on


def test_turning_optimistic_loop_off_does_not_require_a_reason():
    state = _state(TunableConf(optimistic_loop=OptimisticLoop(why="w")))
    out = _adjust(state, optimistic_loop=False, why="")
    assert _settings_after(state, out) == TunableConf()


def test_a_config_change_invalidates_the_prover_stamp():
    """A verdict earned under one loop bound is not a verdict under another."""
    before = _state()
    out = _adjust(before, loop_iter=4)
    assert not isinstance(out, str), out
    after = {**before, "prover_settings": _settings_after(before, out)}
    assert tuning_history(before) != tuning_history(after)


def test_parallel_calls_that_set_different_settings_both_land():
    """Several ``adjust_prover_config`` calls can land in one graph step. Each read the settings
    before the step, so each writes only what it set, and the reducer applies both."""

    class S(TypedDict):
        prover_settings: Annotated[TunableConf, merge_settings]

    on = OptimisticLoop(why=WHY)
    graph = StateGraph(S)
    graph.add_node("bound", lambda _s: {"prover_settings": SettingsEdit(loop_iter=4)})
    graph.add_node("optimistic", lambda _s: {"prover_settings": SettingsEdit(optimistic_loop=on)})
    graph.add_edge(START, "bound")
    graph.add_edge(START, "optimistic")
    out = graph.compile().invoke({"prover_settings": TunableConf()})
    assert out["prover_settings"] == TunableConf(loop_iter=4, optimistic_loop=on)


def test_turning_optimistic_loop_off_leaves_the_bound():
    start = TunableConf(loop_iter=3, optimistic_loop=OptimisticLoop(why="w"))
    edit = SettingsEdit(optimistic_loop=OptimisticLoopOff())
    assert merge_settings(start, edit) == TunableConf(loop_iter=3)


def test_the_initial_settings_replace_the_defaults():
    """A unit's starting settings arrive as a whole conf, not an edit."""
    assert merge_settings(TunableConf(), TunableConf(loop_iter=3)) == TunableConf(loop_iter=3)


def test_recursion_starts_uninlined_and_adds_no_flag():
    args = tunable_conf(TunableConf())["prover_args"]
    assert isinstance(args, list)
    assert not any("Recursion" in a for a in args)


def test_raising_the_recursion_bound_renders_the_flag():
    state = _state()
    out = _adjust(state, recursion_bound=3)
    settings = _settings_after(state, out)
    assert settings.recursion == InlineRecursion(3)
    args = tunable_conf(settings)["prover_args"]
    assert isinstance(args, list)
    assert "-solanaRecursionBound 3" in args
    assert not any("OptimisticRecursion" in a for a in args)


def test_optimistic_recursion_renders_with_a_value_and_keeps_its_reason():
    state = _state()
    out = _adjust(state, recursion_bound=2, optimistic_recursion=True)
    settings = _settings_after(state, out)
    assert settings.recursion == InlineRecursion(2, OptimisticRecursion(why=WHY))
    args = tunable_conf(settings)["prover_args"]
    assert isinstance(args, list)
    assert args[-2:] == ["-solanaRecursionBound 2", "-solanaOptimisticRecursion true"]


def test_optimistic_recursion_without_a_bound_is_refused():
    out = _adjust(_state(), optimistic_recursion=True)
    assert isinstance(out, str) and "at least 1" in out


def test_dropping_the_bound_under_optimistic_recursion_must_turn_it_off_too():
    on = TunableConf(recursion=InlineRecursion(2, OptimisticRecursion(why="w")))
    refused = _adjust(_state(on), recursion_bound=0)
    assert isinstance(refused, str) and "turn it off in the same call" in refused
    state = _state(on)
    out = _adjust(state, recursion_bound=0, optimistic_recursion=False)
    assert _settings_after(state, out) == TunableConf()


def test_a_recursion_bound_out_of_the_provers_range_is_refused():
    for bound in (-1, 64):
        out = _adjust(_state(), recursion_bound=bound)
        assert isinstance(out, str) and "between 0 and 63" in out


def test_a_recursion_bound_already_set_is_refused():
    out = _adjust(_state(), recursion_bound=0)
    assert isinstance(out, str) and "already 0" in out


def test_a_recursion_bound_change_without_a_reason_is_refused():
    out = _adjust(_state(), recursion_bound=2, why="")
    assert isinstance(out, str) and "non-empty `why`" in out


def test_turning_optimistic_recursion_off_leaves_the_bound():
    start = TunableConf(recursion=InlineRecursion(3, OptimisticRecursion(why="w")))
    edit = SettingsEdit(optimistic_recursion=OptimisticRecursionOff())
    assert merge_settings(start, edit) == TunableConf(recursion=InlineRecursion(3))


def test_raising_the_bound_keeps_optimistic_recursion():
    on = OptimisticRecursion(why="w")
    start = TunableConf(recursion=InlineRecursion(2, on))
    assert merge_settings(start, SettingsEdit(recursion_bound=4)) == TunableConf(
        recursion=InlineRecursion(4, on)
    )


def test_a_loop_edit_leaves_the_recursion_settings():
    start = TunableConf(recursion=InlineRecursion(2))
    assert merge_settings(start, SettingsEdit(loop_iter=3)) == TunableConf(
        loop_iter=3, recursion=InlineRecursion(2)
    )


def test_a_recursion_bound_change_invalidates_the_prover_stamp():
    before = _state()
    out = _adjust(before, recursion_bound=2)
    after = {**before, "prover_settings": _settings_after(before, out)}
    assert tuning_history(before) != tuning_history(after)


def test_turning_optimistic_recursion_on_without_a_reason_is_refused():
    state = _state(TunableConf(recursion=InlineRecursion(2)))
    out = _adjust(state, optimistic_recursion=True, why=" ")
    assert isinstance(out, str) and "non-empty `why`" in out


def test_turning_optimistic_recursion_off_does_not_require_a_reason():
    state = _state(TunableConf(recursion=InlineRecursion(2, OptimisticRecursion(why="w"))))
    out = _adjust(state, optimistic_recursion=False, why="")
    assert _settings_after(state, out) == TunableConf(recursion=InlineRecursion(2))


def test_optimistic_recursion_already_on_or_off_is_refused():
    on = _state(TunableConf(recursion=InlineRecursion(2, OptimisticRecursion(why="w"))))
    assert "already on" in str(_adjust(on, optimistic_recursion=True, why="w"))
    off = _state(TunableConf(recursion=InlineRecursion(2)))
    assert "already off" in str(_adjust(off, optimistic_recursion=False))


def test_a_new_reason_for_optimistic_recursion_goes_to_the_judge_and_not_the_prover():
    before = _state(TunableConf(recursion=InlineRecursion(2, OptimisticRecursion(why="old"))))
    out = _adjust(before, optimistic_recursion=True, why="new")
    after = {**before, "prover_settings": _settings_after(before, out)}
    assert after["prover_settings"] == TunableConf(
        recursion=InlineRecursion(2, OptimisticRecursion(why="new"))
    )
    assert "only the reason changed" in str(out)
    assert tuning_history(after) == tuning_history(before)  # type: ignore[arg-type]
    assert feedback_stamper(after) != feedback_stamper(before)  # type: ignore[arg-type]


def test_changing_one_bound_keeps_the_other_settings_reason():
    loops, recursion = OptimisticLoop(why="loops"), OptimisticRecursion(why="recursion")
    both = _state(TunableConf(optimistic_loop=loops, recursion=InlineRecursion(2, recursion)))

    deeper = _settings_after(both, _adjust(both, recursion_bound=3, why="new"))
    assert deeper.optimistic_loop == loops
    assert deeper.recursion == InlineRecursion(3, OptimisticRecursion(why="new"))

    longer = _settings_after(both, _adjust(both, loop_iter=9, why="new"))
    assert longer.optimistic_loop == OptimisticLoop(why="new")
    assert longer.recursion == InlineRecursion(2, recursion)
