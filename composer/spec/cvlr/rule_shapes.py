"""What each rule in a CVLR harness checks, read from the harness source.

A rule is a ``satisfy`` rule when the code it runs reaches ``cvlr_satisfy!``, and an
``assert`` rule otherwise. A verified ``satisfy`` rule shows that one execution exists. It
does not show that a property holds on all of them, so the report must not count it as one.

A rule's *family* is the declaration that generated it together with other rules: a
``macro_rules!`` macro whose body declares a ``#[rule]``, or a ``cvlr_rules!`` invocation.
Fifty rules from one macro are one check written fifty times, and the report counts them
that way.

The prover's results carry neither fact: a ``satisfy`` rule's verdict reads VERIFIED, and a
verified rule has no source location. The source is read with a scanner, not a parser. It
skips comments and string literals, matches brackets, and follows calls only to functions
defined in the same harness. A rule it cannot place is left out of the result rather than
guessed.
"""

import dataclasses
import re
from collections.abc import Collection, Iterator, Mapping
from dataclasses import dataclass

from composer.spec.cvlr.harness import GeneratedHarness
from composer.spec.source.report.collect import Verdict
from composer.spec.source.report.schema import RuleKind, RuleName, StandIn

_SATISFY = "cvlr_satisfy!"
_IDENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_FN = re.compile(r"\bfn\s+([A-Za-z_][A-Za-z0-9_]*)")
_MACRO_RULES = re.compile(r"\bmacro_rules!\s*([A-Za-z_][A-Za-z0-9_]*)\s*")
_INVOCATION = re.compile(r"\b([A-Za-z_][A-Za-z0-9_]*)!\s*(?=[({\[])")
_CVLR_RULES_NAME = re.compile(r"\bname\s*:\s*\"([^\"]+)\"")
_CVLR_RULES_BASES = re.compile(r"\bbases\s*:\s*\[([^\]]*)\]")
_CALL = re.compile(r"\b([A-Za-z_][A-Za-z0-9_]*)\s*(?:::<[^>]*>)?\s*\(")
_OPEN = {"(": ")", "[": "]", "{": "}"}


@dataclass(frozen=True)
class RuleShape:
    kind: RuleKind
    #: The macro or ``cvlr_rules!`` name that declared this rule along with others. ``None``
    #: for a rule declared on its own.
    family: str | None


def rule_shapes(source: str, rules: Collection[str]) -> dict[str, RuleShape]:
    """The shape of each rule in ``rules`` the scanner can place in ``source``."""
    code = _blank_comments_and_strings(source)
    fns = dict(_items(code, _FN))
    macros = {name: body for name, body in _items(code, _MACRO_RULES) if "#[rule]" in body}
    generated = _generated(code, source, macros, rules)
    family_sizes: dict[str, int] = {}
    for family, _ in generated.values():
        family_sizes[family] = family_sizes.get(family, 0) + 1

    shapes: dict[str, RuleShape] = {}
    for rule in rules:
        if rule in generated:
            family, text = generated[rule]
            shapes[rule] = RuleShape(
                kind=_kind(text, fns),
                family=family if family_sizes[family] > 1 else None,
            )
        elif rule in fns:
            shapes[rule] = RuleShape(kind=_kind(fns[rule], fns), family=None)
    return shapes


def _generated(
    code: str, source: str, macros: dict[str, str], rules: Collection[str]
) -> dict[str, tuple[str, str]]:
    """rule -> (family, the code it runs) for every rule a macro or ``cvlr_rules!`` declares."""
    out: dict[str, tuple[str, str]] = {}
    for m in _INVOCATION.finditer(code):
        name = m.group(1)
        if name != "cvlr_rules" and name not in macros:
            continue
        end = _closing(code, m.end())
        if end is None:
            continue
        args = code[m.end() + 1 : end]
        if name == "cvlr_rules":
            for rule in _cvlr_rules_names(source[m.end() + 1 : end]):
                if rule in rules:
                    out.setdefault(rule, (_cvlr_rules_family(source[m.end() + 1 : end]), args))
            continue
        for ident in set(_IDENT.findall(args)) & set(rules):
            out.setdefault(ident, (name, macros[name] + args))
    return out


def _cvlr_rules_family(cvlr_rules_args: str) -> str:
    found = _CVLR_RULES_NAME.search(cvlr_rules_args)
    return found.group(1) if found else "cvlr_rules"


