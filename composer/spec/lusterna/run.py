"""A Lusterna run as the skill sees it: what it was given, how far it got, and how to go on.

A run takes an hour or more, so its work is done by a process of its own (:mod:`.worker`). The run's
directory is all the two share. The worker holds a lock for as long as it lives, so a run whose
worker died is told from one that is being worked on.
"""

import fcntl
import hashlib
import json
import os
import signal
import subprocess
import sys
import time
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from composer.layout import CERTORA_DIR
from composer.spec.gen_types import CVLR_INTERNAL_DIR
from composer.spec.lusterna.workspace import Workspace

#: One directory per run, relative to the cargo workspace.
RUNS_DIR = CVLR_INTERNAL_DIR / "lusterna"
#: Where what a run produced is copied for the reader, one directory per run.
DELIVERABLES_DIR = CERTORA_DIR / "lusterna"

type Stage = Literal["pre-translate", "translate", "formalize", "prove"]

#: What the run does before the statements are reviewed.
STATING: tuple[Stage, ...] = ("pre-translate", "translate", "formalize")
PROVING: tuple[Stage, ...] = ("prove",)

#: The most each part may take of a run's budget. What a part leaves goes to the proofs.
_TRANSLATE_SHARE = 0.45
_FORMALIZE_SHARE = 0.2

#: Seconds a worker has to end its commands after it is told to stop.
_STOP_GRACE = 40

type NonEmpty = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]


