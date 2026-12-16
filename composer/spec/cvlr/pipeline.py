"""The CVLR backend: the pipeline's entry point for Rust verified with the Certora Prover.

``docs/cvlr-backend-plan.md`` §7.5. Structurally this is ``NullSolanaBackend`` with a real formalizer:
the front half — the chain's model, the analysis and property prompts, ``locate_main`` — is the
ecosystem's and is reused verbatim, which is the whole reason §2 could say the front half was already
built. What this module adds is the four things that differ: a preflight that scaffolds and gates
the workspace, a staged formalizer that declares the harness modules, the per-unit authoring loop,
and verdicts read back from the prover.

**Which chain** is a value, :class:`~composer.spec.cvlr.chains.CvlrChain`, and everything here is
generic over the unit type it fixes.

**Why the formalizer is staged.** ``specs/mod.rs`` needs a ``mod`` line per unit and the package
manifest needs a feature per unit, and no single unit knows what the others are — so both have to be
written once, by one writer, when every unit is known, which is exactly what
:class:`~composer.pipeline.core.StagedFormalizer` exists for. §5.6 predicted this shape ("one shared
certora harness module, many rules") before there was any code to hang it on. Getting the manifest
half wrong is the failure ``docs/command-sandbox.md`` §11 item 8 records on the Rust wheel path: a
``--features`` a shared crate does not declare fails with "Package does not contain this feature",
and the unit it belongs to is dropped.

**Why every unit shares one workdir.** ``docs/who-edits-the-program.md`` §14 is the argument; this is the
summary. §7.5.2 answered open question 3 with "per unit, and forced", on the grounds that the compile
gate is whole-crate — unit A's gate would fail whenever unit B's draft was momentarily broken. That
is true of a shared tree and false of this one, because each unit's module is declared behind its own
cargo feature: a module behind a disabled ``cfg`` is never compiled, never enters rustc's dep-info,
and so can neither break nor dirty a sibling's build. What that buys is the whole cost of the old
arrangement — the dependency graph is fetched once and compiled once instead of once per unit, since
an empty unit feature leaves every dependency's resolved feature set identical and only the program
crate's own artifacts vary.

Two things follow. Builds are serialized behind one permit, because every unit shares one
``target/`` — cargo would serialize them anyway on its own build-directory lock, and an explicit
permit is a queue the host can see. And the tree is **derived** rather than state: it is the pristine
project plus each unit's draft plus the staging unit's edits to the program plus the tuning files,
all of which are in the checkpoint, so it can be deleted and rebuilt and a resumed or cache-replayed
run still produces the same submission (:mod:`composer.spec.cvlr.tree`).
"""

import asyncio
import dataclasses
import enum
import logging
import shutil
import tempfile
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Sequence, override


