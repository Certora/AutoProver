"""Datatypes for the autoprove report.

`AutoProverReport` is the top-level document written to ``certora/ap_report/report.json``.
The report is **property-keyed**: a high-level `PropertyGroup` (a "P-NN" heading) groups the
inferred `FormalizedProperty`s it covers, and a `RuleVerdict` may surface under several groups
(rules repeat; properties partition). Rule verdicts speak a backend-agnostic `Outcome` vocabulary
(GOOD/BAD/…); each backend's analysis status maps into it, and the human-facing label for an
outcome ("Verified" vs "Successful test") is a render-time concern, not stored here.

The report is a **per-run snapshot** — no guarantee that property/group slugs stay stable across
runs. Bump `schema_version` on a breaking change. A minor bump (3.1 -> 3.2) adds optional fields
only, so a reader of the new version still loads every older report.
"""
from enum import Enum, StrEnum
from typing import Literal

from pydantic import BaseModel, Field

from composer.spec.blocker import Blocker
from composer.spec.types import (
    ComponentName, PropertyFormulation, PropertyKey, PropertyTitle, PropertyType, RuleName,
)

type RuleRef = tuple[str, RuleName]
"""A rule's identity: ``(spec_file, name)``. A name is only unique within a spec, so the defining
spec file disambiguates a rule re-stated under the same name in another spec — two components that
each author a supporting invariant of the same name stay distinct — while collapsing a single
definition seen through several runs."""

class Outcome(str, Enum):
    """Backend-agnostic per-unit (rule / test) result. Each backend's native analysis status maps
    into this small vocabulary; the human-facing label ("Verified" for a prover rule, "Successful
    test" for a forge run) is supplied at render time, so the data model stays backend-neutral.

      - GOOD    — the backend's success status (prover: VERIFIED; foundry: a passing test). For
        a prover rule, `RuleVerdict.kind` says whether that shows the property on every execution
        or only that one execution exists
      - BAD     — the property is violated (prover: VIOLATED; foundry: an expected-failure test)
      - ERROR   — the run errored out without a verdict
      - TIMEOUT — the run timed out without a verdict
      - UNKNOWN — no conclusive result
      - SANITY_FAILED — the rule holds only vacuously (prover): its requirements rule out every
        execution, so the proof shows nothing

    A finalized report never carries RUNNING/PENDING — those fold into UNKNOWN at collection.
    """
    GOOD = "GOOD"
    BAD = "BAD"
    ERROR = "ERROR"
    TIMEOUT = "TIMEOUT"
    UNKNOWN = "UNKNOWN"
    SANITY_FAILED = "SANITY_FAILED"

    @classmethod
    def parse(cls, raw: str) -> "Outcome | None":
        """``raw`` as an outcome, or ``None`` when it names none.

        For values arriving from outside this repo — a backend wheel's JSON, a ``report.json`` read
        cold — where an unrecognized label is version skew rather than a bug, and the caller decides
        what to do about it (record UNKNOWN, drop a glyph). For a value we produced ourselves,
        ``Outcome(raw)`` and its ValueError remain the right thing."""
        try:
            return cls(raw)
        except ValueError:
            return None


class GroupStatus(str, Enum):
    """Aggregated outcome for a `PropertyGroup`, rolled up from the `Outcome` of the rules its
    member properties are formalized by (see :func:`grouping.aggregate_status`):

      - GOOD    — every contributing rule is GOOD
      - BAD     — any contributing rule is BAD
      - PARTIAL — some GOOD, some not-yet-GOOD (but none BAD); or every rule GOOD while a member
        property names a part its rules do not establish, rests on a rule that drives a stand-in
        rather than the program, or rests on a satisfy rule
      - UNKNOWN — none GOOD, none BAD (all ERROR/TIMEOUT/UNKNOWN)
    """
    GOOD = "GOOD"
    BAD = "BAD"
    PARTIAL = "PARTIAL"
    UNKNOWN = "UNKNOWN"


class StandIn(BaseModel):
    """Harness code a rule drives in place of a program function. Nothing checks that the two
    agree."""
    function: str = Field(description="The program function the stand-in replaces.")
    reason: str = Field(description="Why the rule could not drive the program function itself.")


class RuleKind(StrEnum):
    """What a rule's GOOD outcome shows.

      - ASSERT  — the property holds on every execution.
      - SATISFY — some execution reaches what the rule asks for: a witness, not a proof.
      - ASSERT_AND_SATISFY — a CVL rule with both: its assertions hold on every execution, and
        each ``satisfy`` has a witness.
    """
    ASSERT = "assert"
    SATISFY = "satisfy"
    ASSERT_AND_SATISFY = "assert_and_satisfy"


class RuleVerdict(BaseModel):
    """One CVL rule/invariant (or foundry test) and its outcome — the verdict table the report
    references by `RuleRef`. Stored once even when properties across several groups are formalized
    by it, so a shared rule carries a single consistent outcome/link. ``outcome``/``line``/
    ``duration_seconds`` come from the backend's per-unit result."""
    name: RuleName
    spec_file: str = Field(
        description="Basename of the spec defining this rule; with `name` it is the rule's identity.",
    )
    outcome: Outcome = Outcome.UNKNOWN
    line: int | None = None
    duration_seconds: float | None = None
    prover_link: str | None = None
    message: str | None = Field(
        default=None,
        description="Human-readable explanation of a non-GOOD outcome (e.g. the fuzzer's "
        "counterexample / failed-assertion message). Diagnostics only; may be absent.",
    )

    family: str | None = Field(
        default=None,
        description="The declaration (a macro, or a parametric rule) that generated this rule "
        "along with others in the same spec, as the rule's author named it. Rules sharing a "
        "spec_file and family are one check written once per instance. None for a rule declared "
        "on its own, and when the author did not say.",
    )
    stand_in: StandIn | None = Field(
        default=None,
        description="Set when the rule drives harness code standing in for a program function, "
        "so its outcome is about the stand-in, not the program.",
    )
    kind: RuleKind | None = Field(
        default=None,
        description="Whether the rule's checks assert or satisfy, as the Prover reported it. None "
        "when the Prover did not say: a Prover too old to report it, or a rule that ended in an "
        "error.",
    )

    @property
    def ref(self) -> RuleRef:
        """This rule's identity ``(spec_file, name)`` — the key properties reference it by."""
        return (self.spec_file, self.name)


