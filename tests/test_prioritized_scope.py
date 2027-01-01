"""A prioritized run checks a property at its own component's entry points.

A component's extraction may state a property over other components' entry points too. A
prioritized run formalizes one component, so such a property is narrowed to that component's entry
points, and the author, the judge, the ranker and the report are all told so.
"""

import pytest

from composer.spec.prioritize import (
    Candidate, PropertyGroup, PropertyRanking, RankedProperty, Reach, build_candidates, narrowed,
    select,
)
from composer.spec.types import (
    ComponentName, PropertyFormulation, PropertyTitle, ScopedPropertyFormulation,
)
from composer.templates.loader import load_jinja_template

WITHDRAWAL = ["withdraw"]
SPLIT_MERGE = ["split", "merge"]


def _prop(title: str, description: str) -> PropertyFormulation:
    return PropertyFormulation(title=PropertyTitle(title), sort="invariant", description=description)


FLOOR = _prop("floor", "The balance floor holds after withdraw, split and merge.")
CLOSES = _prop("closes", "A full withdraw closes the account.")
SPLIT_ONLY = _prop("split_only", "split never creates lamports.")


def _flat(text: str) -> str:
    return " ".join(text.split())


# --- scoping ---------------------------------------------------------------


def _candidates() -> list[Candidate]:
    # Unit 2 contributes entry points but no property, as a unit whose extraction found nothing.
    return build_candidates(
        [
            (0, ComponentName("Withdrawal"), [FLOOR, CLOSES, SPLIT_ONLY]),
            (1, ComponentName("Split"), [SPLIT_ONLY]),
            (2, ComponentName("Lamports"), []),
        ],
        {0: WITHDRAWAL, 1: SPLIT_MERGE, 2: ["move_lamports"]},
    )


def test_a_candidate_records_what_names_other_components_entry_points():
    withdrawal, split, _ = _candidates()
    assert withdrawal.reach == {
        "floor": Reach(own=["withdraw"], others=["split", "merge"]),
        "split_only": Reach(own=[], others=["split"]),
    }
    assert split.reach == {}


def test_a_backend_without_entry_points_narrows_nothing():
    (cand,) = build_candidates([(0, ComponentName("Vault"), [FLOOR])])
    assert cand.reach == {}
    assert narrowed(cand, [FLOOR.title]) == [FLOOR]


def test_narrowing_keeps_the_order_and_drops_what_has_nowhere_to_be_checked():
    props = narrowed(_candidates()[0], [FLOOR.title, SPLIT_ONLY.title, CLOSES.title])
    assert props == [
        ScopedPropertyFormulation(
            **FLOOR.model_dump(), checked_at=["withdraw"], excluded=["split", "merge"],
        ),
        CLOSES,
    ]


def test_the_scope_changes_the_property_digest():
    # The formalization cache key is built from model_dump_json.
    assert _scoped_floor().model_dump_json() != FLOOR.model_dump_json()


# --- the ranker --------------------------------------------------------------


def _ranking(*scores: tuple[str, PropertyFormulation, int]) -> PropertyRanking:
    """Each property in a group of its own."""
    keys = [((ComponentName(label), p.title), score) for label, p, score in scores]
    return PropertyRanking(
        ranked=[
            RankedProperty(key=k, score=s, critical_match=False, rationale="r") for k, s in keys
        ],
        groups=[PropertyGroup(claim=f"claim:{k[1]}", members=[k]) for k, _ in keys],
        justification="j",
    )


def test_a_property_the_run_cannot_check_does_not_decide_the_focus():
    sel = select(_candidates(), _ranking(
        ("0: Withdrawal", SPLIT_ONLY, 90), ("0: Withdrawal", FLOOR, 50),
        ("0: Withdrawal", CLOSES, 10), ("1: Split", SPLIT_ONLY, 20),
    ))
    assert sel.titles == ["floor"]
    assert narrowed(sel.candidate, sel.titles)


def test_a_run_that_could_check_nothing_says_so():
    cands = build_candidates(
        [(0, ComponentName("Withdrawal"), [SPLIT_ONLY])], {0: WITHDRAWAL, 1: SPLIT_MERGE},
    )
    with pytest.raises(ValueError, match="has nothing to check"):
        select(cands, _ranking(("0: Withdrawal", SPLIT_ONLY, 90)))


def _ranker_prompts(candidates: list[Candidate]) -> tuple[str, str]:
    return (
        _flat(load_jinja_template(
            "property_prioritization_system.j2", narrows=any(c.reach for c in candidates),
        )),
        _flat(load_jinja_template(
            "property_prioritization_prompt.j2", contract_name="stake", candidates=candidates,
        )),
    )


def test_the_ranker_is_told_what_will_be_narrowed():
    system, listing = _ranker_prompts(_candidates())
    plain_system, plain_listing = _ranker_prompts(
        build_candidates([(0, ComponentName("Withdrawal"), [FLOOR, CLOSES])])
    )
    assert "split, merge" in listing
    assert "other components' entry points" in system
    # A backend that narrows nothing gets neither.
    assert "other components' entry points" not in plain_system
    assert "split, merge" not in plain_listing


# --- the author and the judge -------------------------------------------------------


def _scoped_floor() -> ScopedPropertyFormulation:
    (floor,) = narrowed(_candidates()[0], [FLOOR.title])
    assert isinstance(floor, ScopedPropertyFormulation)
    return floor


def _author_prompt(props: list[PropertyFormulation]) -> str:
    from composer.spec.cvlr.author import CvlrPropertyGenParams, _PropertyGenTemplate

    params: CvlrPropertyGenParams = {
        "context": None,
        "properties": props,
        "program": "stake",
        "module": "withdrawal",
        "cvlr_versions": "cvlr 0.6.3",
        "sort": "existing",
        "focused": True,
    }
    return _flat(_PropertyGenTemplate.bind(params).render_to(load_jinja_template))


def _judge_prompt(props: list[PropertyFormulation]) -> str:
    from composer.spec.cvlr.author import _JudgeTemplate

    return _flat(_JudgeTemplate.bind(
        {"properties": props, "context": None, "sort": "existing", "program": "stake"}
    ).render_to(load_jinja_template))


def test_the_author_is_told_the_scope():
    text = _author_prompt([_scoped_floor(), CLOSES])
    assert "this run checks the property at withdraw only" in text
    assert "so split, merge are out of its scope: write no rule for them and record no skip" in text
    assert text.count("Scope:") == 1


def test_the_judge_is_told_the_scope():
    text = _judge_prompt([_scoped_floor(), CLOSES])
    assert "this run checks the property at withdraw only" in text
    assert "Do not ask for rules or skips for them" in text
    assert text.count("Scope:") == 1


def test_an_unscoped_batch_renders_no_scope():
    assert "Scope:" not in _author_prompt([CLOSES])
    assert "Scope:" not in _judge_prompt([CLOSES])
