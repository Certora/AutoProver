"""Typed ``cargo metadata`` for a Cargo workspace.

Answers two questions the host has to answer; an agent must not guess them:

* Which crate owns a source file — the ``source_unit`` half of
  :mod:`composer.rustapp.toolchain`, and the package name a build command needs.
* Which version of a dependency this build resolves. ``RUST_FORBIDDEN_READ``
  hides ``Cargo.lock`` from agents. Reading a different CVLR than the build
  compiles is worse than reading none.

``cargo metadata`` runs no build scripts and no proc-macros, so it needs no
confinement — unlike :mod:`composer.cargo.session` — as long as it does not run
in the project (:mod:`composer.cargo.setup_dir`). It does resolve the
dependency graph, which needs a warm cache or the network; see
:meth:`Workspace.read`'s ``offline``.
"""

import asyncio
import os
import shutil
import subprocess
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import parse_qs, urlsplit, urlunsplit

from pydantic import AliasChoices, BaseModel, ConfigDict, Field, ValidationError

from composer.cargo.features import CargoFeature
from composer.cargo.rustup import (
    ProjectToolchainUnusable,
    project_toolchain,
    require_toolchain,
    toolchain_env,
)
from composer.cargo.setup_dir import (
    MisplacedLockfile,
    cargo_setup_dir,
    manifest_of,
    refuse_misplaced_lockfile,
)

#: Crate types that make a target the library of its package. Bins, tests, and
#: examples are never the verification target.
LIB_CRATE_TYPES = frozenset({"lib", "rlib", "dylib", "cdylib", "staticlib", "proc-macro"})

#: A cold read resolves the graph and may download it, and a large program can take more than five
#: minutes. Same budget as :data:`composer.cargo.session.WARM_TIMEOUT_S`.
METADATA_TIMEOUT_S = 900


class CargoUnavailable(RuntimeError):
    """``cargo`` is not on ``PATH``, or could not be started."""


@dataclass(frozen=True)
class CargoFailed:
    """``cargo metadata`` exited non-zero. ``stderr`` is cargo's own explanation."""

    stderr: str

    def describe(self) -> str:
        return self.stderr.strip()


@dataclass(frozen=True)
class CargoTimedOut:
    seconds: int

    def describe(self) -> str:
        return (
            f"cargo metadata did not finish within {self.seconds}s; on a first read it may still "
            f"have been downloading dependencies"
        )


@dataclass(frozen=True)
class UnreadableMetadata:
    """``cargo metadata`` succeeded but printed output that does not validate."""

    error: str

    def describe(self) -> str:
        return f"cargo metadata printed output that could not be read: {self.error}"


#: Why :meth:`Workspace.read` has no workspace to return.
type MetadataFailure = CargoFailed | CargoTimedOut | UnreadableMetadata


class _CargoJson(BaseModel):
    """cargo adds fields across releases; only the ones read here are declared."""

    model_config = ConfigDict(frozen=True, extra="ignore")


class CargoTargetJson(_CargoJson):
    name: str
    src_path: Path
    #: Older cargos report only ``kind``.
    crate_types: tuple[str, ...] = Field(
        default=(), validation_alias=AliasChoices("crate_types", "kind")
    )


class CargoPackageJson(_CargoJson):
    id: str
    name: str
    version: str
    manifest_path: Path
    targets: tuple[CargoTargetJson, ...] = ()
    features: dict[CargoFeature, list[str]] = {}
    source: str | None = None


class CargoDepKindJson(_CargoJson):
    #: ``None`` for a normal dependency; otherwise ``"dev"`` or ``"build"``.
    kind: str | None = None


class CargoNodeDepJson(_CargoJson):
    pkg: str
    #: Cargos before 1.41 omit it. Read as normal, so a dependency is never dropped from a graph.
    dep_kinds: tuple[CargoDepKindJson, ...] = (CargoDepKindJson(),)


class CargoNodeJson(_CargoJson):
    id: str
    deps: tuple[CargoNodeDepJson, ...] = ()


