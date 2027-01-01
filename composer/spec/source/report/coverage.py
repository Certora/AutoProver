"""Coverage validation for the property-keyed report.

The partition is over **properties** (a claim has exactly one home), not rules — a rule whose
properties span several groups is expected (rules repeat) and reported as an informational stat, not
an error. Hard issues (a property in >1 group, or a group naming a property that doesn't exist) raise
`ValidationError`; `build` catches it and degrades to the single ``general`` bucket, whose shape is
trivially valid so a re-validate cannot raise. Soft issues go into `CoverageReport.warnings`.
"""
from collections import Counter, defaultdict
from collections.abc import Collection

from composer.spec.source.report.schema import (
    CoverageReport, CurtailedComponent, FormalizedProperty, GaveUpComponent, Outcome,
    PropertyGroup, PropertyKey, RuleRef, RuleVerdict, SkippedClaim,
)


class ValidationError(RuntimeError):
    """Hard failure during validation — a bug in inputs or grouping."""


def validate(
    *,
    properties: list[FormalizedProperty],
    rules: list[RuleVerdict],
    groups: list[PropertyGroup],
    skipped: list[SkippedClaim],
    gave_up: list[GaveUpComponent],
    curtailed: list[CurtailedComponent],
    dropped_orphan_rules: int,
    deprioritized_count: int = 0,
    narrowed: Collection[PropertyKey] = (),
) -> CoverageReport:
    """Cross-check the grouping against the property set; produce a `CoverageReport`.

    Raises `ValidationError` on hard failures (a property in >1 group, or a group naming a property
    absent from the report). A property in no group is recorded (``properties_in_no_group``) but not
    fatal.
    """
    all_keys: set[PropertyKey] = {p.key for p in properties}
    props_by_key: dict[PropertyKey, FormalizedProperty] = {p.key: p for p in properties}

    appearance: Counter[PropertyKey] = Counter()
    for g in groups:
        for k in g.members:
            appearance[k] += 1

    multi = [k for k, c in appearance.items() if c > 1]
    if multi:
        raise ValidationError(f"properties appearing in multiple groups: {sorted(multi)}")

    excess = sorted(set(appearance) - all_keys)
    if excess:
        raise ValidationError(f"groups reference properties that don't exist: {excess}")

    missing = sorted(all_keys - set(appearance))

    # Informational: rules whose formalizing properties land in more than one group (expected).
    groups_of_rule: dict[RuleRef, set[str]] = defaultdict(set)
    for g in groups:
        for k in g.members:
            p = props_by_key.get(k)
            if p is not None:
                for ref in p.rule_refs:
                    groups_of_rule[ref].add(g.slug)
    spanning = sorted({ref[1] for ref, slugs in groups_of_rule.items() if len(slugs) > 1})

    warnings: list[str] = []
    if curtailed:
        warnings.append(
            f"{len(curtailed)} component(s) were cut short by the run budget; their properties "
            "are excluded from the groupings above (see the budget appendix)."
        )
    if gave_up:
        warnings.append(
            f"{len(gave_up)} component(s) gave up; their properties are excluded from the "
            "groupings above."
        )
    partial = sorted(p.title for p in properties if p.unestablished is not None)
    if partial:
        warnings.append(
            f"{len(partial)} propert(ies) are established only in part; each names what its "
            f"rules do not establish: {', '.join(partial)}."
        )

    part_checked = sorted(p.title for p in properties if p.key in narrowed)
    if part_checked:
        warnings.append(
            f"{len(part_checked)} propert(ies) name entry points outside the component this run "
            "formalized and were not checked there (see run_scoped): "
            f"{', '.join(part_checked)}."
        )

    # A rule a property maps to but no run reported. Distinguishable from a rule the checker
    # genuinely returned UNKNOWN for, which carries the link of the run that said so. Named
    # rather than left to render as a bare UNKNOWN row, which reads like a checker failure.
    no_verdict = sorted(
        r.name for r in rules if r.outcome is Outcome.UNKNOWN and r.prover_link is None
    )
    if no_verdict:
        warnings.append(
            f"No run reported a verdict for {len(no_verdict)} rule(s) a property maps to: "
            f"{', '.join(no_verdict)}."
        )

    sizes = [len(g.members) for g in groups]
    if deprioritized_count:
        warnings.append(
            f"{deprioritized_count} inferred propert(ies) were deprioritized before "
            "formalization; this run pursued a focus, not the whole property set."
        )

    return CoverageReport(
        total_properties=len(properties),
        deprioritized_count=deprioritized_count,
        total_rules=len(rules),
        rule_declarations=len({(r.spec_file, r.family, None if r.family else r.name) for r in rules}),
        total_groups=len(groups),
        properties_per_group_min=min(sizes) if sizes else 0,
        properties_per_group_max=max(sizes) if sizes else 0,
        property_coverage_complete=not (missing or gave_up or curtailed),
        properties_in_no_group=missing,
        rules_spanning_multiple_groups=spanning,
        skipped_count=len(skipped),
        gave_up_component_count=len(gave_up),
        curtailed_component_count=len(curtailed),
        dropped_orphan_rules=dropped_orphan_rules,
        warnings=warnings,
    )
