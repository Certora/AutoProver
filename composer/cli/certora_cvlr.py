"""``certora-cvlr``: the mechanical steps of the Solana and Soroban skills, one subcommand each.

Output is plain text for the agent running the skill. Exit status is 0 on success, 1 when the
project is refused, with the reason on stderr, and 2 on a usage error.

``setup``, ``check`` and ``prove`` detect the chain from the project. ``wait`` and ``cex`` have only
a job link, so they take ``--chain``, which picks the chain's trace rendering and, on ``wait``,
whether the printed recipes exist (the Soroban reference ships none).
"""

# ruff: noqa: E402

import argparse
import asyncio
import logging
import sys
import uuid
import warnings
from pathlib import Path

# The agent reading this command's output takes every line of stderr as something to act on.
# Pydantic warns, at import, about each ``ReadOnly`` TypedDict item, and the warning is not
# about the project.
warnings.filterwarnings("ignore", message=r".*`ReadOnly` qualifier", category=UserWarning)

from composer.cargo.sbf import PLATFORM_TOOLS_ROOT, Built, SbfVerdict
from composer.cargo.session import Compiled, CompileFailed
from composer.kb.kb_context import CvlrRecipe
from composer.prover.cloud import CloudJobError
from composer.prover.conf import ExcludeRules, InheritRules, RuleSelection, SelectRules
from composer.prover.core import (
    JobFailed,
    ProverOptions,
    ProverReport,
    ResultsUnavailable,
    RunFailed,
    make_prover_options,
)
from composer.prover.results import AlertReport, UnreadableAlertReport
from composer.spec.cvlr.conf import (
    DEFAULT_FEATURE,
    CheckVerdicts,
    MAX_RECURSION_BOUND,
    CollectUnsatCore,
    InlineRecursion,
    OptimisticLoop,
    OptimisticRecursion,
    TunableConf,
)
from composer.spec.cvlr.externals import external_warnings
from composer.spec.cvlr.preflight import PreflightFailed
from composer.sandbox.config import SandboxConfig
from composer.spec.cvlr.prover import BuildRejected, SubmissionFailed
from composer.spec.cvlr.scaffold import ScaffoldStale
from composer.spec.cvlr.skill import (
    INVARIANT_RULES,
    ComponentNameRejected,
    JobStarted,
    Missing,
    NoRules,
    NotSetUp,
    Present,
    ProveRequest,
    ResultsUnreadable,
    Running,
    SetupResult,
    SummariesRejected,
    check,
    check_toolchain,
    prove,
    recipes_for,
    setup,
    vacuity,
    violations,
    wait,
)
from composer.spec.cvlr.verify import analysis_alerts_note, externals_note


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="certora-cvlr", description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)

    toolchain = commands.add_parser(
        "toolchain",
        help="Check the Rust and chain tools the other commands build with, and print the command "
        "that installs each one that is missing.",
    )
    toolchain.add_argument(
        "--chain",
        choices=("solana", "soroban"),
        default="solana",
        help="Whose tools to check (default %(default)s). The other commands detect the chain from "
        "the project; this one has no project to read.",
    )

    set_up = commands.add_parser(
        "setup",
        help="Scaffold a Solana program or Soroban contract for CVLR rules, declare its rule "
        "modules, and write the CVLR reference text.",
    )
    set_up.add_argument("project_root", type=Path, help="The Cargo workspace or package.")
    set_up.add_argument(
        "--package",
        help="The package to verify, when the workspace has more than one with a library target.",
    )
    set_up.add_argument(
        "--component",
        action="append",
        default=[],
        metavar="MODULE",
        help="A component's rule module, as a snake_case name. Repeat for each. Every setup names "
        "every component: the list replaces the one before it.",
    )
    set_up.add_argument(
        "--no-check",
        dest="check",
        action="store_false",
        help="Do not compile the scaffolded package.",
    )
    set_up.add_argument(
        "--token-model",
        action="store_true",
        help="Soroban only: point the contract's SEP-41 token clients at an in-process model under "
        "the `certora` feature, so a rule can read the balances a transfer moves. Off by default.",
    )

    check_ = commands.add_parser(
        "check",
        help="Type-check one component's rules for the chain's verification target, without "
        "building or submitting. Seconds; run it after every edit.",
    )
    check_.add_argument("project_root", type=Path, help="The project setup was run on.")
    check_.add_argument("--package", help="As for setup.")
    check_.add_argument(
        "--component",
        required=True,
        metavar="MODULE",
        help=f"The rule module to check: a component setup declared, or {INVARIANT_RULES}.",
    )

    prove_ = commands.add_parser(
        "prove",
        help="Build one component's rules and submit them to the chain's Certora Prover. Prints the "
        "job link once the job is accepted; `wait` reads the verdicts.",
    )
    prove_.add_argument("project_root", type=Path, help="The project setup was run on.")
    prove_.add_argument("--package", help="As for setup.")
    prove_.add_argument(
        "--component",
        required=True,
        metavar="MODULE",
        help=f"The rule module to check: a component setup declared, or {INVARIANT_RULES}.",
    )
    selection = prove_.add_mutually_exclusive_group()
    selection.add_argument(
        "--rule", action="append", default=[], help="Check only this rule (a glob). Repeatable."
    )
    selection.add_argument(
        "--exclude-rule", action="append", default=[], help="Skip this rule (a glob). Repeatable."
    )
    prove_.add_argument(
        "--loop-iter",
        type=int,
        default=TunableConf.loop_iter,
        help="How many iterations of each loop the Prover unrolls (default %(default)s).",
    )
    prove_.add_argument(
        "--optimistic-loop",
        metavar="WHY",
        help="Assume every loop finishes within --loop-iter. Unsound: every verdict in the job "
        "then depends on it. Give the reason.",
    )
    prove_.add_argument(
        "--recursion-bound",
        type=int,
        default=0,
        choices=range(MAX_RECURSION_BOUND + 1),
        metavar="N",
        help="Inline a recursive function up to N activations on one call chain. 0 (the default) "
        "leaves recursion to the prover: Solana's treats a recursive call as external, Soroban's "
        "inlines 3 activations and asserts the next is not reached.",
    )
    prove_.add_argument(
        "--optimistic-recursion",
        metavar="WHY",
        help="Assume recursion never goes deeper than --recursion-bound. Unsound: every verdict in "
        "the job then depends on it. Give the reason. Needs a positive --recursion-bound.",
    )
    prove_.add_argument(
        "--precise-bitwise",
        action="store_true",
        help="Encode bitwise operations exactly (bit-vectors) instead of approximately.",
    )
    prove_.add_argument(
        "--heap-size",
        type=_positive_int,
        default=TunableConf.heap_size,
        metavar="BYTES",
        help="The TAC heap bound (default %(default)s).",
    )
    prove_.add_argument(
        "--msg",
        help="The job's message on the Prover dashboard.",
    )
    prove_.add_argument(
        "--group-id",
        type=uuid.UUID,
        metavar="UUID",
        help="Add the job to this job group.",
    )
    prove_.add_argument(
        "--unsat-core",
        action="store_true",
        help="Rerun the one rule --rule names with the vacuity check off and unsat cores on, for "
        "`vacuity` to read. For a rule reported SANITY_FAILED.",
    )

    wait_ = commands.add_parser(
        "wait",
        help="Wait a bounded time for a prove job. Prints RUNNING and the job status if it has "
        "not finished, else every rule's verdict.",
    )
    wait_.add_argument("link", help="The job link prove printed.")
    wait_.add_argument(
        "--for",
        dest="seconds",
        type=float,
        default=90,
        metavar="SECONDS",
        help="How long to wait before printing RUNNING (default %(default)s).",
    )
    _chain_flag(wait_)

    vacuity_ = commands.add_parser(
        "vacuity",
        help="Print the unsat core of a rule from a finished `prove --unsat-core` job, and whether "
        "the rule's own assertion is in it.",
    )
    vacuity_.add_argument("link", help="The job link prove printed.")
    vacuity_.add_argument("--rule", required=True, help="The rule reported SANITY_FAILED.")
    cex = commands.add_parser(
        "cex",
        help="Print the counterexample of each violated instance of a rule in a finished job.",
    )
    cex.add_argument("link", help="The job link prove printed.")
    cex.add_argument("--rule", required=True, help="The rule reported VIOLATED.")
    _chain_flag(cex)
    return parser


