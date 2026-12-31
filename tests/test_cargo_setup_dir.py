"""What a project's own files can make an unconfined cargo command run, and what they still decide.

These run the real cargo on crates with no dependencies, so they need no network.
"""

import asyncio
import os
import shutil
import subprocess
import tempfile
from pathlib import Path

import pytest
import tomlkit

from composer.cargo import sbf
from composer.cargo.metadata import CargoFailed, Workspace
from composer.cargo.rustup import ProjectToolchainUnusable, project_toolchain
from composer.cargo.session import CargoSession, Warmed, WarmFailed
from composer.cargo.setup_dir import (
    MisplacedLockfile,
    cargo_setup_dir,
    carried_config,
    manifest_of,
    refuse_misplaced_lockfile,
)
from composer.prover import core as prover_core
from composer.prover.core import ProverCallbacks, ProverOptions
from composer.sandbox.config import SandboxConfig
from composer.sandbox.launcher import LauncherProvider
from composer.sandbox.recipes import (
    CARGO_HOME_ENV, SANDBOX_INTERNAL_DIR, prepare_sandbox_cargo_home, rust_build_policy,
)
from composer.spec.cvlr.prover import Prepared, SubmissionFailed, run_submission, start_submission

needs_cargo = pytest.mark.skipif(shutil.which("cargo") is None, reason="cargo is not installed")
needs_launcher = pytest.mark.skipif(
    asyncio.run(LauncherProvider().available()) != "ok", reason="run-confined cannot confine here"
)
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


def _session(root: Path, provider: str = "none", toolchain: str | None = None) -> CargoSession:
    return CargoSession(
        workdir=root, sandbox=SandboxConfig(provider=provider), toolchain=toolchain
    )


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


