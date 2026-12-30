"""Unified prover execution core.

Extracts the shared logic between composer/spec/prover.py (async, cloud-enabled)
and composer/prover/runner.py (sync, local-only) into a single async function.
Both callers become thin wrappers that define callbacks and call run_prover().

CEX analysis flow:

* The prover produces a ``dict[str, RuleResult]`` of per-rule outcomes.
* A ``CexHandler`` exposes a single ``analyze`` entry point that
  consumes the full result set and returns the fully-rendered report
  string. The handler decides its rendering, its summarization (if
  any), and the shape of its per-rule UI events. The mainline flow
  doesn't round-trip intermediate analysis types — handlers that
  produce structured data (e.g. report_keys for downstream lookup)
  persist it themselves via injected dependencies.
* Handlers that want failures clustered by rule name (e.g. a scratchpad
  shared across a rule's parametric instances) derive that view from
  ``all_results`` via ``group_failing``. The flat-fanout strategy
  doesn't, so the grouping stays off the handler interface.
* Pass ``cex=None`` to report a violated rule without analysis. The status
  and the counterexample dump are rendered directly.
"""

import asyncio
import sys
import tempfile
import time
from collections.abc import Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Any, AsyncIterator, Callable, Mapping, Protocol, cast, override, Awaitable
from abc import ABC, abstractmethod
import json
import logging
import os
import signal
import uuid


from langchain_core.messages import AnyMessage, HumanMessage
from langchain_core.language_models import BaseChatModel
from langgraph.graph import MessagesState

from graphcore.graph import LLM, CacheManager
from graphcore.utils import ainvoke

from prover_output_utility import ProverOutputAPI, cloud_server_for_env

from composer.prover.analysis import CEX_INSTRUCTIONS, analyze_cex_raw
from composer.prover.cloud import CloudJobError, CloudResultsUnavailable, cloud_results, results_api
from prover_output_utility.models import JobStatus
from composer.prover.ptypes import (
    IncompleteCheck,
    PropertyViolation,
    ProverMessage,
    RulePath,
    RuleResult,
    StatusCodes,
    classify_violation,
)
from composer.prover.results import (
    OUT_OF_RESOURCES,
    SOLANA_ENCODING,
    AlertReport,
    ErrorAlert,
    FetchedResults,
    UnreadableAlertReport,
    read_alert_report,
    read_and_format_run_result,
    RuleStatistics,
    read_rule_statistics,
)
from composer.templates.loader import load_jinja_template
from composer.certora_env import ProverApp
from composer.prover.prover_protocol import ProverResult

_logger = logging.getLogger(__name__)


DEFAULT_GLOBAL_TIMEOUT: int = 1500  # 25 minutes


@dataclass(frozen=True)
class ProverOptions:
    app: ProverApp
    server: str | None = None
    global_timeout: int | None = None

    @property
    def cloud(self) -> bool:
        return self.server is not None

    @property
    def runtime_bound(self) -> int:
        return DEFAULT_GLOBAL_TIMEOUT if self.global_timeout is None else self.global_timeout

    def cli_args(self) -> list[str]:
        """The arguments these options contribute to the CLI invocation."""
        args: list[str] = []
        if self.global_timeout is not None:
            args += ["--global_timeout", str(self.global_timeout)]
        if self.server is not None:
            args += ["--server", self.server]
        return args


GLOBAL_PROVER_TIMEOUT_ENV = "AUTOPROVER_GLOBAL_PROVER_TIMEOUT"


def _resolved_global_prover_timeout() -> int:
    """Global prover timeout in seconds: ``DEFAULT_GLOBAL_TIMEOUT``, or the integer value of
    ``AUTOPROVER_GLOBAL_PROVER_TIMEOUT`` when that env var is set. A non-integer env value is
    ignored with a warning."""
    default = DEFAULT_GLOBAL_TIMEOUT
    raw = os.environ.get(GLOBAL_PROVER_TIMEOUT_ENV)
    if raw is None:
        return default
    try:
        return int(raw)
    except ValueError:
        _logger.warning("Ignoring non-integer %s=%r", GLOBAL_PROVER_TIMEOUT_ENV, raw)
        return default


def make_prover_options(*, cloud: bool, app: ProverApp) -> ProverOptions:
    """Build prover options. Cloud runs get a global prover timeout and the
    certoraRun ``--server`` resolved from the deployment env."""
    if not cloud:
        return ProverOptions(app=app)
    return ProverOptions(
        app=app,
        server=cloud_server_for_env(),
        global_timeout=_resolved_global_prover_timeout(),
    )


@lru_cache(maxsize=1)
def _local_results_api() -> ProverOutputAPI:
    return ProverOutputAPI(enable_cache=False, use_local=True)


def results_api_for(opts: ProverOptions) -> ProverOutputAPI:
    """The client that reads a run's documents where ``opts`` ran it.

    A cloud run's link is a job URL, read through the data API. A local run's is its ``emv-*``
    directory, which the cloud client refuses.
    """
    return results_api() if opts.cloud else _local_results_api()


