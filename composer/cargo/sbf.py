"""Solana verification build: ``cargo certora-sbf`` and its JSON output.

The slow compile gate. :mod:`composer.cargo.session` is the fast one.

``cargo certora-sbf --json`` prints the build manifest on stdout and the
compile log on stderr. ``certoraSolanaProver`` reads that JSON from its build
script's stdout (``CertoraProver/certoraParseBuildScript.py``). This module
runs the build and writes a script that reruns the same command, confined the
same way.

The prover reruns the build. A saved manifest goes stale when sources move,
and the prover can then upload the wrong sources or a missing artifact.

Every build of a crate uses the workspace's own target directory, so the
dependencies are compiled once for all of them. That makes the ``.so`` shared
too: a build with other features replaces it. A caller that runs several
builds of one crate must not start another until the prover's rerun of the
last one has uploaded its artifact. See
:func:`composer.spec.cvlr.prover.prepare_submission`.

The conf names a build script. On that path, ``set_rust_build_directory``
copies the Rust sources into ``.certora_sources``. With ``files``, it copies
the ``.so`` and nothing else. The prover's own from-sources path runs
``cargo certora-sbf`` unconfined, which the sandbox does not allow.
"""

import asyncio
import json
import logging
import os
import stat
import time
from dataclasses import dataclass
from importlib.resources import files
from pathlib import Path
from typing import Annotated, Literal

from pydantic import BaseModel, BeforeValidator, ConfigDict, ValidationError

from composer.cargo.rustup import toolchain_env
from composer.cargo.session import CargoSession, CompileFailed, CrossCheck, WarmFailed
from composer.cargo.setup_dir import cargo_setup_dir
from composer.sandbox.recipes import PLATFORM_TOOLS_ROOT

_log = logging.getLogger(__name__)

#: Certora's tool, not ``cargo-build-sbf``: it pins the platform-tools version
#: and prints the build manifest.
SBF_SUBCOMMAND = "certora-sbf"
SBF_TARGET = "sbpf-solana-solana"
#: The release of that subcommand the Solana images install
#: (:mod:`composer.scripts.solana_toolchain`).
SBF_SUBCOMMAND_VERSION = "0.3.5"

DEFAULT_BUILD_TIMEOUT_S: int = 1800  # 30 minutes

BUILD_TIMEOUT_ENV = "AUTOPROVER_SBF_BUILD_TIMEOUT"


def resolved_build_timeout_s() -> int:
    """Build timeout in seconds: ``DEFAULT_BUILD_TIMEOUT_S``, or the integer value of
    ``AUTOPROVER_SBF_BUILD_TIMEOUT`` when that env var is set. A non-integer env value is
    ignored with a warning."""
    default = DEFAULT_BUILD_TIMEOUT_S
    raw = os.environ.get(BUILD_TIMEOUT_ENV)
    if raw is None:
        return default
    try:
        return int(raw)
    except ValueError:
        _log.warning("Ignoring non-integer %s=%r", BUILD_TIMEOUT_ENV, raw)
        return default


class PlatformToolsMissing(RuntimeError):
    """The requested platform-tools version is not installed, and a confined
    build cannot download it the way ``cargo certora-sbf`` would unconfined."""

    def __init__(self, version: str):
        self.version = version
        super().__init__(f"Solana platform tools {version} are not installed.")


class SbfSubcommandMissing(RuntimeError):
    """``cargo certora-sbf`` is not installed."""

    def __init__(self):
        super().__init__("`cargo certora-sbf` is not installed.")


async def sbf_subcommand_version(toolchain: str | None) -> str:
    """What ``cargo certora-sbf --version`` prints, run with ``toolchain``
    (:func:`~composer.cargo.rustup.toolchain_env`).

    Runs the subcommand. Cargo also finds it under ``$CARGO_HOME/bin`` and the
    active toolchain's libexec, so a ``PATH`` search rejects working installs.
    A project's ``[alias]`` could stand in for it, so it does not run in the
    current directory.
    """
    with cargo_setup_dir() as cwd:
        try:
            proc = await asyncio.create_subprocess_exec(
                "cargo", SBF_SUBCOMMAND, "--version", cwd=cwd,
                env={**os.environ, **toolchain_env(toolchain)},
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            )
        except OSError as exc:
            raise SbfSubcommandMissing() from exc
        stdout, stderr = await proc.communicate()
    if proc.returncode != 0:
        _log.warning("cargo %s --version failed: %s", SBF_SUBCOMMAND, stderr.decode().strip())
        raise SbfSubcommandMissing()
    return stdout.decode().strip()


