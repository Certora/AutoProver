"""The review of a results file's findings, schema ``certora-autoprover-findings-review/1``: a
verdict on every finding the file lists, the text and grade of each reported finding, and the
findings merged into one because they share a root cause. A review is bound to the results file
and to the report of the evaluate run it used by the SHA-256 of their bytes. The field
descriptions are part of the format.
"""

import hashlib
from collections.abc import Sequence
from datetime import datetime
from typing import Annotated, Literal

from pydantic import ConfigDict, Field, ValidationError, model_validator

from composer.spec.source.report.schema import (
    AutoProverReport,
    SeverityTier,
)
from composer.verification_results.model import (
    Finding,
    Justification,
    SeverityJustification,
    VerificationResults,
    _Strict,
    check_escalations_above,
)

REVIEW_SCHEMA_ID = "certora-autoprover-findings-review/1"

type FindingVerdictKind = Literal["valid", "not_an_issue", "spurious"]

type Reason = Annotated[str, Field(min_length=20, description="Why, in terms of the code and the run.")]
type Sha256 = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]


class DocumentationReference(_Strict):
    location: str = Field(
        pattern=r"^[^\s:]+(:[0-9]+(-[0-9]+)?)?$",
        description="A file of the project, relative to its root, with the line or lines that state "
        "the behaviour: `src/Vault.sol:120-124`. A document without line numbers, such as a "
        "README, is named by its path alone.",
    )
    says: str = Field(min_length=1, description="What the text there says about the behaviour.")


class FindingGrade(SeverityJustification):
    """The reviewer's severity of a finding, with what it rests on."""

    severity: SeverityTier = Field(
        description="The reviewer's severity, which may be higher or lower than the finding's."
    )
    reasoning: str = Field(
        min_length=20,
        description="Why this severity, from the harm and how likely it is, under the finding's "
        "trust class. Read in the report.",
    )

    @model_validator(mode="after")
    def _escalations_are_above_the_severity(self) -> "FindingGrade":
        check_escalations_above(self.severity, self.could_escalate)
        return self


class FindingRewrite(_Strict):
    """The finding's text as the reviewer establishes it, for example the reachability the run left
    open. A field left null keeps the text of the results file. Each field means what the field
    of the same name means in the results file."""

    title: str | None = Field(default=None, description=Finding.model_fields["title"].description)
    description: str | None = Field(
        default=None, description=Finding.model_fields["description"].description
    )
    impact: str | None = Field(default=None, description=Finding.model_fields["impact"].description)
    pre_state: str | None = Field(
        default=None, description=Justification.model_fields["pre_state"].description
    )
    steps: list[str] | None = Field(
        default=None, description=Justification.model_fields["steps"].description
    )
    reachability: str | None = Field(
        default=None, description=Justification.model_fields["reachability"].description
    )
    not_a_model_artefact: str | None = Field(
        default=None, description=Justification.model_fields["not_a_model_artefact"].description
    )
    configuration: str | None = Field(
        default=None, description=Justification.model_fields["configuration"].description
    )


class FindingVerdict(_Strict):
    id: str = Field(description="The finding's id in the results file.")
    verdict: FindingVerdictKind = Field(
        description="valid: a real issue, reachable from real calls, worth a fix. not_an_issue: "
        "the behaviour is real but not an issue: the design means it, an obvious and easily "
        "avoided self-harm, or dust only; reason says which. spurious: the counterexample is not "
        "real, for example because its pre-state is unreachable, a model or another part of the "
        "verification setup creates the behaviour, or the rule does not state its property."
    )
    grade: FindingGrade | None = Field(
        description="The reviewer's grade. Required for valid, null otherwise."
    )
    rewrite: FindingRewrite | None = Field(
        description="The finding's text as the reviewer establishes it; null keeps the text of "
        "the results file. Only for valid."
    )
    documented: list[DocumentationReference] = Field(
        description="Where the code, its comments or the project's documentation already state the "
        "behaviour. Empty when nothing does: the finding is new."
    )
    reason: Reason

    @model_validator(mode="after")
    def _fits_verdict(self) -> "FindingVerdict":
        if (self.verdict == "valid") != (self.grade is not None):
            raise ValueError("a valid finding needs a grade, and only a valid finding has one")
        if self.verdict != "valid" and self.rewrite is not None:
            raise ValueError("only a valid finding is rewritten")
        return self