from composer.authoring.tools import FocusPolicy
from composer.cargo.session import CargoSession, WarmFailed
from composer.cargo.wasm import WasmIdentity
from composer.pipeline.core import (
    ComponentOutcome,
    CorePhases,
    Formalizer,
    PipelineRun,
    PreparedSystem,
    SharedUnit,
    StagedFormalizer,
    SystemAnalysisSpec,
    ToolBinder,
)
from composer.pipeline.modes import ModeSupport
from composer.pipeline.ptypes import BackendJob, Curtailed, Delivered, GaveUp
from composer.pipeline.run_mode import NON_FORMALIZING_MODES, RunMode
from composer.prover.conf import Conf, InheritRules, SelectRules
from composer.prover.core import ProverOptions
from composer.sandbox.config import SandboxConfig
from composer.spec.context import CvlrGeneration, WorkflowContext
from composer.spec.cvlr.author import batch_cvlr_generation
from composer.spec.cvlr.editor import EditingServices, ProgramEditing, program_editing
from composer.spec.cvlr.chains import CvlrChain
from composer.spec.cvlr.conf import (
    DEFAULT_FEATURE,
    delivered_conf,
    soroban_tunable_conf,
    tunable_conf,
)
from composer.spec.artifacts import QUARANTINE_SUFFIX
from composer.spec.cvlr.deliverable import UnitTree, clear_components, snapshot, write_unit
from composer.spec.cvlr.harness import (
    CvlrArtifactStore, GeneratedHarness, HarnessModule, render_mod_rs,
)
from composer.spec.cvlr.preflight import (
    CvlrPreflight,
    gate_workspace,
    prepare_workspace,
    session_settings,
)
from composer.spec.cvlr.prover import Submission
from composer.spec.cvlr.scaffold import ENVS_DIR, SPECS_DIR, declare_unit_features, scaffold_for
from composer.spec.cvlr.soroban_imports import build_imports
from composer.spec.cvlr.tree import SharedTree
from composer.spec.cvlr.tuning import SUMMARIES, TuningFiles
from composer.spec.cvlr.state import PROVER_VALIDATION_KEY
from composer.spec.cvlr.verify import CexAnalysis, HarnessTarget, VerifyDeps
from composer.spec.cvlr.reference import ChainReference, HarnessShim
from composer.spec.system_model import BaseApplication, FeatureUnit
from composer.io.multi_job import TaskInfo
from composer.spec.source.cex_capture import CexAnalysisStore
from composer.spec.source.report.collect import (
    EvidenceFetcher,
    Formalized,
    RuleEvidence,
    Verdict,
)
from composer.spec.source.report.schema import (
    AppliedEditRecord, BuildEnvironment, ConfinedBuilds, SourceEditRecord, StandIn,
    UnconfinedBuilds, UnitDeliverable,
)
from composer.spec.source.munge.vfs_diff import diff_against_baseline
from composer.spec.source.report_prover import make_run_link_fetcher
from composer.spec.source.report.schema import RuleName
from composer.spec.types import ComponentName, PropertyFormulation

_log = logging.getLogger(__name__)

#: The one tree, in the run's work directory (:func:`run_work_directory`). A subdirectory rather than
#: the work directory itself so that the build output, the sandbox's private ``CARGO_HOME`` and
#: anything a later version keeps beside them are visibly separate things in one place.
BUILD_DIR = "build"

#: Each submission's build script, its command file and its conf, beside :data:`BUILD_DIR` rather
#: than in it: the Prover runs the script unconfined, so nothing the confined build can write may
#: hold it (:func:`composer.cargo.sbf.write_build_script`).
SUBMISSIONS_DIR = "submissions"


@asynccontextmanager
async def run_work_directory() -> AsyncIterator[Path]:
    """The run's work directory, outside the project and deleted when the run ends.

    Everything in it is derived from the project and the run's checkpointed state, so a resumed run
    rebuilds it rather than needing it kept. Never under ``.certora_internal``: the Prover's source
    collector skips paths inside that directory, so a submission built there uploads its ``.so``
    and none of its Rust, and the job still succeeds.
    """
    work = Path(await asyncio.to_thread(tempfile.mkdtemp, prefix="cvlr_work_"))
    try:
        yield work
    finally:
        await asyncio.to_thread(shutil.rmtree, work, ignore_errors=True)


class CvlrPhase(enum.Enum):
    DISCOVER_DESIGN_DOC = "discover_design_doc"
    ANALYSIS = "analysis"
    EXTRACTION = "extraction"
    PREFLIGHT = "preflight"
    FORMALIZATION = "formalization"
    REPORT = "report"


@dataclasses.dataclass(frozen=True)
class CvlrDeps[U: FeatureUnit]:
    """What every unit's authoring session needs, decided once for the run."""

    chain: CvlrChain[Any, Any, U]
    store: CvlrArtifactStore
    prover_opts: ProverOptions
    sandbox: SandboxConfig
    preflight: CvlrPreflight
    #: The verified package's directory, relative to the project root.
    package_dir: Path
    #: ``cvlr 0.6.6, cvlr-solana 0.5.2, …`` — stated in the prompt, so a reader of a transcript can
    #: tell which release the advice in it was about.
    versions: str
    #: What the manual gets wrong for this run's generation
    #: (:attr:`~composer.spec.cvlr.reference.ChainReference.caveats`).
    caveats: tuple[str, ...]
    #: The harness module this run's generation binds the core with, when it has no chain crate
    #: (:attr:`~composer.spec.cvlr.reference.ChainReference.shim`).
    shim: HarnessShim | None
    #: Where each violated rule's analysis lands, for the report to reshape into findings.
    cex_analysis: CexAnalysisStore
    #: The source tools every unit's agents read the program through, and the store their edits
    #: to it are committed to.
    editing: ProgramEditing
    #: Where the run's tree and submissions go (:func:`run_work_directory`).
    work_dir: Path