def _one_or_many(value: object) -> object:
    """``certoraParseBuildScript.add_solana_files_to_context`` reads a string as one path."""
    if value is None or value == "":
        return ()
    if isinstance(value, str):
        return (value,)
    if isinstance(value, list):
        return tuple(value)
    return value


type _SolanaFiles = Annotated[tuple[str, ...], BeforeValidator(_one_or_many)]


class BuildManifest(BaseModel):
    """Output of ``cargo certora-sbf --json``, checked against what the prover requires.

    ``project_directory`` is absolute. The other paths are relative to it.
    ``certoraParseBuildScript`` resolves them against ``project_directory``.
    """

    model_config = ConfigDict(frozen=True, extra="ignore", strict=True)

    #: The prover refuses a manifest that reports a failed build.
    success: Literal[True]
    project_directory: Path
    executables: str
    sources: tuple[str, ...]
    solana_inlining: _SolanaFiles = ()
    solana_summaries: _SolanaFiles = ()

    @property
    def artifact(self) -> Path:
        return self.project_directory / self.executables


class MalformedBuildManifest(ValueError):
    """``cargo certora-sbf --json`` printed something the prover would reject."""


def parse_manifest(stdout: str) -> BuildManifest:
    """Parse the build JSON into the shape ``certoraParseBuildScript`` accepts.

    A bad manifest fails here, before a prover run starts. During submission
    the same JSON is a ``CertoraUserInputError`` after the upload.
    """
    try:
        return BuildManifest.model_validate_json(stdout)
    except ValidationError as exc:
        _log.warning("unusable build manifest: %s", exc)
        raise MalformedBuildManifest("The Solana build's output could not be read.") from exc


@dataclass(frozen=True)
class Built:
    manifest: BuildManifest


type SbfVerdict = Built | CompileFailed


@dataclass(frozen=True)
class SbfRun:
    duration_ms: int
    verdict: SbfVerdict
    confined: bool

    @property
    def ok(self) -> bool:
        return isinstance(self.verdict, Built)


@dataclass(frozen=True)
class SbfBuild:
    """One ``cargo certora-sbf`` build. The gate runs it, and the build script reruns it."""

    manifest_path: Path
    features: tuple[str, ...] = ()
    tools_version: str | None = None

    def argv(self) -> list[str]:
        """The full command line, program included.

        ``--no-rustup`` is required. Without it the tool registers a
        ``certora-solana`` rustup toolchain and writes ``RUSTUP_HOME``, which
        is read-only under confinement.

        ``--platform-tools-root`` is passed rather than left to the tool's
        default, because the launcher drops ``$CERTORA_PLATFORM_TOOLS_ROOT``.
        """
        args = [
            "cargo",
            SBF_SUBCOMMAND,
            "--json",
            "--no-rustup",
            "--platform-tools-root",
            str(PLATFORM_TOOLS_ROOT),
            "--manifest-path",
            str(self.manifest_path),
        ]
        if self.tools_version is not None:
            args += ["--tools-version", self.tools_version]
        if self.features:
            args += ["--features", " ".join(self.features)]
        return args


def platform_tools_installed(version: str, *, root: Path = PLATFORM_TOOLS_ROOT) -> bool:
    return (root / version).is_dir()


#: The directories one platform-tools version unpacks into. v1.53 ships only the first.
PLATFORM_TOOLS_FLAVOURS = ("platform-tools-certora", "platform-tools")


def platform_tools_cargos(version: str, *, root: Path = PLATFORM_TOOLS_ROOT) -> tuple[Path, ...]:
    """``cargo`` binaries shipped with a platform-tools version.

    Not the cargo on ``PATH``. A git source's cache directory name depends on
    the cargo version, so a fetch with the host cargo misses the cache the
    platform-tools cargo reads. An offline build then reports ``can't checkout
    ... you are in the offline mode``.

    One version may contain both ``platform-tools`` and ``platform-tools-certora``.
    The tool picks which binary runs, so both are returned. They share the
    registry cache.
    """
    return tuple(
        cargo
        for flavour in PLATFORM_TOOLS_FLAVOURS
        if (cargo := root / version / flavour / "rust" / "bin" / "cargo").is_file()
    )


