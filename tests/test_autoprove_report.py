"""Tests for the autoprove report package (composer.spec.source.report).

Property-keyed (schema 3.0). Covers the pure pieces — in-memory collect against a
fake POU (driven through the real prover adapter, so the `NodeStatus -> Outcome`
translation is exercised), outcome aggregation, grouping + fallback, coverage's
property-partition, HTML render — plus the build orchestrator. No DB / no real LLM /
no real prover: POU is faked, the grouping LLM is a `BaseChatModel` stub whose
structured output is preset (so the real `call_grouping_llm` — templates + parsing —
still runs), and inputs are in-memory `GeneratedCVL` (or `None` for a give-up/crash,
which is how a caller hands a gap to the report layer).
"""
from types import SimpleNamespace
from typing import Any, cast
import pathlib

import pytest
from pydantic import ValidationError as PydanticValidationError
from prover_output_utility.models import NodeStatus
from prover_output_utility import ProverOutputAPI
from langchain_core.exceptions import OutputParserException
from langchain_core.language_models import BaseChatModel
from langchain_core.outputs import ChatResult
from langchain_core.runnables import Runnable, RunnableLambda

from composer.spec.types import PropertyFormulation, PropertyType
from composer.authoring.state import SkippedProperty
from composer.spec.cvl_generation import GeneratedCVL, PropertyRuleMapping

from composer.pipeline.core import Curtailed, Delivered

from composer.spec.source.artifacts import ComponentSpec, ProverArtifactStore
from composer.spec.source.report import build
from composer.spec.source.report.collect import Abandoned, ReportComponentInput, RuleNote, collect
from composer.spec.source.report.coverage import ValidationError, validate
from composer.spec.source.report import grouping
from composer.spec.source.report.grouping import (
    FALLBACK_SLUG, GroupingResult, PropertyGroupDraft, aggregate_status, group_status,
    build_fallback_grouping, build_groups,
)
from composer.spec.source.report.render import render_html
from composer.spec.source.report.schema import (
    AutoProverReport, ConfCoverage, ConfinedBuilds, ConfRunRecord, ConfStatusCounts, CoverageReport, CurtailedComponent, CurtailedSkip, DraftedProperty, EvaluatedInputs, EvaluationSummary, Finding, FindingProvenance, FormalizedProperty,
    AppliedEditRecord, GaveUpComponent, GroupStatus, ImpactLevel, IssueContent, LikelihoodLevel,
    Mutant, MutationReport, Outcome, PropertyCounts, PropertyCoverage, PropertyGroup, RuleFeedback, RuleOutcomeCounts, RuleVerdict, SeverityTier, SkippedClaim,
    SourceEditRecord, SpecCoverageScore, SpecStatusCounts, UnconfinedBuilds, DeprioritizedProperty, Prioritization,
    PursuedProperty, Lemma, RuleKind, StandIn, UnitDeliverable,
)
from composer.spec.types import ComponentName, PropertyTitle
from composer.spec.source.report_prover import (
    job_input, make_prover_fetcher, make_run_link_fetcher, rule_kinds,
)
from composer.spec.source.report.collect import Abandoned, RuleEvidence, UntracedEvidence
from composer.spec.source.report.findings import FindingDraft, build_findings
from composer.spec.source.cex_capture import CexAnalysisStore, UntracedViolation


# ---------------------------------------------------------------------------
# Fakes / builders
# ---------------------------------------------------------------------------

def _fake_check(rule_name, status, line=None, duration=None, file: str | None = "autospec_Increment.spec"):
    """Stand-in CheckResult. ``status`` is a POU `NodeStatus` (the prover adapter maps it to an
    `Outcome`). ``file`` is the spec the rule is defined in (POU's source location); pass
    ``file=None`` to simulate POU not reporting one."""
    sl = SimpleNamespace(file=file, line=line)
    return SimpleNamespace(rule_name=rule_name, status=status, duration=duration, source_location=sl)


class _FakeAPI_Impl:
    """Stand-in for ProverOutputAPI: get_all_checks(link) -> list of checks, and
    get_treeview_status(link) -> the run's tree view."""
    def __init__(self, by_link: dict[str, list], trees: dict[str, dict] | None = None):
        self.by_link = by_link
        self.trees = trees or {}

    def get_all_checks(self, link):
        return self.by_link.get(link, [])

    def get_treeview_status(self, link):
        return self.trees.get(link, {"rules": []})


def _FakeAPI(by_link: dict[str, list], trees: dict[str, dict] | None = None) -> ProverOutputAPI:
    return cast(ProverOutputAPI, _FakeAPI_Impl(by_link, trees))


def _fetcher(by_link: dict[str, list], trees: dict[str, dict] | None = None):
    """The real prover `VerdictFetcher` over a fake POU — exercises the NodeStatus->Outcome map."""
    return make_prover_fetcher(_FakeAPI(by_link, trees))


def _node(name: str, node_type: str, satisfy: bool | None, *children: dict) -> dict:
    """A tree-view node; ``satisfy`` is its ``isSatisfyRule``, absent when ``None``."""
    flag = {} if satisfy is None else {"isSatisfyRule": satisfy}
    return {"name": name, "nodeType": node_type, **flag, "children": list(children)}


def _prop(title, desc, *, sort: PropertyType = "safety_property") -> PropertyFormulation:
    return PropertyFormulation(title=title, sort=sort, description=desc)


def _gen(mapping: dict[str, list[str]] | None = None,
         skipped: dict[str, str] | None = None,
         link: str | None = "L1",
         run_link_specs: list[tuple[str, str]] | None = None) -> GeneratedCVL:
    """A successful generation result: ``mapping`` is property_title -> [rule names];
    ``skipped`` is property_title -> reason. ``run_link_specs`` are (link, the spec it verified) the
    report fetches verdicts from and keys each rule on; defaults to ``[(link, "s.spec")]``."""
    return GeneratedCVL(
        commentary="",
        property_rules=[PropertyRuleMapping(property_title=t, rules=rs, spec_file="s.spec")
                        for t, rs in (mapping or {}).items()],
        skipped=[SkippedProperty(property_title=t, reason=r)
                 for t, r in (skipped or {}).items()],
        final_link=link,
        run_link_specs=(run_link_specs if run_link_specs is not None
                        else ([(link, "autospec_C.spec")] if link else [])),
    )


def _input(
    name: str,
    unit_file: str,
    props: list[PropertyFormulation],
    result: GeneratedCVL | None,
    gave_up_reason: str = "gave up",
) -> ReportComponentInput[GeneratedCVL]:
    return ReportComponentInput(
        name=name,
        props=props,
        formalized=(
            Delivered(result, pathlib.Path(unit_file))
            if result is not None
            else Abandoned(gave_up_reason)
        ),
    )


def _curtailed_input(
    name, props, result: GeneratedCVL | None, link: str | None = None, detail: str | None = None,
) -> ReportComponentInput[GeneratedCVL]:
    """A budget-curtailed component: ``result`` is the partial the author published under lifted
    gates (quarantined on disk), or ``None`` when the run stopped before anything was published."""
    partial = (
        Delivered(
            deliverable=pathlib.Path(f"autospec_{name}.spec.unverified"),
            result=result.model_copy(update={"final_link": link}),
        )
        if result is not None else None
    )
    return ReportComponentInput(name=name, props=props, formalized=Curtailed(partial, detail))


def _fp(component, title, refs, desc="d", sort: PropertyType = "safety_property") -> FormalizedProperty:
    return FormalizedProperty(component=component, title=title,
                              sort=sort, description=desc, rule_refs=refs)


def _rv(spec, name, outcome=Outcome.GOOD) -> RuleVerdict:
    return RuleVerdict(name=name, spec_file=spec, outcome=outcome)


def _pg(slug, members, status=GroupStatus.GOOD) -> PropertyGroup:
    return PropertyGroup(slug=slug, title="T", description="d", status=status, members=members)


class _StructuredStubModel(BaseChatModel):
    """A `BaseChatModel` whose structured-output binding returns a preset object, so tests drive the
    real caller (template rendering + the `isinstance` check) without a live model."""
    output: Any

    def with_structured_output(self, schema, **kwargs) -> Runnable:  # type: ignore[override]
        out = self.output
        return RunnableLambda(lambda _messages: out)

    def _generate(self, messages, stop=None, run_manager=None, **kwargs) -> ChatResult:
        raise NotImplementedError("stub is structured-output only")

    @property
    def _llm_type(self) -> str:
        return "structured-stub"


# ---------------------------------------------------------------------------
# collect (async, in-memory)
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_collect_joins_properties_to_rules_and_verdicts():
    props = [_prop("count_increases", "count up by one"),
             _prop("count_eq_sum", "count == sum", sort="invariant")]
    gen = _gen({"count_increases": ["increment_increases_count"], "count_eq_sum": ["countEqualsSum"]},
               run_link_specs=[("L1", "autospec_Increment.spec")])
    fetch = _fetcher({"L1": [
        _fake_check("increment_increases_count", NodeStatus.VERIFIED, line=12, duration=1.5),
        _fake_check("countEqualsSum", NodeStatus.VIOLATED, line=40),
    ]})

    properties, rules, skipped, gave_up, curtailed, dropped = await collect(
        [_input("Increment", "autospec_Increment.spec", props, gen)], fetch_verdicts=fetch)

    assert [p.title for p in properties] == ["count_increases", "count_eq_sum"]
    assert properties[0].component == "Increment"
    assert properties[0].rule_refs == [("autospec_Increment.spec", "increment_increases_count")]
    by_ref = {r.ref: r for r in rules}
    r = by_ref[("autospec_Increment.spec", "increment_increases_count")]
    assert r.outcome == Outcome.GOOD and r.line == 12 and r.duration_seconds == 1.5
    assert r.prover_link == "L1"
    assert by_ref[("autospec_Increment.spec", "countEqualsSum")].outcome == Outcome.BAD
    assert skipped == [] and gave_up == [] and curtailed == [] and dropped == 0


@pytest.mark.asyncio
async def test_collect_stamps_each_rule_with_the_run_that_proved_it():
    """With rule-striping a component's rules are proven across several runs; each rule's
    ``prover_link`` is the run that produced its verdict, not the last (``final_link``) one."""
    props = [_prop("p_a", "rule a"), _prop("p_b", "rule b")]
    gen = _gen({"p_a": ["rule_a"], "p_b": ["rule_b"]}, link="LB",
               run_link_specs=[("LA", "autospec_C.spec"), ("LB", "autospec_C.spec")])
    fetch = _fetcher({
        "LA": [_fake_check("rule_a", NodeStatus.VERIFIED)],
        "LB": [_fake_check("rule_b", NodeStatus.VIOLATED)],
    })

    _properties, rules, *_ = await collect(
        [_input("C", "autospec_C.spec", props, gen)], fetch_verdicts=fetch)

    by_ref = {r.ref: r for r in rules}
    assert by_ref[("autospec_C.spec", "rule_a")].prover_link == "LA"  # not the final link LB
    assert by_ref[("autospec_C.spec", "rule_b")].prover_link == "LB"


@pytest.mark.asyncio
async def test_collect_normalizes_jobstatus_run_links_to_output_view():
    """``run_links`` carry raw ``/jobStatus/`` job URLs, but POU's ``get_all_checks`` only accepts the
    ``/output/`` view. Regression: an unnormalized link made ``get_all_checks`` fail and every rule
    read UNKNOWN even though the prover verified it. Each striped run link is normalized independently."""
    job_a = "https://prover.certora.com/jobStatus/22224/aaa?anonymousKey=k1"
    job_b = "https://prover.certora.com/jobStatus/22224/bbb?anonymousKey=k2"
    out_a = job_a.replace("/jobStatus/", "/output/")
    out_b = job_b.replace("/jobStatus/", "/output/")
    props = [_prop("p_a", "rule a"), _prop("p_b", "rule b")]
    gen = _gen({"p_a": ["rule_a"], "p_b": ["rule_b"]}, link=job_a,
               run_link_specs=[(job_a, "autospec_C.spec"), (job_b, "autospec_C.spec")])
    fetch = _fetcher({  # keyed on the /output/ view only — a raw /jobStatus/ lookup finds nothing
        out_a: [_fake_check("rule_a", NodeStatus.VERIFIED)],
        out_b: [_fake_check("rule_b", NodeStatus.VIOLATED)],
    })

    _properties, rules, *_ = await collect(
        [_input("C", "autospec_C.spec", props, gen)], fetch_verdicts=fetch)

    by_ref = {r.ref: r for r in rules}
    assert by_ref[("autospec_C.spec", "rule_a")].outcome == Outcome.GOOD
    assert by_ref[("autospec_C.spec", "rule_a")].prover_link == out_a  # stamped as the /output/ view
    assert by_ref[("autospec_C.spec", "rule_b")].outcome == Outcome.BAD
    assert by_ref[("autospec_C.spec", "rule_b")].prover_link == out_b


