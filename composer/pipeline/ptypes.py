
import asyncio
import enum
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol, Callable, Awaitable, NamedTuple, NotRequired, TypedDict

from pydantic import BaseModel

from composer.io.multi_job import HandlerFactory, TaskInfo, run_task, ConversationContextProvider
from composer.spec.context import (
    WorkflowContext, SourceCode, SourceFields, ComponentGroup
)
from composer.spec.service_host import ServiceHost
from composer.spec.system_model import (
    FeatureUnit,
)
from composer.spec.types import (
    Curtailed, PropertyFormulation, FormalResult, VerificationArtifact,
)
from composer.spec.source.report.collect import ReportableResult
from .run_mode import RunMode


class BackendResult(FormalResult, ReportableResult, Protocol):
    ...


class GaveUp(BaseModel):
    """The single, unified give-up signal (replaces the two structurally-identical copies in
    spec.source.author and foundry.author)."""
    reason: str

#: Default width of the CPU budget (``--max-cpu-tasks``). Each such task is a toolchain
#: invocation that already parallelizes across cores, so a second concurrent one is about all a
#: developer machine absorbs before the two only contend with each other.
DEFAULT_MAX_CPU_TASKS = 2


@dataclass
class TaskRunnerHost[P: enum.Enum, H, S: SourceFields, C]:
    ctx: WorkflowContext[C]
    source: S
    _handler_factory: HandlerFactory[P, H]
    _agent_semaphore: asyncio.Semaphore
    _cpu_semaphore: asyncio.Semaphore

    async def runner[T](
        self,
        task_info: TaskInfo[P],
        job: Callable[[], Awaitable[T]] | Callable[[ConversationContextProvider], Awaitable[T]],
    ) -> T:
        return await run_task(
            factory=self._handler_factory,
            fn=job,
            info=task_info,
            semaphore=self._agent_semaphore
        )

    async def cpu_runner[T](
        self,
        task_info: TaskInfo[P],
        job: Callable[[], Awaitable[T]] | Callable[[ConversationContextProvider], Awaitable[T]],
    ) -> T:
        """:meth:`runner` for a task that is not an agent — a toolchain build, say.

        A run has two budgets. The agent semaphore (``--max-concurrent``, default 4) bounds
        concurrent *model* work; the CPU semaphore (``--max-cpu-tasks``) bounds work that spends
        cores and wall-clock instead. Charging a build to the agent budget would quietly take away
        concurrency the user asked for — a ten-minute cargo build would hold one of the four slots
        for the whole phase it overlaps — but leaving it unbounded is no better once there is more
        than one such task, since two toolchains on the same machine just contend. The task is
        otherwise identical: same handler, phase, and lifecycle events, a different budget."""
        return await run_task(
            factory=self._handler_factory,
            fn=job,
            info=task_info,
            semaphore=self._cpu_semaphore
        )

# ---- run-scoped shared infra, handed to every hook ---------------------------
@dataclass
class PipelineRun[P: enum.Enum, H](TaskRunnerHost[P, H, SourceCode, None]):
    env: ServiceHost
    #: How much of the inferred property set this run pursues. It rides here rather than
    #: through the driver's signature because it is read in two places on opposite sides of
    #: the backend seam — the driver, which prunes the batches, and the author, whose exits
    #: tighten — and this object already reaches both.
    run_mode: RunMode = RunMode.COMPREHENSIVE
    #: The installed property generator that replaces the native analysis and extraction (see
    #: :mod:`composer.pipeline.property_generators`), or ``None`` for the native ones.
    property_generator: str | None = None


class CorePhases[P: enum.Enum](TypedDict):
    """The backend maps its own phase enum onto the three core phases the driver tags."""
    analysis: P
    extraction: P
    formalization: P
    report: P
    #: The phase an external run mode's work is tagged with (see ``composer.pipeline.modes``).
    #: A backend without one has its mode's work tagged ``formalization``, the phase it replaces.
    external_mode: NotRequired[P]


