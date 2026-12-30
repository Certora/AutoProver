"""The CVLR backend: Solana programs, checked by the Certora Solana Prover.

The front half (the Solana model, the analysis and property prompts, ``locate_main``) is the
ecosystem's. This module adds a preflight that scaffolds and gates the workspace, a staged
formalizer that declares the harness modules, the per-unit authoring loop, and verdicts read back
from the Prover.

**Why the formalizer is staged.** ``specs/mod.rs`` needs a ``mod`` line per unit and the package
manifest needs a feature per unit, and no single unit knows what the others are. So both are
written once, by one writer, when every unit is known.

**Why every unit shares one working tree.** Each unit's module is declared behind its own cargo
feature. A module behind a disabled ``cfg`` is never compiled, so one unit's broken draft neither
breaks nor dirties another's build. The dependency graph is then fetched and compiled once instead
of once per unit. Builds are serialized behind one permit, because they share one ``target/``:
cargo would serialize them anyway on its own lock, and the permit is a queue the host can see. The
tree itself is derived (:mod:`composer.spec.cvlr.tree`).
"""

import asyncio
import dataclasses
import enum
import logging
import shutil
import tempfile
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from pathlib import Path
from typing import override

from composer.cargo.sbf import sbf_check
from composer.cargo.session import CargoSession, WarmFailed
from composer.pipeline.core import (
    ComponentOutcome,
    CorePhases,
    Formalizer,
    PipelineRun,
    PreparedSystem,
    StagedFormalizer,
    SystemAnalysisSpec,
    ToolBinder,
)
from composer.pipeline.ecosystem import SOLANA
from composer.pipeline.ptypes import BackendJob, Curtailed, Delivered, GaveUp
from composer.prover.core import ProverOptions, results_api_for
from composer.sandbox.config import SandboxConfig
from composer.sandbox.recipes import prepare_sandbox_cargo_home
from composer.spec.context import CvlrGeneration, WorkflowContext
from composer.spec.cvlr.author import batch_cvlr_generation
from composer.spec.cvlr.editor import EditingServices, ProgramEditing, program_editing
from composer.spec.cvlr.conf import (
    HOST_RUST_TOOLCHAIN,
    PLATFORM_TOOLS_VERSION,
)
from composer.spec.cvlr.guidance import solana_cvlr_guidance
from composer.spec.cvlr.harness import CvlrArtifactStore, GeneratedHarness, HarnessModule
from composer.spec.cvlr.preflight import CvlrPreflight, gate_workspace, prepare_workspace
from composer.spec.cvlr.prover import Submission
from composer.spec.cvlr.scaffold import ENVS_DIR, declare_unit_features
from composer.spec.cvlr.tree import SharedTree
from composer.spec.cvlr.tuning import TuningFiles
from composer.spec.cvlr.verify import CexAnalysis, HarnessTarget, VerifyDeps
from composer.spec.cvlr.reference import ChainReference
from composer.spec.solana.model import (
    SolanaApplication,
    SolanaComponentInstance,
    SolanaProgramInstance,
)
from composer.io.multi_job import TaskInfo
from composer.spec.source.cex_capture import CexAnalysisStore, as_evidence
from composer.spec.source.report.collect import (
    EvidenceFetcher,
    Formalized,
    Verdict,
    ViolationEvidence,
)
from composer.spec.source.report.schema import (
    AppliedEditRecord,
    BuildEnvironment,
    ConfinedBuilds,
    RuleName,
    SourceEditRecord,
    StandIn,
    UnconfinedBuilds,
)
from composer.spec.source.munge.vfs_diff import diff_against_baseline
from composer.spec.source.report_prover import make_run_link_fetcher
from composer.spec.types import PropertyFormulation

_log = logging.getLogger(__name__)

#: The units' shared tree, in the run's work directory (:func:`run_work_directory`).
BUILD_DIR = "build"

#: Preflight's own copy of the project, deleted once it has compiled.
PREFLIGHT_DIR = "preflight"

#: Holds the cargo home preflight reads the project's graph with. No build can write it.
PREFLIGHT_READS_DIR = "preflight-reads"

#: Each submission's build script, its command file and its conf, beside :data:`BUILD_DIR` rather
#: than in it: the Prover runs the script unconfined, so nothing the confined build can write may
#: hold it (:func:`composer.cargo.sbf.write_build_script`).
SUBMISSIONS_DIR = "submissions"