def test_rule_kinds_reads_the_flag_of_the_checks_a_rule_counts():
    """Shapes the Prover writes (EVMVerifier #8920): a CVL rule's flag is on the checks it splits
    into, a Solana rule's on the rule itself; sanity checks are not the rule's claim."""
    tree = {"rules": [
        _node("cvl_satisfy", "ROOT", False,
              _node("rule_not_vacuous", "SANITY", False),
              _node("Satisfy_x", "ASSERT_SUBRULE_AUTO_GEN", True,
                    _node("x == 5", "VIOLATED_ASSERT", None))),
        _node("cvl_mixed", "ROOT", False,
              _node("Satisfy_x", "ASSERT_SUBRULE_AUTO_GEN", True),
              _node("Assertions", "ASSERT_SUBRULE_AUTO_GEN", False)),
        _node("cvl_parametric_assert", "ROOT", False,
              _node("f()", "METHOD_INSTANTIATION", False, _node("rule_not_vacuous", "SANITY", False))),
        _node("solana_satisfy", "ROOT", True, _node("satisfy reached", "VIOLATED_ASSERT", None)),
        _node("solana_assert", "ROOT", False,
              _node("Assertions", "ASSERT_SUBRULE_AUTO_GEN", False),
              _node("rule_not_vacuous_cvlr", "SANITY", True)),
        _node("errored", "ROOT", None),
        {**_node("errored_split", "ROOT", None,
                 _node("Satisfy_x", "ASSERT_SUBRULE_AUTO_GEN", True),
                 _node("Assertions", "ASSERT_SUBRULE_AUTO_GEN", None)), "status": "ERROR"},
    ]}
    assert rule_kinds(tree) == {
        "cvl_satisfy": RuleKind.SATISFY,
        "cvl_mixed": RuleKind.ASSERT_AND_SATISFY,
        "cvl_parametric_assert": RuleKind.ASSERT,
        "solana_satisfy": RuleKind.SATISFY,
        "solana_assert": RuleKind.ASSERT,
    }


@pytest.mark.asyncio
async def test_collect_stamps_each_rule_with_its_kind():
    props = [_prop("p", "reachable")]
    gen = _gen({"p": ["sat", "plain", "old"]})
    fetch = _fetcher(
        {"L1": [_fake_check(n, NodeStatus.VERIFIED) for n in ("sat", "plain", "old")]},
        {"L1": {"rules": [
            _node("sat", "ROOT", True), _node("plain", "ROOT", False), _node("old", "ROOT", None),
        ]}},
    )

    _properties, rules, *_ = await collect(
        [_input("C", "autospec_C.spec", props, gen)], fetch_verdicts=fetch)

    assert {r.name: r.kind for r in rules} == {
        "sat": RuleKind.SATISFY, "plain": RuleKind.ASSERT, "old": None,
    }


@pytest.mark.asyncio
async def test_collect_splits_skipped_property_into_gap():
    props = [_prop("p_done", "formalized"), _prop("p_skip", "cannot express in CVL")]
    gen = _gen({"p_done": ["r1"]}, skipped={"p_skip": "needs a ghost"})
    fetch = _fetcher({"L1": [_fake_check("r1", NodeStatus.VERIFIED)]})

    properties, _rules, skipped, gave_up, _curtailed, _dropped = await collect(
        [_input("C", "autospec_C.spec", props, gen)], fetch_verdicts=fetch)

    assert [p.title for p in properties] == ["p_done"]
    assert [(s.component, s.title, s.reason) for s in skipped] == [("C", "p_skip", "needs a ghost")]
    assert gave_up == []


@pytest.mark.asyncio
async def test_collect_abandoned_result_is_a_gap_that_says_why():
    """A component that produced nothing (gave up, or crashed) is a formalization gap — all its
    properties unimplemented, no per-property reason.

    Its *component*-level reason is carried, which it was not until a CVLR run gave up twice on one
    prover limitation, diagnosed it exactly, named the tuning directive that would have fixed it,
    and had all of that discarded at this boundary because the input type was `None`."""
    props = [_prop("p1", "d1")]
    properties, rules, skipped, gave_up, curtailed, dropped = await collect(
        [_input("C", "autospec_C.spec", props, None, gave_up_reason="[3308] on VaultError")],
        fetch_verdicts=_fetcher({}))
    assert properties == [] and rules == [] and skipped == [] and curtailed == [] and dropped == 0
    assert [g.component for g in gave_up] == ["C"]
    assert [p.title for p in gave_up[0].properties] == ["p1"]
    assert gave_up[0].reason == "[3308] on VaultError"


@pytest.mark.asyncio
async def test_collect_routes_curtailed_component_without_fetching():
    """A budget-curtailed component contributes nothing to properties/rules; its properties are
    partitioned by disposition into the appendix record, and its verdicts are never fetched (the
    fetcher spy would record the call — and its link deliberately maps to a verdict that would
    otherwise register a rule)."""
    good = _input("C", "autospec_C.spec", [_prop("p1", "d1")], _gen({"p1": ["r1"]}, link="Lc"))
    cut = _curtailed_input(
        "D",
        [_prop("q_drafted", "dq"), _prop("q_skip", "ds"), _prop("q_lost", "dl")],
        _gen({"q_drafted": ["draft_rule"]}, skipped={"q_skip": "budget exhausted"}),
        link="Ld",
    )
    base = _fetcher({
        "Lc": [_fake_check("r1", NodeStatus.VERIFIED)],
        "Ld": [_fake_check("draft_rule", NodeStatus.VERIFIED, file="autospec_D.spec.unverified")],
    })
    fetched: list[str] = []

    async def fetch(formalized):
        fetched.append(formalized.unit_file)
        return await base(formalized)

    properties, rules, skipped, gave_up, curtailed, dropped = await collect(
        [good, cut], fetch_verdicts=fetch)

    assert fetched == ["autospec_C.spec"]
    assert [p.title for p in properties] == ["p1"]
    assert [r.name for r in rules] == ["r1"]
    assert skipped == [] and gave_up == [] and dropped == 0
    (c,) = curtailed
    assert c.component == "D"
    assert c.artifact == "autospec_D.spec.unverified"
    assert c.run_link == "Ld"
    assert [(d.title, d.units) for d in c.drafted] == [("q_drafted", ["draft_rule"])]
    assert [(s.title, s.reason) for s in c.skipped] == [("q_skip", "budget exhausted")]
    assert [p.title for p in c.unattempted] == ["q_lost"]


@pytest.mark.asyncio
async def test_collect_curtailed_without_partial_is_all_unattempted():
    """A hard budget stop published nothing: no artifact, no run link, every inferred property
    lands in ``unattempted``."""
    props = [_prop("p1", "d1"), _prop("p2", "d2")]
    properties, rules, _s, gave_up, curtailed, _d = await collect(
        [_curtailed_input("C", props, None, detail="Token cost budget exhausted")],
        fetch_verdicts=_fetcher({}),
    )
    assert properties == [] and rules == [] and gave_up == []
    (c,) = curtailed
    assert c.artifact is None and c.run_link is None
    assert c.detail == "Token cost budget exhausted"
    assert c.drafted == [] and c.skipped == []
    assert [p.title for p in c.unattempted] == ["p1", "p2"]


@pytest.mark.asyncio
async def test_collect_drops_and_counts_orphan_rules():
    """A rule the prover reported but no property maps to is dropped and counted."""
    gen = _gen({"p1": ["r1"]})
    fetch = _fetcher({"L1": [
        _fake_check("r1", NodeStatus.VERIFIED),
        _fake_check("sanity_helper", NodeStatus.VERIFIED),  # referenced by nothing
    ]})
    _props, rules, _skipped, _gave_up, _curtailed, dropped = await collect(
        [_input("C", "autospec_C.spec", [_prop("p1", "d1")], gen)], fetch_verdicts=fetch)
    assert [r.name for r in rules] == ["r1"]
    assert dropped == 1


@pytest.mark.asyncio
async def test_collect_keeps_orphan_rules_when_asked():
    """A run over specs it did not write keeps every rule the prover reported, claimed or not."""
    gen = _gen({"p1": ["r1"]})
    fetch = _fetcher({"L1": [
        _fake_check("r1", NodeStatus.VERIFIED),
        _fake_check("users_own_rule", NodeStatus.VIOLATED),
    ]})
    props, rules, _skipped, _gave_up, _curtailed, dropped = await collect(
        [_input("C", "autospec_C.spec", [_prop("p1", "d1")], gen)],
        fetch_verdicts=fetch, keep_orphans=True,
    )
    assert sorted(r.name for r in rules) == ["r1", "users_own_rule"]
    assert dropped == 0
    assert [ref for p in props for ref in p.rule_refs] == [("autospec_C.spec", "r1")]


@pytest.mark.asyncio
async def test_collect_backfills_unknown_for_unproven_referenced_rule():
    gen = _gen({"p1": ["r1"]})
    fetch = _fetcher({"L1": []})  # prover reported no checks
    properties, rules, _s, _g, _c, dropped = await collect(
        [_input("C", "autospec_C.spec", [_prop("p1", "d1")], gen)], fetch_verdicts=fetch)
    assert [(r.name, r.outcome, r.spec_file) for r in rules] == [("r1", Outcome.UNKNOWN, "autospec_C.spec")]
    assert properties[0].rule_refs == [("autospec_C.spec", "r1")]
    assert dropped == 0


@pytest.mark.asyncio
async def test_collect_ignores_a_run_that_does_not_account_for_the_published_spec():
    """A last run recorded against a different spec state contributes no verdicts: its results
    describe other text. The rule renders UNKNOWN and the coverage warning names it."""
    gen = _gen({"p1": ["r1"]}, link="L_stale").model_copy(update={"run_link_specs": []})
    fetch = _fetcher({"L_stale": [_fake_check("r1", NodeStatus.VERIFIED, file="autospec_C.spec")]})

    properties, rules, _s, _g, _c, _d = await collect(
        [_input("C", "autospec_C.spec", [_prop("p1", "d1")], gen)], fetch_verdicts=fetch)

    assert [(r.name, r.outcome, r.prover_link) for r in rules] == [("r1", Outcome.UNKNOWN, None)]
    cov = validate(properties=properties, rules=rules, groups=[_pg("g", [("C", "p1")])],
                   skipped=[], gave_up=[], curtailed=[], dropped_orphan_rules=0)
    assert any("r1" in w for w in cov.warnings)


@pytest.mark.asyncio
async def test_collect_reads_a_verdict_from_the_scoped_run_that_proved_it():
    """Completion reached piecemeal: the full run left one rule unproved and a scoped re-run
    proved it. Both rules carry a verdict, each linked to the run that produced it."""
    gen = _gen({"p1": ["r_full", "r_scoped"]}, link="L_full")
    gen = gen.model_copy(update={"run_link_specs": [("L_full", "autospec_C.spec"),
                                                    ("L_scoped", "autospec_C.spec")]})
    fetch = _fetcher({
        "L_full": [_fake_check("r_full", NodeStatus.VERIFIED, file="autospec_C.spec")],
        "L_scoped": [_fake_check("r_scoped", NodeStatus.VERIFIED, file="autospec_C.spec")],
    })

    _p, rules, _s, _g, _c, _d = await collect(
        [_input("C", "autospec_C.spec", [_prop("p1", "d1")], gen)], fetch_verdicts=fetch)

    by_name = {r.name: r for r in rules}
    assert by_name["r_full"].outcome == Outcome.GOOD
    assert by_name["r_scoped"].outcome == Outcome.GOOD
    assert by_name["r_full"].prover_link == "L_full"
    assert by_name["r_scoped"].prover_link == "L_scoped"


@pytest.mark.asyncio
async def test_collect_prefers_the_newest_run_over_an_earlier_timeout():
    """A rule that timed out and then verified in a later run is verified. Across runs the
    newest wins; the most-terminal-wins rollup applies only within one run."""
    gen = _gen({"p1": ["r1"]}, link="L_new")
    gen = gen.model_copy(update={"run_links": ["L_new", "L_old"]})
    fetch = _fetcher({
        "L_new": [_fake_check("r1", NodeStatus.VERIFIED, file="autospec_C.spec")],
        "L_old": [_fake_check("r1", NodeStatus.TIMEOUT, file="autospec_C.spec")],
    })

    _p, rules, _s, _g, _c, _d = await collect(
        [_input("C", "autospec_C.spec", [_prop("p1", "d1")], gen)], fetch_verdicts=fetch)

    assert [(r.name, r.outcome, r.prover_link) for r in rules] == [("r1", Outcome.GOOD, "L_new")]


@pytest.mark.asyncio
async def test_collect_falls_back_to_input_spec_when_verdict_has_no_source():
    """A verdict without a source location is attributed to the component's own spec
    (no raise — the report is best-effort and every input carries a unit_file)."""
    gen = _gen({"p1": ["r1"]})
    fetch = _fetcher({"L1": [_fake_check("r1", NodeStatus.VERIFIED, file=None)]})
    properties, rules, *_ = await collect(
        [_input("C", "autospec_C.spec", [_prop("p1", "d1")], gen)], fetch_verdicts=fetch)
    assert rules[0].ref == ("autospec_C.spec", "r1")
    assert properties[0].rule_refs == [("autospec_C.spec", "r1")]


@pytest.mark.asyncio
async def test_collect_keeps_a_supporting_invariant_the_property_names():
    """An author that needs an invariant proves it in its own component spec and names it in
    ``property_rules`` alongside the rule it supports. Both must survive collection: ``collect``
    keeps only rules some property references and counts the rest as orphans, so an unnamed
    invariant would be proved and then silently dropped from the report."""
    comp = _input(
        "Increment", "autospec_Increment.spec", [_prop("c", "count tracks the tally")],
        _gen({"c": ["increment_increases_count", "countEqualsSum"]}, link="Lc",
             run_link_specs=[("Lc", "autospec_Increment.spec")]),
    )
    fetch = _fetcher({"Lc": [
        _fake_check("increment_increases_count", NodeStatus.VERIFIED),
        _fake_check("countEqualsSum", NodeStatus.VERIFIED),
    ]})
    properties, rules, *rest = await collect([comp], fetch_verdicts=fetch)
    dropped_orphans = rest[-1]
    assert {r.name for r in rules} == {"increment_increases_count", "countEqualsSum"}
    assert properties[0].rule_refs == [
        ("autospec_Increment.spec", "increment_increases_count"),
        ("autospec_Increment.spec", "countEqualsSum"),
    ]
    assert dropped_orphans == 0


