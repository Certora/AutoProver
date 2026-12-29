"""Working on properties with Lusterna while the Prover work goes on.

A unit reports what the Prover did not settle: the rules that timed out in a run, and at its end the
properties it left open. The desk sorts them (:mod:`composer.spec.lusterna.select`) and starts at most
one Lusterna run per unit, for at most :data:`MAX_CLAIMS` properties. Runs go one at a time and share
one budget. Nothing here can fail or delay the unit: reporting returns at once, and an error is
logged and costs the Lean results alone.
"""

import asyncio
import contextvars
import logging
from collections.abc import Callable, Coroutine, Sequence
from dataclasses import dataclass, field
from pathlib import PurePosixPath
from types import TracebackType
from typing import Self

from langchain_core.language_models import BaseChatModel

from composer.spec.lusterna.engine import LeanJob, LusternaEngine
from composer.spec.lusterna.functions import FunctionIndex
from composer.spec.lusterna.select import (
    LeftOpen,
    OpenWork,
    ProverOutlook,
    TimedOutRule,
    choose,
    triage,
)
from composer.spec.source.report.schema import LeanRun
from composer.spec.types import ComponentName, PropertyFormulation, RuleName

_log = logging.getLogger(__name__)

#: Properties one unit may send.
MAX_CLAIMS = 2
#: Dollars below which a run is not worth starting: the translation alone would use them up.
MIN_BUDGET = 10.0


@dataclass(frozen=True)
class Unsettled:
    """What the Prover has not settled of a unit's properties."""

    harness: str
    timed_out: Sequence[TimedOutRule]
    left_open: Sequence[LeftOpen]
    #: The unit's edited copies of program files, by path from the crate's ``src``.
    edited: dict[PurePosixPath, str]


@dataclass
class UnitDesk:
    """One unit's line to the desk."""

    desk: "LusternaDesk"
    component: ComponentName
    slug: str
    properties: Sequence[PropertyFormulation]
    llm: Callable[[], BaseChatModel]
    #: The unit's own context, so that a call made for it is billed to it however it was triggered.
    context: contextvars.Context
    _asked: set[RuleName] = field(default_factory=set, init=False)
    _sent: bool = field(default=False, init=False)
    _turn: asyncio.Lock = field(default_factory=asyncio.Lock, init=False)

    def timed_out(self, work: Unsettled) -> None:
        """The author goes on working on ``work.timed_out``."""
        self.desk.start(self._consider(work, author_done=False), self.context)

    def finished(self, work: Unsettled) -> None:
        """The author has stopped."""
        self.desk.start(self._consider(work, author_done=True), self.context)

    async def _consider(self, work: Unsettled, *, author_done: bool) -> None:
        async with self._turn:
            left_open = [o for o in work.left_open if o.lifted_in_lean]
            unseen = {r.name for r in work.timed_out} - self._asked
            if self._sent or not (unseen or (author_done and left_open)):
                return
            self._asked |= unseen
            report = await triage(
                self.llm(),
                OpenWork(
                    properties=self.properties,
                    harness=work.harness,
                    timed_out=work.timed_out,
                    left_open=left_open,
                    program=self.desk.engine.program,
                    edited=FunctionIndex.of_sources(work.edited),
                ),
            )
            _log.info("lusterna: %s: triage: %s", self.component, report.model_dump_json())
            chosen = [
                c for c in choose(report)
                if author_done or c.candidate.outlook is not ProverOutlook.LIKELY
            ][:MAX_CLAIMS]
            if not chosen:
                return
            self._sent = True
        await self.desk.run(
            LeanJob(self.component, self.slug, chosen, self.properties), self.llm()
        )


class LusternaDesk:
    """The run's Lusterna work. Leaving the context ends whatever is still going."""

    def __init__(self, engine: LusternaEngine, *, budget: float, wait: float) -> None:
        """``budget`` is in dollars, for all runs together. ``wait`` is how many seconds
        :meth:`settle` gives work still going."""
        self.engine = engine
        self._left = budget
        self._wait = wait
        self._units: dict[ComponentName, UnitDesk] = {}
        self._tasks: set[asyncio.Task[None]] = set()
        self._one_at_a_time = asyncio.Lock()
        self._stop = asyncio.Event()
        self.runs: list[LeanRun] = []

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(
        self, kind: type[BaseException] | None, error: BaseException | None, tb: TracebackType | None
    ) -> None:
        for task in self._tasks:
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)

    def unit(
        self,
        component: ComponentName,
        slug: str,
        properties: Sequence[PropertyFormulation],
        llm: Callable[[], BaseChatModel],
    ) -> UnitDesk:
        """The unit's line. First asked for outside any agent's turn: the context of that call is
        the one the unit's work runs in."""
        if (known := self._units.get(component)) is None:
            known = self._units[component] = UnitDesk(
                self, component, slug, properties, llm, contextvars.copy_context()
            )
        return known

    def start(self, work: Coroutine[None, None, None], context: contextvars.Context) -> None:
        task = asyncio.create_task(_logged(work), context=context.copy())
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def run(self, job: LeanJob, llm: BaseChatModel) -> None:
        async with self._one_at_a_time:
            if self._stop.is_set() or self._left < MIN_BUDGET:
                reason = (
                    "The run was over before its turn came."
                    if self._stop.is_set() else "The Lusterna budget was used up."
                )
                self.runs.append(LeanRun(
                    component=job.component, attempts=job.unstated(), ended_early=reason, spent_usd=0.0
                ))
                return
            _log.info(
                "lusterna: %s: starting on %s with $%.2f",
                job.component, [c.title for c in job.chosen], self._left,
            )
            done = await self.engine.run(job, budget=self._left, llm=llm, stop=self._stop)
            self._left -= done.spent_usd
            self.runs.append(done)

    async def settle(self) -> list[LeanRun]:
        """Wait for the work in progress, end it when the wait is over, and return every run."""
        if self._tasks:
            _log.info("lusterna: waiting up to %.0f min for the Lean work", self._wait / 60)
            await asyncio.wait(self._tasks, timeout=self._wait)
        self._stop.set()
        if self._tasks:
            await asyncio.wait(self._tasks)
        return self.runs


async def _logged(work: Coroutine[None, None, None]) -> None:
    try:
        await work
    except Exception:
        _log.exception("lusterna: work for a unit failed")
