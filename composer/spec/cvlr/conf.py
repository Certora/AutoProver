"""A Solana submission's prover conf: fixed settings, the ones the author may change, and one run's.

Every conf is built here, never read from the project. :data:`BASE_CONF` is fixed.
:class:`TunableConf` holds what the author may change, and :func:`tunable_conf` renders it onto
the fixed part. :func:`solana_conf` adds one submission's
keys: the build script, the message, the rule selection, and the summary files.
:func:`delivered_conf` is the conf a run ships for each delivered unit.

``solana_inlining`` is left unset. ``cargo certora-sbf`` reads it from the package's
``[package.metadata.certora]`` and reports it through the build manifest. The prover applies that
declaration only when the conf has none.

``solana_summaries`` is set when the run passes summary files. A summary is a regex over symbols
and applies to the whole build, so one package-level file would apply one unit's summaries to
every other unit. The run names a per-unit file, composed from the starting layers plus the unit's
own. Naming any value stops the prover from also applying the package's own declaration.
"""

from dataclasses import dataclass, field, replace
from pathlib import Path

from composer.cargo.features import CargoFeature
from composer.prover.conf import Conf, InheritRules, RuleSelection, dump_conf, safe_msg
from composer.spec.util import string_hash

#: The TAC heap bound every unit starts with, in bytes (``-solanaHeapSize``; see :data:`BASE_CONF`).
DEFAULT_HEAP_SIZE = 1048576

_BASE_PROVER_ARGS = (
    "-unsatCoresForAllAsserts true",
    "-solanaSkipCallRegInst true",
    "-solanaTACOptimize 2",
    "-solanaStackSize 8192",
    f"-solanaHeapSize {DEFAULT_HEAP_SIZE}",
    "-solanaTACMathInt true",
    "-solanaTACSoundSignedMath true",
    "-solanaHavocUnresolvedCalls true",
)

#: Conf keys no author or run changes.
#:
#: ``rule_sanity`` is ``basic``. With the check off, a [3308] inside the generated vacuity rule is
#: reported as verified.
#:
#: ``prover_args`` has none of the ``-solanaOptimistic*`` flags other than the author's
#: ``-solanaOptimisticRecursion`` (:class:`InlineRecursion`): they are unsound, and they do not fix
#: the [3308] they were meant to.
#:
#: ``-solanaTACSoundSignedMath`` is on because without it a ``u64`` compared against a constant at
#: or above ``2^63`` (``u64::MAX``) is modelled as a comparison against a negative number
#: (``docs/upstream-defects.md`` P11). The fixes that make it affordable alongside
#: ``-solanaTACMathInt`` (P8) are on the Prover's master branch and not yet released, hence
#: ``prover_version``.
#:
#: ``-solanaHeapSize`` is 1 MB, 32 times the default. The bound is not the program's runtime heap:
#: the Prover charges each allocation site in a rule's inlined program, frees nothing, and charges
#: 512 bytes for a size it cannot read, which every formatted log message and error name is. A rule
#: over the bound gets an error, not a weaker proof, so a larger bound costs no soundness. Rules of
#: large Anchor programs overflow the default (``docs/upstream-defects.md`` P17).
#:
#: ``-solanaHavocUnresolvedCalls`` lets a call that is neither inlined nor summarized write what its
#: pointer arguments reach. Without it such a call writes nothing, so a rule that reads what it
#: would have written checks the old contents and can pass on a program that fails it (a sort that
#: leaves its slice in order). With it, the same rule fails, and the Prover's warning names the
#: call. It is on the Prover's master branch only, hence ``prover_version``.
#:
#: TODO(cvlr-todo U25): remove ``prover_version`` before the Solana AutoProver ships.
BASE_CONF: Conf = {
    "smt_timeout": "6000",
    "rule_sanity": "basic",
    "prover_version": "master",
    "prover_args": list(_BASE_PROVER_ARGS),
}


@dataclass(frozen=True)
class OptimisticLoop:
    """``optimistic_loop`` on, with the author's account of why.

    The setting is unsound: every verdict in the unit depends on it. The account
    is not part of the conf, so rewording it does not change the stamp.
    """

    why: str


@dataclass(frozen=True)
class OptimisticRecursion:
    """``-solanaOptimisticRecursion`` on, with the author's account of why.

    Unsound like :class:`OptimisticLoop`: a path that recurses deeper than the bound is dropped
    instead of failing.
    """

    why: str


