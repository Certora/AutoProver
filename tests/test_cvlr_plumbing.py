"""CVLR metadata and the prover conf, with no toolchain, network, or LLM.

Nothing here shells out to cargo or submits a job. What is checked is the parse of
``cargo metadata`` and ``Cargo.toml``, the conf a tunable conf renders to and the keys one
submission adds, the argument vector a build is given, and the build script handed to the prover.
``tests/test_cvlr_end_to_end.py`` submits a real build and compares the verdicts against a
checked-in file. It is ``expensive``.
"""

import asyncio
import json
import shutil
import stat
import subprocess
import sys
import time
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest
from langgraph.store.memory import InMemoryStore

from composer.cargo.manifest import (
    Dependency,
    ExtendArray,
    MalformedManifest,
    ManifestConflict,
    ManifestEditor,
    parse_manifest,
)
from composer.cargo import metadata
from composer.cargo.metadata import (
    CargoFailed,
    CargoMetadataJson,
    CargoTimedOut,
    CratePackage,
    GitBranch,
    GitRev,
    GitSource,
    GitTag,
    RegistrySource,
    UnreadableMetadata,
    Workspace,
    parse_metadata,
)
from composer.prover import conf as prover_conf
from composer.spec.cvlr import conf as cvlr_conf
from composer.spec.cvlr.crates import Absent, CvlrSources
from composer.spec.cvlr.reference import SOLANA_V2
from composer.cargo.sbf import (
    BUILD_TIMEOUT_ENV,
    DEFAULT_BUILD_TIMEOUT_S,
    MalformedBuildManifest,
    PlatformToolsMissing,
    SBF_TARGET,
    Built,
    build_command_path,
    parse_manifest as parse_build_manifest,
    platform_tools_cargos,
    resolved_build_timeout_s,
    SbfBuild,
    sbf_check,
    write_build_script,
)
from composer.cargo.session import CargoSession, CompileFailed, CrossCheck
from composer.diagnostics.timing import (
    RunSummary,
    install_run_summary,
    set_current_task_id,
)
from composer.sandbox.config import SandboxConfig
from composer.spec.cvlr.prover import Submission, write_submission
from composer.prover.accounting import RunAccounting
from composer.spec.cvlr.verify import BuildPermit, CexAnalysis, _CaptureCallbacks
from composer.spec.source.cex_capture import CexAnalysisStore


# --------------------------------------------------------------------------------------------
# cargo metadata
# --------------------------------------------------------------------------------------------

#: A two-member workspace with one published dependency, in cargo's own shape. Hand-written rather
#: than recorded so that every field this codebase reads is visible in the test that reads it.
_METADATA = {
    "workspace_root": "/w",
    "target_directory": "/w/target",
    "workspace_members": ["path+file:///w/programs/lend#0.1.0", "path+file:///w#0.1.0"],
    "packages": [
        {
            "id": "path+file:///w/programs/lend#0.1.0",
            "name": "example-lending",
            "version": "0.1.0",
            "manifest_path": "/w/programs/lend/Cargo.toml",
            "source": None,
            "features": {"certora": [], "no-entrypoint": []},
            "targets": [
                {
                    "name": "example_lending",
                    "kind": ["cdylib"],
                    "crate_types": ["cdylib"],
                    "src_path": "/w/programs/lending/src/lib.rs",
                },
                {
                    "name": "bench",
                    "kind": ["bench"],
                    "crate_types": ["bin"],
                    "src_path": "/w/programs/lending/benches/b.rs",
                },
            ],
        },
        {
            "id": "path+file:///w#0.1.0",
            "name": "workspace-root-crate",
            "version": "0.1.0",
            "manifest_path": "/w/Cargo.toml",
            "source": None,
            "features": {},
            "targets": [{"name": "root", "kind": ["lib"], "crate_types": ["lib"], "src_path": "/w/src/lib.rs"}],
        },
        {
            "id": "registry+https://github.com/rust-lang/crates.io-index#cvlr@0.6.6",
            "name": "cvlr",
            "version": "0.6.6",
            "manifest_path": "/home/u/.cargo/registry/src/idx/cvlr-0.6.6/Cargo.toml",
            "source": "registry+https://github.com/rust-lang/crates.io-index",
            "features": {},
            "targets": [{"name": "cvlr", "kind": ["lib"], "crate_types": ["lib"], "src_path": "/reg/cvlr/src/lib.rs"}],
        },
        {
            "id": "registry+https://github.com/rust-lang/crates.io-index#cvlr-log@0.6.6",
            "name": "cvlr-log",
            "version": "0.6.6",
            "manifest_path": "/home/u/.cargo/registry/src/idx/cvlr-log-0.6.6/Cargo.toml",
            "source": "registry+https://github.com/rust-lang/crates.io-index",
            "features": {},
            "targets": [{"name": "cvlr_log", "kind": ["lib"], "crate_types": ["lib"], "src_path": "/reg/cvlr-log/src/lib.rs"}],
        },
    ],
}


def _workspace(payload: dict) -> Workspace:
    return parse_metadata(CargoMetadataJson.model_validate(payload))


def test_the_lib_target_is_the_one_an_artifact_is_named_after():
    """A package's bench and bin targets are not what a verification build produces."""
    lend = _workspace(_METADATA).member("example-lending")
    assert lend is not None
    assert lend.lib is not None
    assert lend.lib.name == "example_lending"
    assert lend.lib.artifact_stem == "example_lending"


def test_a_dash_in_a_lib_name_becomes_an_underscore_in_the_artifact():
    """Cargo names the file after the target with ``-`` normalized, and the ``.so`` path in the
    build manifest follows that, not the package name."""
    payload = json.loads(json.dumps(_METADATA))
    payload["packages"][0]["targets"][0]["name"] = "example-lending"
    lend = _workspace(payload).member("example-lending")
    assert lend is not None and lend.lib is not None
    assert lend.lib.artifact_stem == "example_lending"


def test_an_older_cargo_that_reports_only_kind_still_names_the_lib_target():
    payload = json.loads(json.dumps(_METADATA))
    del payload["packages"][0]["targets"][0]["crate_types"]
    payload["packages"][0]["targets"][0]["kind"] = ["cdylib"]
    lend = _workspace(payload).member("example-lending")
    assert lend is not None and lend.lib is not None
    assert lend.lib.builds_shared_object


def _registry_package(name: str) -> dict:
    return {
        "id": f"registry+https://github.com/rust-lang/crates.io-index#{name}@0.1.0",
        "name": name,
        "version": "0.1.0",
        "manifest_path": f"/home/u/.cargo/registry/src/idx/{name}-0.1.0/Cargo.toml",
        "source": "registry+https://github.com/rust-lang/crates.io-index",
        "features": {},
        "targets": [{"name": name, "kind": ["lib"], "crate_types": ["lib"], "src_path": f"/reg/{name}/src/lib.rs"}],
    }