@asynccontextmanager
async def run_work_directory() -> AsyncIterator[Path]:
    """The run's work directory, outside the project and deleted when the run ends.

    Never under ``.certora_internal``: the Prover's source collector skips paths inside that
    directory, so a submission built there uploads its ``.so`` and none of its Rust, and the job
    still succeeds.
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
class CvlrDeps:
    """What every unit's authoring session needs, decided once for the run."""

    store: CvlrArtifactStore
    prover_opts: ProverOptions
    sandbox: SandboxConfig
    preflight: CvlrPreflight
    #: ``cvlr 0.6.6, cvlr-solana 0.5.2, …`` — stated in the prompt, so a reader of a transcript can
    #: tell which release the advice in it was about.
    versions: str
    #: The run's platform generation.
    reference: ChainReference
    #: Where each violated rule's analysis lands, for the report to reshape into findings. Units
    #: write to their own part of it (:meth:`evidence_of`).
    cex_analysis: CexAnalysisStore
    #: The source tools every unit's agents read the program through, and the store their edits
    #: to it are committed to.
    editing: ProgramEditing
    #: Where the run's tree and submissions go (:func:`run_work_directory`).
    work_dir: Path

    def evidence_of(self, harness_file: str) -> CexAnalysisStore:
        """The part of :attr:`cex_analysis` that belongs to the unit whose harness is
        ``harness_file``. Two units may each have a rule of one name."""
        # A label may not hold a dot. The Postgres store searches a namespace with ``LIKE`` and
        # escapes nothing: the slash keeps ``vault`` from finding ``vault_admin``'s, and a ``_``
        # would match any character. A module name holds no hyphen, so the two cannot collide.
        unit = f"{Path(harness_file).stem.replace('_', '-')}/"
        return dataclasses.replace(
            self.cex_analysis, namespace=(*self.cex_analysis.namespace, unit)
        )


@dataclasses.dataclass(frozen=True)
class SharedBuild:
    """The one working tree, the one cargo session over it, and the permit that serializes them.

    Made once per run in :meth:`CvlrStagedFormalizer.begin`.
    """

    tree: SharedTree
    session: CargoSession
    #: One permit for the whole run. Held across staging, the local cargo invocation and the
    #: Prover's rebuild and upload, and not across the cloud job — see
    #: :meth:`composer.spec.cvlr.verify.HarnessTarget.build_slot`.
    build_sem: asyncio.Semaphore
    #: Where submissions are written; see :data:`SUBMISSIONS_DIR`.
    submission_dir: Path
    #: Why the dependency graph could not be fetched, when it could not. Nothing any unit authors
    #: would build then. Carried rather than raised, so the run still ends with a report.
    warm_failure: str | None = None


type _Outcome = ComponentOutcome[GeneratedHarness, SolanaComponentInstance]


def _with_rule_subjects(
    harness: GeneratedHarness, verdicts: dict[RuleName, Verdict]
) -> dict[RuleName, Verdict]:
    """``verdicts`` with the family and stand-in the author declared for each rule."""
    subjects = {s.rule: s for s in harness.rule_subjects}
    return {
        name: v if (s := subjects.get(name)) is None else dataclasses.replace(
            v,
            family=s.family,
            stand_in=None if s.reason is None else StandIn(function=s.function, reason=s.reason),
        )
        for name, v in verdicts.items()
    }