@dataclass(frozen=True)
class InlineRecursion:
    """Recursive functions inlined until ``bound`` activations on one call chain.

    1 allows no recursive call, 2 allows one level of recursion. The next recursive call fails an
    assertion (*"Recursion bound reached"*), or, with ``optimistic``, ends the path.
    """

    bound: int
    optimistic: OptimisticRecursion | None = None


#: The Prover's range for ``-solanaRecursionBound``. Deeper than 63 the Solana call depth limit is
#: reached anyway.
MAX_RECURSION_BOUND = 63


#: ``-smt_preciseBitwiseOps`` takes no value (``... true`` stops the job at startup) and turns on the
#: bit-vector theory, which ``-solanaTACMathInt`` must be off for.
_PRECISE_BITWISE_ARGS = ["-smt_preciseBitwiseOps", "-solanaTACMathInt false"]


@dataclass(frozen=True)
class TunableConf:
    """The conf settings the author may change. The defaults are where every unit starts."""

    #: 2, not 1. With a bound of 1, a loop inside a handler fails before the rule's property is
    #: reached: an Anchor handler comes back violated on "Unwinding condition in a loop" against a
    #: loop in its borsh path.
    loop_iter: int = 2
    #: Off. The author treats it as a last resort, preferring to bound the inputs that set the trip
    #: count first, then summarize or munge the code that holds the loop, then raise ``loop_iter``,
    #: and finally turn it on only for a trip count that no bound discharges. Once it is on, every
    #: rule in the submission is verified assuming its loops finish within ``loop_iter``, so the
    #: bound becomes part of what a verdict means.
    optimistic_loop: OptimisticLoop | None = None
    #: Bitwise operations encoded exactly, as bit-vectors, with ``-solanaTACMathInt`` off. The
    #: solver is slower on them.
    precise_bitwise: bool = False
    #: The TAC heap bound, in bytes.
    heap_size: int = DEFAULT_HEAP_SIZE
    #: ``None`` leaves a recursive call uninlined, so the Prover treats it as external.
    recursion: InlineRecursion | None = None


@dataclass(frozen=True)
class OptimisticLoopOff:
    """An edit turning ``optimistic_loop`` off."""


@dataclass(frozen=True)
class OptimisticRecursionOff:
    """An edit turning ``-solanaOptimisticRecursion`` off."""


@dataclass(frozen=True)
class SettingsEdit:
    """The fields one ``adjust_prover_config`` call set. ``None`` leaves a field as it is."""

    loop_iter: int | None = None
    optimistic_loop: OptimisticLoop | OptimisticLoopOff | None = None
    #: 0 stops inlining recursive calls, and turns optimistic recursion off with it.
    recursion_bound: int | None = None
    optimistic_recursion: OptimisticRecursion | OptimisticRecursionOff | None = None

    def apply(self, settings: TunableConf) -> TunableConf:
        if self.loop_iter is not None:
            settings = replace(settings, loop_iter=self.loop_iter)
        match self.optimistic_loop:
            case OptimisticLoop():
                settings = replace(settings, optimistic_loop=self.optimistic_loop)
            case OptimisticLoopOff():
                settings = replace(settings, optimistic_loop=None)
            case None:
                pass
        return replace(settings, recursion=self._recursion(settings.recursion))

    def _recursion(self, current: InlineRecursion | None) -> InlineRecursion | None:
        bound = self.recursion_bound if self.recursion_bound is not None else (
            current.bound if current is not None else 0
        )
        match self.optimistic_recursion:
            case OptimisticRecursion():
                optimistic: OptimisticRecursion | None = self.optimistic_recursion
            case OptimisticRecursionOff():
                optimistic = None
            case None:
                optimistic = current.optimistic if current is not None else None
        return InlineRecursion(bound, optimistic) if bound > 0 else None


def merge_settings(current: TunableConf, update: TunableConf | SettingsEdit) -> TunableConf:
    """A :class:`TunableConf` replaces the settings; a :class:`SettingsEdit` is applied to them.

    Several ``adjust_prover_config`` calls can land in one graph step. Each writes only the fields
    it set, so edits to different fields all land. Two edits to the same field leave the later.
    The state's initial value is a whole :class:`TunableConf`.
    """
    match update:
        case TunableConf():
            return update
        case SettingsEdit():
            return update.apply(current)


