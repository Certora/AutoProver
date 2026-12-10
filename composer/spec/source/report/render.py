"""Render an `AutoProverReport` (report.json) as a standalone HTML report.

Single self-contained page (inline CSS, no external assets): a header with outcome counts, one
section per high-level `PropertyGroup` (status badge + description + a rule table whose per-rule
descriptions are the in-group property claims that pull each rule in, then a property-coverage
table when the properties carry coverage judgements), a formalization-gaps section
(declined properties, components that gave up, review remarks on rules, and rules no property
claims), a spec-coverage section (per-spec conf coverage and coverage scores, when present), an
appendix for components the run budget cut
short (counts-first summary per component, collapsed per-property breakdown), and a coverage
footer. The HTML is built by
``autoprove_report.html.j2``; this module only assembles the render context — no markup here. The
template's parameters are typed by `ReportTemplateParams` and rendered through the `TypedTemplate`
infra, so a context/template drift is a type error.

Outcome **colour** is backend-independent (a GOOD outcome is green whether it was proven or merely
tested); the outcome **label** ("Verified" vs "Successful test") and the prose **nouns** ("CVL
rules" vs "tests") are chosen from the report's ``backend`` tag. The link column is rendered only
when some rule actually carries a run link.

HTML is opt-in — the pipeline writes report.json; render it on demand:

    autoprove-report-render certora/ap_report/report.json [--out report.html]
"""
import argparse
import sys
from collections import Counter
from pathlib import Path
from typing import TypedDict
from collections.abc import Sequence

from composer.spec.gen_types import TypedTemplate
from composer.templates.loader import load_jinja_template
from composer.spec.source.report.schema import (
    AutoProverReport, BuildEnvironment, ComponentName, ConfCoverage, CoverageReport,
    CoverageStatus, CurtailedComponent, FeedbackSeverity, Finding, FormalizedProperty,
    GaveUpComponent, GroupStatus, HoistedClaim, Outcome, PropertyGroup, PropertyKey,
    ReportBackend, RuleFeedback, RuleName, RuleRef, RuleVerdict, RunFailure, SkippedClaim,
    SourceEditRecord, SpecCoverageScore, StandIn, UnitDeliverable,
)


# Outcome / GroupStatus -> CSS kind. Backend-independent: only the label varies by backend.
_OUTCOME_KIND: dict[Outcome, str] = {
    Outcome.GOOD: "ok",
    Outcome.BAD: "bad",
    Outcome.ERROR: "bad",
    Outcome.TIMEOUT: "warn",
    Outcome.UNKNOWN: "muted",
    Outcome.SANITY_FAILED: "warn",
}
_GROUP_KIND: dict[GroupStatus, str] = {
    GroupStatus.GOOD: "ok",
    GroupStatus.BAD: "bad",
    GroupStatus.PARTIAL: "warn",
    GroupStatus.UNKNOWN: "muted",
}
# Finding severity -> CSS badge kind. Unknown severities render muted.
_SEVERITY_KIND: dict[str, str] = {
    "critical": "bad",
    "high": "bad",
    "medium": "warn",
    "low": "info",
    "informational": "muted",
}

# Property coverage status -> (badge label, CSS badge kind).
_COVERAGE_BADGE: dict[CoverageStatus, tuple[str, str]] = {
    "covered": ("Covered", "ok"),
    "partial": ("Partially covered", "warn"),
    "uncovered": ("Uncovered", "bad"),
}

# Rule-feedback severity -> CSS badge kind.
_FEEDBACK_KIND: dict[FeedbackSeverity, str] = {
    "error": "bad",
    "warning": "warn",
    "info": "info",
}