class CargoResolveJson(_CargoJson):
    nodes: tuple[CargoNodeJson, ...] = ()


class CargoMetadataJson(_CargoJson):
    """The parts of ``cargo metadata --format-version 1`` output this module reads."""

    packages: tuple[CargoPackageJson, ...]
    workspace_root: Path
    workspace_members: tuple[str, ...] = ()
    target_directory: Path | None = None
    resolve: CargoResolveJson | None = None


@dataclass(frozen=True)
class LibTarget:
    """A package's library target.

    ``name`` is not always the package name; cargo allows them to differ, and
    the artifact is named after the target. ``src_path`` comes from cargo, not
    the ``src/lib.rs`` convention, because ``[lib] path`` can move it.
    """

    name: str
    src_path: Path
    crate_types: tuple[str, ...]

    @property
    def artifact_stem(self) -> str:
        return self.name.replace("-", "_")

    @property
    def builds_shared_object(self) -> bool:
        """Whether this target produces the loadable object the Solana prover needs.

        An ``rlib``-only package compiles and produces nothing to verify.
        """
        return "cdylib" in self.crate_types


@dataclass(frozen=True)
class RegistrySource:
    """A package from a ``registry+`` index. ``spelling`` is cargo's, verbatim."""

    spelling: str


@dataclass(frozen=True)
class GitBranch:
    name: str


@dataclass(frozen=True)
class GitTag:
    name: str


@dataclass(frozen=True)
class GitRev:
    rev: str


type GitReference = GitBranch | GitTag | GitRev


@dataclass(frozen=True)
class GitSource:
    """A package from a git repository.

    cargo spells it ``git+<url>[?branch=<b>|?tag=<t>|?rev=<r>][#<commit>]``.
    """

    spelling: str
    #: The repository URL as the manifest named it, without the reference or the commit.
    repository: str
    #: ``None`` when the manifest names no reference and cargo follows the default branch.
    reference: GitReference | None
    #: The commit the build resolved to.
    commit: str | None

    @classmethod
    def parse(cls, spelling: str) -> "GitSource":
        parts = urlsplit(spelling.removeprefix("git+"))
        query = parse_qs(parts.query)
        reference: GitReference | None = None
        if branch := query.get("branch"):
            reference = GitBranch(branch[0])
        elif tag := query.get("tag"):
            reference = GitTag(tag[0])
        elif rev := query.get("rev"):
            reference = GitRev(rev[0])
        return cls(
            spelling=spelling,
            repository=urlunsplit(parts._replace(query="", fragment="")),
            reference=reference,
            commit=parts.fragment or None,
        )

    def is_from(self, repository: str) -> bool:
        """Whether this is ``repository``, however the two URLs spell it.

        The scheme, a user, a trailing ``.git`` or ``/``, and case are ignored: ``https://`` and
        ``ssh://git@`` reach the same repository, and GitHub paths are case-insensitive.
        """
        return _repository_key(self.repository) == _repository_key(repository)


def _repository_key(url: str) -> tuple[str, str]:
    parts = urlsplit(url)
    path = parts.path.rstrip("/").removesuffix(".git")
    return (parts.hostname or "", path.lower())


@dataclass(frozen=True)
class OtherSource:
    """A source kind not distinguished here, such as an alternative registry's
    ``sparse+`` index."""

    spelling: str


type PackageSource = RegistrySource | GitSource | OtherSource


def _package_source(spelling: str | None) -> PackageSource | None:
    if spelling is None:
        return None
    if spelling.startswith("registry+"):
        return RegistrySource(spelling)
    if spelling.startswith("git+"):
        return GitSource.parse(spelling)
    return OtherSource(spelling)


@dataclass(frozen=True)
class CratePackage:
    name: str
    version: str
    manifest_path: Path
    lib: LibTarget | None
    features: tuple[CargoFeature, ...]
    #: ``None`` for a workspace member or a path dependency.
    source: PackageSource | None

    @property
    def root(self) -> Path:
        return self.manifest_path.parent

    @property
    def is_local(self) -> bool:
        return self.source is None