type CoverageStatus = Literal["covered", "partial", "uncovered"]

type FaithfulnessStatus = Literal["exact", "partial", "wrong"]
type JudgedPropertyStatus = Literal["verified", "violated", "partial", "not_proven"]


class PropertyFaithfulness(BaseModel):
    """A judgement of whether the rules mapped to a property SEMANTICALLY encode its claim,
    independent of how much they cover. Coverage asks whether the mapped set exercises the whole
    property; faithfulness asks whether each rule's CVL actually asserts what the property says —
    the exact quantity, the revert/no-revert direction, non-vacuously. A rule can be faithful but
    cover little, or cover everything yet assert the wrong thing. Written by the evaluate run when
    faithfulness judging is enabled; absent otherwise."""
    status: FaithfulnessStatus = Field(
        description="exact = the mapped rules jointly assert exactly the claim; partial = they "
        "assert only part of it, or a part is asserted incorrectly with no other rule covering "
        "it; wrong = they do not assert the claim at all.")
    note: str = Field(description="One to three sentences: what the rules faithfully encode and "
                      "where they diverge from the claim.")
    vacuity_risk: bool = Field(
        default=False,
        description="True when a mapped rule may pass vacuously (its assertion is unreachable or "
        "trivially true), so a verified verdict would not actually establish the claim.")
    property_status: JudgedPropertyStatus | None = Field(
        default=None,
        description="The property's status, decided from the rules' text and their results: "
        "verified, violated, partial or not_proven.")
    status_note: str | None = Field(
        default=None,
        description="Why the property is partial (the part left out) or not_proven (why the "
        "results do not prove it), in the code's terms; null for verified and violated.")


class PropertyCoverage(BaseModel):
    """A judgement of how well the rules a property maps to establish it. Written by a run that
    checks specs it did not author (``run_mode="evaluate"``); absent otherwise."""
    status: CoverageStatus
    reason: str = Field(description="Why the rules establish the property fully, partly, or not at all.")
    added_by_evaluator: bool = Field(
        default=False,
        description="True when the property was added during evaluation rather than inferred "
        "with the rest of the property list.",
    )
    faithfulness: PropertyFaithfulness | None = Field(
        default=None,
        description="The semantic-faithfulness judgement of the mapped rules, when faithfulness "
        "judging ran. A `wrong`/`partial` faithfulness lowers the coverage `status`.",
    )


type SceneConcern = Literal[
    "sound", "over_approximation", "under_approximation", "vacuity_risk",
    "unresolved_or_havoc", "wrong_resolution", "unverified_model",
]
type SceneEffect = Literal[
    "false_proof", "false_witness", "false_violation", "vacuity", "timeout_or_cost", "none",
]


class SceneFinding(BaseModel):
    """One scene-modelling decision (a summary, link, dispatch choice, or ghost) and its
    soundness consequence. The scene is everything that stands in for code outside the verified
    contracts; an unsound choice can let a rule reach a verdict it does not deserve."""
    target: str = Field(description="The specific summary / link / dispatch / ghost at issue, named concretely.")
    concern: SceneConcern = Field(description=(
        "sound = meaning-preserving or a safe over-approx for the sorts that use it; "
        "over_approximation = adds behaviour; under_approximation = removes reachable behaviour; "
        "vacuity_risk = assumes away a rule's premise; unresolved_or_havoc = a depended-on call is "
        "havocked, a risk when that call is expected to have a real effect on the rule's correctness; "
        "wrong_resolution = linked/dispatched to the wrong implementation; unverified_model = a "
        "model of an external contract whose real code is not available, so the model cannot be "
        "checked against it; the note lists the model's assumptions as justified by the author "
        "(in a comment or a require reason; not verified) or not justified."))
    effect: SceneEffect = Field(description=(
        "false_proof = an assert rule could be VERIFIED that should not be; false_witness = a "
        "satisfy rule could be SATISFIED by a witness the real code cannot reach; "
        "false_violation = a spurious counterexample; vacuity = a rule passes proving nothing; "
        "timeout_or_cost = a tractability risk only; none = no soundness consequence."))
    properties_at_risk: list[str] = Field(
        default_factory=list,
        description="Titles of the properties this choice endangers, given their sort.")
    note: str = Field(description="What the scene construct actually does and why it has this effect.")


class SceneAssessment(BaseModel):
    """The soundness of the scene the specs were verified against. Written by the evaluate run
    when scene judging is enabled; absent otherwise."""
    overall: Literal["sound", "minor_concerns", "unsound"] = Field(
        default="sound",
        description="unsound if any finding is false_proof or false_witness; else sound.")
    summary: str = Field(default="", description="A short plain-English verdict on the scene.")
    findings: list[SceneFinding] = Field(default_factory=list)
    false_proof_findings: int = Field(
        default=0, description="How many findings have effect false_proof or false_witness.")
    at_risk_properties: list[str] = Field(
        default_factory=list,
        description="Titles of the properties endangered by a false_proof or false_witness finding.")
    tractability: list["TractabilityFinding"] = Field(
        default_factory=list,
        description="Predicted prover-friendliness of the scene's constructs, with proposed "
        "improvements. A relative, structural read, independent of soundness — useful even when "
        "the Prover already ran, except where every run was already fast.")
    tractability_note: str = Field(
        default="", description="Overall prover-friendliness of the scene and its main bottleneck.")


type CostRisk = Literal["cheap", "moderate", "expensive"]


