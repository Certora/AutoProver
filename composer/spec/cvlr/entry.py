"""CLI entry-point wiring for the CVLR rule author (Solana and Soroban, via the Certora Prover).

Mirrors ``composer/foundry/entry.py``'s shape — parse args → stage services through
:func:`composer.pipeline.cli.cli_pipeline` → yield a closure a frontend drives with a handler
factory — and differs from it in the four places a Rust run differs from an EVM one:

* **The source surface is Cargo's, not Foundry's.** The Rust language facet's
  ``default_forbidden_read`` withholds ``target/``, which on a project that has been built once is
  larger than everything else in the tree put together.
* **The package is resolved before the run starts** (:func:`select_package`), because the artifact
  store has to be pointed at the crate the harness lands in, and that is not known from the project
  root alone. Resolving it here also turns "which of these five programs?" into a usage error
  instead of a preflight failure two agents in.
* **Confinement defaults to on.** ``docs/cvlr-backend-plan.md`` §3 item 3: a cargo build runs the
  project's own ``build.rs`` and proc-macros, so production is confined and only an explicit
  ``COMPOSER_SANDBOX_PROVIDER=none`` opts out — never an automatic degrade. An unconfined run says
  so on stderr, because a result produced without confinement must not be mistaken for a
  production one.
* **The prover is cloud-only** (§3 item 1), so there is no ``--local`` to offer.

**Which chain** is the frontend's choice, not a flag: each console/TUI script passes its
:class:`~composer.spec.cvlr.chains.CvlrChain`.

The corpora are wired here. They ship in the package (``composer.rag.db.CVLR_CORPUS`` and
``CVLR_API_CORPUS``), and ``corpus_tools`` degrades to no search when one cannot be read, which is
the documented behaviour for a search aid; the corpora are §9's other defense against inventing
CVLR helpers.
"""

import argparse
import asyncio
import dataclasses
import logging
import os
import pathlib
import re
import tempfile
import uuid
from contextlib import AsyncExitStack, asynccontextmanager
from typing import AsyncIterator, Awaitable, Callable, Protocol, cast

from graphcore.tools.vfs import DirBackend

from composer.cargo.sbf import PLATFORM_TOOLS_ROOT, sbf_subcommand_version
from composer.core.user import get_uid
from composer.diagnostics.timing import RunSummary
from composer.input.parsing import add_extra_context_args, add_protocol_args
from composer.input.types import DEFAULT_RECURSION_LIMIT, ExtendedModelOptions, PropertySetOptions
from composer.io.multi_job import HandlerFactory
from composer.io.thread_logging import RunDataLogger
from composer.pipeline.cli import AtExit, cli_pipeline, user_ns
from composer.pipeline.ecosystem import ChainTag
from composer.pipeline.ptypes import DEFAULT_MAX_CPU_TASKS, CorePipelineResult
from composer.pipeline.run_failure import reporting_run_failure
from composer.pipeline.run_mode import (
    NON_FORMALIZING_MODES,
    RunMode,
    add_run_mode_arg,
    resolve_run_mode,
)
from composer.prover.core import make_prover_options
from composer.sandbox.config import SandboxConfig
from composer.spec.context import SourceFields
from composer.spec.cvlr.chains import CvlrChain
from composer.spec.cvlr.harness import CvlrArtifactStore, GeneratedHarness
from composer.spec.gen_types import CVLR_REPORT_DIR, under_project
from composer.spec.cvlr.editor import EditingServices
from composer.spec.cvlr.pipeline import CvlrBackend, CvlrPhase, run_work_directory
from composer.spec.cvlr.preflight import SelectedPackage, select_package
from composer.spec.cvlr.reference import generations
from composer.spec.system_model import BaseApplication, FeatureUnit
from composer.spec.service_host import PureServiceHost
from composer.spec.source.cex_capture import CexAnalysisStore
from composer.spec.source.source_env import build_layered_source_tools, build_source_tools
from composer.kb.kb_context import CVLR_BUNDLES
from composer.kb.knowledge_base import kb_tools
from composer.spec.agent_index import AgentIndex, AgentIndexConfig, agent_index_config_from_env
from composer.spec.source.munge.edit_store import EditStore
from composer.spec.cvlr_research import (
    corpus_tools,
    cvlr_research_tools,
    research_cache_ns,
)

_log = logging.getLogger(__name__)

#: The run modes the CVLR backend implements. ``evaluate`` is not among them (cvlr-todo U47).
CVLR_RUN_MODES = (RunMode.COMPREHENSIVE, RunMode.PRIORITIZED, RunMode.PROPERTY_GENERATION)

