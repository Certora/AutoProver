"""CLI entry-point wiring for the CVLR rule author (Solana, via the Certora Solana Prover).

The same shape as ``composer/foundry/entry.py``. What a Solana run adds:

* **The package is resolved before the run starts** (:func:`select_package`). The artifact store has
  to be pointed at the crate the harness lands in, and a workspace that needs a package named is a
  usage error here instead of a preflight failure.
* **Confinement defaults to on.** A cargo build runs the project's own ``build.rs`` and proc-macros,
  so only an explicit ``COMPOSER_SANDBOX_PROVIDER=none`` opts out, and an unconfined run says so on
  stderr.
* **The Prover is cloud-only**, so there is no ``--local``.
"""

import argparse
import copy
import logging
import os
import pathlib
import re
import sys
import uuid
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass
from functools import partial
from typing import AsyncIterator, Awaitable, Callable, Protocol, cast

from composer.cargo.sbf import SbfSubcommandMissing, sbf_subcommand_version
from composer.core.user import get_uid
from composer.diagnostics.timing import RunSummary
from composer.input.parsing import add_extra_context_args, add_protocol_args
from composer.input.types import DEFAULT_RECURSION_LIMIT, ExtendedModelOptions, PropertySetOptions
from composer.io.multi_job import HandlerFactory
from composer.io.thread_logging import RunDataLogger
from composer.pipeline.cli import AtExit, cli_pipeline, user_ns
from composer.pipeline.ecosystem import SOLANA
from composer.pipeline.ptypes import DEFAULT_MAX_CPU_TASKS, CorePipelineResult, Curtailed, Delivered
from composer.pipeline.refusal import RunRefusal
from composer.pipeline.run_failure import reporting_run_failure
from composer.pipeline.run_mode import (
    NON_FORMALIZING_MODES, RunMode, add_run_mode_arg, resolve_run_mode,
)
from composer.prover.core import make_prover_options
from composer.sandbox.config import SandboxConfig
from composer.sandbox.recipes import prepare_sandbox_cargo_home
from composer.spec.context import SourceFields
from composer.spec.cvlr.conf import HOST_RUST_TOOLCHAIN
from composer.spec.cvlr.harness import CvlrArtifactStore, GeneratedHarness
from composer.spec.gen_types import CVLR_REPORT_DIR, under_project
from composer.spec.cvlr.editor import EditingServices
from composer.spec.cvlr.pipeline import CvlrBackend, CvlrPhase, run_work_directory
from composer.spec.cvlr.preflight import SelectedPackage, select_package
from composer.spec.cvlr.reference import generations
from composer.spec.prop_inference import DEFAULT_MAX_BUG_ROUNDS
from composer.spec.service_host import PureServiceHost
from composer.spec.source.cex_capture import CexAnalysisStore
from composer.spec.source.source_env import build_basic_source_tools, build_source_tools
from composer.kb.kb_context import CVLR_SOLANA_BUNDLE
from composer.kb.knowledge_base import kb_tools
from composer.spec.agent_index import AgentIndex, AgentIndexConfig, agent_index_config_from_env
from composer.spec.source.munge.edit_store import EditStore
from composer.spec.cvlr_research import (
    corpus_tools,
    cvlr_research_tools,
    research_cache_ns,
)

_log = logging.getLogger(__name__)

#: The run modes this backend implements.
CVLR_RUN_MODES = (RunMode.COMPREHENSIVE, RunMode.PRIORITIZED, RunMode.PROPERTY_GENERATION)

#: The result a frontend renders.
type CvlrPipelineResult = CorePipelineResult[GeneratedHarness]

type CvlrRunner = Callable[
    [HandlerFactory[CvlrPhase, None]], Awaitable[CvlrPipelineResult]
]


@dataclass(frozen=True)
class PublishedHarness:
    """A harness the run left in the project."""

    path: pathlib.Path
    prover_link: str | None