@dataclass
class ProverReport:
    """Single return shape from ``run_prover`` (alongside the ``str``
    error path).

    ``rule_status`` maps rule name to verified-or-not. ``result_str`` is
    the text the calling tool hands back. When a rule is violated and a
    handler was passed, the handler builds it. When a rule is violated and
    no handler was passed, it is each rule's status, the prover's messages,
    and its counterexample dump. Otherwise it is ``rule_feedback.j2``.
    No structured analysis fields on this type: handlers that produce
    keyed records (e.g. report_keys for ``cex_remediation`` to look up)
    persist them via their own injected stores rather than bubbling
    them through the return value.

    ``link`` is the prover run's URL (cloud) or local results directory.

    ``certora_run_stdout`` is the captured stdout of the ``certoraRun``
    invocation. It carries diagnostic signal that never reaches the rule
    results — e.g. internal function summarization silently failing on
    stack-too-deep — so it rides along even on successful runs.
    """
    raw_rule_status: dict[RulePath, StatusCodes]

    result_str: str
    link: str
    certora_run_stdout: str
    #: The job's alert report. Alerts carry what the verdicts do not, e.g. soundness
    #: caveats about how the program was modeled.
    alerts: AlertReport | UnreadableAlertReport = field(default_factory=AlertReport)
    #: The violated instances that stopped on an assertion the Prover generated because it reached
    #: a limit of its own (:func:`composer.prover.ptypes.classify_violation`). Every other violated
    #: instance found something about the program.
    incomplete: dict[RulePath, IncompleteCheck] = field(default_factory=dict)
    #: What the Prover said about each instance that ended in ``ERROR``.
    errors: dict[RulePath, list[ProverMessage]] = field(default_factory=dict)
    #: Where each ``TIMEOUT`` instance stood when it was stopped, for those with statistics.
    statistics: dict[RulePath, RuleStatistics] = field(default_factory=dict)
    #: The job hit its time limit, so the rules it had not finished are ``TIMEOUT``.
    halted: bool = False

    def rule_outcomes(self) -> dict[str, StatusCodes]:
        """One status per rule. A non-``VERIFIED`` instance is kept over a later ``VERIFIED`` one."""
        found: dict[str, StatusCodes] = {}
        for path, code in self.raw_rule_status.items():
            if path.rule in found and found[path.rule] != "VERIFIED":
                continue
            found[path.rule] = code
        return found

    @property
    def rule_status(self) -> dict[str, bool]:
        return {name: code == "VERIFIED" for name, code in self.rule_outcomes().items()}

    @property
    def all_verified(self) -> bool:
        return all(self.rule_status.values())


def zip_results[T](
    l: list[RuleResult], m: Callable[[RuleResult], T | None]
) -> list[tuple[RuleResult, T | None]]:
    return [
        (r, m(r) if r.status == "VIOLATED" else None) for r in l
    ]


# ---------------------------------------------------------------------------
# CEX-analysis protocol
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class FailingRule:
    """A logical rule that failed verification, possibly with multiple
    parametric instances. The ``rule_name`` is the base rule (``path.rule``);
    ``instances`` lists the per-binding ``RuleResult`` records (one per
    parametric arg, each with its own CEX trace). Non-parametric rules
    have ``len(instances) == 1``.

    Per-rule grouping is the natural scope for an analyzer's scratchpad —
    parametric instances of the same rule typically share root causes.
    Not part of the ``CexHandler`` interface (it's derivable from the
    result set); handlers that want it call ``group_failing``."""

    rule_name: str
    instances: list[RuleResult]


def group_failing(all_results: list[RuleResult]) -> list[FailingRule]:
    """Cluster the VIOLATED instances in ``all_results`` by base rule name.

    For handlers that analyze per-rule (sharing a scratchpad across a
    rule's parametric instances). Verified / errored / skipped rules are
    dropped. Order follows first appearance of each rule name."""
    failing_by_rule: dict[str, list[RuleResult]] = {}
    for r in all_results:
        if r.status != "VIOLATED":
            continue
        failing_by_rule.setdefault(r.path.rule, []).append(r)
    return [
        FailingRule(rule_name=name, instances=instances)
        for name, instances in failing_by_rule.items()
    ]


class CexProgressCallbacks(Protocol):
    """The narrow callback surface ``CexHandler`` fires into as it works
    through CEX analysis.

    For each failing rule the handler analyzes, it fires
    ``on_analysis_start`` once and then ``on_analysis_complete`` once
    with the *displayed explanation* for that rule — what the UI
    surfaces to the user. The explanation isn't constrained to be a
    fresh per-rule analysis; a handler that already saw the same root
    cause for another rule can emit a back-reference (e.g. "same root
    cause as rule X: …") here. The contract is "every failing rule with
    a counterexample gets a start/complete pair, and the complete
    payload is renderable to the user." A violation without one
    (``RuleResult.untraced_violation``) has nothing to analyze and
    fires neither.

    ``ProverCallbacks`` satisfies this structurally, so ``run_prover``
    hands its callbacks through without conversion.
    """

    async def on_analysis_start(self, rule: RuleResult) -> None: ...
    async def on_analysis_complete(self, rule: RuleResult, explanation: str) -> None: ...


