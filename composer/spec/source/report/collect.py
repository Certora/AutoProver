"""Collect the report's inputs from in-memory pipeline results + per-unit verdicts.

For each component the report phase hands us the inferred
properties, the generation result (a `ReportableResult`: its skip list + property->unit mapping;
a `Curtailed` wrapper when the budget cut the generation short; `Abandoned` if the component gave up
or crashed), and a per-component run link. We split the properties into the ones a rule formalizes
(`FormalizedProperty`) and the formalization gaps (`SkippedClaim` / `GaveUpComponent`), route
budget-curtailed components into `CurtailedComponent` appendix records (their encodings and
verdicts are unreliable, so they are neither verdict-fetched nor grouped), and fetch per-unit
`Outcome`s via a backend-supplied `VerdictFetcher`. No on-disk dumps are read — the data is
already in memory.
"""
import asyncio
import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from composer.authoring.state import SkippedProperty
from composer.spec.types import Curtailed, PropertyFormulation
from composer.spec.source.report.schema import (
    ComponentName, CurtailedComponent, CurtailedSkip, DraftedProperty, FormalizedProperty,
    GaveUpComponent, Lemma, Outcome, PropertyTitle, RuleKind, RuleName, RuleRef, RuleVerdict,
    SkippedClaim, StandIn,
)

_log = logging.getLogger(__name__)


@dataclass(frozen=True)
class RuleNote:
    """What a rule's author declared about it."""
    #: See `RuleVerdict.family`.
    family: str | None = None
    #: What the rule checks when it does not call the program function it is about.
    indirect: StandIn | Lemma | None = None

    @property
    def stand_in(self) -> StandIn | None:
        return self.indirect if isinstance(self.indirect, StandIn) else None

    @property
    def lemma(self) -> Lemma | None:
        return self.indirect if isinstance(self.indirect, Lemma) else None


class ReportableResult(Protocol):
    """The backend-agnostic view the report needs of a successful generation result. Both
    `GeneratedCVL` and `GeneratedFoundryTest` satisfy it: ``skipped`` are the properties the author
    declined, and ``property_checks()`` is the property->checks adapter (CVL rules /
    foundry tests — the underlying field names differ, hence the method rather than structural
    matching)."""
    skipped: list[SkippedProperty]

    def property_checks(self) -> list[tuple[PropertyTitle, list[RuleName]]]: ...

    def unestablished_parts(self) -> dict[PropertyTitle, str]:
        """The part of each property that its mapped checks do not establish, as the author stated
        it. A property absent here is claimed in full."""
        ...

    def rule_notes(self) -> dict[RuleName, RuleNote]:
        """What the author declared about each check, whether or not a run reported a verdict for
        it. A check absent here was given no note."""
        ...

    @property
    def output_link(self) -> str | None:
        """The verification-run link for this result (prover job URL / local dir), or ``None`` for
        backends with no run service (foundry). Drives the report's ``run_link``."""
        ...


class Formalized[R: ReportableResult](Protocol):
    """The report's view of a generation result persisted to disk: the result, the project-relative
    path it was written to, the basename of the file its units live in (``autospec_<slug>.spec``
    / a ``.t.sol``) — the unit-identity fallback when a verdict carries no
    source location — and the verification-run link (``None`` for backends with no run service)."""
    @property
    def result(self) -> R: ...
    @property
    def deliverable(self) -> Path: ...
    @property
    def unit_file(self) -> str: ...
    @property
    def run_link(self) -> str | None: ...


@dataclass(frozen=True)
class Abandoned:
    """The component produced nothing: no units formalized, no file written, no run.

    A variant rather than a ``None``, so the account of *why* has somewhere to live. It used to be
    ``None`` and the reason was discarded at the boundary."""
    reason: str


@dataclass(frozen=True)
class ReportComponentInput[R: ReportableResult]:
    """One unit to collect. ``formalized`` carries the
    generation result and its unit file / run link; a `Curtailed` wrapper when the budget cut the
    generation short (its ``partial`` is the quarantined encoding, or ``None`` if nothing was
    published); or `Abandoned` when the component gave up or crashed."""
    name: ComponentName
    props: list[PropertyFormulation]
    formalized: "Formalized[R] | Curtailed[Formalized[R]] | Abandoned"


