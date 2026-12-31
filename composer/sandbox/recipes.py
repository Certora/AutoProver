"""Ready-made :class:`SandboxPolicy` recipes.

The seam (:mod:`composer.sandbox.policy`) is mechanism- *and* workload-agnostic;
this module holds opinionated builders for common workloads. :func:`rust_build_policy`
covers "compile and/or run Rust" (``cargo build-sbf``, ``cargo build``, ``crucible
run``): it grants the workdir read-write, the discoverable Rust/Solana toolchains
read-only, the device nodes the toolchain needs, and an env allowlist — with the
network off. Any Rust backend reuses it; Crucible adds its own paths via ``extra_ro``.

Paths are included only if they exist, so the same recipe works across machines
with different toolchain layouts (and the escape-test gate can prove exactly what
was and wasn't granted).
"""

import os
import tempfile
from collections.abc import Mapping
from pathlib import Path
from types import MappingProxyType

from composer.layout import INTERNAL_DIR
from composer.sandbox.policy import SandboxPolicy

# Benign build vars passed through to the child (values read from the current env).
# Never secrets — the whole point is that secrets are *not* inherited.
DEFAULT_ENV_PASSTHROUGH: tuple[str, ...] = (
    "PATH",
    "HOME",
    "TERM",
    "LANG",
    "LC_ALL",
    "USER",
    "LOGNAME",
    "TMPDIR",
    "CARGO_HOME",
    "RUSTUP_HOME",
    "SSL_CERT_FILE",
    "SSL_CERT_DIR",
)

#: The private, per-run scratch a sandboxed build gets *under the workdir* (see the ``TMPDIR``
#: redirect in :func:`rust_build_policy`). Placed under ``INTERNAL_DIR`` with every other generated
#: non-deliverable, which keeps it out of both the source tools' view and the prover's upload.
SANDBOX_INTERNAL_DIR = INTERNAL_DIR / "sandbox"
SANDBOX_TMP_DIR = SANDBOX_INTERNAL_DIR / "tmp"

def platform_tools_root(environ: Mapping[str, str]) -> Path:
    """Where the Solana platform tools are: ``$CERTORA_PLATFORM_TOOLS_ROOT``, else where
    ``cargo certora-sbf`` installs them by default.

    The Solana image sets the variable, because its tools live in a root-owned tree outside the
    world-writable ``$HOME`` (``scripts/Dockerfile.solana``). Empty reads as unset.
    """
    return Path(environ.get("CERTORA_PLATFORM_TOOLS_ROOT") or Path.home() / ".cache" / "solana")


PLATFORM_TOOLS_ROOT = platform_tools_root(os.environ)

# Read-only system directories the toolchain + its dynamic linker need. ``/etc`` is
# included because glibc NSS (``getpwuid`` via ``getuser``, CA-cert lookup) reads
# ``/etc/passwd`` / ``/etc/nsswitch.conf``; it holds no AutoProver secret (those are
# in the scrubbed env and in files we never grant). The escape gate must therefore
# probe a *planted* host file / the parent's environ, not ``/etc/passwd``.
_SYSTEM_RO: tuple[str, ...] = ("/usr", "/bin", "/sbin", "/lib", "/lib64", "/etc")

# Device nodes the toolchain opens (rw so ``/dev/null`` writes work). Granting the
# node files — not the whole ``/dev`` tree; ``mknod`` stays blocked (no capability).
_DEV_NODES: tuple[str, ...] = (
    "/dev/null",
    "/dev/zero",
    "/dev/full",
    "/dev/random",
    "/dev/urandom",
    "/dev/tty",
)


#: Where :func:`sandbox_cargo_home` is, when it is not under the user's cache directory.
CARGO_HOME_ENV = "COMPOSER_SANDBOX_CARGO_HOME"


class CargoHomeWritable(ValueError):
    """A policy would let a build write in the cargo home that unconfined commands trust."""

    def __init__(self, cargo_home: Path, granted: Path):
        super().__init__(
            f"The sandbox's cargo home {cargo_home} overlaps {granted}, which the build can write. "
            f"Set {CARGO_HOME_ENV} to a directory apart from it."
        )


class CargoHomeExposesCredentials(ValueError):
    """The sandbox's cargo home is, or contains, the user's own, which holds registry tokens."""

    def __init__(self, cargo_home: Path, users: Path):
        super().__init__(
            f"The sandbox's cargo home {cargo_home} holds the user's own cargo home {users}. Builds "
            f"can read all of it, registry tokens included. Set {CARGO_HOME_ENV} to a directory of "
            "its own."
        )


class SetupDirectoryGranted(ValueError):
    """A policy would let a build reach the directory unconfined setup commands run in."""

    def __init__(self, setup: Path, granted: Path):
        super().__init__(
            f"Unconfined setup commands run in {setup}, which overlaps {granted}, a directory the "
            "build can reach. Cargo settings are copied there, registry tokens included. Use a "
            f"project directory and a {CARGO_HOME_ENV} apart from it."
        )


def _user_cache() -> Path:
    cache = os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache"
    return (Path(cache) / "autoprover").resolve()


