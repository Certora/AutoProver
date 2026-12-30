"""The CVLR CLI entry point: what it decides before a run starts, and what it hands the backend.

Everything here is either a pure function or a wiring assertion: no services, no cargo, no models.
"""

import dataclasses
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from composer.cargo import sbf as entry_sbf
from composer.cargo.metadata import CratePackage, LibTarget, RegistrySource, Workspace
from composer.spec.cvlr.reference import SOLANA_V2, generations
from composer.pipeline.ecosystem import RUST_FORBIDDEN_READ, SOLANA
from composer.spec.cvlr import entry, preflight
from composer.spec.cvlr.conf import TunableConf
from composer.spec.cvlr.harness import GeneratedHarness
from composer.spec.cvlr.pipeline import CvlrPhase
from composer.pipeline.ptypes import Curtailed, Delivered, GaveUp
from composer.pipeline.run_mode import RUN_MODE_ENV
from composer.spec.gen_types import CVLR_REPORT_DIR
from composer.spec.source.report.schema import AutoProverReport, Refused


def _package(root: Path, name: str, *, lib: bool = True) -> CratePackage:
    """A member declaring only itself. Selecting a generation reads its manifest."""
    package_root = root / "programs" / name
    package_root.mkdir(parents=True, exist_ok=True)
    (package_root / "Cargo.toml").write_text(f'[package]\nname = "{name}"\nversion = "0.1.0"\n')
    return CratePackage(
        name=name,
        version="0.1.0",
        manifest_path=package_root / "Cargo.toml",
        lib=LibTarget(
            name=name, src_path=package_root / "src" / "lib.rs", crate_types=("cdylib",)
        ) if lib else None,
        features=(),
        source=None,
    )


def _workspace(root: Path, *members: CratePackage) -> Workspace:
    """``members``, each linking the SDK 2 platform crate, so that a generation can be read."""
    platform = CratePackage(
        name="solana-program",
        version="2.2.1",
        manifest_path=root / "vendor" / "solana-program" / "Cargo.toml",
        lib=None,
        features=(),
        source=RegistrySource("registry+https://github.com/rust-lang/crates.io-index"),
    )
    return Workspace(
        root=root,
        target_directory=root / "target",
        members=members,
        packages=(*members, platform),
        links={m: (platform,) for m in members},
    )


@pytest.fixture
def fake_cargo(monkeypatch):
    """``Workspace.read`` replaced by a canned answer, as in ``test_cvlr_scaffold``."""
    def install(workspace: Workspace):
        async def fake(
            root, *, offline=False, features=(), toolchain=None, cargo_home=None, timeout_s=0
        ):
            return workspace
        monkeypatch.setattr(Workspace, "read", fake)
    return install


# ---------------------------------------------------------------------------
# Which package a run verifies


@pytest.mark.asyncio
async def test_the_crate_owning_the_main_program_is_the_package(tmp_path, fake_cargo):
    """A multi-program workspace needs no second flag: cargo knows which member owns the file the main
    program was named by."""
    lending, farms = _package(tmp_path, "lending"), _package(tmp_path, "farms")
    fake_cargo(_workspace(tmp_path, lending, farms))

    selected = await preflight.select_package(
        tmp_path,
        None,
        candidates=generations("solana"),
        main_source=tmp_path / "programs" / "farms" / "src" / "lib.rs",
    )

    assert selected.name == "farms"
    assert selected.package_dir == Path("programs/farms")
    assert selected.workspace_root == tmp_path
    assert selected.reference == SOLANA_V2


@pytest.mark.asyncio
async def test_a_package_on_no_supported_generation_fails_before_the_run(tmp_path, fake_cargo):
    """`solana-program` 1.17 is a generation of its own: `cvlr-solana` 0.4 requires `^1.18`."""
    farms = _package(tmp_path, "farms")
    workspace = _workspace(tmp_path, farms)
    (old,) = [p for p in workspace.packages if p.name == "solana-program"]
    fake_cargo(dataclasses.replace(
        workspace,
        packages=(farms, dataclasses.replace(old, version="1.17.18")),
        links={farms: (dataclasses.replace(old, version="1.17.18"),)},
    ))
    with pytest.raises(preflight.PreflightFailed) as caught:
        await preflight.select_package(tmp_path, "farms", candidates=generations("solana"))
    message = str(caught.value)
    assert "solana-program 1.17.18" in message
    assert all(
        label in message for label in ("solana-* 3.x", "solana-program 2.x", "solana-program 1.18")
    )


