"""Score an AutoProver run's findings against a key of known bugs.

Recall is the share of the key's in-scope bugs that some finding identifies; precision is the
share of findings that identify a key bug, in scope or not.

A bug is present in a run's tree when it is in the bench or the run's variant seeds it. Given the
run's property set (``--property-set``), a present bug is in scope only when one of its entry
points belongs to a component the run formalized, so a run narrowed to a few components is not
charged with the bugs of the others. A judge model decides which finding identifies which
bug, and its decisions are written next to the score so a reviewer can correct them and re-score
without another model call (``--judgments``).

The key is a YAML file (see ``KnownBugKey``). Keys for real targets hold undisclosed findings, so
they live outside this repository and outside the tree a run reads.

    python -m composer.scripts.score_recall --key key.yaml --report report.json \\
        [--seeded BUG_ID ...] [--property-set property_set.json] [--judgments earlier.json] \\
        [--out score.json]
"""

import argparse
import json
import re
import sys
from enum import StrEnum
from pathlib import Path
from typing import Literal

import anthropic
import yaml
from pydantic import BaseModel, Field

from composer.pipeline.property_set import PropertySet
from composer.spec.source.report.schema import AutoProverReport
from composer.spec.types import CROSS_OWNER


JUDGE_MODEL = "claude-opus-5-5"


class Origin(StrEnum):
    #: Found outside AutoProver: an audit, a model checker, hand-written verification, an
    #: upstream fix. Only these measure recall honestly.
    EXTERNAL = "external"
    #: First found by an AutoProver run. Scoring these measures regressions.
    AUTOPROVER = "autoprover"


class Presence(StrEnum):
    IN_BENCH = "in_bench"
    #: Reintroduced by the key's ``seeds/<id>.patch``; present only in a run on that variant.
    SEEDED = "seeded"


class Location(BaseModel):
    file: str
    function: str | None = None


class KnownBug(BaseModel):
    id: str
    title: str
    severity: Literal["high", "medium", "low", "info"]
    origin: Origin
    source: str
    presence: Presence
    locations: list[Location] = Field(default_factory=list)
    #: The entry points (instructions, external functions) through which the defect can be
    #: triggered, named as the target's system analysis names them. A run that formalized a
    #: component covering one of them could have found the bug. Instructions that only set up
    #: the state a trigger needs are not listed.
    entry_points: list[str] = Field(min_length=1)
    mechanism: str
    matches: str


class Bench(BaseModel):
    repo: str
    commit: str


class KnownBugKey(BaseModel):
    target: str
    bench: Bench
    bugs: list[KnownBug]


class ReportedFinding(BaseModel):
    number: int
    title: str
    severity: str
    text: str


class BugJudgment(BaseModel):
    bug_id: str
    #: Numbers of the findings that identify this bug's root cause; empty when none does.
    findings: list[int]
    reason: str


class Judgments(BaseModel):
    bugs: list[BugJudgment]


class BugScore(BaseModel):
    id: str
    origin: Origin
    presence: Presence
    found_by: list[int]


class Scope(BaseModel):
    """The part of the target a run formalized, from its property set."""
    property_set: str
    components: list[str]
    entry_points: list[str]


class Score(BaseModel):
    target: str
    report: str
    seeded: list[str]
    #: ``None`` when no property set was given: every present bug is in scope.
    scope: Scope | None
    #: The present bugs in scope; recall is over these.
    bugs: list[BugScore]
    #: The present bugs outside the formalized components. A finding identifying one still counts
    #: toward precision.
    out_of_scope: list[BugScore]
    recall: float | None
    external_recall: float | None
    findings_total: int
    findings_matching_a_key_bug: int
    #: Findings that identify no present bug. Each is noise, a known bug not in this tree, or a
    #: new bug the key should gain.
    unmatched_findings: list[ReportedFinding]
    judgments: Judgments


def load_key(path: Path) -> KnownBugKey:
    return KnownBugKey.model_validate(yaml.safe_load(path.read_text()))


def findings_from_json(path: Path) -> list[ReportedFinding]:
    report = AutoProverReport.model_validate_json(path.read_text())
    out: list[ReportedFinding] = []
    for number, finding in enumerate(report.findings, start=1):
        content = finding.content
        sections = [content.summary, content.description, content.impact,
                    content.attack_path, content.assumptions_and_uncertainties]
        out.append(ReportedFinding(
            number=number, title=finding.title, severity=finding.severity,
            text="\n\n".join(s for s in sections if s),
        ))
    return out


_FINDING_HEADING = re.compile(r"^### (\d+)\. (.*) \((\w+)\)\s*$")


