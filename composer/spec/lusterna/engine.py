"""One run of Lusterna over the claims chosen for a component.

Lusterna translates the functions to Lean, states each claim as theorems and proves them. Its own
account of the result is not taken: before the first step one reader looks for counterexamples to the
claims, between the last two another compares the statements with them, and afterwards the Lean project is rebuilt from scratch and Lean is asked
what each theorem rests on. A theorem counts as proved only on that answer. Lusterna's refutations
are arguments no tool has checked, and are passed on as that.
"""

import asyncio
import logging
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from functools import cached_property
from pathlib import Path, PurePosixPath
from typing import Any, Literal

from langchain_core.language_models import BaseChatModel

from composer.spec.lusterna.archive import Archive, program_digest
from composer.spec.lusterna.audit import (
    HOLE,
    STANDARD_AXIOMS,
    altered_files,
    axiom_query,
    module_of,
    parse_axioms,
    statement_of,
)
from composer.spec.lusterna.claims import ProposedClaim, check_claims
from composer.spec.lusterna.functions import FunctionIndex, RustFunction
from composer.spec.lusterna.launcher import Exited, Launcher, Stopped
from composer.spec.lusterna.review import ReviewedStatement, StatedProperty, review_statements
from composer.spec.lusterna.select import Chosen
from composer.spec.lusterna.workspace import Workspace
from composer.spec.source.report.schema import (
    LeanAttempt,
    LeanOpen,
    LeanOutcome,
    LeanProved,
    LeanRefuted,
    LeanRun,
    LeanStatement,
    LeanStatementReview,
    RewrittenRust,
)
from composer.spec.types import ComponentName, PropertyFormulation

_log = logging.getLogger(__name__)

type Stage = Literal["translate", "formalize", "prove"]

#: The most each step may take of a run's budget. What a step leaves goes to the proofs.
_TRANSLATE_SHARE = 0.45
_FORMALIZE_SHARE = 0.2
#: Seconds the rebuild and the axiom queries may take together.
_AUDIT_LIMIT = 45 * 60

_PREAMBLE = (
    "This property was written for the whole program by another verification tool, which has not "
    "established it. The first paragraph is the property. The second is the claim to formalize: "
    "what the listed functions decide of the property. State the claim in full, for every input "
    "the functions accept, and add no assumption beyond the inputs being well formed. If it cannot "
    "be stated in full, say in the doc comment of each theorem what is left out."
)


@dataclass(frozen=True)
class LeanJob:
    """The claims to establish for one component."""

    component: ComponentName
    #: The unit's name in paths.
    slug: str
    chosen: Sequence[Chosen]
    properties: Sequence[PropertyFormulation]

    def unstated(self) -> list[LeanAttempt]:
        """The claims, before any of them is stated in Lean."""
        return [
            LeanAttempt(
                property_title=c.title,
                claim=c.candidate.claim,
                doubt=c.doubt,
                left_out=c.candidate.left_out,
                functions=c.candidate.functions,
            )
            for c in self.chosen
        ]

    def description(self, choice: Chosen) -> str:
        return next(p.description for p in self.properties if p.title == choice.title)

    async def checked(self, llm: BaseChatModel, program: FunctionIndex) -> "LeanJob":
        """This job with its claims read for counterexamples. The job as it is when that fails."""
        try:
            verdicts = await check_claims(llm, [
                ProposedClaim.read_from(
                    program, functions_of(c, program),
                    title=c.title, description=self.description(c), claim=c.candidate.claim,
                )
                for c in self.chosen
            ])
        except Exception:
            _log.exception("lusterna: %s: the claims could not be checked", self.component)
            return self
        for title, verdict in verdicts.items():
            _log.info("lusterna: %s: claim for %s: %r", self.component, title, verdict)
        return replace(self, chosen=[c.judged(verdicts[c.title]) for c in self.chosen])


def functions_of(choice: Chosen, program: FunctionIndex) -> list[RustFunction]:
    return [f for path in choice.candidate.functions if (f := program.get(path)) is not None]