@dataclass(frozen=True)
class SystemAnalysisSpec:
    """The backend's contribution to the shared analysis call. The analyzed type is the
    ecosystem's ``App`` (SourceApplication for EVM; the prover's harnessed lift is its
    prepare_system, not analysis)."""
    analysis_key: str
    properties_key: str
    extra_input: list[str | dict] = field(default_factory=list)


@dataclass
class BackendJob[U: FeatureUnit]:
    # ``U`` is the *formalized unit* type the paired backend consumes (EVM's
    # ``ContractComponentInstance``, Solana's invariant unit, …) — see ``FeatureUnit``. The shared
    # driver is generic over it; a backend narrows it to its concrete unit and reads its members
    # without casts.
    feat: U
    props: list[PropertyFormulation]


@dataclass
class ExtractedBatch[U: FeatureUnit](BackendJob[U]):
    """One component's extracted properties, after every post-inference plugin, with the
    component's cache namespace (``feat_ctx``). Formalization and an external run mode both key
    their per-component work under ``feat_ctx``, so a component's cache entries stay together."""
    feat_ctx: WorkflowContext[ComponentGroup]


class ExtractionFailure[U: FeatureUnit](NamedTuple):
    """A component whose property extraction raised, and what took it down."""
    unit: U
    error: BaseException

    def describe(self) -> str:
        return f"{self.unit.display_name}: {self.error}"


class FinalProperties(BaseModel):
    """A component's property batch as it left the property pipeline — after
    every post-inference plugin rewrite — plus the tool-contributing plugin
    ids the driver gated in. Together these are exactly the inputs
    ``FORMALIZATION_KEY`` is derived from, so an offline walker
    (``composer.cli.cache_autoprove``) can reconstruct the formalization edge without
    sniffing the store. Written by the driver at formalization time; the
    pre-rewrite batch remains ``_BugAnalysisCache``."""
    items: list[PropertyFormulation]
    tool_plugins: list[str]

class PluginArtifact(BaseModel):
    """One registered verification artifact with its contributing plugin's id —
    the driver stamps the attribution, so plugins never handle their own id."""
    plugin: str
    artifact: VerificationArtifact


class RegisteredArtifacts(BaseModel):
    """The artifacts a batch's plugin tools registered during formalization,
    cached under the formalization namespace so cache replays (where the tools
    never run) still carry them into the report."""
    items: list[PluginArtifact]


@dataclass(frozen=True)
class PersistedPluginArtifact:
    """A registered artifact after the store wrote it: the registration plus
    the project-relative path the report records."""
    plugin: str
    artifact: VerificationArtifact
    path: Path


@dataclass(frozen=True)
class Delivered[FormT: BackendResult]:
    """A formalization result and the project-relative path it was persisted to. The path exists
    only because the result does, so the two travel together rather than as independent fields.
    On its own this means a *successful* formalization; wrapped in a `Curtailed` it is the
    quarantined partial a budget-cut author managed to publish."""
    result: FormT
    deliverable: Path

    @property
    def unit_file(self) -> str:
        # The verdict-disambiguation key (file, unit_name), never displayed; must match what the
        # verdict fetchers emit — the prover's is `Path(loc.file).name` (basename) — so basename,
        # not the full project-relative path.
        return self.deliverable.name

    @property
    def run_link(self) -> str | None:
        return self.result.output_link

@dataclass
class ComponentOutcome[FormT: BackendResult, U: FeatureUnit](BackendJob[U]):
    result: Delivered[FormT] | GaveUp | BaseException | Curtailed[Delivered[FormT]]
    #: Verification artifacts the batch's plugin tools registered, already
    #: persisted by the artifact store. Independent of ``result``: a component
    #: that gave up may still have produced artifacts worth reporting.
    artifacts: list[PersistedPluginArtifact] = field(default_factory=list)

