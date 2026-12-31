"""``certora-cvlr lusterna``: proofs in Lean of what a program's own functions compute.

For a property the Prover does not settle, `Lusterna <https://github.com/Certora/lusterna>`_
translates the functions that decide it to Lean and proves claims about them. These commands do the
mechanical part of a run. Which claims to make, and whether the theorems say what the claims say, is
for the agent running the skill.
"""

import argparse
import re
import sys
import time
from pathlib import Path

from pydantic import ValidationError

from composer.cli.tool_checks import print_checks
from composer.sandbox.config import SandboxConfig
from composer.spec.cvlr.preflight import PreflightFailed
from composer.spec.cvlr.skill import (
    Missing,
    NoBaseline,
    as_shipped,
    check_lusterna,
)
from composer.spec.lusterna.run import (
    PROVING,
    STATING,
    Audited,
    AwaitingReview,
    Claims,
    Halt,
    Halted,
    Interrupted,
    LusternaRun,
    NotStated,
    Open,
    OutOfBudget,
    Proved,
    Ready,
    Refuted,
    RunRefused,
    RunState,
    Stated,
    Working,
)
from composer.spec.lusterna.start import start

_RUN_NAME = re.compile(r"[a-z0-9][a-z0-9_-]*")


def add_parser(commands: "argparse._SubParsersAction[argparse.ArgumentParser]") -> None:
    lusterna = commands.add_parser(
        "lusterna",
        help="Prove in Lean, with Lusterna, claims about functions of the program that the Prover "
        "does not settle. Costs money and runs agents on this machine.",
    )
    steps = lusterna.add_subparsers(dest="step", required=True)

    steps.add_parser(
        "check", help="Check that Lusterna, its tools and its sandbox work here. Free."
    )

    start_ = steps.add_parser(
        "start",
        help="Copy the program as it was before setup, and translate it and state the claims in "
        "Lean, in the background. Runs the project's build and agents without a sandbox, and "
        "spends money: ask the user first.",
    )
    _add_run(start_)
    start_.add_argument("--package", help="As for setup.")
    start_.add_argument(
        "--claims", type=Path, required=True, metavar="FILE",
        help='JSON: {"claims": [{"title", "property", "claim", "functions": ["crate::a::f"], '
        '"left_out"}]}.',
    )
    start_.add_argument(
        "--budget", type=_positive, required=True, metavar="USD",
        help="The most Lusterna may spend on the run, as the user agreed.",
    )
    start_.add_argument(
        "--stage-minutes", type=_positive, default=120, metavar="N",
        help="End a stage that takes longer (default %(default)s).",
    )
    start_.add_argument(
        "--shipped", type=Path, metavar="DIR",
        help="A directory with the program as it was before setup, such as a git worktree. Needed "
        "only for a project set up by a version that did not keep it.",
    )

    wait_ = steps.add_parser(
        "wait",
        help="Wait a bounded time for the work under way. Prints RUNNING, or how the run stands: "
        "STATED with the theorems to review, FINISHED with what is proved, or HALTED.",
    )
    _add_run(wait_)
    wait_.add_argument(
        "--for", dest="seconds", type=float, default=90, metavar="SECONDS",
        help="How long to wait before printing RUNNING (default %(default)s).",
    )

    prove = steps.add_parser(
        "prove",
        help="Prove the theorems of a STATED run and check the proofs, in the background. Only "
        "after the theorems were reviewed.",
    )
    _add_run(prove)

    resume = steps.add_parser("resume", help="Go on with a run that HALTED, in the background.")
    _add_run(resume)
    resume.add_argument(
        "--budget", type=_positive, metavar="USD",
        help="A higher total for the run, what is spent included. Ask the user first.",
    )

    stop = steps.add_parser("stop", help="End the work under way, and with it the spending.")
    _add_run(stop)


