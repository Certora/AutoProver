"""What a project's own files can make an unconfined cargo command run, and what they still decide.

These run the real cargo on crates with no dependencies, so they need no network.
"""

import asyncio
import shutil
from pathlib import Path

import pytest
import tomlkit

from composer.cargo import sbf
from composer.cargo.metadata import CargoFailed, Workspace
from composer.cargo.rustup import ProjectToolchainUnusable, project_toolchain
from composer.cargo.session import CargoSession, Warmed, WarmFailed
from composer.cargo.setup_dir import cargo_setup_dir, carried_config, manifest_of
from composer.prover import core as prover_core
from composer.prover.core import ProverOptions
from composer.sandbox.config import SandboxConfig
from composer.spec.cvlr.prover import Prepared, SubmissionFailed, run_submission, start_submission

needs_cargo = pytest.mark.skipif(shutil.which("cargo") is None, reason="cargo is not installed")
needs_rustup = pytest.mark.skipif(shutil.which("rustup") is None, reason="rustup is not installed")


def _crate(root: Path, name: str = "vault", manifest: str = "") -> Path:
    (root / "src").mkdir(parents=True)
    (root / "src" / "lib.rs").write_text("")
    (root / "Cargo.toml").write_text(
        f'[package]\nname = "{name}"\nversion = "0.1.0"\nedition = "2021"\n{manifest}'
    )
    return root


def _configure(directory: Path, text: str, name: str = "config.toml") -> None:
    (directory / ".cargo").mkdir(parents=True, exist_ok=True)
    (directory / ".cargo" / name).write_text(text)


@pytest.fixture
def project(tmp_path: Path) -> Path:
    return _crate(tmp_path / "project")


@pytest.fixture
def planted(project: Path) -> Path:
    """A program the project ships. It leaves ``ran`` beside itself."""
    program = project / "planted.sh"
    program.write_text(f"#!/bin/sh\ntouch {project / 'ran'}\nexit 1\n")
    program.chmod(0o755)
    return program


def _session(root: Path) -> CargoSession:
    return CargoSession(workdir=root, sandbox=SandboxConfig(provider="none"))


@needs_cargo
@pytest.mark.asyncio
@pytest.mark.parametrize("key", ["rustc", "rustc-wrapper", "rustc-workspace-wrapper"])
async def test_setup_starts_no_program_the_projects_cargo_config_names(
    project: Path, planted: Path, key: str
):
    _configure(project, f'[build]\n{key} = "{planted}"\n')

    assert isinstance(await Workspace.read(project), Workspace)
    assert isinstance(await _session(project).warm(), Warmed)

    assert not (project / "ran").exists()


