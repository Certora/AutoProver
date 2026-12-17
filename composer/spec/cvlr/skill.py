"""The mechanical steps of the CVLR skills, for ``certora-cvlr``.

The skills — ``certora-autoprover-solana`` and its Soroban sibling (``docs/cvlr-skill-plan.md``) —
have the user's own coding agent write the properties and the rules. What is mechanical, and quietly
wrong when done by hand, comes from here: the same preflight, scaffold and module declarations the
pipeline runs, on the user's own working tree rather than a run's copy. The chain is detected from
the project, never declared: the platform generation the package resolves decides it
(:func:`~composer.spec.cvlr.reference.chain_of`).

Builds are unconfined unless ``COMPOSER_SANDBOX_PROVIDER`` names a provider. The pipeline confines
by default because it compiles a project nobody at the keyboard chose to build; here the user's
agent is already building their project with their own permissions.
"""

import asyncio
import fcntl
import fnmatch
import shutil
import tempfile
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path

from composer.cargo.features import CargoFeature
from composer.cargo.manifest import ManifestEditor
from composer.cargo.sbf import (
    PLATFORM_TOOLS_ROOT,
    SBF_SUBCOMMAND,
    SBF_SUBCOMMAND_VERSION,
    Built,
    PlatformToolsMissing,
    sbf_check,
)
from composer.cargo.symbols import RUSTFILT_VERSION
from composer.cargo.session import CompileVerdict
from composer.cargo.wasm import WASM_TARGET, WasmIdentity
from composer.kb.kb_context import (
    CVLR_BUNDLE,
    CVLR_RECIPES,
    CVLR_SOROBAN_FACTS,
    CvlrRecipe,
    recipe_bodies,
    recipe_index_document,
    recipes_pushed_on,
)
from composer.prover.cloud import cloud_results, parse_cloud_link, poll_job, results_api
from composer.prover.conf import ExcludeRules, InheritRules, RuleSelection, SelectRules
from composer.prover.core import (
    ProverCallbacks,
    ProverFailure,
    ProverOptions,
    ProverReport,
    SubmittedJob,
    collect_prover_results,
    make_prover_options,
)
from composer.prover.ptypes import RuleResult
from composer.prover.results import read_and_format_run_result
from composer.sandbox.config import SandboxConfig
from composer.spec.cvlr.author import (
    render_author_system,
    render_judge_system,
    render_soroban_author_system,
    render_soroban_judge_system,
)
from composer.spec.cvlr.conf import (
    DEFAULT_FEATURE,
    DEFAULT_HEAP_SIZE,
    HOST_RUST_TOOLCHAIN,
    PLATFORM_TOOLS_VERSION,
    SOROBAN_RUST_TOOLCHAIN,
    CheckVerdicts,
    CollectUnsatCore,
    ConfPurpose,
    TunableConf,
    soroban_tunable_conf,
    tunable_conf,
)
from composer.spec.cvlr.guidance import SOROBAN_CVLR_GUIDANCE, solana_cvlr_guidance
from composer.spec.cvlr.harness import SHARED_INVARIANTS, HarnessModule, declare_modules
from composer.spec.cvlr.preflight import (
    CvlrPreflight,
    PreflightFailed,
    chain_session,
    check_package,
    gate_workspace,
    prepare_workspace,
    select_package,
    wasm_identity_of,
)
from composer.spec.cvlr.reference import ChainReference, HarnessShim, chain_of, generations
from composer.spec.cvlr.soroban_imports import ContractImport, build_imports
from composer.spec.cvlr.soroban_tokens import modelled
from composer.spec.cvlr.manifest import ManifestCorrupt, ManifestMissing, rule_names_in
from composer.spec.cvlr.prover import (
    BuildRejected,
    Prepared,
    SubmissionFailed,
    Submission,
    build_for_submission,
    start_submission,
    write_submission,
)
from composer.spec.cvlr.scaffold import ENVS_DIR, HARNESS_DIR, SPECS_DIR, declare_unit_features
from composer.spec.cvlr.tuning import (
    SUMMARIES,
    LayerRejected,
    SummaryDirective,
    extend_composite,
    parse_layer,
    render_layer,
)
from composer.spec.cvlr.vacuity import CoreFinding, core_finding
from composer.spec.cvlr.verify import failure_symptoms, inert_summaries_note, symptoms
from composer.spec.source.report_prover import fetch_unsat_cores
from composer.spec.gen_types import CVLR_INTERNAL_DIR
from composer.spec.util import slugify_rust_module
from composer.templates.loader import load_jinja_template

