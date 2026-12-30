"""The Solana Prover's warnings about functions it treated as external.

An external call returns an arbitrary value and may write everything its pointer arguments reach,
so these are the places a rule can fail where the program is correct. The Prover assumes such a
call changes no pointer, and that drop glue and formatting write nothing a rule reads, so they are
also where a verdict can rest on an assumption. The Prover raises these alerts in the job's alert
report. The text is the Prover's own and is kept whole; the function names it lists are read out of
it for :func:`grouped`.
"""

import re
from dataclasses import dataclass
from enum import StrEnum

from composer.prover.results import AlertReport

_EXTERNALS_ALERT = "The following functions are neither inlined nor summarized"
#: Raised for recursive functions while the recursion bound is 0. They are also named in
#: :data:`_EXTERNALS_ALERT`.
_RECURSIVE_ALERT = "The following recursive functions are not inlined"

_NAME_LIST = re.compile(r"\[(.*)\]\s*$", re.DOTALL)


@dataclass(frozen=True)
class ExternalWarnings:
    """Distinct external-function warnings, sorted. Empty when the run raised none."""

    messages: tuple[str, ...] = ()


def external_warnings(alerts: AlertReport) -> ExternalWarnings:
    return ExternalWarnings(
        tuple(sorted({
            m for m in alerts.messages if _EXTERNALS_ALERT in m or _RECURSIVE_ALERT in m
        }))
    )


class ExternalKind(StrEnum):
    """What an external call leaves out of the model, by the function's name.

    A name gets a kind other than ``MAY_WRITE`` only when it says what the call would have done.
    The name carries no signature, so anything else is assumed to take a pointer and write
    through it.
    """

    #: May write what its pointer arguments reach. A rule that reads that memory afterwards
    #: reads arbitrary values.
    MAY_WRITE = "may_write"
    #: Drop glue and reference-count release. Frees nothing the model tracks, and is assumed to write
    #: nothing, so what a type's own ``Drop`` writes is lost: a dropped `RefCell` guard keeps its
    #: borrow flag set.
    DROP = "drop"
    #: Comparison: reads its arguments, and only its result is lost, which is arbitrary.
    COMPARISON = "comparison"
    #: Text formatting. Assumed to write nothing a rule reads.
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

    ``recursive`` holds the names from the recursive-function warning, whatever their kind: a
    recursion bound inlines them, so they are under no other kind. ``unread`` holds any warning
    whose name list could not be read, whole.
    """

    may_write: tuple[str, ...] = ()
    drop: tuple[str, ...] = ()
    comparison: tuple[str, ...] = ()
    formatting: tuple[str, ...] = ()
    panic: tuple[str, ...] = ()
    recursive: tuple[str, ...] = ()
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
    recursive: set[str] = set()
    unread: list[str] = []
    for message in warnings.messages:
        names = _names(message)
        if names is None:
            unread.append(message)
        elif _RECURSIVE_ALERT in message:
            recursive.update(names)
        else:
            for name in names:
                by_kind[external_kind(name)].add(name)

    def of_kind(kind: ExternalKind) -> tuple[str, ...]:
        return tuple(sorted(by_kind[kind] - recursive))

    return ExternalFunctions(
        may_write=of_kind(ExternalKind.MAY_WRITE),
        drop=of_kind(ExternalKind.DROP),
        comparison=of_kind(ExternalKind.COMPARISON),
        formatting=of_kind(ExternalKind.FORMATTING),
        panic=of_kind(ExternalKind.PANIC),
        recursive=tuple(sorted(recursive)),
        unread=tuple(unread),
    )