def _chain_flag(subparser: argparse.ArgumentParser) -> None:
    subparser.add_argument(
        "--chain",
        choices=("solana", "soroban"),
        default="solana",
        help="The chain the job's project is on (default %(default)s): a command with only a job "
        "link cannot detect it, and it decides how traces are rendered.",
    )


def _report_setup(result: SetupResult) -> str:
    pre = result.preflight
    lines = [pre.describe(), ""]
    lines.append(f"package: {pre.package} at {result.package_root}")
    lines.append(f"rule modules: {result.specs_dir}")
    lines.append(f"  invariants.rs   compiled with --features {DEFAULT_FEATURE}")
    for m in result.modules:
        lines.append(f"  {m.artifact_file}   compiled with --features {DEFAULT_FEATURE},{m.feature}")
    lines += [f"created {path}" for path in result.created]
    lines += [f"declared feature {feature}" for feature in result.added_features]
    lines.append(f"reference: {result.reference_dir}")
    lines.append(
        f"compiled with --features {DEFAULT_FEATURE}: ok"
        if result.checked
        else "not compiled (--no-check)"
    )
    return "\n".join(lines)


def _sandbox() -> SandboxConfig:
    return SandboxConfig.from_env(extra_ro=(PLATFORM_TOOLS_ROOT,))


