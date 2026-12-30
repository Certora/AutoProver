"""Session tools that are the same for every backend.

The give-up exit and the skip declarations. Both are worth sharing less for their bodies than for
their *contracts*, which the session reads back: ``failed=True`` with the reason in ``result`` is
how a session reports that it produced nothing, and a skip is what excuses a property from the
publish-time mapping check. Backends agreeing on those by coincidence is one refactor away from two
of them disagreeing.

What varies on skip and give-up is LLM-facing text, so those are
:func:`~graphcore.tools.schemas.tool_family` classes; each backend supplies its own wording at
instantiate time. Unskip does not vary.
"""

from abc import abstractmethod
from dataclasses import dataclass
from typing import Callable, Literal, NotRequired, Sequence, override

from typing_extensions import ReadOnly

from langchain_core.messages import AIMessage, AnyMessage, ToolMessage
from langchain_core.tools import BaseTool
from langgraph.graph import MessagesState
from langgraph.types import Command
from pydantic import Field

from graphcore.graph import tool_state_update
from graphcore.tools.schemas import (
    ToolFamilyParams, WithAsyncDependencies, WithImplementation, WithInjectedId,
    WithInjectedState, tool_family,
)

from composer.authoring.state import SkippedProperty
from composer.spec.types import PropertyTitle
from composer.ui.tool_display import suppress_ack, tool_display, tool_family_display


#: Supplies the batch's property titles when a skip tool runs. A thunk rather than the list itself
#: because a backend may only be able to reach them through the graph's runtime context.
type Titles = Callable[[], Sequence[PropertyTitle]]


def _as_titles(titles: Titles | Sequence[PropertyTitle]) -> Titles:
    if callable(titles):
        return titles
    snapshot = titles
    return lambda: snapshot


class CurtailableState(MessagesState):
    """The authoring state :class:`RecordSkip` reads.

    ``budget_curtailed`` is where the budget monitor records its wrap-up order, and the focus
    protection stands down when it is set. Optional because only the prover and foundry authors
    have a budget to be curtailed by; the natspec and rustapp sessions share this tool and carry
    no such field, and absent reads as "still trying"."""
    budget_curtailed: NotRequired[bool]


@dataclass(frozen=True)
class SkipScope:
    """What ``record_skip`` is allowed to retire: the batch's titles, and the subset it must
    refuse.

    The protection is unconditional only while the run is still trying. Once the budget monitor
    orders a wrap-up it tells the agent to skip everything that does not work, so a protection
    that outlived that order would deadlock the session it was meant to curtail. That state lives
    in ``budget_curtailed``, which is where the tool reads it — not in a flag on this object,
    which would not survive a checkpoint and could disagree with the state it shadows."""
    titles: Titles
    protected: frozenset[PropertyTitle] = frozenset()


# ---------------------------------------------------------------------------
# Skip / unskip
# ---------------------------------------------------------------------------

class SkipParams(ToolFamilyParams):
    description: str
    reason: str


def _skip_label(p: dict, *, description: str, reason: str) -> str:
    return f"Skipping property `{p.get('property_title', '?')}`"


def _skip_result(
    _name: str, msg: ToolMessage, *, description: str, reason: str,
) -> str | None:
    return suppress_ack("Skip result", ("Recorded skip",))(_name, msg)


class SkipTool(
    WithInjectedId,
    WithInjectedState[CurtailableState],
    WithAsyncDependencies[str | Command, SkipScope],
):
    """What every ``record_skip`` does. A subclass says what it asks the agent for."""
    property_title: PropertyTitle = Field(
        description="The snake_case title of the property from the batch listing"
    )

    @abstractmethod
    def skipped_property(self) -> SkippedProperty:
        """The skip these arguments declare."""
        ...

    def rejection(self) -> str | None:
        """Why the arguments are refused, beyond the checks every backend shares."""
        return None

    @override
    async def run(self) -> str | Command:
        with self.tool_deps() as scope:
            known = scope.titles()
            protected = scope.protected
        if self.property_title not in known:
            return (
                f"Unknown property title {self.property_title!r}. Must be one "
                f"of: {', '.join(known)}."
            )
        if self.property_title in protected and not self.state.get("budget_curtailed"):
            return (
                f"Property {self.property_title!r} is the focus of this run and cannot be "
                "skipped. Prove a smaller statement it is built out of, or formalize the "
                "strongest version of it that holds and say what you could not prove — but do "
                "not retire it."
            )
        skipped = self.skipped_property()
        if not skipped.reason.strip():
            return "A non-empty justification is required when skipping a property."
        if (rejection := self.rejection()) is not None:
            return rejection
        return tool_state_update(
            self.tool_call_id,
            f"Recorded skip for property {self.property_title}.",
            skipped=[skipped],
        )