# Per-backend human labels: the data carries the neutral `Outcome`; these turn it into the words an
# auditor reads ("Verified" for a proof, "Successful test" for a forge run).
_OUTCOME_LABELS: dict[ReportBackend, dict[Outcome, str]] = {
    "prover": {
        Outcome.GOOD: "Verified", Outcome.BAD: "Violated", Outcome.ERROR: "Error",
        Outcome.TIMEOUT: "Timeout", Outcome.UNKNOWN: "Unknown",
        Outcome.SANITY_FAILED: "Sanity failed",
    },
    "foundry": {
        Outcome.GOOD: "Successful test", Outcome.BAD: "Failing test", Outcome.ERROR: "Error",
        Outcome.TIMEOUT: "Timeout", Outcome.UNKNOWN: "Unknown",
        Outcome.SANITY_FAILED: "Sanity failed",
    },
    # The analysis-only backend never produces a verdict, so UNKNOWN is the label that matters:
    # "Unverified" states why the row is empty, where "Unknown" would read as a failed attempt.
    # The rest are neutral words, present because the table has to be total.
    "none": {
        Outcome.GOOD: "Passed", Outcome.BAD: "Failed", Outcome.ERROR: "Error",
        Outcome.TIMEOUT: "Timeout", Outcome.UNKNOWN: "Unverified",
        Outcome.SANITY_FAILED: "Sanity failed",
    },
}
_GROUP_LABELS: dict[ReportBackend, dict[GroupStatus, str]] = {
    "prover": {
        GroupStatus.GOOD: "Verified", GroupStatus.BAD: "Violated",
        GroupStatus.PARTIAL: "Partial", GroupStatus.UNKNOWN: "No results",
    },
    "foundry": {
        GroupStatus.GOOD: "All tests passing", GroupStatus.BAD: "Has failing test",
        GroupStatus.PARTIAL: "Partial", GroupStatus.UNKNOWN: "No results",
    },
    "none": {
        GroupStatus.GOOD: "All passing", GroupStatus.BAD: "Has failure",
        GroupStatus.PARTIAL: "Partial", GroupStatus.UNKNOWN: "Unverified",
    },
}


class ReportTerms(TypedDict):
    """Backend-specific prose nouns for the report chrome (title, the word for a verification unit,
    etc.). Keeps the data model neutral while the rendered page reads correctly for each backend."""
    title: str           # page <title> / <h1>
    unit_singular: str   # "rule" / "test" — footer counts
    unit_plural: str     # "CVL rules" / "tests" — subtitle + footer
    unit_cap: str        # "Rule" / "Test" — the verdict-table column header
    outcomes_label: str  # "Rule outcomes" / "Test outcomes" — the header chip label


_TERMS: dict[ReportBackend, ReportTerms] = {
    "prover": ReportTerms(
        title="Formal verification report", unit_singular="rule", unit_plural="CVL rules",
        unit_cap="Rule", outcomes_label="Rule outcomes",
    ),
    "foundry": ReportTerms(
        title="Foundry test report", unit_singular="test", unit_plural="tests",
        unit_cap="Test", outcomes_label="Test outcomes",
    ),
    "none": ReportTerms(
        title="Property report", unit_singular="property", unit_plural="properties",
        unit_cap="Property", outcomes_label="Property outcomes",
    ),
}

#: The order in which outcome counts are listed.
OUTCOME_ORDER = [
    Outcome.GOOD, Outcome.BAD, Outcome.SANITY_FAILED, Outcome.TIMEOUT, Outcome.ERROR,
    Outcome.UNKNOWN,
]
_GROUP_ORDER = [GroupStatus.GOOD, GroupStatus.BAD, GroupStatus.PARTIAL, GroupStatus.UNKNOWN]


# ---------------------------------------------------------------------------
# Typed view-models — the exact shapes the template consumes.
# ---------------------------------------------------------------------------

class LinkView(TypedDict):
    href: str | None
    label: str


class RunView(TypedDict):
    slug: str
    href: str | None


class ChipView(TypedDict):
    label: str
    kind: str
    n: int


class RowView(TypedDict):
    name: str
    label: str
    kind: str
    line: int | None
    link: LinkView
    descriptions: list[str]
    #: Backend diagnostic for a non-GOOD row (e.g. the fuzzer's counterexample / failed-assertion
    #: message). ``None`` when the backend supplied none.
    message: str | None
    #: The declaration that generated this rule along with others, when it has one.
    family: str | None
    stand_in: StandIn | None


class PropertyCoverageView(TypedDict):
    """One member property's coverage judgement, for a report that carries them."""
    description: str
    label: str
    kind: str
    reason: str
    added_by_evaluator: bool


class UnestablishedView(TypedDict):
    """One member property and the part of it the author said its rules do not establish."""
    description: str
    unestablished: str


