"""Whether Lusterna's Lean statements say what the property says.

Lean checks a proof against its statement. Nothing in Lean checks the statement against the
property, so a separate structured call reads both, before any money goes into proofs.
"""

import logging
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from typing import TypedDict

from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, SystemMessage
from pydantic import BaseModel, Field

from composer.llm.structured import with_structured_output
from composer.spec.gen_types import TypedTemplate
from composer.spec.lusterna.functions import RustFunction
from composer.spec.source.report.schema import Fidelity
from composer.spec.types import PropertyTitle
from composer.templates.loader import load_jinja_template

_log = logging.getLogger(__name__)


class ReviewedStatement(BaseModel):
    theorem: str = Field(description="The theorem's full name, copied exactly from the listing.")
    why: str = Field(
        description="What the statement says, in one or two plain sentences, and how that compares "
        "with the claim. Name every precondition a real caller might not meet."
    )
    fidelity: Fidelity = Field(
        description="`faithful`: it states the claim, or one of the parts the claim divides into, "
        "under preconditions that only say the inputs are well formed. `narrower`: true to the "
        "claim but limited, by a precondition or by the cases it covers. `unfaithful`: it says "
        "something else, or nothing, for example because its preconditions cannot all hold or its "
        "conclusion follows from them alone."
    )


class StatementReview(BaseModel):
    """Every theorem, each judged once."""

    statements: list[ReviewedStatement]


@dataclass(frozen=True)
class StatedProperty:
    """One property as Lusterna formalized it."""

    title: PropertyTitle
    description: str
    claim: str
    functions: Sequence[RustFunction]
    #: The Lean file that holds the statements.
    source: str
    theorems: Sequence[str]


class _PromptParams(TypedDict):
    stated: Sequence[StatedProperty]
    definitions: Mapping[str, str]


_Prompt = TypedTemplate[_PromptParams]("lusterna_review_prompt.j2")


def validate_review(review: StatementReview, theorems: Collection[str]) -> str | None:
    """None when ``review`` judges each of ``theorems`` once and nothing else."""
    judged = [s.theorem for s in review.statements]
    errors: list[str] = []
    if unknown := sorted(set(judged) - set(theorems)):
        errors.append(f"These are not theorems in the listing: {unknown}.")
    if missing := sorted(set(theorems) - set(judged)):
        errors.append(f"These theorems are not judged: {missing}.")
    if len(judged) != len(set(judged)):
        errors.append("A theorem is judged more than once.")
    return "\n".join(errors) if errors else None


async def review_statements(
    llm: BaseChatModel,
    stated: Sequence[StatedProperty],
    definitions: Mapping[str, str],
    *,
    max_attempts: int = 2,
) -> dict[str, ReviewedStatement]:
    """Judge each theorem of ``stated``. ``definitions`` maps the files the statements import, other
    than the translated program, to their text.

    Raises ``ValueError`` when no attempt validates.
    """
    theorems = {t for p in stated for t in p.theorems}
    messages: list[BaseMessage] = [
        SystemMessage(load_jinja_template("lusterna_review_system.j2")),
        HumanMessage(
            _Prompt.bind({"stated": stated, "definitions": definitions}).render_to(
                load_jinja_template
            )
        ),
    ]
    bound = with_structured_output(llm, StatementReview)
    problem: str | None = None
    for attempt in range(max_attempts):
        result = await bound.ainvoke(messages)
        assert isinstance(result, StatementReview)
        problem = validate_review(result, theorems)
        if problem is None:
            return {s.theorem: s for s in result.statements}
        _log.warning("lusterna statement review rejected (attempt %d): %s", attempt + 1, problem)
        messages = [
            *messages,
            AIMessage(content=result.model_dump_json()),
            HumanMessage(f"That answer was rejected:\n\n{problem}\n\nProduce a corrected answer."),
        ]
    raise ValueError(f"No valid statement review after {max_attempts} attempts: {problem}")
