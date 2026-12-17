"""The CVLR CLI entry point: what it decides before a run starts, and what it hands the backend.

Everything here is either a pure function or a wiring assertion — no services, no cargo, no models.
The wiring half exists because the three things this module gets wrong are all silent at runtime:
a harness written into the wrong crate, a source surface that admits ``target/``, and a build that
runs unconfined because the default leaked in from a library seam with different callers.
"""

import dataclasses
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest

from composer.cargo import sbf as entry_sbf
from composer.cargo.metadata import CratePackage, LibTarget, RegistrySource, Workspace
from composer.spec.cvlr.reference import SOLANA_V2, generations
from composer.pipeline.ecosystem import RUST_FORBIDDEN_READ, SOLANA
from composer.spec.cvlr import entry, preflight
from composer.spec.cvlr.chains import SOLANA_CVLR, SOROBAN_CVLR
from composer.spec.cvlr.pipeline import CvlrPhase
from composer.pipeline.run_mode import RUN_MODE_ENV, RunMode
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
    """A multi-program workspace needs no second flag: cargo already knows which member owns the
    file the main program was named by. This is the case ``_pick_package`` refuses on its own, and
    the reason a real target (a lending protocol with five programs) does not need ``--package``."""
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
    """``--package`` is for the case where the crate to build is not the one the main program's
    file sits in — a facade program whose logic lives in a sibling, say."""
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
    """Nothing owns the path, so the fallback is the single-library rule — and with two candidates
    that is a refusal, not a pick. The refusal is the whole point: which program is under
    verification is a fact about the engagement."""
    fake_cargo(_workspace(tmp_path, _package(tmp_path, "lending"), _package(tmp_path, "farms")))

    with pytest.raises(preflight.PreflightFailed, match="name the one to verify"):
        await preflight.select_package(
            tmp_path, None, candidates=generations("solana"),
            main_source=tmp_path / "docs" / "notes.md",
        )


@pytest.mark.asyncio
async def test_a_binary_only_owner_is_not_a_verifiable_package(tmp_path, fake_cargo):
    """A member with no library target builds no loadable object, so owning the file does not make
    it the answer — the run falls back, and here that finds the one crate that does have one."""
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
    """The mistake this exists for, priced: ``spl-stake-pool`` is a legal cargo package and an
    impossible Rust identifier, and passing it cost 38 minutes and ~30 heavy-tier calls before
    anyone could tell. It does not fail as a bad argument — the analysis is *ordered* to declare a
    program by this name, cannot, and re-submits against the rejection until the budget stops it."""
    with pytest.raises(ValueError, match="not a Rust identifier") as e:
        entry.parse_main_program("program/src/lib.rs:spl-stake-pool")

    # The message carries the fix, because the person who hit this had no way to see the cause.
    assert "program/src/lib.rs:spl_stake_pool" in str(e.value)


def test_a_valid_identifier_is_returned_with_its_path():
    assert entry.parse_main_program("programs/vault/src/lib.rs:vault") == (
        "programs/vault/src/lib.rs", "vault"
    )
    # A path containing a colon is not a thing here, but the split has to be on the FIRST colon
    # either way: the identifier is the tail.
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
    """``docs/cvlr-backend-plan.md`` §3 item 3. ``SandboxConfig.from_env`` defaults to ``none``,
    which is right for a seam with many callers and wrong for the one that compiles somebody
    else's ``build.rs`` — so this entry point does not use it."""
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
    """``cargo certora-sbf`` is the only prerequisite nothing else touches until the first
    submission: the fast tier is a plain ``cargo check`` and passes without it, so a run missing it
    behaves normally through preflight, analysis, extraction and a full authoring iteration before
    failing at the phase that already cost the money."""
    async def refuse() -> str:
        raise entry_sbf.SbfSubcommandMissing()

    monkeypatch.setattr(entry, "sbf_subcommand_version", refuse)

    with pytest.raises(entry_sbf.SbfSubcommandMissing):
        await _run([str(project), "programs/vault/src/lib.rs:vault"], monkeypatch, wiring)

    assert wiring.kwargs == {}, "services were staged before the toolchain was known to be there"