class TractabilityFinding(BaseModel):
    """One scene construct and its predicted SMT cost, independent of soundness (a sound scene can
    be expensive and an unsound one cheap). `suggestion` proposes a scene/settings change that
    would make it cheaper without changing the verdicts — the structural half of improving a slow
    run; actually applying and re-running is not done here."""
    target: str = Field(description="The scene construct, named concretely (a summary, ghost, dispatch set, math).")
    cost_risk: CostRisk = Field(description=(
        "cheap = little added solver work (NONDET, PER_CALLEE_CONSTANT / CONSTANT, a simple "
        "symbolic constant, an uninterpreted ghost, an envfree view summary); moderate = keyed "
        "ghost state with simple reads, a small bounded dispatch set, light linear arithmetic; "
        "expensive = HAVOC of large/complex state, un-summarized nonlinear math (mulDiv, division, "
        "exponentiation), precise bitwise or hashing/keccak models, unbounded loops / deep "
        "recursion, large dispatch sets, heavy quantified ghost axioms."))
    note: str = Field(description="Why the construct has this cost.")
    suggestion: str = Field(
        default="", description="A concrete scene/settings change to make it cheaper WITHOUT "
        "changing the rules' verdicts. Empty when the construct is already cheap.")


type MutantClass = Literal["scene_assumption", "border_callsite", "syntactic"]
# killed = a rule mapped to the property that was VERIFIED on the original flipped to VIOLATED on the
# mutant; survived = all such rules still VERIFIED (a spec blind spot); no_signal = the property has
# no mapped rule, or one of its rules was not VERIFIED on the original, so the mutant is untestable;
# inconclusive = a rule errored/timed out on the mutant.
type MutantStatus = Literal["not_run", "killed", "survived", "no_signal", "inconclusive"]


class Mutant(BaseModel):
    """A minimal, source-level bug injected into the MAIN contract to violate one property, with
    the author's scenario and the judge's stamp. The runner later applies it and records whether
    the property's rules caught it."""
    target_property: str = Field(description="Title of the property the mutant is meant to violate.")
    mutant_class: MutantClass = Field(description=(
        "scene_assumption = alters a value/behaviour a verifier might unsoundly treat as fixed; "
        "border_callsite = changes how the main contract handles a value crossing an external "
        "boundary; syntactic = a trivial operator/constant tweak."))
    old_str: str = Field(description="The exact snippet replaced in the main contract.")
    new_str: str = Field(description="The replacement that introduces the bug.")
    scenario: str = Field(description="The concrete, reachable execution under which the mutated "
                          "contract violates the property while the original satisfies it.")
    rationale: str = Field(description="One line: what assumption/behaviour this breaks.")
    accepted: bool = Field(default=False, description="Whether the judge accepted the mutant.")
    is_scene_assumption: bool = Field(
        default=False, description="The judge's read that this targets an unsound scene assumption.")
    review_reason: str = Field(default="", description="The judge's reason (esp. for a rejection).")
    #: --- filled by the runner (Tool 2) ---
    status: MutantStatus = Field(default="not_run", description="The kill-test outcome.")
    killed_by: list[str] = Field(
        default_factory=list,
        description="Rules mapped to the property that flipped to VIOLATED on the mutant.")
    run_note: str = Field(default="", description="Why inconclusive/no_signal, when so.")
    prover_links: list[str] = Field(
        default_factory=list,
        description="One link per Prover job that ran the mutant. Empty when it was not run.")


class MutationReport(BaseModel):
    """Mutation testing of the specs: one or more source-level bugs per property, and whether the
    property's rules catch them. A SURVIVED mutant is a spec blind spot; the score is the rules'
    empirical catch-rate over the mutants that could be tested."""
    author_model: str = ""
    judge_model: str = ""
    n_properties: int = 0
    mutants: list[Mutant] = Field(default_factory=list)
    covered: int = Field(default=0, description="Properties with at least one accepted mutant.")
    #: --- filled by the runner (Tool 2) ---
    killed: int = 0
    survived: int = 0
    no_signal: int = 0
    inconclusive: int = 0
    mutation_score: float | None = Field(
        default=None, description="killed / (killed + survived); None when nothing was testable.")


class FormalizedProperty(PropertyFormulation):
    """An inferred property (title, methods, sort, description) that at least one CVL rule
    formalizes, tagged with its owning component. ``rule_refs`` are the property→rule edges; the
    render layer labels each edge with this property's ``description``. Distinct from a
    `PropertyGroup`, which is the audit-level grouping of several such properties."""
    component: ComponentName = Field(description="The AIComposer component that owns this property.")
    rule_refs: list[RuleRef] = Field(
        default_factory=list,
        description="Identities of the rules that (jointly) formalize this property.",
    )
    unestablished: str | None = Field(
        default=None,
        description="The part of the property its rules do not establish, as the author stated "
        "it. None when the author claimed the whole property, and on reports written before "
        "schema 4.3.",
    )
    unestablished_blocker: Blocker | None = Field(
        default=None,
        description="The Prover limitation that kept the unestablished part from being "
        "established. None when nothing is unestablished, when the cause is not a limitation of "
        "the Prover, for a backend that does not record it, and on reports written before schema "
        "4.12.",
    )
    coverage: PropertyCoverage | None = None
    rank: int | None = Field(
        default=None,
        description="1-based importance rank across the run's properties (1 = most important). "
        "None when the run did not rank its properties.",
    )

    @property
    def key(self) -> PropertyKey:
        """This property's identity ``(component, title)`` — how groups reference it."""
        return (self.component, self.title)


class SkippedClaim(PropertyFormulation):
    """A formalization gap: an inferred property the author deliberately declined to formalize, with
    the recorded reason. The component's generation otherwise succeeded."""
    component: ComponentName
    reason: str = Field(description="Why the author skipped formalizing this property.")
    blocker: Blocker | None = Field(
        default=None,
        description="The Prover limitation behind the skip. None when the cause is not one, for a "
        "backend that does not record it, and on reports written before schema 4.12.",
    )