#: The result a frontend renders.
type CvlrPipelineResult = CorePipelineResult[GeneratedHarness]

type CvlrRunner = Callable[
    [HandlerFactory[CvlrPhase, None]], Awaitable[CvlrPipelineResult]
]


# ---------------------------------------------------------------------------
# Args
# ---------------------------------------------------------------------------


class CvlrArgs(ExtendedModelOptions, PropertySetOptions, Protocol):
    project_root: str
    main_contract: str
    system_doc: str | None
    package: str | None
    withhold_crate: list[str]
    corpus: bool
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
    token_model: bool
    run_mode: str | None


@dataclasses.dataclass(frozen=True)
class _MainUnit:
    """How the CLI words the thing a chain verifies."""

    noun: str
    prover: str
    example: str
    #: What the identifier names, for the help text.
    identifier: str


_MAIN_UNITS: dict[ChainTag, _MainUnit] = {
    "solana": _MainUnit(
        noun="program",
        prover="Certora Solana Prover",
        example="programs/vault/src/lib.rs:vault",
        identifier="the program the analysis must name",
    ),
    "soroban": _MainUnit(
        noun="contract",
        prover="Certora Soroban Prover",
        example="contracts/token/src/contract.rs:Token",
        identifier="the contract type (the struct carrying #[contract]), which the analysis must "
                   "name and the rules call",
    ),
}


def build_parser(chain: ChainTag = "solana") -> argparse.ArgumentParser:
    unit = _MAIN_UNITS[chain]
    parser = argparse.ArgumentParser(
        description=f"CVLR rule author for the {unit.prover}",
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
        metavar=f"main_{unit.noun}",
        help=f"Main {unit.noun} as path:identifier, e.g. {unit.example}. The identifier is "
             f"{unit.identifier}; the path decides which crate the harness is written into unless "
             f"--package overrides it.",
    )
    parser.add_argument(
        "system_doc", nargs="?", default=None,
        help="Path to the design document (text or PDF). Optional — auto-discovered from the "
             "project when omitted.",
    )
    parser.add_argument(
        "--package", default=None,
        help=f"Cargo package to verify. Defaults to the crate that owns the main {unit.noun}'s "
             f"source file; name it when that is not the crate to build.",
    )
    parser.add_argument(
        "--withhold-crate", action="append", default=[], metavar="CRATE",
        help="A CVLR program model the scaffold must not give this project, repeatable. Use it "
             "for one case only: the target IS the on-chain program that crate models — verifying "
             "the stake program with cvlr-solana-stake in scope hands the author a model of the "
             "very instructions it is meant to specify. Refused for anything that is not a "
             "program model, which is what keeps this a statement about the target rather than a "
             "way to run without part of CVLR.",
    )
    parser.add_argument(
        "--no-corpus", dest="corpus", action="store_false",
        help="Run without the CVLR corpora — the manual and the generated API reference — and "
             "without the research sub-agent that reads them. A corpus that cannot be read "
             "already degrades to no search rather than failing the run.",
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
        help="Path to a threat model (text or PDF) to seed property extraction with. Worth having "
             "on a real engagement: the front half is the ecosystem's and reads it the same way "
             "the EVM pipeline does.",
    )
    parser.add_argument("--max-bug-rounds", type=int, default=3, help="Max bug-extraction rounds per component (default: 3)")
    # One budget, two spellings — the file shapes spend across phases, the scalar sets the pool
    # alone. Mutually exclusive here so argparse renders the choice in --help.
    budget_group = parser.add_mutually_exclusive_group()
    budget_group.add_argument("--budget", default=None, help="Path to a run-budget file (JSON or YAML): {total: USD, caps: {phase: USD, ...}}. Omit to run unbudgeted.")
    budget_group.add_argument("--budget-total", default=None, type=float, help="The run pool in USD as a bare number — the budget file's `total` with no per-phase caps. Omit both budget flags to run unbudgeted.")
    parser.add_argument("--time-budget", default=None, type=float, help="Total wall time to run the entire execution. Omit to run without in process limit")
    if chain == "soroban":
        parser.add_argument(
            "--token-model", action="store_true",
            help="Point the contract's SEP-41 token clients at an in-process token model under the "
                 "`certora` feature, so a rule can read the balances a transfer moves. Off by "
                 "default: the Soroban Prover does not yet read the model's storage keys reliably "
                 "in a contract that publishes events, or in some soroban-sdk 22 builds, and a "
                 "balance rule there fails on a counterexample that is not real.",
        )
    parser.set_defaults(token_model=False)
    add_run_mode_arg(parser, CVLR_RUN_MODES)
    add_extra_context_args(parser)
    return parser


