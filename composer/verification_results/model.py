"""The results file of one verification run of one or more main contracts, schema
``certora-autoprover-results/1``: the project, the property suite the run verified, the
outcome of every property of the suite with its rules, prover results, faithfulness and
mutants, and the findings with their justification and evidence. The statements of the
properties are in the suite. The field descriptions are part of the format.

``run.main_contracts`` lists the run's main contracts. In a run of several, each property may
name its ``owner``: the main contract it is about, or ``cross`` for a property about how they
work together. ``run.main_contract`` is deprecated; a file that gives only it is read as a run of
that one main contract.
"""

from collections.abc import Mapping
from datetime import datetime
from typing import Annotated, Literal, get_args

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from certora_autosetup.utils.job_utils import CERTORA_JOB_URL_RE
from composer.spec.source.report.schema import (
    FaithfulnessStatus,
    ImpactLevel,
    LikelihoodLevel,
    MutantClass,
    MutantStatus,
    SeverityTier,
)

SCHEMA_ID = "certora-autoprover-results/1"

type TrustClass = Literal["unprivileged", "trusted_party", "self_harm"]
type RuleOutcome = Literal[
    "verified", "violated", "timeout", "error", "unknown", "sanity_failed", "not_run"
]
type PropertyStatus = Literal["verified", "violated", "partial", "not_proven", "skipped", "dropped"]

#: The statuses whose property needs a ``status_note``.
NOTED_STATUSES: frozenset[PropertyStatus] = frozenset({"partial", "not_proven", "skipped", "dropped"})

#: The statuses a prover verdict on at least one rule decides.
RULED_STATUSES: frozenset[PropertyStatus] = frozenset({"verified", "violated", "partial"})

#: The statuses of a property with no rule.
UNRULED_STATUSES: frozenset[PropertyStatus] = frozenset({"skipped", "dropped"})

_COMMIT = r"^[0-9a-f]{40}$"

#: A main entity as ``path:Identifier``: ``path/to/File.sol:Contract`` on EVM, the crate root and
#: identifier of a program on Solana (``programs/vault/src/lib.rs:vault``).
_CONTRACT = r"^[^:]+:\w+$"

#: The ``owner`` of a property about several main contracts together.
CROSS_OWNER = "cross"

#: A Certora prover job link, with an optional trailing slash, query and fragment.
_JOB_URL = rf"^{CERTORA_JOB_URL_RE.pattern}/?(?:[?#]\S*)?$"


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class SourceRepository(_Strict):
    """The project as its owners published it: the code the findings are about."""

    repository: str = Field(description="Git URL of the project's repository.")
    commit: str = Field(pattern=_COMMIT, description="The commit the run verified.")


class Run(_Strict):
    """The run. Its specs, confs and harnesses are in the results repository: the source tree at
    ``source.commit`` plus those files and nothing else. Every path in the file is relative to
    that repository's root."""

    source: SourceRepository
    main_contracts: list[Annotated[str, StringConstraints(pattern=_CONTRACT)]] = Field(
        min_length=1,
        description="Every main contract of the run, as path:Identifier (path/to/File.sol:Contract "
        "on EVM; the crate root and identifier of a program on Solana), each once.",
    )
    main_contract: str | None = Field(
        default=None,
        pattern=_CONTRACT,
        deprecated="Use main_contracts.",
        description="Deprecated: the one main contract, in files that do not list main_contracts. "
        "Such a file is read as main_contracts = [main_contract]. When both are given, "
        "main_contract is one of main_contracts and carries no other meaning.",
    )
    property_suite: str = Field(
        description="Path in the results repository of the *.property-suite.json the run "
        "verified. Its properties are the statements of properties[]."
    )
    skill_version: str
    generated_at: datetime
    property_generator_run_id: str | None = Field(
        default=None,
        description="Runs API id of the hosted property generator run the properties came from; "
        "null when it did not run.",
    )

    @model_validator(mode="before")
    @classmethod
    def _main_contracts_from_main_contract(cls, data: object) -> object:
        if not isinstance(data, Mapping):
            return data
        main: object = data.get("main_contract")
        mains: object = data.get("main_contracts")
        if mains is None and main is not None:
            return {**data, "main_contracts": [main]}
        if main is not None and isinstance(mains, list) and main not in mains:
            raise ValueError("main_contract is not one of main_contracts")
        return data

    @model_validator(mode="after")
    def _main_contracts_unique(self) -> "Run":
        if len(set(self.main_contracts)) != len(self.main_contracts):
            raise ValueError("main_contracts lists a contract more than once")
        return self


class RuleResult(_Strict):
    rule: str
    spec: str = Field(description="Spec path in the results repository.")
    conf: str = Field(description="Conf path in the results repository the job ran.")
    result: RuleOutcome = Field(
        description="unknown: the job ended without a verdict for the rule. not_run: no prover "
        "job ran the rule's current text."
    )
    job_url: str | None = Field(
        pattern=_JOB_URL,
        description="The URL of the final prover job for this rule's current text. Its sources "
        "and conf match the results repository. null exactly when result is not_run.",
    )

    @model_validator(mode="after")
    def _job_fits_result(self) -> "RuleResult":
        if (self.job_url is None) != (self.result == "not_run"):
            raise ValueError("job_url is null exactly when result is not_run")
        return self