class ProverCallbacks:
    """Base class with no-op defaults. Subclass and override only what you need.

    Per-rule lifecycle events fire from inside the ``CexHandler`` as it
    processes individual ``RuleResult`` instances — every failing rule
    with a counterexample gets a ``on_analysis_start`` / ``on_analysis_complete`` pair, where
    the explanation payload is whatever the handler wants the UI to
    show for that rule.

    The class structurally satisfies ``CexProgressCallbacks`` — the subset
    the handler actually needs.
    """
    async def on_stdout_line(self, line: str) -> None: pass
    async def on_cloud_poll(self, status: str, message: str) -> None: pass
    async def on_prover_run(self, args: list[str]) -> None: pass
    async def on_prover_link(self, link: str) -> None: pass
    """Fires once per run as soon as the prover emits its result link. For
    cloud runs ``link`` is the prover UI URL; for local runs it is a
    filesystem path to the results directory."""
    async def on_prover_runtime(self, ms: int) -> None: pass
    """Fires once per run with the prover's queue-free run time in milliseconds — the
    cloud job's ``startTime``->``finishTime`` execution window, or (local) the prover
    subprocess wall-clock. Only fires when that value is available."""
    async def on_prover_result(self, results: dict[str, RuleResult]) -> None: pass
    async def on_analysis_start(self, rule: RuleResult) -> None: pass
    async def on_analysis_complete(self, rule: RuleResult, explanation: str) -> None: pass


class CexHandler(ABC):
    """Strategy for turning a prover result set into a fully-rendered
    report string. Implementations decide their own analysis approach
    (per-CEX fanout, cross-rule clustering, anything in between), their
    own per-rule UI events, their own rendering, and any post-processing
    (summarization, key minting, store writes) they need.
    """

    @abstractmethod
    async def analyze(
        self,
        all_results: list[RuleResult],
        tool_call_id: str,
        callbacks: CexProgressCallbacks,
        report_dir: Path,
    ) -> str:
        """Analyze the prover results and return the final report string.

        ``all_results`` is every rule outcome (verified and failing).
        ``run_prover`` only calls this when at least one rule is
        VIOLATED.

        ``report_dir`` is the prover's report directory (containing
        ``inputs/.certora_sources``). Implementations that read source
        for grounding can scope their reads inside that path; the
        directory is guaranteed live for the duration of this call.

        ``callbacks`` is the ``CexProgressCallbacks`` slice of `ProverCallbacks`
        — fire ``on_analysis_start`` / ``on_analysis_complete`` for every
        failing rule with a counterexample. The wider
        ``ProverCallbacks`` surface (stdout streaming, cloud polling,
        etc.) is intentionally not exposed here.
        """
        ...


#: Anthropic rejects a request carrying more than four cache breakpoints.
_MAX_CACHE_BREAKPOINTS = 4


def _cache_breakpoints(messages: list[AnyMessage]) -> int:
    return sum(
        1
        for m in messages
        if isinstance(m.content, list)
        for b in m.content
        if isinstance(b, dict) and "cache_control" in b
    )


def mark_history_end(
    messages: list[AnyMessage], cache_marker: CacheManager
) -> list[AnyMessage] | None:
    """A copy of ``messages`` with a cache breakpoint on the last non-empty text block,
    or ``None`` when there is none or the breakpoint limit would be exceeded.

    Only text blocks are marked: the Anthropic serializer rebuilds tool-use blocks
    without their ``cache_control``, and thinking blocks may not carry one.
    When ``cache_marker`` leaves the block unchanged (a provider or cache level
    without breakpoints), ``messages`` itself is returned. ``messages`` is never modified."""
    # One slot for this breakpoint and, conservatively, one for the request-level
    # ``cache_control`` the model may be built with.
    if _cache_breakpoints(messages) + 2 > _MAX_CACHE_BREAKPOINTS:
        return None
    for m_idx in range(len(messages) - 1, -1, -1):
        msg = messages[m_idx]
        blocks: list[str | dict] = (
            [msg.content] if isinstance(msg.content, str) else list(msg.content)
        )
        for b_idx in range(len(blocks) - 1, -1, -1):
            block = blocks[b_idx]
            if isinstance(block, str):
                block = {"type": "text", "text": block}
            # The serializer drops whitespace-only text blocks, marker and all.
            if block.get("type") != "text" or not block.get("text", "").strip():
                continue
            marked = cache_marker(block)
            if marked == block:
                return messages
            blocks[b_idx] = marked
            return [
                *messages[:m_idx],
                msg.model_copy(update={"content": blocks}),
                *messages[m_idx + 1:],
            ]
    return None