def _add_run(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("project_root", type=Path, help="The project setup was run on.")
    parser.add_argument("--run", type=_run_name, required=True, metavar="NAME", help="The run.")


def _run_name(text: str) -> str:
    if not _RUN_NAME.fullmatch(text):
        raise argparse.ArgumentTypeError("use lowercase letters, digits, - and _")
    return text


def _positive(text: str) -> float:
    value = float(text)
    if not 0 < value < float("inf"):
        raise argparse.ArgumentTypeError(f"must be a positive number, not {text}")
    return value


async def run_command(args: argparse.Namespace, sandbox: SandboxConfig) -> int:
    try:
        match args.step:
            case "check":
                return print_checks(await check_lusterna())
            case "start":
                return await _start(args, sandbox)
            case step:
                run = LusternaRun.find(args.project_root.resolve(), args.run)
                match step:
                    case "wait":
                        return _report(run, run.wait(args.seconds))
                    case "prove":
                        return _prove(run)
                    case "resume":
                        return _resume(run, args.budget)
                    case "stop":
                        print("stopped" if run.stop() else "nothing was running")
                        return 0
                    case _:
                        raise AssertionError(step)
    except (RunRefused, NoBaseline, PreflightFailed) as refused:
        print(f"certora-cvlr lusterna {args.step}: {refused}", file=sys.stderr)
        return 1


async def _start(args: argparse.Namespace, sandbox: SandboxConfig) -> int:
    try:
        claims = Claims.model_validate_json(args.claims.read_text()).claims
    except (OSError, ValidationError) as unreadable:
        raise RunRefused(f"{args.claims}: {unreadable}") from unreadable
    if missing := [c for c in await check_lusterna() if isinstance(c, Missing)]:
        print_checks([*missing])
        raise RunRefused("nothing was started, and nothing was spent")
    program = await as_shipped(
        args.project_root.resolve(), args.package,
        shipped=None if args.shipped is None else args.shipped.resolve(), sandbox=sandbox,
    )
    started = start(
        program, args.run, claims, budget=args.budget, stage_minutes=args.stage_minutes
    )
    print(f"started: {started.run.name}, with at most ${args.budget:.2f}")
    print(f"workspace: {started.workspace}")
    print(f"log: {started.run.log}")
    if started.changed_since_setup:
        print(
            "The run is about the program as it was before setup. These files differ from it now "
            "(setup itself adds `mod certora` to the crate's root):"
        )
        for path in started.changed_since_setup:
            print(f"  {path}")
    return 0


def _prove(run: LusternaRun) -> int:
    match run.observed().phase:
        case AwaitingReview():
            pass
        case Working():
            raise RunRefused("the run is being worked on")
        case Halted():
            raise RunRefused("the run halted; `resume` goes on with it")
        case Audited() | Ready():
            raise RunRefused("the run has no theorems waiting to be proved")
    if not any(isinstance(f, Stated) for f in run.read().formalized):
        raise RunRefused("no claim was stated, so there is nothing to prove")
    run.launch(PROVING)
    print("started proving")
    return 0


def _resume(run: LusternaRun, budget: float | None) -> int:
    state = run.observed()
    match state.phase:
        case Halted(halt=halt) | Audited(halt=OutOfBudget() | Interrupted() as halt):
            pass
        case Working():
            raise RunRefused("the run is being worked on")
        case AwaitingReview():
            raise RunRefused("the theorems wait for a review; `prove` goes on after it")
        case Audited() | Ready():
            raise RunRefused("there is nothing left to do in this run")
    if budget is not None and budget < state.budget:
        raise RunRefused(f"the budget is ${state.budget:.2f} already; name a higher total")
    if isinstance(halt, OutOfBudget) and (budget is None or budget == state.budget):
        raise RunRefused(
            f"`{halt.stage}` spent all it was allowed. Name a total above ${state.budget:.2f} "
            f"with --budget, once the user agrees to it"
        )
    if budget is not None:
        state.budget = budget
    run.write(state)
    run.launch(PROVING if halt.stage in PROVING else STATING)
    print(f"resumed `{halt.stage}`, with at most ${state.budget:.2f} for the whole run")
    return 0


def _report(run: LusternaRun, state: RunState) -> int:
    spent = f"at most ${state.total_spent:.2f} of ${state.budget:.2f} spent"
    match state.phase:
        case Working(step=step, since=since):
            print(f"RUNNING {step}, for {(time.time() - since) / 60:.0f} minutes; {spent}")
            return 0
        case Ready():
            print("READY; nothing has been done")
            return 0
        case Halted(halt=halt):
            print(f"HALTED {_halt(halt)}\n{spent}\nlog: {run.log}")
            return 1
        case AwaitingReview():
            print(f"STATED {spent}")
            print(
                "Nothing is proved yet. Compare each theorem with its claim, then `prove`.\n"
                f"Lean project: {run.workspace(state).lean}"
            )
        case Audited(halt=halt):
            print(f"FINISHED {spent}")
            if halt is not None:
                print(f"Proving stopped early: {_halt(halt)}")
            print(f"files: {run.deliverables}")
    _print_claims(state)
    _print_rewrites(state)
    return 0


def _halt(halt: Halt) -> str:
    match halt:
        case OutOfBudget(stage=stage):
            return f"in `{stage}`: it spent all it was allowed"
        case Interrupted(stage=stage, reason=reason):
            return f"in `{stage}`: {reason}"


def _print_claims(state: RunState) -> None:
    outcomes = state.phase.outcomes if isinstance(state.phase, Audited) else {}
    for claim, formalized in zip(state.claims, state.formalized, strict=True):
        print(f"\n== {claim.title}\nclaim: {claim.claim}\nleft out: {claim.left_out}")
        match formalized:
            case NotStated(why=why):
                print(f"NOT STATED: {why}")
            case Stated(file=file, statements=statements):
                print(f"file: {file}")
                for s in statements:
                    print(f"\n{s.text or f'(the text of {s.theorem} was not found in the file)'}")
                    match outcomes.get(s.theorem):
                        case None:
                            pass
                        case Proved(assumptions=[]):
                            print(f"PROVED {s.theorem}")
                        case Proved(assumptions=assumptions):
                            print(f"PROVED {s.theorem}, assuming {', '.join(assumptions)}")
                        case Refuted(argument=argument):
                            print(
                                f"REFUTED {s.theorem}, by an argument nothing has checked. "
                                f"Reproduce it on the program before reporting it:\n{argument}"
                            )
                        case Open(reason=reason):
                            print(f"OPEN {s.theorem}: {reason}")


def _print_rewrites(state: RunState) -> None:
    if not state.rewrites:
        return
    print("\nThe theorems are about the program with this Rust rewritten:")
    for r in state.rewrites:
        print(f"  {r.file}: {', '.join(r.items)}: {r.account}")