class GaveUpComponent(BaseModel):
    """A formalization gap at component granularity: the component's generation gave up (or
    crashed), so none of its inferred properties were formalized. No per-property reason.

    ``reason`` is the author's own account, or the exception text when the component crashed. It was
    dropped until a CVLR run gave up twice on one prover limitation and diagnosed it precisely,
    naming the tuning directive that would have unblocked it — an analysis that reached the
    transcript and nothing else. Whatever stopped a component is usually the most actionable thing
    a report carries."""
    component: ComponentName
    properties: list[PropertyFormulation]
    reason: str | None = None


class DraftedProperty(PropertyFormulation):
    """A curtailed component's property the author claims to have encoded, with the units it
    named at publish. Unverified: the publish gates were lifted, so the claim was never checked
    against a judge or a verification run."""
    units: list[RuleName] = Field(
        default_factory=list,
        description="The rule/test names the author declared for this property — an unchecked claim.",
    )


class CurtailedSkip(PropertyFormulation):
    """A curtailed component's property the author explicitly skipped (typically citing the
    budget) before publishing what remained."""
    reason: str


class CurtailedComponent(BaseModel):
    """A component whose formalization the run budget cut short. Whatever it published was
    accepted with the validation gates lifted, so neither the encoding nor any verification
    result is reliable: the component contributes nothing to ``properties``/``rules``/``groups``
    and is reported in the budget appendix instead. Its inferred properties are partitioned by
    disposition: ``drafted`` (claimed encoded, unverified), ``skipped`` (explicitly declined,
    with reason), ``unattempted`` (never reached)."""
    component: ComponentName
    #: Project-relative path of the quarantined partial encoding; None when the run was cut off
    #: before anything was published.
    artifact: str | None = None
    #: Last verification-run link the partial result carried, if any (context only — its
    #: outcome predates the final encoding and proves nothing about it).
    run_link: str | None = None
    #: Optional account of the termination (hard-stop message / the author's own words).
    detail: str | None = None
    drafted: list[DraftedProperty] = Field(default_factory=list)
    skipped: list[CurtailedSkip] = Field(default_factory=list)
    unattempted: list[PropertyFormulation] = Field(default_factory=list)
    #: The edits to the program the partial was drafted against, and the patch that rebuilds it.
    #: Kept here rather than in the report's ``source_edits``, whose entries say the component's
    #: outcomes are claims about the edited code; a partial makes no claims. ``None`` when the
    #: partial edited nothing, and on reports written before schema 3.7.
    source_edits: "SourceEditRecord | None" = None


class PropertyGroup(BaseModel):
    """An audit-level "P-NN" heading: a synthesized claim over a set of `FormalizedProperty`s (its
    ``members``, by identity). Members partition — each property belongs to exactly one group —
    while a rule may surface under several groups via those members' ``rule_refs``. Identified by
    its kebab-case ``slug``."""
    slug: str = Field(..., min_length=1, max_length=64)
    title: str
    description: str
    status: GroupStatus
    members: list[PropertyKey]


class CoverageReport(BaseModel):
    """Validation outcomes after grouping (see :func:`coverage.validate`)."""
    total_properties: int
    #: Properties this run inferred and then chose not to pursue — non-zero only in a
    #: prioritized run, where formalization is deliberately narrowed to one focus. Read it
    #: alongside ``total_properties``, which counts only what reached the groupings.
    deprioritized_count: int = 0
    total_rules: int
    #: ``total_rules`` with each rule family (see `RuleVerdict.family`) counted once. ``None`` on
    #: reports written before schema 4.10.
    rule_declarations: int | None = None
    total_groups: int
    properties_per_group_min: int
    properties_per_group_max: int
    property_coverage_complete: bool
    """Every property that reached formalization landed in a group, and no component gave up or
    was cut short by the budget. Reports render it as "Coverage complete". It says nothing about
    whether every property the run *inferred* was pursued — a prioritized run drops most of
    them before this point, and reports that in ``deprioritized_count``."""
    properties_in_no_group: list[PropertyKey] = Field(default_factory=list)
    #: rules whose properties span >1 group — expected (rules repeat), reported as a stat not an error
    rules_spanning_multiple_groups: list[RuleName] = Field(default_factory=list)
    skipped_count: int = 0
    gave_up_component_count: int = 0
    curtailed_component_count: int = 0
    dropped_orphan_rules: int = 0
    warnings: list[str] = Field(default_factory=list)


class AppliedEditRecord(BaseModel):
    """Provenance of one applied source edit, as the editor reported it. Duplicates the
    workflow-internal ``AppliedEdit`` shape on purpose: report.json is a persisted contract and
    must not alias a model that is free to refactor."""
    edit_id: str
    executive_summary: str
    why_sound: str


class SourceEditRecord(BaseModel):
    """The source modifications one component's verification ran against: the editor's per-edit
    account in application order, plus the cumulative unified diff from the on-disk baseline to the
    proved source. Its presence means the component's outcomes are claims about the modified code,
    not the code as shipped."""
    component: ComponentName
    applied_edits: list[AppliedEditRecord]
    cumulative_diff: str
    #: Project-relative path of a patch that applies this component's proved tree — the harness and
    #: these edits — to the project as shipped: its ``unit_deliverables`` patch. Set when the harness
    #: lives inside the program, where ``cumulative_diff`` is the program edits alone and applies to
    #: the tree the run left behind. ``None`` for every other backend, and on reports written before
    #: schema 3.6.
    patch_path: str | None = None


class UnitDeliverable(BaseModel):
    """What rebuilds one component's tree, for a backend whose harness lives inside the program.
    Paths are relative to the project root."""
    #: A unified diff that applies the component's harness, the wiring it needs, and the
    #: component's edits to the program, to the project as shipped. Applied on its own: every
    #: component's patch applies to that same clean project. The files it adds are also copied
    #: beside it, under ``files/``.
    patch: str
    #: A prover conf that checks the component's rules again once ``patch`` is applied. ``None``
    #: for a curtailed component, whose draft was never validated, and for a result cached before
    #: its settings were recorded.
    conf: str | None = None


type Fidelity = Literal["faithful", "narrower", "unfaithful"]
"""How a Lean statement compares with the claim it was written for."""


