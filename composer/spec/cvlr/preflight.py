"""Scaffold a CVLR project, then check that the scaffold compiles.

:meth:`composer.pipeline.core.PipelineBackend.preflight` runs in the same task group as system
analysis (``docs/formalization-abstraction.md`` §2), so a failure here cancels the analysis. A
project that cannot compile with the harness in is not handed on.

:func:`prepare_workspace` writes files. :func:`gate_workspace` compiles. The compile sits on the
run's CPU budget (``PipelineRun.cpu_runner``), the same split as
:mod:`composer.rustapp.adapter`. One function that did both could not be placed on either side
of that line.

Three outcomes are refusals, all :class:`~composer.spec.cvlr.scaffold.Blocked`: a package that
builds no loadable object, a project on a CVLR release other than the one this build is pinned to,
and a CVLR pin that does not match the platform generation the project is already on.
"""

import logging
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path

from composer.cargo.features import CargoFeature
from composer.cargo.metadata import CargoUnavailable, CratePackage, Workspace
from composer.cargo.wasm import WasmIdentity
from composer.cargo.rustup import ToolchainMissing
from composer.cargo.sbf import PlatformToolsMissing, sbf_check
from composer.cargo.session import (
    CargoSession,
    CheckWith,
    CompileFailed,
    Compiled,
    CompileVerdict,
    HostCheck,
    WarmFailed,
)
from composer.pipeline.refusal import RunRefusal
from composer.sandbox.config import SandboxConfig
from composer.sandbox.recipes import prepare_sandbox_cargo_home
from composer.spec.cvlr.conf import (
    DEFAULT_FEATURE,
    HOST_RUST_TOOLCHAIN,
    PLATFORM_TOOLS_VERSION,
    SOROBAN_BUILD_ENV,
    SOROBAN_RUST_TOOLCHAIN,
)
from composer.spec.cvlr.crates import CvlrSources, Divergence
from composer.spec.cvlr.scaffold import (
    ScaffoldBlocked,
    ScaffoldPlan,
    apply,
    plan_scaffold,
    scaffold_for,
    select_generation,
)
from composer.spec.cvlr.reference import ChainReference
from composer.spec.cvlr.soroban_imports import ContractImport, build_imports, contract_imports
from composer.spec.cvlr.tree import ProjectSource

_log = logging.getLogger(__name__)


class PreflightFailed(RunRefusal):
    """The project cannot be prepared for verification, so the run stops.

    Separate from :class:`composer.rustapp.adapter.PreflightFailed`, which says the same thing
    for the Rust wheel. The message is what a reader sees, and it names this backend.
    """


@dataclass(frozen=True)
class CvlrPreflight:
    """What preflight learned. The pipeline carries this to ``prepare_system`` as ``Pre``.

    The scaffold plan is kept with the outcome. It records what was written, including a run
    that wrote nothing because the project was already set up.
    """

    workspace_root: Path
    package: str
    #: The package directory relative to the workspace root. The harness module is written here,
    #: and the build names this crate. Taken from the workspace the scaffold already used.
    package_dir: Path
    #: The library target's file stem. The built ``.so`` is named after it.
    artifact_stem: str
    #: Where cargo puts this workspace's builds, as cargo reported it. Soroban's build has to name
    #: its artifact's path (``cargo certora-sbf`` reports Solana's itself), and a project that moves
    #: its target directory in ``.cargo/config.toml`` is one a hardcoded ``target/`` would miss.
    target_directory: Path
    scaffold: ScaffoldPlan
    #: The files this run wrote, relative to :attr:`workspace_root`, in the order they were
    #: written. Empty when the project was already set up.
    applied: tuple[Path, ...]
    #: The CVLR crates the scaffolded graph resolves. Read after applying. Before that the
    #: project may not depend on CVLR at all.
    sources: CvlrSources
    #: Where the resolved crates and the reference set disagree. Only
    #: :class:`~composer.spec.cvlr.crates.Absent` can appear here: the scaffold refuses a project
    #: on another CVLR line before anything is written, and :func:`prepare_workspace` checks again
    #: afterwards. Kept so a run can say which reference-set crates this project does not have.
    gaps: tuple[Divergence, ...]
    #: What an edit to the program may write. Read from the same scaffolded graph as
    #: :attr:`sources`.
    source: ProjectSource
    #: The workspace contracts the package imports with ``contractimport!``, in build order. Each
    #: cargo session builds them before compiling the package (:mod:`~composer.spec.cvlr.soroban_imports`).
    #: Empty on Solana.
    contract_imports: tuple[ContractImport, ...] = ()

    def describe(self) -> str:
        lines = [self.scaffold.describe()]
        versions = ", ".join(f"{c.name} {c.version}" for c in self.sources.crates)
        lines.append(f"CVLR resolved: {versions or 'nothing'}")
        lines += [f"  gap: {g.describe()}" for g in self.gaps]
        return "\n".join(lines)


