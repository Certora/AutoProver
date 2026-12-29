"""Choosing which properties to hand to Lusterna when the Prover times out.

Lusterna proves statements about functions in Lean. It has no path explosion and no solver time
limit, but it cannot take an instruction handler, and it costs dollars per property. When a run has
timed-out rules, one structured call sorts the properties those rules were for: a candidate, with
the functions a proof would be about, or unsuited, with the reason.

The model never decides which functions exist or which of them Lusterna can take. It picks from a
listing read out of the source (:class:`~composer.spec.lusterna.functions.FunctionIndex`), and an
answer naming anything else is refused.
"""

import logging
from collections.abc import Collection, Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Literal, TypedDict

from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, SystemMessage
from pydantic import BaseModel, Field

from composer.llm.structured import with_structured_output
from composer.spec.gen_types import TypedTemplate
from composer.spec.lusterna.functions import FunctionIndex, RustFunction
from composer.spec.types import PropertyFormulation, PropertyTitle, RuleName
from composer.templates.loader import load_jinja_template

_log = logging.getLogger(__name__)


class ProverOutlook(StrEnum):
    """Whether more work with the Prover is expected to establish what timed out."""

    LIKELY = "likely"
    UNCERTAIN = "uncertain"
    UNLIKELY = "unlikely"


class Obstacle(StrEnum):
    """Why a property is no use to Lusterna."""

    ACCOUNTS = "accounts"
    OUTSIDE_THE_PROGRAM = "outside_the_program"
    INLINE_IN_HANDLER = "inline_in_handler"
    NOT_BLOCKED = "not_blocked"


class Candidate(BaseModel):
    """A property Lusterna could establish, or establish the core of."""

    kind: Literal["candidate"]
    functions: list[str] = Field(
        description="The functions the proof would be about, each path copied exactly from the "
        "listing. Usually one to three: the ones that compute what the property is about, not every "
        "helper they call."
    )
    claim: str = Field(
        description="What a proof about those functions would establish, in one or two sentences, "
        "stated over their inputs and outputs. It must be a consequence of the property as "
        "written, never a stronger or a different statement."
    )
    left_out: str | None = Field(
        description="What the property says that the claim does not cover, such as the handler's "
        "account checks. Null only when the claim is the whole property."
    )
    importance: int = Field(
        ge=0, le=100, description="How badly users are hurt if the claim is false."
    )
    outlook: ProverOutlook = Field(
        description="Whether the author will likely establish this claim with the Prover by "
        "reworking the rule. `likely`: the rule is needlessly heavy, and a standard rework such as "
        "splitting it or driving a smaller function should clear it. `unlikely`: the cost is in "
        "the claim itself, such as wide multiplication and division, or a data structure walked "
        "to any depth. `uncertain`: neither is clear."
    )


class Unsuited(BaseModel):
    """A property not worth handing to Lusterna."""

    kind: Literal["unsuited"]
    obstacle: Obstacle = Field(
        description="`accounts`: every function that decides it takes accounts. "
        "`outside_the_program`: it is decided by a CPI, a syscall or a dependency. "
        "`inline_in_handler`: it is decided by code written inside an instruction handler, with no "
        "function of its own. `not_blocked`: the timed-out rules are not what the property needs, "
        "for example because other rules already establish it."
    )
    why: str = Field(description="One sentence naming the code that decides the property.")


class Triage(BaseModel):
    """What to do with one property that has a timed-out rule."""

    property_title: PropertyTitle = Field(description="The title, copied exactly from the listing.")
    rules: list[RuleName] = Field(description="The timed-out rules that were for this property.")
    decision: Candidate | Unsuited


class TriageReport(BaseModel):
    """Every property the timed-out rules were for, each decided once."""

    triaged: list[Triage]


@dataclass(frozen=True)
class TimedOutRule:
    name: RuleName
    #: The Prover's account of where the time went, when it gave one.
    statistics: str | None


@dataclass(frozen=True)
class TimedOutRun:
    """What the selection reads: a harness with timed-out rules, and the program it checks."""

    properties: Sequence[PropertyFormulation]
    harness: str
    timed_out: Sequence[TimedOutRule]
    program: FunctionIndex
    #: The author's edited copies of program files. Lusterna runs on the program as shipped, so a
    #: function only these define cannot be named.
    edited: FunctionIndex


@dataclass(frozen=True)
class Chosen:
    """A candidate and the property it came from."""

    title: PropertyTitle
    rules: Sequence[RuleName]
    candidate: Candidate


#: Characters of function bodies to show. Past it, functions are listed by signature alone.
_BODY_BUDGET = 40_000


@dataclass(frozen=True)
class Shown:
    """The program functions put in front of the model."""

    with_body: Sequence[RustFunction]
    signature_only: Sequence[RustFunction]
    takes_accounts: Sequence[RustFunction]
    only_in_edits: Sequence[RustFunction]

    @property
    def nameable(self) -> set[str]:
        return {f.path for f in (*self.with_body, *self.signature_only)}