@pytest.mark.asyncio
async def test_a_property_generation_run_does_not_need_the_build_subcommand(
    project, monkeypatch, wiring
):
    """The mode neither scaffolds nor builds, so a host without ``cargo certora-sbf`` can run it."""
    async def refuse() -> str:
        raise entry_sbf.SbfSubcommandMissing()

    monkeypatch.setattr(entry, "sbf_subcommand_version", refuse)

    await _run(
        [str(project), "programs/vault/src/lib.rs:vault", "--run-mode", "property_generation"],
        monkeypatch, wiring,
    )

    assert wiring.backend is not None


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

    # ``cli_pipeline`` splits ``main_contract`` on the first colon; the identifier half is what the
    # Solana analysis has to name, and the path half is what locates the crate.
    assert args.main_contract.split(":", 1) == ["programs/vault/src/lib.rs", "vault"]
    assert args.system_doc == "design.md"
    assert args.package is None


def test_the_corpora_are_on_by_default():
    """The expensive gate ran with no corpus on purpose — measuring the floor. A CLI run is not the
    floor, and an absent database degrades to no search tools rather than failing."""
    assert entry.build_parser().parse_args(["/proj", "src/lib.rs:p"]).corpus is True


def test_the_design_doc_is_optional():
    assert entry.build_parser().parse_args(["/proj", "src/lib.rs:p"]).system_doc is None


# ---------------------------------------------------------------------------
# What the backend is handed


@dataclasses.dataclass
class _Wiring:
    """What the entry point passed to the staging seam and to the pipeline."""
    kwargs: dict
    backend: object = None
    ecosystem: object = None
    env: object = None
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
    monkeypatch.setattr(entry, "build_layered_source_tools", lambda backends, **kw: backends)
    monkeypatch.setattr(entry, "build_source_tools", lambda basic, *a, **kw: basic)
    monkeypatch.setattr(entry, "make_prover_options", lambda **kw: kw)
    monkeypatch.setattr(
        entry, "PureServiceHost",
        lambda **kw: SimpleNamespace(
            bind_source_tools=lambda tools: {**kw, "source_tools": tools}
        ),
    )
    def fake_corpus_tools(model, *, pinned, chain):
        recorded.pinned = dict(pinned)
        recorded.corpus_chain = chain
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


async def _run(argv: list[str], monkeypatch, wiring: _Wiring, chain=SOLANA_CVLR) -> _Wiring:
    """Drive the executor from parsed args — the seam ``autoprove_executor`` exists for, so a test
    reaches the run without going through ``sys.argv``."""
    args = entry.build_parser().parse_args(argv)
    async with entry.cvlr_executor(args, SimpleNamespace(), chain) as runner:  # type: ignore[arg-type]
        await runner(object())  # type: ignore[arg-type]
    return wiring


@pytest.fixture
def project(tmp_path, fake_cargo):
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
    """A relative ``main_program`` path is resolved against the project root rather than the
    process's working directory. Both readings agree when you run from inside the project; the
    difference is running the CLI from anywhere else, where resolving against the cwd produced a
    path outside the project — and, before ``cli_pipeline`` rejected it, an owning-crate lookup that
    silently found nothing and fell through to the single-library rule."""
    await _run([str(project), "programs/vault/src/lib.rs:vault"], monkeypatch, wiring)

    assert wiring.backend.package == "vault"  # type: ignore[union-attr]
    assert wiring.backend.artifact_store._package_dir == Path("programs/vault")  # type: ignore[union-attr]


@pytest.mark.asyncio
async def test_the_source_surface_is_cargos_not_soliditys(project, monkeypatch, wiring):
    """The exclusion rule is the ecosystem's, and cannot be chosen apart from it: ``cli_pipeline``
    reads ``language.default_forbidden_read`` off the ecosystem it is handed. The Solidity rule
    admits ``target/``, which on a project that has been built once is the largest thing in the
    tree."""
    await _run([str(project), "programs/vault/src/lib.rs:vault"], monkeypatch, wiring)

    assert wiring.ecosystem is SOLANA
    assert SOLANA.language.default_forbidden_read == RUST_FORBIDDEN_READ