@dataclass(frozen=True)
class Verdict:
    """One unit's rolled-up outcome within a single run, as produced by a `VerdictFetcher`."""
    outcome: Outcome
    line: int | None = None
    duration_seconds: float | None = None
    unit_file: str | None = None
    #: Human-readable explanation of a non-GOOD outcome (a counterexample / assertion message for
    #: a BAD, error text for an ERROR). Provenance/diagnostics only; ``None`` when the backend
    #: gives no detail (the prover/foundry fetchers don't).
    message: str | None = None
    #: The run link this verdict came from — with striping a unit's verdicts are spread across
    #: several runs, so the winning outcome's own link is kept (see `merge`). ``None`` when the
    #: fetcher tracks no per-run link (foundry); the caller falls back to the component run link.
    link: str | None = None
    #: See `RuleVerdict`. ``None`` when the backend does not say.
    kind: RuleKind | None = None

    def merge(self, other: "Verdict | None") -> "Verdict":
        """Combine two results for one unit within a run: higher-priority outcome wins,
        line/duration/unit_file/message/link kept from whichever side has them (link from the winner)."""
        if other is None:
            return self
        hi, lo = (
            (self, other)
            if _OUTCOME_PRIORITY.get(self.outcome, 0) >= _OUTCOME_PRIORITY.get(other.outcome, 0)
            else (other, self)
        )
        return Verdict(
            hi.outcome,
            hi.line if hi.line is not None else lo.line,
            hi.duration_seconds if hi.duration_seconds is not None else lo.duration_seconds,
            hi.unit_file or lo.unit_file,
            hi.message or lo.message,
            hi.link or lo.link,
            kind=hi.kind or lo.kind,
        )


# Rollup priority when a unit has several results within a run: the most terminal outcome wins.
_OUTCOME_PRIORITY: dict[Outcome, int] = {
    Outcome.BAD: 6, Outcome.ERROR: 5, Outcome.SANITY_FAILED: 4, Outcome.TIMEOUT: 3,
    Outcome.UNKNOWN: 2, Outcome.GOOD: 1,
}

class VerdictFetcher[R: ReportableResult](Protocol):
    """Backend hook: given one delivered result, return its units' verdicts keyed by unit name. The
    prover impl calls ProverOutputUtility off-thread; the foundry impl reads the result's
    ran/expected tests. Only invoked for genuinely formalized inputs — gave-up and curtailed
    components have no verdicts to fetch."""
    async def __call__(self, formalized: Formalized[R], /) -> dict[RuleName, Verdict]:
        ...


def _curtailed_component[R: ReportableResult](
    name: ComponentName,
    props: list[PropertyFormulation],
    c: Curtailed["Formalized[R]"],
) -> CurtailedComponent:
    """Partition a curtailed component's inferred properties by what its partial result (if any)
    says happened to them: claimed-encoded (``drafted``, unverified), explicitly ``skipped``, or
    ``unattempted``. With no published partial, everything is unattempted."""
    if c.partial is None:
        return CurtailedComponent(
            component=name, detail=c.detail, unattempted=list(props),
        )
    res = c.partial.result
    skip_reasons = {s.property_title: s.reason for s in res.skipped}
    mapping = dict(res.property_checks())
    drafted: list[DraftedProperty] = []
    skipped: list[CurtailedSkip] = []
    unattempted: list[PropertyFormulation] = []
    for p in props:
        if p.title in skip_reasons:
            skipped.append(CurtailedSkip(reason=skip_reasons[p.title], **p.model_dump()))
        elif p.title in mapping:
            drafted.append(DraftedProperty(
                units=[u for u in mapping[p.title] if u.strip()], **p.model_dump(),
            ))
        else:
            unattempted.append(p)
    return CurtailedComponent(
        component=name,
        artifact=str(c.partial.deliverable),
        run_link=c.partial.run_link,
        detail=c.detail,
        drafted=drafted,
        skipped=skipped,
        unattempted=unattempted,
    )

@dataclass(frozen=True)
class RuleEvidence:
    """One failing instance of a violated rule: the backend's root-cause explanation and a concrete
    counterexample, either of which may be absent. A parametric rule (``rule r(method f)``) fails once
    per binding, so a rule's evidence is a list of these; ``label`` names the instance ("" when the
    rule is not parametric)."""
    label: str = ""
    analysis: str | None = None
    counterexample: str | None = None


@dataclass(frozen=True)
class UntracedEvidence:
    """One failing instance the backend reported without a counterexample, in the backend's words."""
    prover_report: str
    label: str = ""


type ViolationEvidence = RuleEvidence | UntracedEvidence


class EvidenceFetcher(Protocol):
    """Backend hook: every captured failing instance of the violated rule ``rule_name`` in
    ``spec_file`` (its `RuleRef`), or ``[]`` when the backend has none for it. Prover reads the
    run-scoped capture."""
    async def __call__(self, spec_file: str, rule_name: RuleName, /) -> list[ViolationEvidence]:
        ...