def published_harnesses(result: CvlrPipelineResult) -> list[PublishedHarness]:
    """Every harness on disk: each delivered one, and each partial a budget cut short."""
    published: list[PublishedHarness] = []
    for outcome in result.outcomes:
        match outcome.result:
            case (Delivered() as delivered) | Curtailed(partial=Delivered() as delivered):
                published.append(
                    PublishedHarness(delivered.deliverable, delivered.result.final_link)
                )
            case _:
                pass
    return published


# ---------------------------------------------------------------------------
# Args
# ---------------------------------------------------------------------------


class CvlrArgs(ExtendedModelOptions, PropertySetOptions, Protocol):
    project_root: str
    main_contract: str
    system_doc: str | None
    package: str | None
    withhold_crate: list[str]
    max_concurrent: int
    max_cpu_tasks: int
    cache_ns: str | None
    memory_ns: str | None
    interactive: bool
    max_bug_rounds: int
    recursion_limit: int
    budget: str | None
    budget_total: float | None
    time_budget: float | None
    extra_context: list[str] | None
    threat_model: str | None
    run_mode: str | None


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="CVLR rule author for the Certora Solana Prover",
    )
    add_protocol_args(parser, ExtendedModelOptions)
    add_protocol_args(parser, PropertySetOptions)
    parser.add_argument(
        "--recursion-limit", type=int, default=DEFAULT_RECURSION_LIMIT,
        help=f"Max graph iterations (default: {DEFAULT_RECURSION_LIMIT})",
    )
    parser.add_argument("project_root", help="Cargo workspace root (contains the root Cargo.toml).")
    parser.add_argument(
        "main_contract",
        metavar="main_program",
        help="Main program as path:identifier, e.g. programs/vault/src/lib.rs:vault. The "
             "identifier is the program the analysis must name; the path decides which crate the "
             "harness is written into unless --package overrides it.",
    )
    parser.add_argument(
        "system_doc", nargs="?", default=None,
        help="Path to the design document (text or PDF). Optional — auto-discovered from the "
             "project when omitted.",
    )
    parser.add_argument(
        "--package", default=None,
        help="Cargo package to verify. Defaults to the crate that owns the main program's source "
             "file; name it when that is not the crate to build.",
    )
    parser.add_argument(
        "--withhold-crate", action="append", default=[], metavar="CRATE",
        help="Keep the CVLR crate that models an on-chain program out of this project. For one case "
             "only: the target is that program, so the crate would hand the author a model of the "
             "instructions it is meant to specify (verifying the stake program with "
             "cvlr-solana-stake in scope, say). Repeatable. Any other crate is refused.",
    )
    parser.add_argument("--max-concurrent", type=int, default=4, help="Max concurrent agents (default: 4)")
    parser.add_argument(
        "--max-cpu-tasks", type=int, default=DEFAULT_MAX_CPU_TASKS,
        help=f"Max concurrent CPU-bound tasks — cargo builds and the like (default: "
             f"{DEFAULT_MAX_CPU_TASKS}). Cargo builds are additionally serialized behind one "
             f"permit, since every unit shares one target directory.",
    )
    parser.add_argument("--cache-ns", default=None, help="Cache namespace (enables cross-run caching)")
    parser.add_argument("--memory-ns", default=None, help="Memory namespace (default: thread id)")
    parser.add_argument("--interactive", action="store_true", help="Interactively refine extracted properties")
    parser.add_argument(
        "--threat-model", type=str, default=None,
        help="Path to a threat model (text or PDF) to seed property extraction with.",
    )
    parser.add_argument("--max-bug-rounds", type=int, default=DEFAULT_MAX_BUG_ROUNDS, help=f"Max property-inference rounds per component; a round runs only if the previous one found a new property (default: {DEFAULT_MAX_BUG_ROUNDS})")
    # One budget, two spellings — the file shapes spend across phases, the scalar sets the pool
    # alone. Mutually exclusive here so argparse renders the choice in --help.
    budget_group = parser.add_mutually_exclusive_group()
    budget_group.add_argument("--budget", default=None, help="Path to a run-budget file (JSON or YAML): {total: USD, caps: {phase: USD, ...}}. Omit to run unbudgeted.")
    budget_group.add_argument("--budget-total", default=None, type=float, help="The run pool in USD as a bare number — the budget file's `total` with no per-phase caps. Omit both budget flags to run unbudgeted.")
    parser.add_argument("--time-budget", default=None, type=float, help="Total wall time to run the entire execution. Omit to run without in process limit")
    add_run_mode_arg(parser, CVLR_RUN_MODES)
    add_extra_context_args(parser)
    return parser


