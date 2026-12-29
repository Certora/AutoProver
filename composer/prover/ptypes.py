from enum import IntEnum, StrEnum
from typing import Literal, Optional, TypeVar
from dataclasses import dataclass, field

from pydantic import BaseModel, ConfigDict

StatusCodes = Literal["VERIFIED", "VIOLATED", "TIMEOUT", "ERROR", "SANITY_FAILED", "SKIPPED"]

class _Missing:
    pass

_MISSING = _Missing()

_T = TypeVar('_T')

def _default_or(
    curr: _T,
    update: _Missing | _T
) -> _T:
    if isinstance(update, _Missing):
        return curr
    else:
        return update

@dataclass(frozen=True)
class RulePath:
    rule: str
    contract: Optional[str] = None
    method: Optional[str] = None
    sanity: bool = False

    def copy(
            self,
            rule : str | _Missing = _MISSING,
            contract : str | None | _Missing = _MISSING,
            method : str | None | _Missing = _MISSING,
            sanity : bool | _Missing = _MISSING
    ) -> 'RulePath':
        return RulePath(
            rule=_default_or(self.rule, rule),
            contract=_default_or(self.contract, contract),
            method=_default_or(self.method, method),
            sanity=_default_or(self.sanity, sanity)
        )
    def pprint(self) -> str:
        if self.contract is not None:
            if self.method is None:
                return f"{self.rule} in contract {self.contract}"

        if self.method is not None:
            return f"{self.rule} for {self.method}"
        else:
            return self.rule



@dataclass(frozen=True)
class SourceSpan:
    file: str
    line: int

    def pprint(self) -> str:
        return f"{self.file}:{self.line}"


class GeneratedKind(StrEnum):
    """The kinds of assertion the Prover generates for itself, as ``assertOrigin`` names them."""

    LOOP_UNWINDING = "loopUnwinding"
    CANNOT_OVERFLOW = "cannotOverflow"
    UNRESOLVED_CPI = "unresolvedCpi"
    PANIC = "panic"
    HASHING_BOUND = "hashingBound"
    RECURSION_LIMIT = "recursionLimit"
    STACK_SIZE_LIMIT = "stackSizeLimit"
    UNRESOLVED_JUMP = "unresolvedJump"
    CONTRACT_CREATION_BOUND = "contractCreationBound"
    MEMCPY_OVERLAP = "memcpyOverlap"
    UNSUPPORTED_HOST_FUNCTION = "unsupportedHostFunction"


@dataclass(frozen=True)
class UserAssertion:
    """An assertion the rule wrote."""


@dataclass(frozen=True)
class UnknownKind:
    """A kind of generated assertion that a newer Prover names and :class:`GeneratedKind` does not."""

    name: str


@dataclass(frozen=True)
class GeneratedAssertion:
    """An assertion the Prover inserted."""

    kind: GeneratedKind | UnknownKind


@dataclass(frozen=True)
class UnclassifiedAssertion:
    """The Prover did not say where the assertion came from.

    The built-in rule checkers' assertions are reported this way, as are generated assertions the
    Prover has not given a kind.
    """


type AssertOrigin = UserAssertion | GeneratedAssertion | UnclassifiedAssertion


@dataclass(frozen=True)
class Counterexample:
    """One violated rule's counterexample: the failing execution, what it broke, and where.

    ``trace`` arrives already rendered, because how much of a call trace is worth showing is a
    per-chain question the parser answers (:class:`composer.prover.results.TraceShape`).
    ``origin`` is what :func:`classify_violation` decides from: whether the violation says anything
    about the *program* at all.
    """

    trace: str
    origin: AssertOrigin
    assertion: str | None = None
    source: SourceSpan | None = None

    def render(self) -> str:
        """The counterexample as an analyzer prompt reads it."""
        parts: list[str] = []
        if self.assertion:
            parts.append(f"<assert>{self.assertion}</assert>")
        if self.source is not None:
            parts.append(f"<source>{self.source.pprint()}</source>")
        parts.append(self.trace)
        return "<counterexample>" + "".join(parts) + "</counterexample>"


@dataclass(frozen=True)
class PropertyViolation:
    """The counterexample describes the program: the rule's own assertion failed, or the program
    did something the Prover checks on its behalf, such as panicking."""


@dataclass(frozen=True)
class IncompleteCheck:
    """An assertion the Prover generated for itself, because it reached a limit of its own.

    The check did not finish, so it says nothing about whether the rule's property holds. Show it to
    the author. Do not record it as a finding. It can still say something about the program: an
    unwinding stop means some loop can run past the bound. ``assertion`` is the Prover's message,
    which carries its own advice.
    """

    kind: GeneratedKind | UnknownKind
    assertion: str | None


