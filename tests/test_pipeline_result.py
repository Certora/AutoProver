"""Tests for the run-level success/failure verdict of the shared pipeline result.

``CorePipelineResult.all_failed`` is the signal the autoprove/foundry entry points
translate into a non-zero exit code: a run in which *every* attempted component failed
to produce anything — it gave up (``GaveUp``), crashed (``BaseException``), or was cut short
by the budget (``Curtailed``) before publishing a partial — is a total failure. A partial is
not a delivery, but it is output. As long as one component delivered, the run succeeds regardless of
how many others gave up.
"""
from pathlib import Path
from typing import Any, cast

from composer.pipeline.ptypes import (
    ComponentOutcome, CorePipelineResult, Curtailed, Delivered, GaveUp,
)
from composer.spec.system_model import ContractComponentInstance


def _delivered() -> Delivered:
    # all_failed / n_delivered only branch on isinstance(result, Delivered); the wrapped
    # BackendResult is never inspected, so a placeholder is enough.
    return Delivered(result=cast(Any, None), deliverable=Path("composer_c.spec"))


def _curtailed_with_partial() -> Curtailed[Delivered]:
    return Curtailed(Delivered(result=cast(Any, None),
                               deliverable=Path("composer_c.spec.unverified")))


type _Outcome = Delivered | Curtailed[Delivered] | GaveUp | BaseException


def _outcome(result: _Outcome) -> ComponentOutcome:
    return ComponentOutcome(feat=cast(ContractComponentInstance, None), props=[], result=result)


def _result(*results: _Outcome) -> CorePipelineResult:
    outcomes = [_outcome(r) for r in results]
    return CorePipelineResult(
        n_components=len(outcomes), n_properties=0, outcomes=outcomes, failures=[],
    )


def test_all_delivered_is_not_a_failure():
    r = _result(_delivered(), _delivered())
    assert r.n_delivered == 2
    assert r.all_failed is False


def test_one_delivered_among_giveups_is_not_a_failure():
    r = _result(_delivered(), GaveUp(reason="x"), Exception("boom"))
    assert r.n_delivered == 1
    assert r.all_failed is False


def test_all_gave_up_is_a_failure():
    r = _result(GaveUp(reason="a"), GaveUp(reason="b"))
    assert r.n_delivered == 0
    assert r.all_failed is True


def test_all_crashed_is_a_failure():
    r = _result(Exception("boom"), RuntimeError("bang"))
    assert r.n_delivered == 0
    assert r.all_failed is True


def test_giveup_and_crash_mix_with_no_delivery_is_a_failure():
    r = _result(GaveUp(reason="a"), Exception("boom"))
    assert r.all_failed is True


def test_curtailed_partial_is_not_a_delivery_but_is_not_a_failure():
    # A budget-curtailed component published something, but under lifted gates, so it is not a
    # delivery. It is still output a consumer receives, so a run whose only output is partials is
    # not a total failure: the exit code would tell the cloud the run produced nothing (U21).
    r = _result(_curtailed_with_partial(), Curtailed(None))
    assert r.n_delivered == 0
    assert r.n_partial == 1
    assert r.all_failed is False


def test_curtailed_before_publishing_anything_is_a_failure():
    r = _result(Curtailed(None), Curtailed(None, detail="stopped"), GaveUp(reason="a"))
    assert r.n_partial == 0
    assert r.all_failed is True


def test_one_delivered_among_curtailed_is_not_a_failure():
    r = _result(_delivered(), _curtailed_with_partial(), Curtailed(None, detail="stopped"))
    assert r.n_delivered == 1
    assert r.all_failed is False


def test_empty_outcomes_is_not_reported_as_failure():
    # A run that formalizes nothing returns an empty outcome set; the guard keeps "all of
    # nothing" from being reported as a total failure.
    r = _result()
    assert r.n_delivered == 0
    assert r.all_failed is False


def test_partials_without_a_delivery_are_only_partials():
    r = _result(_curtailed_with_partial(), Curtailed(None))
    assert r.only_partials is True


def test_one_delivery_is_not_only_partials():
    r = _result(_delivered(), _curtailed_with_partial())
    assert r.only_partials is False


def test_a_run_with_no_partials_is_not_only_partials():
    # Nothing delivered and nothing published: this is all_failed.
    r = _result(Curtailed(None), Curtailed(None))
    assert r.all_failed is True
    assert r.only_partials is False


def test_a_run_that_formalized_nothing_is_not_only_partials():
    # A property_generation run, or one stopped after its properties, returns no outcomes.
    r = _result()
    assert r.only_partials is False


def test_a_giveup_beside_a_partial_is_only_partials_without_blaming_the_budget():
    r = _result(GaveUp(reason="x"), _curtailed_with_partial())
    assert r.only_partials is True
    assert "budget stopped every component" not in r.curtailed_headline
    assert "1 published a partial" in r.curtailed_headline
