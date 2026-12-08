import hashlib
import json
from typing import Any

import pytest
from pydantic import ValidationError

from composer.verification_results.model import VerificationResults
from composer.verification_results.review import Review, review_problems

RESULTS: dict[str, Any] = {
    "schema": "certora-autoprover-results/1",
    "run": {
        "source": {"repository": "https://github.com/acme/vault", "commit": "a" * 40},
        "main_contract": "src/Vault.sol:Vault",
        "property_suite": "certora/properties/full.property-suite.json",
        "skill_version": "0.8.0",
        "generated_at": "2026-11-26T00:00:00Z",
    },
    "findings": [{
        "id": "F1",
        "title": "Withdraw reverts after a fee change",
        "severity": "medium",
        "trust_class": "unprivileged",
        "description": "`withdraw` reverts when the fee rounds up.",
        "justification": {"pre_state": "x", "steps": [], "reachability": "x", "not_a_model_artefact": "x"},
        "severity_justification": {"impact": "medium", "likelihood": "low", "reasoning": "x"},
        "evidence": [{"property": "p", "how": "x", "rules": [{
            "rule": "r", "spec": "certora/s.spec", "conf": "certora/c.conf", "result": "violated",
            "job_url": "https://prover.certora.com/output/1/abc",
        }]}],
    }],
    "properties": [],
    "models": [{"name": "Oracle", "source": "interface and documentation only", "assumptions": [
        {"text": "The price is never zero.", "justified": True, "justification": "Documented."},
    ]}],
}
RESULTS["findings"].append(
    {**RESULTS["findings"][0], "id": "F2", "title": "Redeem reverts after a fee change"}
)
BYTES = json.dumps(RESULTS).encode()
REASON = "Because the code says so, at Vault.sol:42."


def evaluation(**changes: Any) -> bytes:
    """The report of an evaluate run on the results file's property suite."""
    return json.dumps({
        "contract_name": "Vault", "run_mode": "evaluate", "properties": [], "rules": [], "groups": [],
        "coverage": {"total_properties": 0, "total_rules": 0, "total_groups": 0,
                     "properties_per_group_min": 0, "properties_per_group_max": 0,
                     "property_coverage_complete": True},
        "evaluated": {"property_suite": RESULTS["run"]["property_suite"]},
        **changes,
    }).encode()


EVALUATION = evaluation()


GRADE = {"severity": "medium", "impact": "medium", "likelihood": "low",
         "reasoning": "Blocks an exit until the fee changes back."}


def verdict(finding_id: str, kind: str = "valid", **changes: Any) -> dict[str, Any]:
    return {"id": finding_id, "verdict": kind, "grade": GRADE if kind == "valid" else None,
            "rewrite": None, "documented": [], "reason": REASON, **changes}


def review(**changes: Any) -> dict[str, Any]:
    return {
        "schema": "certora-autoprover-findings-review/1",
        "tool": "reviewer 1.0",
        "generated_at": "2026-11-27T00:00:00Z",
        "results_sha256": hashlib.sha256(BYTES).hexdigest(),
        "evaluation_sha256": hashlib.sha256(EVALUATION).hexdigest(),
        "findings": [verdict("F1"), verdict("F2")],
        "merges": [],
        **changes,
    }


def problems(raw: dict[str, Any], evaluation_bytes: bytes = EVALUATION) -> list[str]:
    return review_problems(Review.model_validate(raw), VerificationResults.model_validate(RESULTS), BYTES,
                           evaluation_bytes)


def test_a_review_of_the_file_has_no_problems() -> None:
    assert problems(review()) == []


@pytest.mark.parametrize(("kind", "grade", "ok"), [
    ("valid", GRADE, True), ("valid", None, False),
    ("not_an_issue", None, True), ("not_an_issue", GRADE, False),
    ("spurious", None, True), ("spurious", GRADE, False),
])
def test_only_a_valid_finding_has_a_grade(kind: str, grade: dict[str, str] | None, ok: bool) -> None:
    raw = review(findings=[verdict("F1", kind, grade=grade), verdict("F2")])
    if ok:
        Review.model_validate(raw)
    else:
        with pytest.raises(ValidationError, match="grade"):
            Review.model_validate(raw)


def test_a_grade_escalates_only_above_its_severity() -> None:
    escalation = {
        "severity": "high", "condition": "A fee token charges a fee on transfer.",
        "stand_in": "not modelled", "differs_from": ["OpenZeppelin ERC20"],
        "invited_by": [{"location": "docs/tokens.md", "says": "Any ERC-20 can be listed."}],
    }
    grade = {**GRADE, "could_escalate": [escalation]}
    Review.model_validate(review(findings=[verdict("F1", grade=grade), verdict("F2")]))
    grade = {**GRADE, "could_escalate": [{**escalation, "severity": "low"}]}
    with pytest.raises(ValidationError, match="not above the severity medium"):
        Review.model_validate(review(findings=[verdict("F1", grade=grade), verdict("F2")]))