def test_the_linked_graph_follows_normal_dependencies_only():
    """A dev or build dependency is never linked into the library, and neither is what another
    member depends on. A normal dependency of a normal dependency is."""
    lend, root, cvlr, log = (p["id"] for p in _METADATA["packages"])
    payload = json.loads(json.dumps(_METADATA))
    transitive, dev_only = (_registry_package(name) for name in ("cvlr-asserts", "dev-helper"))
    payload["packages"].extend((transitive, dev_only))
    payload["resolve"] = {
        "nodes": [
            {"id": lend, "deps": [
                {"pkg": cvlr, "dep_kinds": [{"kind": None}]},
                {"pkg": dev_only["id"], "dep_kinds": [{"kind": "dev"}]},
            ]},
            {"id": cvlr, "deps": [
                {"pkg": transitive["id"], "dep_kinds": [{"kind": None}]},
                {"pkg": log, "dep_kinds": [{"kind": "build"}]},
            ]},
            {"id": root, "deps": [{"pkg": log, "dep_kinds": [{"kind": None}]}]},
        ]
    }
    workspace = _workspace(payload)
    lending = workspace.member("example-lending")
    assert lending is not None
    assert [p.name for p in workspace.linked_into(lending)] == [
        "example-lending", "cvlr", "cvlr-asserts",
    ]


def test_a_git_source_is_split_into_repository_reference_and_commit():
    source = GitSource.parse(
        "git+https://github.com/Certora/anchor.git?branch=certora-v0.31.1#3ebe7595"
    )
    assert source.repository == "https://github.com/Certora/anchor.git"
    assert source.reference == GitBranch("certora-v0.31.1")
    assert source.commit == "3ebe7595"


@pytest.mark.parametrize(
    ("query", "reference"),
    [("?tag=v1", GitTag("v1")), ("?rev=abc", GitRev("abc")), ("", None)],
    ids=["tag", "rev", "default-branch"],
)
def test_every_git_reference_cargo_spells_is_recognized(query, reference):
    source = GitSource.parse(f"git+https://github.com/o/r{query}#deadbeef")
    assert source.reference == reference
    assert source.repository == "https://github.com/o/r"


def test_one_repository_is_recognized_across_its_spellings():
    source = GitSource.parse("git+ssh://git@github.com/Certora/Anchor#3ebe7595")
    assert source.is_from("https://github.com/certora/anchor.git")
    assert source.is_from("https://github.com/Certora/anchor/")


def test_a_repository_whose_name_extends_another_is_a_different_repository():
    source = GitSource.parse("git+https://github.com/Certora/anchor-extras.git#3ebe7595")
    assert not source.is_from("https://github.com/Certora/anchor.git")


def test_the_owning_crate_is_the_deepest_one_containing_the_file():
    """A workspace whose root is itself a package contains every nested crate's files too, so the
    shallow match is always available and always wrong."""
    workspace = _workspace(_METADATA)
    owner = workspace.owning(Path("/w/programs/lend/src/lib.rs"))
    assert owner is not None and owner.name == "example-lending"


def test_a_file_in_no_member_has_no_owning_crate():
    workspace = _workspace(_METADATA)
    assert workspace.owning(Path("/elsewhere/src/lib.rs")) is None


def test_a_crate_family_is_recognized_by_name():
    """``cvlr`` does not declare its family anywhere; the helper crates come in as ordinary
    dependencies, and an agent asking what a macro expands to needs all of them."""
    workspace = _workspace(_METADATA)
    assert [c.name for c in workspace.family("cvlr")] == ["cvlr", "cvlr-log"]


def test_a_published_dependency_is_distinguished_from_a_workspace_member():
    workspace = _workspace(_METADATA)
    (cvlr,) = workspace.resolved("cvlr")
    (lend,) = workspace.resolved("example-lending")
    assert not cvlr.is_local
    assert lend.is_local


def test_every_copy_of_a_crate_the_graph_resolves_twice_is_reported():
    """A graph holds two releases of one crate when dependents require incompatible ones. A lookup
    that returned the first would answer about whichever copy cargo happened to list first."""
    payload = json.loads(json.dumps(_METADATA))
    older = json.loads(json.dumps(payload["packages"][2]))
    older.update(id=f"{older['source']}#cvlr@0.4.1", version="0.4.1")
    payload["packages"].append(older)
    assert [c.version for c in _workspace(payload).resolved("cvlr")] == ["0.6.6", "0.4.1"]


def _cargo_answers(monkeypatch, answer):
    """``cargo metadata`` as a stub: ``answer`` is returned, or raised if it is an exception."""

    def run(args, **_kwargs):
        if isinstance(answer, BaseException):
            raise answer
        return answer

    monkeypatch.setattr(metadata.shutil, "which", lambda _name: "/usr/bin/cargo")
    monkeypatch.setattr(metadata, "project_toolchain", lambda _directory: None)
    monkeypatch.setattr(metadata.subprocess, "run", run)


@pytest.mark.asyncio
async def test_a_failed_cargo_metadata_carries_cargos_explanation(monkeypatch):
    stderr = (
        "error: failed to parse manifest at `/w/Cargo.toml`\n\nCaused by:\n  TOML parse error\n"
    )
    _cargo_answers(monkeypatch, subprocess.CompletedProcess([], 101, stdout="", stderr=stderr))
    failure = await Workspace.read(Path("/w"))
    assert failure == CargoFailed(stderr)
    assert failure.describe().startswith("error: failed to parse manifest")


@pytest.mark.asyncio
async def test_a_cargo_metadata_that_runs_out_of_time_says_so(monkeypatch):
    _cargo_answers(monkeypatch, subprocess.TimeoutExpired(["cargo"], 7))
    assert await Workspace.read(Path("/w"), timeout_s=7) == CargoTimedOut(7)


@pytest.mark.asyncio
async def test_cargo_output_that_does_not_validate_is_a_failure_not_an_exception(monkeypatch):
    _cargo_answers(monkeypatch, subprocess.CompletedProcess([], 0, stdout="{}", stderr=""))
    failure = await Workspace.read(Path("/w"))
    assert isinstance(failure, UnreadableMetadata)
    assert "packages" in failure.describe()


# --------------------------------------------------------------------------------------------
# Cargo.toml
# --------------------------------------------------------------------------------------------


def test_a_bare_version_string_is_a_version_requirement():
    """``foo = "1.0"`` is cargo's shorthand for ``foo = { version = "1.0" }``; a reader that kept
    the two apart would have to handle both at every use."""
    manifest = parse_manifest(
        '[dependencies]\ncvlr = "=0.6.1"\nlocal = { path = "../local", version = "0.1" }\n'
    )
    assert manifest.dependencies["cvlr"] == Dependency(version="=0.6.1")
    assert manifest.dependencies["local"] == Dependency(path="../local", version="0.1")