def lusterna_spec(job: LeanJob, program: FunctionIndex) -> dict[str, Any]:
    """The input file that states ``job`` to Lusterna. A property's id is its position in the job,
    from 1."""
    entrypoints: dict[str, None] = {}
    properties = []
    for number, choice in enumerate(job.chosen, 1):
        paths = [program.compiler_path(f) for f in functions_of(choice, program)]
        entrypoints |= dict.fromkeys(paths)
        properties.append({
            "id": number,
            "kind": {"Rule": {"fns": [p.removeprefix("crate::") for p in paths]}},
            "title": choice.title,
            "natspec": (
                f"{_PREAMBLE}\n\nProperty: {job.description(choice)}\n\n"
                f"Claim: {choice.candidate.claim}"
            ),
            "locked": True,
        })
    return {"infer": False, "entrypoints": list(entrypoints), "properties": properties}


def stage_spend(stage: Stage, output: str, *, cap: float, finished: bool) -> float:
    """What ``stage`` cost, from the log it wrote. Its cap when the log does not settle that.

    The log states the spend after each attempt, so one that was cut off is missing from it.
    """
    stated = re.findall(rf"\b{stage}\] stage spent ([\d.]+)/", output)
    if stated and (finished or "budget exhausted" in output):
        return float(stated[-1])
    if not finished and f"{stage}] starting attempt" not in output:
        return 0.0
    return cap


@dataclass(frozen=True)
class _Stated:
    """The theorems written for one claim."""

    file: str
    theorems: Sequence[str]


class _EndedEarly(Exception):
    """The run cannot go on. The message is for the report."""


