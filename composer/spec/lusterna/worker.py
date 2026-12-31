"""The process that does a Lusterna run's work: ``python -m composer.spec.lusterna.worker``.

It runs Lusterna one stage at a time. What Lusterna says it proved is not taken from it: after the
last stage the Lean project is rebuilt from scratch, and Lean is asked about each theorem.
"""

import json
import os
import re
import shutil
import signal
import sys
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from types import FrameType
from typing import Any, cast

from composer.spec.lusterna.audit import (
    AXIOMS_PROGRAM,
    HOLE,
    STANDARD_AXIOMS,
    altered_files,
    module_of,
    read_axioms,
    replay_command,
    statement_of,
)
from composer.spec.lusterna.process import Exited, TimedOut, lusterna_environment, run
from composer.spec.lusterna.run import (
    Audited,
    AwaitingReview,
    Formalized,
    Halt,
    Halted,
    Interrupted,
    LusternaRun,
    NotStated,
    Open,
    Outcome,
    OutOfBudget,
    Proved,
    Refuted,
    Rewrite,
    RunState,
    Stage,
    Stated,
    Statement,
    Working,
)
from composer.spec.lusterna.workspace import SymlinkInOutput, Workspace

#: Seconds one command of the audit may take.
_AUDIT_COMMAND_LIMIT = 45 * 60


class _StageHalted(Exception):
    def __init__(self, halt: Halt) -> None:
        self.halt = halt


class _StopRequested(BaseException):
    """The run was told to stop."""


def stage_cost(stage: Stage, output: str, *, cap: float, finished: bool) -> float:
    """What ``stage`` cost in all, from the log it wrote. Its cap when the log does not settle that.

    The log states the spend after each attempt, so one that was cut off is missing from it.
    """
    stated = re.findall(rf"\b{re.escape(stage)}\] stage spent ([\d.]+)/", output)
    if stated and (finished or "budget exhausted" in output):
        return float(stated[-1])
    if f"{stage}] starting attempt" not in output:
        return 0.0
    return cap


def read_formalized(
    submission: Mapping[str, Any], sources: Mapping[str, str], count: int
) -> list[Formalized]:
    """What became of each of ``count`` claims, from the account the formalize stage left."""
    account = submission.get("property_status", {})
    found: list[Formalized] = []
    for number in range(1, count + 1):
        match account.get(str(number)):
            case {"Formalized": {"file": str(file), "theorems": [*theorems]}} if (
                theorems and file in sources
            ):
                found.append(Stated(
                    file=file,
                    statements=[
                        Statement(theorem=str(t), text=statement_of(sources[file], str(t)))
                        for t in theorems
                    ],
                ))
            case None:
                found.append(NotStated(why="Lusterna gave no account of it."))
            case status:
                found.append(NotStated(why=json.dumps(status)))
    return found


def outcome_of(axioms: frozenset[str] | None, account: Any) -> Outcome:
    """What is known of a theorem that rests on ``axioms``.

    ``account`` is Lusterna's entry for it. It explains a missing proof and never makes one.
    """
    if axioms is None:
        return Open(reason="The compiled file has no such theorem.")
    if HOLE not in axioms:
        return Proved(assumptions=sorted(axioms - STANDARD_AXIOMS))
    match account:
        case {"Refuted": {"reason": str(argument)}}:
            return Refuted(argument=argument)
        case {"Open": {"reason": str(reason)}}:
            return Open(reason=reason)
        case _:
            return Open(reason="The proof was not finished.")


class _LeanRejected(Exception):
    """A command of the audit did not succeed, so nothing it was asked about counts."""

    def __init__(self, failure: str, output: str) -> None:
        said = " ".join(line.strip() for line in output.strip().splitlines()[-5:])
        super().__init__(f"{failure}: {said}" if said else f"{failure}.")