class TrivialFanoutCexHandler(CexHandler):
    """Per-CEX single-shot analyzer. Each violated instance gets its own
    analysis; no cross-CEX clustering. The default for callers that
    don't want a smarter handler.

    Every analysis sends the author's full history plus one counterexample.
    The request-level cache breakpoint sits after that counterexample, so the
    shared history is never stored as an entry of its own and each analysis
    writes it again. With a ``cache_marker``, the history gets its own
    breakpoint and the first analysis runs alone, storing it in the prompt
    cache; the rest then run concurrently and read it. Without one, all
    analyses run concurrently.

    Owns its own report-volume summarization: when failed-rule count
    exceeds ``summarization_threshold`` the rendered report is
    post-processed into a TODO-list summary. Local to this strategy —
    aggregating handlers don't run into runaway-output problems. With no
    threshold the report is never summarized.

    ``instructions`` is the template that asks for each analysis. The default
    is written for an author who can change the implementation.
    """

    def __init__(
        self,
        llm: LLM,
        state: MessagesState,
        summarization_threshold: int | None = 10,
        cache_marker: CacheManager | None = None,
        instructions: str = CEX_INSTRUCTIONS,
    ) -> None:
        super().__init__()
        self.state = state
        self.instructions = instructions
        self.llm = llm
        self.summarization_threshold = summarization_threshold
        self.cache_marker = cache_marker

    @override
    async def analyze(
        self,
        all_results: list[RuleResult],
        tool_call_id: str,
        callbacks: CexProgressCallbacks,
        report_dir: Path,
    ) -> str:
        violated = [r for r in all_results if r.status == "VIOLATED"]
        traced = [r for r in violated if r.counterexample is not None]
        history: list[AnyMessage] = self.state["messages"]
        marked = None
        if self.cache_marker is not None and traced:
            marked = mark_history_end(history, self.cache_marker)
            if marked is None:
                _logger.info(
                    "CEX analysis: no cache breakpoint could be placed on the history; "
                    "analyses will each write it to the cache"
                )
            else:
                history = marked

        async def _one(instance: RuleResult) -> tuple[RuleResult, str | None]:
            await callbacks.on_analysis_start(instance)
            analysis = await analyze_cex_raw(
                self.llm, history, instance, tool_call_id, instructions=self.instructions
            )
            if analysis is not None:
                await callbacks.on_analysis_complete(instance, analysis)
            return (instance, analysis)

        # One counterexample's analysis failing is not a reason to lose the
        # prover run that produced it: the rule keeps its status and only its
        # explanation goes missing, so the report renders without it.
        if marked is not None:
            # The first analysis runs alone to store the marked history in the
            # cache; a failed first analysis only costs the rest a warm cache.
            first = await asyncio.gather(*(_one(r) for r in traced[:1]), return_exceptions=True)
            rest = await asyncio.gather(*(_one(r) for r in traced[1:]), return_exceptions=True)
            settled = [*first, *rest]
        else:
            settled = await asyncio.gather(*(_one(r) for r in traced), return_exceptions=True)
        results: list[tuple[RuleResult, str | None]] = []
        for rule, outcome in zip(traced, settled):
            if isinstance(outcome, asyncio.CancelledError):
                raise outcome
            if isinstance(outcome, BaseException):
                _logger.warning(
                    "CEX analysis failed for rule %s, continuing without its explanation: %r",
                    rule.name,
                    outcome,
                )
                continue
            results.append(outcome)

        to_cex_explanation = {
            r.name: stat for (r, stat) in results if stat is not None
        }

        # Render every rule (verified + violated) so the agent sees the
        # full picture, not just failures. Trivial fanout uses
        # ``flat_rule_feedback.j2`` — explanations inline under each
        # violated rule, no diagnosis-key indirection. The keyed-
        # diagnosis ``rule_feedback.j2`` belongs to the agentic path,
        # which mints opaque ``report_key``s for ``cex_remediation``
        # to look up.
        results_for_template = zip_results(
            all_results, lambda r: to_cex_explanation.get(r.name)
        )
        report = load_jinja_template(
            "flat_rule_feedback.j2",
            results=results_for_template,
        )

        # Counted over every violated rule, not just the analyzed ones, so a
        # failed analysis cannot move the summarization threshold.
        failed_count = sum(
            1 for instance in violated
            if instance.status != "VERIFIED"
        )
        if self.summarization_threshold is not None and failed_count > self.summarization_threshold:
            return await _report_to_todo_list(self.llm, report)
        return report


def _report_without_analysis(results: list[RuleResult]) -> str:
    """Each rule's status and the prover's messages.

    Not the counterexample: a dump per violated rule would flood the context of
    whoever reads the report. A person reads it through the run's link.

    ``flat_rule_feedback.j2`` prints "Analyzing the counterexample yielded no
    results" for a violated rule that has no explanation. That sentence would
    describe an analysis that ran.
    """
    lines: list[str] = []
    for r in results:
        lines.append(f"{r.name}: {r.status}")
        for message in r.messages:
            lines.append(f"  {message.text}")
    return "\n".join(lines)


# Compatibility alias for the legacy name. New code should reach for
# TrivialFanoutCexHandler directly; the agentic codegen handler lives
# elsewhere.
DefaultCexHandler = TrivialFanoutCexHandler


@asynccontextmanager
async def _local_results(path: Path, runtime_ms: int) -> AsyncIterator[FetchedResults]:
    """Trivial context manager yielding the local results path and ``runtime_ms``.

    Mirrors ``cloud_results``' interface so ``run_prover`` consumes both uniformly. Where
    ``cloud_results`` computes the runtime from the polled job, the local run already
    happened in ``run_prover_inner``, so its wall-clock (queue-free — local isn't queued)
    is measured there and handed in here."""
    yield FetchedResults(path, runtime_ms, read_alert_report(path))


