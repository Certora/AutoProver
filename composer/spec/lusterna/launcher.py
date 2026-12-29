"""Running Lusterna's tools on a workspace.

Lusterna needs an OCaml, a Lean and a Rust toolchain, and some of its agents run commands with no
sandbox of their own. So a run never starts it directly. The operator names a launcher, a program
that runs one command in an isolated environment that has the tools:

    <launcher> <workspace> <command> [argument ...]

The command's working directory is the workspace, which it may write, and every path it is given is
relative to that. The launcher passes on the output and the exit code, supplies the credentials
Lusterna's agents need, and stops the command when it is itself terminated.
"""

import asyncio
import logging
from dataclasses import dataclass
from pathlib import Path

_log = logging.getLogger(__name__)

#: Seconds a terminated launcher has to stop its command.
_GRACE = 30


@dataclass(frozen=True)
class Exited:
    code: int
    output: str


@dataclass(frozen=True)
class Stopped:
    """The command was terminated before it finished."""

    output: str


@dataclass(frozen=True)
class Launcher:
    program: Path

    async def run(
        self, workspace: Path, *command: str, log: Path, stop: asyncio.Event | None = None
    ) -> Exited | Stopped:
        """Run ``command`` in ``workspace``, appending its output to ``log``.

        The command is terminated when ``stop`` is set, and when the caller is cancelled.
        """
        log.parent.mkdir(parents=True, exist_ok=True)
        with log.open("ab") as sink:
            start = sink.tell()
            process = await asyncio.create_subprocess_exec(
                str(self.program), str(workspace), *command,
                stdin=asyncio.subprocess.DEVNULL, stdout=sink, stderr=asyncio.subprocess.STDOUT,
            )
            exited = asyncio.create_task(process.wait())
            stopping = None if stop is None else asyncio.create_task(stop.wait())
            try:
                await asyncio.wait(
                    [t for t in (exited, stopping) if t is not None],
                    return_when=asyncio.FIRST_COMPLETED,
                )
                if not exited.done():
                    await _terminate(process)
                    return Stopped(_read_from(log, start))
            except asyncio.CancelledError:
                await _terminate(process)
                raise
            finally:
                exited.cancel()
                if stopping is not None:
                    stopping.cancel()
        assert process.returncode is not None
        return Exited(process.returncode, _read_from(log, start))


def _read_from(log: Path, start: int) -> str:
    with log.open("rb") as f:
        f.seek(start)
        return f.read().decode(errors="replace")


async def _terminate(process: asyncio.subprocess.Process) -> None:
    if process.returncode is not None:
        return
    process.terminate()
    try:
        await asyncio.wait_for(process.wait(), _GRACE)
    except TimeoutError:
        _log.warning("the lusterna launcher ignored SIGTERM for %d s and was killed", _GRACE)
        process.kill()
        await process.wait()