@pytest.mark.asyncio
async def test_an_explicit_package_wins_over_the_owning_crate(tmp_path, fake_cargo):
    """``--package`` is for a crate to build that is not the one the main program's file sits in."""
    lending, farms = _package(tmp_path, "lending"), _package(tmp_path, "farms")
    fake_cargo(_workspace(tmp_path, lending, farms))

    selected = await preflight.select_package(
        tmp_path,
        "lending",
        candidates=generations("solana"),
        main_source=tmp_path / "programs" / "farms" / "src" / "lib.rs",
    )

    assert selected.name == "lending"


@pytest.mark.asyncio
async def test_a_main_program_outside_every_member_still_refuses_to_guess(tmp_path, fake_cargo):
    """Nothing owns the path, and with two candidates the single-library rule refuses too."""
    fake_cargo(_workspace(tmp_path, _package(tmp_path, "lending"), _package(tmp_path, "farms")))

    with pytest.raises(preflight.PreflightFailed, match="name the one to verify"):
        await preflight.select_package(
            tmp_path, None, candidates=generations("solana"),
            main_source=tmp_path / "docs" / "notes.md",
        )


@pytest.mark.asyncio
async def test_a_binary_only_owner_is_not_a_verifiable_package(tmp_path, fake_cargo):
    """A member with no library target builds no loadable object, so the run falls back to the one
    crate that does."""
    tool = _package(tmp_path, "xtask", lib=False)
    lending = _package(tmp_path, "lending")
    fake_cargo(_workspace(tmp_path, tool, lending))

    selected = await preflight.select_package(
        tmp_path,
        None,
        candidates=generations("solana"),
        main_source=tmp_path / "programs" / "xtask" / "src" / "main.rs",
    )

    assert selected.name == "lending"


@pytest.mark.asyncio
async def test_a_package_that_is_not_a_member_fails_before_the_run(tmp_path, fake_cargo):
    fake_cargo(_workspace(tmp_path, _package(tmp_path, "lending")))

    with pytest.raises(preflight.PreflightFailed, match="is not a member"):
        await preflight.select_package(tmp_path, "typo", candidates=generations("solana"))


# ---------------------------------------------------------------------------
# The main program's identifier


def test_a_cargo_package_name_is_refused_as_a_program_identifier():
    """``spl-stake-pool`` is a legal cargo package and an impossible Rust identifier. The analysis would
    be told to declare a program by this name, and could never validate."""
    with pytest.raises(ValueError, match="not a Rust identifier") as e:
        entry.parse_main_program("program/src/lib.rs:spl-stake-pool")

    assert "program/src/lib.rs:spl_stake_pool" in str(e.value)


def test_a_valid_identifier_is_returned_with_its_path():
    assert entry.parse_main_program("programs/vault/src/lib.rs:vault") == (
        "programs/vault/src/lib.rs", "vault"
    )
    assert entry.parse_main_program("a/b.rs:x_1") == ("a/b.rs", "x_1")


def test_a_main_program_without_an_identifier_is_a_usage_error():
    for bad in ("programs/vault/src/lib.rs", ":vault"):
        with pytest.raises(ValueError, match="expected <path>:<identifier>"):
            entry.parse_main_program(bad)


def test_an_identifier_with_no_repair_is_still_refused_plainly():
    # Nothing to suggest, so the message must not invent one.
    with pytest.raises(ValueError, match="not a Rust identifier") as e:
        entry.parse_main_program("a/b.rs:9lives")
    assert "Did you mean" not in str(e.value)


# ---------------------------------------------------------------------------
# Confinement


def test_builds_are_confined_unless_a_developer_says_otherwise(monkeypatch):
    """``SandboxConfig.from_env`` defaults to ``none``, so this entry point does not use it."""
    monkeypatch.delenv("COMPOSER_SANDBOX_PROVIDER", raising=False)

    sandbox = entry.build_confinement()

    assert sandbox.provider == "launcher"
    assert sandbox.enabled


def test_opting_out_is_explicit(monkeypatch):
    monkeypatch.setenv("COMPOSER_SANDBOX_PROVIDER", "none")

    assert not entry.build_confinement().enabled


@pytest.mark.asyncio
async def test_the_build_subcommand_is_probed_before_anything_is_staged(
    project, monkeypatch, wiring
):
    """The fast tier is a plain ``cargo check`` and passes without ``cargo certora-sbf``, so a run
    missing it would otherwise fail at its first submission."""
    async def refuse() -> str:
        raise entry_sbf.SbfSubcommandMissing()

    monkeypatch.setattr(entry, "sbf_subcommand_version", refuse)

    with pytest.raises(entry_sbf.SbfSubcommandMissing):
        await _run([str(project), "programs/vault/src/lib.rs:vault"], monkeypatch, wiring)

    assert wiring.kwargs == {}, "services were staged before the toolchain was known to be there"


