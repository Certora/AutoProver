"""The functions of a Rust crate, as candidates for a Lean proof.

Lusterna is pointed at functions, by path. This reads a crate's source far enough to list them and
to tell which ones it cannot be pointed at: one that takes Solana accounts does not translate.
"""

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from composer.spec.cvlr.rust_source import body_span, code_positions

_FN = re.compile(r"\bfn\s+(?P<name>\w+)")
_MOD = re.compile(r"\bmod\s+(?P<name>\w+)\s*(?=\{)")
#: Only at the start of a line: ``impl`` in a signature is a type, not a block.
_IMPL = re.compile(r"^[ \t]*(?:unsafe\s+)?(?P<keyword>impl)\b", re.MULTILINE)
#: The ``for`` of ``impl Trait for Type``, not of a ``for<'a>`` bound.
_FOR = re.compile(r"\bfor\b(?!\s*<)")
_TEST_ONLY = re.compile(r"#\[(?:cfg\(test\)|test)\]\s*(?:#\[[^\]]*\]\s*)*(?:pub(?:\([^)]*\))?\s+)?$")
_SELF = re.compile(r"\(\s*(?:&\s*(?:'\w+\s+)?)?(?:mut\s+)?self\b")
_LAST_IDENT = re.compile(r"(\w+)\s*(?:<.*)?$", re.DOTALL)

#: Types that stand for an account or a set of them in a signature.
_ACCOUNT_TYPE = re.compile(
    r"\b(?:AccountInfo|AccountView|AccountLoader|Context|Signer|UncheckedAccount|"
    r"InterfaceAccount|SystemAccount)\b|\b(?:Account|Program|Interface|Sysvar)\s*<"
)

_TYPE_DEFINITION = re.compile(r"^\s*(?:pub(?:\([^)]*\))?\s+)?(?:struct|enum|union)\s+(\w+)", re.MULTILINE)
_ACCOUNTS_STRUCT = re.compile(
    r"#\[derive\([^)]*\bAccounts\b[^)]*\)\]\s*(?:#\[[^\]]*\]\s*)*(?:pub(?:\([^)]*\))?\s+)?struct\s+(\w+)"
)


@dataclass(frozen=True)
class RustFunction:
    """One function with a body, named by its path from the crate root."""

    path: str
    signature: str
    #: A method of an Anchor accounts struct, which reaches accounts through ``self``.
    of_accounts_struct: bool
    #: The type whose ``impl`` block holds it. None for a free function.
    impl_type: str | None

    @property
    def name(self) -> str:
        return self.path.rsplit("::", 1)[1]

    @property
    def takes_accounts(self) -> bool:
        return self.of_accounts_struct or _ACCOUNT_TYPE.search(self.signature) is not None


def types_in(file: PurePosixPath, source: str) -> list[tuple[str, str]]:
    """The name and path of each type ``source`` defines at the top of its module."""
    module = "::".join(("crate", *_module_path(file)))
    code = set(code_positions(source, 0))
    return [
        (m[1], f"{module}::{m[1]}")
        for m in _TYPE_DEFINITION.finditer(source)
        if m.start(1) in code
    ]


def _module_path(file: PurePosixPath) -> tuple[str, ...]:
    parts = file.with_suffix("").parts
    return parts[:-1] if parts[-1] in ("lib", "main", "mod") else parts


def _impl_type(head: str) -> str | None:
    """The type an ``impl`` header is for, without its path and generics."""
    subject = re.split(r"\bwhere\b", head)[0]
    if len(split := _FOR.split(subject)) > 1:
        subject = split[-1]
    else:
        subject = _without_leading_generics(subject)
    subject = subject.strip().lstrip("&").strip()
    named = _LAST_IDENT.search(re.split(r"<", subject, maxsplit=1)[0].strip())
    return named[1] if named is not None else None