@pytest.mark.asyncio
async def test_collect_same_name_different_spec_stays_distinct():
    a = _input("A", "autospec_A.spec", [_prop("pa", "a")],
               _gen({"pa": ["transferIsSafe"]}, link="La", run_link_specs=[("La", "autospec_A.spec")]))
    b = _input("B", "autospec_B.spec", [_prop("pb", "b")],
               _gen({"pb": ["transferIsSafe"]}, link="Lb", run_link_specs=[("Lb", "autospec_B.spec")]))
    fetch = _fetcher({
        "La": [_fake_check("transferIsSafe", NodeStatus.VERIFIED)],
        "Lb": [_fake_check("transferIsSafe", NodeStatus.VIOLATED)],
    })
    _props, rules, *_ = await collect([a, b], fetch_verdicts=fetch)
    safe = sorted((r for r in rules if r.name == "transferIsSafe"), key=lambda r: r.spec_file)
    assert [(r.spec_file, r.outcome) for r in safe] == [
        ("autospec_A.spec", Outcome.GOOD),
        ("autospec_B.spec", Outcome.BAD),
    ]


@pytest.mark.asyncio
async def test_collect_same_buffer_name_different_component_stays_distinct():
    # Two components each author a ``base.spec`` buffer, proved under their own certora/specs/<slug>/.
    # The <slug> segment keeps the report keys distinct, so neither verdict silently drops the other's.
    a = _input("compA", "certora/specs/compA", [_prop("pa", "a")],
               _gen({"pa": ["invariantHolds"]}, link="La", run_link_specs=[("La", "compA/base.spec")]))
    b = _input("compB", "certora/specs/compB", [_prop("pb", "b")],
               _gen({"pb": ["invariantHolds"]}, link="Lb", run_link_specs=[("Lb", "compB/base.spec")]))
    fetch = _fetcher({
        "La": [_fake_check("invariantHolds", NodeStatus.VERIFIED)],
        "Lb": [_fake_check("invariantHolds", NodeStatus.VIOLATED)],
    })
    _props, rules, *_ = await collect([a, b], fetch_verdicts=fetch)
    got = sorted((r for r in rules if r.name == "invariantHolds"), key=lambda r: r.spec_file)
    assert [(r.spec_file, r.outcome) for r in got] == [
        ("compA/base.spec", Outcome.GOOD),
        ("compB/base.spec", Outcome.BAD),
    ]


# ---------------------------------------------------------------------------
# aggregate_status
# ---------------------------------------------------------------------------

def test_aggregate_status_table():
    assert aggregate_status([]) == GroupStatus.UNKNOWN
    assert aggregate_status([Outcome.GOOD, Outcome.GOOD]) == GroupStatus.GOOD
    assert aggregate_status([Outcome.GOOD, Outcome.BAD]) == GroupStatus.BAD
    assert aggregate_status([Outcome.GOOD, Outcome.TIMEOUT]) == GroupStatus.PARTIAL
    assert aggregate_status([Outcome.TIMEOUT, Outcome.UNKNOWN]) == GroupStatus.UNKNOWN


def test_aggregate_status_idempotent_under_duplicates():
    once = aggregate_status([Outcome.GOOD, Outcome.TIMEOUT])
    twice = aggregate_status([Outcome.GOOD, Outcome.GOOD, Outcome.TIMEOUT])
    assert once == twice == GroupStatus.PARTIAL


# ---------------------------------------------------------------------------
# grouping
# ---------------------------------------------------------------------------

def test_build_groups_rolls_up_status_over_member_rule_verdicts():
    p1 = _fp("C", "p1", [("s.spec", "a")])
    p2 = _fp("C", "p2", [("s.spec", "b")])
    props_by_key = {p.key: p for p in (p1, p2)}
    rules = {r.ref: r for r in (_rv("s.spec", "a"), _rv("s.spec", "b", Outcome.BAD))}
    draft = PropertyGroupDraft(slug="g", title="G", description="d", members=[("C", "p1"), ("C", "p2")])

    groups = build_groups([draft], props_by_key, rules)

    assert len(groups) == 1
    assert groups[0].status == GroupStatus.BAD  # one member rule is BAD
    assert groups[0].members == [("C", "p1"), ("C", "p2")]


def test_group_status_all_good_is_verified():
    rules = {r.ref: r for r in (_rv("s.spec", "a"),)}
    assert group_status([_fp("C", "p1", [("s.spec", "a")])], rules) == GroupStatus.GOOD


def test_group_status_partial_when_a_member_is_established_only_in_part():
    member = _fp("C", "p1", [("s.spec", "a")]).model_copy(
        update={"unestablished": "sortedness: the sort is treated as external"}
    )
    rules = {r.ref: r for r in (_rv("s.spec", "a"),)}
    assert group_status([member], rules) == GroupStatus.PARTIAL


def test_group_status_partial_when_a_rule_drives_a_stand_in():
    rule = _rv("s.spec", "a").model_copy(
        update={"stand_in": StandIn(function="crate::execute", reason="[3003]")}
    )
    assert group_status([_fp("C", "p1", [("s.spec", "a")])], {rule.ref: rule}) == GroupStatus.PARTIAL


def test_group_status_partial_when_a_rule_only_finds_a_witness():
    rule = _rv("s.spec", "a").model_copy(update={"kind": RuleKind.SATISFY})
    assert group_status([_fp("C", "p1", [("s.spec", "a")])], {rule.ref: rule}) == GroupStatus.PARTIAL


def test_group_status_partial_when_a_rule_also_satisfies():
    rule = _rv("s.spec", "a").model_copy(update={"kind": RuleKind.ASSERT_AND_SATISFY})
    assert group_status([_fp("C", "p1", [("s.spec", "a")])], {rule.ref: rule}) == GroupStatus.PARTIAL


def test_group_status_verified_when_every_rule_asserts():
    rule = _rv("s.spec", "a").model_copy(update={"kind": RuleKind.ASSERT})
    assert group_status([_fp("C", "p1", [("s.spec", "a")])], {rule.ref: rule}) == GroupStatus.GOOD


def test_group_status_an_unreachable_satisfy_rule_is_a_violation():
    rule = _rv("s.spec", "a", Outcome.BAD).model_copy(update={"kind": RuleKind.SATISFY})
    assert group_status([_fp("C", "p1", [("s.spec", "a")])], {rule.ref: rule}) == GroupStatus.BAD


def test_a_group_proved_with_a_lemma_is_wholly_verified():
    rule = _rv("s.spec", "a").model_copy(
        update={"lemma": Lemma(function="crate::execute", reason="the product rounds down")}
    )
    assert group_status([_fp("C", "p1", [("s.spec", "a")])], {rule.ref: rule}) == GroupStatus.GOOD


def test_group_status_qualifiers_do_not_soften_a_violation():
    member = _fp("C", "p1", [("s.spec", "a")]).model_copy(update={"unestablished": "x"})
    rules = {r.ref: r for r in (_rv("s.spec", "a", Outcome.BAD),)}
    assert group_status([member], rules) == GroupStatus.BAD


def test_build_fallback_grouping_covers_all_properties_once():
    out = build_fallback_grouping([_fp("C", "p1", [("s.spec", "a")]), _fp("D", "p2", [("s.spec", "b")])])
    assert len(out.groups) == 1
    g = out.groups[0]
    assert g.slug == FALLBACK_SLUG
    assert g.members == [("C", "p1"), ("D", "p2")]


# ---------------------------------------------------------------------------
# coverage (property partition; rule repetition is a stat, not an error)
# ---------------------------------------------------------------------------

def test_validate_property_in_two_groups_raises():
    props = [_fp("C", "p1", [("s.spec", "a")])]
    groups = [_pg("g1", [("C", "p1")]), _pg("g2", [("C", "p1")])]
    with pytest.raises(ValidationError, match="multiple groups"):
        validate(properties=props, rules=[_rv("s.spec", "a")], groups=groups,
                 skipped=[], gave_up=[], curtailed=[], dropped_orphan_rules=0)


def test_validate_unknown_property_member_raises():
    props = [_fp("C", "p1", [("s.spec", "a")])]
    groups = [_pg("g", [("C", "ghost")])]
    with pytest.raises(ValidationError, match="don't exist"):
        validate(properties=props, rules=[_rv("s.spec", "a")], groups=groups,
                 skipped=[], gave_up=[], curtailed=[], dropped_orphan_rules=0)


def test_validate_property_in_no_group_is_soft():
    props = [_fp("C", "p1", [("s.spec", "a")]), _fp("C", "p2", [("s.spec", "b")])]
    groups = [_pg("g", [("C", "p1")])]
    cov = validate(properties=props, rules=[_rv("s.spec", "a"), _rv("s.spec", "b")],
                   groups=groups, skipped=[], gave_up=[], curtailed=[], dropped_orphan_rules=0)
    assert cov.property_coverage_complete is False
    assert cov.properties_in_no_group == [("C", "p2")]


def test_validate_reports_rules_spanning_groups_as_stat():
    """A rule formalizing properties that land in different groups is expected
    (rules repeat) — reported as an informational stat, not an error."""
    p1 = _fp("C", "p1", [("s.spec", "shared")])
    p2 = _fp("C", "p2", [("s.spec", "shared")])
    groups = [_pg("g1", [("C", "p1")]), _pg("g2", [("C", "p2")])]
    cov = validate(properties=[p1, p2], rules=[_rv("s.spec", "shared")], groups=groups,
                   skipped=[], gave_up=[], curtailed=[], dropped_orphan_rules=2)
    assert cov.rules_spanning_multiple_groups == ["shared"]
    assert cov.dropped_orphan_rules == 2


def test_validate_carries_gap_counts():
    p1 = _fp("C", "p1", [("s.spec", "a")])
    sk = [SkippedClaim(component="C", title="s1", sort="safety_property",
                       description="d", reason="r")]
    gu = [GaveUpComponent(component="D", properties=[_prop("x", "d")])]
    cu = [CurtailedComponent(component="E", unattempted=[_prop("y", "d")])]
    cov = validate(properties=[p1], rules=[_rv("s.spec", "a")], groups=[_pg("g", [("C", "p1")])],
                   skipped=sk, gave_up=gu, curtailed=cu, dropped_orphan_rules=3)
    assert (cov.skipped_count, cov.gave_up_component_count, cov.dropped_orphan_rules) == (1, 1, 3)
    assert cov.curtailed_component_count == 1
    assert any("cut short by the run budget" in w for w in cov.warnings)
    assert any(w.startswith("1 component(s) gave up") for w in cov.warnings)
    assert cov.property_coverage_complete is False


def test_validate_coverage_incomplete_when_a_component_gave_up_or_was_curtailed():
    """A component that gave up, or that the budget cut short, has properties no rule covers, even
    when every formalized property landed in a group."""
    p1 = _fp("C", "p1", [("s.spec", "a")])
    groups = [_pg("g", [("C", "p1")])]
    gu = [GaveUpComponent(component="D", properties=[_prop("x", "d")])]
    cu = [CurtailedComponent(component="E", unattempted=[_prop("y", "d")])]

    def complete(gave_up: list[GaveUpComponent], curtailed: list[CurtailedComponent]) -> bool:
        return validate(properties=[p1], rules=[_rv("s.spec", "a")], groups=groups, skipped=[],
                        gave_up=gave_up, curtailed=curtailed,
                        dropped_orphan_rules=0).property_coverage_complete

    assert complete([], [])
    assert not complete(gu, [])
    assert not complete([], cu)


def test_validate_names_a_rule_no_run_reported():
    """An UNKNOWN with no link means nothing ran the rule, which is not the same as a checker
    that ran it and could not decide. Say which rules, so the row is not read as a failure."""
    p1 = _fp("C", "p1", [("s.spec", "a"), ("s.spec", "b")])
    ran = RuleVerdict(name="a", spec_file="s.spec", outcome=Outcome.UNKNOWN, prover_link="L1")
    never_ran = RuleVerdict(name="b", spec_file="s.spec")
    cov = validate(properties=[p1], rules=[ran, never_ran], groups=[_pg("g", [("C", "p1")])],
                   skipped=[], gave_up=[], curtailed=[], dropped_orphan_rules=0)
    assert any("no run reported a verdict for 1 rule(s)" in w.lower() for w in cov.warnings)
    assert any("b" in w for w in cov.warnings)
    assert not any("'a'" in w for w in cov.warnings)


def test_validate_is_quiet_when_every_rule_has_a_verdict():
    p1 = _fp("C", "p1", [("s.spec", "a")])
    cov = validate(properties=[p1], rules=[_rv("s.spec", "a")], groups=[_pg("g", [("C", "p1")])],
                   skipped=[], gave_up=[], curtailed=[], dropped_orphan_rules=0)
    assert not any("no run reported" in w.lower() for w in cov.warnings)


# ---------------------------------------------------------------------------
# render
# ---------------------------------------------------------------------------