async def _report_to_todo_list(
    llm: LLM,
    report: str,
) -> str:
    fresh_messages: list[AnyMessage] = [
        HumanMessage(content=f"""\
Below is a rule-by-rule prover report with counterexample analyses. Your job is to produce
a detailed, actionable TODO list of code changes needed to fix the violations.

For each TODO item:
- Identify the root cause (which rules share it)
- Describe the specific code change needed
- Note which file/function to modify

Group related violations that share a common root cause into a single TODO item.

PROVER REPORT:
{report}"""),
    ]
    # Disable thinking for summarization — adaptive thinking can burn the entire
    # max_tokens budget on reasoning, leaving nothing for actual text output.
    if isinstance(llm, BaseChatModel):
        llm = llm.model_copy(update={"thinking": None})
    res = await ainvoke(llm, fresh_messages)
    return res.text

class ProverSubprocessTimeout(Exception):
    """A prover subprocess outlived its bound and was killed."""


# Bound for the subprocesses that only build and typecheck: rule listing, and
# the build-only check behind the spec editor. None of them waits on the cloud.
BUILD_TIMEOUT_S = 1800


def _kill_tree(proc: asyncio.subprocess.Process) -> None:
    """Kill the subprocess and everything it started.

    ``certoraRun`` is a python front end that shells out to a JVM, so killing
    only the direct child leaves that JVM running: it holds the pipe the parent
    was reading, and on a container it survives until the container does.
    Children are spawned in their own process group precisely so one signal can
    reach the whole tree.
    """
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        proc.kill()
    except Exception:
        _logger.exception("Could not kill prover subprocess group %d", proc.pid)


@asynccontextmanager
async def _bounded_subprocess(
    *argv: str, cwd: str, timeout: float, **kwargs: Any
) -> AsyncIterator[asyncio.subprocess.Process]:
    """Run a subprocess whose whole tree is killed if the body outlives ``timeout``.

    The prover's local phase (solc, the CVL typechecker) can wedge without
    exiting or writing anything further, and every await on it is unbounded:
    the caller waits on the child, the child waits on the JVM, and the JVM waits
    on a lock it will never get. One observed instance sat that way for three
    days, having consumed a second of CPU. Nothing recovers a run from that
    state, so bound it here and let the failure surface as an ordinary error the
    agent can act on.

    ``process_group=0`` makes the child a group leader, which is what lets
    ``_kill_tree`` reach a grandchild JVM.
    """
    proc = await asyncio.subprocess.create_subprocess_exec(
        *argv, cwd=cwd, process_group=0, **kwargs
    )
    try:
        async with asyncio.timeout(timeout):
            yield proc
    except TimeoutError:
        _kill_tree(proc)
        await proc.wait()
        raise ProverSubprocessTimeout(
            f"{argv[0]} exceeded {timeout:.0f}s and was killed"
        ) from None


async def run_prover_inner(
    folder: Path,
    args: list[str],
    on_err: Callable[[int | None, str, str], None],
    on_stdout: Callable[[str], Awaitable[None]],
    timeout: float,
    app: ProverApp,
    env: Mapping[str, str] = {},
) -> tuple[ProverResult | str, str]:
    # 3-5. Spawn async subprocess, stream stdout, collect stderr
    wrapper_script = Path(__file__).parent / "certoraRunWrapper.py"

    with tempfile.NamedTemporaryFile("rb", suffix=".json") as output_file:
        async with _bounded_subprocess(
            sys.executable,
            str(wrapper_script), str(output_file.name), app, *args,
            cwd=str(folder),
            timeout=timeout,
            env={**os.environ, **env},
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        ) as proc:
            stdout_lines: list[str] = []
            assert proc.stdout is not None
            while True:
                raw = await proc.stdout.readline()
                if not raw:
                    break
                line = raw.decode()
                stdout_lines.append(line)
                await on_stdout(line.rstrip("\n"))

            stderr_raw = await proc.stderr.read() if proc.stderr else b""
        await proc.wait()

        stdout = "".join(stdout_lines)
        stderr = stderr_raw.decode()
        if proc.returncode != 0:
            on_err(proc.returncode, stdout, stderr)
            return f"Verification failed:\nstdout:\n{stdout}\nstderr:\n{stderr}", stdout

        run_result = cast(ProverResult, json.load(output_file))
        return run_result, stdout


class SpecCompilationError(Exception):
    """The spec did not compile.

    Carries the compiler's own output, which names the offending lines. An authoring
    agent can repair a spec from that, so callers driving one should surface
    ``output`` rather than treat this as a run-ending fault."""

    def __init__(self, output: str) -> None:
        super().__init__(output or "no output captured")
        self.output = output


