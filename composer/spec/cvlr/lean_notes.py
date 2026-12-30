"""What the agents of a unit are told about properties settled in Lean while they work."""

from collections.abc import Sequence
from typing import TypedDict

from composer.spec.gen_types import TypedTemplate
from composer.spec.source.report.schema import LeanAttempt
from composer.templates.loader import load_jinja_template


class _Params(TypedDict):
    established: Sequence[LeanAttempt]


_ForAuthor = TypedTemplate[_Params]("cvlr/lean_for_author.j2")
_ForJudge = TypedTemplate[_Params]("cvlr/lean_for_judge.j2")


def author_note(established: Sequence[LeanAttempt]) -> str | None:
    """Text for a Prover run with timeouts. None when Lean has settled nothing."""
    return _render(_ForAuthor, established)


def judge_note(established: Sequence[LeanAttempt]) -> str | None:
    """Text for a review. None when Lean has settled nothing."""
    return _render(_ForJudge, established)


def _render(template: TypedTemplate[_Params], established: Sequence[LeanAttempt]) -> str | None:
    if not established:
        return None
    return template.bind({"established": established}).render_to(load_jinja_template).strip()
