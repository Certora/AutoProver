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
        "results": {"repository": "https://github.com/acme/vault-fv", "commit": "b" * 40,
                    "certora_dir": "certora/"},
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


def verdict(finding_id: str, kind: str = "valid", severity: str | None = "medium",
            **changes: Any) -> dict[str, Any]:
    return {"id": finding_id, "verdict": kind, "severity": severity, "documented": [], "reason": REASON,
            **changes}


def review(**changes: Any) -> dict[str, Any]:
    return {
        "schema": "certora-autoprover-review/1",
        "tool": "reviewer 1.0",
        "generated_at": "2026-11-27T00:00:00Z",
        "results_sha256": hashlib.sha256(BYTES).hexdigest(),
        "evaluation_sha256": hashlib.sha256(EVALUATION).hexdigest(),
        "findings": [verdict("F1"), verdict("F2")],
        "groups": [],
        "fix_first": ["F1"],
        "models": [{"name": "Oracle", "verdict": "faithful", "reason": REASON, "assumptions": [
            {"text": "The price is never zero.", "verdict": "justified", "reason": REASON},
        ]}],
        **changes,
    }


def problems(raw: dict[str, Any], evaluation_bytes: bytes = EVALUATION) -> list[str]:
    return review_problems(Review.model_validate(raw), VerificationResults.model_validate(RESULTS), BYTES,
                           evaluation_bytes)


def test_a_review_of_the_file_has_no_problems() -> None:
    assert problems(review()) == []


@pytest.mark.parametrize(("kind", "severity", "ok"), [
    ("valid", "medium", True), ("valid", None, False),
    ("minor", "low", True), ("minor", None, True),
    ("intended", None, True), ("intended", "low", False),
    ("not_an_issue", None, True), ("not_an_issue", "low", False),
])
def test_the_severity_follows_the_verdict(kind: str, severity: str | None, ok: bool) -> None:
    raw = review(findings=[verdict("F1", kind, severity), verdict("F2")])
    if ok:
        Review.model_validate(raw)
    else:
        with pytest.raises(ValidationError):
            Review.model_validate(raw)


def test_a_reason_has_at_least_20_characters() -> None:
    with pytest.raises(ValidationError, match="at least 20 characters"):
        Review.model_validate(review(findings=[verdict("F1", "minor", None, reason="too short")]))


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


def test_every_finding_model_and_assumption_has_exactly_one_verdict() -> None:
    assert problems(review(findings=[verdict("F2"), verdict("F3")], fix_first=[])) == [
        "no verdict for the findings F1", "verdicts for findings the results file does not list: F3",
    ]
    twice = review()["findings"] * 2
    assert problems(review(findings=twice)) == ["a finding has more than one verdict"]
    assert problems(review(models=[])) == ["no verdict for the models Oracle"]
    no_assumptions = [{"name": "Oracle", "verdict": "narrower", "reason": REASON, "assumptions": []}]
    assert problems(review(models=no_assumptions)) == [
        "model Oracle: no verdict for the assumptions The price is never zero."
    ]


@pytest.mark.parametrize("location", ["src/Vault.sol:120", "src/Vault.sol:120-124", "README.md"])
def test_a_documentation_location_is_a_path_with_optional_lines(location: str) -> None:
    documented = [{"location": location, "says": "Withdrawals round against the caller."}]
    Review.model_validate(review(findings=[verdict("F1", documented=documented), verdict("F2")]))


@pytest.mark.parametrize("location", ["src/Vault.sol:", "src/Vault.sol:abc", "the vault"])
def test_a_documentation_location_without_a_path_is_rejected(location: str) -> None:
    documented = [{"location": location, "says": "Withdrawals round against the caller."}]
    with pytest.raises(ValidationError, match="location"):
        Review.model_validate(review(findings=[verdict("F1", documented=documented), verdict("F2")]))


def group(group_id: str = "G1", findings: list[str] | None = None) -> dict[str, Any]:
    return {"id": group_id, "title": "Fee rounding blocks exits", "root_cause": REASON, "severity": "high",
            "findings": findings or ["F1", "F2"]}


def test_a_group_of_findings_that_share_a_root_cause_has_no_problems() -> None:
    assert problems(review(groups=[group()], fix_first=["G1"])) == []


def test_a_group_has_at_least_two_findings() -> None:
    with pytest.raises(ValidationError, match="at least 2"):
        Review.model_validate(review(groups=[group(findings=["F1"])]))


def test_group_ids_are_unique_and_differ_from_finding_ids() -> None:
    assert problems(review(groups=[group(), group()], fix_first=[])) == [
        "more than one group has the id G1", "findings in more than one group: F1, F2",
    ]
    assert problems(review(groups=[group(group_id="F1")], fix_first=[])) == [
        "a group and a finding have the id F1",
    ]


def test_a_group_holds_only_listed_valid_or_minor_findings() -> None:
    findings = [verdict("F1"), verdict("F2", "intended", None)]
    assert problems(review(findings=findings, groups=[group(findings=["F1", "F2", "F9"])],
                           fix_first=[])) == [
        "group G1: no verdict for the findings F9",
        "group G1: findings neither valid nor minor: F2",
    ]


def test_fix_first_names_groups_and_valid_findings_in_no_group() -> None:
    findings = [verdict("F1"), verdict("F2", "minor", None)]
    assert problems(review(findings=findings, fix_first=["F1", "F1"])) == [
        "fix_first names an id more than once",
    ]
    assert problems(review(findings=findings, fix_first=["F2", "G9"])) == [
        "fix_first names neither a group nor a valid finding in no group: F2, G9",
    ]
    assert problems(review(groups=[group()], fix_first=["F1"])) == [
        "fix_first names neither a group nor a valid finding in no group: F1",
    ]