def tunable_conf(tunable: TunableConf) -> Conf:
    """The conf ``tunable`` describes, before any one submission's keys are added."""
    conf: Conf = {
        **BASE_CONF,
        "loop_iter": str(tunable.loop_iter),
        "optimistic_loop": tunable.optimistic_loop is not None,
    }
    heap = f"-solanaHeapSize {tunable.heap_size}"
    args = [heap if a.startswith("-solanaHeapSize ") else a for a in _BASE_PROVER_ARGS]
    if tunable.precise_bitwise:
        args = [a for a in args if not a.startswith("-solanaTACMathInt ")] + _PRECISE_BITWISE_ARGS
    if tunable.recursion is not None:
        args.append(f"-solanaRecursionBound {tunable.recursion.bound}")
        if tunable.recursion.optimistic is not None:
            # Unlike ``-smt_preciseBitwiseOps``, this option is declared to take a value.
            args.append("-solanaOptimisticRecursion true")
    conf["prover_args"] = args
    return conf


def conf_history(tunable: TunableConf) -> tuple[str, ...]:
    """The conf as a ``version_history`` token, so a stamp from before a change goes stale.

    A conf decides the loop bound, the solver flags, and whether vacuity is checked. A verdict
    under one conf does not apply to another. The token hashes the rendered conf rather than the
    ``tunable``, so a change to the fixed part invalidates a stamp too.
    """
    return (f"conf:{string_hash(dump_conf(tunable_conf(tunable)))}",)


#: The platform-tools release every build uses. The prover does not apply ``cargo_tools_version``
#: itself: it reaches ``cargo certora-sbf`` only on the CLI's own build path, and this backend owns
#: the build.
#:
#: One release serves every Solana platform generation. v1.53 ships rustc and cargo 1.89. v1.43
#: shipped cargo 1.79, which cannot parse an edition-2024 manifest, and the SDK 3 lockfiles contain
#: those.
PLATFORM_TOOLS_VERSION = "v1.53"

#: Host Rust toolchain for every cargo command in a CVLR run, in place of the project's
#: ``rust-toolchain.toml``. The program and its ``cargo check`` are compiled by the platform-tools
#: rustc (:func:`~composer.cargo.sbf.sbf_check`). This toolchain runs ``cargo metadata`` and the
#: cargo that launches ``cargo certora-sbf``.
#:
#: Nothing in this repository's default image installs it: that image carries no Rust. The Solana
#: images install it, and a dev machine needs ``rustup toolchain install 1.90.0``. rustup is told
#: not to install it on demand (:func:`~composer.cargo.rustup.toolchain_env`), so a machine
#: without it fails the first ``cargo metadata`` with
#: :class:`~composer.cargo.rustup.ToolchainMissing`.
HOST_RUST_TOOLCHAIN = "1.90.0"

#: The Rust toolchain a Soroban run's cargo sessions use, whatever the target's
#: ``rust-toolchain.toml`` pins. A Soroban project's pin dates from the ``wasm32-unknown-unknown``
#: build, and newer compilers broke that build by emitting post-MVP wasm features, so pins like
#: Phoenix's 1.81 are common. This backend builds for ``wasm32v1-none``, which emits Wasm 1.0 and
#: needs rustc 1.84; the CVLR graph has edition-2024 crates, which need 1.85; soroban-sdk 25 refuses
#: 1.90. The toolchain needs the ``wasm32v1-none`` target installed.
SOROBAN_RUST_TOOLCHAIN = "1.95.0"

#: The environment every Soroban cargo command runs with, over the toolchain's. soroban-sdk 30's
#: build script refuses a **wasm** build unless ``STELLAR_CLI_VERSION`` names a stellar-cli whose
#: major is at least the sdk's; a host ``cargo check`` passes without it. The wasm builds are the
#: harness build, the imports' build and the prover's rerun through the generated build script, so
#: the variable travels with the session rather than with one command. Older generations do not
#: read it (22 and 25 predate spec shaking), so setting it for every Soroban session is safe.
#:
#: The variable is the sdk asking whether the build system will shake the contract's spec section
#: after the build, as ``stellar contract build`` does from stellar-cli 30. These builds do not, so
#: the spec section stays unshaken: it still lists every exported function, which is what
#: ``contractimport!`` reads from an imported contract's wasm, only without the dead entries
#: shaking would drop. The prover reads the code, not the spec. The major here must keep up with
#: the newest generation in :data:`~composer.spec.cvlr.reference.REFERENCE_SET`; a test checks it.
SOROBAN_BUILD_ENV: dict[str, str] = {"STELLAR_CLI_VERSION": "30.0.0"}


