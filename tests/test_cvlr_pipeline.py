"""The CVLR backend's own steps: declaring the units, the tree they share, and what the report reads.

No cargo, no network and no LLM: the dependency fetch is stubbed.
"""

import asyncio
import json
import tomllib
from pathlib import Path, PurePosixPath
from types import SimpleNamespace
from typing import Any

import pytest
from langgraph.store.memory import InMemoryStore
from prover_output_utility.models import CheckResult, NodeStatus, NodeType, SourceLocation

from composer.cargo.session import CargoSession, Warmed, WarmFailed
from composer.pipeline.ptypes import GaveUp
from composer.prover.ptypes import RulePath, RuleResult
from composer.prover.results import SOLANA_TRACE, counterexample
from composer.sandbox.config import SandboxConfig
from composer.spec.cvlr import pipeline
from composer.spec.cvlr.harness import CvlrArtifactStore, GeneratedHarness
from composer.spec.cvlr.pipeline import (
    BUILD_DIR,
    SUBMISSIONS_DIR,
    CvlrFormalizer,
    CvlrStagedFormalizer,
    run_work_directory,
)
from composer.spec.cvlr.scaffold import SPECS_DIR
from composer.spec.cvlr.tree import ProjectSource
from composer.spec.cvlr.verify import BuildPermit, _CaptureCallbacks
from composer.spec.source.cex_capture import CexAnalysisStore
from composer.spec.source.report.collect import RuleEvidence, UntracedEvidence
from composer.spec.source.report.schema import Outcome
from composer.spec.source.report_prover import make_run_link_fetcher

pytestmark = pytest.mark.asyncio

_PACKAGE = Path("programs/vault")
_VIOLATION = (
    Path(__file__).parent / "data" / "solana_cex" / "assertion_failed" / "rule_output.json"
)


def _any(**fields: Any) -> Any:
    return SimpleNamespace(**fields)


# --------------------------------------------------------------------------------------------
# declaring the units


@pytest.fixture
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    # The real one refuses when the platform tools are not installed.
    monkeypatch.setattr(pipeline, "sbf_check", lambda version: None)
    root = tmp_path / "project"
    (root / _PACKAGE / "src").mkdir(parents=True)
    (root / _PACKAGE / "src" / "lib.rs").write_text("// the program\n")
    (root / _PACKAGE / "Cargo.toml").write_text(
        '[package]\nname = "vault"\nversion = "0.1.0"\n\n[features]\ncertora = []\n'
    )
    return root


def _staged(project: Path, work: Path) -> CvlrStagedFormalizer:
    return CvlrStagedFormalizer(_any(
        store=CvlrArtifactStore(project, _PACKAGE),
        package_dir=_PACKAGE,
        preflight=_any(source=ProjectSource(roots=(PurePosixPath(_PACKAGE / "src"),))),
        sandbox=SandboxConfig(provider="none"),
        work_dir=work,
    ))


async def _begin(project: Path, work: Path, *slugs: str) -> CvlrFormalizer:
    formalizer = await _staged(project, work).begin(
        [_any(feat=_any(slug=s)) for s in slugs],
        _any(source=_any(project_root=str(project))),
    )
    assert isinstance(formalizer, CvlrFormalizer)
    return formalizer


def _warms_as(monkeypatch: pytest.MonkeyPatch, outcome: Warmed | WarmFailed) -> None:
    async def warm(self: CargoSession) -> Warmed | WarmFailed:
        return outcome
    monkeypatch.setattr(CargoSession, "warm", warm)