class GroupView(TypedDict):
    slug: str
    title: str
    description: str
    label: str
    kind: str
    rows: list[RowView]
    #: True when any member property's component was verified against edited source; renders
    #: the "edited source" badge linking to the source-modifications appendix.
    edited: bool
    #: Coverage judgements of the group's properties, in member order. Empty unless some member
    #: carries one (an evaluate run), so the table is absent from every other report.
    coverage: list[PropertyCoverageView]
    #: The group's properties that are established only in part, in member order. Empty when the
    #: author claimed every member in full.
    unestablished: list[UnestablishedView]


class FindingView(TypedDict):
    title: str
    severity: str
    severity_kind: str
    impact_level: str | None
    likelihood_level: str | None
    risk_reasoning: str | None
    summary: str
    impact: str
    description: str
    attack_path: str | None
    assumptions_and_uncertainties: str | None
    link: LinkView
    rule_name: str | None
    spec_file: str | None


class CurtailedRowView(TypedDict):
    """One property row in a curtailed component's per-property breakdown. ``units`` (drafted
    rows) and ``note`` (skip reason) feed the Notes cell; both empty renders an em-dash."""
    description: str
    sort: str
    label: str
    kind: str
    units: Sequence[str]
    note: str | None


class CurtailedView(TypedDict):
    component: str
    status_label: str
    status_kind: str
    summary: str
    artifact: str | None
    link: LinkView
    detail: str | None
    rows: list[CurtailedRowView]
    source_edits: SourceEditRecord | None


class FeedbackView(TypedDict):
    rule: str
    spec_file: str | None
    conf: str | None
    severity: str
    severity_kind: str
    kind: str
    explanation: str
    suggested_fix: str | None


class ConfCoverageView(TypedDict):
    spec: str
    confs: list[str]
    #: "Complete" / "Incomplete" badge.
    label: str
    status_kind: str
    rules_unchecked: list[str]
    #: ``(rule, excluded methods)`` pairs, in rule order.
    methods_excluded: list[tuple[str, list[str]]]
    completion_conf: str | None


class ScoreView(TypedDict):
    name: str
    score: str
    views: list[tuple[str, str]]


class ReportTemplateParams(TypedDict):
    """The full, typed context of ``autoprove_report.html.j2``."""
    contract_name: str
    run_timestamp_utc: str | None
    coverage: CoverageReport
    terms: ReportTerms
    has_links: bool
    prover_runs: list[RunView]
    rule_counts: list[ChipView]
    group_counts: list[ChipView]
    findings: list[FindingView]
    findings_unwritten: list[RuleName]
    grouping_fallback_reason: str | None
    groups: list[GroupView]
    hoisted: list[HoistedClaim]
    skipped: list[SkippedClaim]
    gave_up: list[GaveUpComponent]
    #: Review remarks on rules, rendered inside the formalization-gaps section.
    rule_feedback: list[FeedbackView]
    #: Rules no property maps to. Only a report that keeps them (an evaluate run) has any.
    orphan_rules: list[RowView]
    conf_coverage: list[ConfCoverageView]
    coverage_scores: list[ScoreView]
    curtailed: list[CurtailedView]
    source_edits: list[SourceEditRecord]
    unit_deliverables: dict[ComponentName, UnitDeliverable]
    #: ``None`` both for a backend that compiles nothing and for a report written before the field
    #: existed, so the template states only what it has rather than inferring confinement from
    #: silence.
    build_environment: BuildEnvironment | None
    run_failure: RunFailure | None


_REPORT_TEMPLATE = TypedTemplate[ReportTemplateParams]("autoprove_report.html.j2")


def outcome_label(backend: ReportBackend, outcome: Outcome) -> str:
    """The human word an auditor reads for an ``Outcome`` under a backend (e.g. a ``prover``
    ``GOOD`` → "Verified", a ``foundry`` ``GOOD`` → "Successful test").

    The report's HTML render is the primary consumer, but the console/TUI verdict
    rollups reuse this so the same run reads with one vocabulary everywhere — this is
    the single place the per-backend wording lives."""
    return _OUTCOME_LABELS[backend][outcome]