async def _toolchain(args: argparse.Namespace) -> int:
    checks = await check_toolchain(args.chain)
    for c in checks:
        match c:
            case Present(item=item, detail=detail):
                print(f"ok      {item}: {detail}")
            case Missing(item=item, install=install, why=why):
                print(f"MISSING {item}" + (f" ({why})" if why else ""))
                if install is not None:
                    print(f"        install: {install}")
    return 0 if all(isinstance(c, Present) for c in checks) else 1


async def _setup(args: argparse.Namespace) -> int:
    try:
        result = await setup(
            args.project_root.resolve(),
            package=args.package,
            components=args.component,
            sandbox=_sandbox(),
            check=args.check,
            token_model=args.token_model,
        )
    except (PreflightFailed, ScaffoldStale, ComponentNameRejected) as exc:
        print(f"certora-cvlr setup: {exc}", file=sys.stderr)
        return 1
    print(_report_setup(result))
    return 0


async def _check(args: argparse.Namespace) -> int:
    try:
        verdict = await check(
            args.project_root.resolve(), args.component, package=args.package, sandbox=_sandbox()
        )
    except (PreflightFailed, NotSetUp) as exc:
        print(f"certora-cvlr check: {exc}", file=sys.stderr)
        return 1
    match verdict:
        case Compiled():
            print("ok")
            return 0
        case CompileFailed(diagnostics=diagnostics):
            print(diagnostics)
            return 1


def _rule_selection(args: argparse.Namespace) -> RuleSelection:
    if args.rule:
        return SelectRules(tuple(args.rule))
    if args.exclude_rule:
        return ExcludeRules(tuple(args.exclude_rule))
    return InheritRules()


def _positive_int(text: str) -> int:
    value = int(text)
    if value < 1:
        raise argparse.ArgumentTypeError(f"must be at least 1, not {value}")
    return value


def _prover_options(chain: str) -> ProverOptions:
    return make_prover_options(cloud=True, app="soroban" if chain == "soroban" else "solana")


def prove_settings(args: argparse.Namespace) -> TunableConf:
    """The settings ``prove``'s flags describe. ``--optimistic-recursion`` without a positive
    ``--recursion-bound`` is refused before this is called."""
    return TunableConf(
        loop_iter=args.loop_iter,
        optimistic_loop=(
            OptimisticLoop(args.optimistic_loop) if args.optimistic_loop is not None else None
        ),
        precise_bitwise=args.precise_bitwise,
        heap_size=args.heap_size,
        recursion=(
            InlineRecursion(
                args.recursion_bound,
                OptimisticRecursion(args.optimistic_recursion)
                if args.optimistic_recursion is not None
                else None,
            )
            if args.recursion_bound > 0
            else None
        ),
    )


async def _prove(args: argparse.Namespace) -> int:
    if args.unsat_core and len(args.rule) != 1:
        print("certora-cvlr prove: --unsat-core needs exactly one --rule", file=sys.stderr)
        return 2
    if args.optimistic_recursion is not None and args.recursion_bound == 0:
        print(
            "certora-cvlr prove: --optimistic-recursion needs a positive --recursion-bound",
            file=sys.stderr,
        )
        return 2
    request = ProveRequest(
        component=args.component,
        rules=_rule_selection(args),
        settings=prove_settings(args),
        msg=args.msg,
        purpose=CollectUnsatCore() if args.unsat_core else CheckVerdicts(),
        group_id=str(args.group_id) if args.group_id is not None else None,
    )
    try:
        outcome = await prove(
            args.project_root.resolve(),
            request,
            package=args.package,
            sandbox=_sandbox(),
            on_waiting=lambda: print(
                "waiting for another prove of this workspace to be accepted", file=sys.stderr
            ),
        )
    except (PreflightFailed, NotSetUp) as exc:
        print(f"certora-cvlr prove: {exc}", file=sys.stderr)
        return 1
    match outcome:
        case JobStarted(link=link, rules=rules, summaries=summaries, inert_summaries=inert):
            print(f"rules: {', '.join(rules)}")
            if summaries is not None:
                print(f"summaries: {summaries}")
            if inert is not None:
                print(inert)
            print(f"submitted: {link}")
            return 0
        case NoRules(reason=reason):
            print(f"nothing submitted: {reason}")
            return 1
        case BuildRejected(build=build):
            print(f"build failed, nothing submitted:\n{_diagnostics(build.verdict)}")
            return 1
        case SubmissionFailed(failure=failure):
            print(f"submission failed:\n{failure.render()}")
            if args.chain == "solana":
                _print_recipes(recipes_for(failure))
            return 1
        case SummariesRejected(path=path, rejected=rejected):
            print(f"summaries rejected, nothing submitted: {path}, {rejected}")
            return 1


