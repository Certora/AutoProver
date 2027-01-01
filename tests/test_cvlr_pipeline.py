"""The CVLR backend's own steps: declaring the units, the tree they share, and what the report reads.

No cargo, no network and no LLM: the dependency fetch is stubbed.
"""

import asyncio
import dataclasses
import json
import shutil
import subprocess
import tomllib
from pathlib import Path, PurePosixPath
from types import SimpleNamespace
from typing import Any

import pytest
from langgraph.store.memory import InMemoryStore
from prover_output_utility.models import CheckResult, NodeStatus, NodeType, SourceLocation

from composer.cargo.session import CargoSession, Warmed, WarmFailed
from composer.pipeline.ptypes import Delivered, GaveUp
from composer.pipeline.run_mode import RunMode
from composer.prover.ptypes import RulePath, RuleResult
from composer.prover.results import SOLANA_TRACE, counterexample
from composer.sandbox.config import SandboxConfig
from composer.sandbox.recipes import CARGO_HOME_ENV
from composer.spec.cvlr.baseline import BASELINE_FILE, record_written, update_baseline
from composer.spec.cvlr.deliverable import COMPONENTS_DIR, program_sources, source_digest
from composer.spec.cvlr import pipeline
from composer.spec.cvlr.conf import TunableConf
from composer.spec.cvlr.harness import CvlrArtifactStore, GeneratedHarness, HarnessModule
from composer.spec.cvlr.pipeline import (
    BUILD_DIR,
    SUBMISSIONS_DIR,
    PREFLIGHT_DIR,
    CvlrBackend,
    CvlrDeps,
    CvlrFormalizer,
    CvlrStagedFormalizer,
    run_work_directory,
)
from composer.spec.cvlr.env_paths import PathDialect
from composer.spec.cvlr.reference import SOLANA_V2, ChainReference
from composer.spec.cvlr.scaffold import SPECS_DIR
from composer.spec.cvlr.state import Indirect, PropertyRuleMapping, RuleSubject
from composer.spec.cvlr.tree import ProjectSource
from composer.spec.cvlr.verify import BuildPermit, _CaptureCallbacks
from composer.spec.gen_types import CVLR_DELIVERABLE_DIR
from composer.spec.source.cex_capture import CexAnalysisStore
from composer.prover.core import make_prover_options
from composer.spec.source.munge.edit_store import AppliedEdit
from composer.spec.source.report.collect import RuleEvidence, RuleNote, UntracedEvidence
from composer.spec.source.report.schema import (
    BuildEnvironment, ComponentName, ConfinedBuilds, Lemma, Outcome, RuleName, StandIn, UnconfinedBuilds,
)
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
        preflight=_any(package_dir=_PACKAGE, source=ProjectSource(roots=(PurePosixPath(_PACKAGE / "src"),))),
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