class LeanProved(BaseModel):
    """Lean accepted a complete proof when the project was rebuilt from scratch."""
    kind: Literal["proved"] = "proved"
    #: The axioms it rests on besides those of Lean's own library. Each is something about the
    #: translated program that is taken as given.
    assumptions: list[str] = Field(default_factory=list)


class LeanRefuted(BaseModel):
    """The prover agent argues that the statement is false. Nothing has checked the argument: it is
    neither a Lean proof nor a run of the program."""
    kind: Literal["refuted"] = "refuted"
    argument: str


class LeanOpen(BaseModel):
    """No accepted proof."""
    kind: Literal["open"] = "open"
    reason: str


type LeanOutcome = LeanProved | LeanRefuted | LeanOpen


class LeanStatementReview(BaseModel):
    """A reader's comparison of a statement with the claim, made before it was proved."""
    fidelity: Fidelity
    why: str


class LeanStatement(BaseModel):
    """One theorem about the translated program."""
    theorem: str
    #: The Lean text up to the proof. ``None`` when it could not be cut out of the file.
    text: str | None
    #: ``None`` when no review was obtained.
    review: LeanStatementReview | None
    outcome: LeanOutcome = Field(discriminator="kind")


class ClaimRestated(BaseModel):
    """A reader found the claim false on an input on which the property is not violated, and the
    claim was narrowed to leave that input out. Nothing has checked the counterexample."""
    kind: Literal["restated"] = "restated"
    first_claim: str
    counterexample: str


class ClaimDisputed(BaseModel):
    """A reader found an input on which the claim is false and the property violated. The claim was
    kept. Nothing has checked the counterexample."""
    kind: Literal["disputed"] = "disputed"
    counterexample: str


type ClaimDoubt = ClaimRestated | ClaimDisputed


class LeanAttempt(BaseModel):
    """What was tried in Lean for one property."""
    property_title: PropertyTitle
    #: What a proof about :attr:`functions` was to establish. A consequence of the property.
    claim: str
    #: What a reader found wrong with the claim before it was stated in Lean. ``None`` when no
    #: counterexample was found or the claim was not read.
    doubt: ClaimDoubt | None = Field(default=None, discriminator="kind")
    #: What the property says beyond the claim. ``None`` when the claim is all of it.
    left_out: str | None
    functions: list[str]
    #: Empty when the run ended before the claim was stated in Lean.
    statements: list[LeanStatement] = Field(default_factory=list)


class RewrittenRust(BaseModel):
    """Program code replaced to make it translatable. The proofs are about the replacement."""
    file: str
    items: list[str]
    #: What was replaced and how, in the translator's words.
    account: str


class LeanRun(BaseModel):
    """One component's run of Lusterna, a second engine that proves theorems in Lean about functions
    of the program. Its results are not Prover verdicts and count toward no property's status."""
    component: ComponentName
    attempts: list[LeanAttempt]
    #: Why the run ended before all its work was done. ``None`` when it finished.
    ended_early: str | None = None
    #: Whether an earlier run on the same program did the work, and this one took it over.
    carried_over: bool = False
    #: An upper bound: a stage that was interrupted is booked at its cap.
    spent_usd: float
    rewritten: list[RewrittenRust] = Field(default_factory=list)
    #: The directory with the Lean project, the patch to the program and the logs, relative to the
    #: project root. ``None`` when nothing was written.
    artifacts: str | None = None


class VerificationArtifactRecord(BaseModel):
    """A verification-supporting file a plugin's tool produced during one component's
    formalization — a Lean proof discharging instrumented lemmas, an auxiliary
    certificate, etc. The content lives on disk at ``path`` (project-relative, written
    by the artifact store); the record carries provenance and a description for the
    deliverable. Deliberately its own model: report.json is a persisted contract."""
    component: ComponentName
    #: The contributing plugin's id (its entry-point name).
    plugin: str
    #: File basename as registered by the tool.
    name: str
    #: Open vocabulary, e.g. "lean-proof".
    kind: str
    description: str
    path: str


class ConfinedBuilds(BaseModel):
    """The verdicts in this report were earned by builds that ran under a command sandbox, and
    ``provider`` names the mechanism (``composer.sandbox.config.SandboxConfig``)."""
    kind: Literal["confined"] = "confined"
    provider: str


class UnconfinedBuilds(BaseModel):
    """The verdicts in this report were earned by builds that ran with the operator's full
    environment — the project's own ``build.rs`` and proc-macros included.

    Carries nothing, because there is nothing about it to record beyond the fact: the opt-out is a
    single environment variable and the consequence is the same whatever set it. What it is *for* is
    that a reader of the document can tell, which stderr on a machine nobody kept cannot."""
    kind: Literal["unconfined"] = "unconfined"


type BuildEnvironment = ConfinedBuilds | UnconfinedBuilds
"""How the builds behind a report's verdicts were run — absent on a backend that compiles nothing
of the project (every EVM one), where there is no build to have confined.

A union rather than a flag because the two carry different things, and a presence-marker rather
than a bare boolean because the absent case is a third state and not a default."""


type ReportBackend = Literal["prover", "foundry", "none"]
"""Which pipeline produced this report. Provenance only — every backend fills the same fields;
this tag just lets the renderer pick the right outcome labels ("Verified" vs "Successful test"
vs "Unverified") for a report.json it reads cold. The producers are the CVL prover (``"prover"``),
Foundry (``"foundry"``), and ``"none"`` — a pipeline that records properties without verifying them
(the analysis-only null backend, ``composer.spec.solana.null_backend``), whose reports are all
UNKNOWN and say so. The set is closed: every backend lives in this repo, so a verification backend
adds its own literal here, plus its wording in ``report/render.py``."""


