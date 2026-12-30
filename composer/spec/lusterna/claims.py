"""Looking for a counterexample to each claim before a run is paid for.

A claim is one model's restatement of a property, and it can say more than the property does. Lean
then spends its effort refuting the wording. A second reader looks for an input on which the claim
is false. When the property survives that input, the claim is restated without it. When it does not,
the claim stays as it is, because the input may show a defect. Either way the counterexample goes
with the claim into the report.
"""

import logging
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from itertools import chain
from typing import Literal, Self, TypedDict

from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, SystemMessage
from pydantic import BaseModel, Field

from composer.llm.structured import with_structured_output
from composer.spec.gen_types import TypedTemplate
from composer.spec.lusterna.functions import FunctionIndex, RustFunction
from composer.spec.types import PropertyTitle
from composer.templates.loader import load_jinja_template

_log = logging.getLogger(__name__)

_COUNTEREXAMPLE = (
    "A well-formed state and arguments, what the functions do on them step by step, and the part of "
    "the claim that comes out false."
)


class Stands(BaseModel):
    """No counterexample was found."""

    kind: Literal["stands"]


class Overstated(BaseModel):
    """The claim is false on an input on which the property, as written, is not violated."""

    kind: Literal["overstated"]
    counterexample: str = Field(description=_COUNTEREXAMPLE)
    restated: str = Field(
        description="The claim, changed only so that it no longer covers the inputs of the "
        "counterexample. Name the inputs it excludes by their values, never by what the program does "
        "with them."
    )


class Contradicted(BaseModel):
    """The claim is false on an input on which the property is violated too."""

    kind: Literal["contradicted"]
    counterexample: str = Field(description=_COUNTEREXAMPLE)


type ClaimVerdict = Stands | Overstated | Contradicted


class CheckedClaim(BaseModel):
    property_title: PropertyTitle = Field(description="The title, copied exactly from the listing.")
    verdict: ClaimVerdict


class ClaimCheck(BaseModel):
    """Every claim, each decided once."""

    claims: list[CheckedClaim]


#: Characters of called functions to show with a claim. Past it, they are listed by signature.
_CALLED_BUDGET = 80_000


@dataclass(frozen=True)
class ProposedClaim:
    title: PropertyTitle
    description: str
    claim: str
    functions: Sequence[RustFunction]
    #: What the functions call, directly or not.
    called: Sequence[RustFunction]
    #: The rest of what they call, too much to show in full.
    signature_only: Sequence[RustFunction]

    @classmethod
    def read_from(
        cls,
        program: FunctionIndex,
        functions: Sequence[RustFunction],
        *,
        title: PropertyTitle,
        description: str,
        claim: str,
    ) -> Self:
        """The claim with the code that decides it. The nearest calls are shown first."""
        left, called, signature_only = _CALLED_BUDGET, [], []
        for function in chain.from_iterable(program.callees(functions)):
            if len(function.source) <= left:
                left -= len(function.source)
                called.append(function)
            else:
                signature_only.append(function)
        return cls(title, description, claim, functions, called, signature_only)


class _PromptParams(TypedDict):
    proposed: Sequence[ProposedClaim]


_Prompt = TypedTemplate[_PromptParams]("lusterna_claims_prompt.j2")


def validate_check(check: ClaimCheck, proposed: Sequence[ProposedClaim]) -> str | None:
    """None when ``check`` decides each claim once and every restatement is a new claim."""
    claims = {p.title: p.claim for p in proposed}
    decided = [c.property_title for c in check.claims]
    errors: list[str] = []
    if unknown := sorted(set(decided) - set(claims)):
        errors.append(f"These are not properties in the listing: {unknown}.")
    if missing := sorted(set(claims) - set(decided)):
        errors.append(f"These claims are not decided: {missing}.")
    if len(decided) != len(set(decided)):
        errors.append("A claim is decided more than once.")
    for each in check.claims:
        match each.verdict:
            case Overstated(restated=restated) if (
                restated.strip() in ("", claims.get(each.property_title, "").strip())
            ):
                errors.append(f"The claim for {each.property_title!r} is not restated.")
            case _:
                pass
    return "\n".join(errors) if errors else None


async def check_claims(
    llm: BaseChatModel, proposed: Sequence[ProposedClaim], *, max_attempts: int = 2
) -> Mapping[PropertyTitle, ClaimVerdict]:
    """Decide each claim of ``proposed``.

    Raises ``ValueError`` when no attempt validates.
    """
    messages: list[BaseMessage] = [
        SystemMessage(load_jinja_template("lusterna_claims_system.j2")),
        HumanMessage(_Prompt.bind({"proposed": proposed}).render_to(load_jinja_template)),
    ]
    bound = with_structured_output(llm, ClaimCheck)
    problem: str | None = None
    for attempt in range(max_attempts):
        result = await bound.ainvoke(messages)
        assert isinstance(result, ClaimCheck)
        problem = validate_check(result, proposed)
        if problem is None:
            return {c.property_title: c.verdict for c in result.claims}
        _log.warning("lusterna claim check rejected (attempt %d): %s", attempt + 1, problem)
        messages = [
            *messages,
            AIMessage(content=result.model_dump_json()),
            HumanMessage(f"That answer was rejected:\n\n{problem}\n\nProduce a corrected answer."),
        ]
    raise ValueError(f"No valid claim check after {max_attempts} attempts: {problem}")
