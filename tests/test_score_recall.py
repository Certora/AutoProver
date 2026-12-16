from pathlib import Path

import json

import pytest

from composer.pipeline.property_set import PropertySet, PropertySetComponent
from composer.pipeline.run_mode import RunMode
from composer.scripts.score_recall import (
    BugJudgment, Judgments, KnownBugKey, Origin, findings_from_markdown, load_scope, main, render,
    score,
)
from composer.spec.solana.model import ProgramComponent, SolanaApplication, SolanaProgram
from composer.spec.types import ProgramName, RustIdentifier


KEY = KnownBugKey.model_validate({
    "target": "demo",
    "bench": {"repo": "example/demo", "commit": "abc123"},
    "bugs": [
        {"id": "demo-a", "title": "A", "severity": "low", "origin": "external",
         "source": "audit", "presence": "in_bench", "entry_points": ["deposit"],
         "mechanism": "m", "matches": "m"},
        {"id": "demo-b", "title": "B", "severity": "medium", "origin": "autoprover",
         "source": "run", "presence": "in_bench", "entry_points": ["withdraw", "close"],
         "mechanism": "m", "matches": "m"},
        {"id": "demo-c", "title": "C", "severity": "high", "origin": "external",
         "source": "upstream fix", "presence": "seeded", "entry_points": ["close"],
         "mechanism": "m", "matches": "m"},
    ],
})

REPORT_MD = """\
# AutoProver Results: demo

## Run Summary

| Rules | 3 |

## Vulnerability Findings

### 1. First thing \\(stale\\) (low)

**Summary**

Body one.

### 2. Second thing (medium)

Body two.

## High-Level Properties

### Not a finding (VERIFIED)
"""


def _findings(tmp_path: Path):
    path = tmp_path / "report.md"
    path.write_text(REPORT_MD)
    return findings_from_markdown(path)


def test_markdown_findings_stop_at_the_next_section(tmp_path: Path) -> None:
    findings = _findings(tmp_path)
    assert [(f.number, f.title, f.severity) for f in findings] == [
        (1, "First thing (stale)", "low"), (2, "Second thing", "medium"),
    ]
    assert findings[0].text == "**Summary**\n\nBody one."


def test_seeded_bugs_are_in_scope_only_when_named(tmp_path: Path) -> None:
    findings = _findings(tmp_path)
    judgments = Judgments(bugs=[
        BugJudgment(bug_id="demo-a", findings=[2], reason=""),
        BugJudgment(bug_id="demo-b", findings=[], reason=""),
        BugJudgment(bug_id="demo-c", findings=[1, 9], reason=""),
    ])

    plain = score(KEY, tmp_path / "report.md", [], None, judgments, findings)
    assert [b.id for b in plain.bugs] == ["demo-a", "demo-b"]
    assert plain.recall == 0.5
    assert plain.external_recall == 1.0
    assert [f.number for f in plain.unmatched_findings] == [1]

    seeded = score(KEY, tmp_path / "report.md", ["demo-c"], None, judgments, findings)
    by_id = {b.id: b for b in seeded.bugs}
    assert by_id["demo-c"].found_by == [1]  # finding 9 does not exist
    assert seeded.external_recall == 1.0
    assert seeded.findings_matching_a_key_bug == 2
    assert "MISSED" in render(seeded)


def test_scope_errors_name_the_bad_ids(tmp_path: Path) -> None:
    findings = _findings(tmp_path)
    judgments = Judgments(bugs=[BugJudgment(bug_id="demo-a", findings=[], reason="")])
    with pytest.raises(SystemExit, match="demo-b"):
        score(KEY, tmp_path / "report.md", [], None, judgments, findings)
    with pytest.raises(SystemExit, match="already in the bench: demo-a"):
        score(KEY, tmp_path / "report.md", ["demo-a"], None, judgments, findings)
    with pytest.raises(SystemExit, match="does not have: demo-z"):
        score(KEY, tmp_path / "report.md", ["demo-z"], None, judgments, findings)


