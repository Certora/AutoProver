from typing import Protocol, AsyncIterator, TYPE_CHECKING
from collections.abc import Mapping
import json
import sys
import pathlib
import enum
from contextlib import AbstractContextManager, asynccontextmanager

import asyncio
from dataclasses import dataclass

from pydantic import (
    BaseModel, ConfigDict, Field, NonNegativeFloat, PositiveFloat, ValidationError,
    field_validator,
)

from composer.input.types import (
    ExtendedModelOptions, PropertySetOptions,
)
from composer.input.files import Document, resolve_document_paths

from composer.diagnostics.logging_setup import setup_autoprove_logging
from composer.spec.context import MainTarget, SourceFields, WorkflowContext, SourceCode
from composer.spec.service_host import ServiceHost
from composer.workflow.services import IndexedConnections, standard_connections
from composer.pipeline.ptypes import (
    PipelineRun, BackendResult,
    CorePipelineResult, PhaseBudget, RunBudget
)
from composer.spec.artifacts import ArtifactIdentifier
from composer.spec.system_model import FeatureUnit, BaseApplication
from composer.spec.service_host import ModelProvider
from composer.spec.types import SourceIdentifier
from composer.spec.gen_types import under_project
from composer.spec.source.report.schema import ReportBackend
from composer.pipeline.ecosystem import Ecosystem
from .core import PipelineBackend, run_pipeline
from .property_set import PropertySet
from .property_generators import resolve_property_generator
from .run_mode import NON_FORMALIZING_MODES, RunMode
from .run_failure import reporting_run_failure
from .plugins import applicable_plugin_manifest
from .run_tags import AutoProveCacheTags, CACHE_ROOT_RECORD
from composer.io.multi_job import HandlerFactory, run_task, TaskInfo
from composer.diagnostics.timing import RunSummary, install_run_summary
from composer.io.context import DefaultRetryPolicy, install_retry_policy
import composer.llm.registry as llm_registry
from composer.llm.pricing import PriceProvider
from composer.rag.models import get_model
from composer.io.thread_logging import RunDataLogger, thread_logger, default_logging_ns
from composer.rag.models import DefaultEmbedder
from composer.ui.tool_display import async_tool_context
from composer.core.user import user_data_ns, get_uid
from composer.spec.source.design_doc_finder import (
    resolve_design_doc, DESIGN_DOC_DISCOVERY_TASK_ID, discovery_cache_key
)
if TYPE_CHECKING:
    from sentence_transformers import SentenceTransformer

from certora_autosetup.harnesser.swap import swap_library_main_contract_paths
import hashlib


def autoprover_version() -> str:
    """The git commit recorded for a ``git+``-installed ``ai-composer`` (its ``direct_url.json``),
    else the package version, else ``"unknown"``."""
    try:
        from importlib.metadata import distribution
        dist = distribution("ai-composer")
        raw = dist.read_text("direct_url.json")
        if raw:
            commit = json.loads(raw).get("vcs_info", {}).get("commit_id")
            if commit:
                return str(commit)
        return dist.version
    except Exception:
        return "unknown"


def root_cache_key(
    project_root: str,
    system_doc_path: pathlib.Path | None,
    relative_path: str,
    contract_name: str,
    tool_version: str,
):
    # A source-only run (no design doc) hashes a fixed sentinel in place of the doc
    # bytes, so it gets a stable key that is distinct from any real document.
    doc_hash = (
        hashlib.sha256(system_doc_path.read_bytes()).hexdigest()
        if system_doc_path is not None
        else "no-design-doc"
    )
    combined = "|".join([project_root, doc_hash, relative_path, contract_name, tool_version])
    return hashlib.sha256(combined.encode()).hexdigest()


def user_ns(*parts: str | tuple[str, ...]) -> tuple[str, ...]:
    out: list[str] = []
    for p in parts:
        if isinstance(p, str):
            out.append(p)
        else:
            out.extend(p)
    return user_data_ns() + tuple(out)


BUDGET_PHASES: tuple[str, ...] = tuple(PhaseBudget.__annotations__)