async def collect[R: ReportableResult](
    inputs: list[ReportComponentInput[R]],
    *,
    fetch_verdicts: VerdictFetcher[R],
    keep_orphans: bool = False,
) -> tuple[
    list[FormalizedProperty], list[RuleVerdict], list[SkippedClaim], list[GaveUpComponent],
    list[CurtailedComponent], int,
]:
    """Assemble the report inputs.

    Returns ``(formalized_properties, rules, skipped, gave_up_components, curtailed_components,
    dropped_orphan_count)``. Rules are identified by ``(unit_file, name)``: a name is only unique
    within a spec, so two components that independently author a rule of the same name stay
    distinct, while one definition seen through several runs collapses to one entry. Orphan units — reported by the backend but referenced by no property —
    are dropped and counted, unless ``keep_orphans`` is set: a run that checks rules it did not
    write (the project's own specs) keeps them in ``rules`` with no property pointing at them, and
    the count is 0. Verdicts are fetched concurrently via the backend `fetch_verdicts`
    hook, for delivered inputs only: a curtailed component's verification state is unreliable by
    construction, so nothing is fetched for it.
    """
    async def _verdicts(inp: ReportComponentInput[R]) -> dict[RuleName, Verdict]:
        if isinstance(inp.formalized, (Abandoned, Curtailed)):
            return {}
        return await fetch_verdicts(inp.formalized)

    verdict_maps = await asyncio.gather(*[_verdicts(inp) for inp in inputs])

    properties: list[FormalizedProperty] = []
    skipped: list[SkippedClaim] = []
    gave_up: list[GaveUpComponent] = []
    curtailed: list[CurtailedComponent] = []
    rules_by_key: dict[RuleRef, RuleVerdict] = {}
    referenced: set[RuleRef] = set()
    notes: dict[RuleRef, RuleNote] = {}

    for inp, verdicts in zip(inputs, verdict_maps):
        if isinstance(inp.formalized, Abandoned):
            # Gave up or crashed: the whole component is a formalization gap.
            gave_up.append(
                GaveUpComponent(
                    component=inp.name, properties=inp.props, reason=inp.formalized.reason or None
                )
            )
            continue
        if isinstance(inp.formalized, Curtailed):
            curtailed.append(_curtailed_component(inp.name, inp.props, inp.formalized))
            continue
        res = inp.formalized.result
        unit_file = inp.formalized.unit_file
        run_link = inp.formalized.run_link
        skip_reasons = {s.property_title: s.reason for s in res.skipped}
        mapping = dict(res.property_checks())
        unestablished = res.unestablished_parts()

        def _ref(unit_name: RuleName) -> RuleRef:
            v = verdicts.get(unit_name)
            return ((v.unit_file if v and v.unit_file else unit_file), unit_name)

        for unit_name, note in res.rule_notes().items():
            notes.setdefault(_ref(unit_name), note)

        for prop in inp.props:
            if prop.title in skip_reasons:
                skipped.append(SkippedClaim(
                    component=inp.name, reason=skip_reasons[prop.title], **prop.model_dump()
                ))
            elif prop.title in mapping:
                refs = [_ref(un) for un in mapping[prop.title] if un.strip()]
                referenced.update(refs)
                properties.append(FormalizedProperty(
                    component=inp.name, rule_refs=refs, unestablished=unestablished.get(prop.title),
                    **prop.model_dump(),
                ))
            else:
                # The completion validator guarantees skipped-or-mapped; a residue means the
                # property/skip/mapping disagree. Drop rather than invent a record.
                _log.warning(
                    "report: property %r in %s is neither skipped nor mapped; dropping",
                    prop.title, inp.name,
                )

        # Register every unit the backend reported (first run naming a (unit_file, name) wins).
        for unit_name, v in verdicts.items():
            key = (v.unit_file or unit_file, unit_name)
            if key not in rules_by_key:
                note = notes.get(key, RuleNote())
                rules_by_key[key] = RuleVerdict(
                    name=unit_name, spec_file=key[0], outcome=v.outcome, line=v.line,
                    duration_seconds=v.duration_seconds, prover_link=v.link or run_link, message=v.message,
                    family=note.family, stand_in=note.stand_in, lemma=note.lemma, kind=v.kind,
                )

    # A referenced unit with no verdict still needs an (UNKNOWN) entry to render.
    for ref in referenced:
        if ref not in rules_by_key:
            note = notes.get(ref, RuleNote())
            rules_by_key[ref] = RuleVerdict(
                name=ref[1], spec_file=ref[0], family=note.family, stand_in=note.stand_in,
                lemma=note.lemma,
            )

    rules = sorted(
        (rv for key, rv in rules_by_key.items() if keep_orphans or key in referenced),
        key=lambda r: r.ref,
    )
    dropped_orphans = 0 if keep_orphans else sum(1 for key in rules_by_key if key not in referenced)
    return properties, rules, skipped, gave_up, curtailed, dropped_orphans
