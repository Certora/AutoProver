"""What a unit tells the Lusterna desk about its Prover work."""

from collections.abc import Iterable, Mapping, Sequence
from pathlib import PurePosixPath

from composer.authoring.state import SkippedProperty
from composer.prover.core import ProverReport
from composer.spec.cvlr.harness import GeneratedHarness
from composer.spec.cvlr.state import CvlrGenerationState, PropertyRuleMapping
from composer.spec.lusterna.desk import Unsettled
from composer.spec.lusterna.select import LeftOpen, TimedOutRule
from composer.spec.types import RuleName


def _left_open(
    skipped: Iterable[SkippedProperty], mapped: Iterable[PropertyRuleMapping]
) -> list[LeftOpen]:
    return [
        *(
            LeftOpen(s.property_title, s.reason, s.blocker)
            for s in skipped if s.blocker is not None
        ),
        *(
            LeftOpen(m.property_title, m.unestablished.part, m.unestablished.blocker)
            for m in mapped
            if m.unestablished is not None and m.unestablished.blocker is not None
        ),
    ]


def _edited(vfs: Mapping[str, str], package: PurePosixPath) -> dict[PurePosixPath, str]:
    src = package / "src"
    return {
        path.relative_to(src): text
        for name, text in vfs.items()
        if (path := PurePosixPath(name)).suffix == ".rs" and path.is_relative_to(src)
    }


def after_run(
    state: CvlrGenerationState, draft: str, report: ProverReport, package: PurePosixPath
) -> Unsettled | None:
    """What a Prover run of ``draft`` left unsettled. None when no rule timed out."""
    timed_out = [name for name, status in report.rule_outcomes().items() if status == "TIMEOUT"]
    if not timed_out:
        return None
    where = {path.rule: stats.render() for path, stats in report.statistics.items()}
    return Unsettled(
        harness=draft,
        timed_out=[TimedOutRule(RuleName(name), where.get(name)) for name in timed_out],
        left_open=_left_open(state["skipped"], ()),
        edited=_edited(state["vfs"], package),
    )


def after_authoring(harness: GeneratedHarness, package: PurePosixPath) -> Unsettled:
    """What a finished unit left open."""
    return Unsettled(
        harness=harness.harness,
        timed_out=(),
        left_open=_left_open(harness.skipped, harness.property_rules),
        edited=_edited(harness.vfs, package),
    )