#: One glyph per outcome, for the places a verdict has to scan at a glance rather than read: the
#: console rollup's per-unit listing and the TUI's notice callouts. Backend-independent, unlike the
#: labels — a ✓ means the same thing whichever prover produced it.
_OUTCOME_GLYPHS: dict[Outcome, str] = {
    Outcome.GOOD: "✓",
    Outcome.BAD: "✗",
    Outcome.TIMEOUT: "⧖",
    Outcome.ERROR: "!",
    Outcome.UNKNOWN: "?",
    Outcome.SANITY_FAILED: "∅",
}


def outcome_glyph(outcome: Outcome) -> str:
    """The at-a-glance mark for an ``Outcome``. Lives beside :func:`outcome_label` because it answers
    the same question — how this outcome reads to a human — and every surface that shows a glyph
    must show the same one."""
    return _OUTCOME_GLYPHS[outcome]


def _is_url(link: str) -> bool:
    return link.startswith("http://") or link.startswith("https://")


def _link_view(link: str | None) -> LinkView:
    """How a run link renders: a clickable URL, a plain 'local run' label, or an em-dash."""
    if link and _is_url(link):
        return {"href": link, "label": "prover run"}
    if link:
        return {"href": None, "label": "local run"}
    return {"href": None, "label": "—"}


def _outcome_counts(outcomes: list[Outcome], labels: dict[Outcome, str]) -> list[ChipView]:
    """Per-outcome chip data, in display order, omitting outcomes with no occurrences."""
    c = Counter(outcomes)
    return [
        {"label": labels[o], "kind": _OUTCOME_KIND[o], "n": c[o]}
        for o in OUTCOME_ORDER if c.get(o)
    ]


#: What a GOOD satisfy rule showed: that an execution reaching it exists. Labelled apart from
#: the backend's GOOD word, which reads as "the property holds on every execution".
_WITNESS_FOUND = "Witness found"


def _rule_label(rule: RuleVerdict, labels: dict[Outcome, str]) -> str:
    if rule.kind == "satisfy" and rule.outcome is Outcome.GOOD:
        return _WITNESS_FOUND
    return labels[rule.outcome]


def _rule_counts(rules: list[RuleVerdict], labels: dict[Outcome, str]) -> list[ChipView]:
    """`_outcome_counts`, with GOOD satisfy rules in a chip of their own."""
    witnesses = sum(1 for r in rules if r.kind == "satisfy" and r.outcome is Outcome.GOOD)
    chips = _outcome_counts(
        [r.outcome for r in rules if not (r.kind == "satisfy" and r.outcome is Outcome.GOOD)],
        labels,
    )
    if witnesses:
        chips.append({"label": _WITNESS_FOUND, "kind": _OUTCOME_KIND[Outcome.GOOD], "n": witnesses})
    return chips


def _group_counts(statuses: list[GroupStatus], labels: dict[GroupStatus, str]) -> list[ChipView]:
    """Per-group-status chip data, in display order, omitting statuses with no occurrences."""
    c = Counter(statuses)
    return [
        {"label": labels[s], "kind": _GROUP_KIND[s], "n": c[s]}
        for s in _GROUP_ORDER if c.get(s)
    ]


def _group_view(
    group: PropertyGroup,
    props_by_key: dict[PropertyKey, FormalizedProperty],
    rules_by_ref: dict[RuleRef, RuleVerdict],
    unit_labels: dict[Outcome, str],
    group_labels: dict[GroupStatus, str],
    edited_components: set[ComponentName],
) -> GroupView:
    """Invert the group's members into rule rows: each rule the group's properties formalize, labelled
    with the descriptions of the in-group properties that pull it in (the edge labels). The same rule
    can label differently under another group, which is why this is computed per group, not stored."""
    descriptions: dict[RuleRef, list[str]] = {}
    order: list[RuleRef] = []
    for k in group.members:
        p = props_by_key.get(k)
        if p is None:
            continue
        for ref in p.rule_refs:
            if ref not in descriptions:
                descriptions[ref] = []
                order.append(ref)
            if p.description not in descriptions[ref]:
                descriptions[ref].append(p.description)

    rows: list[RowView] = []
    for ref in order:
        rule = rules_by_ref.get(ref)
        outcome = rule.outcome if rule else Outcome.UNKNOWN
        rows.append({
            "name": ref[1],
            "label": _rule_label(rule, unit_labels) if rule else unit_labels[outcome],
            "kind": _OUTCOME_KIND[outcome],
            "line": rule.line if rule else None,
            "link": _link_view(rule.prover_link if rule else None),
            "descriptions": descriptions[ref],
            "message": rule.message if rule else None,
            "family": rule.family if rule else None,
            "stand_in": rule.stand_in if rule else None,
        })
    return {
        "slug": group.slug,
        "title": group.title,
        "description": group.description,
        "label": group_labels[group.status],
        "kind": _GROUP_KIND[group.status],
        "rows": rows,
        "edited": any(component in edited_components for component, _ in group.members),
        "coverage": [
            _property_coverage_view(p)
            for k in group.members
            if (p := props_by_key.get(k)) is not None and p.coverage is not None
        ],
        "unestablished": [
            {"description": p.description, "unestablished": p.unestablished}
            for k in group.members
            if (p := props_by_key.get(k)) is not None and p.unestablished is not None
        ],
    }