class BudgetFile(BaseModel):
    """Schema of a ``--budget`` file.

    A phase without an explicit cap defaults to ``total`` (bounded by the pool alone —
    caps are ceilings, not allotments). A cap of ``0.0`` is legal and puts that phase in
    the wrap-up window from its first monitor tick."""
    model_config = ConfigDict(extra="forbid")

    total: PositiveFloat = Field(description="The run pool in USD — the real bound on overall spend.")
    caps: dict[str, NonNegativeFloat] = Field(
        default_factory=dict,
        description="Per-phase ceilings in USD, drawn against the pool; any subset of the phase names.",
    )

    @field_validator("caps")
    @classmethod
    def _known_phases(cls, v: dict[str, float]) -> dict[str, float]:
        if (unknown := set(v) - set(BUDGET_PHASES)):
            raise ValueError(
                f"unknown phase(s) {sorted(unknown)}; valid phases: {list(BUDGET_PHASES)}"
            )
        return v

    def to_run_budget(self) -> RunBudget:
        return RunBudget(
            total=self.total,
            caps=PhaseBudget(**{p: self.caps.get(p, self.total) for p in BUDGET_PHASES}),  # type: ignore[typeddict-item]
        )


def parse_budget_scalar(total: float) -> RunBudget:
    """A pool-only run budget: ``total`` USD with no per-phase ceilings (every cap
    defaults to ``total``, so only the pool ever trips). The scalar form of a budget
    file, behind ``--budget-total``."""
    try:
        return BudgetFile(total=total).to_run_budget()
    except ValidationError as e:
        raise ValueError(f"invalid --budget-total {total}: {e}") from e


def parse_budget_file(path: pathlib.Path) -> RunBudget:
    """Parse a run-budget file (JSON, or YAML when PyYAML is installed) into a `RunBudget`.
    See :class:`BudgetFile` for the schema."""
    if path.suffix in (".yaml", ".yml"):
        try:
            import yaml
        except ImportError as e:
            raise ValueError(
                f"budget file {path} is YAML but PyYAML is not installed; use JSON instead"
            ) from e
        raw = yaml.safe_load(path.read_text())
    else:
        raw = json.loads(path.read_text())
    try:
        return BudgetFile.model_validate(raw).to_run_budget()
    except ValidationError as e:
        raise ValueError(f"invalid budget file {path}: {e}") from e


def resolve_budget(budget: str | None, budget_total: float | None) -> RunBudget | None:
    """The run's budget from the two flags that can express one, or None when neither
    was given. They are alternative spellings of the same thing, so passing both is a
    caller error rather than something to reconcile — the parsers reject it as a
    mutually exclusive group, and this catches callers that build args directly."""
    if budget is not None and budget_total is not None:
        raise ValueError("--budget and --budget-total are mutually exclusive")
    if budget is not None:
        return parse_budget_file(pathlib.Path(budget))
    if budget_total is not None:
        return parse_budget_scalar(budget_total)
    return None


def reject_unpriced_budget(
    budget: RunBudget | None, pricing: Mapping[str, PriceProvider]
) -> None:
    """Refuse a budgeted run on a model with no known price. The budget is enforced
    by pricing each call, and an unpriced model's calls cost $0, so the budget could
    never trip. ``pricing`` maps each model name the run uses to its pricing curve."""
    if budget is None:
        return
    unpriced = sorted(name for name, price in pricing.items() if price(0) is None)
    if unpriced:
        raise ValueError(
            f"a run budget is set, but no price is known for {', '.join(unpriced)}: "
            "its calls would cost $0 and the budget could never trip. Add the model to "
            "composer/llm/pricing.py, or run without --budget/--budget-total."
        )


class PipelineArgs(ExtendedModelOptions, PropertySetOptions, Protocol):
    @property
    def recursion_limit(self) -> int:
        ...

    @property
    def interactive(self) -> bool:
        ...

    @property
    def max_concurrent(self) -> int:
        ...

    @property
    def max_cpu_tasks(self) -> int:
        ...

    @property
    def threat_model(self) -> str | None:
        ...

    @property
    def extra_context(self) -> list[str] | None:
        """Documents of user-supplied background about the application, fed to property
        inference in the order given. A directory entry is swept for the documents in
        it."""
        ...

    @property
    def cache_ns(self) -> str | None:
        ...

    @property
    def memory_ns(self) -> str | None:
        ...

    @property
    def max_bug_rounds(self) -> int:
        ...

    @property
    def project_root(self) -> str:
        ...
    
    @property
    def main_contract(self) -> str:
        ...

    @property
    def system_doc(self) -> str | None:
        ...

    @property
    def budget(self) -> str | None:
        """Path to a run-budget file (see :func:`parse_budget_file`), or None to run unbudgeted."""
        ...

    @property
    def budget_total(self) -> float | None:
        """The run pool in USD, as a scalar alternative to ``budget`` (see
        :func:`parse_budget_scalar`). At most one of the two is set; None for neither."""
        ...

    @property
    def time_budget(self) -> float | None:
        """
        Time in floating point seconds that autoprover should run. None to run with unlimited, in process timeout
        """