def _mini_report() -> AutoProverReport:
    # Two properties in one group share a single rule -> the rule row should carry
    # both in-group descriptions as a bullet list (the edge-label projection).
    p1 = _fp("C", "p_pay", [("c.spec", "revert_char")], desc="must accept ETH when value > 0")
    p2 = _fp("C", "p_open", [("c.spec", "revert_char")], desc="callable by any address")
    rules = [RuleVerdict(name="revert_char", spec_file="c.spec", outcome=Outcome.GOOD,
                         line=7, prover_link="https://prover.example/run/abc")]
    groups = [PropertyGroup(slug="deposit-openness", title="Deposit is open", description="d",
                            status=GroupStatus.GOOD, members=[("C", "p_pay"), ("C", "p_open")])]
    skipped = [SkippedClaim(component="C", title="atomic_on_revert",
                            sort="safety_property", description="revert rolls back state",
                            reason="tautological under EVM semantics")]
    cov = CoverageReport(total_properties=2, total_rules=1, total_groups=1,
                         properties_per_group_min=2, properties_per_group_max=2,
                         property_coverage_complete=True)
    return AutoProverReport(contract_name="Counter", backend="prover",
                            prover_links={"C": "https://prover.example/run/abc"},
                            properties=[p1, p2], rules=rules, groups=groups,
                            skipped=skipped, coverage=cov)


def _shaped_report() -> AutoProverReport:
    """Three rules one macro generated, and one rule on a stand-in."""
    family = [
        RuleVerdict(name=f"rule_gate_m0{i}", spec_file="u.rs", outcome=Outcome.GOOD,
                    family="gate_rules")
        for i in (1, 2, 3)
    ]
    stood = RuleVerdict(name="rule_exec", spec_file="u.rs", outcome=Outcome.GOOD,
                        stand_in=StandIn(function="crate::execute_message", reason="[3003]"))
    rules = [*family, stood]
    props = [_fp("U", "p", [r.ref for r in rules])]
    groups = [_pg("g", [("U", "p")])]
    cov = validate(properties=props, rules=rules, groups=groups, skipped=[], gave_up=[],
                   curtailed=[], dropped_orphan_rules=0)
    return AutoProverReport(contract_name="P", backend="prover", properties=props, rules=rules,
                            groups=groups, coverage=cov)


def test_coverage_counts_a_rule_family_once():
    cov = _shaped_report().coverage
    assert (cov.total_rules, cov.rule_declarations) == (4, 2)


def test_render_html_names_each_rules_family_and_stand_in():
    h = render_html(_shaped_report())
    assert "(2 after counting each generated family once)" in h
    assert "One of the rules <code>gate_rules</code> generates." in h
    assert "<code>crate::execute_message</code>" in h


def test_render_html_calls_a_verified_satisfy_rule_a_witness():
    report = _mini_report()
    witness = report.rules[0].model_copy(update={"kind": RuleKind.SATISFY})
    h = render_html(report.model_copy(update={"rules": [witness]}))
    assert '<td class="col-status"><span class="badge badge-info">Witness found</span></td>' in h
    assert '<td class="col-status"><span class="badge badge-ok">Verified</span></td>' not in h
    assert '<span class="badge badge-info">Witness found</span><strong>1</strong>' in h


def test_render_html_says_a_mixed_rules_asserts_were_verified():
    report = _mini_report()
    mixed = report.rules[0].model_copy(update={"kind": RuleKind.ASSERT_AND_SATISFY})
    h = render_html(report.model_copy(update={"rules": [mixed]}))
    assert '<td class="col-status"><span class="badge badge-ok">Asserts verified, witness found</span></td>' in h


def test_render_html_names_the_patch_that_applies_a_components_edits():
    """A CVLR record carries the file to apply. An EVM record has none, and the diff is the record."""
    edited = SourceEditRecord(
        component="Vault",
        applied_edits=[AppliedEditRecord(edit_id="e", executive_summary="s", why_sound="w")],
        cumulative_diff="--- a/src/lib.rs\n",
        patch_path="certora/cvlr/components/vault.patch",
    )
    named = render_html(_mini_report().model_copy(update={"source_edits": [edited]}))
    assert "certora/cvlr/components/vault.patch" in named
    plain = render_html(
        _mini_report().model_copy(update={"source_edits": [edited.model_copy(update={"patch_path": None})]})
    )
    assert "certora/cvlr/components/vault.patch" not in plain
    assert "Cumulative diff from on-disk source" in plain


def test_render_html_names_the_patch_that_rebuilds_a_partial():
    edits = SourceEditRecord(
        component="D",
        applied_edits=[AppliedEditRecord(edit_id="e", executive_summary="s", why_sound="w")],
        cumulative_diff="--- a/src/lib.rs\n",
        patch_path="certora/cvlr/components/d.patch",
    )
    cut = CurtailedComponent(component="D", artifact="src/certora/specs/d.rs.unverified")
    plain = render_html(_mini_report().model_copy(update={"curtailed_components": [cut]}))
    assert "certora/cvlr/components/d.patch" not in plain
    edited = render_html(_mini_report().model_copy(
        update={"curtailed_components": [cut.model_copy(update={"source_edits": edits})]}
    ))
    assert "certora/cvlr/components/d.patch" in edited
    assert "Source modifications" not in edited


def test_render_html_says_nothing_about_builds_it_was_not_told_about():
    """A report with no ``build_environment`` is either an EVM backend's — nothing of the project
    was compiled — or one written before the field existed. Neither is evidence of confinement, so
    the render states nothing rather than implying the reassuring half."""
    h = render_html(_mini_report())
    assert "unconfined" not in h.lower()
    assert "<dt>Builds</dt>" not in h


def test_render_html_marks_an_unconfined_run():
    """The whole point of the field: a result produced without confinement must not be mistaken for
    a production one, and stderr on a machine nobody kept is not a record (§7.8.4)."""
    h = render_html(_mini_report().model_copy(update={"build_environment": UnconfinedBuilds()}))
    assert "<dt>Builds</dt>" in h
    assert "Unconfined builds:" in h


def test_render_html_names_the_mechanism_that_confined_a_run():
    h = render_html(
        _mini_report().model_copy(update={"build_environment": ConfinedBuilds(provider="launcher")})
    )
    assert "confined (launcher)" in h
    assert "Unconfined builds:" not in h


def test_render_html_lists_what_each_protocol_wide_property_stands_for():
    """A component's property folded into the shared unit otherwise disappears from the report, and
    a property the run wrote rather than extracted must be visible as such."""
    from composer.spec.source.report.schema import (
        ChosenShared, ComponentProperty, HoistedClaim, SynthesizedShared,
    )

    def absorbed(component, title, desc):
        return ComponentProperty(component=component, title=title, sort="invariant", description=desc)

    hoisted = [
        HoistedClaim(
            shared=absorbed("Protocol invariants", "lamports_conserved", "every handler conserves lamports"),
            origin=SynthesizedShared(),
            absorbed=[absorbed("Split", "split_conserves", "split conserves lamports"),
                      absorbed("Withdraw", "withdraw_conserves", "withdraw conserves lamports")],
        ),
        HoistedClaim(
            shared=absorbed("Protocol invariants", "solvent", "every handler leaves accounts solvent"),
            origin=ChosenShared(source=("Split", "solvent")),
            absorbed=[absorbed("Split", "solvent", "every handler leaves accounts solvent")],
        ),
    ]
    h = render_html(_mini_report().model_copy(update={"hoisted": hoisted}))
    assert "Protocol-wide properties (2)" in h
    assert "withdraw conserves lamports" in h
    assert "every handler conserves lamports" in h
    assert h.count("written when hoisted</span>") == 1
    assert "from Split" in h


def test_render_html_shows_finding_message():
    # A backend diagnostic (a counterexample / failed-assertion message, for a backend that
    # supplies one) is surfaced on the rule row, so a non-GOOD verdict explains itself.
    p1 = _fp("C", "p_dep", [("c.spec", "c_deposit")], desc="deposit increases balance")
    rules = [RuleVerdict(name="c_deposit", spec_file="c.spec", outcome=Outcome.BAD,
                         message="crash abc: deposit(5) - expected 105 got 100")]
    groups = [PropertyGroup(slug="deposits", title="Deposits", description="d",
                            status=GroupStatus.BAD, members=[("C", "p_dep")])]
    cov = CoverageReport(total_properties=1, total_rules=1, total_groups=1,
                         properties_per_group_min=1, properties_per_group_max=1,
                         property_coverage_complete=True)
    h = render_html(AutoProverReport(contract_name="Vault", backend="foundry",
                                     properties=[p1], rules=rules, groups=groups,
                                     skipped=[], coverage=cov))
    assert 'class="finding"' in h
    assert "crash abc: deposit(5) - expected 105 got 100" in h


def test_render_html_group_rows_and_edge_labels():
    h = render_html(_mini_report())
    assert "deposit-openness" in h and "Deposit is open" in h
    assert 'href="https://prover.example/run/abc"' in h
    # the shared rule row lists BOTH in-group property descriptions
    assert '<ul class="claims">' in h
    assert "must accept ETH" in h and "callable by any address" in h


def test_render_html_uses_backend_labels():
    """The prover backend renders a GOOD outcome as 'Verified'; foundry renders it 'Successful test'."""
    prover_html = render_html(_mini_report())
    assert "Verified" in prover_html and "Successful test" not in prover_html

    foundry = _mini_report().model_copy(update={"backend": "foundry"})
    foundry_html = render_html(foundry)
    assert "Successful test" in foundry_html and "Verified" not in foundry_html


def test_render_html_uses_backend_nouns():
    """Chrome prose follows the backend: a prover report says 'Formal verification report' / 'CVL
    rules'; a foundry report says 'Foundry test report' / 'tests' and leaks neither prover noun."""
    prover_html = render_html(_mini_report())
    assert "Formal verification report" in prover_html and "CVL rules" in prover_html

    foundry_html = render_html(_mini_report().model_copy(update={"backend": "foundry"}))
    assert "Foundry test report" in foundry_html and "Test outcomes" in foundry_html
    assert "Formal verification report" not in foundry_html
    assert "CVL rules" not in foundry_html


def test_render_html_autoescapes_descriptions():
    h = render_html(_mini_report())
    assert "value &gt; 0" in h  # the ">" in the description is escaped, not raw


def test_render_html_gaps_section_and_footer_bool():
    h = render_html(_mini_report())
    assert "Formalization gaps" in h
    assert "revert rolls back state" in h and "tautological under EVM semantics" in h
    assert "Coverage complete: <strong>Yes</strong>" in h  # no raw Python bool


def test_render_html_omits_link_column_without_links():
    """A report whose rules carry no run link (e.g. foundry) renders no link column / runs header."""
    report = _mini_report().model_copy(update={
        "backend": "foundry",
        "prover_links": {},
        "rules": [RuleVerdict(name="revert_char", spec_file="c.spec", outcome=Outcome.GOOD, line=7)],
    })
    h = render_html(report)
    assert "prover.example" not in h
    assert "Prover runs" not in h


def test_render_html_budget_appendix():
    """A curtailed component renders as the budget appendix: status chip, counts-first summary,
    quarantined artifact path, per-property dispositions, and the footer count."""
    base = _mini_report()
    report = base.model_copy(update={
        "curtailed_components": [CurtailedComponent(
            component="D",
            artifact="autospec_D.spec.unverified",
            drafted=[DraftedProperty(title="q1", sort="safety_property",
                                     description="drafted claim", units=["rq"])],
            skipped=[CurtailedSkip(title="q2", sort="safety_property",
                                   description="skipped claim", reason="budget exhausted")],
            unattempted=[_prop("q3", "never reached")],
        )],
        "coverage": base.coverage.model_copy(update={"curtailed_component_count": 1}),
    })
    h = render_html(report)
    assert "Appendix: cut short by the run budget" in h
    assert "partial draft published" in h
    assert "autospec_D.spec.unverified" in h
    assert "Of 3 inferred properties: 1 drafted but never verified, 1 skipped, 1 never attempted." in h
    assert "Drafted — unverified" in h and "Not attempted" in h
    assert "budget exhausted" in h and "never reached" in h
    assert "1 component(s) were cut short by the run budget" in h  # footer


def test_render_html_without_curtailed_has_no_appendix():
    assert "Appendix: cut short" not in render_html(_mini_report())


# ---------------------------------------------------------------------------
# build orchestrator (async)
# ---------------------------------------------------------------------------

def test_artifact_store_writes_per_buffer_specs_confs_and_quarantine(tmp_path):
    store = ProverArtifactStore(str(tmp_path), "Vault")
    spec = ComponentSpec("myslug")
    art = GeneratedCVL(
        commentary="",
        config={"files": ["src/Vault.sol"]},
        spec_files={"base": "rule r { assert true; }\n", "helpers": "definition d() returns uint = 1;\n"},
        entrypoint_specs=["base"],
    )
    store.write_artifact(spec, art)
    specs = tmp_path / "certora" / "specs" / "myslug"
    assert (specs / "base.spec").read_text().startswith("rule r")
    assert (specs / "helpers.spec").is_file()
    # a .conf only for the entrypoint spec, not the imported-only one
    confs = tmp_path / "certora" / "confs" / "myslug"
    assert (confs / "verify_base.conf").is_file()
    assert not (confs / "verify_helpers.conf").exists()

    # quarantine: each buffer under a poisoned .spec.unverified, no conf
    store.write_quarantined(spec, art)
    assert (specs / "base.spec.unverified").read_text().startswith("rule r")
    assert (specs / "helpers.spec.unverified").is_file()