def test_the_platform_tools_root_is_granted(monkeypatch):
    """``cargo build-sbf`` reads its toolchain from there. The recipe grants the two default
    locations already; what this adds is the one ``$CERTORA_PLATFORM_TOOLS_ROOT`` names."""
    from composer.cargo.sbf import PLATFORM_TOOLS_ROOT

    assert PLATFORM_TOOLS_ROOT in entry.build_confinement().extra_ro


# ---------------------------------------------------------------------------
# The parser


def test_the_parser_takes_a_program_the_way_the_pipeline_splits_it():
    args = entry.build_parser().parse_args(
        ["/proj", "programs/vault/src/lib.rs:vault", "design.md"]
    )

    assert args.main_contract.split(":", 1) == ["programs/vault/src/lib.rs", "vault"]
    assert args.system_doc == "design.md"
    assert args.package is None


def test_the_corpora_are_on_by_default():
    assert entry.build_parser().parse_args(["/proj", "src/lib.rs:p"]).corpus is True


def test_the_design_doc_is_optional():
    assert entry.build_parser().parse_args(["/proj", "src/lib.rs:p"]).system_doc is None


# ---------------------------------------------------------------------------
# What the backend is handed


@dataclasses.dataclass
class _Wiring:
    """What the entry point passed to the staging seam and to the pipeline."""
    kwargs: dict
    backend: Any = None
    ecosystem: object = None
    env: Any = None
    #: The main program the pipeline was asked to locate.
    main_contract: str = ""
    #: The releases the corpora's tools were scoped to.
    pinned: dict = dataclasses.field(default_factory=dict)


@pytest.fixture
def wiring(monkeypatch, tmp_path):
    """Run ``_entry_point``'s body with the services, tool builders and pipeline stubbed out.

    Only the decisions this module owns are left real: the package, the sandbox, the artifact
    store's directory, the source-exclusion rule, and the counterexample namespace.
    """
    recorded = _Wiring(kwargs={})

    @asynccontextmanager
    async def fake_cli_pipeline(**kwargs):
        recorded.kwargs = kwargs
        recorded.ecosystem = kwargs["ecosystem"]
        recorded.main_contract = kwargs["args"].main_contract
        staged = SimpleNamespace(
            source=SimpleNamespace(
                project_root=str(tmp_path),
                forbidden_read=kwargs["ecosystem"].language.default_forbidden_read,
            ),
            llm_models=object(),
            embed_model="staged-embedder",
            conns=SimpleNamespace(indexed_store=object(), store=object()),
            root_key="rootkey",
        )

        async def cont(env, backend):
            recorded.env, recorded.backend = env, backend
            return "result"

        yield staged, cont

    monkeypatch.setattr(entry, "cli_pipeline", fake_cli_pipeline)
    monkeypatch.setattr(entry, "build_basic_source_tools", lambda root, **kw: root)
    monkeypatch.setattr(entry, "build_source_tools", lambda basic, *a, **kw: basic)
    monkeypatch.setattr(entry, "make_prover_options", lambda **kw: kw)
    monkeypatch.setattr(
        entry, "PureServiceHost",
        lambda **kw: SimpleNamespace(
            bind_source_tools=lambda tools: {**kw, "source_tools": tools}
        ),
    )
    def fake_corpus_tools(model, *, pinned):
        recorded.pinned = dict(pinned)
        return (f"search:{model}",)

    monkeypatch.setattr(entry, "corpus_tools", fake_corpus_tools)
    # The researcher is a compiled sub-agent graph over a real model provider; these tests are
    # about which tools reach which agent, so it records its inputs and stands in for itself.
    monkeypatch.setattr(
        entry, "cvlr_research_tools",
        lambda models, corpus, store, **kw: (("researcher", corpus),),
    )
    # The real probe shells out to `cargo certora-sbf --version`; these tests are about wiring and
    # run on machines that have no Solana toolchain at all.
    async def fake_probe() -> str:
        return "cargo-certora-sbf 0.0.0-test"
    monkeypatch.setattr(entry, "sbf_subcommand_version", fake_probe)
    return recorded


