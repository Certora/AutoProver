"""What the container images have to agree with the code about.

``docs/cvlr-backend-plan.md`` §7.8 gives the Solana image the Rust toolchain and the platform-tools
release a CVLR run builds with. Everything in [scripts/Dockerfile.solana](../scripts/Dockerfile.solana)
that is *also* stated in Python is a drift hazard, and the drift is silent in the worst way: the
image builds, the container starts, preflight passes — the fast tier is a plain ``cargo check`` and
cares about none of this — and the run fails at its first submission, several agents in, with a
message about a toolchain version nobody chose.

These are cheap text assertions rather than a build, because building the image takes tens of
minutes and downloads gigabytes. What they cover is the part a reviewer cannot see: files that have
to say the same thing.
"""

import re
from pathlib import Path

import pytest

from composer.cargo.sbf import SBF_SUBCOMMAND_VERSION
from composer.cargo.symbols import RUSTFILT_VERSION
from composer.scripts.solana_toolchain import (
    REQUIRED_ENV,
    RemoveTree,
    RequireDir,
    Run,
    toolchain_steps,
)
from composer.spec.cvlr.conf import HOST_RUST_TOOLCHAIN, PLATFORM_TOOLS_VERSION

_SCRIPTS = Path(__file__).parent.parent / "scripts"
_BASE_DOCKERFILE = _SCRIPTS / "Dockerfile"
_SOLANA_DOCKERFILE = _SCRIPTS / "Dockerfile.solana"
_ENTRYPOINT = _SCRIPTS / "autoprove-entrypoint.sh"


def test_the_solana_image_states_no_version_of_its_own():
    """The versions come from ``composer.scripts.solana_toolchain``, which reads them from the code
    that uses them. A version ARG here would be a second source the cloud image does not share."""
    text = _SOLANA_DOCKERFILE.read_text()
    for name in ("RUST_VERSION", "CARGO_CERTORA_SBF_VERSION", "SOLANA_TOOLS_VERSION", "RUST_NIGHTLY"):
        assert f"ARG {name}" not in text


@pytest.mark.parametrize("step", ["toolchain", "gitconfig"])
def test_the_solana_image_runs_every_toolchain_step(step):
    assert f"python -m composer.scripts.solana_toolchain {step}" in _SOLANA_DOCKERFILE.read_text()


def test_the_solana_image_sets_what_the_toolchain_steps_and_the_sandbox_read():
    env = re.search(r"^ENV (.*?)(?:\n\n|\Z)", _SOLANA_DOCKERFILE.read_text(), re.MULTILINE | re.DOTALL)
    assert env is not None
    for name in REQUIRED_ENV:
        assert f"{name}=" in env[1]


def test_the_toolchain_steps_install_the_versions_every_build_uses():
    """A confined build cannot fetch platform tools or a toolchain: the image holds what a run can
    use, and the runtime user cannot write the image's rustup home."""
    steps = toolchain_steps(
        {"CARGO_HOME": "/c", "CERTORA_PLATFORM_TOOLS_ROOT": "/t", "RUSTUP_HOME": "/r"}
    )
    commands = " ".join(" ".join(s.argv) for s in steps if isinstance(s, Run))
    assert f"--default-toolchain {HOST_RUST_TOOLCHAIN}" in commands
    assert f"--tools-version {PLATFORM_TOOLS_VERSION}" in commands
    assert f"--version {SBF_SUBCOMMAND_VERSION}" in commands
    assert RequireDir(Path("/t") / PLATFORM_TOOLS_VERSION) in steps


def test_the_base_image_carries_no_rust_toolchain():
    """Each chain's toolchain is its own image layered on the base one, so that an EVM run does not
    carry gigabytes it never invokes and two chains need not agree on a Rust version. Folding this
    one back into the base would work, and would quietly take that back."""
    assert "rustup" not in _BASE_DOCKERFILE.read_text()


@pytest.mark.parametrize("command", ["console-solana", "tui-solana"])
def test_the_entrypoint_guards_both_solana_front_ends(command):
    """The console and the TUI reach the same pipeline, so a guard on one of them is a guard the
    other run finds out about from a fail-closed provider error instead."""
    case = re.search(r"^  (\S*console-solana\S*)\)$", _ENTRYPOINT.read_text(), re.MULTILINE)
    assert case is not None, f"{_ENTRYPOINT} has no console-solana case"
    assert command in case[1].split("|")