def _without_leading_generics(head: str) -> str:
    text = head.strip()
    if not text.startswith("<"):
        return text
    depth = 0
    for i, c in enumerate(text):
        depth += (c == "<") - (c == ">" and text[i - 1] != "-")
        if depth == 0:
            return text[i + 1 :]
    return text


def functions_in(file: PurePosixPath, source: str) -> list[RustFunction]:
    """The functions ``source`` defines. ``file`` is relative to the crate's ``src``."""
    code = set(code_positions(source, 0))
    scopes: list[tuple[int, int, str]] = []
    impls: list[tuple[int, int, str]] = []
    excluded: list[tuple[int, int]] = []
    for m in _MOD.finditer(source):
        if m.start() not in code or (span := body_span(source, m.start())) is None:
            continue
        if _TEST_ONLY.search(source, max(0, m.start() - 200), m.start()):
            excluded.append(span)
        scopes.append((*span, m["name"]))
    for m in _IMPL.finditer(source):
        at = m.start("keyword")
        if at not in code or (span := body_span(source, at)) is None:
            continue
        head = source[m.end() : span[0]]
        if (name := _impl_type(head)) is not None:
            scopes.append((*span, name))
            impls.append((*span, name))
    scopes.sort()
    module = _module_path(file)
    accounts_structs = set(_ACCOUNTS_STRUCT.findall(source))
    found: list[RustFunction] = []
    for m in _FN.finditer(source):
        at = m.start()
        if at not in code or any(lo < at < hi for lo, hi in excluded):
            continue
        if _TEST_ONLY.search(source, max(0, at - 200), at):
            continue
        if (span := body_span(source, at)) is None:
            continue
        inside = [name for lo, hi, name in scopes if lo < at < hi]
        found.append(
            RustFunction(
                path="::".join(("crate", *module, *inside, m["name"])),
                signature=" ".join(source[at : span[0]].split()),
                of_accounts_struct=bool(accounts_structs.intersection(inside))
                and _SELF.search(source, at, span[0]) is not None,
                impl_type=next((name for lo, hi, name in impls if lo < at < hi), None),
            )
        )
    return found


class FunctionIndex:
    """The functions of one crate, by path."""

    def __init__(
        self, functions: Iterable[RustFunction], types: Iterable[tuple[str, str]] = ()
    ) -> None:
        self._types: dict[str, set[str]] = {}
        for name, path in types:
            self._types.setdefault(name, set()).add(path)
        self._by_path: dict[str, RustFunction] = {}
        for function in functions:
            # Two bodies behind opposite `cfg`s share a path. The first stands for both.
            if function.path not in self._by_path:
                self._by_path[function.path] = function

    @classmethod
    def of_sources(cls, sources: Mapping[PurePosixPath, str]) -> "FunctionIndex":
        files = sorted(sources.items())
        return cls(
            (f for file, text in files for f in functions_in(file, text)),
            (t for file, text in files for t in types_in(file, text)),
        )

    @classmethod
    def of_crate(cls, src: Path, *, exclude: Iterable[str] = ()) -> "FunctionIndex":
        """Index the crate whose sources are under ``src``. ``exclude`` names top-level modules
        that are not the program, such as the one holding the CVLR harness."""
        skipped = set(exclude)
        return cls.of_sources({
            PurePosixPath(rel.as_posix()): file.read_text(errors="replace")
            for file in src.rglob("*.rs")
            if (rel := file.relative_to(src)).with_suffix("").parts[0] not in skipped
        })

    def get(self, path: str) -> RustFunction | None:
        return self._by_path.get(path)

    def compiler_path(self, function: RustFunction) -> str:
        """The path the compiler gives ``function``, from the crate root.

        A method belongs to its type, wherever the ``impl`` block is written.
        """
        if function.impl_type is None:
            return function.path
        homes = self._types.get(function.impl_type, set())
        if len(homes) != 1:
            return function.path
        (home,) = homes
        return f"{home}::{function.name}"

    def paths(self) -> list[str]:
        return list(self._by_path)