def cargo_setup_root() -> Path:
    """Where unconfined cargo commands get a directory to run in. No build may reach it.

    Always in the user's cache directory. Cargo reads the config of every directory above the one
    it runs in, and :func:`sandbox_cargo_home` can be set to somewhere under the shared ``/tmp``.
    """
    return _user_cache() / "setup"


def sandbox_cargo_home() -> Path:
    """The ``CARGO_HOME`` of confined builds, and of the unconfined commands that fill it.

    ``$COMPOSER_SANDBOX_CARGO_HOME``, else ``autoprover/cargo`` in the user's cache directory.

    Unconfined commands fetch into it, with the network. Builds read it and cannot write it. Cargo
    takes instructions from this directory: ``config.toml`` can name programs to run, and so can the
    git config of a cached repository. It also trusts an unpacked crate without checking it again.
    So nothing here may come from a project or from a build, and with that, runs can share it.

    It is not the user's own cargo home. That one holds registry tokens, and a container's may be
    read-only.
    """
    if chosen := os.environ.get(CARGO_HOME_ENV):
        return Path(chosen).resolve()
    return _user_cache() / "cargo"


def prepare_sandbox_cargo_home() -> Path:
    """:func:`sandbox_cargo_home`, created, with the user's global cargo config copied in.

    Every cargo command that uses this home calls this first, unconfined ones included: the first
    is usually an online read or fetch, and without the config it would go without registry
    mirrors, ``[source]`` replacement, or ``net.git-fetch-with-cli``.

    ``credentials.toml`` is not copied. A confined build can read this home, so a token copied here
    is a token handed to its ``build.rs``. A registry that needs one cannot be fetched from under
    confinement. Raises :class:`CargoHomeExposesCredentials` when this home would hold one anyway.
    """
    cargo_home, shared_cargo = sandbox_cargo_home(), user_cargo_home().resolve()
    if shared_cargo.is_relative_to(cargo_home):
        raise CargoHomeExposesCredentials(cargo_home, shared_cargo)
    cargo_home.mkdir(parents=True, exist_ok=True)
    for cfg in ("config.toml", "config"):
        src, copy = shared_cargo / cfg, cargo_home / cfg
        if not src.is_file():
            copy.unlink(missing_ok=True)
        elif not copy.is_file() or copy.read_bytes() != src.read_bytes():
            # Another run may be reading the copy.
            with tempfile.NamedTemporaryFile(dir=cargo_home, delete=False) as fresh:
                fresh.write(src.read_bytes())
            os.replace(fresh.name, copy)
    return cargo_home


def user_cargo_home() -> Path:
    """The cargo home of the user running this process."""
    return Path(os.environ.get("CARGO_HOME") or Path.home() / ".cargo")


def shared_cargo_ro_paths(cargo_home: str | Path) -> tuple[Path, ...]:
    """RO subtrees of the *shared* cargo home that sandboxed builds may need.

    Never grants the cargo-home **root**: that directory often holds
    ``credentials.toml`` / ``credentials`` (crates.io and private-registry tokens).
    Landlock PathBeneath is hierarchical, so granting the root would leak those.

    Today only ``bin/`` is granted (the ``cargo`` / ``cargo-*`` shims on ``PATH``).
    Offline deps live in :func:`sandbox_cargo_home`, so the shared ``registry/``
    and ``git/`` trees are not required.
    """
    bin_dir = Path(cargo_home) / "bin"
    return (bin_dir,) if bin_dir.is_dir() else ()


def git_config_ro_paths(home: str | Path) -> tuple[Path, ...]:
    """Read-only paths of the global git config files a git-dependency build needs.

    Cargo resolves a ``[patch.crates-io]`` git source through libgit2. libgit2
    reads the global config before it will open the cached repository. If that
    read is denied, it does not fall back to "no user config" — it reports the
    source as unopenable, and cargo surfaces that as:

        Unable to update https://…: can't checkout from '…': you are in the offline mode (--offline)

    That looks like a network error even when the cache is fully warm, so
    pre-fetching does not help. Any project that patches a dependency onto a
    git repo hits this, including an Anchor fork.

    Grant the files themselves, never ``$HOME`` and never ``~/.config``.
    Landlock PathBeneath is hierarchical, so granting a directory would give
    an untrusted ``build.rs`` the rest of the home directory. The remaining
    exposure is the git config itself: it can name a credential helper, and a
    badly configured checkout can put a token in ``url.*.insteadOf``. That is
    the cost of building a git dependency at all.

    Do not substitute a private ``$HOME``. That silently relocates rustup's
    and ``cargo-build-sbf``'s toolchain lookups, and the build then fails much
    later complaining about downloading Rust.
    """
    xdg = os.environ.get("XDG_CONFIG_HOME")
    candidates = [
        Path(home) / ".gitconfig",
        Path(xdg) / "git" / "config" if xdg else Path(home) / ".config" / "git" / "config",
    ]
    if override := os.environ.get("GIT_CONFIG_GLOBAL"):
        candidates.append(Path(override))
    return tuple(p for p in candidates if p.exists())