# ---------------------------------------------------------------------------
# Findings — violated rules surfaced as audit issues.
#
# A `Finding` records a violated rule (a `RuleVerdict` with ``outcome == Outcome.BAD``) as an audit
# issue: a ``title``, a ``severity``, and the ``content`` write-up, synthesized from the rule's
# counterexample analysis and the properties/groups it breaks (see ``report/findings.py``). The field
# set follows the "Submit Issue" body of the Sherlock Audit Engine API — schema at
# https://api-audit-engine.sherlock.xyz/v1/docs/public — so a finding maps cleanly onto a submission,
# but the source ``locations`` a submission needs
# (``{owner}/{repo}`` / file / line) are NOT produced here: a run knows only local paths and CVL-spec
# lines, so the submission layer reconstructs locations from the engagement scope + the counterexample.
# The report-time locator is on ``provenance`` (rule name, spec file, prover-run link).
# ---------------------------------------------------------------------------

type SeverityTier = Literal["critical", "high", "medium", "low", "informational"]
type ImpactLevel = Literal["high", "medium", "low", "none"]
"""Impact axis. ``none`` marks a property break with no real-world consequence (a specification or
code-quality observation); it resolves to ``informational`` severity."""
type LikelihoodLevel = Literal["high", "medium", "low"]


class AuthoredContent(BaseModel):
    """The written sections of a finding. These are what the findings LLM produces, so the field
    descriptions double as its instructions."""
    summary: str = Field(description="A one to three sentence summary of the finding.")
    description: str = Field(description="The full technical explanation of the vulnerability and how it manifests, grounded in the counterexample.")
    impact: str = Field(description="The concrete consequence if the issue is exploited — funds at risk, denial of service, data exposure, and so on.")
    attack_path: str | None = Field(default=None, description="The step-by-step path from the counterexample that triggers the issue, when one applies.")
    assumptions_and_uncertainties: str | None = Field(default=None, description="Assumptions the finding relies on, and anything you are uncertain about.")


class IssueContent(AuthoredContent):
    """A finding's ``content``: the authored sections plus the evidence the report attaches."""
    proof_of_concept: str | None = None
    references: list[str] | None = None


class FindingProvenance(BaseModel):
    """Report-only trace from a finding back to the verdict that produced it (not part of a
    submission payload)."""
    rule_name: RuleName
    spec_file: str
    outcome: Outcome
    group_slugs: list[str] = Field(default_factory=list)
    prover_link: str | None = None
    impact: ImpactLevel | None = None
    likelihood: LikelihoodLevel | None = None
    #: The findings LLM's justification for the assessed impact and likelihood.
    risk_reasoning: str | None = None


class Finding(BaseModel):
    """A violated rule rendered as an audit issue. ``severity`` is computed from the assessed impact
    and likelihood (both recorded on ``provenance``); ``content`` holds the write-up. Source
    ``locations`` are added by the submission layer, not stored here."""
    title: str
    severity: SeverityTier
    content: IssueContent
    provenance: FindingProvenance | None = None


type FeedbackSeverity = Literal["info", "warning", "error"]


class RuleFeedback(BaseModel):
    """A review remark on one rule as written: what is wrong or weak about it and how to fix it.

    About the rule's text or its conf, not its verdict, so a VERIFIED rule can carry one. A rule
    no property claims (an orphan, see ``AutoProverReport.rules``) can carry one as well."""
    rule: RuleName
    #: Basename of the spec defining the rule; with ``rule`` it is the rule's identity. ``None``
    #: when the remark is about a rule name across every spec that declares it.
    spec_file: str | None = None
    #: Project-relative path of the conf the remark is about, or ``None`` when it holds for every
    #: conf that checks the rule.
    conf: str | None = None
    severity: FeedbackSeverity
    #: Open vocabulary, e.g. ``"vacuous"`` or ``"tolerance-accepts-behaviour"``.
    kind: str
    explanation: str
    suggested_fix: str | None = None


type ConfRunStatus = Literal["ran", "build_failed", "run_failed"]


class ConfRunRecord(BaseModel):
    """One conf's Prover run: the jobs it ran as, or why it returned no results."""
    conf: str = Field(description="Project-relative path of the conf.")
    status: ConfRunStatus = Field(
        description="ran = the run returned results; build_failed = the conf did not build, so it "
        "was not run; run_failed = the conf built, and its Prover run returned no results.",
    )
    prover_links: list[str] = Field(
        default_factory=list,
        description="One link per Prover job the run made; several when the conf splits its rules "
        "into per-rule jobs (`split_rules`). Empty when no job was made.",
    )
    error: str | None = Field(
        default=None, description="Why the run returned no results, when it did not.",
    )


type SpecCoverageStatus = Literal["complete", "incomplete", "orphaned", "unknown"]


class ConfCoverage(BaseModel):
    """Whether the confs that verify one spec, taken together, check every rule of it on every
    method. A gap is closed by a completing run, and this records what was missing before it."""
    spec: str = Field(description="Project-relative path of the spec.")
    status: SpecCoverageStatus = Field(
        description="What the confs select, not how their runs went (see `runs`). complete = every "
        "rule on every method and method combination; incomplete = every rule, but some rule not on "
        "every method or combination; orphaned = some rule no conf selects; unknown = a conf "
        "selecting this spec did not build, so which rules and methods it covers is unclear.",
    )
    confs: list[str] = Field(
        default_factory=list, description="Project-relative paths of the confs that verify the spec.",
    )
    runs: list[ConfRunRecord] = Field(
        default_factory=list,
        description="The Prover run of each conf in `confs` that was run, in the same order.",
    )
    rules_unchecked_before_completion: list[RuleName] = Field(
        default_factory=list,
        description="Rules no conf checked, before any completing run.",
    )
    methods_excluded: dict[RuleName, list[str]] = Field(
        default_factory=dict,
        description="Per parametric rule, the methods no conf instantiated it on, before any "
        "completing run.",
    )
    completion_conf: str | None = Field(
        default=None,
        description="Project-relative path of the conf written to close the gap, if one was needed.",
    )
    complete: bool = Field(
        description="Every rule was checked on every method once the completing run (if any) finished.",
    )


class SpecStatusCounts(BaseModel):
    """How many specs have each `ConfCoverage.status`."""
    complete: int = 0
    incomplete: int = 0
    orphaned: int = 0
    unknown: int = 0