# ---------------------------------------------------------------------------
# The main program
# ---------------------------------------------------------------------------


#: What a program or contract can be named. Spelled out because of the specific mistake it catches:
#: a *cargo package* name passed where an identifier belongs. Cargo permits hyphens and Rust does
#: not, so ``spl-stake-pool`` is a perfectly good package and an impossible program.
_RUST_IDENTIFIER = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\Z")


def parse_main_program(main_contract: str, chain: ChainTag = "solana") -> tuple[str, str]:
    """Split ``path:identifier``, refusing an identifier no program or contract could have.

    The identifier is not a label this run picks for its own convenience. It is an *instruction*:
    ``_solana_analysis_extra_input`` orders the analysis to declare a program by exactly this name,
    ``_solana_validate`` rejects any submission that does not, and the rejection goes back to the
    model as feedback. So an impossible identifier does not surface as a bad argument — it surfaces
    as an analysis that can never validate, re-submitting a correct model against a name it is
    forbidden to use, until the budget stops it.

    Measured once, which is why this exists: ``spl-stake-pool`` cost 38 minutes and roughly thirty
    heavy-tier calls, and read from the outside like a slow model on a large program. The check that
    would have turned it into an immediate usage error is this regex.

    The suggested repair differs: a Solana program is named after its crate, so the underscored
    package name is worth suggesting; a Soroban contract is named by its contract type.
    """
    unit = _MAIN_UNITS[chain]
    path, colon, identifier = main_contract.partition(":")
    if not colon or not path:
        raise ValueError(
            f"{main_contract!r} is not a main {unit.noun}: expected <path>:<identifier>, e.g. "
            f"{unit.example}"
        )
    if _RUST_IDENTIFIER.match(identifier):
        return path, identifier
    corrected = identifier.replace("-", "_")
    if not _RUST_IDENTIFIER.match(corrected):
        hint = ""
    elif chain == "solana":
        hint = (
            f" Did you mean {path}:{corrected}? That is the crate name, which is what the program "
            f"is called in Rust."
        )
    else:
        hint = (
            f" If that is the package name, name the contract type instead — the struct carrying "
            f"#[contract], e.g. {unit.example}."
        )
    raise ValueError(
        f"{identifier!r} cannot name a {unit.noun}: it is not a Rust identifier, and the analysis "
        f"is required to declare a {unit.noun} by exactly this name.{hint}"
    )


# ---------------------------------------------------------------------------
# Confinement
# ---------------------------------------------------------------------------


def build_confinement(chain: ChainTag = "solana") -> SandboxConfig:
    """The command sandbox a cargo build runs under.

    Fail-closed by default (``docs/cvlr-backend-plan.md`` §3 item 3): the provider is ``launcher``
    unless a developer sets ``COMPOSER_SANDBOX_PROVIDER``, and an unavailable launcher is an error
    rather than a silent degrade to passthrough. That is the opposite of
    :meth:`SandboxConfig.from_env`'s default, which is ``none`` — appropriate for a library seam
    with many callers, wrong for the one that compiles somebody else's ``build.rs``.

    On Solana the platform-tools root is granted read-only because ``cargo build-sbf`` reads its
    toolchain from there. :func:`composer.sandbox.recipes.rust_build_policy` already grants the two default
    locations; this adds whichever one ``$CERTORA_PLATFORM_TOOLS_ROOT`` names when it is set
    elsewhere, and is a no-op when it is not (a non-existent or duplicate grant is dropped).
    """
    return SandboxConfig(
        # ``or``, not a ``get`` default: an exported-but-empty variable is the shape a shell and a
        # container orchestrator both produce by accident, and fail-closed means it must read as
        # "unset" rather than as an unknown provider — let alone as no confinement.
        provider=os.environ.get("COMPOSER_SANDBOX_PROVIDER") or "launcher",
        extra_ro=(PLATFORM_TOOLS_ROOT,) if chain == "solana" else (),
    )


def announce_confinement(sandbox: SandboxConfig) -> None:
    """Say on stderr when a run is unconfined, so its results are never read as production ones."""
    if not sandbox.enabled:
        _log.warning(
            "cvlr: builds are UNCONFINED (COMPOSER_SANDBOX_PROVIDER=none) — this project's "
            "build.rs and proc-macros run with your full environment, and results from this run "
            "are development results, not production ones"
        )


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


