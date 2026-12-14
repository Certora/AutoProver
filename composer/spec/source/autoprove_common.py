"""Entry point for the auto-prove multi-agent pipeline TUI."""

import argparse
import hashlib
import logging
import pathlib
import uuid
from contextlib import asynccontextmanager
from typing import cast, AsyncIterator, Protocol, Callable, Awaitable

from composer.diagnostics.timing import RunSummary
from composer.input.types import DEFAULT_RECURSION_LIMIT, ExtendedModelOptions, PropertySetOptions, RAGDBOptions
from composer.input.parsing import add_extra_context_args, add_protocol_args
from composer.rag.db import rag_context
from composer.pipeline.core import CorePipelineResult

from composer.spec.context import (
    SourceFields
)
from composer.pipeline.cli import cli_pipeline, user_ns
from composer.pipeline.run_mode import RunMode, resolve_run_mode
from composer.pipeline.ptypes import DEFAULT_MAX_CPU_TASKS
from composer.pipeline.ecosystem import EVM
from composer.spec.prop_inference import DEFAULT_MAX_BUG_ROUNDS
from composer.spec.source.pipeline import ProverBackend, GeneratedCVL
from composer.spec.source.cex_capture import CexAnalysisStore
from composer.prover.core import make_prover_options
from composer.spec.source.source_env import build_source_env
from composer.spec.source.author import SourceEditing
from composer.spec.source.live_explorer import setup_live_edits
from composer.spec.source.munge.edit_store import EditStore
from composer.spec.source.munge.edit_oracle import mk_oracle
from composer.spec.source.artifacts import ProverArtifactStore
from composer.spec.gen_types import AP_REPORT_DIR
from composer.spec.agent_index import AgentIndex, AgentIndexConfig, agent_index_config_from_env
from composer.core.user import get_uid
from composer.spec.cvl_research import DEFAULT_CVL_AGENT_INDEX_NS
from composer.ui.autoprove_app import AutoProvePhase
from composer.io.thread_logging import RunDataLogger

from composer.io.multi_job import HandlerFactory

_logger = logging.getLogger(__name__)


def _single_main(source: SourceFields) -> str | None:
    """The run's main contract, or ``None`` in a run of several."""
    return source.contract_name if len(source.mains) == 1 else None

# ---------------------------------------------------------------------------
# Args
# ---------------------------------------------------------------------------

class AutoProveArgs(ExtendedModelOptions, RAGDBOptions, PropertySetOptions, Protocol):
    project_root: str
    main_contract: str
    system_doc: str | None
    max_concurrent: int
    max_cpu_tasks: int
    cache_ns: str | None
    memory_ns: str | None
    cloud: bool
    interactive: bool
    threat_model: str
    extra_context: list[str] | None
    recursion_limit: int
    max_bug_rounds: int
    budget: str | None
    budget_total: float | None
    time_budget: float | None
    run_mode: str | None


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

type Executor = Callable[[HandlerFactory[AutoProvePhase, None]], Awaitable[CorePipelineResult[GeneratedCVL]]]

@asynccontextmanager
async def _entry_point(summary: RunSummary) -> AsyncIterator[Executor]:
    parser = argparse.ArgumentParser(
        description="Auto-prove multi-agent pipeline TUI"
    )
    add_protocol_args(parser, RAGDBOptions)
    add_protocol_args(parser, ExtendedModelOptions)
    parser.add_argument("--recursion-limit", type=int, default=DEFAULT_RECURSION_LIMIT, help=f"The number of iterations of the graph to allow (default: {DEFAULT_RECURSION_LIMIT})")
    parser.add_argument("project_root", help="Root directory of the Solidity project")
    parser.add_argument(
        "main_contract",
        help="Main contract as path:ContractName. A property_generation or evaluate run may name "
             "several, separated by commas, when its property source supports them.",
    )
    parser.add_argument("system_doc", nargs="?", default=None, help="Path to the design document (text or PDF). Optional — auto-discovered from the project when omitted.")
    parser.add_argument("--max-concurrent", type=int, default=4, help="Max concurrent agents (default: 4)")
    parser.add_argument("--max-cpu-tasks", type=int, default=DEFAULT_MAX_CPU_TASKS, help=f"Max concurrent CPU-bound tasks — toolchain builds and the like (default: {DEFAULT_MAX_CPU_TASKS})")
    parser.add_argument("--cache-ns", default=None, help="Cache namespace (enables cross-run caching)")
    parser.add_argument("--memory-ns", default=None, help="Memory namespace (default: thread id)")
    parser.add_argument("--cloud", action="store_true", help="Run prover jobs in the cloud")
    parser.add_argument("--interactive", action="store_true", help="Interactively refine the security properties after extraction")
    parser.add_argument("--threat-model", type=str, default=None, help="Path to a 'threat' model (text or pdf) with which to seed the property extraction process")
    add_extra_context_args(parser)
    add_protocol_args(parser, PropertySetOptions)
    parser.add_argument("--max-bug-rounds", type=int, default=DEFAULT_MAX_BUG_ROUNDS, help=f"Maximum number of property-inference rounds run per component; a round runs only if the previous one found a new property (default: {DEFAULT_MAX_BUG_ROUNDS})")
    # One budget, two spellings: the file shapes spend across phases, the scalar
    # sets the pool alone. argparse reports taking both, and renders the choice in
    # --help; resolve_budget re-checks it for callers that skip the parser.
    budget_group = parser.add_mutually_exclusive_group()
    budget_group.add_argument("--budget", default=None, help="Path to a run-budget file (JSON or YAML): {total: USD, caps: {phase: USD, ...}}. Omit to run unbudgeted.")
    budget_group.add_argument("--budget-total", default=None, type=float, help="The run pool in USD as a bare number — the budget file's `total` with no per-phase caps. Omit both budget flags to run unbudgeted.")
    parser.add_argument("--time-budget", default=None, type=float, help="Total wall time to run the entire execution. Omit to run without in process limit")
    parser.add_argument(
        "--run-mode", choices=[m.value for m in RunMode], default=None,
        help="How much of the inferred property set to pursue. 'comprehensive' (the default) "
             "formalizes every property of every component. 'prioritized' ranks them all, then "
             "spends the run on the highest-contribution property and the properties it rests "
             "on. 'evaluate' infers the properties, formalizes none, and hands them to an "
             "installed mode implementation that measures the project's own specs against them. "
             "'property_generation' infers the properties and stops once property_set.json is "
             "written. Also settable as AUTOPROVER_RUN_MODE; this flag wins.",
    )

    args = cast(AutoProveArgs, parser.parse_args())
    async with autoprove_executor(args, summary) as runner:
        yield runner