class FindingMerge(_Strict):
    findings: list[str] = Field(
        min_length=2,
        description="The ids of the valid findings that share a root cause, each in no other "
        "merge. The merged finding takes the first one's id.",
    )
    title: str = Field(min_length=1, description="The root cause, as a finding title.")
    description: str = Field(
        min_length=20, description="What the findings share, in terms of the code."
    )
    grade: FindingGrade


class Review(_Strict):
    model_config = ConfigDict(
        title="Review of the results file of one verification run",
        json_schema_extra={"$id": REVIEW_SCHEMA_ID},
    )

    schema_: Literal["certora-autoprover-findings-review/1"] = Field(alias="schema")
    tool: str = Field(min_length=1, description="The reviewer and its version.")
    generated_at: datetime
    results_sha256: Sha256 = Field(
        description="SHA-256, in hex, of the bytes of the results file the review was made from.",
    )
    evaluation_sha256: Sha256 = Field(
        description="SHA-256, in hex, of the bytes of the report of the evaluate run the review "
        "used: a run on the property suite that the results file names.",
    )
    findings: list[FindingVerdict] = Field(description="One verdict per finding of the file.")
    merges: list[FindingMerge] = Field(
        description="The valid findings merged into one because they share a root cause. A valid "
        "finding in no merge is reported on its own."
    )


def verdict_mismatch(kind: str, given: Sequence[str], expected: Sequence[str]) -> list[str]:
    """Why ``given``, the ids that got a verdict, is not exactly one verdict per id of
    ``expected``. ``kind`` names the things the ids stand for, in the singular."""
    problems: list[str] = []
    if len(given) != len(set(given)):
        problems.append(f"a {kind} has more than one verdict")
    if missing := sorted(set(expected) - set(given)):
        problems.append(f"no verdict for the {kind}s {', '.join(missing)}")
    if unknown := sorted(set(given) - set(expected)):
        problems.append(f"verdicts for unknown {kind}s: {', '.join(unknown)}")
    return problems


def _evaluation_problems(evaluation_bytes: bytes, property_suite: str) -> list[str]:
    try:
        report = AutoProverReport.model_validate_json(evaluation_bytes)
    except ValidationError:
        return ["the evaluation report is not an AutoProver report"]
    if report.evaluated is None:
        return ["the evaluation report is not the report of an evaluate run on a property suite"]
    if report.evaluated.property_suite != property_suite:
        return [f"the evaluation report evaluated {report.evaluated.property_suite}, not the results "
                f"file's property suite {property_suite}"]
    return []


def _merge_problems(review: Review) -> list[str]:
    verdicts = {v.id: v.verdict for v in review.findings}
    merged = [f for m in review.merges for f in m.findings]
    problems: list[str] = []
    if twice := sorted({f for f in merged if merged.count(f) > 1}):
        problems.append(f"findings in more than one merge: {', '.join(twice)}")
    for m in review.merges:
        if unknown := [f for f in m.findings if f not in verdicts]:
            problems.append(f"merge {m.findings[0]}: no verdict for the findings {', '.join(unknown)}")
        if not_valid := [f for f in m.findings if verdicts.get(f, "valid") != "valid"]:
            problems.append(f"merge {m.findings[0]}: findings that are not valid: "
                            f"{', '.join(not_valid)}")
    return problems


def review_problems(
    review: Review, results: VerificationResults, results_bytes: bytes, evaluation_bytes: bytes,
) -> list[str]:
    """Why ``review`` is not a review of the results file whose bytes are ``results_bytes`` and
    whose content is ``results``, made with the evaluate run report whose bytes are
    ``evaluation_bytes``: another file's hash, a report that did not evaluate the results file's
    property suite, not exactly one verdict per finding, or merges that break
    the rules of their field."""
    stale = [
        f"the review was made from another version of the {name}"
        for name, sha, data in (
            ("results file", review.results_sha256, results_bytes),
            ("evaluation report", review.evaluation_sha256, evaluation_bytes),
        )
        if sha != hashlib.sha256(data).hexdigest()
    ]
    if stale:
        return stale
    problems = [
        *_evaluation_problems(evaluation_bytes, results.run.property_suite),
        *verdict_mismatch("finding", [v.id for v in review.findings], [f.id for f in results.findings]),
        *_merge_problems(review),
    ]
    return problems