def test_the_certora_metadata_table_is_read_as_present_or_absent():
    assert parse_manifest('[package]\nname = "p"\n').certora_metadata is None
    assert parse_manifest("[workspace]\n").certora_metadata is None
    other_tool = '[package]\nname = "p"\n\n[package.metadata.docs.rs]\nall-features = true\n'
    assert parse_manifest(other_tool).certora_metadata is None
    declared = '[package]\nname = "p"\n\n[package.metadata.certora]\nsources = ["src/**/*.rs"]\n'
    assert parse_manifest(declared).certora_metadata is not None


def test_an_empty_workspace_table_still_makes_a_workspace_root():
    assert parse_manifest("[workspace]\n").workspace is not None
    assert parse_manifest('[package]\nname = "p"\n').workspace is None


@pytest.mark.parametrize(
    "text",
    [
        "[dependencies\nnot toml",
        '[features]\ncertora = "dep:cvlr"\n',
        "[dependencies]\ncvlr = 6\n",
    ],
    ids=["unparseable", "feature-not-a-list", "dependency-not-a-spec"],
)
def test_a_manifest_cargo_would_refuse_is_malformed(text):
    with pytest.raises(MalformedManifest):
        parse_manifest(text)


# --------------------------------------------------------------------------------------------
# CVLR source resolution
# --------------------------------------------------------------------------------------------


def test_the_resolved_cvlr_crates_are_the_family_the_build_pulled_in():
    """``cvlr`` is a facade — ``cvlr_assert!`` expands in ``cvlr-asserts`` — so the family is what
    matters and it is recognized by name rather than declared anywhere."""
    sources = CvlrSources.of(_workspace(_METADATA))
    assert [(c.name, c.version) for c in sources.crates] == [("cvlr", "0.6.6"), ("cvlr-log", "0.6.6")]




def test_two_copies_of_one_version_are_ordered_the_same_whatever_order_cargo_lists_them():
    """A registry release and a git checkout of it both resolve as ``cvlr 0.6.6``."""
    registry = CratePackage(
        name="cvlr",
        version="0.6.6",
        manifest_path=Path("/home/u/.cargo/registry/src/idx/cvlr-0.6.6/Cargo.toml"),
        lib=None,
        features=(),
        source=RegistrySource("registry+https://github.com/rust-lang/crates.io-index"),
    )
    checkout = replace(
        registry,
        manifest_path=Path("/home/u/.cargo/git/checkouts/cvlr-1a2b/3c4d/cvlr/Cargo.toml"),
        source=GitSource.parse("git+https://github.com/Certora/cvlr.git?branch=main#3c4d5e6f"),
    )
    orders = [
        CvlrSources.of(
            Workspace(root=Path("/p"), target_directory=Path("/p/target"), members=(), packages=p)
        ).crates
        for p in ((registry, checkout), (checkout, registry))
    ]
    assert orders[0] == orders[1]


def test_a_project_on_the_reference_core_but_without_the_chain_crate_reports_that_gap():
    """Two different statements, and only one of them stops a run: an old ``cvlr-solana`` and no
    ``cvlr-solana`` at all. They are separate types so a caller cannot conflate them."""
    sources = CvlrSources.of(_workspace(_METADATA))
    gaps = {g.crate: g for g in sources.gaps(SOLANA_V2)}
    assert "cvlr" not in gaps, "the fixture pins the reference core, so it is not a gap"
    assert isinstance(gaps["cvlr-solana"], Absent)
    assert "is not a dependency of this project" in gaps["cvlr-solana"].describe()
    assert sources.mismatched(SOLANA_V2) == (), "absence is not something to refuse over"


def test_an_older_cvlr_than_the_pin_is_a_mismatch_that_stops_the_run():
    payload = json.loads(json.dumps(_METADATA))
    payload["packages"][2]["version"] = "0.4.1"
    sources = CvlrSources.of(_workspace(payload))
    mismatched = {g.crate: g for g in sources.mismatched(SOLANA_V2)}
    assert mismatched["cvlr"].resolved == "0.4.1"
    assert mismatched["cvlr"].reference == "0.6.6"


def test_an_older_cvlr_beside_the_pinned_one_is_still_a_mismatch():
    payload = json.loads(json.dumps(_METADATA))
    older = json.loads(json.dumps(payload["packages"][2]))
    older.update(id=f"{older['source']}#cvlr@0.4.1", version="0.4.1")
    payload["packages"].append(older)
    (mismatch,) = CvlrSources.of(_workspace(payload)).mismatched(SOLANA_V2)
    assert (mismatch.crate, mismatch.resolved) == ("cvlr", "0.4.1")


# --------------------------------------------------------------------------------------------
# the conf
# --------------------------------------------------------------------------------------------


def test_loops_are_bounded_soundly_and_the_bound_is_raised_instead():
    """``optimistic_loop`` assumes loops halt instead of proving it, so a violation that needs
    more iterations is not found. Bound the inputs that set the trip count, or edit the loop,
    before raising ``loop_iter``."""
    conf = cvlr_conf.tunable_conf(cvlr_conf.TunableConf())
    assert conf["optimistic_loop"] is False
    assert conf["loop_iter"] == "2"


def test_the_base_enables_no_optimistic_solana_flags():
    """None of the ``-solanaOptimistic*`` flags. They are unsound, and they do not fix the [3308]
    they were meant to."""
    flags = cvlr_conf.tunable_conf(cvlr_conf.TunableConf())["prover_args"]
    assert not [f for f in flags if f.startswith("-solanaOptimistic")]


def test_the_base_models_top_bit_constants_soundly():
    """Without ``-solanaTACSoundSignedMath`` no ``u64`` can equal ``u64::MAX`` (upstream-defects P11),
    so a program's sentinel branches are never taken."""
    flags = cvlr_conf.tunable_conf(cvlr_conf.TunableConf())["prover_args"]
    assert "-solanaTACSoundSignedMath true" in flags


def test_the_base_lets_unresolved_calls_write_what_their_arguments_reach():
    """Without ``-solanaHavocUnresolvedCalls`` an unresolved call writes nothing, so a rule that reads
    what it would have written passes on the old contents (Squads: a sort that wrote nothing)."""
    flags = cvlr_conf.tunable_conf(cvlr_conf.TunableConf())["prover_args"]
    assert "-solanaHavocUnresolvedCalls true" in flags


def test_the_base_raises_the_tac_heap_bound():
    """The default 32 KB TAC heap is overflowed by a large Anchor program's rules (upstream-defects
    P17)."""
    flags = cvlr_conf.tunable_conf(cvlr_conf.TunableConf())["prover_args"]
    assert "-solanaHeapSize 1048576" in flags


def test_the_master_prover_pin_is_still_tracked_as_a_ship_blocker():
    """``prover_version: master`` is for development only. This fails once the pin is removed, so
    whoever removes it also closes cvlr-todo U25."""
    from pathlib import Path

    conf = cvlr_conf.tunable_conf(cvlr_conf.TunableConf())
    todo = (Path(__file__).parent.parent / "docs" / "cvlr-todo.md").read_text()
    assert conf.get("prover_version") == "master"
    assert "**U25. Ship blocker: the Solana conf pins `prover_version: master`.**" in todo