def test_artifact_store_replaces_a_previous_runs_deliverable(tmp_path, caplog):
    """A re-run in the same project dir finds the earlier run's specs/confs on disk: each is
    replaced with a warning, not an error — that is not a conflict within this run."""
    spec = ComponentSpec("myslug")
    specs = tmp_path / "certora" / "specs" / "myslug"
    confs = tmp_path / "certora" / "confs" / "myslug"
    specs.mkdir(parents=True)
    confs.mkdir(parents=True)
    (specs / "base.spec").write_text("rule old { assert false; }\n")
    (confs / "verify_base.conf").write_text("{}")

    store = ProverArtifactStore(str(tmp_path), "Vault")
    art = GeneratedCVL(
        commentary="",
        config={"files": ["src/Vault.sol"]},
        spec_files={"base": "rule r { assert true; }\n"},
        entrypoint_specs=["base"],
    )
    with caplog.at_level("WARNING", logger="composer.spec.source.artifacts"):
        store.write_artifact(spec, art)
    assert (specs / "base.spec").read_text() == "rule r { assert true; }\n"
    assert "Vault" in (confs / "verify_base.conf").read_text()
    assert sorted(
        (r.levelname, pathlib.Path(r.args[0]).name) for r in caplog.records  # type: ignore[index]
    ) == [("WARNING", "base.spec"), ("WARNING", "verify_base.conf")]


def test_artifact_store_logs_a_conflicting_rewrite_within_the_run(tmp_path, caplog):
    """The same path written twice in one run with different content is logged as an error, not
    raised, and the later content wins; an identical rewrite is not logged."""
    store = ProverArtifactStore(str(tmp_path), "Vault")
    spec = ComponentSpec("myslug")
    first = GeneratedCVL(commentary="", spec_files={"base": "rule a { assert true; }\n"})
    second = GeneratedCVL(commentary="", spec_files={"base": "rule b { assert true; }\n"})
    with caplog.at_level("ERROR", logger="composer.spec.source.artifacts"):
        store.write_artifact(spec, first)
        store.write_artifact(spec, first)
        assert not caplog.records
        store.write_artifact(spec, second)
    assert len(caplog.records) == 1
    assert "two sources disagree" in caplog.records[0].getMessage()
    assert (tmp_path / "certora" / "specs" / "myslug" / "base.spec").read_text() == "rule b { assert true; }\n"


def test_artifact_store_write_report_round_trips(tmp_path):
    report = _mini_report()
    ProverArtifactStore(str(tmp_path), "Counter").write_report(report)

    out = tmp_path / "certora" / "ap_report" / "report.json"
    assert out.is_file()
    reloaded = AutoProverReport.model_validate_json(out.read_text())
    assert reloaded.contract_name == "Counter"


@pytest.mark.asyncio
async def test_build_groups_properties(tmp_path):
    gen = _gen({"p1": ["r1"], "p2": ["r2"]})
    fetch = _fetcher({"L1": [_fake_check("r1", NodeStatus.VERIFIED), _fake_check("r2", NodeStatus.VERIFIED)]})
    llm = _StructuredStubModel(output=GroupingResult(groups=[PropertyGroupDraft(
        slug="g", title="G", description="d", members=[("C", "p1"), ("C", "p2")])]))

    report = await build.build_report(
        contract_name="Counter",
        backend="prover",
        components=[_input("C", "autospec_C.spec", [_prop("p1", "d1"), _prop("p2", "d2")], gen)],
        llm=llm, fetch_verdicts=fetch,
    )

    assert [g.slug for g in report.groups] == ["g"]
    assert {p.title for p in report.properties} == {"p1", "p2"}
    assert report.coverage.property_coverage_complete is True


@pytest.mark.asyncio
async def test_build_records_the_active_plugin_manifest():
    """Which plugins were live is otherwise unrecoverable from a finished run."""
    gen = _gen({"p1": ["r1"]})
    fetch = _fetcher({"L1": [_fake_check("r1", NodeStatus.VERIFIED)]})
    llm = _StructuredStubModel(output=GroupingResult(groups=[PropertyGroupDraft(
        slug="g", title="G", description="d", members=[("C", "p1")])]))

    report = await build.build_report(
        contract_name="Counter", backend="prover",
        components=[_input("C", "autospec_C.spec", [_prop("p1", "d1")], gen)],
        llm=llm, fetch_verdicts=fetch, active_plugins=["some_plugin"],
    )

    assert report.active_plugins == ["some_plugin"]


@pytest.mark.asyncio
async def test_build_records_no_plugins_when_none_are_active():
    gen = _gen({"p1": ["r1"]})
    fetch = _fetcher({"L1": [_fake_check("r1", NodeStatus.VERIFIED)]})
    llm = _StructuredStubModel(output=GroupingResult(groups=[PropertyGroupDraft(
        slug="g", title="G", description="d", members=[("C", "p1")])]))

    report = await build.build_report(
        contract_name="Counter", backend="prover",
        components=[_input("C", "autospec_C.spec", [_prop("p1", "d1")], gen)],
        llm=llm, fetch_verdicts=fetch,
    )

    assert report.active_plugins == []


class _FlakyStructuredModel(_StructuredStubModel):
    """Raises the given exceptions on successive calls, then returns `output`. Records how many
    times the structured binding was invoked."""
    failures: list[Exception]
    calls: list[str] = []

    def with_structured_output(self, schema, **kwargs) -> Runnable:  # type: ignore[override]
        out, failures, calls = self.output, self.failures, self.calls

        def _invoke(messages):
            calls.append(messages[-1].content)
            if failures:
                raise failures.pop(0)
            return out

        return RunnableLambda(_invoke)


def _schema_error() -> PydanticValidationError:
    try:
        GroupingResult.model_validate({"groups": 17})
    except PydanticValidationError as e:
        return e
    raise AssertionError("expected a validation error")


@pytest.mark.asyncio
async def test_grouping_retries_once_with_the_rejection_appended():
    good = GroupingResult(groups=[PropertyGroupDraft(
        slug="g", title="G", description="d", members=[("C", "p1")])])
    llm = _FlakyStructuredModel(output=good, failures=[_schema_error()], calls=[])

    result = await grouping.call_grouping_llm(
        llm=llm, contract_name="C", properties=[_fp("C", "p1", [])],
    )

    assert [g.slug for g in result.groups] == ["g"]
    assert len(llm.calls) == 2
    # The retry carries the rejection, and still stands alone as one request.
    assert "A previous attempt was rejected" in llm.calls[1]
    assert "A previous attempt was rejected" not in llm.calls[0]


@pytest.mark.asyncio
async def test_grouping_retries_a_reply_the_output_parser_rejects():
    # `method="json_schema"` parses the reply text, so a non-conforming reply surfaces as
    # OutputParserException rather than a bare pydantic ValidationError.
    good = GroupingResult(groups=[PropertyGroupDraft(
        slug="g", title="G", description="d", members=[("C", "p1")])])
    llm = _FlakyStructuredModel(
        output=good, failures=[OutputParserException("bad grouping")], calls=[])

    result = await grouping.call_grouping_llm(
        llm=llm, contract_name="C", properties=[_fp("C", "p1", [])],
    )

    assert [g.slug for g in result.groups] == ["g"]
    assert len(llm.calls) == 2
    assert "bad grouping" in llm.calls[1]


@pytest.mark.asyncio
async def test_grouping_gives_up_after_the_retry_so_the_caller_can_fall_back():
    llm = _FlakyStructuredModel(
        output=GroupingResult(groups=[]),
        failures=[_schema_error(), _schema_error()],
        calls=[],
    )

    with pytest.raises(PydanticValidationError):
        await grouping.call_grouping_llm(
            llm=llm, contract_name="C", properties=[_fp("C", "p1", [])],
        )
    assert len(llm.calls) == 2


@pytest.mark.asyncio
async def test_build_empty_grouping_falls_back(tmp_path):
    gen = _gen({"p1": ["r1"], "p2": ["r2"]})
    fetch = _fetcher({"L1": [_fake_check("r1", NodeStatus.VERIFIED), _fake_check("r2", NodeStatus.VIOLATED)]})
    llm = _StructuredStubModel(output=GroupingResult(groups=[]))  # empty grouping -> fallback

    report = await build.build_report(
        contract_name="C",
        backend="prover",
        components=[_input("C", "autospec_C.spec", [_prop("p1", "d1"), _prop("p2", "d2")], gen)],
        llm=llm, fetch_verdicts=fetch,
    )

    assert [g.slug for g in report.groups] == [FALLBACK_SLUG]
    g = report.groups[0]
    assert set(g.members) == {("C", "p1"), ("C", "p2")}
    assert g.status == GroupStatus.BAD  # r2 violated
    assert any("FALLBACK GROUPING APPLIED" in w for w in report.coverage.warnings)
    assert report.grouping_fallback_reason is not None
    assert "no high-level properties" in report.grouping_fallback_reason


@pytest.mark.asyncio
async def test_build_surfaces_skipped_and_gave_up_gaps(tmp_path):
    gen = _gen({"p_ok": ["r1"]}, skipped={"p_skip": "needs a ghost"})
    fetch = _fetcher({"L1": [_fake_check("r1", NodeStatus.VERIFIED)]})
    llm = _StructuredStubModel(output=GroupingResult(groups=[PropertyGroupDraft(
        slug="g", title="G", description="d", members=[("C", "p_ok")])]))

    report = await build.build_report(
        contract_name="C",
        backend="prover",
        components=[
            _input("C", "autospec_C.spec", [_prop("p_ok", "d"), _prop("p_skip", "d")], gen),
            _input("D", "autospec_D.spec", [_prop("q", "d")], None),
        ],
        llm=llm, fetch_verdicts=fetch,
    )

    assert [(s.component, s.title) for s in report.skipped] == [("C", "p_skip")]
    assert [g.component for g in report.gave_up_components] == ["D"]
    assert report.coverage.skipped_count == 1 and report.coverage.gave_up_component_count == 1


@pytest.mark.asyncio
async def test_build_curtailed_is_appendixed_not_grouped(tmp_path):
    """A curtailed component stays out of properties/groups/prover_links and lands in the
    appendix + coverage count/warning; the delivered component grounds the report as usual."""
    gen = _gen({"p1": ["r1"]})
    fetch = _fetcher({"L1": [_fake_check("r1", NodeStatus.VERIFIED)]})
    llm = _StructuredStubModel(output=GroupingResult(groups=[PropertyGroupDraft(
        slug="g", title="G", description="d", members=[("C", "p1")])]))

    report = await build.build_report(
        contract_name="C",
        backend="prover",
        components=[
            _input("C", "autospec_C.spec", [_prop("p1", "d1")], gen),
            _curtailed_input("D", [_prop("q", "d")], _gen({"q": ["rq"]}), link="Lq"),
        ],
        llm=llm, fetch_verdicts=fetch,
    )

    assert {p.key for p in report.properties} == {("C", "p1")}
    assert all(("D", "q") not in g.members for g in report.groups)
    (c,) = report.curtailed_components
    assert c.component == "D" and [d.title for d in c.drafted] == ["q"]
    assert report.coverage.curtailed_component_count == 1
    assert any("cut short by the run budget" in w for w in report.coverage.warnings)
    # The curtailed partial's stale run link stays out of the header map.
    assert "D" not in report.prover_links


@pytest.mark.asyncio
async def test_build_puts_a_partials_edits_in_its_appendix_record_only():
    """A partial's edits rebuild the draft, but a ``source_edits`` entry would say its outcomes are
    claims about the edited code."""
    edits = SourceEditRecord(
        component="D",
        applied_edits=[AppliedEditRecord(edit_id="e", executive_summary="s", why_sound="w")],
        cumulative_diff="--- a/src/lib.rs\n",
        patch_path="certora/cvlr/components/d.patch",
    )
    report = await build.build_report(
        contract_name="C",
        backend="prover",
        components=[_curtailed_input("D", [_prop("q", "d")], _gen({"q": ["rq"]}), link="Lq")],
        llm=_StructuredStubModel(output=GroupingResult(groups=[])),
        fetch_verdicts=_fetcher({}),
        curtailed_source_edits=[edits],
    )

    (c,) = report.curtailed_components
    assert c.source_edits == edits
    assert report.source_edits == []


@pytest.mark.asyncio
async def test_build_all_curtailed_skips_the_grouping_call(monkeypatch):
    """With zero formalized properties there is nothing to group: the grouping LLM must not be
    consulted (the exploding stub + re-raise mode make a stray call fail loudly), and the report
    degrades to no groups + a populated appendix."""
    monkeypatch.setattr(build, "RERAISE_REPORT_FAILURES", True)

    class _ExplodingModel(_StructuredStubModel):
        def with_structured_output(self, schema, **kwargs):  # type: ignore[override]
            raise AssertionError("grouping LLM consulted despite no formalized properties")

    report = await build.build_report(
        contract_name="C",
        backend="prover",
        components=[_curtailed_input("C", [_prop("p1", "d1")], None, detail="budget exhausted")],
        llm=_ExplodingModel(output=GroupingResult(groups=[])),
        fetch_verdicts=_fetcher({}),
    )

    assert report.properties == [] and report.groups == [] and report.rules == []
    (c,) = report.curtailed_components
    assert c.artifact is None and [p.title for p in c.unattempted] == ["p1"]
    assert report.coverage.curtailed_component_count == 1
    assert report.prover_links == {}