#: Where :func:`write_reference` puts the reference text, relative to the project root. Under the
#: internal directory the scaffold already has git ignore.
REFERENCE_DIR = CVLR_INTERNAL_DIR / "reference"

#: The chains a skill project may be on. Which one a project is on is detected, not declared: the
#: platform generation its package resolves names the chain (:func:`~composer.spec.cvlr.reference.chain_of`).
_CHAINS = ("solana", "soroban")


def _candidates() -> list[ChainReference]:
    """Every chain's reference sets, in :data:`_CHAINS` order, for one package selection."""
    return [reference for chain in _CHAINS for reference in generations(chain)]

#: The unit that proves :data:`~composer.spec.cvlr.harness.SHARED_INVARIANTS`: its base cases and
#: steps. Not in the shared module, which every component's build compiles, so that a component's
#: job does not check them again.
INVARIANT_RULES = "invariant_rules"

#: Where a component's points-to summaries go, one file per module, in the format
#: :func:`~composer.spec.cvlr.tuning.parse_layer` reads. Composed into the file the component's
#: conf names on every prove, with every directive forced.
SUMMARY_LAYERS_DIR = HARNESS_DIR / "summaries"


class ComponentNameRejected(ValueError):
    """A component name the harness cannot use as a module name as given."""


def component_modules(names: Sequence[str]) -> list[HarnessModule]:
    """One harness module per component, named exactly as given.

    A name that is not already a module name is refused with the one it would become, rather than
    renamed: the agent writes the file, so it has to know the name."""
    problems: list[str] = []
    for name in names:
        if (slug := slugify_rust_module(name)) != name:
            problems.append(f"{name!r} is not a Rust module name; use {slug!r}")
        elif name in (SHARED_INVARIANTS, INVARIANT_RULES):
            problems.append(f"{name!r} is declared by setup itself; name the component otherwise")
    if dupes := sorted({n for n in names if names.count(n) > 1}):
        problems.append(f"named more than once: {', '.join(dupes)}")
    if problems:
        raise ComponentNameRejected("; ".join(problems))
    return [HarnessModule(name) for name in names]


@dataclass(frozen=True)
class SetupResult:
    preflight: CvlrPreflight
    #: The chain the package was detected to be on.
    chain: str
    #: The package directory, absolute.
    package_root: Path
    modules: list[HarnessModule]
    #: Module files this setup created empty. An existing file is never touched.
    created: tuple[Path, ...]
    added_features: tuple[CargoFeature, ...]
    reference_dir: Path
    #: Whether the scaffolded package was compiled with the shared module in.
    checked: bool

    @property
    def specs_dir(self) -> Path:
        return self.package_root / SPECS_DIR


_STUBS = {
    SHARED_INVARIANTS: "//! Structural invariants, assumed by every component's rules.\n",
    INVARIANT_RULES: f"//! The base cases and steps that prove `{SHARED_INVARIANTS}`.\n",
}


def _create_absent(specs_dir: Path, modules: Sequence[HarnessModule]) -> tuple[Path, ...]:
    created: list[Path] = []
    for module in [SHARED_INVARIANTS, *(m.module for m in modules)]:
        path = specs_dir / f"{module}.rs"
        if not path.exists():
            path.write_text(_STUBS.get(module, f"//! The rules for the `{module}` component.\n"))
            created.append(path)
    return tuple(created)