def _pick_package(workspace: Workspace, requested: str | None) -> CratePackage:
    """The package to verify.

    An explicit name is required when more than one member has a library target. Which program
    is under verification is not something the repository layout decides."""
    if requested is not None:
        member = workspace.member(requested)
        if member is None:
            raise PreflightFailed(
                f"{requested!r} is not a member of the workspace at {workspace.root} "
                f"(members: {', '.join(m.name for m in workspace.members)})"
            )
        return member
    verifiable = [m for m in workspace.members if m.lib is not None]
    if len(verifiable) == 1:
        return verifiable[0]
    raise PreflightFailed(
        f"the workspace at {workspace.root} has {len(verifiable)} packages with a library target "
        f"({', '.join(m.name for m in verifiable)}); name the one to verify"
    )


@dataclass(frozen=True)
class SelectedPackage:
    """Which package will be verified, resolved before any files are written.

    :func:`prepare_workspace` reaches the same package and then scaffolds. This only reads the
    workspace, so a workspace that needs a package named fails before anything is written.
    """

    workspace_root: Path
    name: str
    #: The package directory relative to the workspace root, the same relation as
    #: :attr:`CvlrPreflight.package_dir`. Both come from one workspace read.
    package_dir: Path
    #: The reference set for the platform generation the package is on
    #: (:func:`~composer.spec.cvlr.scaffold.select_generation`).
    reference: ChainReference


async def select_package(
    project_root: Path,
    package: str | None = None,
    *,
    candidates: Sequence[ChainReference],
    main_source: Path | None = None,
    cargo_home: Path | None = None,
) -> SelectedPackage:
    """Resolve ``package`` against the workspace at ``project_root``, and the reference set in
    ``candidates`` for the platform generation it is on.

    An explicit name wins. Otherwise the member that owns the main program's source file wins,
    which is cargo's own view of which member a path belongs to. A workspace with several
    library crates, which :func:`_pick_package` refuses on its own, needs no second flag.
    When neither a name nor a source file is available, the single-library rule applies,
    including its refusal.

    ``cargo_home`` is where the read fetches the graph to (:meth:`Workspace.read`). It should not
    be under ``project_root``: this reads the project as shipped, before the run has a copy.
    """
    workspace = await _workspace_at(project_root, cargo_home=cargo_home)
    owner = workspace.owning(main_source) if main_source is not None else None
    member = (
        owner
        if package is None and owner is not None and owner.lib is not None
        else _pick_package(workspace, package)
    )
    reference = select_generation(workspace, member, candidates)
    if reference is None:
        linked = workspace.linked_into(member)
        # An ordered set: the refusal names the witnesses in candidate order.
        witnesses = dict.fromkeys(w.name for r in candidates for w in r.platform.witnesses)
        builds = [
            f"{name} {', '.join(c.version for c in copies)}"
            for name in witnesses
            if (copies := [c for c in linked if c.name == name])
        ]
        supported = "; ".join(f"{r.platform.label} ({r.line()})" for r in candidates)
        raise PreflightFailed(
            f"{member.name} is on no platform generation this build supports. It builds "
            f"{', '.join(builds) or 'none of the platform crates that identify one'}. Supported: "
            f"{supported}."
        )
    return SelectedPackage(
        workspace_root=workspace.root,
        name=member.name,
        package_dir=member.root.resolve().relative_to(workspace.root.resolve()),
        reference=reference,
    )


async def _workspace_at(
    root: Path, *, features: tuple[CargoFeature, ...] = (), cargo_home: Path | None
) -> Workspace:
    try:
        workspace = await Workspace.read(
            root, features=features, toolchain=HOST_RUST_TOOLCHAIN, cargo_home=cargo_home
        )
    except (CargoUnavailable, ToolchainMissing) as exc:
        raise PreflightFailed(str(exc)) from exc
    if not isinstance(workspace, Workspace):
        raise PreflightFailed(
            f"Could not read the Cargo project at {root}:\n{workspace.describe()}"
        )
    return workspace