@dataclass
class _Audit:
    """Asking Lean about the theorems of a workspace."""

    workspace: Workspace
    log: Path
    #: Holds the program that lists axioms. Outside the workspace, which the proofs can write to.
    directory: Path
    sources: Mapping[str, str]
    #: The modules the kernel has accepted.
    _replayed: set[str] = field(default_factory=set, init=False)

    def settle(self, stated: Stated, account: Mapping[str, Any]) -> dict[str, Outcome]:
        theorems = [s.theorem for s in stated.statements]
        try:
            axioms = self._axioms(module_of(stated.file), theorems)
        except _LeanRejected as rejected:
            return {t: Open(reason=str(rejected)) for t in theorems}
        return {t: outcome_of(axioms.get(t), account.get(t)) for t in theorems}

    def _axioms(self, module: str, theorems: Sequence[str]) -> Mapping[str, frozenset[str]]:
        """The axioms under each of ``theorems``, once the kernel has accepted what they rest on."""
        self._lean("The file with the proof does not build", "lake", "build", module)
        program = self.directory / "Axioms.lean"
        program.write_text(AXIOMS_PROGRAM)
        unread = "The axioms of the proof could not be read"
        output = self._lean(
            unread, "lake", "env", "lean", "--run", str(program), module, *theorems
        )
        if (compiled := read_axioms(output)) is None:
            raise _LeanRejected(unread, output)
        own = {module_of(f) for f in self.sources if f.endswith(".lean")}
        for used in {*own.intersection(compiled.imports), module} - self._replayed:
            self._lean(
                f"Lean's kernel did not accept `{used}` when it was replayed",
                "lake", "env", *replay_command(used),
            )
            self._replayed.add(used)
        return compiled.axioms

    def _lean(self, failure: str, *command: str) -> str:
        """The output of ``command``. Raises :class:`_LeanRejected` when it does not succeed."""
        lean = self.workspace.lean
        ended = run(
            [*confinement(lean), *command],
            cwd=lean, log=self.log, env=lusterna_environment(os.environ),
            limit=_AUDIT_COMMAND_LIMIT,
        )
        match ended:
            case Exited(code=0, output=output):
                return output
            case Exited(output=output):
                raise _LeanRejected(failure, output)
            case TimedOut():
                raise _LeanRejected(failure, "it took too long")


def confinement(writable: Path) -> list[str]:
    """What runs a command with no network and nothing to write but ``writable``.

    Compiling a Lean file runs what is in it, and an agent wrote these. Nothing where bubblewrap
    does not exist: there Lusterna's own builds have already run them the same way.
    """
    if sys.platform != "linux" or shutil.which("bwrap") is None:
        return []
    return [
        "bwrap", "--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc",
        "--bind", str(writable), str(writable), "--setenv", "TMPDIR", "/dev/shm",
        "--unshare-user", "--unshare-net", "--unshare-pid", "--die-with-parent",
        "--chdir", str(writable), "--",
    ]