async def setup(
    project_root: Path,
    *,
    package: str | None,
    components: Sequence[str],
    sandbox: SandboxConfig,
    check: bool = True,
    token_model: bool = False,
) -> SetupResult:
    """Scaffold ``project_root`` for CVLR, declare the shared module and one module per component,
    write the reference text, and compile the result unless ``check`` is off.

    ``components`` replaces the modules an earlier setup declared; a module file already written is
    kept. ``token_model`` is Soroban's in-process SEP-41 token model
    (:mod:`~composer.spec.cvlr.soroban_tokens`); a Solana program is refused with it, rather than
    the flag being dropped silently. Raises
    :class:`~composer.spec.cvlr.preflight.PreflightFailed` when the project is refused, and
    :class:`ComponentNameRejected` before anything is written."""
    modules = [HarnessModule(INVARIANT_RULES), *component_modules(components)]
    with tempfile.TemporaryDirectory(prefix="cvlr-select-") as select_home:
        selected = await select_package(
            project_root,
            package,
            candidates=_candidates(),
            cargo_home=Path(select_home) if sandbox.enabled else None,
        )
    chain = chain_of(selected.reference)
    if token_model and chain != "soroban":
        raise PreflightFailed(
            f"--token-model points a Soroban contract's SEP-41 token clients at an in-process "
            f"model; {selected.name} is on {selected.reference.platform.label}, which has no such "
            "model."
        )
    pre = await prepare_workspace(
        project_root,
        reference=selected.reference,
        sandbox=sandbox,
        package=selected.name,
        chain=chain,
        token_model=token_model,
    )
    package_root = pre.workspace_root / pre.package_dir
    specs_dir = package_root / SPECS_DIR
    declare_modules(specs_dir, modules, shared=(SHARED_INVARIANTS,))
    created = _create_absent(specs_dir, modules)
    added = declare_unit_features(package_root / "Cargo.toml", [m.feature for m in modules])
    reference_dir = project_root / REFERENCE_DIR
    write_reference(
        reference_dir,
        chain=chain,
        package=pre.package,
        cvlr_versions=", ".join(f"{c.name} {c.version}" for c in pre.sources.crates),
        caveats=selected.reference.caveats,
        shim=selected.reference.shim,
        token_model=tuple(
            f"`{site.name}` in `{site.path.relative_to(package_root).as_posix()}`"
            for site in modelled(package_root, package_root / HARNESS_DIR)
        )
        if chain == "soroban"
        else (),
    )
    if check:
        await gate_workspace(pre, sandbox=sandbox, chain=chain)
    return SetupResult(
        preflight=pre,
        chain=chain,
        package_root=package_root,
        modules=modules,
        created=created,
        added_features=added,
        reference_dir=reference_dir,
        checked=check,
    )


def reference_documents(
    *,
    package: str,
    cvlr_versions: str,
    caveats: Sequence[str],
    shim: HarnessShim | None,
    chain: str = "solana",
    token_model: Sequence[str] = (),
) -> dict[Path, str]:
    """The reference text for a project on ``cvlr_versions``, by path under the reference
    directory.

    The Soroban set has no recipes directory. The pipeline's Soroban author has a recipe set of its
    own (:data:`~composer.kb.kb_context.CVLR_SOROBAN_RECIPES`), which this does not ship yet: the
    Soroban skill reads ``vacuity.md`` for the one situation both cover. The Solana index is never
    a substitute, because it is written for the Solana Prover's failure modes.
    ``token_model`` is the Soroban author's list of modelled token-client sites, empty when the
    scaffold pointed none at the model."""
    readme = load_jinja_template(
        "cvlr/skill_reference.j2", package=package, cvlr_versions=cvlr_versions, chain=chain
    )
    if chain == "soroban":
        return {
            Path("README.md"): readme,
            Path("cvlr.md"): CVLR_SOROBAN_FACTS.loader(),
            Path("properties.md"): SOROBAN_CVLR_GUIDANCE,
            Path("author.md"): render_soroban_author_system(
                {
                    "module": "<module>",
                    "cvlr_versions": cvlr_versions,
                    "caveats": list(caveats),
                    "conf": soroban_tunable_conf(TunableConf()),
                    "token_model": list(token_model),
                }
            ),
            Path("judge.md"): render_soroban_judge_system(
                {"cvlr_versions": cvlr_versions, "caveats": list(caveats)}
            ),
            Path("invariants.md"): load_jinja_template("soroban/cvlr_invariant_guidance.j2"),
            Path("vacuity.md"): load_jinja_template("soroban/cvlr_vacuity_guidance.j2"),
        }
    (facts,) = CVLR_BUNDLE.specs
    docs = {
        Path("README.md"): readme,
        Path("cvlr.md"): facts.loader(),
        Path("properties.md"): solana_cvlr_guidance(),
        Path("author.md"): render_author_system(
            {
                "module": "<module>",
                "cvlr_versions": cvlr_versions,
                "caveats": list(caveats),
                "example": None,
                "conf": tunable_conf(TunableConf()),
                "shim": shim,
            }
        ),
        Path("judge.md"): render_judge_system(
            {"cvlr_versions": cvlr_versions, "caveats": list(caveats)}
        ),
        Path("invariants.md"): load_jinja_template("cvlr_invariant_guidance.j2"),
        Path("vacuity.md"): load_jinja_template("cvlr_vacuity_system_prompt.j2")
        + "\n\n"
        + load_jinja_template("cvlr_vacuity_prompt.j2"),
        Path("recipes") / "index.md": recipe_index_document(CVLR_BUNDLE.label, CVLR_RECIPES),
    }
    docs.update(
        {Path("recipes") / f"{id}.md": text for id, text in recipe_bodies(CVLR_RECIPES).items()}
    )
    return docs