async def _run_captured(*argv: str, cwd: Path, timeout: float) -> tuple[int, str]:
    """Run ``argv``, returning its exit code and combined output.

    ``communicate`` rather than ``wait``: the pipes have to be drained, or a child
    that outfills the buffer blocks forever waiting for someone to read it."""
    async with _bounded_subprocess(
        *argv,
        cwd=str(cwd),
        timeout=timeout,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    ) as proc:
        stdout, stderr = await proc.communicate()
    output = b"".join(part for part in (stdout, stderr) if part).decode(
        "utf-8", errors="replace"
    )
    return proc.returncode or 0, output


async def declared_rules_list(
    folder: Path,
    args: list[str]
) -> list[str]:
    """
    This is a temporary hack to work around `certoraRun` not providing a "native"
    way to list rules. Instead we use certoraRun to build the project, hijack `msg` to find
    the generated build dir, and then manually invoke the typechecker with `-listRules`
    ourselves against that build dir.

    Not great, obviously, but lets us work on this AP feature while waiting for support for this to
    land upstream in certora-cli and the pip distribution channels.
    """
    if any(m == "--msg" for m in args):
        raise ValueError("This unholy black magic only works if you don't pass msg")
    tc_key = uuid.uuid4().hex
    rc, output = await _run_captured(
        "certoraRun", *args, "--msg", tc_key, "--compilation_steps_only",
        cwd=folder,
        timeout=BUILD_TIMEOUT_S,
    )
    if rc != 0:
        raise SpecCompilationError(output)
    from importlib.resources import files

    tc_jar = files("certora_jars") / "Typechecker.jar"
    if not tc_jar.is_file():
        raise ValueError("Typechecker not installed")
    d = folder / ".certora_internal"
    found : Path | None = None
    for p in d.iterdir():
        if not p.is_dir():
            continue
        is_build_mirror = p / "run.conf"
        if not is_build_mirror.is_file():
            continue
        try:
            payload = json.loads(
                is_build_mirror.read_text()
            )
        except json.JSONDecodeError:
            continue
        if not isinstance(payload, dict) or "msg" not in payload or not isinstance(payload["msg"], str):
            continue
        if payload["msg"] == tc_key:
            found = p
            break
    if found is None:
        raise ValueError("Couldn't find build dir")
    with tempfile.NamedTemporaryFile("r") as f:
        tc_rc, tc_output = await _run_captured(
            "java", "-jar", str(tc_jar), "-buildDirectory", str(found),
            "-typeCheck", "true", "-listRules", f.name,
            cwd=folder,
            timeout=BUILD_TIMEOUT_S,
        )
        if tc_rc != 0:
            raise SpecCompilationError(tc_output)
        all_rules = f.read()
    return [s for r in all_rules.split() if (s := r.strip()) and s != "envfreeFuncsStaticCheck"]


_HALTED_NOTE = (
    "The prover job reached its time limit before every rule finished. The rules it finished "
    "have their verdicts; a rule it cut off is reported as TIMEOUT. Resubmitting the same rules "
    "will reach the limit again: simplify or split the rules that timed out."
)


_STUCK_HEADING = (
    "Where each rule that timed out stood when it was stopped, from the prover's statistics. "
    "A function's share is of the rule's branching or of its nonlinear operations:"
)


def _timeout_statistics(
    results: list[RuleResult], tree_view_dir: Path
) -> dict[RulePath, RuleStatistics]:
    """Where each ``TIMEOUT`` instance with statistics stood when it was stopped."""
    found: dict[RulePath, RuleStatistics] = {}
    for result in results:
        if result.status != "TIMEOUT" or result.live_check_info is None:
            continue
        if (stats := read_rule_statistics(tree_view_dir, result.live_check_info)) is not None:
            found[result.path] = stats
    return found


def _stuck_note(statistics: Mapping[RulePath, RuleStatistics]) -> str | None:
    """One line per timed-out instance: its phase, path count and hotspots."""
    if not statistics:
        return None
    return "\n".join(
        [_STUCK_HEADING, *(f"* {path.pprint()}: {stats.render()}" for path, stats in statistics.items())]
    )


def _failure_advice(alerts: tuple[ErrorAlert, ...]) -> str:
    """What to tell the author, given the ``ERROR`` entries on a job with no verdicts.

    A type other than a resource limit or a Solana encoding failure is a prover crash.
    An encoding failure is the front end refusing those rules. Anything else is the
    global timeout.
    """
    if any(alert.type not in (OUT_OF_RESOURCES, SOLANA_ENCODING) for alert in alerts):
        return (
            "The prover reported an internal error. "
            "Resubmitting this draft will fail the same way."
        )
    if any(alert.type == SOLANA_ENCODING for alert in alerts):
        return (
            "The prover could not encode one or more rules. "
            "Resubmitting this draft fails the same way until those rules or the program change."
        )
    return (
        "The prover ran out of resources before finishing. "
        "Rerun the unfinished rules separately."
    )