@dataclass
class StagedPipeline:
    conns: IndexedConnections
    llm_models: ModelProvider
    embed_model: "SentenceTransformer"
    source: SourceCode
    logger: RunDataLogger
    root_key: str

class Continuation[P: enum.Enum, H, App: BaseApplication, Main, U: FeatureUnit](Protocol):
    async def __call__[FormT: BackendResult, A: ArtifactIdentifier, Pre](
        self,
        env: ServiceHost,
        backend: PipelineBackend[P, FormT, H, A, U, Main, App, Pre],
    ) -> CorePipelineResult[FormT]:
        ...

class AtExit(Protocol):
    async def __call__(
        self,
        run: SourceFields,
        logger: RunDataLogger
    ) -> None:
        ...

def parse_main_contracts(arg: str) -> list[tuple[str, str]]:
    """The ``(path, name)`` of each main contract in ``arg``: ``path:Name``, or several of them
    separated by commas.

    Raises:
        ValueError: If an entry is not ``path:Name``.
    """
    entries = [e.strip() for e in arg.split(",")]
    parsed: list[tuple[str, str]] = []
    for e in entries:
        path, sep, name = e.partition(":")
        if not sep or not path or not name:
            raise ValueError(f"main contract {e!r} is not path:Name")
        parsed.append((path, name))
    return parsed


def verification_target(
    project_root: pathlib.Path, relative_path: str, contract_name: str, run_mode: RunMode
) -> tuple[str, str]:
    """The contract the run analyses, as ``(relative path, contract name)``.

    The Prover instantiates no parametric methods against a library, so verifying one
    directly comes back vacuous with no error. A run that writes its own specs therefore
    swaps in a generated harness here, ahead of SourceFields: every later phase (component
    analysis, CVL authoring, the conf's verify target) has to agree on one contract name,
    and AutoSetup keys its results by that name too.

    A run that writes no specs keeps the requested target. An external mode measures the
    project's existing specs, which name the contract the user asked for: a harness would
    give the mode a different main contract, and a failed harness build would stop a run
    that needs none. A property-generation run describes the contract the user named.
    """
    if run_mode in NON_FORMALIZING_MODES:
        return relative_path, contract_name
    return swap_library_main_contract_paths(project_root, relative_path, contract_name)