@dataclasses.dataclass
class CvlrFormalizer(Formalizer[GeneratedHarness, SolanaComponentInstance]):
    deps: CvlrDeps
    build: SharedBuild

    @override
    async def formalize(
        self,
        label: str,
        feat: SolanaComponentInstance,
        props: list[PropertyFormulation],
        ctx: WorkflowContext[GeneratedHarness],
        run: PipelineRun,
        extra_tools: ToolBinder[SolanaComponentInstance],
    ) -> GeneratedHarness | Curtailed[GeneratedHarness] | GaveUp:
        identity = HarnessModule(feat.slug)
        if self.build.warm_failure is not None:
            return GaveUp(reason=self.build.warm_failure)

        session = self.build.session
        package_dir = self.deps.preflight.package_dir
        package_root = session.workdir / package_dir
        tuning = TuningFiles(
            envs_dir=package_root / ENVS_DIR,
            dialect=self.deps.preflight.scaffold.dialect,
            unit=identity.module,
        )
        target = HarnessTarget(
            session=session,
            package=self.deps.preflight.package,
            package_root=package_root,
            tuning=tuning,
            unit=identity,
            tree=self.build.tree,
            build_sem=self.build.build_sem,
        )
        verify = VerifyDeps(
            target=target,
            submission=Submission(
                manifest_path=package_root / "Cargo.toml",
                msg=f"{label} ({self.deps.preflight.package})",
                stem=identity.stem,
                # Workdir-relative, which is how certoraSolanaProver reads a conf path.
                summaries=(tuning.composite_path().relative_to(session.workdir),),
            ),
            submission_dir=self.build.submission_dir,
            prover_opts=self.deps.prover_opts,
            analysis=CexAnalysis(store=self.deps.evidence_of(identity.artifact_file)),
        )
        return await batch_cvlr_generation(
            ctx.abstract(CvlrGeneration),
            props=props,
            component=feat,
            env=run.env,
            description=label,
            program=self.deps.preflight.package,
            module=identity.module,
            cvlr_versions=self.deps.versions,
            reference=self.deps.reference,
            verify=verify,
            editing=self.deps.editing,
        )

    @override
    async def fetch_verdicts(
        self, formalized: Formalized[GeneratedHarness]
    ) -> dict[RuleName, Verdict]:
        """Verdicts read from the job the author's stamping run produced, not from the authoring
        loop: that holds what the agent saw, and the report states what the job says. Each also
        carries the family and stand-in the author declared for its rule."""
        return _with_rule_subjects(
            formalized.result,
            await make_run_link_fetcher(
                results_api_for(self.deps.prover_opts)
            )(formalized),
        )

    @override
    def build_environment(self) -> BuildEnvironment:
        sandbox = self.deps.sandbox
        return ConfinedBuilds(provider=sandbox.provider) if sandbox.enabled else UnconfinedBuilds()

    @override
    async def source_edits(self, outcomes: list[_Outcome], run: PipelineRun) -> list[SourceEditRecord]:
        """The edits each delivered unit's verdicts were earned against, one record per unit.

        Each diff is that unit's overlay against the project as the run left it, harness in place.
        Two units' overlays are not merged. The harness module is never in one: it is the unit's
        deliverable, not a change to the program.
        """
        project = Path(run.source.project_root)
        records: list[SourceEditRecord] = []
        for outcome in outcomes:
            match outcome.result:
                case Delivered(result=harness) if harness.applied_edits:
                    records.append(
                        SourceEditRecord(
                            component=outcome.feat.display_name,
                            applied_edits=[
                                AppliedEditRecord(**e.model_dump()) for e in harness.applied_edits
                            ],
                            cumulative_diff=await asyncio.to_thread(
                                diff_against_baseline, harness.vfs, project
                            ),
                        )
                    )
                case _:
                    # A curtailed partial's outcomes are not claims, so there is nothing for a
                    # record to qualify.
                    pass
        return records

    @override
    def findings_evidence(self) -> EvidenceFetcher | None:
        """The counterexamples the prover runs analyzed. A violation of an assertion the Prover
        generated for its own limits is never stored
        (:class:`composer.spec.cvlr.verify._CaptureCallbacks`), so it supplies none."""
        return self._fetch_evidence

    async def _fetch_evidence(self, spec_file: str, rule_name: RuleName) -> list[ViolationEvidence]:
        evidence = self.deps.evidence_of(spec_file)
        return [as_evidence(r) for r in await evidence.for_rule(rule_name)]