@dataclass(frozen=True)
class JobFailed:
    """A cloud job ended without verdicts (:class:`~composer.prover.cloud.CloudJobError`)."""

    status: JobStatus
    link: str
    #: The alert report's ``ERROR`` entries, present when a ``FAILED`` or ``HALTED`` job wrote them.
    alerts: tuple[ErrorAlert, ...] = ()

    def render(self) -> str:
        """The text the author reads. The link is always included."""
        lines = [
            f"Prover cloud job did not produce results (status {self.status.value}). "
            f"The job and its failure output are at {self.link}"
        ]
        if self.alerts:
            lines.append(
                _failure_advice(self.alerts)
                + "\n"
                + "\n".join(alert.text for alert in self.alerts)
            )
        return "\n\n".join(lines)


@dataclass(frozen=True)
class ResultsUnavailable:
    """A cloud job succeeded, but its results could not be downloaded."""

    link: str
    cause: str

    def render(self) -> str:
        return (
            f"The prover job finished, but its results could not be downloaded ({self.cause}). "
            f"This is an infrastructure failure, not a problem with the specification; the "
            f"verdicts are at {self.link}. Retrying may succeed."
        )


@dataclass(frozen=True)
class RunFailed:
    """Any other run that produced no report: certoraRun raised or timed out, or its results
    were missing or unparseable. ``message`` is the whole text the author reads."""

    message: str

    def render(self) -> str:
        return self.message


#: Why a prover run produced no :class:`ProverReport`.
type ProverFailure = JobFailed | ResultsUnavailable | RunFailed


def report_or_text(result: ProverReport | ProverFailure) -> ProverReport | str:
    """``result``, with a failure rendered as the text its reader gets, for a caller whose own
    contract reports every failure as a string."""
    return result if isinstance(result, ProverReport) else result.render()

def _incomplete(results: dict[str, RuleResult]) -> dict[RulePath, IncompleteCheck]:
    found: dict[RulePath, IncompleteCheck] = {}
    for result in results.values():
        if result.status != "VIOLATED" or result.counterexample is None:
            continue
        match classify_violation(result.counterexample):
            case IncompleteCheck() as check:
                found[result.path] = check
            case PropertyViolation():
                pass
    return found


async def run_prover(
    folder: Path,
    args: list[str],
    tool_call_id: str,
    prover_opts: ProverOptions,
    callbacks: ProverCallbacks,
    cex: CexHandler | None,
    env: Mapping[str, str] = {},
) -> ProverReport | ProverFailure:
    """Execute the Certora prover and return structured results.

    ``env`` is set for the CLI on top of this process's environment.

    ``cex`` analyzes a violated rule. None reports the status and the
    counterexample dump, with no analysis.
    """
    job = await submit_prover_job(folder, args, prover_opts, callbacks, env)
    if not isinstance(job, SubmittedJob):
        return job
    return await collect_prover_results(job, tool_call_id, prover_opts, callbacks, cex)


@dataclass(frozen=True)
class SubmittedJob:
    """A job certoraRun accepted. On the cloud path nothing has been waited for yet."""

    link: str
    is_local_link: bool
    #: certoraRun's output from the submission. Empty for a job known only by its link.
    stdout: str = ""
    #: The submission's wall-clock, which is the run time of a local job.
    local_runtime_ms: int = 0


async def submit_prover_job(
    folder: Path,
    args: list[str],
    prover_opts: ProverOptions,
    callbacks: ProverCallbacks,
    env: Mapping[str, str] = {},
) -> SubmittedJob | RunFailed:
    """Run certoraRun up to the job link. ``env`` as for :func:`run_prover`."""

    # 1. Build effective args.
    effective_args = args + prover_opts.cli_args()
    # On the cloud path we poll for results ourselves (step 7), so certoraRun must submit and return
    # the link rather than block on the verdict. certoraRun force-enables wait_for_results when it
    # detects GITHUB_ACTION in the environment, which would deadlock against that polling — pin it off.
    if prover_opts.cloud and "--wait_for_results" not in effective_args:
        effective_args = effective_args + ["--wait_for_results", "none"]

    # 2. Notify callback
    await callbacks.on_prover_run(effective_args)
    # Wall-clock of the prover subprocess. For LOCAL this IS the run time (certoraRun runs
    # the prover and blocks until done; local runs aren't queued). For cloud the subprocess
    # only submits and returns, so this isn't used — cloud runtime comes from the job's
    # execution window (see cloud_results / _job_runtime_ms).
    _t0 = time.perf_counter()
    # The same bound the result poller uses (step 7): whatever the run is allowed
    # to take, plus slack. It is a backstop against a wedged local phase, not a
    # budget -- a healthy cloud submit finishes in minutes.
    subprocess_timeout = prover_opts.runtime_bound + 5 * 60
    try:
        run_result, stdout = await run_prover_inner(
            folder,
            effective_args,
            lambda ret_code, stdout, stderr: _logger.error("Process failed %d\nstdout:%s\nstderr:%s", ret_code, stdout, stderr),
            callbacks.on_stdout_line,
            subprocess_timeout,
            prover_opts.app,
            env,
        )
    except ProverSubprocessTimeout as e:
        # Returned rather than raised: the agent reads this as a tool result and
        # can retry or change approach, which beats stalling the run.
        _logger.error("Prover subprocess timed out: %s", e)
        return RunFailed(
            f"The prover did not finish within {subprocess_timeout:.0f}s and was "
            f"terminated. This is an infrastructure failure, not a problem with "
            f"the specification: the local build or type-check phase stopped "
            f"responding. Retrying may succeed."
        )
    local_runtime_ms = int((time.perf_counter() - _t0) * 1000)
    if isinstance(run_result, str):
        return RunFailed(run_result)

    if run_result is None or (run_result["sort"] == "success" and run_result["link"] is None):
        _logger.warning("Prover failed: %s", run_result)
        return RunFailed(f"Prover did not produce results.\nstdout:\n{stdout}")

    if run_result["sort"] == "failure":
        _logger.info("Prover run failed: %s", run_result['exc_str'])
        return RunFailed(f"Certora prover raised exception: {run_result['exc_str']}\nstdout:\n{stdout}")

    assert run_result is not None and run_result["sort"] == "success" and run_result["link"] is not None

    await callbacks.on_prover_link(run_result["link"])
    return SubmittedJob(
        link=run_result["link"],
        is_local_link=run_result["is_local_link"],
        stdout=stdout,
        local_runtime_ms=local_runtime_ms,
    )


