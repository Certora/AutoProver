"""The author's tools that change what the Prover checks.

* ``summarize_for_prover`` replaces a function with an unconstrained stand-in.
* ``adjust_prover_config`` changes the unit's prover settings.
* ``expect_rule_failure`` and ``expect_rule_passage`` mark a rule as a finding
  or put it back under the gate.

Each one changes the unit's state, and each invalidates the prover stamp. ``verify_rules`` (:mod:`composer.spec.cvlr.verify`) is what
builds with that state and earns the stamp.
"""

from typing import override

from pydantic import Field

from graphcore.graph import tool_state_update
from graphcore.tools.schemas import (
    Command,
    WithAsyncDependencies,
    WithImplementation,
    WithInjectedId,
    WithInjectedState,
)

from composer.prover.conf import dump_conf
from composer.spec.cvlr.conf import (
    MAX_RECURSION_BOUND,
    OptimisticLoop,
    OptimisticLoopOff,
    OptimisticRecursion,
    OptimisticRecursionOff,
    SettingsEdit,
    tunable_conf,
)
from composer.spec.cvlr.state import CvlrGenerationState
from composer.spec.cvlr.tuning import (
    InvalidSummary,
    SummaryDirective,
    SummaryEffect,
    TuningFiles,
)
from composer.spec.types import CheckName
from composer.ui.tool_display import tool_display


@tool_display(lambda p: f"Summarizing `{p['symbol_pattern']}` for the prover", "Summary")
class SummarizeForProver(
    WithInjectedState[CvlrGenerationState],
    WithInjectedId,
    WithAsyncDependencies[Command | str, TuningFiles],
):
    """Tell the prover to replace a function with an unconstrained stand-in.

    The stand-in returns an unconstrained value and writes only the locations
    ``returns`` names, or no memory at all with ``reads_only``. Every other
    store the real function makes is dropped. It replaces every call the
    pattern matches, including calls to the program's own functions, which
    the prover otherwise analyzes through their bodies.

    To correct a directive, call this again with the same ``symbol_pattern``:
    the new one replaces it. When two different patterns match one function,
    only the one added first applies to it.

    The directive applies from the next build. Adding one invalidates the
    prover stamp. Re-run ``verify_rules``.
    """

    symbol_pattern: str = Field(
        description="A regex over demangled symbols, spelled the way the tuning files do and "
        "normally anchored — e.g. `^<vault::VaultError as core::fmt::Display>::fmt$`. The prover "
        "error names the symbol; copy it from there rather than guessing, and escape the characters "
        "a regex reads specially, such as the braces in `{{closure}}`."
    )
    why: str = Field(
        description="Why analyzing it fails, and why replacing it with a stand-in is sound for the "
        "properties in this batch. This is written into the project's tuning file and carried into "
        "the report — it is the only account a reader gets of what was assumed."
    )
    returns: str = Field(
        description="What the summarized function returns, as `<location>:<kind>` — e.g. "
        "`r0:num` for a scalar returned in the register or a function that returns nothing, "
        "`(*i32)(r1+0):num` for a scalar written through an out-pointer. A location is `r0` (the "
        "return register) or memory at an offset from a register, such as `(*i64)(r1+8)`. A kind is `num`, `ptr_heap` or "
        "`ptr_external`. Give only that text; the `#[type(` and `)]` around it are added for you. "
        "The value at that location stays unconstrained; the type tells the pointer analysis "
        "what it is.",
    )
    reads_only: bool = Field(
        default=False,
        description="The function writes no memory: it only computes from what it reads. Its "
        "call then leaves every location as it was, instead of the havoc of everything its "
        "arguments reach that an opaque call gets. `returns` must then be `r0:<kind>`. Do not "
        "set it for a function that writes through a "
        "pointer argument, such as an out-pointer return, a `Vec` that grows, or a `&mut`.",
    )

    @override
    async def run(self) -> Command | str:
        if not self.why.strip():
            return (
                "A non-empty `why` is required. A summary makes the prover stop reasoning about a "
                "function, so an unexplained one is indistinguishable from a rule that proves "
                "nothing."
            )
        with self.tool_deps() as tuning:
            absent = tuning.missing()
        if absent:
            # Refused, not recorded. A summary in a file the conf does not name
            # changes nothing, and the tool would report success.
            return (
                f"This project has no {', '.join(absent)}, so the prover is not reading any tuning "
                "file and a summary would have no effect. Report this rather than working around it."
            )
        try:
            directive = SummaryDirective(
                pattern=self.symbol_pattern.strip(),
                why=self.why,
                types=(self.returns.strip(),),
                effect=SummaryEffect.READS_ONLY if self.reads_only else SummaryEffect.WRITES_NAMED,
            )
        except InvalidSummary as exc:
            return str(exc)
        earlier = next(
            (d for d in self.state["summaries"] if d.pattern == directive.pattern), None
        )
        if earlier == directive:
            return (
                f"{directive.pattern} is already summarized with that `returns` and `reads_only`, "
                "for this reason."
            )
        if (
            earlier is not None
            and earlier.types == directive.types
            and earlier.effect is directive.effect
        ):
            return tool_state_update(
                self.tool_call_id,
                f"Replaced the reason for summarizing {directive.pattern}. Nothing else changed, so "
                "the prover stamp stands and the judge has to see it.",
                summaries=[directive],
            )
        done = "Recorded a" if earlier is None else "Replaced the"
        # Record only this directive. The state reducer merges, and the build
        # path writes the tuning file. Writing the file here would race another call.
        return tool_state_update(
            self.tool_call_id,
            f"{done} summary for {directive.pattern}. It takes effect on the next build, and it "
            "invalidated the prover stamp — re-run verify_rules.",
            summaries=[directive],
        )