def write_reference(
    directory: Path,
    *,
    package: str,
    cvlr_versions: str,
    caveats: Sequence[str],
    shim: HarnessShim | None,
    chain: str = "solana",
    token_model: Sequence[str] = (),
) -> None:
    """Replace ``directory`` with :func:`reference_documents`, so nothing from an older version
    is left beside them."""
    if directory.exists():
        shutil.rmtree(directory)
    documents = reference_documents(
        package=package,
        cvlr_versions=cvlr_versions,
        caveats=caveats,
        shim=shim,
        chain=chain,
        token_model=token_model,
    )
    for relative, text in documents.items():
        path = directory / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)


# ---------------------------------------------------------------------------------------------
# proving


class NotSetUp(RuntimeError):
    """The component has no module or feature, so setup has not declared it."""


@dataclass(frozen=True)
class _Located:
    """A component setup declared, and the package it is in."""

    package: str
    workspace_root: Path
    #: Relative to :attr:`workspace_root`.
    package_dir: Path
    module: HarnessModule
    chain: str
    #: Set on Soroban: where the wasm build puts its artifact. ``None`` on Solana, whose build
    #: reports its own (:class:`~composer.spec.cvlr.prover.Submission`).
    wasm: WasmIdentity | None = None
    #: The workspace contracts the package imports with ``contractimport!``. Empty on Solana.
    contract_imports: tuple[ContractImport, ...] = ()

    @property
    def package_root(self) -> Path:
        return self.workspace_root / self.package_dir


async def _locate(
    project_root: Path, package: str | None, component: str, sandbox: SandboxConfig
) -> _Located:
    with tempfile.TemporaryDirectory(prefix="cvlr-select-") as select_home:
        cargo_home = Path(select_home) if sandbox.enabled else None
        selected = await select_package(
            project_root, package, candidates=_candidates(), cargo_home=cargo_home
        )
        chain = chain_of(selected.reference)
        wasm, imports = (
            await wasm_identity_of(project_root, selected.name, cargo_home=cargo_home)
            if chain == "soroban"
            else (None, ())
        )
    located = _Located(
        selected.name,
        selected.workspace_root,
        selected.package_dir,
        HarnessModule(component),
        chain=chain,
        wasm=wasm,
        contract_imports=imports,
    )
    manifest = located.package_root / "Cargo.toml"
    if located.module.feature not in ManifestEditor.read(manifest).manifest.features or not (
        located.package_root / SPECS_DIR / located.module.artifact_file
    ).is_file():
        raise NotSetUp(
            f"{component!r} is not a declared component of {selected.name}; run "
            f"`certora-cvlr setup` naming it with --component"
        )
    return located