async def test_a_run_removes_what_an_earlier_one_delivered(
    project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """For a unit it declares again too: this run may give up on it. The project's own feature and
    file, which no run made, stay."""
    _warms_as(monkeypatch, Warmed())
    manifest = project / _PACKAGE / "Cargo.toml"
    specs = project / _PACKAGE / SPECS_DIR
    manifest.write_text(manifest.read_text() + "certora_unit_own = [] # by hand\n")
    store = CvlrArtifactStore(project, _PACKAGE)
    await _begin(project, tmp_path / "first", "deposit", "withdraw")
    harness = GeneratedHarness(commentary="c", harness="// rules\n", settings=TunableConf())
    for slug in ("deposit", "own"):
        store.write_artifact(HarnessModule(slug), harness)
    store.write_quarantined(HarnessModule("withdraw"), harness)

    await _begin(project, tmp_path / "second", "deposit", "redeem")

    features = tomllib.loads(manifest.read_text())["features"]
    assert set(features) == {
        "certora", "certora_unit_own", "certora_unit_deposit", "certora_unit_redeem"
    }
    assert sorted(p.name for p in specs.iterdir()) == ["mod.rs", "own.rs"]
    delivered = (project / CVLR_DELIVERABLE_DIR).rglob("cvlr_*")
    assert {p.name.split(".")[0] for p in delivered} == {"cvlr_own"}


async def test_a_later_run_delivers_against_the_program_as_the_user_left_it(
    project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Not against the program as it was before the first run, and not against what that run wrote.
    What an earlier run delivered is gone."""
    _warms_as(monkeypatch, Warmed())
    program = _PACKAGE / "src" / "lib.rs"
    manifest = _PACKAGE / "Cargo.toml"
    shipped = (project / manifest).read_text()
    update_baseline(project)
    await _begin(project, tmp_path / "first", "deposit")
    CvlrArtifactStore(project, _PACKAGE).write_artifact(
        HarnessModule("deposit"),
        GeneratedHarness(commentary="c", harness="// rules\n", settings=TunableConf()),
    )
    earlier = project / COMPONENTS_DIR / "deposit"
    earlier.mkdir(parents=True)
    (project / program).write_text("// the program, fixed\n")

    update_baseline(project)
    second = await _begin(project, tmp_path / "second", "deposit")

    assert second.sources.original == {
        program.as_posix(): "// the program, fixed\n", manifest.as_posix(): shipped
    }
    assert not earlier.exists()


@pytest.mark.skipif(shutil.which("git") is None, reason="git is not installed")
async def test_a_deliverable_is_of_the_tree_the_unit_was_verified_in(
    project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Not of the project when the unit settles, which has the user's later change, another unit's
    harness and a plugin's artifact in it. The package is not the project's root."""
    _warms_as(monkeypatch, Warmed())
    clean = tmp_path / "clean"
    shutil.copytree(project, clean)
    update_baseline(project)
    formalizer = await _begin(project, tmp_path / "work", "deposit", "withdraw")
    formalizer.deps.preflight.package = "vault"
    formalizer.deps.preflight.scaffold = _any(dialect=PathDialect())
    specs = project / _PACKAGE / SPECS_DIR
    (specs / "withdraw.rs").write_text("// another unit\n")
    (specs / "certificates").mkdir()
    (specs / "certificates" / "lemma.lean").write_text("-- a plugin's\n")
    (project / _PACKAGE / "src" / "lib.rs").write_text("// changed during the run\n")
    harness = GeneratedHarness(
        commentary="c", harness="// rules\n", settings=TunableConf(), declared_rules=[RuleName("r")]
    )

    await formalizer.settle(
        _any(
            feat=_any(slug="deposit", display_name="Deposit"),
            result=Delivered(harness, Path("deposit.rs")),
        ),
        _any(source=_any(project_root=str(project))),
    )

    deliverable = formalizer.unit_deliverables()[ComponentName("Deposit")]
    subprocess.run(["git", "apply", str(project / deliverable.patch)], cwd=clean, check=True)
    package = clean / _PACKAGE
    assert (package / "src" / "lib.rs").read_text() == "// the program\n"
    assert sorted(p.name for p in (package / SPECS_DIR).iterdir()) == ["deposit.rs", "mod.rs"]
    assert deliverable.conf is not None
    (summaries,) = json.loads((project / deliverable.conf).read_text())["solana_summaries"]
    assert (package / summaries).is_file()


async def test_a_replayed_edit_is_not_delivered_over_a_change_the_user_made_since(
    project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
):
    """The other units may differ between the runs: their features in the manifest are not a change
    to the program."""
    _warms_as(monkeypatch, Warmed())
    lib = (_PACKAGE / "src" / "lib.rs").as_posix()
    manifest = (_PACKAGE / "Cargo.toml").as_posix()

    async def run(work: str, *slugs: str) -> CvlrFormalizer:
        update_baseline(project)
        formalizer = await _begin(project, tmp_path / work, *slugs)
        formalizer.deps.preflight.package = "vault"
        formalizer.deps.preflight.scaffold = _any(dialect=PathDialect())
        return formalizer

    async def settle(formalizer: CvlrFormalizer) -> dict[ComponentName, Any]:
        await formalizer.settle(
            _any(
                feat=_any(slug="deposit", display_name="Deposit"),
                result=Delivered(harness, Path("deposit.rs")),
            ),
            _any(source=_any(project_root=str(project))),
        )
        return formalizer.unit_deliverables()

    first = await run("first", "deposit", "withdraw")
    before = program_sources(first.sources.scaffolded, manifest=manifest)
    harness = GeneratedHarness(
        commentary="c", harness="// rules\n", settings=TunableConf(),
        applied_edits=[AppliedEdit(edit_id="e", executive_summary="s", why_sound="w")],
        vfs={lib: "// the program\n// munged\n", manifest: before[manifest] + "# munged\n"},
        edited_from={path: source_digest(before, path) for path in (lib, manifest)},
    )
    assert await settle(first)
    assert await settle(await run("second", "admin", "deposit"))

    (project / lib).write_text("// the program\n// user security fix\n")
    assert await settle(await run("third", "deposit")) == {}
    assert f"its edits to {lib} were made to another version" in caplog.text
    assert not (project / COMPONENTS_DIR / "deposit").exists()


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


async def test_the_preflight_build_runs_in_a_copy_of_the_project(
    project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """A build script can write anywhere in the directory its build runs in. The cargo home the
    project's graph is read with is outside the project too, and has the user's registry mirrors but
    not their credentials."""
    shared = tmp_path / "shared-cargo"
    shared.mkdir()
    (shared / "config.toml").write_text("[net]\ngit-fetch-with-cli = true\n")
    (shared / "credentials.toml").write_text('[registry]\ntoken = "secret"\n')
    monkeypatch.setenv("CARGO_HOME", str(shared))
    # The one the other tests share holds what they fetched.
    monkeypatch.setenv(CARGO_HOME_ENV, str(tmp_path / "sandbox-cargo"))
    source = ProjectSource(roots=(PurePosixPath(_PACKAGE / "src"),))
    built_in: list[Path] = []

    async def prepare(root: Path, *, cargo_home: Path, **_kw: Any) -> Any:
        assert root == project
        assert not cargo_home.is_relative_to(project)
        assert {f.name for f in cargo_home.iterdir()} == {"config.toml"}
        return _any(source=source)

    async def gate(_pre: Any, *, sandbox: SandboxConfig, workdir: Path) -> None:
        assert (workdir / _PACKAGE / "src" / "lib.rs").is_file()
        (workdir / "written_by_build_rs").touch()
        built_in.append(workdir)

    async def cpu_runner(_info: Any, job: Any) -> Any:
        return await job()

    monkeypatch.setattr(pipeline, "prepare_workspace", prepare)
    monkeypatch.setattr(pipeline, "gate_workspace", gate)
    work = tmp_path / "work"
    fields: dict[str, Any] = {f.name: None for f in dataclasses.fields(CvlrBackend)}
    backend = CvlrBackend(**{
        **fields, "package": "vault", "work_dir": work,
        "sandbox": SandboxConfig(provider="launcher"),
    })
    before = sorted(project.rglob("*"))

    await backend.preflight(
        _any(
            source=_any(project_root=str(project)), cpu_runner=cpu_runner,
            run_mode=RunMode.COMPREHENSIVE,
        )
    )

    assert built_in == [work / PREFLIGHT_DIR]
    assert sorted(set(project.rglob("*")) - {
        project / BASELINE_FILE, *(project / BASELINE_FILE).parents
    }) == [p for p in before if p not in (project / BASELINE_FILE).parents]
    assert not (work / PREFLIGHT_DIR).exists()


async def test_what_a_failed_preflight_wrote_is_not_taken_for_the_users(
    project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
):
    async def prepare(root: Path, **_kw: Any) -> Any:
        (root / _PACKAGE / "src" / "lib.rs").write_text("// the program\nmod certora;\n")
        raise RuntimeError("the workspace does not build")

    monkeypatch.setattr(pipeline, "prepare_workspace", prepare)
    fields: dict[str, Any] = {f.name: None for f in dataclasses.fields(CvlrBackend)}
    backend = CvlrBackend(**{
        **fields, "package": "vault", "work_dir": tmp_path / "work", "sandbox": SandboxConfig(),
    })
    with pytest.raises(RuntimeError, match="does not build"):
        await backend.preflight(_any(
            source=_any(project_root=str(project)), run_mode=RunMode.COMPREHENSIVE,
        ))

    update_baseline(project)
    original = record_written(project).original
    assert original[(_PACKAGE / "src" / "lib.rs").as_posix()] == "// the program\n"
    assert not caplog.text


async def test_a_change_made_while_the_system_was_analyzed_is_the_users(
    project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    _warms_as(monkeypatch, Warmed())
    update_baseline(project)
    record_written(project)
    (project / _PACKAGE / "src" / "lib.rs").write_text("// the program, fixed\n")

    formalizer = await _begin(project, tmp_path / "work", "deposit")

    lib = (_PACKAGE / "src" / "lib.rs").as_posix()
    assert formalizer.sources.original[lib] == "// the program, fixed\n"


async def test_each_unit_authors_against_its_own_module_and_the_shared_build(
    project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    _warms_as(monkeypatch, Warmed())
    authored: dict[str, Any] = {}

    async def author(_ctx: Any, *, module: str, verify: Any, **_kw: Any) -> GaveUp:
        authored[module] = verify
        return GaveUp(reason="stub")

    monkeypatch.setattr(pipeline, "batch_cvlr_generation", author)
    staged = _staged(project, tmp_path / "work")
    deps = _deps(
        tmp_path / "work",
        store=staged.deps.store,
        sandbox=staged.deps.sandbox,
        preflight=_any(
            package="vault", package_dir=_PACKAGE, source=staged.deps.preflight.source,
            scaffold=_any(dialect=PathDialect()),
        ),
        editing=_any(),
        prover_opts=_any(),
    )
    run = _any(
        source=_any(project_root=str(project)), env=_any(), run_mode=RunMode.COMPREHENSIVE
    )
    jobs = [_any(feat=_any(slug=s)) for s in ("deposit", "withdraw")]
    formalizer = await CvlrStagedFormalizer(deps).begin(jobs, run)

    for job in jobs:
        await formalizer.formalize(
            job.feat.slug, job.feat, [], _any(abstract=lambda _marker: _any()), run, _any()
        )

    deposit, withdraw = authored["deposit"], authored["withdraw"]
    assert deposit.target.build_sem is withdraw.target.build_sem
    assert deposit.target.tree is withdraw.target.tree
    assert deposit.analysis.store.namespace != withdraw.analysis.store.namespace
    for unit, verify in authored.items():
        assert verify.unit_submission.features == ("certora", f"certora_unit_{unit}")
        (summaries,) = verify.submission.summaries
        assert unit in summaries.name and (verify.target.session.workdir / summaries).is_file()
        assert not verify.submission_dir.is_relative_to(verify.target.session.workdir)


# --------------------------------------------------------------------------------------------
# what the report reads


def _deps(work: Path, **fields: Any) -> CvlrDeps:
    values: dict[str, Any] = {f.name: None for f in dataclasses.fields(CvlrDeps)}
    return CvlrDeps(**{
        **values,
        "work_dir": work,
        "cex_analysis": CexAnalysisStore(store=InMemoryStore(), namespace=("cvlr_cex", "t")),
        **fields,
    })


def _capture(store: CexAnalysisStore) -> _CaptureCallbacks:
    return _CaptureCallbacks(store, BuildPermit(_any(build_sem=asyncio.Semaphore(1))))


async def test_the_report_reads_back_the_counterexamples_a_run_captured(tmp_path: Path):
    deps = _deps(tmp_path)
    violated = RuleResult(
        path=RulePath(rule="r"),
        counterexample=counterexample(json.loads(_VIOLATION.read_text()), SOLANA_TRACE),
        status="VIOLATED",
    )
    await _capture(deps.evidence_of("deposit.rs")).on_analysis_complete(violated, "the collector aliases the vault")

    fetch = CvlrFormalizer(GeneratedHarness, "prover", deps, _any(), _any()).findings_evidence()
    assert fetch is not None
    (evidence,) = await fetch("deposit.rs", RuleName("r"))
    assert isinstance(evidence, RuleEvidence)
    assert evidence.analysis == "the collector aliases the vault"
    assert await fetch("deposit.rs", RuleName("a_rule_that_never_failed")) == []
    assert await fetch("withdraw.rs", RuleName("r")) == [], "another unit's rule of the same name"


async def test_a_units_evidence_label_cannot_match_anothers(tmp_path: Path):
    """The Postgres store searches a namespace with an unescaped ``LIKE`` on its joined labels, so
    a ``_`` matches any character and a label matches every longer one it starts."""
    deps = _deps(tmp_path)

    def label(harness_file: str) -> str:
        return deps.evidence_of(harness_file).namespace[-1]

    assert not {"_", "%", "."} & set(label("fee_a.rs"))
    assert not label("vault_admin.rs").startswith(label("vault.rs"))
    assert label("fee_a.rs") != label("feesa.rs")


async def test_a_violation_without_a_counterexample_reaches_the_report_as_the_provers_own(
    tmp_path: Path,
):
    deps = _deps(tmp_path)
    untraced = RuleResult(
        path=RulePath(rule="r"), counterexample=None, status="VIOLATED",
        error_messages=["decided by static analysis"],
    )
    await _capture(deps.evidence_of("deposit.rs")).on_prover_result({untraced.name: untraced})

    fetch = CvlrFormalizer(GeneratedHarness, "prover", deps, _any(), _any()).findings_evidence()
    assert fetch is not None
    (evidence,) = await fetch("deposit.rs", RuleName("r"))
    assert isinstance(evidence, UntracedEvidence)
    assert "decided by static analysis" in evidence.prover_report


async def test_a_components_verdicts_come_from_its_one_run_and_name_its_own_harness():
    """The Solana Prover reports a ``/jobStatus/`` link, which the results API does not read. A check
    can fail in a helper two units share, and its rule is still the unit's."""
    asked: list[str] = []

    def get_all_checks(link: str) -> list[CheckResult]:
        asked.append(link)
        return [CheckResult(
            rule_name="r", method_name="", assert_message="", status=NodeStatus.VERIFIED,
            node_type=NodeType.ROOT,
            source_location=SourceLocation(
                file="programs/vault/src/certora/helpers.rs", line=12, column=1
            ),
        )]

    fetch = make_run_link_fetcher(_any(get_all_checks=get_all_checks))

    verdicts = await fetch(_any(
        run_link="https://prover.certora.com/jobStatus/1/abc?anonymousKey=k",
        unit_file="deposit.rs",
    ))
    assert await fetch(_any(run_link=None)) == {}

    (link,) = asked
    assert "/output/1/abc" in link
    (verdict,) = verdicts.values()
    assert (verdict.outcome, verdict.unit_file) == (Outcome.GOOD, "deposit.rs")


async def test_a_harness_reports_what_the_author_declared_of_each_rule():
    harness = GeneratedHarness(
        commentary="c", harness="h", settings=TunableConf(),
        rule_subjects=[
            RuleSubject(rule="direct", function="crate::deposit", family="solvency"),
            RuleSubject(
                rule="stood", function="crate::settle",
                indirect=Indirect(kind="stand_in", reason="the solver times out"),
            ),
            RuleSubject(
                rule="rounding", function="crate::settle",
                indirect=Indirect(kind="lemma", reason="the product rounds down"),
            ),
        ],
    )

    assert harness.rule_notes() == {
        "direct": RuleNote(family="solvency"),
        "stood": RuleNote(
            indirect=StandIn(function="crate::settle", reason="the solver times out")
        ),
        "rounding": RuleNote(
            indirect=Lemma(function="crate::settle", reason="the product rounds down")
        ),
    }


def _properties_key(
    provider: str, package: str, reference: ChainReference = SOLANA_V2
) -> str:
    values: dict[str, Any] = {f.name: None for f in dataclasses.fields(CvlrBackend)}
    backend = CvlrBackend(
        **{
            **values, "sandbox": SandboxConfig(provider=provider), "package": package,
            "reference": reference,
        }
    )
    return backend.analysis_spec.properties_key


async def test_a_confined_run_is_not_served_what_an_unconfined_one_cached():
    """The report states how this run's builds were confined, for cached harnesses too."""
    keys = {_properties_key(p, name) for p in ("launcher", "none") for name in ("vault", "other")}
    assert len(keys) == 4


async def test_a_run_that_withholds_a_model_is_not_served_a_harness_written_with_it():
    withheld = SOLANA_V2.withholding("cvlr-solana-stake")
    assert _properties_key("none", "vault", withheld) != _properties_key("none", "vault")


@pytest.mark.parametrize(
    ("provider", "expected"),
    [("launcher", ConfinedBuilds(provider="launcher")), ("none", UnconfinedBuilds())],
)
async def test_the_report_records_how_its_builds_ran(provider: str, expected: BuildEnvironment):
    formalizer = CvlrFormalizer(
        GeneratedHarness, "prover", _any(sandbox=SandboxConfig(provider=provider)), _any(), _any()
    )
    assert formalizer.build_environment() == expected


async def test_a_harness_reports_only_the_properties_it_leaves_partly_unestablished():
    harness = GeneratedHarness(
        commentary="c", harness="h", settings=TunableConf(),
        property_rules=[
            PropertyRuleMapping(property_title="cap", rules=["r"], unestablished="the upper bound"),
            PropertyRuleMapping(property_title="dust", rules=["q"]),
        ],
    )
    assert harness.unestablished_parts() == {"cap": "the upper bound"}