def _config_change(args: dict) -> str:
    parts: list[str] = []
    if args.get("loop_iter") is not None:
        parts.append(f"loop_iter={args['loop_iter']}")
    flag = args.get("optimistic_loop")
    if flag is not None:
        parts.append("optimistic_loop " + ("on" if flag else "off"))
    if args.get("recursion_bound") is not None:
        parts.append(f"recursion_bound={args['recursion_bound']}")
    flag = args.get("optimistic_recursion")
    if flag is not None:
        parts.append("optimistic_recursion " + ("on" if flag else "off"))
    shown = ", ".join(parts) if parts else "no change"
    return f"Adjusting the prover config ({shown})"


@tool_display(_config_change, "Config")
class AdjustProverConfig(
    WithInjectedState[CvlrGenerationState], WithInjectedId, WithImplementation[Command | str]
):
    """Change this unit's loop bound, its recursion bound, or whether either is assumed.

    No other prover setting can be changed here. All apply to every rule in the
    unit. Omit a field to leave it. A call that sets none is refused. A change
    invalidates the prover stamp. Re-run ``verify_rules``. To correct the reason
    for an optimistic setting, turn it on again with the new ``why``.

    To change several settings, set them in one call. Do not make parallel
    calls: each reports the conf as if it were the only one, and of two that
    set the same field only one takes effect.
    """

    loop_iter: int | None = Field(
        default=None,
        description="How many times the prover unrolls a loop, at least 1. Omit to leave it. "
        "While `optimistic_loop` is off, the prover then asserts the loop has finished, and a loop "
        "that needs more iterations comes back VIOLATED on \"Unwinding condition in a loop\". "
        "While it is on, the prover assumes the loop has finished instead.",
    )
    optimistic_loop: bool | None = Field(
        default=None,
        description="True to assume every loop finishes within `loop_iter` iterations instead of "
        "asserting it, false to assert it again. Omit to leave it.",
    )
    recursion_bound: int | None = Field(
        default=None,
        description="How many activations of a recursive function the prover inlines on one call "
        f"chain, 0 to {MAX_RECURSION_BOUND}: 1 allows no recursive call, 2 allows one level of "
        "recursion. 0 inlines no recursive call: the prover treats it as external. Omit to leave "
        "it. While `optimistic_recursion` is off, a path that recurses deeper comes back VIOLATED "
        "on \"Recursion bound reached\".",
    )
    optimistic_recursion: bool | None = Field(
        default=None,
        description="True to assume recursion never goes deeper than `recursion_bound` instead of "
        "asserting it, false to assert it again. Needs a `recursion_bound` of at least 1. Omit to "
        "leave it.",
    )
    why: str = Field(
        default="",
        description="Required when changing a bound or turning an optimistic setting on. Which "
        "bounds you tried, what they reported, and why this setting is the remedy. Stored with "
        "each optimistic setting the call turns on, and with one already on when the call changes its "
        "bound, replacing the reason given before. Not written into the conf.",
    )

    @override
    def run(self) -> Command | str:
        if all(
            v is None
            for v in (
                self.loop_iter, self.optimistic_loop, self.recursion_bound, self.optimistic_recursion
            )
        ):
            return "No edits given."
        if (
            self.loop_iter is not None
            or self.optimistic_loop is True
            or self.recursion_bound is not None
            or self.optimistic_recursion is True
        ) and not self.why.strip():
            return (
                "A non-empty `why` is required to change a bound or turn an optimistic setting on."
            )
        settings = self.state["prover_settings"]
        if self.loop_iter is not None:
            if self.loop_iter < 1:
                return f"A loop bound of {self.loop_iter} is not a bound; it has to be at least 1."
            if settings.loop_iter == self.loop_iter:
                return f"`loop_iter` is already {self.loop_iter}."
        if self.optimistic_loop is not None:
            held = settings.optimistic_loop
            if held is None and not self.optimistic_loop:
                return "`optimistic_loop` is already off in this conf."
            if (
                held is not None
                and self.optimistic_loop
                and self.loop_iter is None
                and held.why == self.why
            ):
                return "`optimistic_loop` is already on in this conf, for this reason."
        recursion = settings.recursion
        held_recursion = None if recursion is None else recursion.optimistic
        if self.recursion_bound is not None:
            if not 0 <= self.recursion_bound <= MAX_RECURSION_BOUND:
                return f"`recursion_bound` has to be between 0 and {MAX_RECURSION_BOUND}."
            if (recursion.bound if recursion is not None else 0) == self.recursion_bound:
                return f"`recursion_bound` is already {self.recursion_bound}."
        if self.optimistic_recursion is not None:
            if held_recursion is None and not self.optimistic_recursion:
                return "`optimistic_recursion` is already off in this conf."
            if (
                held_recursion is not None
                and self.optimistic_recursion
                and self.recursion_bound is None
                and held_recursion.why == self.why
            ):
                return "`optimistic_recursion` is already on in this conf, for this reason."
        bound_after = self.recursion_bound if self.recursion_bound is not None else (
            recursion.bound if recursion is not None else 0
        )
        optimistic_after = (
            self.optimistic_recursion if self.optimistic_recursion is not None
            else held_recursion is not None
        )
        if bound_after == 0 and optimistic_after:
            return (
                "`optimistic_recursion` needs a `recursion_bound` of at least 1"
                + (", so turn it off in the same call." if held_recursion is not None else ".")
            )
        match self.optimistic_loop:
            case True:
                optimistic: OptimisticLoop | OptimisticLoopOff | None = OptimisticLoop(why=self.why)
            case False:
                optimistic = OptimisticLoopOff()
            case None if settings.optimistic_loop is not None and self.loop_iter is not None:
                # The bound is part of what the setting assumes, so its new reason goes with it.
                optimistic = OptimisticLoop(why=self.why)
            case None:
                optimistic = None
        match self.optimistic_recursion:
            case True:
                optimistic_rec: OptimisticRecursion | OptimisticRecursionOff | None = (
                    OptimisticRecursion(why=self.why)
                )
            case False:
                optimistic_rec = OptimisticRecursionOff()
            case None if held_recursion is not None and self.recursion_bound is not None:
                optimistic_rec = OptimisticRecursion(why=self.why)
            case None:
                optimistic_rec = None
        edit = SettingsEdit(
            loop_iter=self.loop_iter,
            optimistic_loop=optimistic,
            recursion_bound=self.recursion_bound,
            optimistic_recursion=optimistic_rec,
        )
        changed = tunable_conf(edit.apply(settings)) != tunable_conf(settings)
        stale = (
            "the prover stamp is invalidated, so re-run `verify_rules`"
            if changed
            else "only the reason changed, so the prover stamp stands and the judge has to see it"
        )
        return tool_state_update(
            self.tool_call_id,
            f"Prover config updated; {stale}.\n\n"
            f"```json\n{dump_conf(tunable_conf(edit.apply(settings)))}```",
            prover_settings=edit,
        )