class ConfStatusCounts(BaseModel):
    """How many confs in the main contract's scope have each `ConfRunRecord.status`."""
    in_scope: int = 0
    ran: int = 0
    build_failed: int = 0
    run_failed: int = 0


class RuleOutcomeCounts(BaseModel):
    """How many of the report's rules have each `Outcome`."""
    good: int = 0
    bad: int = 0
    timeout: int = 0
    error: int = 0
    unknown: int = 0
    sanity_failed: int = 0


class PropertyCounts(BaseModel):
    """The two property axes: how many properties a rule attempts, and how faithfully the
    attempted ones are encoded."""
    total: int = 0
    attempted: int = 0
    faithfulness_exact: int = 0
    faithfulness_partial: int = 0
    faithfulness_wrong: int = 0


class EvaluationSummary(BaseModel):
    """The counts an evaluate run's report is summarized by, stated once so every rendering of the
    report (page, Markdown, compact JSON) shows the same numbers."""
    specs: SpecStatusCounts = Field(default_factory=SpecStatusCounts)
    confs: ConfStatusCounts = Field(default_factory=ConfStatusCounts)
    rules: RuleOutcomeCounts = Field(default_factory=RuleOutcomeCounts)
    properties: PropertyCounts = Field(default_factory=PropertyCounts)


class EvaluatedInputs(BaseModel):
    """What an evaluate run evaluated besides the project's specs, as paths relative to the
    project root."""
    #: The ``*.property-suite.json`` whose properties the run evaluated. Its components are the
    #: report's groups.
    property_suite: str = Field(min_length=1)
    #: The verification results file the run was given (``AUTOPROVER_VERIFICATION_RESULTS``),
    #: whose suite is ``property_suite``; ``None`` when the run was given the suite itself.
    verification_results: str | None = Field(default=None, min_length=1)


class SpecCoverageScore(BaseModel):
    """A named coverage score with its per-view breakdown, e.g. a static measure of how much of
    the code the specs constrain. The producer names the score and its views."""
    name: str
    score: float
    views: dict[str, float] = Field(default_factory=dict)


class DeprioritizedProperty(PropertyFormulation):
    """A property this run inferred and deliberately did not pursue, with the ranker's reason.

    Present only for a prioritized run. The point of recording them is that a prioritized
    report otherwise looks exactly like a contract with very few properties: this is the list
    that says what was set aside, and why."""
    component: ComponentName
    score: int
    #: Whether the property matches a concern the design document, threat model or supplied
    #: notes raised. ``None`` on reports written before schema 3.10.
    critical_match: bool | None = None
    rationale: str


class PursuedProperty(BaseModel):
    """A property a prioritized run pursued, with the ranker's score and reason."""
    component: ComponentName
    title: PropertyTitle
    score: int
    critical_match: bool
    rationale: str


class Prioritization(BaseModel):
    """Why a prioritized run pursued the claim it did. What it set aside is the report's
    ``deprioritized``."""
    claim: str
    justification: str
    pursued: list[PursuedProperty]


class ComponentProperty(PropertyFormulation):
    """A property, with the component that holds it."""
    component: ComponentName

    @property
    def key(self) -> PropertyKey:
        return (self.component, self.title)


class RunScopedProperty(ComponentProperty):
    """A property a prioritized run checked at only some of the entry points it names.

    The report's verdicts for it are about ``checked_at`` alone. ``excluded`` were left out
    because the run formalized one component, not because of anything about the code, so the
    property as extracted is not established by this run."""
    checked_at: list[str]
    excluded: list[str]


class ChosenShared(BaseModel):
    """The shared property is one of the absorbed properties, exactly as its component extracted
    it."""
    kind: Literal["chosen"] = "chosen"
    source: PropertyKey


class SynthesizedShared(BaseModel):
    """The shared property was written when the run hoisted it, as the conjunction of the absorbed
    properties, because none of them stated the claim whole. No extractor proposed its wording."""
    kind: Literal["synthesized"] = "synthesized"


class HoistedClaim(BaseModel):
    """A protocol-wide claim that several components stated, formalized once in the shared unit.

    Without this a reader sees the shared property and nothing of where it came from: a
    component's own property that was folded into it simply disappears from that component."""
    #: The property formalized for the claim, in the shared unit, worded as it was formalized.
    shared: ComponentProperty
    origin: ChosenShared | SynthesizedShared = Field(discriminator="kind")
    #: The components' properties it stands for, none of which was formalized separately.
    absorbed: list[ComponentProperty]


class Refused(BaseModel):
    """The run stopped on a problem with what it was given — a project this build cannot verify,
    say. ``message`` is written for the person who started the run, and is what they need to act
    on."""
    kind: Literal["refused"] = "refused"
    message: str


class Interrupted(BaseModel):
    """The run was stopped from outside — cancelled, or interrupted from the keyboard — before it
    finished."""
    kind: Literal["interrupted"] = "interrupted"


class OutOfBudget(BaseModel):
    """The run spent the time or token budget it was started with before it finished."""
    kind: Literal["out_of_budget"] = "out_of_budget"
    budget: Literal["time", "token"]


class InternalError(BaseModel):
    """The run failed on a fault of its own. Deliberately carries no exception text: that is for
    whoever debugs the run, from its logs, and not for the reader of the report."""
    kind: Literal["internal_error"] = "internal_error"


type RunFailure = Refused | Interrupted | OutOfBudget | InternalError
"""Why a run produced no report of its own. A report carrying one stands in for the report the run
did not write: it names the contract, backend and run mode, and has no properties, rules or
groups."""


