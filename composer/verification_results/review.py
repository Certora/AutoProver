"""The review of a results file, schema ``certora-autoprover-review/1``: a verdict on every finding
and on every model of external contracts the file lists, the findings that share a root cause, and
the order in which to fix them. A review is bound to the results file and to the report of the
evaluate run it used by the SHA-256 of their bytes. The field descriptions are part of the format.
"""

import hashlib
from collections.abc import Sequence
from datetime import datetime
from typing import Annotated, Literal

from pydantic import ConfigDict, Field, ValidationError, model_validator

from composer.spec.source.report.schema import AutoProverReport, SeverityTier
from composer.verification_results.model import VerificationResults, _Strict

REVIEW_SCHEMA_ID = "certora-autoprover-review/1"

type FindingVerdictKind = Literal["valid", "intended", "minor", "not_an_issue"]
#: The verdicts under which a finding is not reported and has no severity.
DISMISSING_VERDICTS: frozenset[FindingVerdictKind] = frozenset({"intended", "not_an_issue"})
type ModelVerdictKind = Literal["faithful", "narrower", "wrong"]
type AssumptionVerdictKind = Literal["justified", "not_justified"]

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


class FindingVerdict(_Strict):
    id: str = Field(description="The finding's id in the results file.")
    verdict: FindingVerdictKind = Field(
        description="valid: a real issue, reachable from real calls. intended: the behaviour is "
        "real and reachable, and the design means it; reason says how the code or its documentation "
        "shows that. minor: real, but too small to report as a finding. not_an_issue: not real, "
        "for example because its pre-state is unreachable, or because a model or another part of "
        "the verification setup creates the behaviour."
    )
    severity: SeverityTier | None = Field(
        description="The reviewer's severity, which may be higher or lower than the finding's. "
        "Required for valid, optional for minor, null for intended and not_an_issue."
    )
    documented: list[DocumentationReference] = Field(
        description="Where the code, its comments or the project's documentation already state the "
        "behaviour. Empty when nothing does: the finding is new."
    )
    reason: Reason

    @model_validator(mode="after")
    def _severity_matches_verdict(self) -> "FindingVerdict":
        if self.verdict == "valid" and self.severity is None:
            raise ValueError("a valid finding needs a severity")
        if self.verdict in DISMISSING_VERDICTS and self.severity is not None:
            raise ValueError(f"a finding with the verdict {self.verdict} has no severity")
        return self


class FindingGroup(_Strict):
    id: str = Field(min_length=1, description="The group's id, unique in the review.")
    title: str = Field(min_length=1, description="The root cause, as a finding title.")
    root_cause: Reason = Field(description="The cause the findings share, in terms of the code.")
    severity: SeverityTier = Field(
        description="The reviewer's severity of the root cause, also when every finding of the "
        "group is minor."
    )
    findings: list[str] = Field(
        min_length=2,
        description="The ids of the findings with this root cause. Each is valid or minor, and in "
        "no other group.",
    )


class AssumptionVerdict(_Strict):
    text: str = Field(description="The assumption's text in the results file.")
    verdict: AssumptionVerdictKind
    reason: Reason


class ModelVerdict(_Strict):
    name: str = Field(description="The model's name in the results file.")
    verdict: ModelVerdictKind = Field(
        description="faithful: the model matches the real contract, or its documented interface "
        "when no code is available. narrower: it leaves out real behaviour, which reason names. "
        "wrong: it allows or forbids behaviour the real contract does not."
    )
    reason: Reason
    assumptions: list[AssumptionVerdict] = Field(
        description="One verdict per assumption of the model."
    )


class Review(_Strict):
    model_config = ConfigDict(
        title="Review of the results file of one verification run",
        json_schema_extra={"$id": REVIEW_SCHEMA_ID},
    )

    schema_: Literal["certora-autoprover-review/1"] = Field(alias="schema")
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
    groups: list[FindingGroup] = Field(
        description="The findings that share a root cause. A finding in no group stands alone."
    )
    models: list[ModelVerdict] = Field(description="One verdict per model of the file.")
    fix_first: list[str] = Field(
        description="The ids of the findings and groups to fix first, most urgent first. Each "
        "names a valid finding in no group, or a group."
    )


def _mismatch(kind: str, reviewed: Sequence[str], listed: Sequence[str]) -> list[str]:
    problems: list[str] = []
    if len(reviewed) != len(set(reviewed)):
        problems.append(f"a {kind} has more than one verdict")
    if missing := sorted(set(listed) - set(reviewed)):
        problems.append(f"no verdict for the {kind}s {', '.join(missing)}")
    if unknown := sorted(set(reviewed) - set(listed)):
        problems.append(f"verdicts for {kind}s the results file does not list: {', '.join(unknown)}")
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


def _group_problems(review: Review) -> list[str]:
    verdicts = {v.id: v.verdict for v in review.findings}
    problems: list[str] = []
    group_ids = [g.id for g in review.groups]
    if duplicates := sorted({i for i in group_ids if group_ids.count(i) > 1}):
        problems.append(f"more than one group has the id {', '.join(duplicates)}")
    if clashes := sorted(set(group_ids) & set(verdicts)):
        problems.append(f"a group and a finding have the id {', '.join(clashes)}")
    grouped = [f for g in review.groups for f in g.findings]
    if twice := sorted({f for f in grouped if grouped.count(f) > 1}):
        problems.append(f"findings in more than one group: {', '.join(twice)}")
    for g in review.groups:
        if unknown := [f for f in g.findings if f not in verdicts]:
            problems.append(f"group {g.id}: no verdict for the findings {', '.join(unknown)}")
        if dismissed := [f for f in g.findings if verdicts.get(f) in DISMISSING_VERDICTS]:
            problems.append(f"group {g.id}: findings neither valid nor minor: {', '.join(dismissed)}")
    return problems


def _fix_first_problems(review: Review) -> list[str]:
    grouped = {f for g in review.groups for f in g.findings}
    standing = {v.id for v in review.findings if v.verdict == "valid" and v.id not in grouped}
    group_ids = {g.id for g in review.groups}
    problems: list[str] = []
    if len(review.fix_first) != len(set(review.fix_first)):
        problems.append("fix_first names an id more than once")
    if wrong := [i for i in review.fix_first if i not in standing and i not in group_ids]:
        problems.append(f"fix_first names neither a group nor a valid finding in no group: "
                        f"{', '.join(wrong)}")
    return problems


def review_problems(
    review: Review, results: VerificationResults, results_bytes: bytes, evaluation_bytes: bytes,
) -> list[str]:
    """Why ``review`` is not a review of the results file whose bytes are ``results_bytes`` and
    whose content is ``results``, made with the evaluate run report whose bytes are
    ``evaluation_bytes``: another file's hash, a report that did not evaluate the results file's
    property suite, not exactly one verdict per finding, model and assumption, or groups and
    ``fix_first`` that break the rules of their fields."""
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
    models = {m.name: m for m in results.models or []}
    problems = [
        *_evaluation_problems(evaluation_bytes, results.run.property_suite),
        *_mismatch("finding", [v.id for v in review.findings], [f.id for f in results.findings]),
        *_mismatch("model", [v.name for v in review.models], list(models)),
        *_group_problems(review),
        *_fix_first_problems(review),
    ]
    for v in review.models:
        if (model := models.get(v.name)) is not None:
            problems += [
                f"model {v.name}: {p}" for p in _mismatch(
                    "assumption", [a.text for a in v.assumptions], [a.text for a in model.assumptions],
                )
            ]
    return problems