class Justification(_Strict):
    """Why this is a real finding."""

    pre_state: str = Field(
        description="The state the scenario starts from, with concrete values from the "
        "counterexample."
    )
    steps: list[str] = Field(description="The calls, in order, and who makes them.")
    reachability: str = Field(
        description="How the pre-state is reached through real calls from deployment, not only "
        "from arbitrary harness state. Where the run did not establish it, say so."
    )
    not_a_model_artefact: str = Field(
        description="Why the behaviour does not come from a summary, mock, harness or model of "
        "an external contract; or which real behaviour the model reproduces."
    )
    configuration: str | None = Field(
        default=None,
        description="The parameters or external setup the scenario needs, and whether they are "
        "plausible or documented.",
    )


class Precedent(_Strict):
    source: str = Field(
        min_length=1,
        description="Where it is: file:line in the project or its vendored libraries, otherwise "
        "the implementation, standard or document by name.",
    )
    says: str = Field(min_length=1, description="What it does or states that makes the behaviour realistic.")


class Escalation(_Strict):
    """A severity the finding reaches if a dependency the verification setup models one way
    behaves another way that a realistic implementation of it may, whether or not the project
    contains that implementation. The finding's severity rests on the dependency as the setup
    models it; an escalation is an assessment the prover did not check."""

    severity: SeverityTier = Field(description="The severity the finding would have under the condition.")
    condition: str = Field(
        min_length=20,
        description="One behaviour, as 'dependency D does X': a contract the verified code calls "
        "but whose code is not under verification (a user's wallet, a token, an oracle, an "
        "integrator's contract, another implementation the project ships), and what it does.",
    )
    stand_in: str = Field(
        min_length=1,
        description="How the verification setup models the dependency: the summary, link, dispatcher "
        "or implementation that stands in for it, as file:line, or 'not modelled'.",
    )
    realistic_because: list[Precedent] = Field(
        min_length=1,
        description="What makes an implementation that does X realistic: an implementation that "
        "does it, a documentation statement or helper that invites it, or the threat model. "
        "Mocks and test contracts do not count.",
    )


#: SeverityTier's values, most severe first.
_SEVERITIES: tuple[SeverityTier, ...] = get_args(SeverityTier.__value__)


def check_escalations_above(severity: SeverityTier, escalations: list[Escalation]) -> None:
    """Raise ValueError unless every escalation is more severe than ``severity``."""
    for e in escalations:
        if _SEVERITIES.index(e.severity) >= _SEVERITIES.index(severity):
            raise ValueError(f"an escalation to {e.severity} is not above the severity {severity}")


class SeverityJustification(_Strict):
    impact: ImpactLevel
    likelihood: LikelihoodLevel
    reasoning: str
    could_escalate: list[Escalation] = Field(
        default_factory=list,
        description="Severities above the finding's that it reaches under one condition each. They "
        "do not change the finding's severity. Empty when no condition qualifies.",
    )


class Evidence(_Strict):
    property: str = Field(description="Property id.")
    how: str = Field(description="How this property's result shows the finding.")
    rules: list[RuleResult] = Field(
        min_length=1, description="The property's rules whose results show the finding."
    )


class MergedFrom(_Strict):
    unit: str = Field(description="Full unit (property group) name.")
    finding: str = Field(description="The unit's own finding id.")


class Finding(_Strict):
    id: str = Field(description="Stable within the run, e.g. F01.")
    title: str = Field(description="The finding in one line.")
    severity: SeverityTier
    trust_class: TrustClass = Field(
        description="Who has to act. unprivileged: a caller with no stored authority, while every "
        "trusted party behaves honestly, and someone other than the caller is harmed. "
        "trusted_party: a trusted party, or a program or account a trusted party configured, "
        "misbehaves or sets a harmful value. self_harm: only the caller is harmed."
    )
    trusted_precondition: str | None = Field(
        default=None,
        description="Required when trust_class is trusted_party: which trusted role must act and "
        "how.",
    )
    description: str = Field(description="What is wrong, in the code's terms, with file:line references.")
    impact: str | None = Field(default=None, description="The harm the finding does.")
    justification: Justification
    severity_justification: SeverityJustification
    recommendation: str | None = None
    evidence: list[Evidence] = Field(min_length=1)
    merged_from: list[MergedFrom] | None = Field(
        default=None,
        description="Provenance: the unit findings merged into this finding. Report-facing text "
        "never cites them.",
    )

    @model_validator(mode="after")
    def _trusted_precondition_is_given(self) -> "Finding":
        if self.trust_class == "trusted_party" and not self.trusted_precondition:
            raise ValueError("a trusted_party finding needs a trusted_precondition")
        return self

    @model_validator(mode="after")
    def _escalations_are_above_the_severity(self) -> "Finding":
        check_escalations_above(self.severity, self.severity_justification.could_escalate)
        return self