def _usage_exit_logger(
    summary: RunSummary, selected: SelectedPackage, run_mode: RunMode
) -> AtExit:
    """Persist the run's LLM usage, and dump ``job_info.json`` beside the report whether or not the
    pipeline got as far as writing one — the foundry entry point's hook, with the package directory
    the CVLR store needs. Each step is guarded so a teardown failure cannot mask the run's own
    outcome."""
    async def exit_logger(run: SourceFields, logger: RunDataLogger) -> None:
        try:
            await logger("token_usage", summary.token_usage_summary())
            # Logged for the same reason the autoprove entry point logs it, and absent here for
            # as long as CVLR's callbacks were not recording it (§7.8.1). Not because it dominates:
            # measured end to end, the split is about 82% model latency and 16% prover (§7.8.5).
            # It is worth recording because the ratio is a property of the target, not the backend.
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


@asynccontextmanager
async def _entry_point[App: BaseApplication, Main, U: FeatureUnit](
    summary: RunSummary, chain: CvlrChain[App, Main, U]
) -> AsyncIterator[CvlrRunner]:
    args = cast(CvlrArgs, build_parser(chain.tag).parse_args())
    async with cvlr_executor(args, summary, chain) as runner:
        yield runner


@asynccontextmanager
async def cvlr_executor[App: BaseApplication, Main, U: FeatureUnit](
    args: CvlrArgs, summary: RunSummary, chain: CvlrChain[App, Main, U]
) -> AsyncIterator[CvlrRunner]:
    """Set up from already-parsed args and yield the pipeline runner.

    Split from :func:`_entry_point` the way ``autoprove_executor`` is split from its parser: a
    caller with an ``CvlrArgs`` in hand — a test, or an embedder of this pipeline — should not have
    to go through ``sys.argv`` to reach the run.

    Whatever ends the run before it writes its report — preflight refusing the project included —
    leaves a report saying so in its place. Setup is covered here; the run itself is covered by
    :func:`~composer.pipeline.cli.cli_pipeline`, inside the awaited runner, because a TUI catches
    the run's exception in its worker and it never reaches this context manager's caller.
    """
    project_root = pathlib.Path(args.project_root).resolve()
    main_source, identifier = parse_main_program(args.main_contract, chain.tag)
    run_mode = resolve_run_mode(args.run_mode, CVLR_RUN_MODES)
    async with AsyncExitStack() as stack:
        with reporting_run_failure(
            under_project(project_root, CVLR_REPORT_DIR),
            contract_name=identifier, backend="prover", run_mode=run_mode.value,
        ):
            runner = await stack.enter_async_context(_executor(
                args, summary, chain, project_root=project_root, main_source=main_source,
                identifier=identifier, run_mode=run_mode,
            ))
        yield runner


