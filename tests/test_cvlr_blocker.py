"""The typed account of why the Prover could not establish a property.

The author states it on a skip and on the unestablished part of a mapping. The judge sees it, and
the report carries it.
"""

import pathlib

import pytest

from composer.authoring.state import SkippedProperty, spec_digest
from composer.authoring.tools import SkipScope
from composer.pipeline.core import Delivered
from composer.spec.blocker import Blocker, BlockerKind, Unestablished
from composer.spec.cvlr.author import RecordCvlrSkip, _skip_lines
from composer.spec.cvlr.harness import GeneratedHarness
from composer.spec.cvlr.state import (
    PropertyRuleMapping,
    validate_blocker,
    validate_unestablished,
)
from composer.spec.source.report.collect import ReportComponentInput, collect
from composer.spec.types import PropertyFormulation

_TIMEOUT = Blocker(kind=BlockerKind.TIMEOUT, functions=["crate::vault::shares_for_deposit"])


async def _record(**args):
    tool = RecordCvlrSkip(
        property_title="rounding", state={"messages": []}, tool_call_id="t", **args
    )
    token = RecordCvlrSkip._dep_ctx.set(SkipScope(titles=lambda: ["rounding"]))
    try:
        return await tool.run()
    finally:
        RecordCvlrSkip._dep_ctx.reset(token)


@pytest.mark.asyncio
async def test_a_skip_records_its_blocker():
    out = await _record(reason="timed out in runs 2-5", blocker=_TIMEOUT)
    assert not isinstance(out, str)
    assert out.update["skipped"] == [
        SkippedProperty(
            property_title="rounding", reason="timed out in runs 2-5", blocker=_TIMEOUT
        )
    ]


@pytest.mark.asyncio
async def test_a_skip_that_does_not_blame_the_prover_needs_no_blocker():
    out = await _record(reason="the program has no such instruction")
    assert not isinstance(out, str)
    assert out.update["skipped"][0].blocker is None


@pytest.mark.asyncio
@pytest.mark.parametrize("functions", [[], ["anchor_lang::prelude::Signer::try_from"]])
async def test_a_skip_is_refused_when_its_blocker_names_no_program_function(functions):
    out = await _record(
        reason="[3003]", blocker=Blocker(kind=BlockerKind.ANALYSIS_ERROR, functions=functions)
    )
    assert isinstance(out, str) and "`blocker` names" in out


def test_the_judge_sees_the_blocker_beside_the_reason():
    skip = SkippedProperty(property_title="rounding", reason="timed out", blocker=_TIMEOUT)
    assert _skip_lines(skip) == [
        "  Property rounding: timed out",
        "    Blocker: timeout, decided by crate::vault::shares_for_deposit",
    ]
    assert len(_skip_lines(skip.model_copy(update={"blocker": None}))) == 1


def test_publish_names_the_property_whose_blocker_is_malformed():
    outside = Blocker(kind=BlockerKind.UNMODELED_CALL, functions=["spl_token::transfer"])
    mappings = [
        PropertyRuleMapping(
            property_title="conserved",
            rules=["rule_a"],
            unestablished=Unestablished(part="the vault balance", blocker=outside),
        ),
        PropertyRuleMapping(
            property_title="capped",
            rules=["rule_b"],
            unestablished=Unestablished(part="the dust case", blocker=_TIMEOUT),
        ),
    ]
    err = validate_unestablished(mappings)
    assert err is not None and "'conserved'" in err and "'capped'" not in err
    assert validate_unestablished(mappings[1:]) is None
    assert validate_blocker(_TIMEOUT) is None


def test_a_mapping_cached_with_a_plain_string_still_loads():
    mapping = PropertyRuleMapping.model_validate(
        {"property_title": "capped", "rules": ["rule_b"], "unestablished": "the dust case"}
    )
    assert mapping.unestablished == Unestablished(part="the dust case")


def test_the_digest_moves_with_the_blocker_and_only_with_one():
    plain = SkippedProperty(property_title="rounding", reason="r")
    blocked = plain.model_copy(update={"blocker": _TIMEOUT})
    other = plain.model_copy(
        update={"blocker": _TIMEOUT.model_copy(update={"kind": BlockerKind.LOOP_BOUND})}
    )
    assert len({spec_digest("s", [skip]) for skip in (plain, blocked, other)}) == 3


@pytest.mark.asyncio
async def test_the_report_carries_both_blockers():
    result = GeneratedHarness(
        commentary="c",
        harness="h",
        skipped=[SkippedProperty(property_title="rounding", reason="r", blocker=_TIMEOUT)],
        property_rules=[
            PropertyRuleMapping(
                property_title="capped",
                rules=["rule_b"],
                unestablished=Unestablished(part="the dust case", blocker=_TIMEOUT),
            )
        ],
    )

    async def no_verdicts(_formalized):
        return {}

    props = [
        PropertyFormulation(title=title, sort="safety_property", description=title)
        for title in ("rounding", "capped")
    ]
    properties, _rules, skipped, *_ = await collect(
        [
            ReportComponentInput(
                name="Vault", props=props, formalized=Delivered(result, pathlib.Path("vault.rs"))
            )
        ],
        fetch_verdicts=no_verdicts,
    )
    assert skipped[0].blocker == _TIMEOUT
    assert properties[0].unestablished == "the dust case"
    assert properties[0].unestablished_blocker == _TIMEOUT