@dataclass(frozen=True)
class Workspace:
    root: Path
    target_directory: Path
    members: tuple[CratePackage, ...]
    #: Every package the graph resolves, members included.
    packages: tuple[CratePackage, ...]
    #: Each package's normal dependencies, as the resolved graph links them. Dev and build
    #: dependencies are left out: neither is linked into the package's library.
    links: Mapping[CratePackage, tuple[CratePackage, ...]] = field(default_factory=dict)

    @classmethod
    async def read(
        cls,
        project_root: Path,
        *,
        offline: bool = False,
        no_deps: bool = False,
        features: tuple[CargoFeature, ...] = (),
        toolchain: str | None = None,
        cargo_home: Path | None = None,
        timeout_s: int = METADATA_TIMEOUT_S,
    ) -> "Workspace | MetadataFailure":
        """The workspace containing ``project_root``, or why there is none.

        A failure covers no manifest, an unparseable one, or a graph that will not
        resolve, and carries cargo's own explanation; whether that is fatal is the
        caller's decision. Missing cargo raises: that is a machine problem, not a
        project problem.

        ``offline`` passes ``--offline``. Pass it when a warm cache is guaranteed;
        leave it off for the first read of an unseen project.

        ``no_deps`` passes ``--no-deps``: the members alone, with no graph resolved, so
        :attr:`packages` is :attr:`members` and :attr:`links` is empty.

        ``features`` selects the graph the verification build resolves. Pass it
        whenever the answer is about CVLR. A scaffolded project marks CVLR crates
        ``optional = true`` behind the ``certora`` feature; a default-feature read
        then reports them as absent. Features resolve against the package cargo
        considers current, so pass the package directory as ``project_root`` when
        naming one.

        ``toolchain`` is the rustup toolchain to run cargo with, in place of the project's pin, as
        :attr:`~composer.cargo.session.CargoSession.toolchain` is for a session. Raises
        :class:`~composer.cargo.rustup.ToolchainMissing` when rustup does not have it.

        ``cargo_home`` is where cargo fetches the graph's crates to, in place of the process's
        ``CARGO_HOME``, which a confined install may not let the runtime user write
        (:attr:`~composer.cargo.session.CargoSession.cargo_home`).
        """
        payload = await asyncio.to_thread(
            _cargo_metadata,
            project_root,
            offline=offline,
            no_deps=no_deps,
            features=features,
            toolchain=toolchain,
            cargo_home=cargo_home,
            timeout_s=timeout_s,
        )
        return parse_metadata(payload) if isinstance(payload, CargoMetadataJson) else payload

    def owning(self, path: Path) -> CratePackage | None:
        """The member whose directory contains ``path``. Deepest match, so a nested
        crate wins over the workspace-root package that also contains it."""
        try:
            resolved = path.resolve()
        except OSError:
            return None
        containing = [m for m in self.members if resolved.is_relative_to(m.root)]
        return max(containing, key=lambda m: len(m.root.parts)) if containing else None

    def member(self, name: str) -> CratePackage | None:
        """Unique when present: cargo refuses a workspace with two members of one name."""
        return next((m for m in self.members if m.name == name), None)

    def resolved(self, name: str) -> tuple[CratePackage, ...]:
        """Every copy of ``name`` this build compiles against, member or not.

        Usually one. A graph holds several when dependents require semver-incompatible
        releases, or the same release from different sources, and cargo builds each.
        """
        return tuple(p for p in self.packages if p.name == name)

    def linked_into(self, package: CratePackage) -> tuple[CratePackage, ...]:
        """``package`` and every package its library links, transitively.

        Narrower than :attr:`packages`, which also holds what other members and every dev and
        build dependency resolve: a copy that is only a sibling member's dev-dependency is never
        compiled into this package, and cannot meet its types.
        """
        seen = {package: None}
        frontier = [package]
        while frontier:
            for dep in self.links.get(frontier.pop(), ()):
                if dep not in seen:
                    seen[dep] = None
                    frontier.append(dep)
        return tuple(seen)

    def family(self, prefix: str) -> tuple[CratePackage, ...]:
        """Every resolved package named ``prefix`` or ``prefix-*``.

        Crate families are a naming convention, not a cargo feature (``cvlr``
        pulls in ``cvlr-asserts``, ``cvlr-log``, …).
        """
        return tuple(
            p for p in self.packages if p.name == prefix or p.name.startswith(f"{prefix}-")
        )