@asynccontextmanager
async def autoprove_executor(args: AutoProveArgs, summary: RunSummary) -> AsyncIterator[Executor]:
    """Set up services from already-parsed args and yield the pipeline runner.

    ``_entry_point`` parses argv into ``AutoProveArgs`` then delegates here; tests
    construct ``AutoProveArgs`` directly.
    """

    thread_id = f"autoprove_{uuid.uuid4().hex[:12]}"
    run_mode = resolve_run_mode(args.run_mode)

    async def exit_logger(
        run: SourceFields,
        logger: RunDataLogger
    ):
        try:
            await logger("token_usage", summary.token_usage_summary())
            await logger("prover_usage", summary.prover_usage_summary())
        except Exception:
            _logger.exception("failed to log usage to run data")
        # Dump the run manifest to disk — always, success or crash. Guarded so a dump
        # failure can't mask the pipeline's own outcome. project_root/contract_name
        # come straight from args (not ProverSourceCode, which may not exist yet if
        # discovery crashed).
        try:
            ProverArtifactStore(run.project_root, _single_main(run)).write_job_info(
                summary, user_id=get_uid(), run_mode=run_mode.value
            )
        except Exception:
            _logger.exception("failed to dump job info")
    design_phase : AutoProvePhase = cast(AutoProvePhase, AutoProvePhase.DISCOVER_DESIGN_DOC)

    async def callback(
        handler: HandlerFactory[AutoProvePhase, None]
    ) -> CorePipelineResult[GeneratedCVL]:
        async with (
            cli_pipeline(
                args=args, design_doc_phase=design_phase,
                summary=summary,
                thread_id=thread_id,
                task_handler=handler,
                ecosystem=EVM,
                report_dir=AP_REPORT_DIR,
                report_backend="prover",
                at_exit=exit_logger,
                run_mode=run_mode,
                workflow="autoprove"
            ) as (staged, cont),
            rag_context(args.rag_db, staged.embed_model) as rag_db

        ):
            source_data_ns = user_ns("source_agent", "cache", staged.root_key)

            source_env = build_source_env(
                models=staged.llm_models,
                db=rag_db,
                forbidden_read=staged.source.forbidden_read,
                root=staged.source.project_root,
                store=staged.conns.indexed_store,
                source_question_ns=source_data_ns,
                recursion_limit=args.recursion_limit,
                cvl_index_config=agent_index_config_from_env(DEFAULT_CVL_AGENT_INDEX_NS),
                ecosystem=EVM,
            )
            # Source-editing kit: the edit snapshot store, the live (vfs-aware)
            # tool suite with its versioned explorer, and the migration oracle
            # that caveats cached explorer findings with the files edited since
            # they were recorded. The base index shares the frozen explorer's
            # namespace, so pre-edit (V0) findings stay visible to the live
            # explorer.
            edit_store = EditStore(
                staged.conns.store, user_ns("edit_snapshots", staged.root_key)
            )
            editing = SourceEditing(
                live=setup_live_edits(
                    builder=staged.llm_models.builder_lite(),
                    sc=staged.source,
                    base_store=AgentIndex(
                        store=staged.conns.indexed_store,
                        config=AgentIndexConfig(base_layer=source_data_ns),
                    ),
                    store=staged.conns.indexed_store,
                    source_key=staged.root_key,
                    oracle=mk_oracle(edit_store, staged.source),
                    recursion_limit=args.recursion_limit,
                    ecosystem=EVM,
                ),
                store=edit_store,
            )
            backend = ProverBackend(
                ProverArtifactStore(staged.source.project_root, _single_main(staged.source)),
                make_prover_options(cloud=args.cloud, app=EVM.name),
                editing,
                CexAnalysisStore(store=staged.conns.store, namespace=("cex_analyses", thread_id)),
            )
            return await cont(source_env, backend)

    yield callback