async def test_every_unit_is_declared_before_the_shared_tree_is_copied(
    project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """A feature the tree's manifest does not declare fails that unit's build."""
    _warms_as(monkeypatch, Warmed())
    work = tmp_path / "work"

    formalizer = await _begin(project, work, "deposit", "withdraw")

    for root in (project, work / BUILD_DIR):
        features = tomllib.loads((root / _PACKAGE / "Cargo.toml").read_text())["features"]
        assert {"certora_unit_deposit", "certora_unit_withdraw"} <= set(features)
        mod_rs = (root / _PACKAGE / SPECS_DIR / "mod.rs").read_text()
        assert "pub mod deposit;" in mod_rs and "pub mod withdraw;" in mod_rs
    assert formalizer.build.tree.root == work / BUILD_DIR
    # The Prover runs a submission's build script unconfined, so it is not where a build can write.
    assert not formalizer.build.submission_dir.is_relative_to(formalizer.build.tree.root)
    assert formalizer.build.submission_dir == work / SUBMISSIONS_DIR
    assert formalizer.build.warm_failure is None


async def test_a_failed_dependency_fetch_gives_every_unit_up_without_starting_an_author(
    project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    _warms_as(monkeypatch, WarmFailed(diagnostics="no matching package", exit_code=101))

    async def must_not_author(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("an author was started for a crate that cannot build")

    monkeypatch.setattr(pipeline, "batch_cvlr_generation", must_not_author)
    formalizer = await _begin(project, tmp_path / "work", "deposit")

    outcome = await formalizer.formalize(
        "Deposit", _any(slug="deposit"), [], _any(), _any(), _any()
    )

    assert isinstance(outcome, GaveUp)
    assert "exit 101" in outcome.reason and "no matching package" in outcome.reason


async def test_the_work_directory_is_not_inside_a_prover_internal_directory():
    """The Prover's source collector skips paths under ``.certora_internal``, so a tree there would
    upload its ``.so`` and none of its Rust, and the job would still succeed."""
    async with run_work_directory() as work:
        assert work.is_dir()
        assert ".certora_internal" not in work.parts
    assert not work.exists()


# --------------------------------------------------------------------------------------------
# what the report reads


def _formalizer(store: CexAnalysisStore) -> CvlrFormalizer:
    return CvlrFormalizer(GeneratedHarness, "prover", _any(cex_analysis=store), _any())


def _capture(store: CexAnalysisStore) -> _CaptureCallbacks:
    return _CaptureCallbacks(store, BuildPermit(_any(build_sem=asyncio.Semaphore(1))))


async def test_the_report_reads_back_the_counterexamples_a_run_captured():
    store = CexAnalysisStore(store=InMemoryStore(), namespace=("cvlr_cex", "t"))
    violated = RuleResult(
        path=RulePath(rule="r"),
        counterexample=counterexample(json.loads(_VIOLATION.read_text()), SOLANA_TRACE),
        status="VIOLATED",
    )
    await _capture(store).on_analysis_complete(violated, "the collector aliases the vault")

    fetch = _formalizer(store).findings_evidence()
    assert fetch is not None
    (evidence,) = await fetch("r")
    assert isinstance(evidence, RuleEvidence)
    assert evidence.analysis == "the collector aliases the vault"
    assert await fetch("a_rule_that_never_failed") == []


async def test_a_violation_without_a_counterexample_reaches_the_report_as_the_provers_own():
    store = CexAnalysisStore(store=InMemoryStore(), namespace=("cvlr_cex", "t"))
    untraced = RuleResult(
        path=RulePath(rule="r"), counterexample=None, status="VIOLATED",
        error_messages=["decided by static analysis"],
    )
    await _capture(store).on_prover_result({untraced.name: untraced})

    fetch = _formalizer(store).findings_evidence()
    assert fetch is not None
    (evidence,) = await fetch("r")
    assert isinstance(evidence, UntracedEvidence)
    assert "decided by static analysis" in evidence.prover_report


async def test_a_components_verdicts_come_from_its_one_run_and_name_the_harness_file():
    """The Solana Prover reports a ``/jobStatus/`` link, which the results API does not read."""
    asked: list[str] = []

    def get_all_checks(link: str) -> list[CheckResult]:
        asked.append(link)
        return [CheckResult(
            rule_name="r", method_name="", assert_message="", status=NodeStatus.VERIFIED,
            node_type=NodeType.ROOT,
            source_location=SourceLocation(
                file="programs/vault/src/certora/specs/deposit.rs", line=12, column=1
            ),
        )]

    fetch = make_run_link_fetcher(_any(get_all_checks=get_all_checks))

    verdicts = await fetch(_any(run_link="https://prover.certora.com/jobStatus/1/abc?anonymousKey=k"))
    assert await fetch(_any(run_link=None)) == {}

    (link,) = asked
    assert "/output/1/abc" in link
    (verdict,) = verdicts.values()
    assert (verdict.outcome, verdict.unit_file, verdict.line) == (Outcome.GOOD, "deposit.rs", 12)