@asynccontextmanager
async def _executor[App: BaseApplication, Main, U: FeatureUnit](
    args: CvlrArgs,
    summary: RunSummary,
    chain: CvlrChain[App, Main, U],
    *,
    project_root: pathlib.Path,
    main_source: str,
    identifier: str,
    run_mode: RunMode,
) -> AsyncIterator[CvlrRunner]:
    thread_id = f"cvlr_{uuid.uuid4().hex[:12]}"
    ecosystem = chain.ecosystem

    # Before any service starts: a workspace cargo cannot read, a package that is not a member, and
    # a multi-program workspace with nothing naming the one to verify are all usage errors, and
    # each of them is cheaper here by one analysis agent than inside preflight.
    # The ecosystem's name is the chain key, so the reference sets are looked up by it.
    sandbox = build_confinement(chain.tag)
    # Fetched into a throwaway home, not the run's: the run has no copy of the project yet, and a
    # confined install's shared CARGO_HOME is not the runtime user's to write.
    with tempfile.TemporaryDirectory(prefix="cvlr-select-") as select_home:
        selected = await select_package(
            project_root,
            args.package,
            candidates=generations(chain.tag),
            main_source=(project_root / main_source).resolve(),
            cargo_home=pathlib.Path(select_home) if sandbox.enabled else None,
        )
    if chain.tag == "solana" and identifier != (crate := selected.name.replace("-", "_")):
        # Legal, so not a refusal — the identifier only has to be a name the analysis can carry and
        # ``locate_main`` can match. But naming the program something other than its crate is
        # unusual enough to say out loud, since the near miss is what the refusal above catches.
        # Solana only: a Soroban contract is named by its contract type, never the crate.
        _log.warning(
            "cvlr: the main program is named %r while the crate is %r — proceeding, but the "
            "analysis will be told to declare %r",
            identifier, crate, identifier,
        )
    # After the workspace read, which already names a missing cargo, and before anything is staged:
    # the build subcommand is the one prerequisite nothing else touches until the first submission.
    # A run that does not formalize never builds, so it does not need the subcommand; a Soroban
    # build is an ordinary rustup target and has none.
    if chain.tag == "solana" and run_mode not in NON_FORMALIZING_MODES:
        _log.info("cvlr: building with %s", await sbf_subcommand_version())

    announce_confinement(sandbox)

    async def runner(fact: HandlerFactory[CvlrPhase, None]) -> CvlrPipelineResult:
        async with run_work_directory() as work_dir, cli_pipeline(
            args=args,
            thread_id=thread_id,
            summary=summary,
            task_handler=fact,
            design_doc_phase=CvlrPhase.DISCOVER_DESIGN_DOC,
            ecosystem=ecosystem,
            report_dir=CVLR_REPORT_DIR,
            report_backend="prover",
            at_exit=_usage_exit_logger(summary, selected, run_mode),
            run_mode=run_mode,
            workflow="cvlr",
            package=selected.name,
            confined=sandbox.enabled,
        ) as (staged, cont):
            # The project as shipped. A unit's own agents read through its overlay instead, with
            # the VFS-aware tools the formalizer builds (``composer.spec.cvlr.editor``): an agent
            # reasoning about the project while the prover verifies the unit's edited copy is the
            # mismatch that cost a run (``docs/who-edits-the-program.md`` §16).
            project = pathlib.Path(staged.source.project_root)
            surface = staged.source.forbidden_read
            basic = build_layered_source_tools(
                [DirBackend(project, cache_listing=False)], forbidden_read=surface
            )
            source_cache_ns = user_ns("source_agent", "cache", staged.root_key)
            # The code explorer reads only the project. Which CVLR crates the target resolves is
            # not known until preflight, which runs after this; the backend mounts them for the
            # *author* from ``prepare_system``, where the resolved graph is in hand.
            full = build_source_tools(
                basic,
                staged.llm_models,
                staged.conns.indexed_store,
                source_cache_ns,
                recursion_limit=args.recursion_limit,
                ecosystem=ecosystem,
            )
            # The staged embedding model, not a fresh one: ``get_model`` is not memoized, and a
            # second load is a second multi-hundred-megabyte transformer doing the same job.
            # Two corpora, one agent. The search tools go to the researcher and not to the
            # author: an ordering between a generated reference and a hand-written manual is a
            # judgement, and making it once inside a sub-agent is cheaper and more consistent
            # than restating it in every prompt that could search (docs/cvlr-api-docs-plan.md §5).
            # The recipes are not corpus search and stay with the author, which is what the tool
            # list in its prompt describes.
            searches = (
                corpus_tools(
                    staged.embed_model,
                    pinned={c.name: c.documented_version for c in selected.reference.crates()},
                    chain=chain.tag,
                )
                if args.corpus else ()
            )
            researcher = cvlr_research_tools(
                staged.llm_models,
                searches,
                staged.conns.indexed_store,
                recursion_limit=args.recursion_limit,
                index_config=agent_index_config_from_env(
                    (*research_cache_ns(selected.reference.crates()), staged.root_key)
                ),
            ) if searches else ()
            # The chain's own recipes, or none: a recipe names one Prover's flags and one author's
            # tools. See ``CvlrPrompts.context``, which puts the same bundle's index in the prompt.
            bundle = CVLR_BUNDLES.get(chain.tag)
            recipes = tuple(kb_tools(bundle)) if bundle is not None else ()
            rag_tools = recipes + researcher
            env = PureServiceHost(
                models=staged.llm_models, rag_tools=rag_tools, sort="existing"
            ).bind_source_tools(full)
            backend = CvlrBackend(
                chain=chain,
                artifact_store=CvlrArtifactStore(
                    staged.source.project_root, selected.package_dir
                ),
                prover_opts=make_prover_options(cloud=True, app=chain.tag),
                sandbox=sandbox,
                # Namespaced by thread: rule names repeat across runs, and a shared namespace would
                # let one run's counterexamples be read as another's.
                cex_analysis=CexAnalysisStore(
                    store=staged.conns.store, namespace=("cvlr_cex", thread_id)
                ),
                package=selected.name,
                token_model=args.token_model,
                work_dir=work_dir,
                reference=selected.reference.withholding(*args.withhold_crate),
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
