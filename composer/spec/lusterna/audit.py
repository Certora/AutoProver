"""Checking a Lusterna run's proofs without taking its word for them.

Are the statements the ones that were reviewed? :func:`altered_files` compares the files. Does Lean
accept the proofs, and from which axioms? The project is rebuilt, the kernel replays every module of
it (:func:`replay_command`), and :data:`AXIOMS_PROGRAM` walks each proof for the axioms under it.

The replay and the walk are both needed. A file can switch the kernel off while it is compiled, which
only the replay sees. It can also redefine ``#print axioms``, so the walk reads the compiled constants
with the extensions of the project's modules not loaded.
"""

import json
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass

#: The axioms Lean's own library rests on.
STANDARD_AXIOMS = frozenset({"propext", "Classical.choice", "Quot.sound"})
#: What a proof with a hole in it depends on.
HOLE = "sorryAx"

#: Prints, as JSON, the modules its first argument imports and the axioms under each theorem the
#: other arguments name, or null for a name that is not a theorem.
AXIOMS_PROGRAM = """\
import Lean
open Lean

partial def walk (env : Environment) (name : Name) : StateM (NameSet × NameSet) Unit := do
  if (← get).1.contains name then return
  modify fun (seen, axioms) => (seen.insert name, axioms)
  let some info := env.find? name | return
  if info matches .axiomInfo _ then
    modify fun (seen, axioms) => (seen, axioms.insert name)
  let body := (info.value? (allowOpaque := true)).map (·.getUsedConstants) |>.getD #[]
  let constructors := match info with
    | .inductInfo i => i.ctors.toArray
    | _ => #[]
  for used in info.type.getUsedConstants ++ body ++ constructors do
    walk env used

def main (args : List String) : IO Unit := do
  let path := ((← IO.getEnv "LEAN_PATH").getD "").splitOn ":" |>.map System.FilePath.mk
  initSearchPath (← findSysroot) path
  let module :: theorems := args | throw (IO.userError "no module given")
  let env ← importModules #[{module := module.toName}] {} (loadExts := false)
  let axiomsOf (name : String) : Json := match env.find? name.toName with
    | some (.thmInfo _) =>
      let ((), (_, axioms)) := (walk env name.toName).run ({}, {})
      toJson (axioms.toList.map toString)
    | _ => Json.null
  IO.println <| Json.compress <| Json.mkObj [
    ("modules", toJson (env.header.moduleNames.toList.map toString)),
    ("axioms", Json.mkObj (theorems.map fun name => (name, axiomsOf name)))]
"""


@dataclass(frozen=True)
class CompiledModule:
    """What :data:`AXIOMS_PROGRAM` found in one module."""

    imports: Sequence[str]
    #: By theorem. One that is absent is not a theorem of the module.
    axioms: Mapping[str, frozenset[str]]


def read_axioms(output: str) -> CompiledModule | None:
    """The answer of :data:`AXIOMS_PROGRAM` in ``output``, or None when there is none."""
    for line in reversed(output.splitlines()):
        try:
            match json.loads(line):
                case {"modules": [*modules], "axioms": {**axioms}}:
                    return CompiledModule(
                        modules, {t: frozenset(a) for t, a in axioms.items() if a is not None}
                    )
                case _:
                    continue
        except json.JSONDecodeError:
            continue
    return None


def replay_command(module: str) -> tuple[str, ...]:
    """What makes the kernel check ``module`` again, to run in the environment of ``lake env``."""
    return ("leanchecker", module)


#: A declaration that gives a name a meaning.
_DEFINES = re.compile(
    r"^\s*(?:@\[[^\]]*\]\s*)*(?:(?:private|protected|noncomputable|unsafe|partial|local|scoped)\s+)*"
    r"(?:def|abbrev|theorem|lemma|instance|structure|class|inductive|axiom|opaque)\s+(?P<name>[\w.']+)"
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


def _opens_more(line: str, candidate: str, reviewed: str) -> bool:
    """Whether ``candidate`` is the ``open`` command ``line`` with further names, none of which
    ``reviewed`` uses. Such a name cannot change what ``reviewed`` says."""
    before, after = _NAMED_OPEN.match(line), _NAMED_OPEN.match(candidate)
    if before is None or after is None or before["command"] != after["command"]:
        return False
    kept, now = set(before["names"].split()), set(after["names"].split())
    return kept <= now and not any(re.search(rf"\b{re.escape(n)}\b", reviewed) for n in now - kept)


def _redefines(line: str, reviewed: str) -> bool:
    """Whether ``line`` declares a name that ``reviewed`` already uses for something."""
    declared = _DEFINES.match(line)
    if declared is None:
        return False
    name = declared["name"].rsplit(".", 1)[-1]
    return re.search(rf"(?<![\w']){re.escape(name)}(?![\w'])", reviewed) is not None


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
    return not any(_REINTERPRETS.match(line) or _redefines(line, reviewed) for line in added)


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