@dataclasses.dataclass(frozen=True)
class SharedBuild:
    """The one working tree, the one cargo session over it, and the permit that serializes them.

    Made once per run in :meth:`CvlrStagedFormalizer.begin`, because every part of it is run-constant
    and because the copy and the dependency fetch are the two costs the shared tree exists to pay
    once instead of once per unit.

    ``warm_failure`` is carried rather than raised. A failed dependency fetch means nothing any unit
    could author would build, and the run should still produce a report saying so for each of them —
    which is what the per-unit ``GaveUp`` did when each unit warmed its own workspace.
    """

    tree: SharedTree
    session: CargoSession
    #: One permit for the whole run. Held across staging, the local cargo invocation and the
    #: Prover's rebuild and upload, and not across the cloud job — see
    #: :meth:`composer.spec.cvlr.verify.HarnessTarget.build_slot`.
    build_sem: asyncio.Semaphore
    #: Where submissions are written; see :data:`SUBMISSIONS_DIR`.
    submission_dir: Path
    warm_failure: str | None = None


type _Outcome = ComponentOutcome[GeneratedHarness, Any]


def _with_rule_subjects(
    harness: GeneratedHarness, verdicts: dict[RuleName, Verdict]
) -> dict[RuleName, Verdict]:
    """``verdicts`` with the family and stand-in the author declared for each rule."""
    subjects = {s.rule: s for s in harness.rule_subjects}
    out: dict[RuleName, Verdict] = {}
    for name, v in verdicts.items():
        s = subjects.get(name)
        out[name] = v if s is None else dataclasses.replace(
            v,
            family=s.family,
            stand_in=(
                None if s.reason is None else StandIn(function=s.function, reason=s.reason)
            ),
        )
    return out


def _delivered(outcome: _Outcome) -> GeneratedHarness | None:
    match outcome.result:
        case Delivered(result=harness):
            return harness
        case _:
            return None


def _partial(outcome: _Outcome) -> GeneratedHarness | None:
    match outcome.result:
        case Curtailed(partial=Delivered(result=harness)):
            return harness
        case _:
            return None


def _tree_target_directory(pre: CvlrPreflight, tree_root: Path) -> Path:
    """Where cargo puts a build of the working tree: the project's target directory, moved with the
    tree when it is inside the project, left where it is when the project points it outside."""
    try:
        return tree_root / pre.target_directory.relative_to(pre.workspace_root)
    except ValueError:
        return pre.target_directory