async def check(
    project_root: Path, component: str, *, package: str | None, sandbox: SandboxConfig
) -> CompileVerdict:
    """``cargo check`` one component's rules as the chain checks — the SBF target on Solana, the
    host with the Soroban toolchain on Soroban — without building them.

    Raises :class:`NotSetUp` and :class:`~composer.spec.cvlr.preflight.PreflightFailed`."""
    located = await _locate(project_root, package, component, sandbox)
    return await check_package(
        located.workspace_root,
        located.package_dir,
        sandbox=sandbox,
        features=(DEFAULT_FEATURE, located.module.feature),
        chain=located.chain,
        imports=located.contract_imports,
        target_directory=located.wasm.target_directory if located.wasm is not None else None,
    )


@dataclass(frozen=True)
class ProveRequest:
    component: str
    rules: RuleSelection = field(default_factory=InheritRules)
    settings: TunableConf = TunableConf()
    msg: str | None = None
    #: :class:`~composer.spec.cvlr.conf.CollectUnsatCore` reruns a rule reported vacuous with the
    #: vacuity check off, so that :func:`vacuity` can read the core of its proof.
    purpose: ConfPurpose = CheckVerdicts()
    #: The job group the job joins.
    group_id: str | None = None


@dataclass(frozen=True)
class JobStarted:
    link: str
    #: The rules the job checks, as the build listed them.
    rules: tuple[str, ...]
    #: The summaries layer composed into this job's conf, when the component has one.
    summaries: Path | None
    #: Said about the build before the job ran: summary directives that match no function.
    inert_summaries: str | None = None


@dataclass(frozen=True)
class NoRules:
    """The build succeeded, but there was no rule to submit."""

    reason: str


@dataclass(frozen=True)
class SummariesRejected:
    """The component's summaries layer has a line the Prover would refuse, so nothing was built."""

    path: Path
    rejected: LayerRejected


type ProveOutcome = JobStarted | BuildRejected | NoRules | SubmissionFailed | SummariesRejected


def prover_options_for(chain: str) -> ProverOptions:
    """The cloud prover options for one chain's jobs: its CLI on submission, its trace shape on
    results."""
    return make_prover_options(cloud=True, app="soroban" if chain == "soroban" else "solana")


def _no_rules_hint(chain: str) -> str:
    if chain == "soroban":
        return (
            "A rule is a function carrying `cvlr_soroban_derive`'s `#[rule]`; `cvlr`'s own "
            "`#[rule]` and `cvlr_rules!` record rules in a section the Soroban Prover does not read."
        )
    return "A rule is a `#[rule]` function or a `cvlr_rules!` invocation."