def rust_build_policy(
    workdir: str | Path,
    *,
    extra_ro: tuple[Path, ...] = (),
    extra_rw: tuple[Path, ...] = (),
    env_passthrough: tuple[str, ...] = DEFAULT_ENV_PASSTHROUGH,
    env: Mapping[str, str] = MappingProxyType({}),
    offline: bool = True,
    mem_bytes: int | None = None,
    cpu_seconds: int | None = None,
    nproc: int | None = None,
    fsize_bytes: int | None = None,
) -> SandboxPolicy:
    """Build a network-off policy for compiling/running Rust in ``workdir``.

    ``env`` sets variables in the child on top of ``env_passthrough``. The ones this policy
    owns (``CARGO_HOME``, the temp dirs, ``CARGO_NET_OFFLINE``) cannot be overridden.

    Grants: ``workdir`` + the device nodes (+ ``extra_rw``) read-write; the Rust
    toolchain (``RUSTUP_HOME``), the shared cargo **bin/** only (not the cargo-home
    root — see :func:`shared_cargo_ro_paths`), the global git config files (see
    :func:`git_config_ro_paths`), Solana platform-tool directories, the system dirs,
    :func:`sandbox_cargo_home`, and ``extra_ro`` read-only. Non-existent paths are dropped.

    Raises :class:`CargoHomeWritable` when a read-write grant overlaps that cargo home,
    :class:`SetupDirectoryGranted` when any grant overlaps :func:`cargo_setup_root`, and as
    :func:`prepare_sandbox_cargo_home` does.

    With ``offline`` (the default — the sandbox has no network, §5),
    ``CARGO_NET_OFFLINE=true`` is set in the child env. Spelled ``true`` because cargo parses
    this one as a config boolean and rejects anything else — ``=1`` aborts the build with
    "provided string was not `true` or `false`" *while still going to the network*, so the
    truthy-looking value is worse than no value at all. That one var forces every cargo offline,
    including the nested ``cargo`` that ``crucible run`` spawns to build the harness —
    so the deps must already be warm in :func:`sandbox_cargo_home`
    (:meth:`composer.cargo.session.CargoSession.warm`, run *outside* the sandbox first).
    """
    home = Path.home()
    rustup = Path(os.environ.get("RUSTUP_HOME", home / ".rustup"))
    cargo_home = prepare_sandbox_cargo_home()

    ro_candidates: list[Path] = [Path(p) for p in _SYSTEM_RO]
    ro_candidates += [
        rustup,
        # Shared cargo: bin/ only — never the home root (credentials.toml).
        *shared_cargo_ro_paths(user_cargo_home()),
        cargo_home,
        # The global git config, without which a git dependency cannot be opened at all.
        *git_config_ro_paths(home),
        # The platform tools cargo-build-sbf and cargo certora-sbf download.
        PLATFORM_TOOLS_ROOT,
        # The Solana CLI install: upstream cargo-build-sbf and its SBF SDK.
        home / ".local" / "share" / "solana",
    ]
    ro_candidates.extend(extra_ro)
    # Absolute paths only: the launcher opens each relative to *its* cwd (the workdir),
    # so a relative grant would resolve wrong. resolve() also canonicalizes symlinks.
    ro_paths = tuple(p.resolve() for p in ro_candidates if p.exists())

    dev = tuple(Path(d).resolve() for d in _DEV_NODES if Path(d).exists())
    wd = Path(workdir).resolve()
    rw_paths = (wd, *dev, *(p.resolve() for p in extra_rw))
    for granted in rw_paths:
        if cargo_home.is_relative_to(granted) or granted.is_relative_to(cargo_home):
            raise CargoHomeWritable(cargo_home, granted)
    setup = cargo_setup_root()
    for granted in (*ro_paths, *rw_paths):
        if setup.is_relative_to(granted) or granted.is_relative_to(setup):
            raise SetupDirectoryGranted(setup, granted)

    child_env = {name: os.environ[name] for name in env_passthrough if name in os.environ}
    child_env |= env
    if offline:
        child_env["CARGO_NET_OFFLINE"] = "true"
    # A private temp dir UNDER the (writable) workdir, so tools that need scratch space
    # — notably the linker, which writes to $TMPDIR (default /tmp) during `cargo build` —
    # work without granting the shared /tmp (which may hold host/other-run secrets and
    # would defeat the escape test). Created here so $TMPDIR points at an existing dir.
    sandbox_tmp = wd / SANDBOX_TMP_DIR
    sandbox_tmp.mkdir(parents=True, exist_ok=True)
    for var in ("TMPDIR", "TMP", "TEMP"):
        child_env[var] = str(sandbox_tmp)

    # The user's own cargo home is not granted; only its bin/ is (above).
    child_env["CARGO_HOME"] = str(cargo_home)

    return SandboxPolicy(
        rw_paths=rw_paths,
        ro_paths=ro_paths,
        env_allowlist=child_env,
        network=False,
        mem_bytes=mem_bytes,
        cpu_seconds=cpu_seconds,
        nproc=nproc,
        fsize_bytes=fsize_bytes,
    )