@dataclass
class CorePipelineResult[FormT: BackendResult]:
    # The result rollup is unit-agnostic — it only reads ``feat.display_name`` (a ``FeatureUnit``
    # member) — so it stays mono in the unit type and widens the outcomes to the protocol.
    n_components: int
    n_properties: int
    outcomes: list[ComponentOutcome[FormT, FeatureUnit]]
    failures: list[str]
    run_mode: RunMode = RunMode.COMPREHENSIVE
    #: How many inferred properties the run chose not to pursue. Non-zero only under
    #: ``PRIORITIZED``; ``n_properties`` counts only the ones it did.
    n_deprioritized: int = 0
    #: An external mode's own verdict on the run (``ModeResult.succeeded``). ``None`` for a run
    #: the driver formalized itself, whose success is read off ``outcomes`` instead.
    mode_succeeded: bool | None = None

    @property
    def n_delivered(self) -> int:
        """Components that produced a deliverable — a successful formalization. Everything else
        (a ``GaveUp``, a budget ``Curtailed``, or a crash) is a component with no reliable
        result."""
        return sum(1 for o in self.outcomes if isinstance(o.result, Delivered))

    @property
    def n_partial(self) -> int:
        """Components the budget cut short after they had published something. Not deliveries:
        the partial was written with the gates lifted. But it is on disk and in the report's
        appendix, so a run whose only output is partials has output."""
        return sum(
            1 for o in self.outcomes
            if isinstance(o.result, Curtailed) and o.result.partial is not None
        )

    @property
    def only_partials(self) -> bool:
        """No component delivered, and at least one published a partial before the budget cut it
        short. A run that stops after its properties, or hands them to an external mode,
        formalizes nothing, so it has no outcomes and this is false. A run with no deliveries and
        no partials is :attr:`all_failed` instead."""
        return self.n_delivered == 0 and self.n_partial > 0

    @property
    def curtailed_headline(self) -> str:
        """The end-of-run line every entry point prints when :attr:`only_partials`. Other
        components may have given up or crashed, so it does not claim the budget stopped them
        all."""
        return (
            f"RUN CURTAILED: no component delivered; {self.n_partial} published a partial "
            "result before the budget cut it short, unverified."
        )

    @property
    def all_failed(self) -> bool:
        """Every attempted component ended with nothing to show: it gave up, crashed, or was
        budget-curtailed before publishing anything. A curtailed component's partial counts as
        something, since a consumer receives it. Guarded on a non-empty outcome set so "all of
        nothing" is never reported as failure.

        A run handed to an external mode formalizes nothing, so it has no outcomes; the mode's own
        verdict decides instead."""
        if self.mode_succeeded is not None:
            return not self.mode_succeeded
        return bool(self.outcomes) and self.n_delivered == 0 and self.n_partial == 0

    @property
    def failure_headline(self) -> str:
        """The end-of-run line every entry point prints when :attr:`all_failed`. A run handed
        to an external mode formalized nothing, so "every component failed" would misdescribe
        it; its line names what the mode was for instead."""
        if self.mode_succeeded is not None:
            if self.run_mode is RunMode.EVALUATE:
                return "RUN FAILED: the evaluation produced no usable result."
            return f"RUN FAILED: the {self.run_mode.value} run reported failure."
        return "RUN FAILED: every component failed to generate or gave up."

class PhaseBudget(TypedDict):
    """Per-phase spending *caps* (USD). Ceilings, not allotments: they bound
    how much a single phase may hog, and need not sum to the run total —
    unspent phase money stays in the run pool for later phases."""
    formalization_preparation: float
    system_analysis: float
    system_preparation: float
    property_extraction: float
    formalization: float


@dataclass(frozen=True)
class RunBudget:
    """The run's token-cost budget: ``total`` is the pool (the real bound on
    overall spend); ``caps`` are the per-phase ceilings drawn against it."""
    total: float
    caps: PhaseBudget

__all__ = [
    "DEFAULT_MAX_CPU_TASKS",
    "CorePipelineResult",
    "ComponentOutcome",
    "Curtailed",
    "Delivered",
    "BackendJob",
    "ExtractedBatch",
    "ExtractionFailure",
    "SystemAnalysisSpec",
    "CorePhases",
    "GaveUp",
    "BackendResult",
    "PipelineRun"
]
