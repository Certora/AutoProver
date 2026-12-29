"""Why the Prover could not establish a property, in a form a program can read.

The author's prose stays the account a person reads. These types say the same thing to whatever
decides what to do next with the property.
"""

from enum import StrEnum

from pydantic import BaseModel, Field


class BlockerKind(StrEnum):
    TIMEOUT = "timeout"
    LOOP_BOUND = "loop_bound"
    ANALYSIS_ERROR = "analysis_error"
    UNMODELED_CALL = "unmodeled_call"
    UNOBSERVABLE_FAILURE = "unobservable_failure"
    OTHER = "other"

    @property
    def label(self) -> str:
        match self:
            case BlockerKind.TIMEOUT:
                return "Timeout"
            case BlockerKind.LOOP_BOUND:
                return "Loop bound"
            case BlockerKind.ANALYSIS_ERROR:
                return "Prover error"
            case BlockerKind.UNMODELED_CALL:
                return "Unmodeled call"
            case BlockerKind.UNOBSERVABLE_FAILURE:
                return "Failure path not observable"
            case BlockerKind.OTHER:
                return "Other limitation"


class Blocker(BaseModel):
    """The Prover limitation that kept a claim from being established, and where it was hit."""

    kind: BlockerKind = Field(
        description="`timeout`: a rule stating the claim came back TIMEOUT. `loop_bound`: a loop or "
        "recursion runs past the bound the unit is checked under. `analysis_error`: the Prover "
        "stopped with an error code or refused the code. `unmodeled_call`: the claim depends on "
        "what a CPI, a syscall or an address derivation does, and the Prover has no model of it. "
        "`unobservable_failure`: the claim is that a call succeeds or fails, and its failure path "
        "cannot be analyzed. `other`: any other limitation of the Prover. When several apply, give "
        "the one that would still block the claim if the rest were lifted."
    )
    functions: list[str] = Field(
        description="The program functions that decide the claim, as paths from the crate root, "
        "e.g. `crate::state::reserve::deposit`. Name the innermost function that computes what the "
        "claim is about. Name an instruction handler only when nothing it calls decides the claim."
    )


class Unestablished(BaseModel):
    """The part of a property that its rules do not establish."""

    part: str = Field(
        description="What the rules do not establish, and why: a conjunct whose rules timed out "
        "and were dropped, an entry point no rule reaches, a range a rule holds only under a "
        "pinned value."
    )
    blocker: Blocker | None = Field(
        default=None,
        description="The Prover limitation that kept this part from being established. Omit it when "
        "the cause is not a limitation of the Prover: the program violates the part, or another "
        "unit owns it.",
    )