@dataclass
class _Session:
    """A run in progress. What it has established so far is what the report gets."""

    launcher: Launcher
    workspace: Workspace
    job: LeanJob
    program: FunctionIndex
    budget: float
    llm: BaseChatModel
    stop: asyncio.Event
    log: Path
    spent: float = 0.0
    #: By position in the job. A claim that was not stated is absent.
    stated: dict[int, _Stated] = field(default_factory=dict)
    #: The Lean project as the statements were written.
    reviewed: Mapping[str, str] = field(default_factory=dict)
    reviews: Mapping[str, ReviewedStatement] = field(default_factory=dict)
    outcomes: dict[str, LeanOutcome] = field(default_factory=dict)

    async def advance(self) -> None:
        await self._stage("translate", "run", self.budget * _TRANSLATE_SHARE)
        await self._stage("formalize", "continue", self.budget * _FORMALIZE_SHARE)
        await self._read_statements()
        await self._review()
        ended: _EndedEarly | None = None
        try:
            await self._stage("prove", "continue", self.budget - self.spent)
        except _EndedEarly as e:
            # Proofs finished before the stage was cut off are still there.
            ended = e
        await self._audit()
        if ended is not None:
            raise ended

    async def _stage(self, stage: Stage, verb: Literal["run", "continue"], cap: float) -> None:
        if self.stop.is_set():
            raise _EndedEarly(f"The run was over before the `{stage}` step began.")
        ended = await self.launcher.run(
            self.workspace.root,
            "lusterna", "--yes", "--crate-root", str(self.workspace.crate),
            "--stage-max-budget", f"{cap:.2f}", "--stop-after", stage, verb,
            log=self.log, stop=self.stop,
        )
        finished = isinstance(ended, Exited) and ended.code == 0
        self.spent += stage_spend(stage, ended.output, cap=cap, finished=finished)
        _log.info("lusterna: %s: %s ended, $%.2f so far", self.job.component, stage, self.spent)
        match ended:
            case Exited(code=0):
                return
            case Stopped():
                raise _EndedEarly(f"The run was over before the `{stage}` step finished.")
            case Exited(output=output) if "budget exhausted" in output:
                raise _EndedEarly(f"The `{stage}` step used up its budget of ${cap:.2f}.")
            case Exited(code=code):
                raise _EndedEarly(f"The `{stage}` step failed with exit code {code}.")

    async def _read_statements(self) -> None:
        submission = self.workspace.submission("formalize")
        if submission is None:
            raise _EndedEarly("The `formalize` step left no account of the statements.")
        for number, status in submission["property_status"].items():
            match status:
                case {"Formalized": {"file": str(file), "theorems": [*theorems]}}:
                    self.stated[int(number) - 1] = _Stated(file, theorems)
                case _:
                    _log.warning("lusterna: claim %s was not stated: %s", number, status)
        self.reviewed = await asyncio.to_thread(self.workspace.lean_sources)
        if not self.stated:
            raise _EndedEarly("No claim could be stated in Lean.")

    async def _review(self) -> None:
        files = {s.file for s in self.stated.values()}
        try:
            self.reviews = await review_statements(
                self.llm,
                [
                    StatedProperty(
                        title=choice.title,
                        description=self.job.description(choice),
                        claim=choice.candidate.claim,
                        functions=functions_of(choice, self.program),
                        source=self.reviewed[self.stated[at].file],
                        theorems=self.stated[at].theorems,
                    )
                    for at, choice in enumerate(self.job.chosen) if at in self.stated
                ],
                {
                    file: text for file, text in self.reviewed.items()
                    if file.startswith("Spec/") and file not in files
                },
            )
        except Exception:
            _log.exception("lusterna: %s: the statements could not be reviewed", self.job.component)
            return
        if all(r.fidelity == "unfaithful" for r in self.reviews.values()):
            raise _EndedEarly("No statement says what its claim says, so none was proved.")

    async def _audit(self) -> None:
        """Rebuild the Lean project and settle each theorem on what Lean says about it."""
        proved = await asyncio.to_thread(self.workspace.lean_sources)
        altered = set(altered_files(self.reviewed, proved))
        files = {s.file for s in self.stated.values()}
        account = self.workspace.submission("prove") or {}
        agent_said: Mapping[str, Any] = account.get("theorems", {})
        if shared := sorted(altered - files):
            self._leave_open(
                f"The proofs changed files the statements depend on: {', '.join(shared)}."
            )
            return
        await asyncio.to_thread(self.workspace.discard_lean_build)
        try:
            async with asyncio.timeout(_AUDIT_LIMIT):
                for stated in self.stated.values():
                    if stated.file in altered:
                        for theorem in stated.theorems:
                            self.outcomes[theorem] = LeanOpen(
                                reason="The statement was changed after it was reviewed."
                            )
                        continue
                    self.outcomes |= await self._settle(stated, agent_said)
        except TimeoutError:
            self._leave_open("The proofs could not be checked in the time allowed.")

    def _leave_open(self, reason: str) -> None:
        """Record ``reason`` for each theorem that has no outcome yet."""
        for stated in self.stated.values():
            for theorem in stated.theorems:
                self.outcomes.setdefault(theorem, LeanOpen(reason=reason))

    async def _settle(
        self, stated: _Stated, agent_said: Mapping[str, Any]
    ) -> dict[str, LeanOutcome]:
        lean, module = self.workspace.lean, module_of(stated.file)
        built = await self.launcher.run(
            self.workspace.root, "lake", "--dir", str(lean), "build", module, log=self.log
        )
        if not (isinstance(built, Exited) and built.code == 0):
            return {
                t: LeanOpen(reason="The file with the proof does not build.") for t in stated.theorems
            }
        query = lean / "AxiomQuery.lean"
        on_disk = self.workspace.root / query
        on_disk.write_text(axiom_query(module, stated.theorems))
        try:
            answered = await self.launcher.run(
                self.workspace.root, "lake", "--dir", str(lean), "env", "lean", str(query),
                log=self.log,
            )
        finally:
            on_disk.unlink()
        axioms = parse_axioms(answered.output)
        return {t: outcome_of(axioms.get(t), agent_said.get(t)) for t in stated.theorems}

    def attempts(self) -> list[LeanAttempt]:
        return [
            attempt.model_copy(update={
                "statements": [self._statement(stated, t) for t in stated.theorems]
            })
            if (stated := self.stated.get(at)) is not None else attempt
            for at, attempt in enumerate(self.job.unstated())
        ]

    def _statement(self, stated: _Stated, theorem: str) -> LeanStatement:
        review = self.reviews.get(theorem)
        return LeanStatement(
            theorem=theorem,
            text=statement_of(self.reviewed[stated.file], theorem),
            review=(
                None if review is None
                else LeanStatementReview(fidelity=review.fidelity, why=review.why)
            ),
            outcome=self.outcomes.get(theorem, LeanOpen(reason="No proof was attempted.")),
        )

    def rewritten(self) -> list[RewrittenRust]:
        submission = self.workspace.submission("translate") or {}
        return [
            RewrittenRust(file=c["file"], items=c["items"], account=c["replaced"])
            for c in submission.get("rust_changes", [])
        ]