@dataclasses.dataclass
class CvlrStagedFormalizer(StagedFormalizer[GeneratedHarness, SolanaComponentInstance]):
    """Declares every unit's harness module before any unit authors one."""

    deps: CvlrDeps

    @override
    async def begin(
        self, jobs: Sequence[BackendJob[SolanaComponentInstance]], run: PipelineRun
    ) -> Formalizer[GeneratedHarness, SolanaComponentInstance]:
        """Declare every unit in the project, then copy the project into the tree they share.

        In that order: a feature the tree's manifest does not declare fails the unit's build with
        "Package does not contain this feature".
        """
        project = Path(run.source.project_root)
        modules = [HarnessModule(job.feat.slug) for job in jobs]
        manifest = self.deps.preflight.package_dir / "Cargo.toml"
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
        session = CargoSession(
            workdir=tree.root,
            sandbox=self.deps.sandbox,
            toolchain=HOST_RUST_TOOLCHAIN,
            check_with=sbf_check(PLATFORM_TOOLS_VERSION),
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
        if failure is not None:
            _log.error("cvlr: every unit gives up: %s", failure)
        build = SharedBuild(
            tree=tree,
            session=session,
            build_sem=asyncio.Semaphore(1),
            submission_dir=submission_dir,
            warm_failure=failure,
        )
        return CvlrFormalizer(GeneratedHarness, "prover", self.deps, build)


@dataclasses.dataclass
class CvlrPrepared(
    PreparedSystem[GeneratedHarness, SolanaComponentInstance, SolanaProgramInstance]
):
    deps: CvlrDeps

    @override
    async def prepare_formalization(
        self, run: PipelineRun
    ) -> StagedFormalizer[GeneratedHarness, SolanaComponentInstance]:
        return CvlrStagedFormalizer(self.deps)


@dataclasses.dataclass
class CvlrBackend:
    """``PipelineBackend[CvlrPhase, GeneratedHarness, None, HarnessModule, SolanaComponentInstance,
    SolanaProgramInstance, SolanaApplication, CvlrPreflight]`` (P, FormT, H, A, Unit, Main, App, Pre)
    — structural."""

    artifact_store: CvlrArtifactStore
    prover_opts: ProverOptions
    sandbox: SandboxConfig
    #: Run-scoped: rule names repeat across runs, and a shared namespace would let one run's
    #: counterexamples be read as another's.
    cex_analysis: CexAnalysisStore
    #: The CVLR releases this run scaffolds the target with. There is no default: the right set
    #: depends on the target's platform generation
    #: (:func:`~composer.spec.cvlr.scaffold.select_generation`).
    reference: ChainReference
    #: The run's services for editing the program, finished in :meth:`prepare_system` once
    #: preflight has said which crates are the project's own.
    editing: EditingServices
    #: Where the run's tree and submissions go (:func:`run_work_directory`).
    work_dir: Path
    #: The package to verify.
    package: str

    @property
    def backend_guidance(self) -> str:
        return solana_cvlr_guidance()

    @property
    def analysis_spec(self) -> SystemAnalysisSpec:
        # The analysis is of the project, and what follows it is of one package: a cached harness
        # is for the crate it was written into.
        return SystemAnalysisSpec("solana-analysis", f"cvlr-properties-{self.package}")

    core_phases = CorePhases(
        {
            "analysis": CvlrPhase.ANALYSIS,
            "extraction": CvlrPhase.EXTRACTION,
            "formalization": CvlrPhase.FORMALIZATION,
            "report": CvlrPhase.REPORT,
        }
    )

    async def preflight(self, run: PipelineRun[CvlrPhase, None]) -> CvlrPreflight:
        """Scaffold the project, then prove it compiles with a harness in.

        Runs beside system analysis, so a workspace that cannot be prepared stops the run having
        spent at most one partial analysis agent. The gate is a build, so it goes on the run's CPU
        budget rather than its agent budget, and it builds a copy: the project's build scripts can
        write anywhere in the directory a build runs in."""
        project = Path(run.source.project_root)
        pre = await prepare_workspace(
            project,
            package=self.package,
            reference=self.reference,
            cargo_home=(
                prepare_sandbox_cargo_home(self.work_dir / PREFLIGHT_READS_DIR)
                if self.sandbox.enabled else None
            ),
        )

        async def gate() -> None:
            tree = SharedTree(
                pristine=project, root=self.work_dir / PREFLIGHT_DIR, source=pre.source
            )
            await tree.materialize()
            await gate_workspace(pre, sandbox=self.sandbox, workdir=tree.root)
            await asyncio.to_thread(shutil.rmtree, tree.root, ignore_errors=True)

        await run.cpu_runner(
            TaskInfo(
                task_id="cvlr-preflight", label="CVLR preflight", phase=CvlrPhase.PREFLIGHT
            ),
            gate,
        )
        return pre

    async def prepare_system(
        self,
        analyzed: SolanaApplication,
        run: PipelineRun[CvlrPhase, None],
        preflight: CvlrPreflight,
    ) -> PreparedSystem[GeneratedHarness, SolanaComponentInstance, SolanaProgramInstance]:
        versions = ", ".join(f"{c.name} {c.version}" for c in preflight.sources.crates)
        for gap in preflight.gaps:
            _log.info("cvlr: %s", gap.describe())

        deps = CvlrDeps(
            store=self.artifact_store,
            prover_opts=self.prover_opts,
            sandbox=self.sandbox,
            preflight=preflight,
            versions=versions,
            reference=self.reference,
            cex_analysis=self.cex_analysis,
            editing=program_editing(
                self.editing,
                run.env,
                run.source,
                preflight.source,
                preflight.package_dir,
                SOLANA,
            ),
            work_dir=self.work_dir,
        )
        return CvlrPrepared((SOLANA.locate_main(analyzed, run.source.main),), deps)

    def to_artifact_id(self, c: SolanaComponentInstance) -> HarnessModule:
        return HarnessModule(c.slug)