@tool_display(lambda p: f"Expecting rule `{p['rule_name']}` to fail", None)
class ExpectRuleFailure(
    WithInjectedState[CvlrGenerationState], WithInjectedId, WithImplementation[Command]
):
    """Record that a rule is meant to fail because the program violates the property.

    The rule stays in the harness and the prover keeps reporting the violation.
    ``verify_rules`` stops treating it as unfinished. Use it only once the
    defect is shown, by a counterexample or by tracing the program. A rule can
    be marked before it has run: answer then for the execution you traced, and
    check the counterexample against your answers once the rule has run. The
    marking accounts for the rule only in a run where the rule fails on its own
    assertion. A marking invalidates the prover stamp. Re-run ``verify_rules``.
    """

    rule_name: str = Field(description="The name of the rule expected to fail")
    reason: str = Field(
        description="Why the failure is a genuine defect in the program rather than in the rule"
    )
    pre_state: str = Field(
        description=(
            "How the program reaches the state the violation starts from: the operations that "
            "produce it, and why the guards of the handler that runs this code admit it. If an "
            "invariant excludes that state, do not mark the rule: assume the invariant in it instead"
        )
    )
    actors: str = Field(
        description=(
            "Who acts in the violation: each call's signer and whether the program stores or "
            "checks it as an authority, which accounts the caller chose and whether the program "
            "could tell them from the expected ones, and what each external program or account "
            "had to do against what its specification and an honest implementation would do"
        )
    )
    narrow_values: str = Field(
        description=(
            "Each `bool`, `u8`, `u16`, `u32` or narrow signed value the violation depends on, with "
            "the value the counterexample or your trace gives it and the last write to it (which "
            "may be that nothing wrote it), or 'none'. A value outside its type comes from the "
            "Prover's memory encoding, not the program. So can one read from a field nothing "
            "wrote, a computed value stored narrow, or part of a wider write (a whole-struct "
            "assignment, a copy, a zeroing): for each of those, say why the program would hold "
            "the same value. If the violation depends on a value outside its type, or on one the "
            "program would not hold, it is not a defect: do not mark the rule"
        )
    )

    @override
    def run(self) -> Command:
        refusals: list[str] = []
        if not self.reason.strip():
            refusals.append("A non-empty reason is required when marking a rule as expected to fail.")
        if not self.pre_state.strip():
            refusals.append(
                "A violation is a defect only from a state the program can be in. Say how the "
                "program reaches the state the violation starts from, or, if an invariant excludes "
                "it, assume that invariant in the rule instead of marking it."
            )
        if not self.actors.strip():
            refusals.append(
                "Say who acts in the violation: whether the finding needs a trusted party to "
                "misbehave is decided from it."
            )
        if not self.narrow_values.strip():
            refusals.append(
                "Check the narrow values the violation depends on. The Prover keeps one 64-bit cell "
                "per address of account and heap memory, so a narrow field can read back outside "
                "its type, or as a value the program would not hold when nothing wrote it, a "
                "computed value was stored in it, or a wider write covered it. Such a violation is "
                "not a defect. List each one with its value, the last write to it, and, in those "
                "three cases, why the program would hold the same value, or say 'none'."
            )
        if refusals:
            return tool_state_update(self.tool_call_id, "\n\n".join(refusals))
        return tool_state_update(
            self.tool_call_id,
            f"Recorded: {self.rule_name} is expected to fail. The prover stamp is invalidated, so "
            "re-run `verify_rules`.",
            expected_failures={
                CheckName(self.rule_name): (
                    f"{self.reason}\nPre-state reached by: {self.pre_state}\nWho acts: {self.actors}"
                    f"\nNarrow values: {self.narrow_values}"
                )
            },
        )


@tool_display(lambda p: f"Expecting rule `{p['rule_name']}` to pass", None)
class ExpectRulePassage(
    WithInjectedState[CvlrGenerationState], WithInjectedId, WithImplementation[Command]
):
    """Withdraw an ``expect_rule_failure`` marking, putting the rule back under the gate.

    A withdrawal invalidates the prover stamp. Re-run ``verify_rules``.
    """

    rule_name: str = Field(description="The name of the rule that should verify after all")

    @override
    def run(self) -> Command:
        if self.rule_name not in self.state["expected_failures"]:
            return tool_state_update(
                self.tool_call_id, f"{self.rule_name} is not marked as expected to fail."
            )
        # An empty reason removes the marking.
        return tool_state_update(
            self.tool_call_id,
            f"Withdrawn: {self.rule_name} must verify. The prover stamp is invalidated, so re-run "
            "`verify_rules`.",
            expected_failures={CheckName(self.rule_name): ""},
        )