@dataclasses.dataclass
class CvlrFormalizer[U: FeatureUnit](Formalizer[GeneratedHarness, U]):
    deps: CvlrDeps[U]
    build: SharedBuild
    #: Every unit the run declared, whether or not it delivers.
    units: tuple[HarnessModule, ...]
    #: Component to what :meth:`settle` wrote for it. Filled as units settle.
    deliverables: dict[ComponentName, UnitDeliverable] = dataclasses.field(
        default_factory=dict, init=False
    )

    @override
    async def formalize(
        self,
        label: str,
        feat: U,
        props: list[PropertyFormulation],
        ctx: WorkflowContext[GeneratedHarness],
        run: PipelineRun,
        extra_tools: ToolBinder[U],
    ) -> GeneratedHarness | Curtailed[GeneratedHarness] | GaveUp:
        identity = HarnessModule(feat.slug)
        if self.build.warm_failure is not None:
            # Not a give-up by the agent: nothing it could author would build. Reported as one so
            # the run continues with the other units and the report says why each has nothing.
            return GaveUp(reason=self.build.warm_failure)

        session = self.build.session
        package_root = session.workdir / self.deps.package_dir
        chain = self.deps.chain
        tuning = (
            TuningFiles(
                envs_dir=package_root / ENVS_DIR,
                dialect=self.deps.preflight.scaffold.dialect,
                unit=identity.module,
            )
            if scaffold_for(chain.tag).tuning_files
            else None
        )
        if tuning is not None:
            # The composite this unit's conf names has to exist before the first submission names
            # it, and the loop may summarize nothing at all. Composing it empty now costs one file
            # and removes a case where the prover refuses a conf for a path that was never written.
            await asyncio.to_thread(tuning.write, ())
        target = HarnessTarget(
            session=session,
            package=self.deps.preflight.package,
            package_root=package_root,
            chain=chain.tag,
            tuning=tuning,
            unit=identity,
            tree=self.build.tree,
            build_sem=self.build.build_sem,
        )
        verify = VerifyDeps(
            target=target,
            submission=self._submission(identity, label, has_tuning=tuning is not None),
            submission_dir=self.build.submission_dir,
            prover_opts=self.deps.prover_opts,
            analysis=CexAnalysis(store=self.deps.cex_analysis),
        )
        render_conf = soroban_tunable_conf if chain.tag == "soroban" else tunable_conf
        # A prioritized run staked itself on these properties, so the author's exits tighten around
        # them: they cannot be skipped, and an exhausted give-up is refused until the prover has
        # actually been run. The prompts say so too.
        focus = (
            FocusPolicy(protected=tuple(p.title for p in props))
            if run.run_mode is RunMode.PRIORITIZED else None
        )
        return await batch_cvlr_generation(
            ctx.abstract(CvlrGeneration),
            props=props,
            prompts=chain.prompts(
                feat,
                props,
                program=self.deps.preflight.package,
                module=identity.module,
                cvlr_versions=self.deps.versions,
                caveats=self.deps.caveats,
                conf=render_conf(verify.submission.settings),
                package_root=package_root,
                shim=self.deps.shim,
                focused=focus is not None,
            ),
            env=run.env,
            description=label,
            target=target,
            verify=verify,
            editing=self.deps.editing,
            program_editing=chain.program_editing,
            focus=focus,
        )

    def _submission(self, identity: HarnessModule, label: str, *, has_tuning: bool) -> Submission:
        """One unit's submission. The harness feature and the unit's own compile exactly one unit's
        rules out of the shared crate (docs/who-edits-the-program.md §14.1)."""
        workdir = self.build.session.workdir
        pre = self.deps.preflight
        return Submission(
            manifest_path=workdir / self.deps.package_dir / "Cargo.toml",
            msg=f"{label} ({pre.package})",
            stem=identity.stem,
            features=(DEFAULT_FEATURE, identity.feature),
            # Workdir-relative, which is how certoraSolanaProver reads a conf path.
            summaries=(
                (self.deps.package_dir / ENVS_DIR / SUMMARIES.unit_composite(identity.module),)
                if has_tuning
                else ()
            ),
            wasm=(
                WasmIdentity(
                    workspace_root=workdir,
                    package_dir=self.deps.package_dir,
                    target_directory=_tree_target_directory(pre, workdir),
                    artifact_stem=pre.artifact_stem,
                )
                if self.deps.chain.tag == "soroban"
                else None
            ),
        )

    @override
    async def fetch_verdicts(
        self, formalized: Formalized[GeneratedHarness]
    ) -> dict[RuleName, Verdict]:
        """Verdicts for the report, read from the job the author's stamping run produced.

        Deliberately not carried out of the authoring loop. The loop's results are what the *agent*
        reasoned about; the report should state what the job says now, and where the two disagree the
        job is right.

        The shared fetcher reads nothing but ``run_link``, so one instance serves every backend with
        a prover job behind it; this one is built per call because a formalizer is cheap to make and
        holding an API client on it would outlive the run.

        Each verdict also carries the family and stand-in the author declared for its rule, which
        the job's results cannot say."""
        verdicts = await make_run_link_fetcher()(formalized)
        return _with_rule_subjects(formalized.result, verdicts)

    @override
    async def source_edits(
        self,
        outcomes: list[ComponentOutcome[GeneratedHarness, U]],
        run: PipelineRun,
    ) -> list[SourceEditRecord]:
        """The edits each delivered unit's verdicts were earned against, as one record per unit.

        Reported through the shared hook rather than a CVLR-specific one, because an edit to the
        program *is* a source edit and the report already has a vocabulary for that —
        ``SourceEditRecord``'s own docstring says its presence means "the component's outcomes are
        claims about the modified code, not the code as shipped". The same shape EVM reports.

        Each unit's diff is its own overlay against the project as the run left it, harness already
        in place, and it survives the working tree being deleted. Two units' overlays are not
        merged. The harness module is never in an overlay — it is a new file and this unit's own
        deliverable, not a modification of the program. The patch that applies to the project as
        shipped is the one :meth:`settle` wrote for the unit, named here by ``patch_path``.
        """
        # Delivered only. A curtailed partial's verdicts are unreliable by construction, and a
        # SourceEditRecord here means "these outcomes are claims about the modified code" — which
        # says nothing useful about outcomes that are not claims at all.
        return await self._edit_records(outcomes, _delivered, Path(run.source.project_root))

    @override
    async def curtailed_source_edits(
        self, outcomes: list[_Outcome], run: PipelineRun
    ) -> list[SourceEditRecord]:
        """The same records for the partials the budget cut short, so the kept draft can be rebuilt
        from the deliverables."""
        return await self._edit_records(outcomes, _partial, Path(run.source.project_root))

    async def _edit_records(
        self,
        outcomes: list[_Outcome],
        harness_of: Callable[[_Outcome], GeneratedHarness | None],
        project: Path,
    ) -> list[SourceEditRecord]:
        records: list[SourceEditRecord] = []
        for outcome in outcomes:
            harness = harness_of(outcome)
            if harness is None or not harness.applied_edits:
                continue
            deliverable = self.deliverables.get(outcome.feat.display_name)
            records.append(
                SourceEditRecord(
                    component=outcome.feat.display_name,
                    applied_edits=[
                        AppliedEditRecord(**e.model_dump()) for e in harness.applied_edits
                    ],
                    cumulative_diff=await asyncio.to_thread(
                        diff_against_baseline, harness.vfs, project
                    ),
                    patch_path=None if deliverable is None else deliverable.patch,
                )
            )
        return records

    @override
    async def settle(self, outcome: _Outcome, run: PipelineRun) -> None:
        """Write the unit's directory (:mod:`composer.spec.cvlr.deliverable`) for a delivered unit,
        and for a curtailed partial: its verdicts are not claims, but without the patch the draft
        the run kept cannot be rebuilt.

        A failure is logged and the unit keeps its outcome: a deliverable that could not be written
        is no reason to report a proof as lost.
        """
        harness = _delivered(outcome) or _partial(outcome)
        if harness is None:
            return
        unit = HarnessModule(outcome.feat.slug)
        try:
            written = await asyncio.to_thread(
                write_unit,
                Path(run.source.project_root),
                unit.module,
                self._unit_tree(unit, harness),
                self._delivered_conf(outcome, unit),
            )
        except Exception:
            _log.exception("cvlr: failed to write the deliverable for %s", outcome.feat.display_name)
            return
        if written is not None:
            self.deliverables[outcome.feat.display_name] = written

    def _unit_files(self, unit: HarnessModule) -> tuple[Path, Path]:
        """The harness module and the summaries file the run writes for ``unit``,
        project-relative."""
        package = self.deps.package_dir
        return (
            package / SPECS_DIR / unit.artifact_file,
            package / ENVS_DIR / SUMMARIES.unit_composite(unit.module),
        )

    def _unit_tree(self, unit: HarnessModule, harness: GeneratedHarness) -> UnitTree:
        dropped: set[str] = set()
        for each in self.units:
            module, summaries = self._unit_files(each)
            dropped |= {
                module.as_posix(), f"{module.as_posix()}{QUARANTINE_SUFFIX}", summaries.as_posix()
            }
        module, summaries = self._unit_files(unit)
        own = {
            module.as_posix(): harness.harness,
            (self.deps.package_dir / SPECS_DIR / "mod.rs").as_posix(): render_mod_rs([unit]),
        }
        # A chain whose prover reads no summaries (Soroban) gets no summaries file.
        if scaffold_for(self.deps.chain.tag).tuning_files:
            tuning = TuningFiles(
                envs_dir=self.deps.package_dir / ENVS_DIR,
                dialect=self.deps.preflight.scaffold.dialect,
                unit=unit.module,
            )
            own[summaries.as_posix()] = tuning.summaries_text(tuple(harness.summaries))
        return UnitTree(
            dropped=frozenset(dropped),
            own=own,
            edits=harness.vfs if harness.applied_edits else {},
            manifest=(self.deps.package_dir / "Cargo.toml").as_posix(),
            withdrawn=tuple(u.feature for u in self.units if u != unit),
        )

    def _delivered_conf(self, outcome: _Outcome, unit: HarnessModule) -> Conf | None:
        """The conf that reruns a delivered unit's rules from the package directory. ``None`` for
        a curtailed partial, and for a result cached before its settings were recorded.

        ``None`` on Soroban too. A conf with no ``build_script`` makes the CLI run ``cargo
        certora-sbf``, which does not build a Soroban contract, so a Soroban rerun conf needs a
        build script shipped with the deliverable; until there is one, none is written.
        """
        harness = _delivered(outcome)
        if harness is None or harness.settings is None:
            return None
        if self.deps.chain.tag == "soroban":
            _log.info("cvlr: no rerun conf is written for a Soroban unit yet")
            return None
        return delivered_conf(
            harness.settings,
            features=(DEFAULT_FEATURE, unit.feature),
            summaries=(ENVS_DIR / SUMMARIES.unit_composite(unit.module),),
            rules=(
                SelectRules(tuple(harness.declared_rules))
                if harness.declared_rules
                else InheritRules()
            ),
            msg=f"{outcome.feat.display_name} ({self.deps.preflight.package})",
        )

    @override
    def unit_deliverables(self) -> dict[ComponentName, UnitDeliverable]:
        return dict(self.deliverables)

    @override
    def build_environment(self) -> BuildEnvironment:
        """Every verdict in this report came out of a cargo build, so the report says how those ran.

        Answered, never omitted: the ``None`` the base returns means "this backend compiles nothing",
        and a reader who cannot tell that from "nobody recorded it" has no use for the field at all.
        """
        sandbox = self.deps.sandbox
        return (
            ConfinedBuilds(provider=sandbox.provider)
            if sandbox.enabled else UnconfinedBuilds()
        )

    @override
    def findings_evidence(self) -> EvidenceFetcher | None:
        """This backend produces findings, because its prover runs analyze what they violated.

        Not unconditional in spirit: what reaches the store is filtered by
        :class:`composer.spec.cvlr.verify._CaptureCallbacks`, so a unit whose only violations were
        the prover running into its own limits contributes evidence for none of them and the report
        says so through the verdicts instead.
        """
        return self._fetch_evidence

    async def _fetch_evidence(self, rule_name: str) -> list[RuleEvidence]:
        # Every instantiation the run analyzed. CVLR's parametric form (``cvlr_rules!`` over several
        # bases) declares one rule per base under distinct names, so this is a list of one today —
        # but the shape is the shared one and narrowing it here would only have to be undone.
        return [
            RuleEvidence(label=r.label, analysis=r.analysis, counterexample=r.counterexample)
            for r in await self.deps.cex_analysis.for_rule(rule_name)
        ]


