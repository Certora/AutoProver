"""The Solana Prover's warnings about functions it treated as external.

An external call writes nothing but its return value, so these are the places the model can be
unsound without any verdict saying so. The SBF inliner raises one such alert per rule it
translates, in the job's alert report. The text is the Prover's own and is kept whole; the
function names it lists are read out of it for :func:`grouped`.
"""

import re
from dataclasses import dataclass
from enum import StrEnum

from composer.prover.results import AlertReport

_EXTERNALS_ALERT = "The following functions are neither inlined nor summarized"

_NAME_LIST = re.compile(r"\[(.*)\]\s*$", re.DOTALL)


@dataclass(frozen=True)
class ExternalWarnings:
    """Distinct external-function warnings, sorted. Empty when the run raised none."""

    messages: tuple[str, ...] = ()


def external_warnings(alerts: AlertReport) -> ExternalWarnings:
    return ExternalWarnings(
        tuple(sorted({m for m in alerts.messages if _EXTERNALS_ALERT in m}))
    )


class ExternalKind(StrEnum):
    """What an external call leaves out of the model, by the function's name.

    A name gets a kind other than ``MAY_WRITE`` only when it says what the call would have done.
    The name carries no signature, so anything else is assumed to take a pointer and write
    through it.
    """

    #: Writes through a pointer argument as far as the name says. A rule that reads what it
    #: would have written reads the old contents.
    MAY_WRITE = "may_write"
    #: Drop glue and reference-count release. Frees nothing the model tracks, but what a type's own
    #: ``Drop`` writes is lost: a dropped `RefCell` guard keeps its borrow flag set.
    DROP = "drop"
    #: Comparison: reads its arguments, and only its result is lost, which is arbitrary.
    COMPARISON = "comparison"
    #: Text formatting. The text is not written, which matters only to a rule that reads it.
    FORMATTING = "formatting"
    #: A panic the Prover does not know aborts. The call returns, so the path goes on past it.
    PANIC = "panic"


_KIND_PATTERNS: tuple[tuple[ExternalKind, re.Pattern[str]], ...] = (
    (
        ExternalKind.DROP,
        re.compile(
            r"^core::ptr::drop_in_place<|^alloc::(rc::Rc|sync::Arc)<.*>::drop_slow(_\d+)?$"
        ),
    ),
    (
        ExternalKind.COMPARISON,
        re.compile(
            # `<T as Trait<U>>::eq`, or `module::<impl Trait<U> for T>::eq`.
            r"(as|<impl) core::(cmp::(PartialEq|PartialOrd|Ord)"
            r"|slice::cmp::Slice(PartialEq|PartialOrd|Ord))(<.*>)?( for .*)?>"
            r"::(eq|ne|cmp|partial_cmp|lt|le|gt|ge|equal|not_equal|compare|partial_compare)(_\d+)?$"
        ),
    ),
    (
        ExternalKind.FORMATTING,
        re.compile(
            r"as core::fmt::(Display|Debug)>::fmt(_\d+)?$"
            r"|^(core::fmt|alloc::fmt)::"
            r"|^(anchor_lang::error|anchor_lang_error)::ErrorCode::name(_\d+)?$"
        ),
    ),
    (
        ExternalKind.PANIC,
        re.compile(
            r"^core::panicking::"
            # Not all of `std::panicking`: its `try` runs a closure, which may write.
            r"|^std::panicking::(begin_panic|rust_panic)"
            r"|^(core|alloc)::.*_(fail|failed)(_rt|::do_panic(::runtime)?)?(_\d+)?$"
        ),
    ),
)


def external_kind(name: str) -> ExternalKind:
    for kind, pattern in _KIND_PATTERNS:
        if pattern.search(name):
            return kind
    return ExternalKind.MAY_WRITE


@dataclass(frozen=True)
class ExternalFunctions:
    """The function names across a run's warnings, distinct and sorted, under their kinds.

    ``unread`` holds any warning whose name list could not be read, whole.
    """

    may_write: tuple[str, ...] = ()
    drop: tuple[str, ...] = ()
    comparison: tuple[str, ...] = ()
    formatting: tuple[str, ...] = ()
    panic: tuple[str, ...] = ()
    unread: tuple[str, ...] = ()


def _names(message: str) -> list[str] | None:
    found = _NAME_LIST.search(message)
    if found is None:
        return None
    parts = _split_top_level(found.group(1))
    if parts is None:
        return None
    return [n.strip() for n in parts if n.strip()] or None


def _split_top_level(names: str) -> list[str] | None:
    """Split on the commas between names, not those inside a name's generic arguments.

    None when the brackets do not balance, since the commas between names cannot then be told
    from the others.
    """
    parts: list[str] = []
    depth = 0
    start = 0
    for i, ch in enumerate(names):
        if ch in "<([":
            depth += 1
        elif ch in ">)]" and not names.startswith("->", i - 1):
            depth -= 1
            if depth < 0:
                return None
        elif ch == "," and depth == 0:
            parts.append(names[start:i])
            start = i + 1
    if depth != 0:
        return None
    parts.append(names[start:])
    return parts


def grouped(warnings: ExternalWarnings) -> ExternalFunctions:
    by_kind: dict[ExternalKind, set[str]] = {kind: set() for kind in ExternalKind}
    unread: list[str] = []
    for message in warnings.messages:
        names = _names(message)
        if names is None:
            unread.append(message)
            continue
        for name in names:
            by_kind[external_kind(name)].add(name)
    return ExternalFunctions(
        may_write=tuple(sorted(by_kind[ExternalKind.MAY_WRITE])),
        drop=tuple(sorted(by_kind[ExternalKind.DROP])),
        comparison=tuple(sorted(by_kind[ExternalKind.COMPARISON])),
        formatting=tuple(sorted(by_kind[ExternalKind.FORMATTING])),
        panic=tuple(sorted(by_kind[ExternalKind.PANIC])),
        unread=tuple(unread),
    )