@pytest.mark.asyncio
async def test_shared_agents_read_the_project_as_shipped(project, monkeypatch, wiring):
    """The working tree holds whichever unit staged last, so it is no agent's view. A unit's own
    agents read its edits through its overlay; everything else reads the project."""
    await _run([str(project), "programs/vault/src/lib.rs:vault"], monkeypatch, wiring)

    (checkout,) = wiring.env["source_tools"]  # type: ignore[index]
    assert checkout.root == project
    # Re-enumerated per call: preflight scaffolds the project while analysis reads it.
    assert not checkout.cache_listing


@pytest.mark.asyncio
async def test_the_work_directory_is_outside_the_project_and_gone_after_the_run(
    project, monkeypatch, wiring
):
    """The tree is a copy of the project, so inside it the copy would include itself. Nothing in it
    outlives the run: a resumed run rebuilds it from the checkpointed state."""
    await _run([str(project), "programs/vault/src/lib.rs:vault"], monkeypatch, wiring)

    work = wiring.backend.work_dir  # type: ignore[union-attr]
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

    kind, thread = wiring.backend.cex_analysis.namespace  # type: ignore[union-attr]
    assert kind == "cvlr_cex"
    assert thread == wiring.kwargs["thread_id"]


def test_a_threat_model_can_seed_property_extraction():
    """The front half is the ecosystem's and reads a threat model the same way the EVM pipeline
    does; only the flag to hand it one was missing."""
    args = entry.build_parser().parse_args(
        ["/proj", "src/lib.rs:p", "--threat-model", "threats.md"]
    )

    assert args.threat_model == "threats.md"
    assert entry.build_parser().parse_args(["/proj", "src/lib.rs:p"]).threat_model is None


@pytest.mark.asyncio
async def test_the_prover_is_cloud_only(project, monkeypatch, wiring):
    await _run([str(project), "programs/vault/src/lib.rs:vault"], monkeypatch, wiring)

    assert wiring.backend.prover_opts == {"cloud": True, "app": "solana"}  # type: ignore[union-attr]


@pytest.mark.asyncio
async def test_the_corpus_can_be_turned_off(project, monkeypatch, wiring):
    await _run(
        [str(project), "programs/vault/src/lib.rs:vault", "--no-corpus"],
        monkeypatch, wiring,
    )

    # The recipes are not the corpus: they are files in this repo, and they stay. What the flag
    # turns off is the search over an ingested database.
    names = {t.name for t in wiring.env["rag_tools"]}  # type: ignore[index]
    assert names == {"get_cvlr_recipe"}


@pytest.mark.asyncio
async def test_both_corpora_reach_the_researcher_and_neither_reaches_the_author(
    project, monkeypatch, wiring
):
    """The ordering between a generated reference and a hand-written manual is applied once,
    inside the sub-agent, rather than restated in every prompt that could search."""
    await _run([str(project), "programs/vault/src/lib.rs:vault"], monkeypatch, wiring)

    rag_tools = wiring.env["rag_tools"]  # type: ignore[index]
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
    assert wiring.pinned == {c.name: c.documented_version for c in SOLANA_V2.crates()}
    assert wiring.backend.reference.platform == SOLANA_V2.platform


def _soroban_workspace(root: Path, sdk_version: str) -> Workspace:
    """One contract crate linking ``soroban-sdk`` at ``sdk_version``, which selects the line."""
    package = _package(root, "token")
    sdk = CratePackage(
        name="soroban-sdk",
        version=sdk_version,
        manifest_path=root / "vendor" / "soroban-sdk" / "Cargo.toml",
        lib=None,
        features=(),
        source=RegistrySource("registry+https://github.com/rust-lang/crates.io-index"),
    )
    return Workspace(
        root=root,
        target_directory=root / "target",
        members=(package,),
        packages=(package, sdk),
        links={package: (sdk,)},
    )


@pytest.mark.asyncio
async def test_a_soroban_run_pins_the_corpus_label_of_its_line(tmp_path, fake_cargo, monkeypatch, wiring):
    """The Soroban lines are read from commits, and the corpus files each under version and commit
    (`CrateRelease.documented_version`), since 22 and 25 share the version 0.4.0. The run's pin has
    to say the same label, or the corpus shows a Soroban run nothing of its own crates: on Solana
    label and version coincide, so only this line tells the two apart."""
    from composer.spec.cvlr.reference import SOROBAN_V25

    fake_cargo(_soroban_workspace(tmp_path, "25.1.1"))
    await _run([str(tmp_path), "programs/token/src/lib.rs:token"], monkeypatch, wiring, SOROBAN_CVLR)

    assert wiring.pinned == {c.name: c.documented_version for c in SOROBAN_V25.crates()}
    assert wiring.pinned["cvlr-soroban"] == "0.4.0+e69d7ac8cb67"
    assert wiring.pinned["cvlr-soroban"] != SOROBAN_V25.binding.version
    assert wiring.corpus_chain == "soroban"


