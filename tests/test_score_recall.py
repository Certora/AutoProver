from pathlib import Path

import pytest

from composer.scripts.score_recall import (
    BugJudgment, Judgments, KnownBugKey, Origin, findings_from_markdown, render, score,
)


KEY = KnownBugKey.model_validate({
    "target": "demo",
    "bench": {"repo": "example/demo", "commit": "abc123"},
    "bugs": [
        {"id": "demo-a", "title": "A", "severity": "low", "origin": "external",
         "source": "audit", "presence": "in_bench", "mechanism": "m", "matches": "m"},
        {"id": "demo-b", "title": "B", "severity": "medium", "origin": "autoprover",
         "source": "run", "presence": "in_bench", "mechanism": "m", "matches": "m"},
        {"id": "demo-c", "title": "C", "severity": "high", "origin": "external",
         "source": "upstream fix", "presence": "seeded", "mechanism": "m", "matches": "m"},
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

    plain = score(KEY, tmp_path / "report.md", [], judgments, findings)
    assert [b.id for b in plain.bugs] == ["demo-a", "demo-b"]
    assert plain.recall == 0.5
    assert plain.external_recall == 1.0
    assert [f.number for f in plain.unmatched_findings] == [1]

    seeded = score(KEY, tmp_path / "report.md", ["demo-c"], judgments, findings)
    by_id = {b.id: b for b in seeded.bugs}
    assert by_id["demo-c"].found_by == [1]  # finding 9 does not exist
    assert seeded.external_recall == 1.0
    assert seeded.findings_matching_a_key_bug == 2
    assert "MISSED" in render(seeded)


def test_scope_errors_name_the_bad_ids(tmp_path: Path) -> None:
    findings = _findings(tmp_path)
    judgments = Judgments(bugs=[BugJudgment(bug_id="demo-a", findings=[], reason="")])
    with pytest.raises(SystemExit, match="demo-b"):
        score(KEY, tmp_path / "report.md", [], judgments, findings)
    with pytest.raises(SystemExit, match="already in the bench: demo-a"):
        score(KEY, tmp_path / "report.md", ["demo-a"], judgments, findings)
    with pytest.raises(SystemExit, match="does not have: demo-z"):
        score(KEY, tmp_path / "report.md", ["demo-z"], judgments, findings)


def test_external_recall_is_none_without_external_bugs(tmp_path: Path) -> None:
    key = KEY.model_copy(update={"bugs": [b for b in KEY.bugs if b.origin is Origin.AUTOPROVER]})
    judgments = Judgments(bugs=[BugJudgment(bug_id="demo-b", findings=[1], reason="")])
    result = score(key, tmp_path / "report.md", [], judgments, _findings(tmp_path))
    assert result.external_recall is None
    assert "external n/a" in render(result)