class AutoProverReport(BaseModel):
    """Top-level report document — written to ``certora/ap_report/report.json``."""
    schema_version: Literal[
        "3.0", "3.1", "3.2", "3.3", "3.4", "3.5", "3.6", "3.7", "3.8", "3.9", "3.10", "4.0", "4.1",
        "4.2", "4.3", "4.4", "4.5", "4.6", "4.7", "4.8", "4.9",
        "4.10", "4.11", "4.12", "4.13",
    ] = "4.13"
    backend: ReportBackend = "prover"
    #: How much of the inferred property set the run pursued ("comprehensive", "prioritized", or
    #: "evaluate" for a run that checked the project's own specs). Absent on reports written
    #: before the mode existed, which are all comprehensive.
    run_mode: str | None = None
    #: The claim a prioritized run pursued, and the ranking of its properties. ``None`` for any
    #: other run mode, and on reports written before schema 3.10.
    prioritization: Prioritization | None = None
    #: What a prioritized run set aside. Empty for a comprehensive run.
    deprioritized: list[DeprioritizedProperty] = Field(default_factory=list)
    #: Protocol-wide claims moved into a shared unit, with what each stands for. Empty for a
    #: backend without a shared unit, and on reports written before schema 3.4.
    hoisted: list[HoistedClaim] = Field(default_factory=list)
    #: The pursued properties a prioritized run narrowed to its component's own entry points. Empty
    #: for a comprehensive run, for a backend without a shared unit, and on reports written before
    #: schema 3.8.
    run_scoped: list[RunScopedProperty] = Field(default_factory=list)
    #: Plugins active for the run, as the manifest that feeds every per-component cache key.
    #: Without it a finished run leaves no record of which plugins participated, and whether an
    #: installed plugin was even loaded can only be inferred from the container image. Empty for
    #: a run with no plugins, and on reports written before the field existed.
    active_plugins: list[str] = Field(default_factory=list)
    contract_name: str
    run_timestamp_utc: str | None = None
    #: component name -> prover run link/path
    prover_links: dict[ComponentName, str] = Field(default_factory=dict)
    properties: list[FormalizedProperty]
    #: Every rule the report shows. A formalizing run keeps only rules some property maps to and
    #: counts the rest in ``coverage.dropped_orphan_rules``. An evaluate run keeps them all, so
    #: a rule here may have no property pointing at it.
    rules: list[RuleVerdict]
    groups: list[PropertyGroup]
    #: Why the properties were put in one ``general`` group instead of being grouped: the
    #: grouping call failed, its result failed validation, or it grouped nothing. ``None`` when
    #: grouping worked or there was nothing to group, and on reports written before schema 3.5.
    #: Without it a fallback report looks like one whose single group was an editorial choice.
    grouping_fallback_reason: str | None = None
    #: Formalization gaps — properties that exist but no rule formalizes (see the two gap types).
    skipped: list[SkippedClaim] = Field(default_factory=list)
    gave_up_components: list[GaveUpComponent] = Field(default_factory=list)
    #: Components the run budget cut short — excluded from every table above, rendered as an
    #: appendix.
    curtailed_components: list[CurtailedComponent] = Field(default_factory=list)
    #: Source modifications each component's verification ran against; empty when every
    #: component was verified against the on-disk source.
    source_edits: list[SourceEditRecord] = Field(default_factory=list)
    #: How the builds behind these verdicts were confined. ``None`` on a backend that compiles
    #: nothing of the project, and on any report written before schema 3.3 — which is why the
    #: absent case must not be read as "confined".
    build_environment: BuildEnvironment | None = Field(default=None, discriminator="kind")
    #: Component to what rebuilds its tree, for a backend whose harness lives inside the program
    #: rather than beside it. A curtailed component's entry rebuilds its unvalidated draft. Empty
    #: for every other backend. Schema 4.0 replaced the run-wide ``deliverable_patch`` and
    #: ``prover_confs`` with it.
    unit_deliverables: dict[ComponentName, UnitDeliverable] = Field(default_factory=dict)
    #: Verification-supporting artifacts registered by plugin tools during
    #: formalization (Lean proofs et al.), written to disk by the artifact store.
    verification_artifacts: list[VerificationArtifactRecord] = Field(default_factory=list)
    #: What a second engine established in Lean for properties the Prover did not settle. Empty when
    #: the run was not given one, and on reports written before schema 4.13.
    lean_runs: list[LeanRun] = Field(default_factory=list)
    coverage: CoverageReport
    #: Violated rules surfaced as audit issues (one per BAD rule; empty
    #: when nothing is violated, when synthesis was unavailable, or for a non-prover backend). Prose
    #: is synthesized at report time — see ``report/findings.py``.
    findings: list[Finding] = Field(default_factory=list)
    #: Violated rules whose finding could not be written, after retries. Each is still a ``BAD``
    #: entry in ``rules``; this list is what keeps a missing write-up from reading as "nothing
    #: was violated". Empty on reports written before schema 3.5.
    findings_unwritten: list[RuleName] = Field(default_factory=list)
    #: Review remarks on individual rules. Empty for a run that wrote its own rules.
    rule_feedback: list[RuleFeedback] = Field(default_factory=list)
    #: Per spec, whether its confs together checked every rule on every method.
    conf_coverage: list[ConfCoverage] = Field(default_factory=list)
    #: Coverage scores computed over the specs, when the run produced any.
    coverage_scores: list[SpecCoverageScore] = Field(default_factory=list)
    #: Soundness of the scene the specs were verified against (evaluate run, when scene judging
    #: ran). None for a run that did not assess the scene.
    scene: SceneAssessment | None = None
    #: Mutation testing of the specs (evaluate run, when mutation ran). None otherwise.
    mutation: MutationReport | None = None
    #: The counts of an evaluate run's specs, confs, rules and properties. None for any other run
    #: mode.
    evaluation_summary: EvaluationSummary | None = None
    #: The property suite an evaluate run evaluated. ``None`` when the run inferred its properties,
    #: and on reports written before schema 4.7.
    evaluated: EvaluatedInputs | None = None
    #: Set only on the report written in place of one the run did not produce — because it ended
    #: before its report phase, or because building its report failed. That report carries the
    #: run's identity and nothing else. ``None`` on every report a run built, and on reports written
    #: before schema 3.9.
    run_failure: RunFailure | None = Field(default=None, discriminator="kind")