# ---------------------------------------------------------------------------
# findings (violated rules -> audit-issue findings)
# ---------------------------------------------------------------------------


def _draft(*, impact_level: ImpactLevel = "high", likelihood_level: LikelihoodLevel = "medium",
           title: str = "Reentrancy drains vault") -> FindingDraft:
    return FindingDraft(
        title=title, impact_level=impact_level, likelihood_level=likelihood_level,
        risk_reasoning="High impact (fund loss); medium likelihood (needs a specific state).",
        summary="s", description="d", impact="funds at risk", attack_path="1..2..3",
    )


def _evidence(by_rule: dict[str, list[RuleEvidence]]):
    async def fetch(_spec_file, rule_name):
        return by_rule.get(rule_name, [])
    return fetch


def _finding(severity: SeverityTier = "high") -> Finding:
    return Finding(
        title="Reentrancy drains vault", severity=severity,
        content=IssueContent(summary="s", description="d", impact="funds at risk",
                             assumptions_and_uncertainties="assumes attacker deploys a contract",
                             proof_of_concept="<cex/>"),
        provenance=FindingProvenance(rule_name="r_bad", spec_file="c.spec", outcome=Outcome.BAD,
                                     group_slugs=["g"], prover_link="https://prover.example/run/abc",
                                     impact="high", likelihood="medium",
                                     risk_reasoning="High impact; medium likelihood."),
    )


def test_severity_for_matrix():
    """Severity is computed from the impact × likelihood matrix, not chosen by the LLM."""
    from composer.spec.source.report.findings import severity_for
    assert severity_for("high", "high") == "critical"
    assert severity_for("high", "medium") == "high"
    assert severity_for("high", "low") == "medium"
    assert severity_for("medium", "high") == "high"
    assert severity_for("medium", "medium") == "medium"
    assert severity_for("low", "high") == "low"    # low impact caps at low regardless of likelihood
    assert severity_for("low", "low") == "low"
    assert severity_for("none", "high") == "informational"   # no exploit path -> informational
    assert severity_for("none", "low") == "informational"


@pytest.mark.asyncio
async def test_build_report_synthesizes_one_finding_per_violation():
    """Only the violated rule becomes a finding; severity is computed from the model's impact/
    likelihood, the counterexample rides proof_of_concept, the run link is a reference, and provenance
    traces back to the rule. No locations are produced at report time (submission builds those)."""
    gen = _gen({"p_good": ["r_ok"], "p_bad": ["r_bad"]})
    fetch = _fetcher({"L1": [
        _fake_check("r_ok", NodeStatus.VERIFIED, file="autospec_C.spec"),
        _fake_check("r_bad", NodeStatus.VIOLATED, line=42, file="autospec_C.spec"),
    ]})
    grouping = _StructuredStubModel(output=GroupingResult(groups=[PropertyGroupDraft(
        slug="g", title="G", description="gd", members=[("C", "p_good"), ("C", "p_bad")])]))
    evidence = _evidence({"r_bad": [RuleEvidence(analysis="root cause X", counterexample="<cex/>")]})

    report = await build.build_report(
        contract_name="Vault", backend="prover",
        components=[_input("C", "autospec_C.spec",
                           [_prop("p_good", "d"), _prop("p_bad", "d")], gen)],
        llm=grouping, fetch_verdicts=fetch,
        findings_llm=_StructuredStubModel(output=_draft()), fetch_evidence=evidence,
    )

    assert len(report.findings) == 1
    assert report.grouping_fallback_reason is None
    f = report.findings[0]
    assert f.severity == "high"                            # computed: impact high × likelihood medium
    prov = f.provenance
    assert prov is not None
    assert prov.impact == "high" and prov.likelihood == "medium"
    assert prov.risk_reasoning                             # the axis justification is captured
    assert prov.rule_name == "r_bad" and prov.outcome == Outcome.BAD
    assert prov.group_slugs == ["g"] and prov.spec_file == "autospec_C.spec"
    assert not hasattr(f, "locations")  # locations are a submission-layer concern, not on the report
    assert f.content.proof_of_concept == "<cex/>"
    assert f.content.references == ["L1"]


@pytest.mark.asyncio
async def test_build_report_no_findings_without_findings_llm():
    """The findings pass is opt-in: omitting ``findings_llm`` leaves findings empty (back-compat)."""
    gen = _gen({"p_bad": ["r_bad"]})
    fetch = _fetcher({"L1": [_fake_check("r_bad", NodeStatus.VIOLATED)]})
    grouping = _StructuredStubModel(output=GroupingResult(groups=[PropertyGroupDraft(
        slug="g", title="G", description="d", members=[("C", "p_bad")])]))
    report = await build.build_report(
        contract_name="C", backend="prover",
        components=[_input("C", "autospec_C.spec", [_prop("p_bad", "d")], gen)],
        llm=grouping, fetch_verdicts=fetch,
    )
    assert report.findings == []


@pytest.mark.asyncio
async def test_build_findings_degrades_without_analysis():
    """A violated rule whose evidence fetch yields nothing (fetcher present, no analysis for that rule)
    still produces a finding from the property/group text; proof_of_concept is simply absent."""
    rules = [_rv("c.spec", "r_bad", Outcome.BAD)]
    props = [_fp("C", "p_bad", [("c.spec", "r_bad")], desc="balances stay solvent")]
    groups = [_pg("g", [("C", "p_bad")], status=GroupStatus.BAD)]
    findings = (await build_findings(
        contract_name="Vault", rules=rules, properties=props, groups=groups,
        fetch_evidence=_evidence({}),  # fetcher present, but no evidence recorded for r_bad
        llm=_StructuredStubModel(output=_draft(impact_level="medium", likelihood_level="medium")),
    )).findings
    assert len(findings) == 1
    assert findings[0].severity == "medium"               # medium × medium
    assert findings[0].content.proof_of_concept is None
    prov = findings[0].provenance
    assert prov is not None and prov.spec_file == "c.spec"


@pytest.mark.asyncio
async def test_build_findings_empty_without_evidence_fetcher():
    """Findings are produced only when the backend supplies an evidence fetcher — no backend-id
    check. A backend that opts out (fetch_evidence is None) yields no findings."""
    rules = [_rv("c.spec", "r_bad", Outcome.BAD)]
    findings = await build_findings(
        contract_name="V", rules=rules, properties=[], groups=[],
        fetch_evidence=None, llm=_StructuredStubModel(output=_draft()),
    )
    assert findings.findings == [] and findings.unwritten == []


class _SlippingDraftModel(BaseChatModel):
    """Structured output that raises on its first ``bad_answers`` calls, then returns ``output``.
    ``asked`` records each call."""
    output: Any
    bad_answers: int
    asked: list[int] = []

    def with_structured_output(self, schema, **kwargs) -> Runnable:  # type: ignore[override]
        def answer(_messages):
            self.asked.append(len(self.asked))
            if len(self.asked) <= self.bad_answers:
                raise ValueError("FindingDraft: field required: title")
            return self.output
        return RunnableLambda(answer)

    def _generate(self, messages, stop=None, run_manager=None, **kwargs) -> ChatResult:
        raise NotImplementedError("stub is structured-output only")

    @property
    def _llm_type(self) -> str:
        return "slipping-draft-stub"


def _one_bad_rule() -> dict[str, Any]:
    return dict(
        contract_name="Vault",
        rules=[_rv("c.spec", "r_bad", Outcome.BAD)],
        properties=[_fp("C", "p_bad", [("c.spec", "r_bad")], desc="balances stay solvent")],
        groups=[_pg("g", [("C", "p_bad")], status=GroupStatus.BAD)],
        fetch_evidence=_evidence({}),
    )


@pytest.mark.asyncio
async def test_a_malformed_finding_draft_is_asked_for_again():
    llm = _SlippingDraftModel(output=_draft(), bad_answers=1, asked=[])
    out = await build_findings(**_one_bad_rule(), llm=llm)
    assert len(out.findings) == 1 and out.unwritten == []
    assert len(llm.asked) == 2


@pytest.mark.asyncio
async def test_a_finding_that_never_drafts_is_named_not_dropped():
    llm = _SlippingDraftModel(output=_draft(), bad_answers=99, asked=[])
    out = await build_findings(**_one_bad_rule(), llm=llm)
    assert out.findings == [] and out.unwritten == ["r_bad"]
    assert len(llm.asked) == 3


def test_findings_prompt_lists_all_properties_a_rule_formalizes():
    """A rule may jointly formalize several properties; the prompt presents ALL of them so the model
    grounds the write-up in the one the counterexample actually breaks (not a pre-picked one)."""
    from composer.templates.loader import load_jinja_template
    user = load_jinja_template(
        "autoprove_report_findings_prompt.j2",
        contract_name="Vault", rule_name="allowDeposits_revert_characteristic",
        properties=[_fp("C", "revert_on_non_admin", [], desc="reverts if caller is not an admin"),
                    _fp("C", "revert_on_zero_actor", [], desc="reverts if allowedActor is address(0)")],
        groups=[], instances=[RuleEvidence(analysis="the admin check is skipped", counterexample="<cex/>")],
        stand_in=None, lemma=None,
    )
    assert "reverts if caller is not an admin" in user
    assert "reverts if allowedActor is address(0)" in user


@pytest.mark.asyncio
async def test_a_finding_on_a_stand_in_says_so():
    """The prompt, the finding and its card: a violated stand-in does not condemn the program."""
    from composer.templates.loader import load_jinja_template
    stand_in = StandIn(function="<crate::Vault as Settle>::settle", reason="the solver <times> out")
    rule = _rv("c.rs", "r", Outcome.BAD).model_copy(update={"stand_in": stand_in})
    out = await build_findings(
        contract_name="V", rules=[rule], properties=[], groups=[],
        fetch_evidence=_evidence({}), llm=_StructuredStubModel(output=_draft()),
    )
    (finding,) = out.findings
    assert finding.provenance is not None and finding.provenance.stand_in == stand_in

    def prompt(stand_in: StandIn | None) -> str:
        return load_jinja_template(
            "autoprove_report_findings_prompt.j2", contract_name="V", rule_name="r",
            properties=[], groups=[], instances=[], stand_in=stand_in, lemma=None,
        )

    assert f"does not call `{stand_in.function}`" in prompt(stand_in)
    assert "harness code" not in prompt(None)

    h = render_html(_mini_report().model_copy(update={"findings": [finding]}))
    assert "<code>&lt;crate::Vault as Settle&gt;::settle</code> itself, so its counterexample" in h
    assert "the solver &lt;times&gt; out" in h


@pytest.mark.asyncio
async def test_a_finding_on_a_lemma_says_so():
    """In the prompt, the finding, its card and the rule's row, and nowhere as harness code."""
    from composer.templates.loader import load_jinja_template
    lemma = Lemma(function="crate::settle", reason="the <product> rounds down")
    rule = _rv("c.rs", "r", Outcome.BAD).model_copy(update={"lemma": lemma})
    out = await build_findings(
        contract_name="V", rules=[rule], properties=[], groups=[],
        fetch_evidence=_evidence({}), llm=_StructuredStubModel(output=_draft()),
    )
    (finding,) = out.findings
    assert finding.provenance is not None and finding.provenance.lemma == lemma
    prompt = load_jinja_template(
        "autoprove_report_findings_prompt.j2", contract_name="V", rule_name="r",
        properties=[], groups=[], instances=[], stand_in=None, lemma=lemma,
    )
    assert "checks a lemma" in prompt and "harness code" not in prompt

    h = render_html(_mini_report().model_copy(update={"rules": [rule], "findings": [finding]}))
    assert h.count("lemma used in the proof about <code>crate::settle</code>") == 2
    assert "the &lt;product&gt; rounds down" in h and "about harness code" not in h


def test_findings_prompt_gives_an_untraced_violation_as_the_provers_own_report():
    from composer.templates.loader import load_jinja_template
    user = load_jinja_template(
        "autoprove_report_findings_prompt.j2", contract_name="Vault", rule_name="r",
        properties=[_fp("C", "p", [], desc="p holds")], groups=[],
        instances=[UntracedEvidence(prover_report="decided by static analysis")],
        stand_in=None, lemma=None,
    )
    assert "decided by static analysis" in user
    assert "counterexample" not in user.lower()


def test_findings_instructions_do_not_read_a_violated_satisfy_as_an_attack():
    from composer.templates.loader import load_jinja_template
    system = " ".join(load_jinja_template("autoprove_report_findings_system.j2").split())
    assert "A violated `satisfy` rule" in system
    assert "do not describe an attack that does" in system
    assert "the rule itself may be too restrictive" in system


def test_render_html_findings_section():
    report = _mini_report().model_copy(update={"findings": [_finding()]})
    h = render_html(report)
    assert '<section class="finding">' in h
    assert "Reentrancy drains vault" in h
    assert "badge-bad" in h                       # high severity
    assert "r_bad" in h and "c.spec" in h         # provenance locator (rule in spec file)
    assert "Severity rationale" in h
    assert "Impact high" in h and "Likelihood medium" in h
    assert "Assumptions" in h and "assumes attacker deploys a contract" in h


def test_render_html_omits_findings_section_when_empty():
    h = render_html(_mini_report())               # _mini_report has no findings
    assert '<section class="finding">' not in h
    assert '<section class="findings-head">' not in h