def _property_coverage_view(p: FormalizedProperty) -> PropertyCoverageView:
    assert p.coverage is not None
    label, kind = _COVERAGE_BADGE[p.coverage.status]
    return {
        "description": p.description,
        "label": label,
        "kind": kind,
        "reason": p.coverage.reason,
        "added_by_evaluator": p.coverage.added_by_evaluator,
    }


def _finding_view(f: Finding) -> FindingView:
    """Project a `Finding` into the template shape: the finding fields the page shows, plus a
    severity->CSS kind and the prover-run link pulled from provenance."""
    prov = f.provenance
    return {
        "title": f.title,
        "severity": f.severity,
        "severity_kind": _SEVERITY_KIND.get(f.severity, "muted"),
        "impact_level": prov.impact if prov else None,
        "likelihood_level": prov.likelihood if prov else None,
        "risk_reasoning": prov.risk_reasoning if prov else None,
        "summary": f.content.summary,
        "impact": f.content.impact,
        "description": f.content.description,
        "attack_path": f.content.attack_path,
        "assumptions_and_uncertainties": f.content.assumptions_and_uncertainties,
        "link": _link_view(prov.prover_link if prov else None),
        "rule_name": prov.rule_name if prov else None,
        "spec_file": prov.spec_file if prov else None,
    }


def _plural(n: int, singular: str, plural: str) -> str:
    return f"{n} {singular if n == 1 else plural}"


def _curtailed_view(c: CurtailedComponent) -> CurtailedView:
    """One appendix card: a counts-first summary sentence, then a per-property breakdown row per
    inferred property (disposition badge + the declared units / skip reason as notes)."""
    total = len(c.drafted) + len(c.skipped) + len(c.unattempted)
    parts: list[str] = []
    if c.drafted:
        parts.append(f"{len(c.drafted)} drafted but never verified")
    if c.skipped:
        parts.append(f"{len(c.skipped)} skipped")
    if c.unattempted:
        parts.append(f"{len(c.unattempted)} never attempted")
    summary = f"Of {_plural(total, 'inferred property', 'inferred properties')}: {', '.join(parts)}."

    rows: list[CurtailedRowView] = []
    for d in c.drafted:
        rows.append({"description": d.description, "sort": d.sort,
                     "label": "Drafted — unverified", "kind": "warn",
                     "units": d.units, "note": None})
    for s in c.skipped:
        rows.append({"description": s.description, "sort": s.sort,
                     "label": "Skipped", "kind": "muted",
                     "units": [], "note": s.reason})
    for p in c.unattempted:
        rows.append({"description": p.description, "sort": p.sort,
                     "label": "Not attempted", "kind": "muted",
                     "units": [], "note": None})

    published = c.artifact is not None
    return {
        "component": c.component,
        "status_label": "partial draft published" if published else "nothing published",
        "status_kind": "warn" if published else "bad",
        "summary": summary,
        "artifact": c.artifact,
        "link": _link_view(c.run_link),
        "detail": c.detail,
        "rows": rows,
        "source_edits": c.source_edits,
    }


def _feedback_view(f: RuleFeedback) -> FeedbackView:
    return {
        "rule": f.rule,
        "spec_file": f.spec_file,
        "conf": f.conf,
        "severity": f.severity,
        "severity_kind": _FEEDBACK_KIND.get(f.severity, "muted"),
        "kind": f.kind,
        "explanation": f.explanation,
        "suggested_fix": f.suggested_fix,
    }