@tool_family_display(_skip_label, _skip_result)
@tool_family(SkipParams)
class RecordSkip(SkipTool):
    """{description}"""
    reason: str = Field(description="{reason}")

    @override
    def skipped_property(self) -> SkippedProperty:
        return SkippedProperty(property_title=self.property_title, reason=self.reason)


@tool_display(
    lambda p: f"Un-skipping property `{p.get('property_title', '?')}`",
    suppress_ack("Unskip result", ("Removed skip",)),
)
class Unskip(WithInjectedId, WithAsyncDependencies[Command, Titles]):
    """Remove a previously declared skip for a property. Use this if you later find a way to formalize a property you previously skipped."""
    property_title: PropertyTitle = Field(
        description="The snake_case title of the property to un-skip"
    )

    @override
    async def run(self) -> Command:
        with self.tool_deps() as titles:
            known = titles()
        if self.property_title not in known:
            return tool_state_update(
                self.tool_call_id,
                f"Unknown property title {self.property_title!r}. Must be one "
                f"of: {', '.join(known)}.",
            )
        return tool_state_update(
            self.tool_call_id,
            f"Removed skip for property {self.property_title}.",
            skipped=[SkippedProperty(property_title=self.property_title, reason="")],
        )


def skip_tool_pair(
    titles: Titles | Sequence[PropertyTitle],
    record: type[SkipTool],
    *,
    protected: Sequence[PropertyTitle] = (),
) -> list[BaseTool]:
    """``record`` and unskip, bound to the batch's property titles.

    ``protected`` names titles ``record_skip`` must refuse — the focus of a prioritized run,
    whose whole point is that it is pursued rather than retired. The refusal lifts on its own
    once the run is budget-curtailed. Unskip is deliberately not constrained: un-retiring a
    property is always allowed."""
    get = _as_titles(titles)
    scope = SkipScope(titles=get, protected=frozenset(protected))
    return [
        record.bind(scope).as_tool("record_skip"),
        Unskip.bind(get).as_tool("unskip_property"),
    ]


def skip_tools(
    titles: Titles | Sequence[PropertyTitle],
    *,
    skip_description: str,
    skip_reason: str,
    protected: Sequence[PropertyTitle] = (),
) -> list[BaseTool]:
    """:func:`skip_tool_pair` for a backend that records a reason and nothing more."""
    return skip_tool_pair(
        titles,
        RecordSkip.with_template(description=skip_description, reason=skip_reason),
        protected=protected,
    )


# ---------------------------------------------------------------------------
# Give up
# ---------------------------------------------------------------------------

class GiveUpParams(ToolFamilyParams):
    description: str
    reason: str
    label: str


def _give_up_label(p: dict, *, description: str, reason: str, label: str) -> str:
    return f"Giving up on {label}: {p['reason']}"


@tool_family_display(_give_up_label, None)
@tool_family(GiveUpParams)
class GiveUp(WithImplementation[Command], WithInjectedId):
    """{description}"""
    reason: str = Field(description="{reason}")

    @override
    def run(self) -> Command:
        return tool_state_update(
            self.tool_call_id,
            "Accepted",
            failed=True,
            result=self.reason,
        )


def give_up_tool(
    *,
    name: str,
    description: str,
    label: str,
    reason_description: str = "The reason for giving up on your task",
) -> BaseTool:
    """The last-resort exit. ``label`` names the task in the UI line, which reads
    ``Giving up on {label}: {reason}``.

    A session that gives up is a real outcome, not an error: the reason is the agent's own account
    of why the task could not be completed, and it reaches the report."""
    return GiveUp.with_template(
        description=description,
        reason=reason_description,
        label=label,
    ).as_tool(name)


# ---------------------------------------------------------------------------
# Give up, behind an escalation gate
# ---------------------------------------------------------------------------

def _gated_give_up_label(p: dict, *, description: str, reason: str, label: str) -> str:
    return f"Giving up on {label}: {p['reason']}"


class GatedGiveUpState(MessagesState):
    """What a session must carry for :class:`GatedGiveUp` to run on it: the message history the
    gate counts prover attempts from, and the two fields a surrender records.

    ``result`` and ``failed`` are ``ReadOnly`` because the tool never writes them through the
    state object; it returns a ``Command`` and the graph applies it. Declaring them anyway is
    what makes the dependency visible, so a session missing them fails to typecheck rather than
    at runtime."""
    result: ReadOnly[NotRequired[str]]
    failed: ReadOnly[bool | None]