@dataclasses.dataclass
class CvlrStagedFormalizer[U: FeatureUnit](StagedFormalizer[GeneratedHarness, U]):
    """Declares every unit's harness module before any unit authors one."""

    deps: CvlrDeps[U]

    @override
    async def begin(
        self, jobs: Sequence[BackendJob[U]], run: PipelineRun
    ) -> Formalizer[GeneratedHarness, U]:
        """Declare every unit, then make the one tree they share.

        The order is the whole of it. Both declarations — the ``cfg``-gated ``mod`` lines and the
        cargo features they name — are written into the *project*, once, by this one writer, before
        the tree is copied from it. A feature declared later than the tree would not be in the tree;
        a feature not declared at all makes ``--features unit_x`` fail with "Package does not
        contain this feature", which is the failure ``docs/command-sandbox.md`` §11 item 8 records
        the Rust wheel hitting on a shared crate.
        """
        project = Path(run.source.project_root)
        modules = [HarnessModule(job.feat.slug) for job in jobs]
        manifest = self.deps.package_dir / "Cargo.toml"
        await asyncio.to_thread(clear_components, project)
        declared = await asyncio.to_thread(self.deps.store.declare_modules, modules)
        added = await asyncio.to_thread(
            declare_unit_features, project / manifest, [m.feature for m in modules]
        )
        _log.info(
            "cvlr: declared %d harness module(s) in %s; added %d cargo feature(s)",
            len(modules),
            declared[0],
            len(added),
        )

        tree = SharedTree(
            pristine=project,
            root=self.deps.work_dir / BUILD_DIR,
            source=self.deps.preflight.source,
        )
        await tree.materialize()
        settings = session_settings(self.deps.chain.tag)
        session = CargoSession(
            workdir=tree.root,
            sandbox=self.deps.sandbox,
            toolchain=settings.toolchain,
            check_with=settings.check_with,
            extra_env=settings.extra_env,
        )
        submission_dir = self.deps.work_dir / SUBMISSIONS_DIR
        submission_dir.mkdir(parents=True, exist_ok=True)
        warmed = await session.warm()
        failure = (
            f"could not fetch the dependency graph for {tree.root} "
            f"(exit {warmed.exit_code}):\n{warmed.diagnostics}"
            if isinstance(warmed, WarmFailed)
            else None
        )
        if failure is None and (imports := self.deps.preflight.contract_imports):
            # The tree is a copy without `target/`, so what the gate built is not in it.
            failure = await build_imports(
                session,
                imports,
                target_directory=_tree_target_directory(self.deps.preflight, tree.root),
            )
        build = SharedBuild(
            tree=tree,
            session=session,
            # One permit for the run. Cargo would serialize concurrent builds against this
            # `target/` on its own lock anyway; the permit is the queue the host can see.
            build_sem=asyncio.Semaphore(1),
            submission_dir=submission_dir,
            warm_failure=failure,
        )
        return CvlrFormalizer(GeneratedHarness, "prover", self.deps, build, tuple(modules))