def test_every_conf_checks_vacuity():
    """With ``rule_sanity`` off, a [3308] inside the generated vacuity rule is reported as
    verified. No setting turns it off."""
    for tunable in (
        cvlr_conf.TunableConf(),
        cvlr_conf.TunableConf(loop_iter=5, optimistic_loop=cvlr_conf.OptimisticLoop(why="w")),
    ):
        assert cvlr_conf.tunable_conf(tunable)["rule_sanity"] == "basic"


def test_the_loop_bound_is_written_the_way_a_conf_spells_an_integer():
    assert cvlr_conf.tunable_conf(cvlr_conf.TunableConf(loop_iter=4))["loop_iter"] == "4"


def test_a_conf_change_invalidates_a_stamp_earned_before_it():
    """A verdict under one loop bound, or with loops assumed to finish, is not a verdict under
    another."""
    default = cvlr_conf.conf_history(cvlr_conf.TunableConf())
    assert default != cvlr_conf.conf_history(cvlr_conf.TunableConf(loop_iter=3))
    optimistic = cvlr_conf.TunableConf(optimistic_loop=cvlr_conf.OptimisticLoop(why="w"))
    assert default != cvlr_conf.conf_history(optimistic)
    assert default == cvlr_conf.conf_history(cvlr_conf.TunableConf())


# ---------------------------------------------------------------------------------------------
# One submission's keys


def _submission(**kwargs) -> dict:
    return cvlr_conf.solana_conf(
        cvlr_conf.TunableConf(),
        cvlr_conf.RunOverlay(build_script=Path("/submission/confined_build.py"), **kwargs),
    )


def test_the_run_names_the_build_script():
    assert _submission()["build_script"] == "/submission/confined_build.py"


def test_the_message_is_reduced_to_what_the_prover_accepts():
    assert _submission(msg="Deposit & Balance")["msg"] == "Deposit Balance"


def test_selecting_rules_names_them():
    assert _submission(rules=prover_conf.SelectRules(("rule_vacuous",)))["rule"] == ["rule_vacuous"]


def test_inheriting_rules_checks_every_rule():
    assert "rule" not in _submission()


def test_the_env_files_are_left_for_the_build_manifest_to_supply():
    """``cargo certora-sbf`` reads them from ``[package.metadata.certora]``, and the prover
    applies that only when the conf has none."""
    conf = _submission()
    assert "solana_inlining" not in conf and "solana_summaries" not in conf


def test_a_group_id_puts_the_job_in_that_group():
    group = "8d9b7c1e-2f4a-4b6e-9c3d-1a2b3c4d5e6f"
    assert _submission(group_id=group)["group_id"] == group


def test_without_a_group_id_the_conf_names_none():
    assert "group_id" not in _submission()


def test_a_units_summary_file_is_named_when_the_run_passes_one():
    conf = _submission(summaries=(Path("envs/cvlr_summaries_vault.txt"),))
    assert conf["solana_summaries"] == ["envs/cvlr_summaries_vault.txt"]


def test_rewording_the_reason_for_optimistic_loop_keeps_the_stamp():
    """Rewording the ``optimistic_loop`` account does not change the conf history.

    The account is not part of the conf.
    """
    first = cvlr_conf.TunableConf(optimistic_loop=cvlr_conf.OptimisticLoop(why="first reason"))
    second = cvlr_conf.TunableConf(optimistic_loop=cvlr_conf.OptimisticLoop(why="second"))
    assert cvlr_conf.conf_history(first) == cvlr_conf.conf_history(second)


def test_the_build_warms_with_the_cargo_it_will_actually_run(tmp_path):
    """Both platform-tools flavours, when the ``cargo`` binary is present.

    The tool picks which one runs.
    """
    for flavour in ("platform-tools-certora", "platform-tools"):
        binary = tmp_path / "v1.43" / flavour / "rust" / "bin" / "cargo"
        binary.parent.mkdir(parents=True)
        binary.write_text("#!/bin/sh\n")

    found = platform_tools_cargos("v1.43", root=tmp_path)

    assert [p.parent.parent.parent.name for p in found] == [
        "platform-tools-certora", "platform-tools"
    ], "both flavours, when the cargo binary is present"


def test_a_version_with_no_toolchain_yields_nothing_to_warm(tmp_path):
    """No binaries means nothing to fetch.

    An unconfined build can still fetch. A confined build already fails in
    :class:`composer.cargo.sbf.PlatformToolsMissing` when the toolchain
    directory is missing.
    """
    assert platform_tools_cargos("v1.43", root=tmp_path) == ()


def test_a_directory_without_the_binary_is_not_offered(tmp_path):
    """A toolchain directory with no ``cargo`` binary is skipped.

    Fetching that path would fail, and the failure would look like a problem
    in the project.
    """
    (tmp_path / "v1.43" / "platform-tools" / "rust" / "bin").mkdir(parents=True)

    assert platform_tools_cargos("v1.43", root=tmp_path) == ()


def _platform_tools(root: Path, version: str, flavour: str) -> Path:
    tools = root / version / flavour
    (tools / "rust" / "bin").mkdir(parents=True)
    (tools / "rust" / "bin" / "cargo").touch()
    return tools


def _tools_of(check: CrossCheck, tools: Path) -> None:
    """The check's cargo, compiler, and C tools are the ones in ``tools``, and it builds the
    chain's target in the chain's profile."""
    llvm = tools / "llvm" / "bin"
    assert check.cargo == tools / "rust" / "bin" / "cargo"
    assert check.args == ("--release", "--target", SBF_TARGET)
    assert check.env == {
        "RUSTC": str(tools / "rust" / "bin" / "rustc"),
        "CC": str(llvm / "clang"),
        "AR": str(llvm / "llvm-ar"),
        "OBJDUMP": str(llvm / "llvm-objdump"),
        "OBJCOPY": str(llvm / "llvm-objcopy"),
    }


def test_the_sbf_check_uses_the_platform_tools_flavour_that_has_cargo(tmp_path):
    """v1.53's certora tree is used when it has a cargo. The plain tree is used when that cargo is
    absent. The compiler and the C tools come from the same tree. A build script that reruns when
    ``CC`` changes would rebuild, along with every crate that depends on it, each time check and
    build alternate in one target directory."""
    certora = _platform_tools(tmp_path, "v1.53", "platform-tools-certora")
    plain = _platform_tools(tmp_path, "v1.53", "platform-tools")
    _tools_of(sbf_check("v1.53", root=tmp_path), certora)

    certora.joinpath("rust/bin/cargo").unlink()
    _tools_of(sbf_check("v1.53", root=tmp_path), plain)


def test_the_sbf_check_without_platform_tools_says_which_version(tmp_path):
    (tmp_path / "v1.53" / "platform-tools-certora").mkdir(parents=True)
    with pytest.raises(PlatformToolsMissing, match="v1.53"):
        sbf_check("v1.53", root=tmp_path)