def test_the_solana_image_does_not_chmod_its_toolchain_trees():
    """``chmod`` makes overlayfs copy a file up into the layer that runs it whether or not the mode
    changes, so a recursive pass over the ~3 GB of Rust and platform tools would store a second copy
    of all of it. The installers write under umask 022, so the runtime user can already read them —
    but that is invisible from the outside, and adding a tidy ``chmod -R`` here would double the
    image with no symptom anyone would notice."""
    assert "chmod -R" not in _SOLANA_DOCKERFILE.read_text()


def test_the_solana_image_restores_the_host_c_toolchain():
    """``cargo check`` links the project's build scripts for the host and the SBF build links every
    proc-macro, so an image with the Solana toolchain and no ``cc`` fails at the first compile with
    a linker error about a crate the author never wrote. The base image purges ``build-essential``
    once its own wheels are built, which makes restoring it this image's job."""
    assert "build-essential" in _SOLANA_DOCKERFILE.read_text()


def test_the_toolchain_steps_install_the_demangler_the_prover_uses():
    """Without ``rustfilt`` the check that each summary directive matches a symbol in the build is
    skipped with only a warning, so an image that lacks it runs every unit without that check and
    nothing fails."""
    steps = toolchain_steps({"CARGO_HOME": "/c", "CERTORA_PLATFORM_TOOLS_ROOT": "/t"})
    install = Run(("cargo", "install", "--locked", "rustfilt", "--version", RUSTFILT_VERSION))
    assert steps.index(install) < steps.index(RemoveTree(Path("/c/registry")))


# ---------------------------------------------------------------------------------------------
# The Soroban image (scripts/Dockerfile.soroban), which composer.scripts.soroban_toolchain fills

_SOROBAN_DOCKERFILE = _SCRIPTS / "Dockerfile.soroban"


@pytest.mark.parametrize("step", ["toolchain", "gitconfig"])
def test_the_soroban_image_runs_every_toolchain_step(step):
    assert f"python -m composer.scripts.soroban_toolchain {step}" in _SOROBAN_DOCKERFILE.read_text()


def test_the_soroban_image_sets_what_its_toolchain_steps_and_the_sandbox_read():
    from composer.scripts.soroban_toolchain import REQUIRED_ENV as SOROBAN_REQUIRED_ENV

    env = re.search(r"^ENV (.*?)(?:\n\n|\Z)", _SOROBAN_DOCKERFILE.read_text(), re.MULTILINE | re.DOTALL)
    assert env is not None
    for name in SOROBAN_REQUIRED_ENV:
        assert f"{name}=" in env[1]


def test_the_soroban_toolchain_steps_install_both_toolchains_and_the_wasm_target():
    """The host toolchain reads the project's cargo metadata; the Soroban one, with its wasm
    target, checks and builds the contract. A confined build can fetch neither."""
    from composer.cargo.wasm import WASM_TARGET
    from composer.scripts.soroban_toolchain import toolchain_steps as soroban_steps
    from composer.spec.cvlr.conf import SOROBAN_RUST_TOOLCHAIN

    steps = soroban_steps({"CARGO_HOME": "/c", "RUSTUP_HOME": "/r"})
    commands = [" ".join(s.argv) for s in steps if isinstance(s, Run)]
    assert any(f"--default-toolchain {HOST_RUST_TOOLCHAIN}" in c for c in commands)
    assert (
        f"rustup toolchain install {SOROBAN_RUST_TOOLCHAIN} --profile minimal --target {WASM_TARGET}"
        in commands
    )
    assert RemoveTree(Path("/c") / "registry") in steps


def test_the_soroban_image_states_no_version_of_its_own():
    from composer.spec.cvlr.conf import SOROBAN_RUST_TOOLCHAIN

    text = _SOROBAN_DOCKERFILE.read_text()
    assert "ARG RUST_VERSION" not in text
    assert SOROBAN_RUST_TOOLCHAIN not in text
    assert HOST_RUST_TOOLCHAIN not in text


def test_the_soroban_image_restores_the_host_c_toolchain_and_does_not_chmod_it():
    text = _SOROBAN_DOCKERFILE.read_text()
    assert "build-essential" in text
    assert "chmod -R" not in text


@pytest.mark.parametrize("command", ["console-soroban", "tui-soroban"])
def test_the_entrypoint_guards_both_soroban_front_ends(command):
    case = re.search(r"^  (\S*console-soroban\S*)\)$", _ENTRYPOINT.read_text(), re.MULTILINE)
    assert case is not None, f"{_ENTRYPOINT} has no console-soroban case"
    assert command in case[1].split("|")