class _Record(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class Claim(_Record):
    """What some functions decide of a property."""

    title: NonEmpty
    #: The property's description, word for word.
    property: NonEmpty
    claim: NonEmpty
    #: By path from the crate root, ``crate::math::mul_div``.
    functions: Annotated[list[NonEmpty], Field(min_length=1)]
    #: What the property says that the claim does not.
    left_out: NonEmpty


class Claims(_Record):
    claims: Annotated[list[Claim], Field(min_length=1)]


class OutOfBudget(_Record):
    """The stage spent all it was allowed."""

    kind: Literal["out_of_budget"] = "out_of_budget"
    stage: Stage


class Interrupted(_Record):
    kind: Literal["interrupted"] = "interrupted"
    stage: Stage
    reason: str


type Halt = Annotated[OutOfBudget | Interrupted, Field(discriminator="kind")]


class Statement(_Record):
    theorem: str
    #: The text of the statement. None when it could not be found in the file.
    text: str | None


class Stated(_Record):
    """The theorems written for a claim."""

    kind: Literal["stated"] = "stated"
    #: Relative to the Lean project.
    file: str
    statements: list[Statement]


class NotStated(_Record):
    kind: Literal["not_stated"] = "not_stated"
    #: What Lusterna reported in place of theorems.
    why: str


type Formalized = Annotated[Stated | NotStated, Field(discriminator="kind")]


class Proved(_Record):
    """Lean accepts the proof, which rests on ``assumptions`` beside Lean's own axioms."""

    kind: Literal["proved"] = "proved"
    assumptions: list[str]


class Refuted(_Record):
    """Lusterna argues that the theorem is false. Nothing has checked the argument."""

    kind: Literal["refuted"] = "refuted"
    argument: str


class Open(_Record):
    kind: Literal["open"] = "open"
    reason: str


type Outcome = Annotated[Proved | Refuted | Open, Field(discriminator="kind")]


class Rewrite(_Record):
    """Rust that Lusterna replaced to be able to translate it."""

    file: str
    items: list[str]
    account: str


class Ready(_Record):
    """Nothing has been done, or a stage ended and the next has not begun."""

    kind: Literal["ready"] = "ready"


class Working(_Record):
    kind: Literal["working"] = "working"
    #: What the worker is on. The audit follows the last stage.
    step: Stage | Literal["audit"]
    #: Seconds since the epoch.
    since: float

    @property
    def stage(self) -> Stage:
        """The stage to go on with when the work is cut off."""
        return "prove" if self.step == "audit" else self.step


class AwaitingReview(_Record):
    """The claims are stated, and nothing is proved."""

    kind: Literal["awaiting_review"] = "awaiting_review"


class Halted(_Record):
    kind: Literal["halted"] = "halted"
    halt: Halt


class Audited(_Record):
    """The proofs there are have been checked."""

    kind: Literal["audited"] = "audited"
    #: By theorem.
    outcomes: dict[str, Outcome]
    #: Why proving stopped early, when it did.
    halt: Halt | None


type Phase = Annotated[
    Ready | Working | AwaitingReview | Halted | Audited, Field(discriminator="kind")
]


class RunState(BaseModel):
    model_config = ConfigDict(extra="forbid")

    workspace: Path
    #: The verified crate, relative to :attr:`workspace`.
    crate: PurePosixPath
    #: Dollars Lusterna may spend on the run.
    budget: float
    #: The longest one stage may take.
    stage_minutes: float
    claims: list[Claim]
    phase: Phase = Ready()
    completed: list[Stage] = []
    #: What each stage cost. An upper bound for one that was cut off.
    spent: dict[Stage, float] = {}
    #: One for each claim, in order. Empty until the claims are stated.
    formalized: list[Formalized] = []
    rewrites: list[Rewrite] = []

    @property
    def total_spent(self) -> float:
        return sum(self.spent.values())

    def allowance(self, stage: Stage) -> float:
        """The most ``stage`` may cost in all, what it has already cost included."""

        def but(*stages: Stage) -> float:
            return sum(self.spent.get(s, 0.0) for s in stages)

        match stage:
            case "pre-translate":
                return self.budget * _TRANSLATE_SHARE - but("translate")
            case "translate":
                return self.budget * _TRANSLATE_SHARE - but("pre-translate")
            case "formalize":
                return self.budget * _FORMALIZE_SHARE
            case "prove":
                return self.budget - but(*STATING)


class RunRefused(RuntimeError):
    """The run cannot be started or continued as asked. The message says why."""


@dataclass(frozen=True)
class LusternaRun:
    """One run, by its directory."""

    directory: Path

    @classmethod
    def find(cls, project_root: Path, name: str) -> "LusternaRun":
        """Run ``name`` of the project. Its directory is in the cargo workspace, which may be above
        ``project_root``."""
        for directory in (project_root, *project_root.parents):
            run = cls(directory / RUNS_DIR / name)
            if run._state.is_file():
                return run
        raise RunRefused(f"there is no Lusterna run named {name!r}")

    @property
    def name(self) -> str:
        return self.directory.name

    @property
    def _state(self) -> Path:
        return self.directory / "state.json"

    @property
    def log(self) -> Path:
        """What Lusterna printed, and the commands of the audit."""
        return self.directory / "lusterna.log"

    @property
    def worker_log(self) -> Path:
        return self.directory / "worker.log"

    @property
    def deliverables(self) -> Path:
        project = self.directory.parents[len(RUNS_DIR.parts)]
        return project / DELIVERABLES_DIR / self.name

    @property
    def _lock(self) -> Path:
        return self.directory / "worker.lock"

    def read(self) -> RunState:
        return RunState.model_validate_json(self._state.read_text())

    def write(self, state: RunState) -> None:
        _replace(self._state, state.model_dump_json(indent=2))

    def workspace(self, state: RunState) -> Workspace:
        return Workspace(state.workspace, state.crate)

    def keep_sources(self, name: Literal["shipped", "reviewed"], sources: dict[str, str]) -> None:
        """Keep the text of some files of the workspace, where Lusterna's agents do not work."""
        _replace(self.directory / f"{name}.json", json.dumps(sources))

    def kept_sources(self, name: Literal["shipped", "reviewed"]) -> dict[str, str]:
        return json.loads((self.directory / f"{name}.json").read_text())

    def is_worked_on(self) -> bool:
        if not self._lock.exists():
            return False
        with self._lock.open("rb") as lock:
            return not _try_lock(lock.fileno())

    def observed(self) -> RunState:
        """The run's state, with a worker that died told from one that is at work."""
        alive = self.is_worked_on()
        state = self.read()
        if alive or not isinstance(state.phase, Working):
            return state
        halt = Interrupted(
            stage=state.phase.stage, reason=f"The process doing the work ended. See {self.worker_log}."
        )
        return state.model_copy(update={"phase": Halted(halt=halt)})

    def launch(self, stages: Sequence[Stage]) -> None:
        """Work through ``stages`` in a process that outlives this one."""
        with self._lock.open("a+") as lock, self.worker_log.open("ab") as log:
            if not _try_lock(lock.fileno()):
                raise RunRefused(f"run {self.name!r} is already being worked on")
            state = self.read()
            state.phase = Working(step=stages[0], since=time.time())
            self.write(state)
            # The worker inherits the lock, so there is no moment at which nobody holds it.
            worker = subprocess.Popen(
                [sys.executable, "-m", "composer.spec.lusterna.worker", str(self.directory), *stages],
                stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                start_new_session=True, pass_fds=(lock.fileno(),),
            )
            lock.truncate(0)
            lock.write(str(worker.pid))

    def stop(self) -> bool:
        """End the work under way, and with it all spending. False when there was none."""
        if not self.is_worked_on():
            return False
        os.kill(int(self._lock.read_text()), signal.SIGTERM)
        deadline = time.monotonic() + _STOP_GRACE
        while self.is_worked_on():
            if time.monotonic() > deadline:
                raise RunRefused(f"run {self.name!r} did not stop; see {self.worker_log}")
            time.sleep(0.2)
        return True

    def wait(self, seconds: float) -> RunState:
        """The run's state once nobody works on it, or after ``seconds``."""
        deadline = time.monotonic() + seconds
        while self.is_worked_on() and (left := deadline - time.monotonic()) > 0:
            time.sleep(min(1.0, left))
        return self.observed()


def new_workspace_path(workspace_root: Path, name: str) -> Path:
    """Where run ``name`` of the project at ``workspace_root`` gets its copy of the program.

    Outside the project: cargo and Lusterna's agents both look for files in the directories above
    the one they work in, and would find the project itself there.
    """
    cache = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache")
    project = hashlib.sha256(str(workspace_root).encode()).hexdigest()[:12]
    return cache / "certora" / "lusterna" / f"{workspace_root.name}-{project}" / name


def _try_lock(fd: int) -> bool:
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return False
    return True


def _replace(path: Path, text: str) -> None:
    staged = path.with_name(path.name + ".partial")
    staged.write_text(text)
    staged.replace(path)