@dataclasses.dataclass
class CvlrPrepared[U: FeatureUnit, Main](PreparedSystem[GeneratedHarness, U, Main]):
    deps: CvlrDeps[U]

    @override
    async def prepare_formalization(
        self, run: PipelineRun
    ) -> StagedFormalizer[GeneratedHarness, U]:
        return CvlrStagedFormalizer(self.deps)


@dataclasses.dataclass
class CvlrPropertiesOnly[U: FeatureUnit, Main](PreparedSystem[GeneratedHarness, U, Main]):
    """The prepared system of a run in a non-formalizing mode: the located main programs only.

    The project is neither scaffolded nor built, so an external mode, which runs on the project
    build, is refused rather than given empty support."""

    @override
    async def prepare_formalization(
        self, run: PipelineRun
    ) -> StagedFormalizer[GeneratedHarness, U]:
        raise RuntimeError(f"a run in the {run.run_mode.value} mode does not formalize")

    @override
    async def prepare_external_mode(self, run: PipelineRun, *, build: bool) -> ModeSupport:
        raise RuntimeError(f"the CVLR backend does not implement the {run.run_mode.value} mode")


@dataclasses.dataclass
class CvlrBackend[App: BaseApplication, Main, U: FeatureUnit]:
    """``PipelineBackend[CvlrPhase, GeneratedHarness, None, HarnessModule, U, Main, App,
    CvlrPreflight | None]`` (P, FormT, H, A, Unit, Main, App, Pre) — structural."""

    chain: CvlrChain[App, Main, U]
    artifact_store: CvlrArtifactStore
    prover_opts: ProverOptions
    sandbox: SandboxConfig
    #: Run-scoped, because rule names repeat across runs and a shared namespace would let one run's
    #: counterexamples be read as another's. Required rather than defaulted to ``None``: a run that
    #: produces no findings should be somebody's decision, not a forgotten argument.
    cex_analysis: CexAnalysisStore
    #: The CVLR releases this run scaffolds the target with. Beside :attr:`package` because it is
    #: the same kind of decision: what this run is pointed at. Narrowed by
    #: :meth:`~composer.spec.cvlr.reference.ChainReference.withholding` when the target is itself
    #: the program one of the :class:`~composer.spec.cvlr.reference.ProgramModel` crates models,
    #: which is the only narrowing there is. One per platform generation; there is no default,
    #: because the right one depends on the target
    #: (:func:`~composer.spec.cvlr.scaffold.select_generation`).
    reference: ChainReference
    #: The run's services for editing the program, finished in :meth:`prepare_system` once
    #: preflight has said which crates are the project's own.
    editing: EditingServices
    #: Where the run's tree and submissions go (:func:`run_work_directory`).
    work_dir: Path
    #: The package to verify. ``None`` lets preflight pick it when there is only one candidate; a
    #: workspace with several is refused rather than guessed at.
    package: str | None = None
    #: Whether preflight points a Soroban contract's token clients at the in-process model
    #: (:attr:`~composer.spec.cvlr.scaffold.ChainScaffold.token_model`). Off by default.
    token_model: bool = False

    core_phases = CorePhases(
        {
            "analysis": CvlrPhase.ANALYSIS,
            "extraction": CvlrPhase.EXTRACTION,
            "formalization": CvlrPhase.FORMALIZATION,
            "report": CvlrPhase.REPORT,
        }
    )

    @property
    def backend_guidance(self) -> str:
        return self.chain.guidance

    @property
    def shared_unit(self) -> SharedUnit[U, Main] | None:
        return self.chain.shared_unit

    @property
    def analysis_spec(self) -> SystemAnalysisSpec:
        # Per chain: a key shared between the two analyses would replay one as the other.
        return SystemAnalysisSpec(f"{self.chain.tag}-analysis", f"{self.chain.tag}-properties")

    async def preflight(self, run: PipelineRun[CvlrPhase, None]) -> CvlrPreflight | None:
        """Scaffold the project, then prove it compiles with a harness in.

        Shares the driver's task group with system analysis, so a workspace that cannot be prepared
        stops the run having spent at most one partial analysis agent instead of surfacing as
        unfixable compiler errors after the whole extraction phase. The gate is a build, so it goes
        on the run's CPU budget rather than its agent budget.

        ``None`` in a non-formalizing mode: the run leaves the project as it is and does not need
        it to build."""
        if run.run_mode in NON_FORMALIZING_MODES:
            return None
        await asyncio.to_thread(snapshot, Path(run.source.project_root))
        pre = await prepare_workspace(
            Path(run.source.project_root),
            package=self.package,
            reference=self.reference,
            sandbox=self.sandbox,
            chain=self.chain.tag,
            token_model=self.token_model,
        )

        async def gate() -> None:
            await gate_workspace(pre, sandbox=self.sandbox, chain=self.chain.tag)

        await run.cpu_runner(
            TaskInfo(
                task_id="cvlr-preflight", label="CVLR preflight", phase=CvlrPhase.PREFLIGHT
            ),
            gate,
        )
        return pre

    async def prepare_system(
        self,
        analyzed: App,
        run: PipelineRun[CvlrPhase, None],
        preflight: CvlrPreflight | None,
    ) -> PreparedSystem[GeneratedHarness, U, Main]:
        ecosystem = self.chain.ecosystem
        if run.run_mode in NON_FORMALIZING_MODES:
            root = Path(run.source.project_root)
            return CvlrPropertiesOnly(
                tuple(ecosystem.locate_main(analyzed, t, root) for t in run.source.mains)
            )
        if preflight is None:
            raise RuntimeError(f"a run in the {run.run_mode.value} mode has no preflight")
        project = Path(run.source.project_root)
        versions = ", ".join(f"{c.name} {c.version}" for c in preflight.sources.crates)
        for gap in preflight.gaps:
            _log.info("cvlr: %s", gap.describe())

        deps = CvlrDeps(
            chain=self.chain,
            store=self.artifact_store,
            prover_opts=self.prover_opts,
            sandbox=self.sandbox,
            preflight=preflight,
            package_dir=preflight.package_dir,
            versions=versions,
            caveats=self.reference.caveats,
            shim=self.reference.shim,
            cex_analysis=self.cex_analysis,
            editing=program_editing(
                self.editing,
                run.env,
                run.source,
                preflight.source,
                preflight.package_dir,
                ecosystem,
            ),
            work_dir=self.work_dir,
        )
        return CvlrPrepared((ecosystem.locate_main(analyzed, run.source.main, project),), deps)

    def to_artifact_id(self, c: U) -> HarnessModule:
        return HarnessModule(c.slug)