async def prove(
    project_root: Path,
    request: ProveRequest,
    *,
    package: str | None,
    sandbox: SandboxConfig,
    on_waiting: Callable[[], None] = lambda: None,
) -> ProveOutcome:
    """Build one component's rules and submit them to the chain's prover, returning once the job is
    accepted.

    Another ``prove`` of the same workspace waits for this one to be accepted, since from the build
    until then nothing else may build the crate (:func:`~composer.spec.cvlr.prover.prepare_submission`).
    ``on_waiting`` is called when it has to. Raises :class:`NotSetUp` and
    :class:`~composer.spec.cvlr.preflight.PreflightFailed`."""
    located = await _locate(project_root, package, request.component, sandbox)
    module = located.module
    workspace_root = located.workspace_root
    package_root = located.package_root
    layer_path = package_root / SUMMARY_LAYERS_DIR / f"{module.module}.txt"
    layer = layer_path.read_text() if layer_path.is_file() else ""
    if located.chain == "soroban":
        # soroban_conf would refuse both at submission; saying so here names the flag and the file.
        if request.settings.heap_size != DEFAULT_HEAP_SIZE:
            raise PreflightFailed(
                "the Soroban Prover has no heap bound, so --heap-size cannot apply; drop it"
            )
        # soroban_conf would refuse the layer at submission; saying so here names the file.
        if layer:
            raise PreflightFailed(
                f"the Soroban Prover reads no summaries, so {layer_path} cannot apply; remove it, "
                "and state what it excused as an assumption or a skip instead"
            )
        directives: tuple[SummaryDirective, ...] = ()
        summaries: tuple[Path, ...] = ()
    else:
        try:
            directives = parse_layer(layer) if layer_path.is_file() else ()
        except LayerRejected as rejected:
            return SummariesRejected(layer_path, rejected)
        envs = package_root / ENVS_DIR
        composite = envs / SUMMARIES.unit_composite(module.module)
        composite.write_text(
            extend_composite((envs / SUMMARIES.composite).read_text(), render_layer(directives))
        )
        summaries = (composite.relative_to(workspace_root),)

    session = await chain_session(workspace_root, sandbox=sandbox, chain=located.chain)
    submission = Submission(
        manifest_path=located.package_dir / "Cargo.toml",
        stem=module.stem
        + ("_unsat_core" if isinstance(request.purpose, CollectUnsatCore) else ""),
        msg=request.msg or f"{module.module} ({located.package})",
        purpose=request.purpose,
        group_id=request.group_id,
        settings=request.settings,
        rules=request.rules,
        features=(DEFAULT_FEATURE, module.feature),
        summaries=summaries,
        wasm=located.wasm,
    )
    lock_path = workspace_root / CVLR_INTERNAL_DIR / "build.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("w") as lock, tempfile.TemporaryDirectory(prefix="cvlr-submit-") as into:
        await _lock(lock.fileno(), on_waiting)
        if located.contract_imports:
            assert located.wasm is not None
            failure = await build_imports(
                session, located.contract_imports, target_directory=located.wasm.target_directory
            )
            if failure is not None:
                raise PreflightFailed(failure)
        build = await build_for_submission(session, submission)
        if not isinstance(build.verdict, Built):
            return BuildRejected(build)
        try:
            listed = rule_names_in(build.verdict.manifest.artifact)
        except ManifestMissing:
            return NoRules(
                "The built artifact has no rule-manifest section, so it lists no rules. "
                + _no_rules_hint(located.chain)
            )
        except ManifestCorrupt:
            return NoRules("The built artifact's rule-manifest section could not be read.")
        rules = selected_rules(request.rules, listed)
        if not rules:
            return NoRules(
                f"The build of {module.module} lists no rules the selection names. It lists: "
                f"{', '.join(sorted(listed)) or 'none'}. " + _no_rules_hint(located.chain)
            )
        chosen = replace(submission, rules=SelectRules(rules))
        conf = await write_submission(session, chosen, into=Path(into))
        started = await start_submission(
            Prepared(session, build, conf), prover_opts=prover_options_for(located.chain)
        )
    if isinstance(started, SubmissionFailed):
        return started
    return JobStarted(
        link=started.link,
        rules=rules,
        summaries=layer_path if directives else None,
        inert_summaries=await inert_summaries_note(
            tuple(d.pattern for d in directives), build.verdict.manifest.artifact
        )
        if located.chain == "solana"
        else None,
    )


def selected_rules(selection: RuleSelection, listed: set[str]) -> tuple[str, ...]:
    """The rules the build listed that ``selection`` names, matched as globs.

    The conf names its rules: one with no ``rule`` entry ends in a FAILED job with no report."""
    match selection:
        case InheritRules():
            chosen = listed
        case SelectRules(names=globs):
            chosen = {r for r in listed if any(fnmatch.fnmatchcase(r, g) for g in globs)}
        case ExcludeRules(names=globs):
            chosen = {r for r in listed if not any(fnmatch.fnmatchcase(r, g) for g in globs)}
    return tuple(sorted(chosen))


async def _lock(fd: int, on_waiting: Callable[[], None]) -> None:
    """Take the exclusive lock on ``fd``, released when the file is closed."""
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        on_waiting()
        await asyncio.to_thread(fcntl.flock, fd, fcntl.LOCK_EX)


@dataclass(frozen=True)
class Running:
    """The job had not finished when the wait ran out."""

    status: str


type WaitOutcome = Running | ProverReport | ProverFailure