def outcome_of(axioms: frozenset[str] | None, agent_said: Any) -> LeanOutcome:
    """What is known of a theorem that Lean says rests on ``axioms``.

    ``agent_said`` is Lusterna's entry for it. It explains a missing proof and never makes one.
    """
    if axioms is None:
        return LeanOpen(reason="Lean gave no answer about the theorem.")
    if HOLE not in axioms:
        return LeanProved(assumptions=sorted(axioms - STANDARD_AXIOMS))
    match agent_said:
        case {"Refuted": {"reason": str(argument)}}:
            return LeanRefuted(argument=argument)
        case {"Open": {"reason": str(reason)}}:
            return LeanOpen(reason=reason)
        case _:
            return LeanOpen(reason="The proof was not finished.")


@dataclass(frozen=True)
class LusternaEngine:
    """Runs jobs over one program."""

    launcher: Launcher
    #: The project as it was before this backend changed it.
    shipped: Path
    #: The verified crate, relative to :attr:`shipped`.
    crate: PurePosixPath
    #: Top-level modules of the crate that are not the program.
    harness_modules: Sequence[str]
    #: Where each run's workspace and log go.
    work_dir: Path
    #: The project a run's files are delivered to, and the directory for them, relative to it.
    project: Path
    deliverables: PurePosixPath

    @property
    def archive(self) -> Archive:
        return Archive(self.project / self.deliverables)

    @cached_property
    def program_id(self) -> str:
        return program_digest(self.shipped)

    @cached_property
    def program(self) -> FunctionIndex:
        return FunctionIndex.of_crate(
            self.shipped / self.crate / "src", exclude=self.harness_modules
        )

    async def run(
        self, job: LeanJob, *, budget: float, llm: BaseChatModel, stop: asyncio.Event
    ) -> LeanRun:
        """Work through ``job``, spending at most ``budget`` dollars on Lusterna.

        When ``stop`` is set, the step in progress is ended and what is finished is still checked.
        """
        job = await job.checked(llm, self.program)
        name = self.archive.new_directory(job.slug)
        workspace = await asyncio.to_thread(
            Workspace.create,
            self.shipped,
            self.work_dir / name,
            self.crate,
            lusterna_spec(job, self.program),
        )
        session = _Session(
            launcher=self.launcher,
            workspace=workspace,
            job=job,
            program=self.program,
            budget=budget,
            llm=llm,
            stop=stop,
            log=self.work_dir / f"{name}.log",
        )
        ended_early: str | None = None
        try:
            await session.advance()
        except _EndedEarly as e:
            ended_early = str(e)
        except Exception:
            _log.exception("lusterna: %s: the run failed", job.component)
            ended_early = "The run failed on a fault of its own."
        run = LeanRun(
            component=job.component,
            attempts=session.attempts(),
            ended_early=ended_early,
            spent_usd=session.spent,
            rewritten=session.rewritten(),
            artifacts=str(self.deliverables / name),
        )
        try:
            await asyncio.to_thread(workspace.deliver, self.archive.root / name, [session.log])
            self.archive.record(name, self.program_id, run)
        except Exception:
            _log.exception("lusterna: %s: the results could not be written", job.component)
            return run.model_copy(update={"artifacts": None})
        return run