async def _run(argv: list[str], monkeypatch, wiring: _Wiring) -> _Wiring:
    """Drive the executor from parsed args — the seam ``autoprove_executor`` exists for, so a test
    reaches the run without going through ``sys.argv``."""
    args = entry.build_parser().parse_args(argv)
    async with entry.cvlr_executor(args, SimpleNamespace()) as runner:  # type: ignore[arg-type]
        await runner(object())  # type: ignore[arg-type]
    return wiring


@pytest.fixture
def project(tmp_path, fake_cargo, monkeypatch):
    monkeypatch.delenv(RUN_MODE_ENV, raising=False)
    fake_cargo(_workspace(tmp_path, _package(tmp_path, "vault")))
    return tmp_path


@pytest.mark.asyncio
async def test_the_harness_lands_in_the_crate_that_owns_the_program(
    project, monkeypatch, wiring
):
    """The artifact store writes into ``<package_dir>/src/specs``, and in a workspace that is not
    the project root. Getting it wrong writes a harness into a crate nothing builds."""
    await _run([str(project), "programs/vault/src/lib.rs:vault"], monkeypatch, wiring)

    backend = wiring.backend
    assert backend is not None
    assert backend.package == "vault"
    assert backend.artifact_store._package_dir == Path("programs/vault")


@pytest.mark.asyncio
async def test_the_main_program_is_located_relative_to_the_project(project, monkeypatch, wiring):
    """The path is relative to the project whatever directory the CLI runs from, and the pipeline
    resolves a relative one against that directory. So it is handed an absolute one."""
    await _run([str(project), "programs/vault/src/lib.rs:vault"], monkeypatch, wiring)

    assert wiring.main_contract == f"{project}/programs/vault/src/lib.rs:vault"


@pytest.mark.asyncio
async def test_the_source_surface_is_cargos_not_soliditys(project, monkeypatch, wiring):
    """The Solidity rule admits ``target/``, which on a project that has been built once is the
    largest thing in the tree."""
    await _run([str(project), "programs/vault/src/lib.rs:vault"], monkeypatch, wiring)

    assert wiring.ecosystem is SOLANA
    assert SOLANA.language.default_forbidden_read == RUST_FORBIDDEN_READ


@pytest.mark.asyncio
async def test_shared_agents_read_the_project_as_shipped(project, monkeypatch, wiring):
    """The working tree holds whichever unit staged last, so it is no agent's view. A unit's own
    agents read its edits through its overlay; everything else reads the project."""
    await _run([str(project), "programs/vault/src/lib.rs:vault"], monkeypatch, wiring)

    assert wiring.env["source_tools"] == str(project)


@pytest.mark.asyncio
async def test_the_work_directory_is_outside_the_project_and_gone_after_the_run(
    project, monkeypatch, wiring
):
    """The tree is a copy of the project, so inside it the copy would include itself. Nothing in it
    outlives the run: a resumed run rebuilds it from the checkpointed state."""
    await _run([str(project), "programs/vault/src/lib.rs:vault"], monkeypatch, wiring)

    work = wiring.backend.work_dir
    assert not work.resolve().is_relative_to(project.resolve())
    assert not work.exists()


@pytest.mark.asyncio
async def test_design_doc_discovery_has_a_phase_of_its_own(project, monkeypatch, wiring):
    await _run([str(project), "programs/vault/src/lib.rs:vault"], monkeypatch, wiring)

    assert wiring.kwargs["design_doc_phase"] is CvlrPhase.DISCOVER_DESIGN_DOC


@pytest.mark.asyncio
async def test_counterexamples_are_namespaced_by_run(project, monkeypatch, wiring):
    """Rule names repeat across runs; a shared namespace would let one run's counterexamples be
    read as another's — and findings are synthesized from exactly that store."""
    await _run([str(project), "programs/vault/src/lib.rs:vault"], monkeypatch, wiring)

    kind, thread = wiring.backend.cex_analysis.namespace
    assert kind == "cvlr_cex"
    assert thread == wiring.kwargs["thread_id"]


def test_a_threat_model_can_seed_property_extraction():
    args = entry.build_parser().parse_args(
        ["/proj", "src/lib.rs:p", "--threat-model", "threats.md"]
    )

    assert args.threat_model == "threats.md"
    assert entry.build_parser().parse_args(["/proj", "src/lib.rs:p"]).threat_model is None


@pytest.mark.asyncio
async def test_the_prover_is_cloud_only(project, monkeypatch, wiring):
    await _run([str(project), "programs/vault/src/lib.rs:vault"], monkeypatch, wiring)

    assert wiring.backend.prover_opts == {"cloud": True, "app": "solana"}