#: The cargo feature that compiles the verification module into the program. The scaffold writes
#: this name (``certora = ["no-entrypoint", "dep:cvlr", …]``), and preflight passes it to
#: ``cargo check``.
DEFAULT_FEATURE = CargoFeature("certora")


@dataclass(frozen=True)
class CheckVerdicts:
    """An ordinary submission: every rule's verdict, with vacuity checked."""


@dataclass(frozen=True)
class CollectUnsatCore:
    """A diagnostic submission for a rule reported vacuous: the vacuity check off, unsat cores on.

    With ``rule_sanity`` off, a vacuous rule verifies, and ``coverage_info`` makes the prover write
    the core that proof rests on (``Reports/UnsatCoreTAC-<rule>-<n>.txt``). ``basic`` rather than the
    ``advanced`` CVL's sanity reruns use: on a Solana rule ``basic`` took the same 25s as the
    ordinary run, and ``advanced`` had not finished after 25 minutes.
    """


type ConfPurpose = CheckVerdicts | CollectUnsatCore


@dataclass(frozen=True)
class RunOverlay:
    """What one submission adds to the conf its :class:`TunableConf` describes.

    ``build_script`` is absolute and outside the session's workdir: the prover
    runs it unconfined, so no build may be able to rewrite it.
    """

    build_script: Path
    rules: RuleSelection = field(default_factory=InheritRules)
    msg: str = ""
    #: Points-to summary files, relative to the workdir ``certoraSolanaProver`` runs in.
    #: Empty leaves the key unset, so the package's ``[package.metadata.certora]`` declaration
    #: still applies.
    summaries: tuple[Path, ...] = ()
    purpose: ConfPurpose = CheckVerdicts()
    #: The job group the job joins. ``None`` leaves the key unset.
    group_id: str | None = None


def solana_conf(tunable: TunableConf, run: RunOverlay) -> Conf:
    """The conf for one ``certoraSolanaProver`` submission."""
    conf = {
        **tunable_conf(tunable),
        "build_script": str(run.build_script),
        "msg": safe_msg(run.msg),
    }
    if run.group_id is not None:
        conf["group_id"] = run.group_id
    if run.summaries:
        conf["solana_summaries"] = [str(s) for s in run.summaries]
    match run.purpose:
        case CheckVerdicts():
            pass
        case CollectUnsatCore():
            conf["rule_sanity"] = "none"
            conf["coverage_info"] = "basic"
    return run.rules.apply_to(conf)


def delivered_conf(
    tunable: TunableConf,
    *,
    features: tuple[str, ...],
    summaries: tuple[Path, ...],
    rules: RuleSelection,
    msg: str,
) -> Conf:
    """The conf a user runs to check one delivered unit's rules again, from the package directory.

    It has no ``build_script``: the run's script reads a confined command beside it in the run's
    work directory. Without one, ``certoraSolanaProver`` runs ``cargo certora-sbf`` in the nearest
    ``Cargo.toml``'s directory, with ``cargo_features`` and ``cargo_tools_version``. That is also
    why ``summaries`` are relative to the package directory and not to the project root.
    """
    conf: Conf = {
        **tunable_conf(tunable),
        "cargo_features": list(features),
        "cargo_tools_version": PLATFORM_TOOLS_VERSION,
        "msg": safe_msg(msg),
    }
    if summaries:
        conf["solana_summaries"] = [s.as_posix() for s in summaries]
    return rules.apply_to(conf)


# ---------------------------------------------------------------------------------------------
# Soroban
#
# ``SorobanProverAttributes`` shares ``build_script`` / ``cargo_features`` / ``msg`` and the
# ``BackendAttributes`` set with Solana, and declares none of the Solana-only tuning keys. It reads
# no tuning files at all, which is why the Soroban scaffold plans no ``envs/`` tree and a Soroban
# unit binds no ``summarize_for_prover``.