def _cvlr_rules_names(args: str) -> Iterator[str]:
    """The rules a ``cvlr_rules!`` invocation declares: ``<name>_<base>``, a ``base_`` prefix
    stripped from each base."""
    name = _CVLR_RULES_NAME.search(args)
    bases = _CVLR_RULES_BASES.search(args)
    if name is None or bases is None:
        return
    for base in _IDENT.findall(bases.group(1)):
        yield f"{name.group(1)}_{base.removeprefix('base_')}"


def _kind(text: str, fns: dict[str, str]) -> RuleKind:
    seen: set[str] = set()
    pending = [text]
    while pending:
        body = pending.pop()
        if _SATISFY in body:
            return "satisfy"
        for callee in _CALL.findall(body):
            if callee in fns and callee not in seen:
                seen.add(callee)
                pending.append(fns[callee])
    return "assert"


def _items(code: str, header: re.Pattern[str]) -> Iterator[tuple[str, str]]:
    """(name, body) for each ``header`` match followed by a bracketed body."""
    for m in header.finditer(code):
        start = _first_open(code, m.end())
        if start is None:
            continue
        end = _closing(code, start)
        if end is not None:
            yield m.group(1), code[start + 1 : end]


def _first_open(code: str, at: int) -> int | None:
    """The ``{`` that opens the body after ``at``, skipping a signature's parentheses and a
    return type; ``None`` when a ``;`` ends the item first."""
    i = at
    while i < len(code):
        c = code[i]
        if c == "{":
            return i
        if c == ";":
            return None
        if c in "([":
            end = _closing(code, i)
            if end is None:
                return None
            i = end
        i += 1
    return None


def _closing(code: str, start: int) -> int | None:
    """Index of the bracket closing the one at ``start``."""
    opener = code[start]
    closer = _OPEN.get(opener)
    if closer is None:
        return None
    depth = 0
    for i in range(start, len(code)):
        c = code[i]
        if c in _OPEN:
            depth += 1
        elif c in _OPEN.values():
            depth -= 1
            if depth == 0:
                return i
    return None


def _blank_comments_and_strings(source: str) -> str:
    """``source`` with every comment and every string or char literal's contents replaced by
    spaces, so offsets still line up and brackets inside them do not count."""
    out = list(source)
    i, n = 0, len(source)

    def blank(a: int, b: int) -> None:
        for k in range(a, b):
            if out[k] != "\n":
                out[k] = " "

    while i < n:
        c = source[i]
        if source.startswith("//", i):
            end = source.find("\n", i)
            end = n if end < 0 else end
            blank(i, end)
            i = end
        elif source.startswith("/*", i):
            depth, j = 1, i + 2
            while j < n and depth:
                if source.startswith("/*", j):
                    depth, j = depth + 1, j + 2
                elif source.startswith("*/", j):
                    depth, j = depth - 1, j + 2
                else:
                    j += 1
            blank(i, j)
            i = j
        elif c == "r" and (raw := re.match(r'r(#*)"', source[i:])) is not None:
            close = '"' + raw.group(1)
            end = source.find(close, i + len(raw.group(0)))
            end = n if end < 0 else end + len(close)
            blank(i + len(raw.group(0)), end - len(close))
            i = end
        elif c == '"':
            j = i + 1
            while j < n and source[j] != '"':
                j += 2 if source[j] == "\\" else 1
            blank(i + 1, min(j, n))
            i = j + 1
        elif c == "'" and (lit := re.match(r"'(\\.[^']*|[^'\\])'", source[i:])) is not None:
            blank(i + 1, i + len(lit.group(0)) - 1)
            i += len(lit.group(0))
        else:
            i += 1
    return "".join(out)


def with_rule_shapes(
    harness: GeneratedHarness, verdicts: Mapping[RuleName, Verdict]
) -> dict[RuleName, Verdict]:
    """``verdicts`` with each rule's kind and family from the harness source, and the stand-in
    the author declared for it.

    A family's size counts every rule the build declared, so a job that ran only some of a
    family's rules still reports them as one family."""
    shapes = rule_shapes(harness.harness, set(verdicts) | set(harness.declared_rules))
    stand_ins = {
        s.rule: StandIn(function=s.function, reason=s.reason)
        for s in harness.rule_subjects
        if s.reason is not None
    }
    out: dict[RuleName, Verdict] = {}
    for name, v in verdicts.items():
        shape = shapes.get(name)
        out[name] = dataclasses.replace(
            v,
            kind=shape.kind if shape else None,
            family=shape.family if shape else None,
            stand_in=stand_ins.get(name),
        )
    return out
