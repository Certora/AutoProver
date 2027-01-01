"""The `as` conversions in a program's source that may narrow an integer.

A scan, not an analysis: it reads the text, so it cannot see the type of the value converted, and
some of the sites it lists widen or keep the width. The property extractor reads the code around
each one and decides. What it leaves out is what never loses a value the program computed: a
literal, a constant, an enum discriminant, a type's `MAX`/`MIN`/`BITS`, and code that only tests
or verifies the program.
"""

import re
from dataclasses import dataclass
from pathlib import Path

_NARROW_TARGETS = ("u8", "u16", "u32", "i8", "i16", "i32")

_CAST = re.compile(r"\bas\s+(" + "|".join(_NARROW_TARGETS) + r")\b")

#: The operand just before `as`, when it is a single path or literal rather than an expression
#: ending in `)` or `]`.
_OPERAND = re.compile(r"([A-Za-z0-9_:.*&]+)\s*$")

_LITERAL = re.compile(
    r"^[-*&]*(true|false|(0x[0-9A-Fa-f_]+?|\d[\d_]*)(_?[iu](8|16|32|64|128|size))?)$"
)
_CONSTANT = re.compile(r"(^|::)[A-Z][A-Z0-9_]*$")
_ENUM_VARIANT = re.compile(r"(^|::)[A-Z][A-Za-z0-9]*::[A-Z][A-Za-z0-9]*$")
_TYPE_BOUND = re.compile(r"::(MAX|MIN|BITS)$")

#: Directories whose code never runs on chain.
_EXCLUDED_DIRS = frozenset({"tests", "test", "certora", "benches", "examples", "target"})

#: Past this many sites the list stops being read; the extractor is told how many were left out.
MAX_SITES = 60


@dataclass(frozen=True)
class NarrowingCast:
    """An `as` conversion to an integer type of 32 bits or fewer, at its first site.

    ``repeats`` counts the other sites that convert an operand of the same name to the same type,
    which a program that re-derives one value in every handler (a PDA bump) has dozens of."""

    path: str
    line: int
    code: str
    target: str
    repeats: int


@dataclass(frozen=True)
class NarrowingCasts:
    """The sites a scan found, in source order, and how many past :data:`MAX_SITES` it dropped."""

    sites: list[NarrowingCast]
    omitted: int


def _keeps_every_value(operand: str) -> bool:
    bare = operand.lstrip("*&")
    return bool(
        _LITERAL.match(operand)
        or _CONSTANT.search(bare)
        or _ENUM_VARIANT.search(bare)
        or _TYPE_BOUND.search(bare)
    )


#: Casts of an operand of one name are listed together, though two functions may mean different
#: values by it; an expression is its own site.
type _SiteKey = tuple[str, str] | tuple[str, int, str, str]


@dataclass(frozen=True)
class _Cast:
    #: The single path or literal converted, or ``None`` for an expression.
    operand: str | None
    target: str


def _casts_in_line(text: str) -> list[_Cast]:
    casts: list[_Cast] = []
    for match in _CAST.finditer(text):
        found = _OPERAND.search(text[: match.start()])
        operand = None if found is None else found.group(1)
        if operand is not None and _keeps_every_value(operand):
            continue
        casts.append(_Cast(operand, match.group(1)))
    return casts


def _program_lines(source: str) -> list[tuple[int, str]]:
    """The file's lines up to its first `#[cfg(test)]`, without comments.

    Test modules sit at the end of a file by convention, so the cut drops them. A file whose test
    module comes first loses the code after it: those casts go unlisted, never listed wrongly."""
    lines: list[tuple[int, str]] = []
    for number, raw in enumerate(source.splitlines(), start=1):
        stripped = raw.strip()
        if stripped.startswith("#[cfg(test)]"):
            break
        code = raw.split("//", 1)[0]
        if code.strip():
            lines.append((number, code))
    return lines


def scan_narrowing_casts(src_dir: Path, relative_to: Path) -> NarrowingCasts:
    """Every narrowing `as` cast under ``src_dir``, with paths relative to ``relative_to``.

    A missing directory has no sites. A file that resolves outside ``relative_to`` is not read."""
    if not src_dir.is_dir():
        return NarrowingCasts(sites=[], omitted=0)
    first: dict[_SiteKey, tuple[str, int, str, str]] = {}
    counts: dict[_SiteKey, int] = {}
    root = relative_to.resolve()
    for path in sorted(src_dir.rglob("*.rs")):
        if _EXCLUDED_DIRS.intersection(path.relative_to(src_dir).parts[:-1]):
            continue
        if not path.resolve().is_relative_to(root):
            continue
        try:
            source = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        shown = path.relative_to(relative_to).as_posix()
        for number, code in _program_lines(source):
            for cast in _casts_in_line(code):
                key: _SiteKey = (
                    (cast.operand, cast.target)
                    if cast.operand is not None
                    else (shown, number, code, cast.target)
                )
                first.setdefault(key, (shown, number, code.strip(), cast.target))
                counts[key] = counts.get(key, 0) + 1
    sites = [
        NarrowingCast(path, line, code, target, repeats=counts[key] - 1)
        for key, (path, line, code, target) in first.items()
    ]
    return NarrowingCasts(sites=sites[:MAX_SITES], omitted=max(0, len(sites) - MAX_SITES))