class MutantChange(_Strict):
    old: str = Field(description="The snippet of the main contract the mutant replaces.")
    new: str = Field(description="Its replacement, which introduces the bug.")


class Mutant(_Strict):
    """A small bug injected into the main contract to violate the property, and whether the
    property's rules catch it."""

    mutant_class: MutantClass = Field(
        description="scene_assumption: changes a value the verification setup might treat as "
        "fixed. border_callsite: changes how the contract handles a value crossing an external "
        "call. syntactic: an operator or constant tweak."
    )
    status: MutantStatus = Field(
        description="killed: a rule verified on the original is violated on the mutant. survived: "
        "every rule is still verified, a blind spot of the rules. no_signal: a rule of the "
        "property is not verified on the original (violated, timed out or without a verdict), so "
        "the mutant cannot be judged. inconclusive: a rule timed out or failed on the mutant. "
        "not_run: the mutant was not run."
    )
    rationale: str = Field(description="The bug, in one line.")
    change: MutantChange
    killed_by: list[str] = Field(description="The rules violated on the mutant.")
    note: str | None = Field(
        default=None,
        description="The scenario under which a survivor violates the property, or why there is "
        "no signal or no verdict.",
    )
    prover_links: list[str] = Field(description="One link per prover job that ran the mutant.")


class Property(_Strict):
    """The outcome of one property of the suite."""

    id: str = Field(description="The property's id in the suite.")
    owner: Literal["cross"] | Annotated[str, StringConstraints(pattern=_CONTRACT)] | None = Field(
        default=None,
        description="The main contract the property is about, as listed in run.main_contracts, "
        "or 'cross' for a property about several of them together. "
        "Optional in a run of one main contract.",
    )
    status: PropertyStatus
    status_note: str | None = Field(
        default=None,
        description="Required, at least 20 characters, unless status is verified or violated. "
        "partial: the part of the property left out and why. not_proven: what was tried and why "
        "it did not produce a verdict. skipped: why it was not formalised. dropped: why the "
        "property was removed from the input list (duplicate, out of scope, wrong for this "
        "contract, ...).",
    )
    rules: list[RuleResult] = Field(
        description="Every rule tagged with the property's id (@property), with its result. At "
        "least one when status is verified, violated or partial; none when skipped or dropped."
    )
    findings: list[str] = Field(description="Finding ids this property's results show.")
    faithfulness: FaithfulnessStatus | None = Field(
        description="Whether the rules state the property. exact: together they assert exactly "
        "what the property states. partial: they assert only part of it, or one part wrongly "
        "with no other rule covering it. wrong: they do not assert it. null exactly when the "
        "property has no rules."
    )
    mutants: list[Mutant] | None = Field(
        default=None, description="Mutation testing of the property's rules; absent when none ran."
    )

    @model_validator(mode="after")
    def _status_fits(self) -> "Property":
        if self.status in NOTED_STATUSES and len(self.status_note or "") < 20:
            raise ValueError(f"a {self.status} property needs a status_note of at least 20 characters")
        if self.status in RULED_STATUSES and not self.rules:
            raise ValueError(f"a {self.status} property needs at least one rule")
        if self.status in UNRULED_STATUSES and self.rules:
            raise ValueError(f"a {self.status} property has no rules")
        if (self.faithfulness is None) != (not self.rules):
            raise ValueError("faithfulness is null exactly when the property has no rules")
        if self.status == "verified" and self.faithfulness != "exact":
            raise ValueError("a verified property's rules state it exactly (faithfulness exact)")
        if self.faithfulness == "wrong" and self.status != "not_proven":
            raise ValueError("a property whose rules do not state it (faithfulness wrong) is "
                             "not_proven")
        return self


class Assumption(_Strict):
    text: str
    justified: bool
    justification: str | None = None


class Model(_Strict):
    name: str
    source: str = Field(
        description="Where the modelled behaviour was taken from: a dependency path, a fetched "
        "repository at a commit, or 'interface and documentation only'."
    )
    assumptions: list[Assumption]
    properties: list[str] | None = Field(
        default=None, description="Property ids whose verdict rests on this model."
    )


class Gap(_Strict):
    description: str
    properties: list[str]


class VerificationResults(_Strict):
    model_config = ConfigDict(
        title="Results of one verification run of one or more main contracts",
        json_schema_extra={"$id": SCHEMA_ID},
    )

    schema_: Literal["certora-autoprover-results/1"] = Field(alias="schema")
    run: Run
    findings: list[Finding]
    properties: list[Property] = Field(description="One entry per property of the suite.")
    models: list[Model] | None = Field(
        default=None, description="Models of external contracts the verdicts rest on."
    )
    gaps: list[Gap] | None = Field(
        default=None, description="Code paths or properties the prover could not check, and why."
    )