def sbf_check(tools_version: str, *, root: Path = PLATFORM_TOOLS_ROOT) -> CrossCheck:
    """``cargo check`` for the target and profile ``cargo certora-sbf`` builds, using that
    version's cargo, rustc, and the C tools it passes to build scripts.

    From rustc 1.77, ``u128`` is 16-byte aligned on x86_64, so a layout assertion that holds under
    the SBF compiler can fail on the host. The check shares the build's target directory, profile,
    and tools, so a build script or proc-macro compiled for one stays valid for the other.

    Raises :class:`PlatformToolsMissing` when ``tools_version`` has no cargo under ``root``.
    """
    for flavour in PLATFORM_TOOLS_FLAVOURS:
        tools = root / tools_version / flavour
        cargo = tools / "rust" / "bin" / "cargo"
        if not cargo.is_file():
            continue
        llvm = tools / "llvm" / "bin"
        return CrossCheck(
            cargo=cargo,
            args=("--release", "--target", SBF_TARGET),
            env={
                "RUSTC": str(tools / "rust" / "bin" / "rustc"),
                "CC": str(llvm / "clang"),
                "AR": str(llvm / "llvm-ar"),
                "OBJDUMP": str(llvm / "llvm-objdump"),
                "OBJCOPY": str(llvm / "llvm-objcopy"),
            },
        )
    raise PlatformToolsMissing(tools_version)


async def _warm_for_the_build_cargo(
    session: CargoSession, tools_version: str, manifest_path: Path
) -> None:
    """Fetch with the cargos the chain build will run. Confined builds only.

    A fetch failure is logged. The later build names the crate it could not find.
    """
    for cargo in platform_tools_cargos(tools_version):
        if session.already_warmed(cargo):
            continue
        outcome = await session.warm(manifest_dirs=(manifest_path.parent,), cargo=cargo)
        if isinstance(outcome, WarmFailed):
            _log.warning(
                "cargo fetch with %s (platform-tools %s) did not complete: %s",
                cargo, tools_version, outcome.diagnostics,
            )


async def sbf_build(session: CargoSession, build: SbfBuild) -> SbfRun:
    """Run ``cargo certora-sbf`` in ``session``'s workdir, confined.

    A missing toolchain raises :class:`PlatformToolsMissing`. An operator
    installs it. Build JSON the prover would reject raises
    :class:`MalformedBuildManifest`: the tool is at fault, not the sources. A
    failed compile returns rustc's diagnostics.
    """
    tools_version = build.tools_version
    if tools_version is not None and session.confined:
        if not platform_tools_installed(tools_version):
            raise PlatformToolsMissing(tools_version)
        await _warm_for_the_build_cargo(session, tools_version, build.manifest_path)
    program, *args = build.argv()
    started = time.perf_counter()
    built = await session.run_confined(program, args, timeout_s=resolved_build_timeout_s())
    elapsed = int((time.perf_counter() - started) * 1000)
    if built.exit_code != 0:
        return SbfRun(
            elapsed,
            CompileFailed(diagnostics=built.stderr.strip(), exit_code=built.exit_code),
            session.confined,
        )
    return SbfRun(elapsed, Built(parse_manifest(built.stdout)), session.confined)


def build_command_path(script: Path) -> Path:
    """The command file a build script reads, which sits beside it."""
    return script.with_suffix(".json")


async def write_build_script(
    session: CargoSession, build: SbfBuild, *, into: Path, name: str
) -> Path:
    """Write the ``build_script`` the conf points at into ``into``, and return its path.

    The prover runs the script unconfined, and the script reads its
    confinement, the ``argv_prefix`` from :meth:`CargoSession.backend_spec`
    (``docs/command-sandbox.md`` §4), from the command file beside it. A build
    that could rewrite either file could run the next build unconfined, so
    ``into`` must be a directory no build in ``session`` can write. The caller
    creates and removes it. If the provider cannot confine, this raises before
    anything is written.

    ``name`` separates scripts when several submissions share ``into``.
    """
    if session.confined and session.build_can_write(into):
        raise ValueError(f"{into} is writable by the confined build, so it cannot hold the build script")
    spec = await session.backend_spec(timeout_s=resolved_build_timeout_s())
    script = into.resolve() / f"{name}.py"
    build_command_path(script).write_text(
        json.dumps(
            {
                "cwd": str(session.workdir.resolve()),
                "argv_prefix": spec["argv_prefix"],
                "argv": build.argv(),
                # The prover runs the script in its own environment, so the toolchain is stored here.
                "env": session.toolchain_env,
                "timeout_s": spec["timeout_s"],
            },
            indent=2,
        )
    )
    script.write_text((files("composer.cargo") / "sbf_build_script.py").read_text())
    # certoraRun execs the script directly, so the shebang needs the execute bit.
    script.chmod(script.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return script