# ---------------------------------------------------------------------------
# The main program
# ---------------------------------------------------------------------------


#: What a Solana program can be named. Spelled out because of the specific mistake it catches: a
#: *cargo package* name passed where a program identifier belongs. Cargo permits hyphens and Rust
#: does not, so ``spl-stake-pool`` is a perfectly good package and an impossible program.
_RUST_IDENTIFIER = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\Z")


def parse_main_program(main_contract: str) -> tuple[str, str]:
    """Split ``path:identifier``, refusing an identifier no Solana program could have.

    The analysis is told to declare a program by exactly this name, and its validation rejects a
    model that does not. An impossible name would therefore not fail as a bad argument: the
    analysis would resubmit a correct model against it until the budget ran out.
    """
    path, colon, identifier = main_contract.partition(":")
    if not colon or not path:
        raise RunRefusal(
            f"{main_contract!r} is not a main program: expected <path>:<identifier>, e.g. "
            f"programs/vault/src/lib.rs:vault"
        )
    if _RUST_IDENTIFIER.match(identifier):
        return path, identifier
    corrected = identifier.replace("-", "_")
    hint = (
        f" Did you mean {path}:{corrected}? That is the crate name, which is what the program is "
        f"called in Rust."
        if _RUST_IDENTIFIER.match(corrected)
        else ""
    )
    raise RunRefusal(
        f"{identifier!r} cannot name a Solana program: it is not a Rust identifier, and the "
        f"analysis is required to declare a program by exactly this name.{hint}"
    )


# ---------------------------------------------------------------------------
# Confinement
# ---------------------------------------------------------------------------


def build_confinement() -> SandboxConfig:
    """The command sandbox a cargo build runs under.

    The provider is ``launcher`` unless a developer sets ``COMPOSER_SANDBOX_PROVIDER``, and an
    unavailable launcher is an error rather than a silent degrade.
    :meth:`SandboxConfig.from_env` defaults to ``none``, which is wrong for the one seam that
    compiles somebody else's ``build.rs``.
    """
    return SandboxConfig(
        # ``or``, not a ``get`` default: an exported-but-empty variable has to read as unset.
        provider=os.environ.get("COMPOSER_SANDBOX_PROVIDER") or "launcher",
    )


_UNCONFINED = (
    "cvlr: builds are UNCONFINED (COMPOSER_SANDBOX_PROVIDER=none) — this project's build.rs and "
    "proc-macros run with your full environment, and results from this run are development "
    "results, not production ones"
)


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


def _usage_exit_logger(
    summary: RunSummary, selected: SelectedPackage, run_mode: RunMode
) -> AtExit:
    """Persist the run's LLM and Prover usage, and write ``job_info.json`` beside the report whether
    or not the pipeline got as far as writing one. Each step is guarded so a teardown failure cannot
    mask the run's own outcome."""
    async def exit_logger(run: SourceFields, logger: RunDataLogger) -> None:
        try:
            await logger("token_usage", summary.token_usage_summary())
            await logger("prover_usage", summary.prover_usage_summary())
        except Exception:
            _log.exception("failed to log cvlr usage to run data")
        try:
            CvlrArtifactStore(run.project_root, selected.package_dir).write_job_info(
                summary, user_id=get_uid(), run_mode=run_mode.value
            )
        except Exception:
            _log.exception("failed to dump cvlr job info")
    return exit_logger


def _run_mode(args: CvlrArgs) -> RunMode:
    try:
        return resolve_run_mode(args.run_mode, CVLR_RUN_MODES)
    except ValueError as exc:
        raise RunRefusal(str(exc)) from exc