async def prepare_workspace(
    project_root: Path,
    *,
    reference: ChainReference,
    sandbox: SandboxConfig,
    package: str | None = None,
    chain: str = "solana",
    token_model: bool = False,
) -> CvlrPreflight:
    """Scaffold ``project_root`` and report what a run needs to know about it.

    Writes into the project it is given. For a pipeline run that is the copy the run owns. The
    harness files under ``src/certora/`` are replaced by AutoProver's. The project's manifests
    are only added to. A framework program's sources are rewritten to build with ``std``, and
    without the framework's allocator and panic handler, under the feature.

    ``reference`` is the set rather than a chain name because a run may narrow it, in exactly one
    way: a target that *is* the program a :class:`~composer.spec.cvlr.reference.ProgramModel`
    crate models must not be offered that model
    (:meth:`~composer.spec.cvlr.reference.ChainReference.withholding`). Every function this calls
    already takes the set, so passing it in removes a lookup rather than adding an argument.
    """
    # The cargo home the gate's warm fills (:attr:`composer.cargo.session.CargoSession.cargo_home`),
    # so these reads reuse the registry crates it fetched. Git sources are fetched again: these
    # reads use the host cargo, and the platform-tools cargo does not see the host cargo's git
    # checkouts (:func:`composer.cargo.sbf.platform_tools_cargos`).
    cargo_home = prepare_sandbox_cargo_home(project_root) if sandbox.enabled else None
    workspace = await _workspace_at(project_root, cargo_home=cargo_home)
    member = _pick_package(workspace, package)

    # The Soroban token model is per run, off unless asked for
    # (:attr:`~composer.spec.cvlr.scaffold.ChainScaffold.token_model`).
    policy = scaffold_for(chain)
    if token_model:
        policy = replace(policy, token_model=True)
    plan = plan_scaffold(workspace, member, reference, policy)
    _log.info("%s", plan.describe())
    try:
        applied = apply(plan, workspace.root)
    except ScaffoldBlocked as exc:
        raise PreflightFailed(str(exc)) from exc

    # Re-read with the verification feature, from the package directory. The scaffold adds CVLR
    # to the manifests, so the graph from before that does not contain those crates. They are
    # optional, so a default-feature read still reports them absent
    # (:meth:`composer.cargo.metadata.Workspace.read`). Features resolve against the package
    # cargo considers current.
    resolved_in = await _workspace_at(
        member.root, features=(DEFAULT_FEATURE,), cargo_home=cargo_home
    )
    fresh = resolved_in.member(member.name) or member
    if fresh.lib is None:
        raise PreflightFailed(
            f"{fresh.name} has no library target to build. Point the run at the program's crate, "
            "which needs a [lib] target."
        )

    sources = CvlrSources.of(resolved_in)
    # The backstop behind the scaffold's gate. That gate reads the manifests and the pre-scaffold
    # graph; this reads what cargo actually resolved with the harness in. A mismatch here is a
    # release that arrived some way the gate cannot see — a ``[patch]`` table is the way that
    # happens — and it has to stop the run rather than be logged, because the harness this
    # scaffold just wrote is the supported line's and will not compile against another.
    if mismatched := sources.mismatched(reference):
        raise PreflightFailed(
            "the scaffolded project does not build the CVLR releases this build supports:\n"
            + "\n".join(f"  {m.describe()}" for m in mismatched)
            + "\nCheck the workspace for a [patch] table redirecting a CVLR crate."
        )
    return CvlrPreflight(
        workspace_root=resolved_in.root,
        package=fresh.name,
        package_dir=fresh.root.resolve().relative_to(resolved_in.root.resolve()),
        artifact_stem=fresh.lib.artifact_stem,
        target_directory=resolved_in.target_directory,
        scaffold=plan,
        applied=applied,
        sources=sources,
        gaps=sources.gaps(reference),
        source=ProjectSource.of(resolved_in, project_root),
        contract_imports=contract_imports(resolved_in, fresh) if chain == "soroban" else (),
    )


@dataclass(frozen=True)
class SessionSettings:
    """What every cargo session of a chain's run is built with (:func:`session_settings`)."""

    #: The host toolchain; ``None`` follows the project.
    toolchain: str | None
    check_with: CheckWith
    #: Over the toolchain's environment, for every command of the session.
    extra_env: Mapping[str, str]


def session_settings(chain: str) -> SessionSettings:
    """The host toolchain, the ``cargo check`` and the extra environment every cargo session of a
    ``chain`` run uses.

    Solana checks for the SBF target with the platform tools (:func:`~composer.cargo.sbf.sbf_check`)
    and pins the host toolchain (:data:`~composer.spec.cvlr.conf.HOST_RUST_TOOLCHAIN`). Soroban's
    build is an ordinary rustup target, so it checks on the host, with its own pinned toolchain
    (:data:`~composer.spec.cvlr.conf.SOROBAN_RUST_TOOLCHAIN`) rather than the project's, and its
    builds carry :data:`~composer.spec.cvlr.conf.SOROBAN_BUILD_ENV`.

    Raises :class:`~composer.cargo.sbf.PlatformToolsMissing` when Solana's tools are absent.
    """
    if chain == "soroban":
        return SessionSettings(SOROBAN_RUST_TOOLCHAIN, HostCheck(), SOROBAN_BUILD_ENV)
    return SessionSettings(HOST_RUST_TOOLCHAIN, sbf_check(PLATFORM_TOOLS_VERSION), {})


