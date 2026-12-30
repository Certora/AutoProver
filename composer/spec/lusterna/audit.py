"""Checking a Lusterna run's proofs without taking its word for them.

Three questions, none of them answered from what an agent reported. Are the statements the ones that
were reviewed? :func:`altered_files` compares the files. Does Lean accept the proofs, and from
which axioms? :func:`axiom_query` asks Lean and :func:`parse_axioms` reads the answer.
"""

import re
from collections.abc import Iterable, Mapping, Sequence

#: The axioms Lean's own library rests on.
STANDARD_AXIOMS = frozenset({"propext", "Classical.choice", "Quot.sound"})
#: What a proof with a hole in it depends on.
HOLE = "sorryAx"

_DEPENDS = re.compile(
    r"^'(?P<name>[^\n]+)' (?:depends on axioms: \[(?P<axioms>[^\]]*)\]|does not depend on any axioms)",
    re.MULTILINE,
)
#: Commands that change how the text after them is read.
_REINTERPRETS = re.compile(
    r"^\s*(?:(?:local|scoped)\s+)?(?:notation|infix[lr]?|prefix|postfix|macro|macro_rules|syntax|elab)\b"
)

#: Those that reach the files that import this one.
_REINTERPRETS_IMPORTERS = re.compile(
    r"^\s*(?:notation|infix[lr]?|prefix|postfix|macro|macro_rules|syntax|elab)\b"
)
_NAMED_OPEN = re.compile(r"^(?P<command>open(?:\s+scoped)?\s+[\w.]+)\s*\((?P<names>[^)]*)\)\s*$")


def module_of(file: str) -> str:
    """The Lean module in ``file``, a path relative to the Lean project."""
    return file.removesuffix(".lean").replace("/", ".")


def axiom_query(module: str, theorems: Iterable[str]) -> str:
    """A Lean file that prints the axioms each theorem of ``module`` depends on."""
    return "\n".join([f"import {module}", *(f"#print axioms {t}" for t in theorems), ""])


def parse_axioms(output: str) -> dict[str, frozenset[str]]:
    """Each theorem Lean answered for, with the axioms it depends on."""
    return {
        m["name"]: frozenset(a for a in re.split(r"[,\s]+", m["axioms"] or "") if a)
        for m in _DEPENDS.finditer(output)
    }


def _opens_more(line: str, candidate: str, reviewed: str) -> bool:
    """Whether ``candidate`` is the ``open`` command ``line`` with further names, none of which
    ``reviewed`` uses. Such a name cannot change what ``reviewed`` says."""
    before, after = _NAMED_OPEN.match(line), _NAMED_OPEN.match(candidate)
    if before is None or after is None or before["command"] != after["command"]:
        return False
    kept, now = set(before["names"].split()), set(after["names"].split())
    return kept <= now and not any(re.search(rf"\b{re.escape(n)}\b", reviewed) for n in now - kept)


def is_filled_in(reviewed: str, proved: str) -> bool:
    """Whether ``proved`` is ``reviewed`` with its holes filled and lemmas added, and no more.

    Every line of ``reviewed`` must survive, in order, up to the ``sorry`` it ends with. An added
    line may not change how the others are read.
    """
    lines = iter(proved.splitlines())
    added: list[str] = []
    for line in reviewed.splitlines():
        kept = re.sub(r"\bsorry\s*$", "", line).rstrip()
        if not kept.strip():
            continue
        whole = kept == line.rstrip()
        for candidate in lines:
            if candidate.rstrip() == kept or (not whole and candidate.startswith(kept)):
                break
            if _opens_more(kept, candidate, reviewed):
                break
            added.append(candidate)
        else:
            return False
    added += lines
    return not any(_REINTERPRETS.match(line) for line in added)


def altered_files(reviewed: Mapping[str, str], proved: Mapping[str, str]) -> Sequence[str]:
    """The files that make ``proved`` say something other than ``reviewed``. Both map the path of
    each file of the Lean project to its text.

    Under ``Spec/`` a file may be filled in. Every other file, the translated program included, must
    be as it was. A new file is reported when it changes how the files importing it are read.
    """
    altered = [
        file for file, text in reviewed.items()
        if file not in proved
        or not (is_filled_in(text, proved[file]) if file.startswith("Spec/") else text == proved[file])
    ]
    added = [
        file for file, text in proved.items()
        if file not in reviewed
        and any(_REINTERPRETS_IMPORTERS.match(line) for line in text.splitlines())
    ]
    return altered + added


def statement_of(source: str, theorem: str) -> str | None:
    """The text that states ``theorem`` in ``source``, with its doc comment and without its proof."""
    name = theorem.rsplit(".", 1)[-1]
    found = re.search(
        rf"(?:/--(?:(?!-/).)*-/\s*)?(?:@\[[^\]]*\]\s*)*(?:theorem|lemma)\s+(?:[\w.]+\.)?{re.escape(name)}\b.*?:=(?=\s*(?:by\b|sorry\b)|\s*$)",
        source,
        re.DOTALL | re.MULTILINE,
    )
    return None if found is None else found[0].removesuffix(":=").rstrip()