#: Generated assertions that check the program itself rather than mark where the Prover gave up.
_PROGRAM_CHECKS = frozenset({GeneratedKind.PANIC, GeneratedKind.MEMCPY_OVERLAP})


def classify_violation(cex: Counterexample) -> PropertyViolation | IncompleteCheck:
    """Whether a violated rule found a bug or ran into the Prover's own limits.

    An unclassified assertion is treated as the rule's own. If the Prover leaves one of its own
    assertions untagged, the rule is reported as a finding when it is really an incomplete check.
    The opposite mistake, setting a real violation aside as an incomplete check, cannot come from
    a missing tag.

    A kind this version does not know is an incomplete check: the Prover says it generated the
    assertion, and most kinds are its limits. If the new kind checks the program instead, the rule
    cannot be accounted for until it is added to :data:`_PROGRAM_CHECKS`, rather than becoming a
    finding no one looked at.
    """
    match cex.origin:
        case GeneratedAssertion(kind=kind) if kind not in _PROGRAM_CHECKS:
            return IncompleteCheck(kind=kind, assertion=cex.assertion)
        case _:
            return PropertyViolation()


class AnalysisErrorKind(IntEnum):
    """The Solana Prover's analysis errors and warnings a recipe is pushed on, by the ``[NNNN]``
    code that starts their message. Errors are formatted by ``FormattedErrorMessage`` in the Prover's
    ``sbf/support/Errors.kt``. The oversized-frame warnings, 6002 and 6003 on a Prover newer than
    8.21.0, are built in ``sbf/support/OversizedFrameAlert.kt``."""

    INDETERMINATE_STACK_ACCESS = 3001
    UNKNOWN_PROVENANCE_DEREF = 3003
    DYNAMIC_MEMCPY = 3005
    STACK_POINTER_STORE = 3006
    ABSOLUTE_ADDRESS_DEREF = 3308
    STACK_SIZE_EXCEEDED = 6000
    HEAP_BOUND = 6001
    STACK_FRAME_OVERFLOW = 6002
    STACK_FRAME_OVER_COMPILED_SIZE = 6003


@dataclass(frozen=True)
class UnknownCode:
    """A ``[NNNN]`` code :class:`AnalysisErrorKind` does not list."""

    code: int


@dataclass(frozen=True)
class Uncoded:
    """A message with no ``[NNNN]`` code."""


@dataclass(frozen=True)
class ProverMessage:
    """An error or warning the Prover reported on a rule, whole, with the code that starts it."""

    code: AnalysisErrorKind | UnknownCode | Uncoded
    text: str


@dataclass
class RuleResult:
    """
    Rule result parsed out of SandboxedRunResult.
    name is the name of the rule, status is the status of the rule.
    A counterexample comes only with status == VIOLATED, and not always: a violation the Prover
    decides by static analysis has none (untraced_violation).

    ``messages`` holds what the Prover reported about the rule.
    """
    path: RulePath
    counterexample: Counterexample | None
    status: StatusCodes

    messages: list[ProverMessage] = field(default_factory=list)

    live_check_info : str | None = field(default=None)

    #: Whether the violated check is a ``satisfy``. ``None`` when the Prover does not say, as
    #: releases before its tree view reported ``isSatisfyRule`` do not.
    is_satisfy: bool | None = field(default=None)

    @property
    def name(self) -> str:
        return self.path.pprint()

    @property
    def cex_dump(self) -> str | None:
        """The counterexample as analysis prompts and report captures read it."""
        return None if self.counterexample is None else self.counterexample.render()

    @property
    def untraced_violation(self) -> str | None:
        """What to say of a violation that has no counterexample to analyze, with the Prover's own
        messages. ``None`` for any other result."""
        if self.status != "VIOLATED" or self.counterexample is not None:
            return None
        satisfy = [
            "The violated check is a `satisfy`: the violation means that no execution reaches its "
            "witness."
        ] if self.is_satisfy else []
        return "\n".join([
            "The Prover reported this violation without a counterexample, so there is no trace to "
            "analyze.",
            *satisfy,
            *(m.text for m in self.messages),
        ])


class AnalyzedDiagnosis(BaseModel):
    """A single root cause shared by one or more failing rule instances.

    Used internally by handlers (and by the codegen-side report store
    that ``cex_remediation`` looks up against). NOT part of the
    ``CexHandler`` interface — handlers that don't mint keyed
    diagnoses don't need to construct these.

    BaseModel rather than a frozen dataclass so that the report store
    can round-trip via ``model_dump()`` / ``model_validate()``. Pydantic
    v2 handles stdlib-dataclass fields like ``RulePath`` transparently
    inside a BaseModel.
    """

    model_config = ConfigDict(frozen=True)

    report_key: str
    diagnosis: str
    attributed_rules: list[RulePath]