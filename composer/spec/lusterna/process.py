"""Running Lusterna's commands, and ending them.

Lusterna handles no signal, and it starts its agents and builds as processes that outlive it. An
agent left behind goes on working and goes on being billed. So a command is ended together with
every process under it.
"""

import os
import signal
import subprocess
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

#: Seconds the processes have to end after they are asked to.
_GRACE = 10

#: Variables of the Claude Code session around this command that Lusterna's own ``claude`` needs:
#: how to log in, and where its settings are.
_KEPT_CLAUDE_VARIABLES = (
    "CLAUDE_CONFIG_DIR",
    "CLAUDE_CODE_OAUTH_TOKEN",
    "CLAUDE_CODE_USE_",
    "CLAUDE_CODE_SKIP_",
)


@dataclass(frozen=True)
class Exited:
    code: int
    output: str


@dataclass(frozen=True)
class TimedOut:
    """The command was ended because it ran past its limit."""

    output: str


def lusterna_environment(environ: Mapping[str, str]) -> dict[str, str]:
    """The environment to run Lusterna in.

    What identifies the Claude Code session that started this command is left out: ``claude`` would
    take itself for a part of that session. So is the Prover's key, which Lusterna has no use for.
    """
    kept = {
        name: value
        for name, value in environ.items()
        if name != "CERTORAKEY"
        and (not name.startswith("CLAUDE") or name.startswith(_KEPT_CLAUDE_VARIABLES))
    }
    return kept | {"RUST_LOG": "info"}


def run(
    command: Sequence[str], *, cwd: Path, log: Path, env: Mapping[str, str], limit: float
) -> Exited | TimedOut:
    """Run ``command``, appending its output to ``log``, for at most ``limit`` seconds.

    Whatever ends the wait, an exception included, no process of the command is left running.
    """
    with log.open("ab") as sink:
        start = sink.tell()
        process = subprocess.Popen(
            command, cwd=cwd, env=env,
            stdin=subprocess.DEVNULL, stdout=sink, stderr=subprocess.STDOUT,
        )
        try:
            code = process.wait(limit)
        except subprocess.TimeoutExpired:
            _end_tree(process)
            return TimedOut(_read_from(log, start))
        except BaseException:
            _end_tree(process)
            raise
    return Exited(code, _read_from(log, start))


def _read_from(log: Path, start: int) -> str:
    with log.open("rb") as f:
        f.seek(start)
        return f.read().decode(errors="replace")


@dataclass(frozen=True)
class _Process:
    pid: int
    #: Tells the process from a later one with the same number.
    started: str


def _descendants(root: int) -> list[_Process]:
    """The processes under ``root``, itself excluded."""
    listing = subprocess.run(
        ["ps", "-A", "-o", "pid=,ppid=,lstart="], capture_output=True, text=True, check=True
    ).stdout
    children: dict[int, list[_Process]] = {}
    for line in listing.splitlines():
        pid, parent, started = line.split(maxsplit=2)
        children.setdefault(int(parent), []).append(_Process(int(pid), started))
    found: list[_Process] = []
    waiting = [root]
    while waiting:
        below = children.get(waiting.pop(), [])
        found += below
        waiting += [p.pid for p in below]
    return found


def _still_running(processes: Sequence[_Process]) -> list[_Process]:
    if not processes:
        return []
    listing = subprocess.run(
        ["ps", "-o", "pid=,stat=,lstart=", "-p", ",".join(str(p.pid) for p in processes)],
        capture_output=True, text=True,
    ).stdout
    alive: set[_Process] = set()
    for line in listing.splitlines():
        pid, state, started = line.split(maxsplit=2)
        if not state.startswith("Z"):
            alive.add(_Process(int(pid), started))
    return [p for p in processes if p in alive]


def _end_tree(process: subprocess.Popen[bytes]) -> None:
    # The command goes first, so that it cannot start anything in place of what ends.
    below = _descendants(process.pid)
    process.kill()
    process.wait()
    _signal(below, signal.SIGTERM)
    deadline = time.monotonic() + _GRACE
    while (left := _still_running(below)) and time.monotonic() < deadline:
        time.sleep(0.2)
    _signal(left, signal.SIGKILL)


def _signal(processes: Sequence[_Process], number: signal.Signals) -> None:
    for p in processes:
        try:
            os.kill(p.pid, number)
        except ProcessLookupError:
            pass