def test_report_round_trips_with_findings(tmp_path):
    report = _mini_report().model_copy(update={"findings": [_finding()]})
    ProverArtifactStore(str(tmp_path), "Counter").write_report(report)

    out = tmp_path / "certora" / "ap_report" / "report.json"
    reloaded = AutoProverReport.model_validate_json(out.read_text())
    assert len(reloaded.findings) == 1
    rf = reloaded.findings[0]
    assert rf.content.impact == "funds at risk"
    prov = rf.provenance
    assert prov is not None
    assert prov.rule_name == "r_bad"
    assert prov.impact == "high"
    assert prov.risk_reasoning == "High impact; medium likelihood."
    assert not hasattr(rf, "locations")


@pytest.mark.asyncio
def _capture(events: list | None = None):
    """(store, callbacks) over an in-memory store, as the prover tool wires them."""
    from langgraph.store.memory import InMemoryStore
    from composer.spec.source.prover import _SpecCallbacks
    store = CexAnalysisStore(store=InMemoryStore(), namespace=("cex_analyses", "t"))
    cb = _SpecCallbacks((events if events is not None else []).append, "tc1", {},
                        analysis_store=store)
    return store, cb


def _violated(rule: str, method: str | None = None, cex: str = "<cex/>"):
    from composer.prover.ptypes import Counterexample, RulePath, RuleResult, UserAssertion
    return RuleResult(
        path=RulePath(rule=rule, method=method),
        counterexample=Counterexample(trace=cex, origin=UserAssertion()),
        status="VIOLATED",
    )


@pytest.mark.asyncio
async def test_spec_callbacks_captures_cex_analysis():
    """The callback records a violated rule's analysis, readable back under the bare rule name (what
    the report's RuleVerdict.name carries), while still emitting the stream event."""
    events: list = []
    store, cb = _capture(events)
    await cb.on_analysis_complete(_violated("no_reentrancy", "withdraw"), "root cause: CEI")

    recs = await store.for_rule("no_reentrancy")
    # The stored counterexample is the rendered element, which is what an analysis prompt reads.
    assert [(r.label, r.analysis, r.counterexample) for r in recs] == [
        ("withdraw", "root cause: CEI", "<counterexample><cex/></counterexample>")]
    assert await store.for_rule("no_reentrancy for withdraw") == []   # not the pretty-printed form
    assert any(e.get("type") == "rule_analysis" for e in events)


@pytest.mark.asyncio
async def test_spec_callbacks_capture_a_violation_without_a_counterexample():
    """Nothing analyzes such a violation, so the run's results are where it is captured. It is
    kept apart from an analysis, and dropped like one when a later run passes."""
    from composer.prover.ptypes import ProverMessage, RulePath, RuleResult, Uncoded
    path = RulePath(rule="r", method="foo")
    untraced = RuleResult(
        path=path, counterexample=None, status="VIOLATED",
        messages=[ProverMessage(Uncoded(), "decided statically")])
    events: list = []
    store, cb = _capture(events)

    await cb.on_prover_result({"r foo": untraced, "r bar": _violated("r", "bar")})
    await cb.on_analysis_complete(_violated("r", "bar"), "bar breaks")

    analyzed, reported = await store.for_rule("r")
    assert (analyzed.label, analyzed.analysis) == ("bar", "bar breaks")
    assert isinstance(reported, UntracedViolation)
    assert reported.label == "foo" and "decided statically" in reported.prover_report
    assert [e["type"] for e in events] == ["prover_result", "rule_analysis"]

    await cb.on_prover_result({"r foo": RuleResult(path=path, counterexample=None, status="VERIFIED")})
    assert await store.for_rule("r") == []


@pytest.mark.asyncio
async def test_spec_callbacks_account_for_the_run_and_still_emit_its_events():
    """The accounting and the stream events are separate classes in one ``super()`` chain. Each
    event has to reach both."""
    from composer.diagnostics.timing import RunSummary, install_run_summary, set_current_task_id

    summary = RunSummary()
    install_run_summary(summary)
    events: list = []
    _, cb = _capture(events)
    with set_current_task_id("t"):
        await cb.on_prover_run(["certoraRun"])
        await cb.on_prover_link("https://prover.certora.com/output/1/2")
        await cb.on_prover_runtime(4200)
        await cb.on_prover_result({})
    summary.record_phase(task_id="t", label="t", phase="formalization", wall_s=1.0, queue_wait_s=0.0)

    assert [e["type"] for e in events] == ["prover_run", "prover_link", "prover_result"]
    assert events[0]["config"] == {}
    assert summary.prover_total_calls == 1
    assert summary.phases[0].final_link == "https://prover.certora.com/output/1/2"
    assert summary.phases[0].prover_reported_ms == 4200


@pytest.mark.asyncio
async def test_parametric_instantiations_are_all_kept_and_purged_when_stale():
    """A parametric rule is analyzed once per binding: every instantiation survives (keying by rule
    alone would overwrite all but one), re-analysis replaces just that binding, and a fresh run on the
    rule drops bindings that no longer fail."""
    store, cb = _capture()
    await cb.on_analysis_complete(_violated("r", "foo", "<cex-foo/>"), "foo breaks")
    await cb.on_analysis_complete(_violated("r", "bar", "<cex-bar/>"), "bar breaks")
    assert [(r.label, r.analysis) for r in await store.for_rule("r")] == [
        ("bar", "bar breaks"), ("foo", "foo breaks")]      # both kept, stable order

    await cb.on_analysis_complete(_violated("r", "foo"), "foo breaks differently")
    assert [r.analysis for r in await store.for_rule("r")] == ["bar breaks", "foo breaks differently"]

    # A later run covers "r" again and only foo fails now -> bar's stale analysis must not linger.
    await cb.on_prover_result({"r": _violated("r", "foo")})
    await cb.on_analysis_complete(_violated("r", "foo"), "foo still breaks")
    assert [(r.label, r.analysis) for r in await store.for_rule("r")] == [("foo", "foo still breaks")]


# ---------------------------------------------------------------------------
# Which link shapes reach POU
#
# The Solana Prover reports a job as `/jobStatus/<userId>/<jobHash>?anonymousKey=...`, and
# `prover_output_utility` knows `/output/<user>/<job>` and `/job/<job>` and nothing else — so it
# raised, `fetch_verdicts` swallowed the raise and returned {}, and every rule of every CVLR run
# landed in the report as UNKNOWN. Silently: the run itself was green, the rules were VERIFIED in
# the job, and only the deliverable said otherwise.
#
# The fix hands POU the job id, which it accepts directly. These tests pin the shapes rather than
# the mechanism, because the mechanism is somebody else's regex.


def test_the_solana_provers_link_yields_the_job_id():
    assert job_input(
        "https://prover.certora.com/jobStatus/37632/4e5cb4206b044212b2a15b09df996284"
        "?anonymousKey=fe1aba47017d97a9be0483c7bac37030c8b5f1dc"
    ) == "4e5cb4206b044212b2a15b09df996284"


def test_the_anonymous_key_is_not_part_of_the_job_id():
    """The whole failure was a parse, so the parse is worth checking at its edge: an anonymousKey
    carried into the id would fetch nothing, the same symptom by a different route."""
    assert "anonymousKey" not in job_input(
        "https://prover.certora.com/jobStatus/1/abc123?anonymousKey=deadbeef"
    )


@pytest.mark.parametrize(
    "link",
    [
        "https://prover.certora.com/output/37632/4e5cb420/?anonymousKey=fe1aba47",
        "https://prover.certora.com/job/4e5cb420",
        "4e5cb4206b044212b2a15b09df996284",
        "/some/local/emv-1-certora/path",
    ],
)
def test_a_shape_pou_already_handles_is_passed_through_untouched(link):
    """Deliberately not a second implementation of POU's extraction. Every shape it parses today —
    including the local ``emv-`` path its offline mode wants — has to reach it verbatim, or fixing
    the Solana link would break the EVM one."""
    assert job_input(link) == link


def test_the_run_link_fetcher_serves_any_reportable_result():
    """It reads nothing but ``run_link``, so nothing about it is backend-specific."""
    fetcher = make_run_link_fetcher(_FakeAPI({}))
    assert callable(fetcher)


def test_render_html_names_violated_rules_with_no_finding():
    h = render_html(_mini_report().model_copy(update={"findings_unwritten": ["r_bad"]}))
    assert "No finding could be written for 1 violated rule: r_bad" in h


def test_render_html_says_why_the_properties_share_one_group():
    h = render_html(_mini_report().model_copy(update={"grouping_fallback_reason": "grouping failed: 529"}))
    assert "because grouping them failed (grouping failed: 529)" in h

# ---------------------------------------------------------------------------
# Schema 3.8: rule feedback, conf coverage, coverage scores, property coverage
# ---------------------------------------------------------------------------


def _evaluate_report() -> AutoProverReport:
    """A report as an evaluate run writes it: a property judged against the rules, a rule no
    property claims, a remark on a rule, conf coverage and a score."""
    p1 = _fp("C", "p_pay", [("c.spec", "revert_char")], desc="must accept ETH when value > 0")
    p1 = p1.model_copy(update={"coverage": PropertyCoverage(
        status="partial", reason="only the single-step case is checked",
    )})
    p2 = _fp("C", "p_cap", [], desc="supply never exceeds the cap").model_copy(update={
        "coverage": PropertyCoverage(
            status="uncovered", reason="no rule bounds the supply", added_by_evaluator=True,
        ),
    })
    return _mini_report().model_copy(update={
        "run_mode": "evaluate",
        "properties": [p1, p2],
        "rules": [
            *_mini_report().rules,
            RuleVerdict(name="users_own_rule", spec_file="c.spec", outcome=Outcome.TIMEOUT),
        ],
        "groups": [PropertyGroup(slug="deposit-openness", title="Deposit is open",
                                 description="d", status=GroupStatus.GOOD,
                                 members=[("C", "p_pay"), ("C", "p_cap")])],
        "rule_feedback": [RuleFeedback(
            rule="revert_char", spec_file="c.spec", conf="certora/confs/c.conf",
            severity="warning", kind="tolerance-accepts-behaviour",
            explanation="the rule allows a loss of up to 1e6 wei with no stated source for the bound",
            suggested_fix="state the strict property and keep the tolerance in a separate rule",
        )],
        "conf_coverage": [ConfCoverage(
            spec="certora/specs/c.spec", confs=["certora/confs/c.conf"],
            rules_unchecked_before_completion=["users_own_rule"],
            methods_excluded={"revert_char": ["withdraw(uint256)"]},
            completion_conf="certora/confs/c-evaluate-completion.conf", complete=True,
            status="orphaned",
            runs=[ConfRunRecord(
                conf="certora/confs/c.conf", status="ran",
                prover_links=["https://prover.certora.com/output/1/a", "https://prover.certora.com/output/1/b"],
            )],
        )],
        "coverage_scores": [SpecCoverageScore(
            name="static_coverage", score=0.625, views={"scene": 0.5, "main_contract": 0.75},
        )],
        "evaluation_summary": EvaluationSummary(
            specs=SpecStatusCounts(orphaned=1),
            confs=ConfStatusCounts(in_scope=1, ran=1),
            rules=RuleOutcomeCounts(good=1),
            properties=PropertyCounts(total=2, attempted=1, faithfulness_exact=1),
        ),
    })


def test_evaluate_statuses_and_summary_round_trip():
    report = _evaluate_report()
    assert report.schema_version == "4.12"
    reloaded = AutoProverReport.model_validate_json(report.model_dump_json())
    assert reloaded == report
    # The orphan survives the round trip: a rule with no property pointing at it.
    referenced = {ref for p in reloaded.properties for ref in p.rule_refs}
    assert [r.name for r in reloaded.rules if r.ref not in referenced] == ["users_own_rule"]
    assert reloaded.properties[1].coverage is not None
    assert reloaded.properties[1].coverage.added_by_evaluator
    assert len(reloaded.conf_coverage[0].runs[0].prover_links) == 2
    assert reloaded.conf_coverage[0].status == "orphaned"
    assert reloaded.conf_coverage[0].runs[0].status == "ran"
    assert reloaded.evaluation_summary is not None
    assert reloaded.evaluation_summary.confs == ConfStatusCounts(in_scope=1, ran=1)


def test_a_report_states_what_its_evaluate_run_evaluated() -> None:
    assert _evaluate_report().evaluated is None
    evaluated = EvaluatedInputs(property_suite="certora/properties/full.property-suite.json")
    report = _evaluate_report().model_copy(update={"evaluated": evaluated})
    reloaded = AutoProverReport.model_validate_json(report.model_dump_json())
    assert reloaded.evaluated == evaluated
    assert reloaded.evaluated.verification_results is None
    given = EvaluatedInputs(
        property_suite="certora/properties/full.property-suite.json",
        verification_results="out/vault-results.json",
    )
    report = _evaluate_report().model_copy(update={"evaluated": given})
    assert AutoProverReport.model_validate_json(report.model_dump_json()).evaluated == given
    with pytest.raises(PydanticValidationError):
        EvaluatedInputs.model_validate({"property_suite": ""})


def test_conf_coverage_states_its_statuses() -> None:
    with pytest.raises(PydanticValidationError):
        ConfCoverage.model_validate({"spec": "s.spec", "confs": ["c.conf"], "complete": False})
    with pytest.raises(PydanticValidationError):
        ConfRunRecord.model_validate({"conf": "c.conf"})


