"""Build the property-keyed report in memory: collect -> group -> validate.

`build_report` is the entry point a pipeline's final phase calls. It builds and *returns* the
`AutoProverReport`; persisting it is the caller's job (via the pipeline's `ArtifactStore`). It is
backend-agnostic: the caller supplies a `VerdictFetcher` (how to get per-unit `Outcome`s for this
backend) and a `backend` tag (used only to pick render labels). It is structured so that any single
failure (LLM, validation, an empty grouping) degrades to a single ``general`` bucket rather than
producing no high-level section; the caller additionally treats the whole phase as best-effort.
"""
import logging
from datetime import datetime, timezone

from langchain_core.language_models.chat_models import BaseChatModel

from composer.spec.types import ComponentName, Curtailed
from composer.spec.source.report.collect import (
    Abandoned, EvidenceFetcher, ReportableResult, ReportComponentInput, VerdictFetcher, collect,
)
from composer.spec.source.report.coverage import ValidationError, validate
from composer.spec.source.report.findings import SynthesizedFindings, build_findings
from composer.spec.source.report.grouping import (
    build_fallback_grouping, build_groups, call_grouping_llm, PropertyGroup
)
from composer.spec.source.report.schema import (
    AutoProverReport, BuildEnvironment, DeprioritizedProperty, HoistedClaim, Outcome,
    Prioritization, PropertyKey,
    ReportBackend, RuleRef, RuleVerdict, RunScopedProperty, SourceEditRecord, UnitDeliverable, LeanRun,
    VerificationArtifactRecord,
)

_log = logging.getLogger(__name__)

#: Test escape hatch. When True, a report-phase failure re-raises instead of being
#: absorbed (the grouping fallback here, and the best-effort guard around the whole
#: phase in common_pipeline). Production/manual-harness runs leave this False so a
#: degraded grouping never fails the run; a harness test flips it on so a broken
#: tape (missing/mis-keyed ``report`` lane) fails loudly instead of silently
#: exercising the fallback path. Read as a live module attribute — set it via the
#: module, not a by-value import.
RERAISE_REPORT_FAILURES = False