def findings_from_markdown(path: Path) -> list[ReportedFinding]:
    """Read the findings section of a rendered report: ``### N. title (severity)`` headings under
    ``## Vulnerability Findings``, each running to the next heading of level 3 or higher."""
    out: list[ReportedFinding] = []
    in_section = False
    current: tuple[int, str, str] | None = None
    body: list[str] = []

    def flush() -> None:
        if current is not None:
            out.append(ReportedFinding(number=current[0], title=current[1],
                                       severity=current[2], text="\n".join(body).strip()))

    for line in path.read_text().splitlines():
        if line.startswith("## "):
            if in_section:
                break
            in_section = line.strip() == "## Vulnerability Findings"
            continue
        if not in_section:
            continue
        heading = _FINDING_HEADING.match(line)
        if heading is not None:
            flush()
            current = (int(heading[1]), heading[2].replace("\\", ""), heading[3])
            body = []
        elif current is not None:
            body.append(line)
    flush()
    return out


def load_findings(path: Path) -> list[ReportedFinding]:
    if path.suffix == ".json":
        return findings_from_json(path)
    return findings_from_markdown(path)


def bugs_present(key: KnownBugKey, seeded: list[str]) -> list[KnownBug]:
    """The bugs in the run's tree: those in the bench, and the seeded bugs the variant carries."""
    known = {b.id: b for b in key.bugs}
    unknown = [s for s in seeded if s not in known]
    if unknown:
        raise SystemExit(f"--seeded names bugs the key does not have: {', '.join(unknown)}")
    not_seedable = [s for s in seeded if known[s].presence is not Presence.SEEDED]
    if not_seedable:
        raise SystemExit(f"--seeded names bugs already in the bench: {', '.join(not_seedable)}")
    return [b for b in key.bugs if b.presence is Presence.IN_BENCH or b.id in seeded]


def load_scope(path: Path, key: KnownBugKey) -> Scope:
    """The components ``path`` formalized and the entry points they cover. Every entry point the
    key names must be one the set's analysis knows, so a misspelt one cannot silently put a bug
    out of scope."""
    try:
        property_set = PropertySet.load(path)
    except ValueError as e:
        raise SystemExit(str(e)) from e
    by_component = property_set.component_entry_points()
    known = {e for entries in by_component.values() for e in entries}
    unknown = sorted({e for b in key.bugs for e in b.entry_points} - known)
    if unknown:
        raise SystemExit(f"The key names entry points {path} does not know: {', '.join(unknown)}")
    formalized = [c for c in property_set.property_components if c.owner != CROSS_OWNER]
    entry_points: set[str] = set()
    for c in formalized:
        entries = by_component.get((c.owner, c.name))
        if entries is None:
            raise SystemExit(f"{path} formalized {c.name!r} of {c.owner}, which its analysis lacks")
        entry_points.update(entries)
    return Scope(property_set=str(path), components=[c.name for c in formalized],
                 entry_points=sorted(entry_points))


_JUDGE_SYSTEM = """\
You score a formal-verification tool's findings against a list of known bugs in the same program.

For each known bug, list the numbers of the findings that identify it. A finding identifies a bug
when it names the same root cause: the same defect in the same code, whatever words or rule it
uses. Follow each bug's "matches" text, which says what a finding must identify and which
look-alikes do not count. A finding about the same function but a different defect does not
identify the bug. A finding that only states a symptom the bug could cause, without pointing at
its cause, does not identify it either. One finding can identify more than one bug, and one bug
can be identified by several findings.

Give a one-sentence reason per bug, citing finding numbers. When no finding identifies a bug, say
which finding came closest and why it falls short, or that none came close."""


def judge(bugs: list[KnownBug], findings: list[ReportedFinding]) -> Judgments:
    bug_text = "\n\n".join(
        f"<bug id=\"{b.id}\">\n{b.title}\nLocations: "
        + "; ".join(f"{loc.file}" + (f" ({loc.function})" if loc.function else "")
                    for loc in b.locations)
        + f"\nMechanism: {b.mechanism.strip()}\nMatches: {b.matches.strip()}\n</bug>"
        for b in bugs
    )
    finding_text = "\n\n".join(
        f"<finding number=\"{f.number}\" severity=\"{f.severity}\">\n{f.title}\n\n{f.text}\n</finding>"
        for f in findings
    )
    client = anthropic.Anthropic()
    with client.messages.stream(
        model=JUDGE_MODEL,
        max_tokens=64000,
        system=_JUDGE_SYSTEM,
        thinking={"type": "adaptive"},
        output_config={"effort": "high"},
        output_format=Judgments,
        messages=[{
            "role": "user",
            "content": f"<known_bugs>\n{bug_text}\n</known_bugs>\n\n<findings>\n{finding_text}\n</findings>",
        }],
    ) as stream:
        message = stream.get_final_message()
    if message.stop_reason == "refusal":
        raise SystemExit("The judge model refused the request.")
    parsed = message.parsed_output
    if parsed is None:
        raise SystemExit(f"The judge returned no judgments (stop reason {message.stop_reason}).")
    return parsed