#: :data:`BASE_CONF`'s Soroban peer: the same timeout, and none of the ``-solana*`` prover flags.
#: ``precise_bitwise_ops`` because every surveyed Soroban engagement conf sets it.
#:
#: ``rule_sanity`` is ``advanced``, not ``basic``. The wasm prover registers its only sanity check,
#: the ``rule_not_vacuous_tac`` vacuity check, at ``advanced``, so under ``basic`` a Soroban rule
#: gets no vacuity check at all. ``advanced`` adds nothing else on wasm.
#:
#: The check has a blind spot. It runs on the rule's TAC after optimization, so when the optimizer
#: resolves the contradiction itself (``v > 0`` then ``v < 0`` on one variable), the assert is
#: already gone and the check reports the rule not vacuous. It catches contradictions only the
#: solver sees, such as a cycle of comparisons or a storage read that disagrees with the write.
#: A ``cvlr_satisfy!`` reachability rule is still the only check that covers both.
#:
#: TODO: back to ``basic`` once the wasm prover checks the ``cvlr_vacuity_check!()`` marker before
#: optimization, as the Solana prover does. cvlr-soroban's ``#[rule]`` emits the marker from the
#: commits :data:`~composer.spec.cvlr.reference.SOROBAN_V22` and ``SOROBAN_V25`` pin; the prover
#: side is EVMVerifier's ``cnandi/soroban-cvlr-vacuity``, not yet merged.
#:
#: ``prover_version`` is ``master``, as in :data:`BASE_CONF`: the wasm Prover fixes Soroban runs
#: depend on (#8800, #8804, #8805) are on the Prover's master branch and not yet released.
#:
#: TODO(cvlr-todo U25): remove ``prover_version`` before the Soroban AutoProver ships.
SOROBAN_BASE_CONF: Conf = {
    "smt_timeout": "6000",
    "rule_sanity": "advanced",
    "prover_version": "master",
    "precise_bitwise_ops": True,
}


def soroban_tunable_conf(tunable: TunableConf) -> Conf:
    """:func:`tunable_conf` over :data:`SOROBAN_BASE_CONF`.

    Each Solana-flavoured setting is rendered as the wasm Prover's own or refused, never dropped:

    * A recursion bound renders as ``-recursionEntryLimit``, the generic Prover flag the wasm
      inliner reads. It counts how many times a function may already be on the stack when a call
      to it is inlined, so a limit of N allows N levels of recursion; Solana's bound counts
      activations on the chain, so bound B is limit B - 1. Optimistic recursion is
      ``-recursionErrorAsAssert false``: the path ends at the limit instead of failing an
      assertion. ``None`` leaves the Prover's default (3 unfoldings, asserted); unlike Solana's
      inliner, wasm's cannot leave a recursive call uninlined.
    * ``precise_bitwise`` adds nothing: the base already sets ``precise_bitwise_ops``.
    * ``heap_size`` has no wasm counterpart, so a value other than the default is refused.
    """
    if tunable.heap_size != DEFAULT_HEAP_SIZE:
        raise ValueError(
            f"a Soroban submission has no heap bound to set: the wasm Prover reads no "
            f"-solanaHeapSize, and dropping {tunable.heap_size} silently would misreport the run"
        )
    conf: Conf = {
        **SOROBAN_BASE_CONF,
        "loop_iter": str(tunable.loop_iter),
        "optimistic_loop": tunable.optimistic_loop is not None,
    }
    if tunable.recursion is not None:
        args = [f"-recursionEntryLimit {tunable.recursion.bound - 1}"]
        if tunable.recursion.optimistic is not None:
            args.append("-recursionErrorAsAssert false")
        conf["prover_args"] = args
    return conf


def soroban_conf(tunable: TunableConf, run: RunOverlay) -> Conf:
    """The conf for one ``certoraSorobanProver`` submission: :func:`solana_conf`'s layering over
    the Soroban base, with ``summaries`` refused rather than dropped — dropping them would silently
    weaken the run."""
    if run.summaries:
        raise ValueError(
            "a Soroban submission carries no summaries: certoraSorobanProver has no "
            "solana_summaries attribute, and dropping them silently would weaken the run"
        )
    conf: Conf = {
        **soroban_tunable_conf(tunable),
        "build_script": str(run.build_script),
        "msg": safe_msg(run.msg),
    }
    if run.group_id is not None:
        conf["group_id"] = run.group_id
    match run.purpose:
        case CheckVerdicts():
            pass
        case CollectUnsatCore():
            conf["rule_sanity"] = "none"
            conf["coverage_info"] = "basic"
    return run.rules.apply_to(conf)