def _require_main_source(project_root: pathlib.Path, main_source: str) -> pathlib.Path:
    """The main program's file. The path is relative to the project, unlike an EVM run's, which is
    relative to the working directory, so one spelled the other way is the likely mistake."""
    path = (project_root / main_source).resolve()
    if not path.is_relative_to(project_root) or not path.is_file():
        raise RunRefusal(
            f"{main_source} is not a file in {project_root}. Give the main program's path relative "
            "to the workspace root, e.g. programs/vault/src/lib.rs:vault."
        )
    return path


def _require_workspace_root(project_root: pathlib.Path, selected: SelectedPackage) -> None:
    """The scaffold is written at the workspace root and the harness below the project root."""
    if (root := selected.workspace_root.resolve()) != project_root:
        raise RunRefusal(
            f"{project_root} is inside the cargo workspace at {root}. Run on the workspace root, "
            "with the main program's path relative to it."
        )


@asynccontextmanager
async def _entry_point(summary: RunSummary) -> AsyncIterator[CvlrRunner]:
    args = cast(CvlrArgs, build_parser().parse_args())
    async with cvlr_executor(args, summary) as runner:
        yield runner


@asynccontextmanager
async def cvlr_executor(args: CvlrArgs, summary: RunSummary) -> AsyncIterator[CvlrRunner]:
    """Set up from already-parsed args and yield the pipeline runner.

    Split from :func:`_entry_point` so that a caller holding a ``CvlrArgs`` (a test, or an embedder)
    does not have to go through ``sys.argv``.

    Whatever ends the run before it writes its report — preflight refusing the project included —
    leaves a report saying so in its place. Setup is covered here; the run itself is covered by
    :func:`~composer.pipeline.cli.cli_pipeline`, inside the awaited runner, because a TUI catches
    the run's exception in its worker and it never reaches this context manager's caller.
    """
    project_root = pathlib.Path(args.project_root).resolve()
    if not project_root.is_dir():
        # No report: there is no project to leave one in.
        raise RunRefusal(f"there is no directory {project_root}")
    reporting = partial(
        reporting_run_failure,
        under_project(project_root, CVLR_REPORT_DIR),
        backend="prover",
    )
    # A mode this backend does not have is reported as the default one.
    with reporting(contract_name=args.main_contract, run_mode=RunMode.COMPREHENSIVE.value):
        run_mode = _run_mode(args)
    with reporting(contract_name=args.main_contract, run_mode=run_mode.value):
        main_source, identifier = parse_main_program(args.main_contract)
    async with AsyncExitStack() as stack:
        with reporting(contract_name=identifier, run_mode=run_mode.value):
            runner = await stack.enter_async_context(_executor(
                args, summary, project_root=project_root, main_source=main_source,
                identifier=identifier, run_mode=run_mode,
            ))
        yield runner