@pytest.mark.asyncio
async def test_a_session_checks_and_warms_with_the_cargo_its_check_runs(tmp_path, monkeypatch):
    """Warm fills the cache of the cargo the check runs, and the check's compiler joins the
    toolchain env."""
    check = CrossCheck(cargo=Path("/pt/cargo"), args=("--target", "t"), env={"RUSTC": "/pt/rustc"})
    session = CargoSession(
        workdir=tmp_path, sandbox=SandboxConfig(provider="none"), toolchain="1.90.0",
        check_with=check,
    )
    calls: list[tuple[str, list[str], dict | None]] = []

    async def record(program, args, files, **kwargs):
        from composer.sandbox.command import CommandResult

        calls.append((program, args, kwargs.get("env_overlay")))
        return CommandResult(exit_code=0, stdout="", stderr="")

    monkeypatch.setattr("composer.cargo.session.run_local_command", record)
    await session.warm()
    await session.check(features=("certora",))

    (warm_program, warm_args, _), (program, args, env) = calls
    assert warm_program == program == "/pt/cargo"
    assert warm_args[0] == "fetch"
    assert args[:5] == [
        "check",
        "--quiet",
        "--message-format=json-render-diagnostics",
        "--target",
        "t",
    ]
    assert env == {"RUSTUP_TOOLCHAIN": "1.90.0", "RUSTUP_AUTO_INSTALL": "0", "RUSTC": "/pt/rustc"}
    assert session.already_warmed("/pt/cargo") and not session.already_warmed("cargo")


@pytest.mark.asyncio
@pytest.mark.skipif(shutil.which("cargo") is None, reason="cargo is not installed")
async def test_a_check_by_manifest_checks_that_package_and_not_the_default_members(tmp_path):
    """The program is the workspace's root package and ``default-members`` names another one. The
    directory's name has characters a URL would escape, because cargo names the package by one."""
    root = tmp_path / "my @(c++) program"
    for directory, name, body in (
        (root, "vault", 'compile_error!("vault was checked");'),
        (root / "other", "other", ""),
    ):
        (directory / "src").mkdir(parents=True)
        (directory / "Cargo.toml").write_text(
            f'[package]\nname = "{name}"\nversion = "0.1.0"\nedition = "2021"\n'
        )
        (directory / "src" / "lib.rs").write_text(body)
    with (root / "Cargo.toml").open("a") as manifest:
        manifest.write('[workspace]\nmembers = ["other"]\ndefault-members = ["other"]\n')
    session = CargoSession(workdir=root, sandbox=SandboxConfig(provider="none"))
    await session.warm()

    vault = await session.check(manifest_dir=Path("."))
    other = await session.check(manifest_dir=Path("other"))

    assert isinstance(vault.verdict, CompileFailed)
    assert "vault was checked" in vault.verdict.diagnostics
    assert other.ok


@pytest.mark.asyncio
@pytest.mark.skipif(shutil.which("cargo") is None, reason="cargo is not installed")
async def test_a_check_of_a_manifest_that_does_not_parse_reports_cargos_error(tmp_path):
    (tmp_path / "Cargo.toml").write_text("[package\n")
    session = CargoSession(workdir=tmp_path, sandbox=SandboxConfig(provider="none"))

    run = await session.check(manifest_dir=Path("."))

    assert isinstance(run.verdict, CompileFailed)
    assert "Cargo.toml" in run.verdict.diagnostics


def test_warming_is_tracked_per_binary_not_per_session(tmp_path):
    """Two cargos do not share a git cache. One of them being warm says nothing about the other."""
    session = CargoSession(workdir=tmp_path, sandbox=SandboxConfig())

    assert not session.already_warmed("/tools/v1.43/rust/bin/cargo")
    session._warmed.add("/tools/v1.43/rust/bin/cargo")

    assert session.already_warmed("/tools/v1.43/rust/bin/cargo")
    assert not session.already_warmed("cargo"), "the host cargo is a separate cache"


def test_the_certora_feature_is_the_default():
    assert Submission(manifest_path=Path("/w/C.toml"), stem="unit", msg="unit").features == ("certora",)


def _build(**overrides) -> SbfBuild:
    return replace(
        SbfBuild(manifest_path=Path("/w/Cargo.toml")),
        **overrides,
    )


def test_the_build_never_touches_rustup():
    """``cargo certora-sbf`` links a rustup toolchain on each build and writes
    ``RUSTUP_HOME``. That directory is read-only under confinement, and the
    failure names neither rustup nor the sandbox."""
    assert "--no-rustup" in _build().argv()


def test_the_build_names_the_platform_tools_root(monkeypatch):
    """The launcher drops ``$CERTORA_PLATFORM_TOOLS_ROOT``, so a root the tool would not find by
    default reaches it only on the command line."""
    from composer.cargo import sbf

    root = Path("/opt/autoprove/solana")
    monkeypatch.setattr(sbf, "PLATFORM_TOOLS_ROOT", root)
    argv = _build().argv()
    assert argv[argv.index("--platform-tools-root") + 1] == str(root)


class TestResolvedBuildTimeout:
    def test_unset_returns_default(self, monkeypatch):
        monkeypatch.delenv(BUILD_TIMEOUT_ENV, raising=False)
        assert resolved_build_timeout_s() == DEFAULT_BUILD_TIMEOUT_S

    def test_integer_env_value_used(self, monkeypatch):
        monkeypatch.setenv(BUILD_TIMEOUT_ENV, "600")
        assert resolved_build_timeout_s() == 600

    def test_non_integer_falls_back_to_default(self, monkeypatch):
        monkeypatch.setenv(BUILD_TIMEOUT_ENV, "not-a-number")
        assert resolved_build_timeout_s() == DEFAULT_BUILD_TIMEOUT_S


def test_features_reach_the_build_as_one_space_separated_value():
    argv = _build(features=("certora", "mocks")).argv()
    assert argv[argv.index("--features") + 1] == "certora mocks"


def test_a_manifest_missing_what_the_prover_requires_is_rejected_here():
    """A missing key fails here. At submission time the same gap is a
    ``CertoraUserInputError`` from a run that has already started."""
    with pytest.raises(MalformedBuildManifest) as rejected:
        parse_build_manifest(json.dumps({"success": True, "project_directory": "/w", "sources": []}))
    assert "executables" in str(rejected.value.__cause__)


def test_a_build_that_reports_failure_is_not_read_as_a_manifest():
    with pytest.raises(MalformedBuildManifest) as rejected:
        parse_build_manifest(
            json.dumps(
                {"success": False, "project_directory": "/w", "sources": [], "executables": "x.so"}
            )
        )
    assert "success" in str(rejected.value.__cause__)


def test_a_build_that_printed_no_json_is_rejected():
    with pytest.raises(MalformedBuildManifest) as rejected:
        parse_build_manifest("error: could not compile `first_example`")
    assert "Invalid JSON" in str(rejected.value.__cause__)


_VALID = {"success": True, "project_directory": "/w", "sources": [], "executables": "x.so"}