def test_external_recall_is_none_without_external_bugs(tmp_path: Path) -> None:
    key = KEY.model_copy(update={"bugs": [b for b in KEY.bugs if b.origin is Origin.AUTOPROVER]})
    judgments = Judgments(bugs=[BugJudgment(bug_id="demo-b", findings=[1], reason="")])
    result = score(key, tmp_path / "report.md", [], None, judgments, _findings(tmp_path))
    assert result.external_recall is None
    assert "external n/a" in render(result)


def _property_set(tmp_path: Path, formalized: list[str]) -> Path:
    components = {"Custody": ["deposit", "withdraw"], "Admin": ["close"]}
    program = SolanaProgram(
        name=ProgramName("Vault"),
        program_identifier=RustIdentifier("vault"),
        description="Holds deposits.",
        instructions=[],
        components=[
            ProgramComponent(name=name, description=name, instructions=entries,
                             account_types=[], interactions=[], requirements=[])
            for name, entries in components.items()
        ],
    )
    app = SolanaApplication(application_type="Vault", description="A vault.", components=[program])
    property_set = PropertySet(
        ecosystem="solana", mains=["vault"], run_mode=RunMode.COMPREHENSIVE,
        system_model=app.model_dump(mode="json"),
        property_components=[
            PropertySetComponent(name=name, unit_index=list(components).index(name),
                                 owner="vault", properties=[])
            for name in formalized
        ],
    )
    path = tmp_path / "property_set.json"
    path.write_text(property_set.model_dump_json())
    return path


def test_bugs_outside_the_formalized_components_are_out_of_scope(tmp_path: Path) -> None:
    findings = _findings(tmp_path)
    judgments = Judgments(bugs=[
        BugJudgment(bug_id="demo-a", findings=[], reason=""),
        BugJudgment(bug_id="demo-b", findings=[2], reason=""),
        BugJudgment(bug_id="demo-c", findings=[1], reason=""),
    ])
    scope = load_scope(_property_set(tmp_path, ["Custody"]), KEY)
    assert scope.components == ["Custody"]

    result = score(KEY, tmp_path / "report.md", ["demo-c"], scope, judgments, findings)
    assert [b.id for b in result.bugs] == ["demo-a", "demo-b"]  # demo-b through withdraw
    assert [b.id for b in result.out_of_scope] == ["demo-c"]
    assert result.recall == 0.5
    # A finding that identifies an out-of-scope bug is still not noise.
    assert result.findings_matching_a_key_bug == 2
    assert result.unmatched_findings == []
    assert "Out of scope" in render(result)


def test_scope_rejects_an_entry_point_the_analysis_does_not_know(tmp_path: Path) -> None:
    bad = KEY.model_copy(update={"bugs": [
        KEY.bugs[0].model_copy(update={"entry_points": ["depositt"]}), *KEY.bugs[1:],
    ]})
    with pytest.raises(SystemExit, match="does not know: depositt"):
        load_scope(_property_set(tmp_path, ["Custody"]), bad)


def test_judgments_are_reused_from_a_score_written_before_scopes(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    _findings(tmp_path)
    key = tmp_path / "key.yaml"
    key.write_text(json.dumps(KEY.model_dump(mode="json")))
    earlier = tmp_path / "earlier.json"
    earlier.write_text(json.dumps({"target": "demo", "judgments": {"bugs": [
        {"bug_id": "demo-a", "findings": [1], "reason": ""},
        {"bug_id": "demo-b", "findings": [], "reason": ""},
    ]}}))
    assert main(["--key", str(key), "--report", str(tmp_path / "report.md"),
                 "--property-set", str(_property_set(tmp_path, ["Admin"])),
                 "--judgments", str(earlier)]) == 0
    out = capsys.readouterr().out
    assert "Scope: Admin" in out
    assert "Recall 0% (0/1)" in out