def test_only_a_valid_finding_is_rewritten() -> None:
    rewrite = {"reachability": "Any holder reaches it: deposit, then the owner raises the fee."}
    Review.model_validate(review(findings=[verdict("F1", rewrite=rewrite), verdict("F2")]))
    with pytest.raises(ValidationError, match="rewritten"):
        Review.model_validate(review(findings=[verdict("F1", "spurious", rewrite=rewrite),
                                               verdict("F2")]))


def test_a_reason_has_at_least_20_characters() -> None:
    with pytest.raises(ValidationError, match="at least 20 characters"):
        Review.model_validate(review(findings=[verdict("F1", "not_an_issue", reason="too short")]))


def test_a_review_of_another_version_of_the_file_is_rejected() -> None:
    assert problems(review(results_sha256="0" * 64)) == [
        "the review was made from another version of the results file"
    ]


def test_a_review_made_with_another_evaluation_report_is_rejected() -> None:
    assert problems(review(evaluation_sha256="0" * 64)) == [
        "the review was made from another version of the evaluation report"
    ]


@pytest.mark.parametrize(("report", "problem"), [
    (b'{"schema_version": "3.9"}', "the evaluation report is not an AutoProver report"),
    (evaluation(evaluated=None),
     "the evaluation report is not the report of an evaluate run on a property suite"),
    (evaluation(evaluated={"property_suite": "certora/properties/fees.property-suite.json"}),
     "the evaluation report evaluated certora/properties/fees.property-suite.json, not the results "
     "file's property suite certora/properties/full.property-suite.json"),
])
def test_the_evaluation_report_evaluated_the_results_files_property_suite(
    report: bytes, problem: str,
) -> None:
    raw = review(evaluation_sha256=hashlib.sha256(report).hexdigest())
    assert problems(raw, report) == [problem]


def test_every_finding_has_exactly_one_verdict() -> None:
    assert problems(review(findings=[verdict("F2"), verdict("F3")])) == [
        "no verdict for the findings F1", "verdicts for unknown findings: F3",
    ]
    twice = review()["findings"] * 2
    assert problems(review(findings=twice)) == ["a finding has more than one verdict"]



@pytest.mark.parametrize("location", ["src/Vault.sol:120", "src/Vault.sol:120-124", "README.md"])
def test_a_documentation_location_is_a_path_with_optional_lines(location: str) -> None:
    documented = [{"location": location, "says": "Withdrawals round against the caller."}]
    Review.model_validate(review(findings=[verdict("F1", documented=documented), verdict("F2")]))


@pytest.mark.parametrize("location", ["src/Vault.sol:", "src/Vault.sol:abc", "the vault"])
def test_a_documentation_location_without_a_path_is_rejected(location: str) -> None:
    documented = [{"location": location, "says": "Withdrawals round against the caller."}]
    with pytest.raises(ValidationError, match="location"):
        Review.model_validate(review(findings=[verdict("F1", documented=documented), verdict("F2")]))


def merge(findings: list[str] | None = None) -> dict[str, Any]:
    return {"findings": findings or ["F1", "F2"], "title": "Fee rounding blocks exits",
            "description": "Both exits round the fee up (src/Vault.sol:42).", "grade": GRADE}


def test_valid_findings_that_share_a_root_cause_merge() -> None:
    assert problems(review(merges=[merge()])) == []


def test_a_merge_has_at_least_two_findings() -> None:
    with pytest.raises(ValidationError, match="at least 2"):
        Review.model_validate(review(merges=[merge(["F1"])]))


def test_a_merge_holds_listed_valid_findings_each_in_one_merge() -> None:
    findings = [verdict("F1"), verdict("F2", "not_an_issue")]
    assert problems(review(findings=findings, merges=[merge(["F1", "F2", "F9"])])) == [
        "merge F1: no verdict for the findings F9",
        "merge F1: findings that are not valid: F2",
    ]
    assert problems(review(merges=[merge(), merge(["F2", "F1"])])) == [
        "findings in more than one merge: F1, F2",
    ]


def test_a_rewrite_field_is_a_finding_field_with_its_description() -> None:
    from composer.verification_results.model import Finding, Justification
    from composer.verification_results.review import FindingRewrite

    finding_fields = Finding.model_fields | Justification.model_fields
    for name, field in FindingRewrite.model_fields.items():
        assert name in finding_fields
        assert field.description is not None
        assert field.description == finding_fields[name].description