async def build_report[R: ReportableResult](
    *,
    contract_name: str,
    backend: ReportBackend,
    components: list[ReportComponentInput[R]],
    llm: BaseChatModel,
    fetch_verdicts: VerdictFetcher[R],
    source_edits: list[SourceEditRecord] | None = None,
    curtailed_source_edits: list[SourceEditRecord] | None = None,
    verification_artifacts: list[VerificationArtifactRecord] | None = None,
    findings_llm: BaseChatModel | None = None,
    fetch_evidence: EvidenceFetcher | None = None,
    run_mode: str | None = None,
    prioritization: Prioritization | None = None,
    deprioritized: list[DeprioritizedProperty] | None = None,
    hoisted: list[HoistedClaim] | None = None,
    run_scoped: list[RunScopedProperty] | None = None,
    active_plugins: list[str] | None = None,
    build_environment: BuildEnvironment | None = None,
    unit_deliverables: dict[ComponentName, UnitDeliverable] | None = None,
    lean_runs: list[LeanRun] | None = None,
) -> AutoProverReport:
    """Build and return the in-memory `AutoProverReport`. Persistence is the caller's job.

    When ``findings_llm`` is supplied, violated rules are additionally synthesized into
    audit-issue `Finding`s (best-effort; a synthesis failure yields no findings
    rather than failing the report). ``fetch_evidence`` supplies each violation's captured
    counterexample analysis; it is optional."""
    properties, rules, skipped, gave_up, curtailed, dropped = await collect(
        components, fetch_verdicts=fetch_verdicts
    )
    partial_edits = {e.component: e for e in curtailed_source_edits or []}
    curtailed = [
        c.model_copy(update={"source_edits": partial_edits.get(c.component)}) for c in curtailed
    ]
    rules_by_ref: dict[RuleRef, RuleVerdict] = {r.ref: r for r in rules}
    props_by_key = {p.key: p for p in properties}

    # The grouping may fail three ways; each degrades to the single 'general' bucket so the report
    # always has a high-level section: (a) the LLM call raises, (b) validation rejects a
    # structurally-invalid grouping, (c) the grouping is valid but covers no properties. The
    # fallback bucket holds every property exactly once, so the re-validate below cannot raise.
    # With no formalized properties at all (everything gave up or was budget-curtailed), there is
    # nothing to group and no reason to spend the LLM call.
    fallback_reason: str | None = None
    if not properties:
        groups: list[PropertyGroup] = []
        coverage = validate(
            properties=properties, rules=rules, groups=groups, skipped=skipped,
            gave_up=gave_up, curtailed=curtailed, dropped_orphan_rules=dropped,
            deprioritized_count=len(deprioritized or []),
        )
    else:
        try:
            grouping = await call_grouping_llm(
                llm=llm, contract_name=contract_name, properties=properties,
            )
            groups = build_groups(grouping.groups, props_by_key, rules_by_ref)
            coverage = validate(
                properties=properties, rules=rules, groups=groups, skipped=skipped,
                gave_up=gave_up, curtailed=curtailed, dropped_orphan_rules=dropped,
                deprioritized_count=len(deprioritized or []),
            )
            grouped: set[PropertyKey] = {k for g in groups for k in g.members}
            if not grouped:
                raise ValidationError("grouping produced no high-level properties")
        except Exception as e:  # noqa: BLE001 — any LLM/transport/validation error degrades
            if RERAISE_REPORT_FAILURES:
                raise
            fallback_reason = (
                f"validation rejected the grouping: {e}" if isinstance(e, ValidationError)
                else f"grouping failed: {e}"
            )
            _log.warning("report: %s; applying fallback grouping", fallback_reason)
            groups = build_groups(
                build_fallback_grouping(properties).groups, props_by_key, rules_by_ref
            )
            coverage = validate(
                properties=properties, rules=rules, groups=groups, skipped=skipped,
                gave_up=gave_up, curtailed=curtailed, dropped_orphan_rules=dropped,
                deprioritized_count=len(deprioritized or []),
            )
            coverage.warnings = ["FALLBACK GROUPING APPLIED"] + coverage.warnings

    # Curtailed results are deliberately absent: a run link on a partial encoding proves nothing
    # about it, so it lives only in the component's appendix record.
    prover_links = {
        c.name: c.formalized.run_link
        for c in components
        if not isinstance(c.formalized, (Abandoned, Curtailed)) and c.formalized.run_link
    }
    # Violated rules -> findings. Its own guard: findings synthesis must never fail the report
    # (the whole phase is also best-effort in the caller, but this keeps a working report even when
    # only findings break).
    synthesized = SynthesizedFindings()
    if findings_llm is not None:
        try:
            synthesized = await build_findings(
                contract_name=contract_name, rules=rules, properties=properties, groups=groups,
                fetch_evidence=fetch_evidence, llm=findings_llm,
            )
        except Exception as e:  # noqa: BLE001
            if RERAISE_REPORT_FAILURES:
                raise
            _log.warning("report: findings synthesis failed (%s); continuing without findings", e)
            synthesized = SynthesizedFindings(
                unwritten=[r.name for r in rules if r.outcome == Outcome.BAD]
            )

    report = AutoProverReport(
        backend=backend,
        run_mode=run_mode,
        prioritization=prioritization,
        deprioritized=deprioritized or [],
        hoisted=hoisted or [],
        run_scoped=run_scoped or [],
        active_plugins=active_plugins or [],
        contract_name=contract_name,
        run_timestamp_utc=datetime.now(timezone.utc).isoformat(),
        prover_links=prover_links,
        properties=properties,
        rules=rules,
        groups=groups,
        grouping_fallback_reason=fallback_reason,
        skipped=skipped,
        gave_up_components=gave_up,
        curtailed_components=curtailed,
        source_edits=source_edits or [],
        build_environment=build_environment,
        unit_deliverables=unit_deliverables or {},
        lean_runs=lean_runs or [],
        verification_artifacts=verification_artifacts or [],
        coverage=coverage,
        findings=synthesized.findings,
        findings_unwritten=synthesized.unwritten,
    )
    return report