def score(key: KnownBugKey, report: Path, seeded: list[str], scope: Scope | None,
          judgments: Judgments, findings: list[ReportedFinding]) -> Score:
    present = bugs_present(key, seeded)
    by_bug = {j.bug_id: j for j in judgments.bugs}
    missing = [b.id for b in present if b.id not in by_bug]
    if missing:
        raise SystemExit(f"The judgments cover no verdict for: {', '.join(missing)}")
    numbers = {f.number for f in findings}

    def bug_score(b: KnownBug) -> BugScore:
        return BugScore(id=b.id, origin=b.origin, presence=b.presence,
                        found_by=sorted(n for n in by_bug[b.id].findings if n in numbers))

    def in_scope(b: KnownBug) -> bool:
        return scope is None or not set(scope.entry_points).isdisjoint(b.entry_points)

    bug_scores = [bug_score(b) for b in present if in_scope(b)]
    out_of_scope = [bug_score(b) for b in present if not in_scope(b)]

    def recall_of(scores: list[BugScore]) -> float | None:
        return sum(1 for s in scores if s.found_by) / len(scores) if scores else None

    matched = {n for s in bug_scores + out_of_scope for n in s.found_by}
    return Score(
        target=key.target,
        report=str(report),
        seeded=seeded,
        scope=scope,
        bugs=bug_scores,
        out_of_scope=out_of_scope,
        recall=recall_of(bug_scores),
        external_recall=recall_of([s for s in bug_scores if s.origin is Origin.EXTERNAL]),
        findings_total=len(findings),
        findings_matching_a_key_bug=len(matched),
        unmatched_findings=[f for f in findings if f.number not in matched],
        judgments=judgments,
    )


def _percent(value: float | None) -> str:
    return "n/a" if value is None else f"{value:.0%}"


def render(result: Score) -> str:
    lines = [f"{result.target}: {result.report}"]
    if result.seeded:
        lines.append(f"Seeded: {', '.join(result.seeded)}")
    if result.scope is not None:
        lines.append(f"Scope: {', '.join(result.scope.components)}")
    width = max((len(b.id) for b in result.bugs + result.out_of_scope), default=0)

    def row(b: BugScore, missed: str) -> str:
        found = "found by " + ", ".join(f"#{n}" for n in b.found_by) if b.found_by else missed
        return f"  {b.id:<{width}}  {b.origin.value:<10}  {found}"

    lines.extend(row(b, "MISSED") for b in result.bugs)
    external = [b for b in result.bugs if b.origin is Origin.EXTERNAL]
    lines.append(
        f"Recall {_percent(result.recall)} "
        f"({sum(1 for b in result.bugs if b.found_by)}/{len(result.bugs)}); "
        f"external {_percent(result.external_recall)} "
        f"({sum(1 for b in external if b.found_by)}/{len(external)})"
    )
    lines.append(
        f"Findings matching a key bug: {result.findings_matching_a_key_bug}/{result.findings_total}"
    )
    if result.out_of_scope:
        lines.append("Out of scope (no entry point in a formalized component):")
        lines.extend(row(b, "-") for b in result.out_of_scope)
    if result.unmatched_findings:
        lines.append("Unmatched findings (noise, bugs not in this tree, or bugs the key lacks):")
        lines.extend(f"  #{f.number} ({f.severity}) {f.title}" for f in result.unmatched_findings)
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Score an AutoProver run's findings against a key of known bugs.")
    parser.add_argument("--key", type=Path, required=True, help="the target's key.yaml")
    parser.add_argument("--report", type=Path, required=True,
                        help="the run's report.json, or its rendered report.md")
    parser.add_argument("--seeded", nargs="*", default=[],
                        help="ids of the seeded bugs the run's variant carries")
    parser.add_argument("--property-set", type=Path,
                        help="the run's property_set.json; bugs with no entry point in a component "
                             "it formalized are scored out of scope")
    parser.add_argument("--judgments", type=Path,
                        help="a score.json from an earlier scoring whose judgments to reuse, "
                             "instead of asking the judge model")
    parser.add_argument("--out", type=Path, help="where to write the score as JSON")
    args = parser.parse_args(argv)

    key = load_key(args.key)
    findings = load_findings(args.report)
    scope = None if args.property_set is None else load_scope(args.property_set, key)
    if args.judgments is not None:
        earlier = json.loads(args.judgments.read_text())
        judgments = Judgments.model_validate(earlier["judgments"])
    else:
        judgments = judge(bugs_present(key, args.seeded), findings)
    result = score(key, args.report, args.seeded, scope, judgments, findings)
    print(render(result))
    if args.out is not None:
        args.out.write_text(json.dumps(result.model_dump(mode="json"), indent=2) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