@asynccontextmanager
async def _executor(
    args: CvlrArgs,
    summary: RunSummary,
    *,
    project_root: pathlib.Path,
    main_source: str,
    identifier: str,
    run_mode: RunMode,
) -> AsyncIterator[CvlrRunner]:
    thread_id = f"cvlr_{uuid.uuid4().hex[:12]}"

    # Before any service starts: a workspace cargo cannot read, a package that is not a member, and
    # a multi-program workspace with nothing naming the one to verify are all usage errors.
    main_path = _require_main_source(project_root, main_source)
    sandbox = build_confinement()
    selected = await select_package(
        project_root,
        args.package,
        candidates=generations(SOLANA.name),
        main_source=main_path,
        cargo_home=prepare_sandbox_cargo_home() if sandbox.enabled else None,
    )
    _require_workspace_root(project_root, selected)
    try:
        reference = selected.reference.withholding(*args.withhold_crate)
    except ValueError as exc:
        raise RunRefusal(str(exc)) from exc
    # A run that formalizes nothing builds nothing.
    builds = run_mode not in NON_FORMALIZING_MODES
    # The build subcommand is the one prerequisite nothing else touches until the first submission.
    build_tool: str | None = None
    if builds:
        try:
            build_tool = await sbf_subcommand_version(HOST_RUST_TOOLCHAIN)
        except SbfSubcommandMissing as exc:
            raise RunRefusal(str(exc)) from exc
    if builds and not sandbox.enabled:
        print(_UNCONFINED, file=sys.stderr)

    # ``cli_pipeline`` resolves a relative path against the process's working directory, and the path
    # here is relative to the project, as the package selection above reads it.
    located = copy.copy(args)
    located.main_contract = f"{main_path}:{identifier}"

    async def runner(fact: HandlerFactory[CvlrPhase, None]) -> CvlrPipelineResult:
        async with run_work_directory() as work_dir, cli_pipeline(
            args=located,
            thread_id=thread_id,
            summary=summary,
            task_handler=fact,
            design_doc_phase=CvlrPhase.DISCOVER_DESIGN_DOC,
            ecosystem=SOLANA,
            report_dir=CVLR_REPORT_DIR,
            report_backend="prover",
            at_exit=_usage_exit_logger(summary, selected, run_mode),
            run_mode=run_mode,
            workflow="cvlr",
            package=selected.name,
            confined=sandbox.enabled,
        ) as (staged, cont):
            # Here rather than in the setup above: the run's log file opens with the pipeline.
            if build_tool is not None:
                _log.info("cvlr: building with %s", build_tool)
            if builds and not sandbox.enabled:
                _log.warning(_UNCONFINED)
            if identifier != (crate := selected.name.replace("-", "_")):
                # Legal: the identifier only has to be a name the analysis can carry.
                _log.warning(
                    "cvlr: the main program is named %r while the crate is %r — proceeding, but "
                    "the analysis will be told to declare %r",
                    identifier, crate, identifier,
                )
            # The project as shipped. A unit's own agents read through its overlay instead
            # (:mod:`composer.spec.cvlr.editor`), so that they and the Prover see the same text.
            surface = staged.source.forbidden_read
            basic = build_basic_source_tools(staged.source.project_root, forbidden_read=surface)
            source_cache_ns = user_ns("source_agent", "cache", staged.root_key)
            full = build_source_tools(
                basic,
                staged.llm_models,
                staged.conns.indexed_store,
                source_cache_ns,
                recursion_limit=args.recursion_limit,
                ecosystem=SOLANA,
            )
            # The search tools go to the researcher and not to the author: which corpus wins where the
            # two disagree is decided once, inside that agent. The recipes are not corpus search and
            # stay with the author.
            searches = corpus_tools(
                staged.embed_model,
                pinned={c.name: c.version for c in reference.scaffold_crates()},
            )
            researcher = cvlr_research_tools(
                staged.llm_models,
                searches,
                staged.conns.indexed_store,
                recursion_limit=args.recursion_limit,
                index_config=agent_index_config_from_env(
                    research_cache_ns(reference.scaffold_crates())
                ),
            )
            rag_tools = tuple(kb_tools(CVLR_SOLANA_BUNDLE)) + researcher
            env = PureServiceHost(
                models=staged.llm_models, rag_tools=rag_tools, sort="existing"
            ).bind_source_tools(full)
            backend = CvlrBackend(
                artifact_store=CvlrArtifactStore(
                    staged.source.project_root, selected.package_dir
                ),
                prover_opts=make_prover_options(cloud=True, app="solana"),
                sandbox=sandbox,
                cex_analysis=CexAnalysisStore(
                    store=staged.conns.store, namespace=("cvlr_cex", thread_id)
                ),
                package=selected.name,
                work_dir=work_dir,
                reference=reference,
                editing=EditingServices(
                    store=EditStore(
                        staged.conns.store, user_ns("edit_snapshots", staged.root_key)
                    ),
                    explorer_index=AgentIndex(
                        store=staged.conns.indexed_store,
                        config=AgentIndexConfig(base_layer=source_cache_ns),
                    ),
                    indexed_store=staged.conns.indexed_store,
                    source_key=staged.root_key,
                    forbidden_read=surface,
                    recursion_limit=args.recursion_limit,
                ),
            )
            return await cont(env, backend)

    yield runner