@dataclass(frozen=True)
class GiveUpFloor:
    """What :class:`GatedGiveUp` holds a surrender to: how many prover attempts it owes, and the
    tool whose calls are the attempts. The tool differs by backend — ``submit_buffer`` for CVL,
    ``verify_rules`` for CVLR — and a gate counting the wrong one counts zero forever."""
    min_attempts: int
    verify_tool: str


def _verify_attempts(state: GatedGiveUpState, verify_tool: str) -> int:
    """How many times this session has put a spec in front of the prover.

    Counted from the message history rather than from the backend's own record of prover
    results: that only grows when the prover returns a *report*, and the failures worth
    escalating through — a spec that will not compile, a toolchain that will not run — return
    early without one. Counting calls counts attempts, which is what the gate is about."""
    return sum(
        1
        for msg in state.get("messages", [])
        if isinstance(msg, AIMessage)
        for call in msg.tool_calls
        if call["name"] == verify_tool
    )


@tool_family_display(_gated_give_up_label, None)
@tool_family(GiveUpParams)
class GatedGiveUp[S: GatedGiveUpState](
    WithInjectedId,
    WithInjectedState[S],
    WithAsyncDependencies[str | Command, GiveUpFloor],
):
    """{description}"""
    sort: Literal["environment", "exhausted"] = Field(
        description="Why you are stopping. 'environment' means the toolchain itself is unusable "
        "— the prover or compiler is missing or broken — and nothing you could write would "
        "succeed. 'exhausted' means you have tried to verify this and cannot find a way."
    )
    reason: str = Field(description="{reason}")
    attempts: list[str] = Field(
        min_length=1,
        description="One entry per distinct approach you actually tried, saying what you "
        "attempted and how it failed.",
    )

    @override
    async def run(self) -> str | Command:
        with self.tool_deps() as floor:
            ran = _verify_attempts(self.state, floor.verify_tool)
            if self.sort == "exhausted" and ran < floor.min_attempts:
                return (
                    f"Rejected: you have run the prover {ran} time(s) on this task, and this run "
                    f"requires at least {floor.min_attempts} before a property may be abandoned. This is the "
                    "property the run exists to establish. Prove a smaller statement it is built "
                    "out of, or formalize the strongest version of it that holds and state what "
                    "you could not prove — then verify. Do not reach a passing rule by assuming "
                    "away the states where the property is interesting. If the toolchain itself "
                    "is broken, stop with sort='environment' instead."
                )
        return tool_state_update(
            self.tool_call_id,
            "Accepted",
            failed=True,
            result=self.reason,
        )


def gated_give_up_tool[S: GatedGiveUpState](
    *,
    name: str,
    description: str,
    label: str,
    min_attempts: int,
    verify_tool: str,
    state_ty: type[S],
    reason_description: str = "The reason for giving up on your task",
) -> BaseTool:
    """:func:`give_up_tool` with a floor under it: an ``exhausted`` surrender is refused until
    the session has called ``verify_tool`` — the tool that puts its draft in front of the prover
    — ``min_attempts`` times, and the reason must enumerate what was tried.

    For a run that has staked itself on one property, where an early surrender is the whole run.
    The ``environment`` escape is not optional: a missing prover or compiler produces no prover
    run at all, so a bare attempt floor would be unsatisfiable and would hold the agent against
    its recursion limit instead of letting it report a broken toolchain."""
    # The subscript comes after the render, not before: the family decorator hands back an
    # already-specialized type, so ``GatedGiveUp[state_ty]`` is not a thing but
    # ``GatedGiveUp.with_template(...)[state_ty]`` is. Naming the session's own state type here
    # means the fields this tool reads are checked against the state it actually runs on.
    return GatedGiveUp.with_template(
        description=description,
        reason=reason_description,
        label=label,
    )[state_ty].bind(GiveUpFloor(min_attempts, verify_tool)).as_tool(name)


# ---------------------------------------------------------------------------
# A prioritized run's focus
# ---------------------------------------------------------------------------

#: How many prover runs a prioritized author owes before an ``exhausted`` surrender is even
#: considered. Three is enough to have compiled a spec, seen a real counterexample, and tried
#: something about it — the shortest honest account of "I tried".
FOCUS_MIN_GIVE_UP_ATTEMPTS = 3


@dataclass(frozen=True)
class FocusPolicy:
    """The tightened exits a prioritized author runs under: the properties it may not retire,
    and the prover-run floor under an ``exhausted`` give-up.

    Both are static. Whether the skip protection currently applies is read from
    ``budget_curtailed`` in the graph state, which the budget monitor already sets and which a
    checkpoint carries — a flag here would shadow it and could disagree with it on resume."""
    protected: tuple[PropertyTitle, ...]
    min_give_up_attempts: int = FOCUS_MIN_GIVE_UP_ATTEMPTS