@pytest.mark.parametrize(
    "field, value",
    [("executables", ["x.so"]), ("sources", "p/src/lib.rs"), ("solana_inlining", 3)],
)
def test_a_manifest_field_of_the_wrong_type_is_rejected_here(field, value):
    with pytest.raises(MalformedBuildManifest) as rejected:
        parse_build_manifest(json.dumps({**_VALID, field: value}))
    assert field in str(rejected.value.__cause__)


def test_a_single_env_file_is_read_as_one_path_the_way_the_prover_reads_it():
    manifest = parse_build_manifest(
        json.dumps({**_VALID, "solana_inlining": "envs/inlining.txt", "solana_summaries": ""})
    )
    assert manifest.solana_inlining == ("envs/inlining.txt",)
    assert manifest.solana_summaries == ()


def test_the_manifest_keeps_cargos_own_paths():
    manifest = parse_build_manifest(
        json.dumps(
            {
                "success": True,
                "project_directory": "/w",
                "sources": ["p/Cargo.toml", "p/src/**/*.rs"],
                "executables": "target/sbf-solana-solana/release/p.so",
                "solana_inlining": ["p/../envs/cvlr_inlining_core.txt"],
            }
        )
    )
    assert manifest.artifact == Path("/w/target/sbf-solana-solana/release/p.so")
    assert manifest.solana_inlining == ("p/../envs/cvlr_inlining_core.txt",)


def _unconfined(tmp_path: Path) -> CargoSession:
    """A session in ``tmp_path/work``. ``provider="none"`` makes the build
    script a passthrough, so writing the conf needs no toolchain."""
    workdir = tmp_path / "work"
    workdir.mkdir(exist_ok=True)
    return CargoSession(workdir=workdir, sandbox=SandboxConfig(provider="none"))


def _outside(tmp_path: Path) -> Path:
    """Where a submission's build script and conf go: beside the workdir, not in it."""
    into = tmp_path / "submission"
    into.mkdir(exist_ok=True)
    return into


@pytest.mark.asyncio
async def test_the_generated_build_script_reruns_the_gates_command(tmp_path):
    """The prover reruns this command. It has to be the build the gate already
    ran, or the reported artifact is not the one the gate approved."""
    session = _unconfined(tmp_path)
    build = _build(features=("certora",))
    script = await write_build_script(session, build, into=_outside(tmp_path), name="unit")
    command = json.loads(build_command_path(script).read_text())
    assert command["argv"] == build.argv()
    assert command["cwd"] == str(session.workdir.resolve())


@pytest.mark.asyncio
async def test_an_unconfined_session_produces_a_build_script_with_no_wrapper(tmp_path):
    """``provider="none"`` is a passthrough. The script runs the command with no wrapper."""
    script = await write_build_script(
        _unconfined(tmp_path), _build(), into=_outside(tmp_path), name="unit"
    )
    assert json.loads(build_command_path(script).read_text())["argv_prefix"] == []


@pytest.mark.asyncio
async def test_the_build_script_is_executable(tmp_path):
    """``certoraParseBuildScript`` execs the script. Without the execute bit,
    ``validate_exec_file`` rejects the conf."""
    script = await write_build_script(
        _unconfined(tmp_path), _build(), into=_outside(tmp_path), name="unit"
    )
    assert script.stat().st_mode & stat.S_IXUSR


@pytest.mark.asyncio
@pytest.mark.parametrize("inside", [".", ".certora_build", ".sandbox_tmp"])
async def test_a_confined_session_refuses_to_write_the_build_script_where_its_build_can(
    tmp_path, inside
):
    """The prover runs the script unconfined, and the script takes its
    confinement from the command file beside it. A build that could rewrite
    either one could run the prover's rerun unconfined."""
    session = CargoSession(workdir=tmp_path, sandbox=SandboxConfig(provider="launcher"))
    into = tmp_path / inside
    into.mkdir(exist_ok=True)

    with pytest.raises(ValueError, match="writable by the confined build"):
        await write_build_script(session, _build(), into=into, name="unit")

    assert list(into.glob("unit.*")) == []


@pytest.mark.asyncio
async def test_a_symlink_into_the_workdir_does_not_pass_for_outside_it(tmp_path):
    workdir = tmp_path / "work"
    workdir.mkdir()
    (tmp_path / "link").symlink_to(workdir)
    session = CargoSession(workdir=workdir, sandbox=SandboxConfig(provider="launcher"))

    with pytest.raises(ValueError, match="writable by the confined build"):
        await write_build_script(session, _build(), into=tmp_path / "link", name="unit")


def test_a_directory_beside_the_workdir_is_out_of_the_confined_builds_reach(tmp_path):
    session = CargoSession(workdir=tmp_path / "work", sandbox=SandboxConfig(provider="launcher"))

    assert not session.build_can_write(tmp_path / "submission")
    assert session.build_can_write(tmp_path / "work" / "src")


@pytest.mark.asyncio
async def test_a_tuned_conf_reaches_the_file_the_prover_is_handed(tmp_path):
    """Author settings are written into the conf the prover is given."""
    edited = cvlr_conf.TunableConf(loop_iter=4, optimistic_loop=cvlr_conf.OptimisticLoop(why="w"))
    conf_path = await write_submission(
        _unconfined(tmp_path),
        Submission(
            manifest_path=tmp_path / "work" / "Cargo.toml",
            settings=edited,
            stem="unit",
            msg="unit",
        ),
        into=_outside(tmp_path),
    )

    written = json.loads(conf_path.read_text())
    assert written["loop_iter"] == "4"
    assert written["optimistic_loop"] is True


@pytest.mark.asyncio
async def test_the_written_conf_names_the_build_script_written_beside_it(tmp_path):
    """The conf names the build script written next to it.

    A conf that names a missing script is rejected by ``certoraRun`` after the upload.
    """
    into = _outside(tmp_path)
    conf_path = await write_submission(
        _unconfined(tmp_path),
        Submission(manifest_path=tmp_path / "work" / "Cargo.toml", stem="unit", msg="unit"),
        into=into,
    )

    assert conf_path.parent == into.resolve()
    script = Path(json.loads(conf_path.read_text())["build_script"])
    assert script.is_absolute(), "the prover runs in the workdir, which does not contain it"
    assert script.parent == into.resolve()
    assert script.is_file()
    assert script.stat().st_mode & stat.S_IXUSR, "certoraRun execs it directly"