@asynccontextmanager
async def cli_pipeline[P: enum.Enum, H, App: BaseApplication, Main, U: FeatureUnit](
    args: PipelineArgs,
    thread_id: str,
    summary: RunSummary,
    task_handler: HandlerFactory[P, H],
    design_doc_phase: P,
    ecosystem: Ecosystem[App, Main, U],
    report_dir: pathlib.Path,
    report_backend: ReportBackend,
    at_exit: AtExit | None = None,
    run_mode: RunMode = RunMode.COMPREHENSIVE,
    **metadata
) -> AsyncIterator[tuple[StagedPipeline, Continuation[P, H, App, Main, U]]]:
    """Set up the run's services and yield the staged pipeline with its continuation.

    ``report_dir`` is where the run's ``report.json`` goes, relative to the project root. If the
    run ends on an exception without writing one, a report saying why is written there instead
    (:func:`~composer.pipeline.run_failure.reporting_run_failure`). That covers the caller's body
    too, which is why a caller has to enter this inside the coroutine that catches the run's
    failure, not around it.
    """
    project_root = pathlib.Path(args.project_root).resolve()
    requested = parse_main_contracts(args.main_contract)
    # The run's mains as one label each for their names and their paths, joined with commas: the
    # failure report, the cache keys and the run-data record name the run by them. A run of one
    # main gives its own name and path.
    names_label = ",".join(name for _, name in requested)

    def reporting_failure_of(contract_name: str) -> AbstractContextManager[None]:
        return reporting_run_failure(
            under_project(project_root, report_dir), contract_name=contract_name,
            backend=report_backend, run_mode=run_mode.value,
        )

    with reporting_failure_of(names_label):
        # Resolve the budget, the property set and the property generator up front so a malformed
        # or uninstalled one fails before any services spin up.
        budget = resolve_budget(args.budget, args.budget_total)
        predefined = (
            PropertySet.load(pathlib.Path(args.predefined_properties))
            if args.predefined_properties is not None else None
        )
        property_generator = resolve_property_generator(args.property_generator)

        if len(requested) > 1 and run_mode not in NON_FORMALIZING_MODES:
            raise ValueError(
                f"several main contracts are supported only in the "
                f"{', '.join(sorted(m.value for m in NON_FORMALIZING_MODES))} modes, "
                f"not in {run_mode.value}"
            )
        mains: list[MainTarget] = []
        for main_contract_path, name in requested:
            # A relative path is resolved against the *project root*, not the process's working
            # directory. Both readings agree whenever the old one worked — running from inside the
            # project makes them the same directory — and they diverge only where it used to fail
            # outright, which is running the CLI from anywhere else. That is the normal case for a
            # checkout you are not sitting in.
            full_contract_path = (project_root / main_contract_path).resolve()
            if not full_contract_path.is_relative_to(project_root):
                raise ValueError(f"Invalid path: {full_contract_path} doesn't appear in project root {project_root}")
            target_path, target_name = verification_target(
                project_root, str(full_contract_path.relative_to(project_root)), name, run_mode
            )
            mains.append(MainTarget(SourceIdentifier(target_name), target_path))
        paths_label = ",".join(m.relative_path for m in mains)
        names_label = ",".join(m.identifier for m in mains)

    # A library run has swapped in its harness by now, and every report of the run names that.
    with reporting_failure_of(names_label):
        # Set up services.
        #
        # Reached through the module rather than a ``from … import get_provider_for``, and that is
        # load-bearing rather than style: both the fake-LLM tape and the tape *recorder* install
        # themselves by replacing ``composer.llm.registry.get_provider_for``, and a name bound here at
        # import time keeps pointing at the original. The replay symptom is a real (paid) model in a
        # test that believes it is taped; the recording symptom is "no LLM responses captured".
        tiered = llm_registry.get_provider_for(tiered=args)
        reject_unpriced_budget(budget, {
            args.heavy_model: tiered.heavy.price_provider,
            args.lite_model: tiered.lite.price_provider,
        })

        semaphore = asyncio.Semaphore(args.max_concurrent)
        cpu_semaphore = asyncio.Semaphore(args.max_cpu_tasks)

        model = get_model()
        text_log, events_log = setup_autoprove_logging(project_root, thread_id)
        print(f"autoprove logs: {text_log}\n           events: {events_log}", file=sys.stderr)
        print(f"Selected run id: {summary.run_id}")
        install_run_summary(summary)
        # Run-wide retry floor: transient provider failures (as classified by the
        # provider itself) resume any graph in the run from its last checkpoint
        # instead of killing the whole pipeline. Installed once here — contextvar
        # inheritance carries it into every task the run spawns.
        install_retry_policy(DefaultRetryPolicy(tiered.provider_service.should_retry))

        disc_cache_ns: tuple[str, ...] | None = (
            user_ns(args.cache_ns, "discovery",
                     discovery_cache_key(str(project_root), paths_label, names_label))
            if args.cache_ns is not None else None
        )

        init_source = SourceFields(
            mains=tuple(mains),
            forbidden_read=ecosystem.language.default_forbidden_read,
            project_root=str(project_root)
        )

        async with (
            standard_connections(provider=tiered.provider_service, embedder=DefaultEmbedder(model)) as conns,
            async_tool_context(),
            thread_logger(conns.store, {
                "root_thread_id": thread_id,
                "discovery_cache_root": list(disc_cache_ns) if disc_cache_ns is not None else None,
                "memory_ns": args.memory_ns if args.memory_ns is not None else thread_id,
                **metadata
            }, default_logging_ns(uid=None), run_id=summary.run_id) as data_logger
        ):
            try:
                memory_ns = args.memory_ns
                if memory_ns:
                    memory_ns = get_uid() + "/" + memory_ns

                models = ModelProvider(
                    heavy_model=tiered.heavy,
                    lite_model=tiered.lite,
                    checkpointer=conns.checkpointer,
                )

                if args.system_doc is None:
                    disc_ctx = WorkflowContext.create(
                        conns.memory,
                        thread_id=thread_id,
                        store=conns.store,
                        recursion_limit=args.recursion_limit,
                        memory_namespace=memory_ns,
                        cache_namespace=disc_cache_ns
                    )
                    system_doc = await run_task(
                        factory=task_handler,
                        info=TaskInfo(
                            label="Design Doc Discovery",
                            phase=design_doc_phase,
                            task_id=DESIGN_DOC_DISCOVERY_TASK_ID
                        ),
                        semaphore=semaphore,
                        fn=lambda: \
                            resolve_design_doc(
                                source=init_source,
                                disc_ctx=disc_ctx,
                                models=models,
                                uploader=conns.uploader
                            )
                    )
                else:
                    system_doc = pathlib.Path(args.system_doc)

                # ``system_doc`` is None only when discovery found nothing: run source-only.
                if system_doc is not None:
                    system_doc_content = await conns.uploader.get_document(system_doc)
                    if system_doc_content is None:
                        raise ValueError(f"Fatal error, failed to upload system doc: {system_doc}")
                else:
                    system_doc_content = None

                root_key = root_cache_key(
                    project_root=str(project_root),
                    contract_name=names_label,
                    relative_path=paths_label,
                    system_doc_path=system_doc,
                    tool_version=autoprover_version(),
                )
                cache_root = user_ns(args.cache_ns, root_key) if args.cache_ns is not None else None

                threat_model = (
                    await conns.uploader.get_document(pathlib.Path(threat_path))
                    if (threat_path := args.threat_model) is not None else None
                )
                # Gathered rather than awaited one at a time: a swept directory of PDFs is
                # one upload round trip each. ``gather`` preserves order, which the prompt
                # and the bug-analysis cache key both depend on.
                context_paths = resolve_document_paths(args.extra_context)
                loaded = await asyncio.gather(*(conns.uploader.get_document(p) for p in context_paths))
                extra_context: list[Document] = []
                for path, doc in zip(context_paths, loaded):
                    if doc is None:
                        raise ValueError(f"Fatal error, failed to read extra context: {path}")
                    extra_context.append(doc)
                if budget is not None:
                    await data_logger("budget", {
                        "total": budget.total, "caps": dict(budget.caps),
                    })

                full_source = SourceCode(
                    content=system_doc_content,
                    mains=init_source.mains,
                    forbidden_read=init_source.forbidden_read,
                    project_root=init_source.project_root,
                )

                async def cont[FormT: BackendResult, A: ArtifactIdentifier, Pre](
                    env: ServiceHost,
                    backend: PipelineBackend[P, FormT, H, A, U, Main, App, Pre],
                ) -> CorePipelineResult[FormT]:
                    await data_logger(CACHE_ROOT_RECORD, AutoProveCacheTags(
                        cache_root=list(cache_root) if cache_root is not None else None,
                        contract_name=names_label,
                        memory_ns=memory_ns,
                        plugins=applicable_plugin_manifest(ecosystem.unit_type),
                        threat_model_digest=threat_model.to_digest() if threat_model is not None else None,
                        extra_context_digests=[d.to_digest() for d in extra_context],
                        interactive=args.interactive,
                        max_bug_rounds=args.max_bug_rounds,
                        run_mode=run_mode.value,
                        property_generator=property_generator,
                    ).model_dump())
                    full_ctx = WorkflowContext.create(
                        services=conns.memory,
                        thread_id=thread_id,
                        cache_namespace=cache_root,
                        memory_namespace=memory_ns,
                        recursion_limit=args.recursion_limit,
                        store=conns.store
                    )
                    run = PipelineRun(
                        ctx=full_ctx,
                        source=full_source,
                        env=env,
                        run_mode=run_mode,
                        property_generator=property_generator,
                        _agent_semaphore=semaphore,
                        _cpu_semaphore=cpu_semaphore,
                        _handler_factory=task_handler
                    )
                    return await run_pipeline(
                        backend=backend,
                        run=run,
                        interactive=args.interactive,
                        max_bug_rounds=args.max_bug_rounds,
                        threat_model=threat_model,
                        extra_context=extra_context,
                        budget=budget,
                        time_budget_s=args.time_budget,
                        ecosystem=ecosystem,
                        predefined=predefined,
                        stop_after_properties=args.stop_after_properties,
                    )

                yield (StagedPipeline(
                    conns=conns, llm_models=models, logger=data_logger,
                    embed_model=model,
                    root_key=root_key,
                    source=SourceCode(
                        content=system_doc_content,
                        mains=init_source.mains,
                        forbidden_read=init_source.forbidden_read,
                        project_root=init_source.project_root,
                    )
                ), cont)
            finally:
                if at_exit is not None:
                    try:
                        await at_exit(init_source, data_logger)
                    except Exception:
                        pass