async def wait(link: str, *, seconds: float, prover_opts: ProverOptions) -> WaitOutcome:
    """Wait up to ``seconds`` for the job at ``link``, then return its verdicts, or that it is still
    running."""
    last = "UNKNOWN"

    async def on_status(status: str) -> None:
        nonlocal last
        last = status

    try:
        await poll_job(parse_cloud_link(link), timeout=seconds, on_status=on_status)
    except TimeoutError:
        return Running(last)
    return await collect_prover_results(
        SubmittedJob(link=link, is_local_link=False),
        "cvlr-wait",
        prover_opts,
        ProverCallbacks(),
        None,
    )


def recipes_for(outcome: ProverReport | ProverFailure) -> list[CvlrRecipe]:
    """The recipes AutoProver's own Solana rule author is handed with ``outcome``.

    Solana's alone, and so for a Solana job alone: the caller names them by their file in the
    reference directory, and the Soroban reference has no recipes directory."""
    match outcome:
        case ProverReport():
            return recipes_pushed_on(CVLR_RECIPES, symptoms(outcome))
        case _:
            return recipes_pushed_on(CVLR_RECIPES, failure_symptoms(outcome))


@dataclass(frozen=True)
class ResultsUnreadable:
    """The job's results were downloaded but could not be parsed."""

    reason: str


#: How long :func:`violations` waits for a job that has not finished. It reads a job ``wait``
#: already reported finished, so this only bounds a mistaken call.
_FINISHED_JOB_GRACE_SECONDS = 60.0


async def violations(
    link: str, rule: str, *, prover_opts: ProverOptions
) -> list[RuleResult] | ResultsUnreadable:
    """Every violated instance of ``rule`` in the finished job at ``link``, each carrying its
    counterexample when the Prover wrote one.

    Raises :class:`~composer.prover.cloud.CloudJobError` when the job did not finish."""
    async with cloud_results(link, poll_timeout=_FINISHED_JOB_GRACE_SECONDS) as fetched:
        parsed = read_and_format_run_result(fetched.root, prover_opts.app)
    if isinstance(parsed, str):
        return ResultsUnreadable(parsed)
    return [r for r in parsed.values() if r.path.rule == rule and r.status == "VIOLATED"]


@dataclass(frozen=True)
class CoreRead:
    """The unsat core of a rule's proof, from a job ``prove`` ran with ``CollectUnsatCore``."""

    finding: CoreFinding
    core: str


async def vacuity(link: str, rule: str) -> CoreRead | None:
    """The first unsat core the job at ``link`` wrote for ``rule``, or ``None`` when it wrote
    none: the job did not collect cores, or the rule did not verify with the vacuity check off."""
    cores = await asyncio.to_thread(fetch_unsat_cores, results_api(), link, rule)
    if not cores:
        return None
    return CoreRead(core_finding(cores[0]), cores[0])


# ---------------------------------------------------------------------------------------------
# the toolchain


@dataclass(frozen=True)
class Present:
    item: str
    detail: str


@dataclass(frozen=True)
class Missing:
    item: str
    #: What installs it. ``None`` when the skill must not install it itself, and ``why`` says so.
    install: str | None
    why: str = ""


type ToolCheck = Present | Missing


async def _run(*argv: str) -> str | None:
    """The command's stdout, or ``None`` when it is absent or fails."""
    try:
        proc = await asyncio.create_subprocess_exec(
            *argv, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL
        )
    except OSError:
        return None
    stdout, _ = await proc.communicate()
    return stdout.decode().strip() if proc.returncode == 0 else None