@pytest.mark.asyncio
async def test_turning_the_corpus_off_takes_the_researcher_with_it(project, monkeypatch, wiring):
    # A researcher with no corpus can only answer from recall, which is the failure the corpus
    # exists to prevent — so `none` means no search rather than an unsourced sub-agent.
    await _run(
        [str(project), "programs/vault/src/lib.rs:vault", "--no-corpus"],
        monkeypatch, wiring,
    )
    rag_tools = wiring.env["rag_tools"]  # type: ignore[index]
    assert not any(isinstance(t, tuple) and t[0] == "researcher" for t in rag_tools)


@pytest.mark.asyncio
async def test_a_bad_package_fails_before_any_service_starts(project, monkeypatch, wiring):
    """The selection happens outside ``cli_pipeline``, so a usage error costs nothing — no
    Postgres, no models, and no partial analysis agent."""
    args = entry.build_parser().parse_args(
        [str(project), "programs/vault/src/lib.rs:vault", "--package", "typo"]
    )

    with pytest.raises(preflight.PreflightFailed) as refused:
        async with entry.cvlr_executor(args, SimpleNamespace(), SOLANA_CVLR):  # type: ignore[arg-type]
            pass

    assert wiring.kwargs == {}
    # And it still leaves a report, saying why: the run's only output a consumer reads.
    report = AutoProverReport.model_validate_json(
        (project / CVLR_REPORT_DIR / "report.json").read_text()
    )
    assert report.run_failure == Refused(message=str(refused.value))
    assert report.contract_name == "vault"


@pytest.mark.asyncio
async def test_the_run_is_comprehensive_unless_asked(project, monkeypatch, wiring):
    monkeypatch.delenv(RUN_MODE_ENV, raising=False)
    recorded = await _run([str(project), "programs/vault/src/lib.rs:vault"], monkeypatch, wiring)
    assert recorded.kwargs["run_mode"] is RunMode.COMPREHENSIVE


@pytest.mark.asyncio
async def test_the_run_mode_flag_reaches_the_pipeline(project, monkeypatch, wiring):
    monkeypatch.delenv(RUN_MODE_ENV, raising=False)
    recorded = await _run(
        [str(project), "programs/vault/src/lib.rs:vault", "--run-mode", "prioritized"], monkeypatch, wiring
    )
    assert recorded.kwargs["run_mode"] is RunMode.PRIORITIZED


@pytest.mark.asyncio
async def test_the_cloud_sets_the_run_mode_from_the_environment(project, monkeypatch, wiring):
    # The AIAutoProver wrapper calls this entry point in-process, so the Batch job's env var is
    # the route by which the dashboard's choice arrives.
    monkeypatch.setenv(RUN_MODE_ENV, "prioritized")
    recorded = await _run([str(project), "programs/vault/src/lib.rs:vault"], monkeypatch, wiring)
    assert recorded.kwargs["run_mode"] is RunMode.PRIORITIZED


@pytest.mark.asyncio
async def test_property_generation_reaches_the_pipeline(project, monkeypatch, wiring):
    monkeypatch.setenv(RUN_MODE_ENV, "property_generation")
    recorded = await _run([str(project), "programs/vault/src/lib.rs:vault"], monkeypatch, wiring)
    assert recorded.kwargs["run_mode"] is RunMode.PROPERTY_GENERATION


@pytest.mark.asyncio
async def test_a_mode_cvlr_does_not_implement_fails_before_anything_is_staged(
    project, monkeypatch, wiring,
):
    monkeypatch.setenv(RUN_MODE_ENV, "evaluate")
    with pytest.raises(
        ValueError, match="Expected one of: comprehensive, prioritized, property_generation\\."
    ):
        await _run([str(project), "programs/vault/src/lib.rs:vault"], monkeypatch, wiring)
    assert wiring.kwargs == {}