async def gate_workspace(
    pre: CvlrPreflight,
    *,
    sandbox: SandboxConfig,
    features: tuple[CargoFeature, ...] = (DEFAULT_FEATURE,),
    chain: str = "solana",
) -> None:
    """Check that the scaffolded project compiles with the harness in, or fail the run.

    ``cargo check`` as the chain checks (:func:`session_settings`), after building the contracts
    the package imports (Soroban). The full build runs at a later gate.
    """
    session = await chain_session(pre.workspace_root, sandbox=sandbox, chain=chain)
    if pre.contract_imports:
        failure = await build_imports(
            session, pre.contract_imports, target_directory=pre.target_directory
        )
        if failure is not None:
            raise PreflightFailed(failure)
    match await _check(session, pre.package_dir, features):
        case Compiled():
            return
        case CompileFailed(diagnostics=diagnostics):
            raise PreflightFailed(
                f"the scaffolded {pre.package} does not compile with --features "
                f"{','.join(features)}:\n{diagnostics}"
            )


async def check_package(
    workspace_root: Path,
    package_dir: Path,
    *,
    sandbox: SandboxConfig,
    features: tuple[CargoFeature, ...],
    chain: str = "solana",
    imports: tuple[ContractImport, ...] = (),
    target_directory: Path | None = None,
) -> CompileVerdict:
    """``cargo check`` the package at ``package_dir`` as ``chain`` checks, with ``features``.

    ``imports`` are built first (Soroban): a package whose ``contractimport!`` file is absent does
    not even parse, so without them the check reports a missing file rather than the rules' own
    errors. ``target_directory`` is required with ``imports``, as :func:`build_imports` takes it.

    Raises :class:`PreflightFailed` as :func:`chain_session` does, and when an import fails to
    build."""
    session = await chain_session(workspace_root, sandbox=sandbox, chain=chain)
    if imports:
        assert target_directory is not None, "imports need the workspace's target directory"
        failure = await build_imports(session, imports, target_directory=target_directory)
        if failure is not None:
            raise PreflightFailed(failure)
    return await _check(session, package_dir, features)


async def wasm_identity_of(
    project_root: Path, package: str, *, cargo_home: Path | None = None
) -> tuple[WasmIdentity, tuple[ContractImport, ...]]:
    """Where ``package``'s wasm build puts its artifact, and the workspace contracts it imports.

    What a Soroban submission needs beyond :func:`select_package`'s answer: the library target's
    stem and the workspace's target directory, read from the same workspace. Raises
    :class:`PreflightFailed` when the package has no library target."""
    workspace = await _workspace_at(project_root, cargo_home=cargo_home)
    member = _pick_package(workspace, package)
    if member.lib is None:
        raise PreflightFailed(
            f"{member.name} has no library target to build. Point the run at the contract's "
            "crate, which needs a [lib] target."
        )
    identity = WasmIdentity(
        workspace_root=workspace.root,
        package_dir=member.root.resolve().relative_to(workspace.root.resolve()),
        target_directory=workspace.target_directory,
        artifact_stem=member.lib.artifact_stem,
    )
    return identity, contract_imports(workspace, member)


async def _check(
    session: CargoSession, package_dir: Path, features: tuple[CargoFeature, ...]
) -> CompileVerdict:
    run = await session.check(manifest_dir=package_dir, features=features)
    _log.info(
        "preflight gate: %s in %dms%s",
        "ok" if run.ok else "FAILED",
        run.duration_ms,
        "" if run.confined else " (UNCONFINED)",
    )
    return run.verdict


async def sbf_session(workspace_root: Path, *, sandbox: SandboxConfig) -> CargoSession:
    """A session that checks and builds for the SBF target, its dependency graph fetched.

    Raises :class:`PreflightFailed` as :func:`chain_session` does."""
    return await chain_session(workspace_root, sandbox=sandbox, chain="solana")


async def chain_session(workspace_root: Path, *, sandbox: SandboxConfig, chain: str) -> CargoSession:
    """A session that checks and builds as ``chain`` does (:func:`session_settings`), its
    dependency graph fetched.

    Raises :class:`PreflightFailed` when the platform tools are missing or the graph cannot be
    fetched."""
    try:
        settings = session_settings(chain)
    except PlatformToolsMissing as exc:
        raise PreflightFailed(str(exc)) from exc
    session = CargoSession(
        workdir=workspace_root,
        sandbox=sandbox,
        toolchain=settings.toolchain,
        check_with=settings.check_with,
        extra_env=settings.extra_env,
    )
    warmed = await session.warm()
    if isinstance(warmed, WarmFailed):
        raise PreflightFailed(
            f"could not fetch the dependency graph for {workspace_root} "
            f"(exit {warmed.exit_code}):\n{warmed.diagnostics}"
        )
    return session