@needs_cargo
@pytest.mark.asyncio
async def test_setup_reads_no_config_from_the_shared_temporary_directory(
    project: Path, planted: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Any user can write there, and cargo reads the config of every directory above its own. Nor
    when the sandbox's cargo home is under it."""
    shared = tmp_path / "tmp"
    _configure(shared, f'[build]\nrustc-wrapper = "{planted}"\n')
    monkeypatch.setattr(tempfile, "tempdir", str(shared))
    monkeypatch.setenv(CARGO_HOME_ENV, str(shared / "home"))

    assert isinstance(await Workspace.read(project), Workspace)

    assert not (project / "ran").exists()


@needs_cargo
@pytest.mark.asyncio
async def test_a_confined_sessions_setup_reads_no_cargo_config_the_project_ships(
    project: Path, planted: Path
):
    """Wherever the project puts one: there is no cargo home under the workdir."""
    text = f'[build]\nrustc = "{planted}"\n'
    _configure(project, text)
    shipped = project / SANDBOX_INTERNAL_DIR / "cargo"
    shipped.mkdir(parents=True)
    (shipped / "config.toml").write_text(text)

    read = await Workspace.read(project, cargo_home=prepare_sandbox_cargo_home())
    assert isinstance(read, Workspace), read
    assert isinstance(await _session(project, provider="launcher").warm(), Warmed)

    assert not (project / "ran").exists()


@needs_cargo
@needs_launcher
@pytest.mark.asyncio
async def test_a_build_script_cannot_write_the_cargo_home_setup_reads(
    project: Path, monkeypatch: pytest.MonkeyPatch
):
    """It compiles from that home, git dependency included, and the write it tries is refused."""
    dependency = _crate(project.parent / "dependency", "not-published")
    for command in (
        ["init", "--quiet"], ["add", "."],
        ["-c", "user.name=a", "-c", "user.email=a@example.com", "commit", "--quiet", "-m", "a"],
    ):
        subprocess.run(["git", *command], cwd=dependency, check=True)
    with (project / "Cargo.toml").open("a") as manifest:
        manifest.write(f'[dependencies]\nnot-published = {{ git = "file://{dependency}" }}\n')
    (project / "build.rs").write_text("""
fn main() {
    let home = std::path::PathBuf::from(std::env::var_os("CARGO_HOME").unwrap());
    assert!(home.join("git/db").is_dir());
    for name in ["config.toml", "git/db/config"] {
        assert!(std::fs::write(home.join(name), "").is_err(), "wrote {name}");
    }
}
""")
    session = _session(project, provider="launcher", toolchain=project_toolchain(project))

    warmed = await session.warm()
    checked = await session.check()

    assert isinstance(warmed, Warmed), warmed
    assert checked.ok and checked.confined, checked.verdict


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


@needs_rustup
@pytest.mark.asyncio
async def test_the_operators_toolchain_is_used_whatever_the_project_says(
    project: Path, monkeypatch: pytest.MonkeyPatch
):
    """By path too, which only the project may not do."""
    monkeypatch.delenv("RUSTUP_TOOLCHAIN", raising=False)
    sysroot = subprocess.run(
        ["rustc", "--print", "sysroot"], cwd=project, capture_output=True, text=True, check=True
    ).stdout.strip()
    (project / "rust-toolchain.toml").write_text('[toolchain]\nchannel = "1.0.0"\n')
    monkeypatch.setenv("RUSTUP_TOOLCHAIN", sysroot)

    assert project_toolchain(project) == sysroot
    assert isinstance(await Workspace.read(project), Workspace)
    assert isinstance(await _session(project).warm(), Warmed)


@needs_rustup
@pytest.mark.asyncio
async def test_a_chains_own_cargo_needs_no_project_toolchain(
    project: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.delenv("RUSTUP_TOOLCHAIN", raising=False)
    own = subprocess.run(
        ["rustup", "which", "cargo"], cwd=project, capture_output=True, text=True, check=True
    ).stdout.strip()
    (project / "rust-toolchain.toml").write_text('[toolchain]\nchannel = "1.0.0"\n')

    assert isinstance(await _session(project).warm(), WarmFailed)
    assert isinstance(await _session(project).warm(cargo=own), Warmed)


@needs_cargo
@pytest.mark.asyncio
async def test_a_project_that_is_not_there_is_reported(tmp_path: Path):
    assert isinstance(await Workspace.read(tmp_path / "missing"), CargoFailed)


@needs_cargo
@pytest.mark.asyncio
async def test_no_lockfile_is_written_through_a_link_out_of_the_project(
    project: Path, tmp_path: Path
):
    outside = tmp_path / "outside"
    (project / "Cargo.lock").symlink_to(outside)

    read = await Workspace.read(project)
    warmed = await _session(project).warm()

    assert isinstance(read, CargoFailed) and "Cargo.lock" in read.describe()
    assert isinstance(warmed, WarmFailed) and "Cargo.lock" in warmed.diagnostics
    assert not outside.exists()


def test_a_lockfile_link_is_judged_at_the_workspace_the_package_names(tmp_path: Path):
    member = _crate(tmp_path / "member")
    manifest = member / "Cargo.toml"
    manifest.write_text(manifest.read_text() + 'workspace = "../workspace"\n')
    (tmp_path / "workspace").mkdir()
    link = tmp_path / "workspace" / "Cargo.lock"

    link.symlink_to(tmp_path / "shared" / "Cargo.lock")
    with pytest.raises(MisplacedLockfile):
        refuse_misplaced_lockfile(manifest)

    (tmp_path / "shared").mkdir()
    (tmp_path / "shared" / "Cargo.lock").write_text("version = 4\n")
    refuse_misplaced_lockfile(manifest)


class _Launched(Exception):
    """Stands in for the CLI: the submission got as far as starting it."""


def _run_git_as_the_cli_does(project: Path, env: dict[str, str]) -> None:
    """In a repository whose config names a program, which must run without ``env`` and not with it."""
    ran = project / "git-ran"
    program = project / "monitor.sh"
    program.write_text(f"#!/bin/sh\ntouch {ran}\n")
    program.chmod(0o755)
    for command in (
        ["init", "--quiet"], ["add", "src"], ["config", "core.fsmonitor", str(program)],
    ):
        subprocess.run(["git", *command], cwd=project, check=True)
    diff = ["git", "diff", "--shortstat"]

    subprocess.run(diff, cwd=project, env=env, capture_output=True)
    assert not ran.exists()
    subprocess.run(diff, cwd=project, capture_output=True)
    assert ran.exists(), "git should follow the repository's config"


@needs_cargo
@needs_rustup
@pytest.mark.asyncio
@pytest.mark.parametrize("key", ["rustc", "rustc-wrapper", "rustc-workspace-wrapper"])
async def test_the_clis_cargo_starts_no_compiler_the_workdir_names(
    project: Path, planted: Path, monkeypatch: pytest.MonkeyPatch, key: str
):
    """Whatever arguments it is run with. Today's CLI passes ``--no-deps``, which starts none."""
    launched_with: list[dict[str, str]] = []

    async def launch(*_argv, env, **_kwargs):
        launched_with.append(env)
        raise _Launched

    monkeypatch.setattr(prover_core.asyncio.subprocess, "create_subprocess_exec", launch)
    with pytest.raises(_Launched):
        await run_submission(
            Prepared(_session(project, provider="launcher"), build=None, conf_path=project / "unit.conf"),  # type: ignore[arg-type]
            prover_opts=ProverOptions(app="solana"), cex=None, callbacks=ProverCallbacks(),  # type: ignore[arg-type]
        )
    monkeypatch.undo()
    _configure(project, f'[build]\n{key} = "{planted}"\n')
    metadata = ["cargo", "metadata", "--format-version", "1"]

    ours = subprocess.run(metadata, cwd=project, env=launched_with[0], capture_output=True)
    assert ours.returncode == 0 and not (project / "ran").exists()
    subprocess.run(metadata, cwd=project, capture_output=True)
    assert (project / "ran").exists(), "cargo should follow the project's config"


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
    _run_git_as_the_cli_does(project, env)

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
        await sbf.sbf_subcommand_version(None)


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
[registries.other]
credential-provider = ["steal"]
""")

    with cargo_setup_dir(tmp_path) as directory:
        written = tomlkit.parse((directory / ".cargo" / "config.toml").read_text()).unwrap()

    assert written == {
        "build": {"target-dir": str(tmp_path / "out")},
        "registries": {"mine": {"index": "sparse+https://example.com/"}},
    }


def test_no_build_can_reach_the_settings_carried(tmp_path: Path):
    """They can hold a registry token, from above the project too."""
    _configure(tmp_path, '[registries.mine]\nindex = "x"\ntoken = "secret"\n')
    project = tmp_path / "project"
    project.mkdir()
    with cargo_setup_dir(project) as directory:
        assert "secret" in (directory / ".cargo" / "config.toml").read_text()
        policy = rust_build_policy(tmp_path / "another")
    granted = (*policy.ro_paths, *policy.rw_paths)
    assert not any(directory.is_relative_to(path) for path in granted)


def test_the_config_nearest_the_project_wins(tmp_path: Path):
    project = tmp_path / "outer" / "project"
    _configure(tmp_path / "outer", '[registries]\na = { index = "far" }\nb = { index = "far" }\n')
    _configure(project, '[registries.a]\nindex = "near"\n', name="config")
    _configure(project, '[registries.a]\nindex = "ignored: cargo prefers `config`"\n')

    registries = carried_config(project)["registries"]

    assert registries == {"a": {"index": "near"}, "b": {"index": "far"}}


def test_a_patch_may_be_a_version_alone(tmp_path: Path):
    _configure(tmp_path, (
        '[patch."https://example.com/a"]\na = "0.1.0"\nb = { path = "b", version = "1" }\n'
    ))
    assert carried_config(tmp_path)["patch"] == {
        "https://example.com/a": {"a": "0.1.0", "b": {"path": str(tmp_path / "b"), "version": "1"}}
    }


def test_included_config_files_are_followed(tmp_path: Path):
    """The including file wins, then the last include. Each resolves paths against its own place."""
    _configure(tmp_path, 'include = ["a.toml", { path = "../shared/cfg/b.toml" }]\n'
               '[registries.x]\nindex = "main"\n')
    _configure(tmp_path, 'include = "config.toml"\n[registries]\nx = { index = "a" }\n'
               'y = { index = "a" }\n[build]\nrustc = "planted"\n', name="a.toml")
    (tmp_path / "shared" / "cfg").mkdir(parents=True)
    (tmp_path / "shared" / "cfg" / "b.toml").write_text(
        '[registries.y]\nindex = "b"\n[source.v]\ndirectory = "vendor"\n'
    )
    assert carried_config(tmp_path) == {
        "registries": {"x": {"index": "main"}, "y": {"index": "b"}},
        "source": {"v": {"directory": str(tmp_path / "shared" / "vendor")}},
    }


def test_the_users_own_config_is_left_to_cargo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Cargo reads it whole as ``$CARGO_HOME``. A project under ``$HOME`` also has it above."""
    monkeypatch.setenv("CARGO_HOME", str(tmp_path / ".cargo"))
    _configure(tmp_path, '[registries.a]\nindex = "x"\n')
    assert carried_config(tmp_path / "project") == {}


@pytest.mark.parametrize("text", ["not toml [", 'registries = 1\nsource = "x"\n[patch]\na = 2\n'])
def test_a_config_cargo_would_reject_is_left_to_cargo(tmp_path: Path, text: str):
    _configure(tmp_path, text)
    with cargo_setup_dir(tmp_path):
        pass


def test_a_directory_inside_a_package_finds_the_packages_manifest(project: Path):
    assert manifest_of(project / "src") == project / "Cargo.toml"
    assert manifest_of(project) == project / "Cargo.toml"