@dataclass
class Worker:
    run: LusternaRun
    state: RunState

    def work(self, stages: Sequence[Stage]) -> None:
        try:
            for stage in stages:
                if stage not in self.state.completed:
                    self._stage(stage)
        except _StageHalted as halted:
            # Proofs finished before the stage was cut off are still there.
            if halted.halt.stage == "prove":
                self._audit(halted.halt)
            else:
                self._enter(Halted(halt=halted.halt))
            return
        if "prove" in stages:
            self._audit(None)
        else:
            self._enter(AwaitingReview())

    def _enter(self, phase: Working | AwaitingReview | Halted | Audited) -> None:
        self.state.phase = phase
        self.run.write(self.state)

    def _stage(self, stage: Stage) -> None:
        workspace = self.run.workspace(self.state)
        cap = self.state.allowance(stage)
        if cap <= 0:
            raise _StageHalted(OutOfBudget(stage=stage))
        # Until its log is read, the stage may have cost all it is allowed.
        earlier = self.state.spent.get(stage, 0.0)
        self.state.spent[stage] = cap
        self._enter(Working(step=stage, since=time.time()))
        ended = run(
            [
                "lusterna", "--yes", "--crate-root", str(self.state.crate),
                "--stage-max-budget", f"{cap:.2f}", "--stop-after", stage,
                "continue" if workspace.started else "run",
            ],
            cwd=workspace.root, log=self.run.log, env=lusterna_environment(os.environ),
            limit=self.state.stage_minutes * 60,
        )
        finished = isinstance(ended, Exited) and ended.code == 0
        # A stage that ended before it began an attempt added nothing to what it had cost.
        self.state.spent[stage] = max(
            earlier, stage_cost(stage, ended.output, cap=cap, finished=finished)
        )
        match ended:
            case Exited(code=0):
                self._read(stage, workspace)
                self.state.completed.append(stage)
            case TimedOut():
                raise _StageHalted(Interrupted(
                    stage=stage,
                    reason=f"It ran past its limit of {self.state.stage_minutes:g} minutes.",
                ))
            case Exited(output=output) if "budget exhausted" in output:
                raise _StageHalted(OutOfBudget(stage=stage))
            case Exited(code=code, output=output):
                last = "\n".join(output.splitlines()[-15:])
                raise _StageHalted(Interrupted(
                    stage=stage, reason=f"Lusterna exited with code {code}:\n{last}"
                ))

    def _read(self, stage: Stage, workspace: Workspace) -> None:
        """Take what the finished ``stage`` produced out of the workspace."""
        if stage == "translate":
            account = workspace.submission("translate") or {}
            self.state.rewrites = [
                Rewrite(file=c["file"], items=c["items"], account=c["replaced"])
                for c in account.get("rust_changes", [])
            ]
        if stage == "formalize":
            sources = workspace.lean_sources()
            self.run.keep_sources("reviewed", sources)
            self.state.formalized = read_formalized(
                workspace.submission("formalize") or {}, sources, len(self.state.claims)
            )

    def _audit(self, halt: Halt | None) -> None:
        self._enter(Working(step="audit", since=time.time()))
        workspace = self.run.workspace(self.state)
        try:
            outcomes = self._outcomes(workspace)
            workspace.deliver(
                self.run.deliverables,
                shipped=self.run.kept_sources("shipped"), logs=[self.run.log],
            )
        except SymlinkInOutput as refused:
            outcomes = self._all_open(f"What Lusterna left could not be read safely: {refused}.")
        self._enter(Audited(outcomes=outcomes, halt=halt))
        self.run.deliverables.mkdir(parents=True, exist_ok=True)
        (self.run.deliverables / "results.json").write_text(self.state.model_dump_json(indent=2))

    def _stated(self) -> list[Stated]:
        return [f for f in self.state.formalized if isinstance(f, Stated)]

    def _all_open(self, reason: str) -> dict[str, Outcome]:
        return {
            s.theorem: Open(reason=reason) for stated in self._stated() for s in stated.statements
        }

    def _outcomes(self, workspace: Workspace) -> dict[str, Outcome]:
        proved = workspace.lean_sources()
        altered = set(altered_files(self.run.kept_sources("reviewed"), proved))
        if shared := sorted(altered - {s.file for s in self._stated()}):
            return self._all_open(
                f"The proofs changed files the statements depend on: {', '.join(shared)}."
            )
        account = (workspace.submission("prove") or {}).get("theorems", {})
        workspace.discard_lean_build()
        audit = _Audit(workspace, self.run.log, self.run.directory, proved)
        outcomes: dict[str, Outcome] = {}
        for stated in self._stated():
            if stated.file in altered:
                outcomes |= {
                    s.theorem: Open(reason="Its file was changed in a way that can change what it says.")
                    for s in stated.statements
                }
            else:
                outcomes |= audit.settle(stated, account)
        return outcomes


def _on_stop(_signal: int, _frame: FrameType | None) -> None:
    # Ending the commands takes a moment, which a second request must not cut short.
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    raise _StopRequested


def main(argv: Sequence[str]) -> int:
    directory, *stages = argv
    signal.signal(signal.SIGTERM, _on_stop)
    run_ = LusternaRun(Path(directory))
    worker = Worker(run_, run_.read())
    try:
        worker.work(cast(list[Stage], stages))
    except _StopRequested:
        if isinstance(phase := worker.state.phase, Working):
            halt = Interrupted(stage=phase.stage, reason="It was told to stop.")
            worker.state.phase = Halted(halt=halt)
            run_.write(worker.state)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