async def collect_prover_results(
    job: SubmittedJob,
    tool_call_id: str,
    prover_opts: ProverOptions,
    callbacks: ProverCallbacks,
    cex: CexHandler | None,
) -> ProverReport | ProverFailure:
    """Wait for a submitted job's verdicts, then parse and report them."""
    stdout = job.stdout
    # 7. Result retrieval: cloud vs local
    if prover_opts.cloud:
        results_cm = cloud_results(
            job.link,
            poll_callback=callbacks.on_cloud_poll,
            poll_timeout=prover_opts.runtime_bound + 5 * 60,
        )
    else:
        if not job.is_local_link:
            return RunFailed(f"Prover did not produce local results.\nstdout:\n{stdout}")
        results_cm = _local_results(Path(job.link), job.local_runtime_ms)

    # 8. Parse results + run analysis. Both happen inside ``results_cm`` so
    # the report directory (which contains ``inputs/.certora_sources`` —
    # the source files actually compiled into this verification problem)
    # stays alive for the analyzer to read. Cloud runs unzip into a tmpdir
    # whose lifetime is bound to ``cloud_results``; local runs hand back
    # a stable path. Either way the analyzer must complete before the
    # context manager exits. ``runtime_ms`` is the prover's queue-free run
    # time, sourced by each context manager (cloud job window / local
    # subprocess wall-clock).
    try:
        async with results_cm as fetched:
            emv_path = fetched.root
            runtime_ms = fetched.runtime_ms
            parsed = read_and_format_run_result(emv_path, prover_opts.app)

            if isinstance(parsed, str):
                return RunFailed(f"Failed to parse prover results: {parsed}")
            alerts = fetched.alerts
            incomplete = _incomplete(parsed)

            # 9. Notify runtime + prover_result callbacks
            if runtime_ms is not None:
                await callbacks.on_prover_runtime(runtime_ms)
            await callbacks.on_prover_result(parsed)

            all_results = list(parsed.values())

            # 10. Render a violated run while the report directory is alive. A
            # handler reads source from it and owns the per-rule events and
            # any records it stores. With no handler the status is already
            # on the results. ``emv_path`` is that directory;
            # a handler that reads source narrows to
            # ``emv_path / "inputs" / ".certora_sources"``.
            if any(r.status == "VIOLATED" for r in all_results):
                result_str = (
                    _report_without_analysis(all_results)
                    if cex is None
                    else await cex.analyze(all_results, tool_call_id, callbacks, emv_path)
                )
            else:
                result_str = load_jinja_template(
                    "rule_feedback.j2",
                    rule_entries=[(r, None) for r in all_results],
                    diagnoses=[],
                )
            statistics = _timeout_statistics(all_results, emv_path / "Reports" / "treeView")
            if (stuck := _stuck_note(statistics)) is not None:
                result_str = f"{result_str}\n\n{stuck}"
            if fetched.halted:
                result_str = f"{_HALTED_NOTE}\n\n{result_str}"
    except CloudJobError as exc:
        return JobFailed(exc.status, exc.link, exc.alerts)
    except CloudResultsUnavailable as exc:
        # Returned rather than raised, like the subprocess timeout: raising ends the whole
        # formalization over a read the next submission will very likely complete.
        _logger.error("Cloud job results unavailable: %s", exc)
        return ResultsUnavailable(exc.link, str(exc.cause))

    prover_report: dict[str, bool] = {}
    for i in parsed.values():
        rule_name = i.path.rule
        if rule_name in prover_report and not prover_report[rule_name]:
            continue
        prover_report[rule_name] = i.status == "VERIFIED"

    raw_rule_results : dict[RulePath, StatusCodes] = {
        k.path: k.status for k in parsed.values()
    }

    return ProverReport(
        raw_rule_status=raw_rule_results,
        alerts=alerts,
        incomplete=incomplete,
        errors={r.path: r.messages for r in parsed.values() if r.status == "ERROR"},
        statistics=statistics,
        halted=fetched.halted,
        result_str=result_str,
        link=job.link,
        certora_run_stdout=stdout,
    )