def _lib_target(raw: CargoPackageJson) -> LibTarget | None:
    for target in raw.targets:
        if LIB_CRATE_TYPES.intersection(target.crate_types):
            return LibTarget(
                name=target.name, src_path=target.src_path, crate_types=target.crate_types
            )
    return None


def _package(raw: CargoPackageJson) -> CratePackage:
    return CratePackage(
        name=raw.name,
        version=raw.version,
        manifest_path=raw.manifest_path,
        lib=_lib_target(raw),
        features=tuple(sorted(raw.features)),
        source=_package_source(raw.source),
    )


def parse_metadata(payload: CargoMetadataJson) -> Workspace:
    """Build a :class:`Workspace` from validated ``cargo metadata --format-version 1`` output."""
    by_id = {raw.id: _package(raw) for raw in payload.packages}
    root = payload.workspace_root
    nodes = payload.resolve.nodes if payload.resolve is not None else ()
    links = {
        by_id[node.id]: tuple(
            by_id[dep.pkg]
            for dep in node.deps
            if dep.pkg in by_id and any(k.kind is None for k in dep.dep_kinds)
        )
        for node in nodes
        if node.id in by_id
    }
    return Workspace(
        root=root,
        target_directory=payload.target_directory or root / "target",
        members=tuple(by_id[i] for i in payload.workspace_members if i in by_id),
        packages=tuple(by_id.values()),
        links=links,
    )


def _cargo_metadata(
    project_root: Path,
    *,
    offline: bool,
    no_deps: bool,
    features: tuple[CargoFeature, ...],
    toolchain: str | None,
    cargo_home: Path | None,
    timeout_s: int,
) -> CargoMetadataJson | MetadataFailure:
    if shutil.which("cargo") is None:
        raise CargoUnavailable(
            "cargo is not on PATH; a Rust chain's toolchain cannot be resolved without it"
        )
    if toolchain is not None:
        require_toolchain(toolchain)
    else:
        try:
            toolchain = project_toolchain(project_root)
        except ProjectToolchainUnusable as exc:
            return CargoFailed(str(exc))
    manifest = manifest_of(project_root.resolve())
    try:
        refuse_misplaced_lockfile(manifest)
    except MisplacedLockfile as exc:
        return CargoFailed(str(exc))
    args = ["cargo", "metadata", "--format-version", "1", "--manifest-path", str(manifest)]
    if offline:
        args.append("--offline")
    if no_deps:
        args.append("--no-deps")
    if features:
        args += ["--features", ",".join(features)]
    overrides = {
        **toolchain_env(toolchain),
        **({"CARGO_HOME": str(cargo_home)} if cargo_home is not None else {}),
    }
    if cargo_home is not None:
        cargo_home.mkdir(parents=True, exist_ok=True)
    try:
        with cargo_setup_dir(project_root) as cwd:
            completed = subprocess.run(
                args,
                cwd=cwd,
                capture_output=True,
                text=True,
                timeout=timeout_s,
                env={**os.environ, **overrides} if overrides else None,
            )
    except subprocess.TimeoutExpired:
        return CargoTimedOut(timeout_s)
    except OSError as exc:
        raise CargoUnavailable(f"cargo could not be started: {exc}") from exc
    if completed.returncode != 0:
        return CargoFailed(completed.stderr)
    try:
        return CargoMetadataJson.model_validate_json(completed.stdout)
    except ValidationError as exc:
        return UnreadableMetadata(str(exc))