def _orphan_rows(report: AutoProverReport, unit_labels: dict[Outcome, str]) -> list[RowView]:
    """Rows for the rules no property maps to, in the report's rule order."""
    referenced = {ref for p in report.properties for ref in p.rule_refs}
    return [
        {
            "name": r.name,
            "label": _rule_label(r, unit_labels),
            "kind": _OUTCOME_KIND[r.outcome],
            "line": r.line,
            "link": _link_view(r.prover_link),
            "descriptions": [r.spec_file],
            "message": r.message,
            "family": r.family,
            "stand_in": r.stand_in,
        }
        for r in report.rules if r.ref not in referenced
    ]


def _conf_coverage_view(c: ConfCoverage) -> ConfCoverageView:
    return {
        "spec": c.spec,
        "confs": c.confs,
        "label": "Complete" if c.complete else "Incomplete",
        "status_kind": "ok" if c.complete else "warn",
        "rules_unchecked": list(c.rules_unchecked_before_completion),
        "methods_excluded": sorted((r, ms) for r, ms in c.methods_excluded.items()),
        "completion_conf": c.completion_conf,
    }


def _score_view(s: SpecCoverageScore) -> ScoreView:
    return {
        "name": s.name,
        "score": f"{s.score:.2f}",
        "views": [(k, f"{v:.2f}") for k, v in sorted(s.views.items())],
    }


def _build_context(report: AutoProverReport) -> ReportTemplateParams:
    props_by_key = {p.key: p for p in report.properties}
    rules_by_ref = {r.ref: r for r in report.rules}
    unit_labels = _OUTCOME_LABELS[report.backend]
    group_labels = _GROUP_LABELS[report.backend]
    edited_components = {e.component for e in report.source_edits}
    return {
        "contract_name": report.contract_name,
        "run_timestamp_utc": report.run_timestamp_utc,
        "coverage": report.coverage,
        "terms": _TERMS[report.backend],
        # The link column / runs header only make sense when a backend actually produced run links.
        "has_links": any(r.prover_link for r in report.rules),
        "prover_runs": [
            {"slug": slug, "href": link if _is_url(link) else None}
            for slug, link in sorted(report.prover_links.items())
        ],
        "rule_counts": _rule_counts(report.rules, unit_labels),
        "group_counts": _group_counts([g.status for g in report.groups], group_labels),
        "findings": [_finding_view(f) for f in report.findings],
        "findings_unwritten": report.findings_unwritten,
        "grouping_fallback_reason": report.grouping_fallback_reason,
        "groups": [
            _group_view(g, props_by_key, rules_by_ref, unit_labels, group_labels, edited_components)
            for g in report.groups
        ],
        "hoisted": report.hoisted,
        "skipped": report.skipped,
        "gave_up": report.gave_up_components,
        "rule_feedback": [_feedback_view(f) for f in report.rule_feedback],
        "orphan_rules": _orphan_rows(report, unit_labels),
        "conf_coverage": [_conf_coverage_view(c) for c in report.conf_coverage],
        "coverage_scores": [_score_view(sc) for sc in report.coverage_scores],
        "curtailed": [_curtailed_view(c) for c in report.curtailed_components],
        "source_edits": report.source_edits,
        "unit_deliverables": report.unit_deliverables,
        "build_environment": report.build_environment,
        "run_failure": report.run_failure,
    }


def render_html(report: AutoProverReport) -> str:
    return _REPORT_TEMPLATE.bind(_build_context(report)).render_to(load_jinja_template)


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(
        prog="autoprove-report-render",
        description="Render a report.json as a standalone HTML report.",
    )
    p.add_argument("input", type=Path, help="Path to a report.json produced by the report phase.")
    p.add_argument("--out", type=Path, default=None,
                   help="Output HTML path (default: alongside the input as .html).")
    args = p.parse_args(argv)

    if not args.input.is_file():
        print(f"[autoprove-report-render] no such file: {args.input}", file=sys.stderr)
        return 1

    report = AutoProverReport.model_validate_json(args.input.read_text())
    out_path = args.out or args.input.with_suffix(".html")
    out_path.write_text(render_html(report))
    print(f"[autoprove-report-render] wrote {out_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