def _diagnostics(verdict: SbfVerdict) -> str:
    match verdict:
        case CompileFailed(diagnostics=diagnostics):
            return diagnostics
        case Built():
            return "(the build succeeded)"


async def _wait(args: argparse.Namespace) -> int:
    outcome = await wait(args.link, seconds=args.seconds, prover_opts=_prover_options(args.chain))
    match outcome:
        case Running(status=status):
            print(f"RUNNING {status}")
            return 0
        case ProverReport():
            print(f"FINISHED {outcome.link}")
            outcomes = sorted(outcome.rule_outcomes().items())
            for rule, status in outcomes:
                print(f"  {status} {rule}")
            if any(status == "VIOLATED" for _, status in outcomes):
                print(
                    f"\nA violated rule's counterexample: certora-cvlr cex {outcome.link} --rule <rule>"
                )
            print()
            print(outcome.result_str)
            if (warned := analysis_alerts_note(outcome)) is not None:
                print(f"\n{warned}")
            match outcome.alerts:
                case UnreadableAlertReport():
                    print(
                        "\nThe alert report could not be read, so the functions this job treated "
                        "as external are unknown."
                    )
                case AlertReport() as alerts:
                    if (note := externals_note(external_warnings(alerts))) is not None:
                        print(f"\n{note}")
            if args.chain == "solana":
                _print_recipes(recipes_for(outcome))
            return 0
        case JobFailed() | ResultsUnavailable() | RunFailed():
            print(f"FAILED\n{outcome.render()}")
            if args.chain == "solana":
                _print_recipes(recipes_for(outcome))
            return 1


def _print_recipes(recipes: list[CvlrRecipe]) -> None:
    if not recipes:
        return
    print("\nRecipes in the reference directory for what this job ran into; read each before acting:")
    for recipe in recipes:
        print(f"  recipes/{recipe.id}.md: {recipe.name}")


async def _vacuity(args: argparse.Namespace) -> int:
    read = await vacuity(args.link, args.rule)
    if read is None:
        print(
            f"The job wrote no unsat core for {args.rule}. Either it was not a "
            "`prove --unsat-core` job, or the rule did not verify with the vacuity check off "
            "(`wait` shows its verdict), or the Prover settled the rule without a solver, which "
            "writes no core: assumptions that contradict each other directly, such as two bounds "
            "on one value, are removed before solving. Read the rule's assumptions for that first."
        )
        return 1
    print(read.finding.summary())
    print(f"\nUnsat core data:\n{read.core}")
    return 0


async def _cex(args: argparse.Namespace) -> int:
    try:
        found = await violations(args.link, args.rule, prover_opts=_prover_options(args.chain))
    except CloudJobError as exc:
        print(f"certora-cvlr cex: the job has no results to read: {exc}", file=sys.stderr)
        return 1
    match found:
        case ResultsUnreadable(reason=reason):
            print(f"certora-cvlr cex: {reason}", file=sys.stderr)
            return 1
        case []:
            print(f"No instance of {args.rule} is VIOLATED in this job.")
            return 1
        case [*instances]:
            for instance in instances:
                print(f"== {instance.path.pprint()}")
                match instance.counterexample:
                    case None:
                        print("The Prover wrote no call trace for this instance.")
                    case counterexample:
                        print(counterexample.render())
            return 0


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(name)s: %(message)s")
    # The session's one warning says its builds run unconfined. Here they are the user's own
    # project, built as the user would build it with cargo; the warning is for analyzing someone
    # else's code, and the agent reading this output would take it as something to act on.
    logging.getLogger("composer.cargo.session").setLevel(logging.ERROR)
    args = build_parser().parse_args(argv)
    match args.command:
        case "toolchain":
            return asyncio.run(_toolchain(args))
        case "setup":
            return asyncio.run(_setup(args))
        case "check":
            return asyncio.run(_check(args))
        case "prove":
            return asyncio.run(_prove(args))
        case "wait":
            return asyncio.run(_wait(args))
        case "vacuity":
            return asyncio.run(_vacuity(args))
        case "cex":
            return asyncio.run(_cex(args))
        case _:
            raise AssertionError(args.command)