@pytest.mark.asyncio
async def test_two_units_sharing_a_tree_write_separate_confs_and_build_scripts(tmp_path):
    """Two submissions in one working tree write separate confs and build scripts.

    They can be in flight together. A shared file would send one submission's
    loop bound or features with the other's job.
    """
    session = _unconfined(tmp_path)
    into = _outside(tmp_path)
    manifest = session.workdir / "Cargo.toml"
    solvency = await write_submission(
        session,
        Submission(
            manifest_path=manifest,
            settings=cvlr_conf.TunableConf(loop_iter=3),
            stem="solvency",
            msg="solvency",
            features=("certora", "solvency"),
        ),
        into=into,
    )
    access = await write_submission(
        session,
        Submission(
            manifest_path=manifest,
            settings=cvlr_conf.TunableConf(loop_iter=7),
            stem="access",
            msg="access",
            features=("certora", "access"),
        ),
        into=into,
    )

    confs = {unit: json.loads(path.read_text()) for unit, path in (("solvency", solvency), ("access", access))}
    assert confs["solvency"]["loop_iter"] == "3"
    assert confs["access"]["loop_iter"] == "7"

    def argv(conf: dict) -> list[str]:
        return json.loads(build_command_path(Path(conf["build_script"])).read_text())["argv"]

    def features(conf: dict) -> str:
        return argv(conf)[argv(conf).index("--features") + 1]

    assert features(confs["solvency"]) == "certora solvency"
    assert features(confs["access"]) == "certora access"


def _stub_command(script: Path) -> None:
    """Point the command file at a stand-in that prints its working directory and arguments."""
    command_file = build_command_path(script)
    command = json.loads(command_file.read_text())
    command["argv"] = [
        sys.executable, "-c", "import json, os, sys; print(json.dumps([os.getcwd(), sys.argv[1:]]))",
    ]
    command_file.write_text(json.dumps(command))


@pytest.mark.asyncio
async def test_the_build_script_runs_its_command_in_the_workdir_with_the_provers_features(tmp_path):
    """Run the script the way the prover does, including ``--cargo_features``."""
    session = _unconfined(tmp_path)
    script = await write_build_script(session, _build(), into=_outside(tmp_path), name="unit")
    _stub_command(script)

    ran = subprocess.run(
        [str(script), "--json", "--cargo_features", "a", "b"],
        capture_output=True, text=True, check=True,
    )

    cwd, args = json.loads(ran.stdout)
    assert Path(cwd) == session.workdir.resolve()
    assert args == ["--features", "a b"]


@pytest.mark.asyncio
async def test_the_build_script_carries_the_build_timeout(tmp_path, monkeypatch):
    monkeypatch.setenv(BUILD_TIMEOUT_ENV, "600")
    script = await write_build_script(
        _unconfined(tmp_path), _build(), into=_outside(tmp_path), name="unit"
    )
    assert json.loads(build_command_path(script).read_text())["timeout_s"] == 600


def _is_gone(pid: int) -> bool:
    """Exited: no process, or a zombie waiting for its new parent to reap it."""
    try:
        state = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0]
    except FileNotFoundError:
        return True
    return state == "Z"


@pytest.mark.asyncio
async def test_a_build_past_its_timeout_is_stopped_with_everything_it_started(tmp_path):
    """Cargo runs the compilers as child processes, so stopping cargo alone would leave them running."""
    script = await write_build_script(
        _unconfined(tmp_path), _build(), into=_outside(tmp_path), name="unit"
    )
    pid_file = tmp_path / "child.pid"
    command_file = build_command_path(script)
    command = json.loads(command_file.read_text())
    command["argv"] = [
        sys.executable, "-c",
        "import pathlib, subprocess, sys, time; "
        "child = subprocess.Popen(['sleep', '60']); "
        "pathlib.Path(sys.argv[1]).write_text(str(child.pid)); "
        "time.sleep(60)",
        str(pid_file),
    ]
    command["timeout_s"] = 1
    command_file.write_text(json.dumps(command))

    ran = subprocess.run([str(script), "--json"], capture_output=True, text=True, timeout=30)

    assert ran.returncode == 124
    assert ran.stdout == ""
    assert "did not finish within 1s" in ran.stderr
    child = int(pid_file.read_text())
    deadline = time.monotonic() + 5
    while not _is_gone(child) and time.monotonic() < deadline:
        time.sleep(0.05)
    assert _is_gone(child)


def test_a_failed_compile_carries_the_compilers_own_words():
    failed = CompileFailed(diagnostics="error[E0599]: no method named `cvlr_assert`", exit_code=101)
    assert not isinstance(failed, Built)
    assert "E0599" in failed.diagnostics


@pytest.mark.asyncio
async def test_a_prover_run_is_accounted_for():
    """Link, runtime, and wall clock are recorded from the prover callbacks."""
    summary = RunSummary()
    install_run_summary(summary)
    callbacks = RunAccounting()

    # The link and the runtime land on the active task's phase record.
    with set_current_task_id("verify-deposits"):
        await callbacks.on_prover_run(["certoraSolanaProver", "run.conf"])
        await callbacks.on_prover_link("https://prover.certora.com/output/1/2")
        await callbacks.on_prover_runtime(4200)
        await callbacks.on_prover_result({})
    summary.record_phase(
        task_id="verify-deposits", label="deposits", phase="formalization",
        wall_s=90.0, queue_wait_s=0.0,
    )

    assert summary.prover_usage_summary()["total_ms"] == 4200
    assert summary.prover_total_calls == 1
    assert summary.phases[0].final_link == "https://prover.certora.com/output/1/2"
    assert summary.phases[0].prover_reported_ms == 4200


@pytest.mark.asyncio
async def test_capturing_evidence_does_not_replace_the_accounting():
    """Capturing counterexamples still records the prover call.

    ``_CaptureCallbacks`` overrides ``on_prover_result``, which is also where
    the wall-clock tally is taken.
    """
    summary = RunSummary()
    install_run_summary(summary)
    idle = BuildPermit(SimpleNamespace(build_sem=asyncio.Semaphore(1)))  # type: ignore[arg-type]
    callbacks = _CaptureCallbacks(CexAnalysisStore(store=InMemoryStore(), namespace=("t",)), idle)

    await callbacks.on_prover_run([])
    await callbacks.on_prover_result({})

    assert summary.prover_total_calls == 1


def test_counterexamples_are_explained_on_the_authors_bound_model():
    """Counterexample analysis uses the model the author's graph bound.

    There is no default. The handler is unavailable until that model is bound.
    """
    from langchain_core.language_models.fake_chat_models import FakeListChatModel

    analysis = CexAnalysis(store=CexAnalysisStore(store=InMemoryStore(), namespace=("t",)))
    state = {"messages": []}
    with pytest.raises(RuntimeError, match="before the author's graph was built"):
        analysis.handler(state)  # type: ignore[arg-type]

    bound = FakeListChatModel(responses=["x"])
    analysis.model.bind(bound, lambda block: block)
    assert analysis.handler(state).llm is bound  # type: ignore[arg-type, attr-defined]


# --------------------------------------------------------------------------------------------
# the host toolchain


_PRINT_TOOLCHAIN = ["-c", "import os; print(os.environ.get('RUSTUP_TOOLCHAIN', '-'))"]