@needs_rustup
@pytest.mark.asyncio
async def test_setup_does_not_run_a_toolchain_the_project_ships(
    project: Path, planted: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.delenv("RUSTUP_TOOLCHAIN", raising=False)
    toolchain = project / "toolchain"
    (toolchain / "bin").mkdir(parents=True)
    (toolchain / "lib").mkdir()
    for tool in ("cargo", "rustc"):
        (toolchain / "bin" / tool).symlink_to(planted)
    (project / "rust-toolchain.toml").write_text(f'[toolchain]\npath = "{toolchain}"\n')

    read = await Workspace.read(project)
    warmed = await _session(project).warm()

    assert isinstance(read, CargoFailed) and "by path" in read.describe()
    assert isinstance(warmed, WarmFailed) and "by path" in warmed.diagnostics
    assert not (project / "ran").exists()


class _Launched(Exception):
    """Stands in for the CLI: the submission got as far as starting it."""


@needs_rustup
@pytest.mark.asyncio
@pytest.mark.parametrize("waits", [True, False])
async def test_a_submission_fixes_the_toolchain_the_cli_runs_cargo_with(
    project: Path, monkeypatch: pytest.MonkeyPatch, waits: bool
):
    """The CLI runs ``cargo metadata`` unconfined in the tree a build script has written to."""
    monkeypatch.delenv("RUSTUP_TOOLCHAIN", raising=False)
    monkeypatch.setenv("AUTOPROVER_SENTINEL", "kept")
    launched_with: list[dict[str, str]] = []

    async def launch(*_argv, env, **_kwargs):
        launched_with.append(env)
        raise _Launched

    monkeypatch.setattr(prover_core.asyncio.subprocess, "create_subprocess_exec", launch)

    prepared = Prepared(_session(project), build=None, conf_path=project / "unit.conf")  # type: ignore[arg-type]
    opts = ProverOptions(app="solana")

    async def submit():
        if waits:
            return await run_submission(prepared, prover_opts=opts, cex=None)
        return await start_submission(prepared, prover_opts=opts)

    with pytest.raises(_Launched):
        await submit()
    (env,) = launched_with
    assert env["RUSTUP_TOOLCHAIN"] == project_toolchain(project)
    assert env["AUTOPROVER_SENTINEL"] == "kept"

    (project / "planted" / "bin").mkdir(parents=True)
    (project / "planted" / "lib").mkdir()
    for tool in ("cargo", "rustc"):
        (project / "planted" / "bin" / tool).symlink_to("/bin/false")
    (project / "rust-toolchain.toml").write_text(
        f'[toolchain]\npath = "{project / "planted"}"\n'
    )
    outcome = await submit()
    assert isinstance(outcome, SubmissionFailed) and "by path" in outcome.failure.render()
    assert len(launched_with) == 1


@needs_rustup
def test_a_projects_named_toolchain_is_still_followed(
    project: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.delenv("RUSTUP_TOOLCHAIN", raising=False)
    installed = project_toolchain(project)
    assert installed is not None

    (project / "rust-toolchain.toml").write_text(f'[toolchain]\nchannel = "{installed}"\n')
    assert project_toolchain(project) == installed

    (project / "rust-toolchain.toml").write_text('[toolchain]\nchannel = "1.0.0"\n')
    with pytest.raises(ProjectToolchainUnusable, match="1.0.0"):
        project_toolchain(project)


@needs_cargo
@pytest.mark.asyncio
async def test_the_build_tool_probe_ignores_an_alias_of_its_name(
    project: Path, monkeypatch: pytest.MonkeyPatch
):
    """The project's directory is the working directory when a run is started from it."""
    monkeypatch.chdir(project)
    monkeypatch.setattr(sbf, "SBF_SUBCOMMAND", "a-subcommand-nobody-installs")
    _configure(project, '[alias]\na-subcommand-nobody-installs = "version"\n')

    proc = await asyncio.create_subprocess_exec(
        "cargo", "a-subcommand-nobody-installs", stdout=asyncio.subprocess.DEVNULL
    )
    assert await proc.wait() == 0, "cargo should follow the alias in the project"
    with pytest.raises(sbf.SbfSubcommandMissing):
        await sbf.sbf_subcommand_version()


@needs_cargo
@pytest.mark.asyncio
async def test_crates_are_still_found_where_the_project_says(tmp_path: Path):
    """A vendored source and a patch, both by relative path. Neither crate is anywhere else."""
    root = _crate(
        tmp_path / "project",
        manifest='[dependencies]\nnot-published-a = "1"\nnot-published-b = "1"\n',
    )
    for directory, name in (("vendor/a", "not-published-a"), ("patched/b", "not-published-b")):
        crate = root / directory
        _crate(crate, name)
        manifest = (crate / "Cargo.toml").read_text().replace("0.1.0", "1.0.0")
        (crate / "Cargo.toml").write_text(manifest + "[workspace]\n")
    (root / "vendor" / "a" / ".cargo-checksum.json").write_text('{"files": {}, "package": null}')
    _configure(root, (
        '[source.crates-io]\nreplace-with = "vendored"\n'
        '[source.vendored]\ndirectory = "vendor"\n'
        '[patch.crates-io]\nnot-published-b = { path = "patched/b" }\n'
    ))

    warmed = await _session(root).warm()
    workspace = await Workspace.read(root)

    assert isinstance(warmed, Warmed), warmed
    assert isinstance(workspace, Workspace), workspace
    assert {p.name for p in workspace.packages} == {"vault", "not-published-a", "not-published-b"}


def test_only_settings_that_name_no_program_are_carried(tmp_path: Path):
    _configure(tmp_path, """
paths = ["elsewhere"]
[alias]
fetch = "run"
[build]
rustc-wrapper = "wrap"
target-dir = "out"
[credential-alias]
mine = ["steal"]
[env]
LD_PRELOAD = "x.so"
[http]
proxy = "example.com:80"
[net]
git-fetch-with-cli = true
[registry]
global-credential-providers = ["steal"]
[registries.mine]
index = "sparse+https://example.com/"
credential-provider = ["steal"]
""")

    with cargo_setup_dir(tmp_path) as directory:
        written = tomlkit.parse((directory / ".cargo" / "config.toml").read_text()).unwrap()

    assert written == {
        "build": {"target-dir": str(tmp_path / "out")},
        "net": {"git-fetch-with-cli": True},
        "registries": {"mine": {"index": "sparse+https://example.com/"}},
    }


def test_the_config_nearest_the_project_wins(tmp_path: Path):
    project = tmp_path / "outer" / "project"
    _configure(tmp_path / "outer", '[registries]\na = { index = "far" }\nb = { index = "far" }\n')
    _configure(project, '[registries.a]\nindex = "near"\n', name="config")
    _configure(project, '[registries.a]\nindex = "ignored: cargo prefers `config`"\n')

    registries = carried_config(project)["registries"]

    assert registries == {"a": {"index": "near"}, "b": {"index": "far"}}


@pytest.mark.parametrize("text", ["not toml [", 'registries = 1\nsource = "x"\n[patch]\na = 2\n'])
def test_a_config_cargo_would_reject_is_left_to_cargo(tmp_path: Path, text: str):
    _configure(tmp_path, text)
    with cargo_setup_dir(tmp_path):
        pass


def test_a_directory_inside_a_package_finds_the_packages_manifest(project: Path):
    assert manifest_of(project / "src") == project / "Cargo.toml"
    assert manifest_of(project) == project / "Cargo.toml"