def shown_functions(run: TimedOutRun) -> Shown:
    """The functions the harness names, and those they call, down to two calls away."""
    named = run.program.used_by(run.harness)
    edited_only = [f for f in run.edited.used_by(run.harness) if run.program.get(f.path) is None]
    reached = {f.path: f for f in named}
    frontier = [*named, *edited_only]
    for _ in range(2):
        frontier = [
            callee
            for caller in frontier
            for callee in run.program.used_by(caller.body)
            if callee.path not in reached
        ]
        reached |= {f.path: f for f in frontier}
    plain = [f for f in reached.values() if not f.takes_accounts]
    spent, with_body, signature_only = 0, [], []
    for function in plain:
        spent += len(function.source)
        (with_body if spent <= _BODY_BUDGET else signature_only).append(function)
    return Shown(
        with_body=with_body,
        signature_only=signature_only,
        takes_accounts=[f for f in reached.values() if f.takes_accounts],
        only_in_edits=edited_only,
    )


def validate_triage(
    report: TriageReport,
    *,
    titles: Collection[PropertyTitle],
    timed_out: Collection[RuleName],
    nameable: Collection[str],
) -> str | None:
    """None when every timed-out rule is accounted for and every name is one that was offered."""
    errors: list[str] = []
    seen: set[PropertyTitle] = set()
    for triage in report.triaged:
        title = triage.property_title
        if title not in titles:
            errors.append(f"{title!r} is not a property in the listing.")
        if title in seen:
            errors.append(f"Property {title!r} appears more than once.")
        seen.add(title)
        if unknown := [r for r in triage.rules if r not in timed_out]:
            errors.append(f"Property {title!r} names rules that did not time out: {unknown}.")
        match triage.decision:
            case Candidate(functions=[]):
                errors.append(f"Candidate {title!r} names no function.")
            case Candidate(functions=functions):
                if unknown := [f for f in functions if f not in nameable]:
                    errors.append(
                        f"Candidate {title!r} names {unknown}, which the listing does not offer. "
                        "Name an offered function, or mark the property unsuited."
                    )
            case Unsuited():
                pass
    if missing := set(timed_out) - {r for t in report.triaged for r in t.rules}:
        errors.append(f"No property accounts for the timed-out rules {sorted(missing)}.")
    return "\n".join(errors) if errors else None


def choose(report: TriageReport, *, excluding: Collection[PropertyTitle] = ()) -> list[Chosen]:
    """The candidates in the order to spend on them, without the properties already chosen.

    A claim the Prover will likely establish anyway goes last, however important it is.
    """
    chosen = [
        Chosen(t.property_title, t.rules, t.decision)
        for t in report.triaged
        if isinstance(t.decision, Candidate) and t.property_title not in excluding
    ]
    return sorted(
        chosen,
        key=lambda c: (c.candidate.outlook is ProverOutlook.LIKELY, -c.candidate.importance),
    )


class _PromptParams(TypedDict):
    properties: Sequence[PropertyFormulation]
    harness: str
    timed_out: Sequence[TimedOutRule]
    shown: Shown


_Prompt = TypedTemplate[_PromptParams]("lusterna_selection_prompt.j2")


async def triage_timeouts(
    llm: BaseChatModel, run: TimedOutRun, *, max_attempts: int = 2
) -> TriageReport:
    """Sort the properties behind ``run``'s timed-out rules, with a corrective retry.

    Raises ``ValueError`` when no attempt validates. The caller's Prover work does not depend on
    the answer.
    """
    shown = shown_functions(run)
    messages: list[BaseMessage] = [
        SystemMessage(load_jinja_template("lusterna_selection_system.j2")),
        HumanMessage(
            _Prompt.bind({
                "properties": run.properties,
                "harness": run.harness,
                "timed_out": run.timed_out,
                "shown": shown,
            }).render_to(load_jinja_template)
        ),
    ]
    bound = with_structured_output(llm, TriageReport)
    problem: str | None = None
    for attempt in range(max_attempts):
        result = await bound.ainvoke(messages)
        assert isinstance(result, TriageReport)
        problem = validate_triage(
            result,
            titles={p.title for p in run.properties},
            timed_out={r.name for r in run.timed_out},
            nameable=shown.nameable,
        )
        if problem is None:
            return result
        _log.warning("lusterna selection rejected (attempt %d): %s", attempt + 1, problem)
        messages = [
            *messages,
            AIMessage(content=result.model_dump_json()),
            HumanMessage(f"That answer was rejected:\n\n{problem}\n\nProduce a corrected answer."),
        ]
    raise ValueError(f"No valid selection after {max_attempts} attempts: {problem}")