@pytest.mark.asyncio
async def test_a_session_runs_every_command_with_its_toolchain(tmp_path):
    """The child sees the session's toolchain. A Solana image cannot install the one named in
    ``rust-toolchain.toml``."""
    session = replace(_unconfined(tmp_path), toolchain="1.90.0")
    for run in (session.run_unconfined, session.run_confined):
        result = await run(sys.executable, _PRINT_TOOLCHAIN, timeout_s=30)
        assert result.stdout.strip() == "1.90.0"


@pytest.mark.asyncio
async def test_a_session_with_no_toolchain_follows_the_project(tmp_path, monkeypatch):
    """An unconfined command does not run in the project, so it is told the project's toolchain."""
    monkeypatch.delenv("RUSTUP_TOOLCHAIN", raising=False)
    session = _unconfined(tmp_path)
    monkeypatch.setattr(
        "composer.cargo.session.project_toolchain", {session.workdir: "pinned"}.get
    )
    unconfined = await session.run_unconfined(sys.executable, _PRINT_TOOLCHAIN, timeout_s=30)
    confined = await session.run_confined(sys.executable, _PRINT_TOOLCHAIN, timeout_s=30)
    assert (unconfined.stdout.strip(), confined.stdout.strip()) == ("pinned", "-")


@pytest.mark.asyncio
async def test_the_build_script_runs_its_command_with_the_sessions_toolchain(tmp_path, monkeypatch):
    """certoraRun starts the script with its own environment, so the toolchain has to be on the
    command."""
    monkeypatch.delenv("RUSTUP_TOOLCHAIN", raising=False)
    session = replace(_unconfined(tmp_path), toolchain="1.90.0")
    script = await write_build_script(session, _build(), into=_outside(tmp_path), name="unit")
    command_file = build_command_path(script)
    command = json.loads(command_file.read_text())
    assert command["env"] == {"RUSTUP_TOOLCHAIN": "1.90.0", "RUSTUP_AUTO_INSTALL": "0"}
    command["argv"] = [sys.executable, *_PRINT_TOOLCHAIN]
    command_file.write_text(json.dumps(command))
    ran = subprocess.run([str(script), "--json"], capture_output=True, text=True, check=True)
    assert ran.stdout.strip() == "1.90.0"


def test_reading_a_workspace_passes_its_toolchain_and_cargo_home_on(tmp_path, monkeypatch):
    """No toolchain and no cargo home leaves the environment alone. Otherwise the child keeps the
    parent's environment and gains the override, and a cargo home is created before cargo runs."""
    seen: list[dict[str, str] | None] = []

    def fake_run(args, **kwargs):
        seen.append(kwargs.get("env"))
        return subprocess.CompletedProcess(args, 1, "", "no manifest")

    monkeypatch.setattr(metadata.shutil, "which", lambda _: "/usr/bin/cargo")
    monkeypatch.setattr(metadata, "require_toolchain", lambda _: None)
    monkeypatch.setattr(metadata, "project_toolchain", lambda _: None)
    monkeypatch.setattr(metadata.subprocess, "run", fake_run)
    monkeypatch.setenv("AUTOPROVER_METADATA_SENTINEL", "kept")
    monkeypatch.delenv("RUSTUP_TOOLCHAIN", raising=False)
    home = tmp_path / "private" / "cargo"

    def read(*, toolchain: str | None, cargo_home: Path | None) -> None:
        metadata._cargo_metadata(
            tmp_path, offline=True, no_deps=False, features=(), toolchain=toolchain,
            cargo_home=cargo_home, timeout_s=5,
        )

    read(toolchain=None, cargo_home=None)
    read(toolchain="1.90.0", cargo_home=None)
    read(toolchain=None, cargo_home=home)
    untouched, with_toolchain, with_home = seen
    assert untouched is None
    assert with_toolchain is not None
    assert with_toolchain["RUSTUP_TOOLCHAIN"] == "1.90.0"
    assert with_toolchain["RUSTUP_AUTO_INSTALL"] == "0"
    assert with_toolchain["AUTOPROVER_METADATA_SENTINEL"] == "kept"
    assert with_toolchain.get("CARGO_HOME") != str(home)
    assert with_home is not None
    assert with_home["CARGO_HOME"] == str(home)
    assert "RUSTUP_TOOLCHAIN" not in with_home
    assert with_home["AUTOPROVER_METADATA_SENTINEL"] == "kept"
    assert home.is_dir()



def test_a_missing_toolchain_fails_the_read_before_cargo_runs(tmp_path, monkeypatch):
    """rustup would otherwise install it on demand: slow, racy between parallel runs, and
    impossible on a read-only rustup home."""
    from composer.cargo import rustup

    probes: list[tuple[list[str], dict[str, str]]] = []

    def fake_run(args, **kwargs):
        probes.append((args, kwargs["env"]))
        return subprocess.CompletedProcess(args, 1, "", "error: toolchain '9.9.9' is not installed")

    monkeypatch.setattr(metadata.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(rustup.subprocess, "run", fake_run)
    with pytest.raises(rustup.ToolchainMissing, match="rustup toolchain install 9.9.9"):
        metadata._cargo_metadata(
            tmp_path, offline=True, no_deps=False, features=(), toolchain="9.9.9",
            cargo_home=None, timeout_s=5,
        )
    ((args, env),) = probes
    assert args[1:] == ["which", "--toolchain", "9.9.9", "cargo"]
    assert env["RUSTUP_AUTO_INSTALL"] == "0"


def test_extending_an_array_appends_only_what_it_lacks():
    editor = ManifestEditor('[features]\ncertora = ["dep:cvlr"]\n')
    editor.apply(
        ExtendArray(("features",), "certora", ("dep:cvlr", "dep:cvlr-fixed")), note="added"
    )
    assert editor.manifest.features["certora"] == ["dep:cvlr"]  # parsed before the edit
    assert 'certora = ["dep:cvlr", "dep:cvlr-fixed"]' in editor.text()


def test_extending_an_array_that_is_not_there_is_a_conflict():
    with pytest.raises(ManifestConflict):
        ManifestEditor("[features]\n").apply(
            ExtendArray(("features",), "certora", ("dep:cvlr",)), note="added"
        )


def test_extending_an_array_keeps_its_comment_and_adds_each_value_once():
    editor = ManifestEditor('[features]\ncertora = ["dep:cvlr"] # the project\'s own\n')
    editor.apply(
        ExtendArray(("features",), "certora", ("dep:cvlr-fixed", "dep:cvlr-fixed")), note="added"
    )
    assert editor.text() == (
        '[features]\ncertora = ["dep:cvlr", "dep:cvlr-fixed"] # the project\'s own\n'
    )


def test_a_dependency_entry_reads_whether_it_is_optional_and_its_features():
    manifest = parse_manifest(
        "[dependencies]\n"
        'cvlr-fixed = { version = "=0.6.6", optional = true, features = ["fixed"] }\n'
        'cvlr = "=0.6.6"\n'
    )
    assert manifest.dependencies["cvlr-fixed"].optional
    assert manifest.dependencies["cvlr-fixed"].features == ("fixed",)
    assert not manifest.dependencies["cvlr"].optional