@pytest.mark.asyncio
async def test_the_corpus_can_be_turned_off(project, monkeypatch, wiring):
    await _run(
        [str(project), "programs/vault/src/lib.rs:vault", "--no-corpus"],
        monkeypatch, wiring,
    )

    # The recipes are not the corpus: they stay.
    names = {t.name for t in wiring.env["rag_tools"]}
    assert names == {"get_cvlr_recipe"}


@pytest.mark.asyncio
async def test_both_corpora_reach_the_researcher_and_neither_reaches_the_author(
    project, monkeypatch, wiring
):
    """The ordering between a generated reference and a hand-written manual is applied once,
    inside the sub-agent, rather than restated in every prompt that could search."""
    await _run([str(project), "programs/vault/src/lib.rs:vault"], monkeypatch, wiring)

    rag_tools = wiring.env["rag_tools"]
    researcher = next(t for t in rag_tools if isinstance(t, tuple) and t[0] == "researcher")
    # The embedder the run already staged, not a second load of the same transformer.
    assert researcher[1] == ("search:staged-embedder",)
    assert not any(isinstance(t, str) and t.startswith("search:") for t in rag_tools), (
        "the corpus search tools belong to the researcher, not to the author"
    )


@pytest.mark.asyncio
async def test_the_api_corpus_shows_the_releases_of_the_generation_the_run_selected(
    project, monkeypatch, wiring
):
    """The corpus holds every generation's releases. The run sees its own: here, the SDK 2 line."""
    await _run([str(project), "programs/vault/src/lib.rs:vault"], monkeypatch, wiring)
    assert wiring.pinned == {c.name: c.version for c in SOLANA_V2.crates()}
    assert wiring.backend.reference.platform == SOLANA_V2.platform


@pytest.mark.asyncio
async def test_turning_the_corpus_off_takes_the_researcher_with_it(project, monkeypatch, wiring):
    # A researcher with no corpus can only answer from recall, which is the failure the corpus
    # exists to prevent — so `none` means no search rather than an unsourced sub-agent.
    await _run(
        [str(project), "programs/vault/src/lib.rs:vault", "--no-corpus"],
        monkeypatch, wiring,
    )
    rag_tools = wiring.env["rag_tools"]
    assert not any(isinstance(t, tuple) and t[0] == "researcher" for t in rag_tools)


@pytest.mark.asyncio
async def test_a_bad_package_fails_before_any_service_starts(project, monkeypatch, wiring):
    """The selection happens outside ``cli_pipeline``, so a usage error costs nothing — no
    Postgres, no models, and no partial analysis agent."""
    args = entry.build_parser().parse_args(
        [str(project), "programs/vault/src/lib.rs:vault", "--package", "typo"]
    )

    with pytest.raises(preflight.PreflightFailed) as refused:
        async with entry.cvlr_executor(args, SimpleNamespace()):  # type: ignore[arg-type]
            pass

    assert wiring.kwargs == {}
    # And it still leaves a report, saying why: the run's only output a consumer reads.
    report = AutoProverReport.model_validate_json(
        (project / CVLR_REPORT_DIR / "report.json").read_text()
    )
    assert report.run_failure == Refused(message=str(refused.value))
    assert report.contract_name == "vault"


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["prioritized", "property_generation"])
async def test_a_mode_asked_for_through_the_environment_is_refused_rather_than_ignored(
    project, monkeypatch, wiring, mode
):
    monkeypatch.setenv(RUN_MODE_ENV, mode)
    with pytest.raises(ValueError, match=f"has no {mode} mode"):
        await _run([str(project), "programs/vault/src/lib.rs:vault"], monkeypatch, wiring)
    assert wiring.kwargs == {}


# ---------------------------------------------------------------------------
# What a run left behind


def test_a_partial_the_budget_cut_short_is_listed_with_the_delivered_harnesses():
    def harness(link: str | None) -> GeneratedHarness:
        return GeneratedHarness(
            commentary="", harness="", settings=TunableConf(), final_link=link
        )

    results = [
        Delivered(result=harness("L"), deliverable=Path("a.rs")),
        Curtailed(partial=Delivered(result=harness(None), deliverable=Path("b.rs"))),
        Curtailed(partial=None),
        GaveUp(reason="no"),
    ]
    run: Any = SimpleNamespace(outcomes=[SimpleNamespace(result=r) for r in results])

    assert entry.published_harnesses(run) == [
        entry.PublishedHarness(Path("a.rs"), "L"),
        entry.PublishedHarness(Path("b.rs"), None),
    ]