def test_conf_coverage_without_runs_loads() -> None:
    # Reports written before schema 4.2 have no `runs`.
    cov = ConfCoverage.model_validate(
        {"spec": "s.spec", "status": "complete", "confs": ["c.conf"], "complete": False}
    )
    assert cov.runs == []


def test_a_mutant_keeps_its_prover_links() -> None:
    mutant = Mutant(
        target_property="p", mutant_class="syntactic", old_str="a", new_str="b",
        scenario="s", rationale="r", accepted=True, status="killed", killed_by=["rule"],
        prover_links=["https://prover.certora.com/output/1/a"],
    )
    report = _evaluate_report().model_copy(
        update={"mutation": MutationReport(mutants=[mutant], killed=1)}
    )
    reloaded = AutoProverReport.model_validate_json(report.model_dump_json())
    assert reloaded.mutation is not None
    assert reloaded.mutation.mutants[0].prover_links == ["https://prover.certora.com/output/1/a"]
    # A mutant that was not run has none.
    assert Mutant.model_validate(
        {"target_property": "p", "mutant_class": "syntactic", "old_str": "a", "new_str": "b",
         "scenario": "s", "rationale": "r"}
    ).prover_links == []


def test_prioritization_round_trips():
    report = _mini_report().model_copy(update={
        "run_mode": "prioritized",
        "prioritization": Prioritization(
            claim="Payments are accepted.",
            justification="Paying is the only way funds enter.",
            pursued=[PursuedProperty(
                component=ComponentName("C"), title=PropertyTitle("p_pay"), score=90,
                critical_match=True, rationale="Funds are stuck otherwise.",
            )],
        ),
        "deprioritized": [DeprioritizedProperty(
            component=ComponentName("D"), title=PropertyTitle("p_other"), sort="safety_property",
            description="d", score=20, critical_match=False, rationale="Lower stakes.",
        )],
    })
    assert AutoProverReport.model_validate_json(report.model_dump_json()) == report


def test_pre_3_10_deprioritized_loads_without_critical_match():
    data = _mini_report().model_dump(mode="json")
    data["schema_version"] = "3.9"
    del data["prioritization"]
    data["deprioritized"] = [{
        "component": "D", "title": "p_other", "sort": "safety_property", "description": "d",
        "score": 20, "rationale": "Lower stakes.",
    }]
    old = AutoProverReport.model_validate(data)
    assert old.prioritization is None
    assert old.deprioritized[0].critical_match is None


def test_a_3_9_report_with_the_run_wide_patch_still_loads():
    """Schema 4.0 replaced ``deliverable_patch`` and ``prover_confs`` with per-unit deliverables. A
    report that still has them loads, without them."""
    data = _mini_report().model_dump(mode="json")
    del data["unit_deliverables"]
    data["schema_version"] = "3.9"
    del data["prioritization"]
    data["deliverable_patch"] = "certora/cvlr/harness.patch"
    data["prover_confs"] = {"Vault": "certora/cvlr/confs/vault.conf"}

    old = AutoProverReport.model_validate(data)
    assert old.unit_deliverables == {}
    assert "deliverable_patch" not in old.model_dump()


def test_unit_deliverables_render_as_a_table():
    report = _mini_report().model_copy(update={"unit_deliverables": {
        "Vault": UnitDeliverable(
            patch="certora/cvlr/components/vault/vault.patch",
            conf="certora/cvlr/components/vault/vault.conf",
        ),
        "Cut": UnitDeliverable(patch="certora/cvlr/components/cut/cut.patch"),
    }})
    h = render_html(report)
    assert "Reproducing the proofs" in h
    assert "certora/cvlr/components/vault/vault.conf" in h
    assert "certora/cvlr/components/cut/cut.patch" in h
    assert "Reproducing the proofs" not in render_html(_mini_report())


@pytest.mark.parametrize("version", ["3.0", "3.1", "3.2", "3.3", "3.4", "3.5", "3.6", "3.7", "3.8"])
def test_older_reports_still_load_and_render(version):
    # Written before the 3.8 and 3.9 fields existed: none of them is present in the JSON.
    data = _mini_report().model_dump(mode="json")
    for key in ("rule_feedback", "conf_coverage", "coverage_scores", "run_failure"):
        del data[key]
    for prop in data["properties"]:
        del prop["coverage"]
    data["schema_version"] = version

    old = AutoProverReport.model_validate(data)
    assert old.schema_version == version
    assert old.rule_feedback == [] and old.conf_coverage == [] and old.coverage_scores == []
    assert all(p.coverage is None for p in old.properties)

    h = render_html(old)
    assert "Formalization gaps" in h
    assert "Rule feedback" not in h and "Spec coverage" not in h and "Unclaimed" not in h
    assert "Property coverage" not in h


def test_render_html_shows_rule_feedback_inside_the_gaps_section():
    h = render_html(_evaluate_report())
    gaps = h.index("<h2>Formalization gaps</h2>")
    feedback = h.index("Rule feedback (1)")
    assert gaps < feedback
    # Still inside the gaps section: no other section starts between the heading and the table.
    assert "<section" not in h[gaps:feedback]
    assert "tolerance-accepts-behaviour" in h
    assert "no stated source for the bound" in h
    assert "keep the tolerance in a separate rule" in h
    assert "certora/confs/c.conf" in h
    assert 'class="badge badge-warn">warning<' in h


def test_render_html_lists_rules_no_property_claims():
    h = render_html(_evaluate_report())
    assert "Unclaimed CVL rules (1)" in h
    assert "users_own_rule" in h


def test_render_html_shows_conf_coverage_and_scores():
    h = render_html(_evaluate_report())
    assert "<h2>Spec coverage</h2>" in h
    assert "static_coverage" in h and "0.62" in h
    assert "main_contract: 0.75" in h and "scene: 0.50" in h
    assert "certora/confs/c-evaluate-completion.conf" in h
    assert "withdraw(uint256)" in h
    assert ">Complete<" in h


def test_render_html_shows_property_coverage_in_the_group():
    h = render_html(_evaluate_report())
    group = h.index('id="deposit-openness"')
    table = h.index("<h3>Property coverage</h3>")
    gaps = h.index("<h2>Formalization gaps</h2>")
    # Inside the group's section, after its rule table.
    assert group < table < gaps
    assert "<section" not in h[group + 1:table]
    section = h[table:gaps]
    assert 'class="badge badge-warn">Partially covered<' in section
    assert "only the single-step case is checked" in section
    assert 'class="badge badge-bad">Uncovered<' in section
    assert "no rule bounds the supply" in section
    # Only the property the evaluator added carries the tag.
    assert section.count("added by evaluator") == 1
    assert section.index("supply never exceeds the cap") < section.index("added by evaluator")


def test_render_html_without_property_coverage_has_no_coverage_table():
    assert "Property coverage" not in render_html(_mini_report())


# ---------------------------------------------------------------------------
# A property its rules establish only in part
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_collect_carries_what_a_cvlr_mapping_leaves_unestablished():
    """A lending program's max-LTV property mapped to rules that never reached the borrow cap: the
    cap's rules timed out and were dropped. The author's commentary said so, but only in a file the
    report never read, and the report showed the property as formalized like any other."""
    from composer.spec.cvlr.harness import GeneratedHarness
    from composer.spec.cvlr.state import PropertyRuleMapping as CvlrMapping

    result = GeneratedHarness(
        commentary="c",
        harness="h",
        property_rules=[
            CvlrMapping(property_title="within_max_ltv", rules=["rule_post_check"],
                        unestablished="The borrow cap is unverified: its rules timed out."),
            CvlrMapping(property_title="no_dust", rules=["rule_no_dust"]),
        ],
    )
    assert result.unestablished_parts() == {
        "within_max_ltv": "The borrow cap is unverified: its rules timed out.",
    }

    async def no_verdicts(_formalized):
        return {}

    props = [_prop("within_max_ltv", "max ltv"), _prop("no_dust", "no dust")]
    properties, *_ = await collect(
        [ReportComponentInput(name="Borrowing", props=props,
                              formalized=Delivered(result, pathlib.Path("borrowing.rs")))],
        fetch_verdicts=no_verdicts,
    )
    by_title = {p.title: p for p in properties}
    assert by_title["within_max_ltv"].unestablished == (
        "The borrow cap is unverified: its rules timed out.")
    assert by_title["no_dust"].unestablished is None


def test_coverage_warns_of_a_property_established_only_in_part():
    partial = _fp("C", "within_max_ltv", [("c.rs", "r")]).model_copy(
        update={"unestablished": "the cap"})
    whole = _fp("C", "no_dust", [("c.rs", "r2")])
    cov = validate(
        properties=[partial, whole], rules=[_rv("c.rs", "r"), _rv("c.rs", "r2")],
        groups=[_pg("g", [partial.key, whole.key])], skipped=[], gave_up=[], curtailed=[],
        dropped_orphan_rules=0,
    )
    assert any("established only in part" in w and "within_max_ltv" in w for w in cov.warnings)
    assert not any("no_dust" in w for w in cov.warnings)


def test_render_html_shows_what_a_property_leaves_unestablished_in_its_group():
    report = _mini_report()
    report.properties[0] = report.properties[0].model_copy(
        update={"unestablished": "only the single-deposit case is checked"})
    h = render_html(report)
    group = h.index('id="deposit-openness"')
    table = h.index("Not established by these")
    assert group < table
    assert "<section" not in h[group + 1:table]
    assert "only the single-deposit case is checked" in h[table:]
    assert "Not established by these" not in render_html(_mini_report())


def test_a_rule_named_like_a_family_is_its_own_declaration():
    """A Rust macro and a function can share a name."""
    rules = [_rv("u.rs", "check"), _rv("u.rs", "check_a").model_copy(update={"family": "check"})]
    cov = validate(properties=[], rules=rules, groups=[], skipped=[], gave_up=[], curtailed=[],
                   dropped_orphan_rules=0)
    assert cov.rule_declarations == 2


class _Annotated(GeneratedCVL):
    """A result whose author qualified what its rules show."""

    def unestablished_parts(self):
        return {"p_part": "the <upper> bound"}

    def rule_notes(self):
        return {
            "r_stood": RuleNote(indirect=StandIn(function="crate::settle", reason="[3003]")),
            "r_lost": RuleNote(family="gates", indirect=StandIn(function="crate::f", reason="x")),
        }


@pytest.mark.asyncio
@pytest.mark.parametrize("grouped", [True, False])
async def test_an_authors_qualifiers_reach_the_report_however_it_is_grouped(grouped: bool):
    """An empty grouping leaves every property out, so the fallback grouping is used."""
    titles = {"p_whole": "r_ok", "p_part": "r_part", "p_stood": "r_stood", "p_lost": "r_lost"}
    gen = _gen({p: [r] for p, r in titles.items()}, link="L1")
    drafts = [
        PropertyGroupDraft(slug=p, title=p, description="d", members=[("C", p)]) for p in titles
    ] if grouped else []
    report = await build.build_report(
        contract_name="C", backend="prover",
        components=[_input("C", "c.spec", [_prop(p, "d") for p in titles],
                           _Annotated.model_validate(gen.model_dump()))],
        llm=_StructuredStubModel(output=GroupingResult(groups=drafts)),
        fetch_verdicts=_fetcher({"L1": [
            _fake_check(r, NodeStatus.VERIFIED) for r in ("r_ok", "r_part", "r_stood")
        ]}),
    )

    status = {title: g.status for g in report.groups for _, title in g.members}
    if grouped:
        assert status["p_whole"] is GroupStatus.GOOD
    assert status["p_part"] is status["p_stood"] is GroupStatus.PARTIAL
    lost = next(r for r in report.rules if r.name == "r_lost")
    assert (lost.outcome, lost.family) == (Outcome.UNKNOWN, "gates")
    assert lost.stand_in is not None, "no run reported it, and the author's note still stands"
    assert "the &lt;upper&gt; bound" in render_html(report)


def test_render_html_says_why_a_component_gave_up():
    report = _mini_report().model_copy(update={"gave_up_components": [
        GaveUpComponent(component="Vault", properties=[_prop("x", "d")],
                        reason="the solver <never> returns"),
        GaveUpComponent(component="Old", properties=[_prop("y", "d")]),
    ]})
    h = render_html(report)
    assert "the solver &lt;never&gt; returns" in h
    assert "None" not in h[h.index("<h4>Old</h4>"):h.index("<h4>Old</h4>") + 80]


def test_a_3_11_report_still_loads():
    old = _mini_report().model_copy(update={"gave_up_components": [
        GaveUpComponent(component="D", properties=[_prop("x", "d")]),
    ]}).model_dump(mode="json")
    old["schema_version"] = "3.11"
    del old["gave_up_components"][0]["reason"]
    del old["build_environment"], old["coverage"]["rule_declarations"]
    for p in old["properties"]:
        del p["unestablished"]
    for r in old["rules"]:
        del r["family"], r["stand_in"], r["lemma"]
    render_html(AutoProverReport.model_validate(old))


def test_a_report_from_before_the_unit_deliverables_still_loads():
    edited = SourceEditRecord(component="Vault", applied_edits=[], cumulative_diff="d")
    data = _mini_report().model_copy(update={"source_edits": [edited]}).model_dump(mode="json")
    del data["unit_deliverables"], data["source_edits"][0]["patch_path"]
    for component in data["curtailed_components"]:
        del component["source_edits"]
    data["schema_version"] = "3.12"

    old = AutoProverReport.model_validate(data)
    assert old.unit_deliverables == {}
    assert old.source_edits[0].patch_path is None