async def check_toolchain(chain: str = "solana") -> list[ToolCheck]:
    """What ``setup``, ``check`` and ``prove`` build with for ``chain``, at the versions this
    AutoProver uses.

    The install commands are the ones the chain's images run
    (:mod:`composer.scripts.solana_toolchain`, :mod:`composer.scripts.soroban_toolchain`), and a
    missing ``rustup`` or C compiler is the user's to install."""
    checks: list[ToolCheck] = []
    if shutil.which("rustup") is None:
        checks.append(
            Missing("rustup", None, "Install it from https://rustup.rs; everything below needs it.")
        )
        return checks
    toolchains = await _run("rustup", "toolchain", "list") or ""

    def toolchain_present(version: str) -> bool:
        return any(line.startswith(f"{version}-") for line in toolchains.splitlines())

    checks.append(
        Present("host Rust toolchain", HOST_RUST_TOOLCHAIN)
        if toolchain_present(HOST_RUST_TOOLCHAIN)
        else Missing(
            "host Rust toolchain",
            f"rustup toolchain install {HOST_RUST_TOOLCHAIN} --profile minimal",
        )
    )
    checks.append(
        Present("C compiler", cc)
        if (cc := shutil.which("cc")) is not None
        else Missing(
            "C compiler",
            None,
            "Build scripts and proc-macros link with `cc`. Install the platform's build tools "
            "(build-essential, or the Xcode command line tools).",
        )
    )
    if chain == "soroban":
        checks += await _soroban_checks(toolchain_present(SOROBAN_RUST_TOOLCHAIN))
    else:
        checks += await _solana_checks()
    return checks


async def _solana_checks() -> list[ToolCheck]:
    checks: list[ToolCheck] = []
    sbf = await _run("cargo", SBF_SUBCOMMAND, "--version")
    checks.append(
        Present(f"cargo {SBF_SUBCOMMAND}", sbf)
        if sbf is not None and sbf.endswith(f" {SBF_SUBCOMMAND_VERSION}")
        else Missing(
            f"cargo {SBF_SUBCOMMAND}",
            f"cargo install --locked --force cargo-{SBF_SUBCOMMAND} --version "
            f"{SBF_SUBCOMMAND_VERSION}",
            "" if sbf is None else f"found {sbf}",
        )
    )
    try:
        sbf_check(PLATFORM_TOOLS_VERSION)
        checks.append(
            Present("Solana platform tools", f"{PLATFORM_TOOLS_VERSION} in {PLATFORM_TOOLS_ROOT}")
        )
    except PlatformToolsMissing:
        checks.append(
            Missing(
                "Solana platform tools",
                f"cargo {SBF_SUBCOMMAND} --no-build --no-rustup --platform-tools-root "
                f"{PLATFORM_TOOLS_ROOT} --tools-version {PLATFORM_TOOLS_VERSION}",
            )
        )
    rustfilt = await _run("rustfilt", "--version")
    checks.append(
        Present("rustfilt", rustfilt)
        if rustfilt is not None
        else Missing(
            "rustfilt",
            f"cargo install --locked rustfilt --version {RUSTFILT_VERSION}",
            "Without it, `prove` cannot say which summary directives match nothing.",
        )
    )
    return checks


async def _soroban_checks(toolchain_installed: bool) -> list[ToolCheck]:
    """The Soroban toolchain (:data:`~composer.spec.cvlr.conf.SOROBAN_RUST_TOOLCHAIN`) with the
    :data:`~composer.cargo.wasm.WASM_TARGET` standard library — what every check and build of the
    contract uses. The host toolchain the caller already checked reads the cargo metadata.

    No ``cargo certora-sbf``, platform tools or ``rustfilt``: the wasm target is an ordinary rustup
    component, and a Soroban submission carries no summaries for ``rustfilt`` to serve."""
    label = "Soroban Rust toolchain"
    if not toolchain_installed:
        return [
            Missing(
                label,
                f"rustup toolchain install {SOROBAN_RUST_TOOLCHAIN} --profile minimal "
                f"--target {WASM_TARGET}",
            )
        ]
    targets = (
        await _run(
            "rustup", "target", "list", "--installed", "--toolchain", SOROBAN_RUST_TOOLCHAIN
        )
        or ""
    )
    if WASM_TARGET not in targets.splitlines():
        return [
            Present(label, SOROBAN_RUST_TOOLCHAIN),
            Missing(
                f"{WASM_TARGET} target",
                f"rustup target add {WASM_TARGET} --toolchain {SOROBAN_RUST_TOOLCHAIN}",
            ),
        ]
    return [Present(label, f"{SOROBAN_RUST_TOOLCHAIN} with {WASM_TARGET}")]
