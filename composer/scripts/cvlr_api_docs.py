"""Producer: the CVLR crates' rustdoc → the ``cvlr_api_kb`` manifest.

The compiler emits the item list, the signatures, the doc comments and the re-export targets, so
this is cargo plus a JSON walk, with no model and no API key. It sits beside :mod:`composer.scripts.ragbuild` (the manual's producer) and emits the same manifest format
(``docs/rag-import-format.md``), so :mod:`composer.scripts.rag_import` ingests it with no changes.

**What it emits, and what it deliberately does not.** Entries carry a *contract*: the item's
signature, the crate that defines it, its feature gate, its deprecation, the facade paths it is
reachable by, and whatever the crate documents. Not its implementation. rustdoc agrees on the one
case where the distinction is sharp — a ``macro`` item carries the macro's *matchers* with the
body elided as ``{ ... }``, which is the call signature and nothing more. An expansion is an
implementation detail, and a corpus the author treats as authoritative is the wrong place for one:
it invites a dependency on a binding name that is nobody's promise.

**Three things the walk has to get right**, each of which a naive pass gets wrong:

* **Methods are not path-addressable.** ``NativeIntU64::u64_max`` has no entry in rustdoc's
  ``paths`` — it lives inside an ``impl``, and a trait's methods inside the trait.
  :meth:`CrateDocs.inherent_members` is why inherent impls are walked.
* **The definition path rarely compiles.** ``clog`` is defined as ``cvlr_log::log::cvlr_log``, in
  a private module, and reached as ``cvlr::clog``. :func:`index_family` walks every crate's module
  tree the way the compiler resolves it, globs and re-exports included, so each entry names the
  crate that *defines* it and lists every path that reaches it, one a scaffolded project can
  write first.
* **Trait-impl methods are mechanical.** Twenty ``Add``/``Sub``/``Mul`` impls make twenty entries
  that answer a question nobody asks while burying the ones people do. Their methods are not
  emitted; the type's entry names the traits it implements instead.

**Every example that claims to compile has compiled.** The doc comments' code blocks reach the
corpus inside an item's prose, and an author copies them. :func:`gate_examples` type-checks every
block rustdoc would build — ``cargo check``, host target, offline, in one invocation — against the
whole pinned family, which is what a doctest of any one crate can name. A block that fails is
dropped from the corpus and named in the log and in the ``--undocumented`` report; one that
rustdoc would not build (``ignore``, ``text``, ``compile_fail``) is kept under a label saying it
was not compiled, so nothing in the corpus reads as checked that was not. Upstream examples may
lean on doctest context this does not reproduce, which is why a failure drops the block rather than
the build; the build fails only when the check itself cannot run.

**Documenting a working copy.** ``--crate-source`` points the probe at a local CVLR checkout:
every CVLR package that checkout defines replaces the crates.io release through
``[patch.crates-io]``, so the pin still decides *which* crates the corpus holds and the checkout
decides what is in them. That is how doc comments get read before they are published.

The rows it emits are what the same crates emit once released: a checkout corpus exists to be
tried by an author agent, so it carries no caveat the released one would not. The manifest's
``source`` line and the log record where the build came from.

Run it through ``scripts/populate_cvlr_rag.sh``, or directly::

    uv run --no-sync python -m composer.scripts.cvlr_api_docs --chain solana \
        --output cvlr_api_kb.rag.json

rustdoc runs under :data:`PINNED_NIGHTLY` unless ``--toolchain`` names another, since
``--output-format json`` is nightly-only and :mod:`composer.cargo.rustdoc` reads one schema. Each
documented generation's probe resolves against a checked-in ``Cargo.lock`` under
:data:`PROBE_LOCKS_DIR` (``--locked`` unless ``--crate-source`` patches in a local checkout, which
seeds from the lockfile so unrelated transitive crates stay put). It needs a populated cargo
registry and passes ``--offline`` unless ``--fetch`` is set, so a warm cache needs no network. Run
with ``--update-locks`` after bumping pins in :mod:`composer.spec.cvlr.reference`. The example
check runs under the default toolchain.
"""

import argparse
import asyncio
import logging
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
from collections import Counter
from collections.abc import Container, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, replace
from enum import StrEnum
from types import MappingProxyType
from typing import Literal

from pydantic import JsonValue

from composer.cargo import rustdoc

from composer.cargo.metadata import CratePackage, Workspace
from composer.cargo.doctest import (
    Failed,
    FenceClass,
    GateUnavailable,
    Verdict,
    check_examples,
    fence_marker,
    fences,
    reveal_hidden_lines,
)
from composer.rag.import_format import (
    EmbeddedBlock,
    EmbeddedBlockKind,
    EmbeddedGroup,
    ManualBlock,
    ManualBlockKind,
    ManualSection,
    RagManifest,
)
from composer.spec.cvlr.crates import CVLR_PREFIX
from composer.spec.cvlr.reference import REFERENCE_SET, ChainReference, GitCommit, generations
from composer.rag.cvlr_api import SURFACE_HEADING, ApiPath

_log = logging.getLogger(__name__)

#: A dated nightly whose rustdoc emits :data:`composer.cargo.rustdoc.FORMAT_VERSION`, and the
#: toolchain rustdoc runs under unless the caller names another. Moving one means moving the other.
PINNED_NIGHTLY = "nightly-2026-07-06"

#: The probe crate's own name. The family is the CVLR packages the probe resolves, which excludes the
#: probe itself as a workspace member (:func:`_family_packages`).
PROBE_PACKAGE = "cvlr-api-probe"
#: The crate the examples are compiled in. Kept apart from the probe so the probe's dependency
#: block stays exactly the reference set.
EXAMPLES_PACKAGE = "cvlr-api-examples"

#: Checked-in ``Cargo.lock`` files for each documented generation's probe crate
#: (:func:`probe_lockfile`). Keeping them checked in isolates corpus builds and integration tests
#: from live crates.io drift on archived SDKs (such as ``solana-program`` 1.18) and from MSRV
#: bumps against :data:`PINNED_NIGHTLY`.
PROBE_LOCKS_DIR = pathlib.Path(__file__).resolve().parent / "cvlr_probe_locks"


class RustdocUnavailable(RuntimeError):
    """cargo could not produce rustdoc JSON, so there is no corpus to emit."""


@dataclass(frozen=True)
class Published:
    """The crate as crates.io publishes it, at the release the reference set pins."""

    def describe(self) -> str:
        return "the published release"


@dataclass(frozen=True)
class LocalCheckout:
    """A working copy documented in place of the published release.

    Two paths because they answer different questions. :attr:`root` is what the caller pointed at
    and what a reader recognizes; :attr:`crate_dir` is the package's own directory, which is what
    ``[patch.crates-io]`` has to name.
    """

    root: pathlib.Path
    crate_dir: pathlib.Path
    #: The crate's version in the checkout, as cargo reports it. A generation that pins the crate
    #: at another version does not take this checkout (:func:`sources_for`).
    version: str
    #: ``git describe`` of :attr:`root`, ``-dirty`` included. The only thing that distinguishes
    #: one build of a checkout from another, and uncommitted edits are the case that matters.
    revision: str

    def describe(self) -> str:
        return f"{self.root} @ {self.revision}"


@dataclass(frozen=True)
class ReleaseCommit:
    """A release the reference set reads from the commit it was cut from, because crates.io does
    not have it yet (:class:`~composer.spec.cvlr.reference.GitCommit`)."""

    commit: GitCommit

    def describe(self) -> str:
        return f"{self.commit.repo} @ {self.commit.rev[:12]}"


#: Where one crate's documentation came from. A corpus mixes them: a caller who points at the
#: ``cvlr`` checkout still gets ``cvlr-solana`` from wherever the reference set reads it. It
#: reaches the manifest's source line, the undocumented report and the log, and deliberately not
#: the rows.
type Origin = Published | LocalCheckout | ReleaseCommit


class ItemKind(StrEnum):
    """What a corpus entry is. The three procedural-macro kinds are told apart because each is
    written differently: ``thing!()``, ``#[rule]``, ``#[derive(Nondet)]``."""

    MODULE = "module"
    FUNCTION = "function"
    MACRO = "macro"
    PROC_MACRO = "proc_macro"
    PROC_ATTRIBUTE = "proc_attribute"
    PROC_DERIVE = "proc_derive"
    STRUCT = "struct"
    ENUM = "enum"
    UNION = "union"
    TRAIT = "trait"
    TRAIT_ALIAS = "trait_alias"
    TYPE_ALIAS = "type_alias"
    CONSTANT = "constant"
    STATIC = "static"

    @property
    def label(self) -> str:
        return self.value.replace("_", " ")


#: rustdoc documents the one build the probe makes, so every gate it reports held there. A crate
#: may define the same name differently under the opposite ``cfg`` (``cvlr_vacuity_check!`` has
#: one arm per setting of ``vacuity``), and that arm is invisible here.


@dataclass(frozen=True)
class FeatureGate:
    """``#[cfg(feature = "...")]``: one cargo feature, and nothing else, decides it."""

    feature: str

    def describe(self) -> str:
        return (
            f"Behind the `{self.feature}` cargo feature, which the documented build enables; "
            f"without it this definition is absent."
        )

    def label(self) -> str:
        return f"feature `{self.feature}`"


@dataclass(frozen=True)
class CfgGate:
    """Any other ``cfg`` predicate, given as written: ``any(...)``, ``all(...)``, a target."""

    predicate: str

    def describe(self) -> str:
        return (
            f"Compiled under `cfg({self.predicate})`, which holds in the documented build; "
            f"where it does not, the crate may define this differently or not at all."
        )

    def label(self) -> str:
        return f"`cfg({self.predicate})`"


type Gate = FeatureGate | CfgGate


@dataclass(frozen=True)
class Item:
    """One entry in the corpus: what a caller needs in order to write the call."""

    #: The name a caller writes, ``cvlr_assert_le`` or ``NativeIntU64::u64_max``.
    name: str
    kind: ItemKind
    #: The crate that *defines* it, in cargo's spelling.
    crate: str
    #: The shallowest path that compiles, ``cvlr_asserts::cvlr_assert_le``. ``None`` for an
    #: associated item, whose type's path is the addressable one.
    path: str | None
    signature: str
    docs: str | None = None
    #: The ``cfg`` this item is compiled under, when rustdoc records one. A helper that exists but
    #: is gated is a compile error that reads like a missing item.
    gate: Gate | None = None
    deprecated: str | None = None
    #: Paths this item is also reachable by, through a facade re-export.
    aliases: tuple[str, ...] = ()
    #: For a type: the traits implemented for it. Named rather than given an entry each.
    traits: tuple[str, ...] = ()

    def body(self) -> list[tuple[str, str]]:
        """``(kind, text)`` pairs, where kind is ``"text"`` or ``"code"``.

        One shape for both products; each converts it to its own block type.
        """
        out: list[tuple[str, str]] = [
            ("text", f"`{self.name}` — {self.kind.label}, defined in `{self.crate}`.")
        ]
        out.append(("code", self.signature))
        if self.docs:
            out.append(("text", self.docs))
        if self.path is not None:
            out.append(("text", f"Path: `{self.path}`"))
        if self.aliases:
            reachable = ", ".join(f"`{a}`" for a in self.aliases)
            out.append(("text", f"Also reachable as {reachable}."))
        if self.traits:
            out.append(("text", f"Implements: {', '.join(f'`{t}`' for t in self.traits)}."))
        if self.gate is not None:
            out.append(("text", self.gate.describe()))
        if self.deprecated:
            out.append(("text", f"Deprecated: {self.deprecated}"))
        return out


@dataclass(frozen=True)
class ItemRef:
    """An item, by the crate that defines it and its id in that crate's own rustdoc.

    Ids are per payload, and a payload names another crate's items by their definition path
    instead, so this is the one key the walk uses across crates.
    """

    crate: str
    id: rustdoc.Id


#: Where a name lives. An explicit item hides a glob-imported one only within its namespace:
#: ``cvlr_log`` the function and ``cvlr_log!`` the macro coexist.
type Namespace = Literal["type", "value", "macro"]


@dataclass(frozen=True)
class DeclaredCrates:
    """The crates a scaffolded project declares, in module spelling."""

    #: Declared by every project on the generation.
    always: frozenset[str]
    #: Declared only for a program that calls for them
    #: (:attr:`~composer.spec.cvlr.reference.ChainReference.conditional`).
    conditionally: frozenset[str] = frozenset()

    @classmethod
    def of(cls, reference: ChainReference) -> "DeclaredCrates":
        def spelled(crates: Iterable[str]) -> frozenset[str]:
            return frozenset(name.replace("-", "_") for name in crates)

        always = spelled(c.name for c in reference.scaffold_crates())
        documented = spelled(c.name for c in reference.documented().scaffold_crates())
        return cls(always, documented - always)

    def __contains__(self, crate: object) -> bool:
        return crate in self.always or crate in self.conditionally

    def rank(self, crate: str) -> int:
        """How widely a path through ``crate`` compiles: everywhere, only where the crate is
        called for, or nowhere."""
        if crate in self.always:
            return 0
        return 1 if crate in self.conditionally else 2


@dataclass
class CrateDocs:
    """One crate's rustdoc, and the walk over it."""

    name: str
    version: str
    crate: rustdoc.Crate

    @property
    def module_name(self) -> str:
        """The crate's name as Rust paths spell it."""
        return self.name.replace("-", "_")

    @property
    def paths(self) -> dict[rustdoc.Id, rustdoc.ItemSummary]:
        return self.crate.paths

    @property
    def local_crate_id(self) -> int:
        return self.crate.index[self.crate.root].crate_id

    @property
    def root(self) -> ItemRef:
        return ItemRef(self.name, self.crate.root)

    def own_items(self) -> Iterator[tuple[rustdoc.Id, rustdoc.Item]]:
        """This crate's items. A payload carries every dependency's items too, and attributing
        those here would file the same item under several crates."""
        local = self.local_crate_id
        return ((i, item) for i, item in self.crate.index.items() if item.crate_id == local)

    def ids_by_definition(self) -> dict[tuple[tuple[str, ...], str], rustdoc.Id]:
        """``index`` id per ``(definition path, kind)``: how another crate's rustdoc names this
        crate's items.

        A procedural macro's ``paths`` entry is filed under an id of its own, unrelated to the id
        of the item in ``index``; it is matched to the index item by name. That is safe because a
        procedural macro is crate-level by construction, so no other item shares its name and
        namespace.
        """
        local = self.local_crate_id
        found: dict[tuple[tuple[str, ...], str], rustdoc.Id] = {}
        proc_macros: dict[str, rustdoc.Id] = {}
        for item_id, item in self.own_items():
            if isinstance(item.inner, rustdoc.ProcMacroInner) and item.name is not None:
                proc_macros[item.name] = item_id
            if (summary := self.paths.get(item_id)) is not None:
                found[(summary.path, summary.kind)] = item_id
        for summary_id, summary in self.paths.items():
            if summary.crate_id != local or summary_id in self.crate.index:
                continue
            if summary.path and (item_id := proc_macros.get(summary.path[-1])) is not None:
                found[(summary.path, summary.kind)] = item_id
        return found

    def enclosing_attrs(self) -> dict[rustdoc.Id, tuple[str | dict[str, JsonValue], ...]]:
        """For each of this crate's items, the attributes of the modules it is written inside.

        A ``cfg`` on ``pub mod exact;`` gates everything in ``exact.rs``, and rustdoc records it
        on the module alone. Where an item is *written* is not always which module lists it: a
        ``#[macro_export]`` macro is listed at the crate root wherever it is written. So the
        innermost module whose span holds the item's is the one it is inside, and the modules
        that list that one, up to the root, are the rest.
        """
        modules = {
            item_id: item
            for item_id, item in self.own_items()
            if isinstance(item.inner, rustdoc.ModuleInner)
        }
        parent = {
            child: module_id
            for module_id, module in modules.items()
            if isinstance(module.inner, rustdoc.ModuleInner)
            for child in module.inner.module.items
        }

        def written_in(item_id: rustdoc.Id, item: rustdoc.Item) -> rustdoc.Id | None:
            innermost: rustdoc.Span | None = None
            found: rustdoc.Id | None = None
            for module_id, module in modules.items():
                span = module.span
                if module_id == item_id or span is None or item.span is None:
                    continue
                if span.contains(item.span) and (innermost is None or innermost.contains(span)):
                    innermost, found = span, module_id
            return found if found is not None else parent.get(item_id)

        enclosing: dict[rustdoc.Id, tuple[str | dict[str, JsonValue], ...]] = {}
        for item_id, item in self.own_items():
            attrs: list[str | dict[str, JsonValue]] = []
            module_id = written_in(item_id, item)
            seen: set[rustdoc.Id] = set()
            while module_id is not None and module_id not in seen:
                seen.add(module_id)
                attrs[:0] = modules[module_id].attrs
                module_id = parent.get(module_id)
            enclosing[item_id] = tuple(attrs)
        return enclosing

    def items(self, family: "FamilyIndex", declared: DeclaredCrates) -> list[Item]:
        """Every entry this crate contributes that a scaffolded project can write, in name order.

        ``family`` gives every path each item can be written as, and an item with none is not an
        entry: it is private, or reachable only as part of another item. An item none of whose
        paths goes through a crate in ``declared`` is left out, with its methods: a path through
        any other crate is ``E0433`` in that project. An entry's ``Path:`` is one through the most
        widely declared crate that reaches it.
        """
        members = self.inherent_members()
        enclosing = self.enclosing_attrs()

        def gate(item_id: rustdoc.Id, item: rustdoc.Item) -> Gate | None:
            return gate_of((*enclosing.get(item_id, ()), *item.attrs))
        found: list[Item] = []
        for item_id, item in self.own_items():
            if item.name is None:
                continue
            ref = ItemRef(self.name, item_id)
            paths = family.paths.get(ref)
            if not paths:
                continue
            documented = _kind_and_signature(item.name, item.inner, self.crate.index)
            if documented is None:
                continue
            kind, signature = documented
            primary, *aliases = _preferred(paths, item.name, declared)
            entry = Item(
                name=item.name,
                kind=kind,
                crate=self.name,
                path=primary,
                signature=signature,
                docs=item.docs,
                gate=gate(item_id, item),
                deprecated=_deprecation_of(item.deprecation),
                aliases=tuple(aliases),
                traits=tuple(sorted(set(family.traits.get(ref, ())))),
            )
            if not writable_from(entry, declared):
                continue
            found.append(entry)
            associated = list(members.get(item_id, ()))
            if isinstance(item.inner, rustdoc.TraitInner):
                associated += self._members(item.inner.trait_.items)
            for member_name, member in associated:
                documented = _kind_and_signature(member_name, member.inner, self.crate.index)
                if documented is None or documented[0] is not ItemKind.FUNCTION:
                    continue
                found.append(
                    Item(
                        name=f"{item.name}::{member_name}",
                        kind=ItemKind.FUNCTION,
                        crate=self.name,
                        path=None,
                        signature=documented[1],
                        docs=member.docs,
                        gate=gate(member.id, member),
                        deprecated=_deprecation_of(member.deprecation),
                    )
                )
        return sorted(found, key=lambda i: i.name)

    def _members(self, ids: Sequence[rustdoc.Id]) -> list[tuple[str, rustdoc.Item]]:
        return [
            (member.name, member)
            for member_id in ids
            if (member := self.crate.index.get(member_id)) is not None and member.name
        ]

    def _impls(self) -> Iterator[rustdoc.Impl]:
        """The impl blocks worth reading. An auto-trait impl the compiler derived (``Send``,
        ``Freeze``) and a blanket impl rustdoc copied in (``Into<U>``, ``Borrow<T>``) are left
        out: every type has them, so naming them says nothing about this one."""
        for _, item in self.own_items():
            if not isinstance(item.inner, rustdoc.ImplInner):
                continue
            block = item.inner.impl
            if not block.is_synthetic and block.blanket_impl is None:
                yield block

    def inherent_members(self) -> dict[rustdoc.Id, list[tuple[str, rustdoc.Item]]]:
        """The members of each type's inherent impls, by the type's id. That is where the methods
        a caller actually writes live, and nothing else addresses them. An inherent impl is always
        in its type's own crate."""
        members: dict[rustdoc.Id, list[tuple[str, rustdoc.Item]]] = {}
        for block in self._impls():
            if block.trait_ is None and (for_id := _resolved_id(block.for_)) is not None:
                members.setdefault(for_id, []).extend(self._members(block.items))
        return members

    def trait_impls(self) -> Iterator[tuple[rustdoc.Id, str]]:
        """``(type id in this payload, trait)`` for each trait this crate implements for a type.

        Only the trait's name reaches the type's entry: twenty ``Add`` impls are twenty entries
        nobody searches for. The type may be another crate's (``impl CvlrLog for NativeInt`` lives
        in ``cvlr-log``), so the id is resolved across the family (:func:`index_family`).
        """
        for block in self._impls():
            if block.trait_ is not None and (for_id := _resolved_id(block.for_)) is not None:
                yield for_id, _render_trait(block.trait_)


def _resolved_id(node: rustdoc.TypeNode) -> rustdoc.Id | None:
    """The id of the type a ``resolved_path`` node names, whatever its generic arguments."""
    if not isinstance(node, dict) or not isinstance(body := node.get("resolved_path"), dict):
        return None
    found = body.get("id")
    return found if isinstance(found, int) else None


def _preferred(paths: Sequence[str], name: str, declared: DeclaredCrates) -> list[str]:
    """``paths`` best first: through a crate every scaffolded project declares, then through one
    some do, then shallowest, then the one spelling the item's own name (``cvlr-solana``
    re-exports one function twice, once renamed). ``cvlr::fixed::NativeFixedU64`` therefore wins
    over ``cvlr_fixed::NativeFixedU64``, which compiles only where ``cvlr-fixed`` is declared."""
    return sorted(
        dict.fromkeys(paths),
        key=lambda p: (
            declared.rank(p.split("::", 1)[0]), p.count("::"), p.rsplit("::", 1)[-1] != name,
            len(p), p,
        ),
    )


class _Family:
    """The module tree of every loaded crate, and the paths it creates.

    rustdoc gives an item's *definition* path, and that rarely compiles: the CVLR house style is
    ``mod core;`` + ``pub use crate::core::*`` (``cvlr-log``), and the facade re-exports every
    sub-crate in a module of its own (``pub mod log { pub use cvlr_log::*; }``) and then again
    through a prelude glob at its root. So a path is derived the way the compiler derives one:
    start at a crate root and follow what each module exports — its own public items, its
    ``pub use``s under the name they bind, and everything a ``pub use ...::*`` brings in — into
    every public module, whichever crate that module belongs to.
    """

    def __init__(self, crates: Sequence[CrateDocs]) -> None:
        self._crates = {c.name: c for c in crates}
        self._by_module = {c.module_name: c for c in crates}
        self._definitions = {c.name: c.ids_by_definition() for c in crates}
        self._exports: dict[ItemRef, list[tuple[str, ItemRef]]] = {}
        self._pending: set[ItemRef] = set()

    def _item(self, ref: ItemRef) -> rustdoc.Item:
        return self._crates[ref.crate].crate.index[ref.id]

    def _module(self, ref: ItemRef) -> rustdoc.Module | None:
        inner = self._item(ref).inner
        return inner.module if isinstance(inner, rustdoc.ModuleInner) else None

    def _resolve(self, docs: CrateDocs, target: rustdoc.Id) -> ItemRef | None:
        """What ``target``, an id in ``docs``'s payload, names; ``None`` outside the family."""
        local = docs.crate.index.get(target)
        if local is not None and local.crate_id == docs.local_crate_id:
            return ItemRef(docs.name, target)
        summary = docs.paths.get(target)
        if summary is None:
            return None
        if summary.crate_id == docs.local_crate_id:
            owner: CrateDocs | None = docs
        else:
            external = docs.crate.external_crates.get(summary.crate_id)
            owner = self._by_module.get(external.name) if external is not None else None
        if owner is None:
            return None
        found = self._definitions[owner.name].get((summary.path, summary.kind))
        return ItemRef(owner.name, found) if found is not None else None

    def _namespace(self, ref: ItemRef) -> Namespace:
        match self._item(ref).inner:
            case rustdoc.MacroInner() | rustdoc.ProcMacroInner():
                return "macro"
            case rustdoc.FunctionInner() | rustdoc.ConstantInner() | rustdoc.StaticInner():
                return "value"
            case _:
                return "type"

    def _sole_glob(self, ref: ItemRef) -> ItemRef | None:
        """The module ``ref`` is another name for, when all it holds is a glob of that module:
        ``cvlr::mathint`` is ``pub mod mathint { pub use cvlr_mathint::*; }``. A module that globs
        and also declares more (``cvlr_spl_token`` over ``cvlr_solana::token``) is its own."""
        module = self._module(ref)
        if module is None or len(module.items) != 1:
            return None
        docs = self._crates[ref.crate]
        use = docs.crate.index.get(module.items[0])
        if use is None or not isinstance(use.inner, rustdoc.UseInner) or not use.is_public:
            return None
        if not use.inner.use.is_glob or use.inner.use.id is None:
            return None
        target = self._resolve(docs, use.inner.use.id)
        return target if target is not None and self._module(target) is not None else None

    def canonical(self, ref: ItemRef) -> ItemRef:
        seen = {ref}
        while (target := self._sole_glob(ref)) is not None and target not in seen:
            seen.add(target)
            ref = target
        return ref

    def exports(self, module: ItemRef) -> list[tuple[str, ItemRef]]:
        """``(name, item)`` for everything ``module`` makes nameable from outside it."""
        return self._exports_of(module)[0]

    def _exports_of(
        self, module: ItemRef
    ) -> tuple[list[tuple[str, ItemRef]], frozenset[ItemRef]]:
        """:meth:`exports`, and the modules still being computed that the answer left out.

        Two modules that glob each other are a cycle the compiler resolves to a fixed point. The
        side reached second sees the first as empty, so its answer is partial and is not cached;
        the first, once it has the second's own items, is whole. A later visit to the second
        recomputes it against the first's cached, whole answer.
        """
        if (cached := self._exports.get(module)) is not None:
            return cached, frozenset()
        if module in self._pending:
            return [], frozenset({module})
        self._pending.add(module)
        partial: frozenset[ItemRef] = frozenset()
        docs = self._crates[module.crate]
        body = self._module(module)
        explicit: list[tuple[str, ItemRef]] = []
        globbed: list[tuple[str, ItemRef]] = []
        for child_id in body.items if body is not None else ():
            child = docs.crate.index.get(child_id)
            if child is None or not child.is_public:
                continue
            if not isinstance(child.inner, rustdoc.UseInner):
                ref = self._resolve(docs, child_id)
                if child.name is not None and ref is not None:
                    explicit.append((child.name, ref))
                continue
            use = child.inner.use
            target = self._resolve(docs, use.id) if use.id is not None else None
            if target is None:
                continue
            if not use.is_glob:
                explicit.append((use.name, target))
            elif self._module(target) is not None:
                contents, missing = self._exports_of(target)
                globbed.extend(contents)
                partial |= missing
        shadowed = {(name, self._namespace(ref)) for name, ref in explicit}
        found = list(dict.fromkeys(
            explicit + [(n, r) for n, r in globbed if (n, self._namespace(r)) not in shadowed]
        ))
        self._pending.discard(module)
        partial -= {module}
        if not partial:
            self._exports[module] = found
        return found, partial

    def paths(self) -> dict[ItemRef, list[str]]:
        found: dict[ItemRef, list[str]] = {}

        def visit(module: ItemRef, prefix: str, above: frozenset[ItemRef]) -> None:
            for name, target in self.exports(module):
                target = self.canonical(target)
                path = f"{prefix}::{name}"
                found.setdefault(target, []).append(path)
                if self._module(target) is not None and target not in above:
                    visit(target, path, above | {target})

        for docs in self._crates.values():
            found.setdefault(docs.root, []).append(docs.module_name)
            visit(docs.root, docs.module_name, frozenset({docs.root}))
        return {ref: list(dict.fromkeys(paths)) for ref, paths in found.items()}

    def traits(self) -> dict[ItemRef, list[str]]:
        """The traits implemented for each item, by whichever crate of the family implements them."""
        found: dict[ItemRef, list[str]] = {}
        for docs in self._crates.values():
            for for_id, trait in docs.trait_impls():
                if (target := self._resolve(docs, for_id)) is not None:
                    found.setdefault(target, []).append(trait)
        return found


@dataclass(frozen=True)
class FamilyIndex:
    """What the family says about each item that no one crate's rustdoc says alone."""

    #: Every path each item can be written as from outside its crate.
    paths: Mapping[ItemRef, Sequence[str]]
    #: The traits implemented for each type, wherever the impl lives.
    traits: Mapping[ItemRef, Sequence[str]]


def index_family(crates: Sequence[CrateDocs]) -> FamilyIndex:
    """The paths and trait impls of every item of ``crates``.

    The whole family is walked at once because a re-export is a fact about two crates: ``clog``
    is *defined* as ``cvlr_log::cvlr_log`` and reached as ``cvlr::clog``, and an entry that named
    only one of the two would send a caller to a path that does not resolve or to a crate they
    cannot search. The scaffold declares the core, the chain crate and its models, so the rest of
    the family is transitive, and a facade path is usually the only one a project can write. An
    impl is the same: ``cvlr-log`` implements its trait for ``cvlr-mathint``'s types.
    """
    family = _Family(crates)
    return FamilyIndex(paths=family.paths(), traits=family.traits())


# ---------------------------------------------------------------------------------------------
# rendering types
#
# rustdoc gives a structured type tree rather than source text. Rendering it back is a bounded
# job for the shapes CVLR uses, and every unhandled shape falls through to a marker rather than
# to a plausible-looking wrong type.


def render_type(node: rustdoc.TypeNode) -> str:
    """A Rust spelling of one rustdoc type node.

    Falls back to ``_`` for a shape this does not model. A wrong type is worse than an elided one:
    the caller is about to write it into Rust that has to compile. The one bare string rustdoc
    emits for a type is ``"infer"``, which is ``_`` as well.
    """
    if not isinstance(node, dict) or len(node) != 1:
        return "_"
    (kind, body), = node.items()
    if not isinstance(body, dict):
        match kind, body:
            case ("primitive" | "generic", str()):
                return body
            case ("slice", _):
                return f"[{render_type(body)}]"
            case ("tuple", list()):
                return f"({', '.join(render_type(t) for t in body)})" if body else "()"
            case ("impl_trait", list()):
                return f"impl {' + '.join(_render_bound(b) for b in body)}"
            case _:
                return "_"
    match kind:
        case "resolved_path":
            return f"{body.get('path', '_')}{_render_args(body.get('args'))}"
        case "borrowed_ref":
            life = f"{body['lifetime']} " if body.get("lifetime") else ""
            mut = "mut " if body.get("is_mutable") else ""
            return f"&{life}{mut}{render_type(body.get('type'))}"
        case "raw_pointer":
            return f"*{'mut' if body.get('is_mutable') else 'const'} {render_type(body.get('type'))}"
        case "slice":
            return f"[{render_type(body)}]"
        case "array":
            return f"[{render_type(body.get('type'))}; {body.get('len')}]"
        case "dyn_trait":
            traits = body.get("traits")
            bounds = [
                render_type({"resolved_path": t.get("trait")})
                for t in (traits if isinstance(traits, list) else [])
                if isinstance(t, dict)
            ]
            return f"dyn {' + '.join(bounds)}"
        case "qualified_path":
            self_type = render_type(body.get("self_type"))
            trait = body.get("trait")
            trait_path = trait.get("path") if isinstance(trait, dict) else None
            if self_type == "Self" or not trait_path:
                # rustdoc leaves the trait's path empty inside the trait's own declaration,
                # where `Self::Context` is what the source says.
                return f"{self_type}::{body.get('name')}"
            trait_args = _render_args(trait.get("args")) if isinstance(trait, dict) else ""
            return f"<{self_type} as {trait_path}{trait_args}>::{body.get('name')}"
        case "function_pointer":
            sig = body.get("sig")
            sig = sig if isinstance(sig, dict) else {}
            inputs = sig.get("inputs")
            args = ", ".join(
                render_type(t[1])
                for t in (inputs if isinstance(inputs, list) else [])
                if isinstance(t, list) and len(t) == 2
            )
            out = sig.get("output")
            return f"fn({args})" + (f" -> {render_type(out)}" if out else "")
        case _:
            return "_"


def _render_args(args: rustdoc.TypeNode) -> str:
    if not isinstance(args, dict):
        return ""
    if isinstance(angle := args.get("angle_bracketed"), dict):
        listed = angle.get("args")
        rendered = [_render_generic_arg(a) for a in (listed if isinstance(listed, list) else [])]
        constraints = angle.get("constraints")
        rendered += [
            _render_constraint(c) for c in (constraints if isinstance(constraints, list) else [])
        ]
        shown = [r for r in rendered if r]
        return f"<{', '.join(shown)}>" if shown else ""
    if isinstance(paren := args.get("parenthesized"), dict):
        listed = paren.get("inputs")
        inputs = ", ".join(render_type(t) for t in (listed if isinstance(listed, list) else []))
        out = paren.get("output")
        return f"({inputs})" + (f" -> {render_type(out)}" if out else "")
    return ""


def _render_generic_arg(arg: rustdoc.TypeNode) -> str:
    """One generic argument; ``_`` for ``"infer"`` and any shape this does not model, since
    dropping an argument changes the type's arity."""
    if not isinstance(arg, dict):
        return "_"
    if (life := arg.get("lifetime")) is not None:
        return str(life)
    if (typ := arg.get("type")) is not None:
        return render_type(typ)
    if isinstance(const := arg.get("const"), dict):
        return str(const.get("expr", "_"))
    return "_"


def _render_constraint(constraint: rustdoc.TypeNode) -> str:
    """An associated-item constraint: ``Context = Ctx`` or ``Context: Bound``."""
    if not isinstance(constraint, dict) or not isinstance(binding := constraint.get("binding"), dict):
        return ""
    name = f"{constraint.get('name')}{_render_args(constraint.get('args'))}"
    if "equality" in binding:
        equality = binding["equality"]
        if isinstance(equality, dict) and "type" in equality:
            return f"{name} = {render_type(equality['type'])}"
        if isinstance(equality, dict) and isinstance(const := equality.get("constant"), dict):
            return f"{name} = {const.get('expr', '_')}"
        return f"{name} = _"
    bounds = binding.get("constraint")
    rendered = [_render_bound(b) for b in (bounds if isinstance(bounds, list) else [])]
    return f"{name}: {' + '.join(rendered)}"


def _render_bound(bound: rustdoc.TypeNode) -> str:
    if isinstance(bound, dict) and (tb := bound.get("trait_bound")) is not None:
        trait = tb.get("trait") if isinstance(tb, dict) else None
        return render_type({"resolved_path": trait})
    if isinstance(bound, dict) and (life := bound.get("outlives")) is not None:
        return str(life)
    return "_"


def _render_trait(trait: rustdoc.TraitPath) -> str:
    return f"{trait.path}{_render_args(trait.args)}"


def _render_generics(generics: rustdoc.Generics) -> str:
    """The ``<'a, T, const D: u32>`` clause. Bounds and where-clauses are elided: they constrain,
    and the caller needs the shape of the call rather than the full bound set. A const parameter
    keeps its type, because ``NativeDecimal<9>`` is written with a value where ``Vec<T>`` takes a
    type. A parameter the compiler made up for an ``impl Trait`` argument is not one a caller
    names."""
    rendered = [
        shown for p in generics.params if p.name != "Self" and (shown := _render_param(p))
    ]
    return f"<{', '.join(rendered)}>" if rendered else ""


def _render_param(param: rustdoc.GenericParam) -> str | None:
    kind = param.kind
    if isinstance(kind, dict) and isinstance(const := kind.get("const"), dict):
        return f"const {param.name}: {render_type(const.get('type'))}"
    if isinstance(kind, dict) and isinstance(typ := kind.get("type"), dict):
        return None if typ.get("is_synthetic") else param.name
    return param.name


def _render_input(name: str, typ: rustdoc.TypeNode) -> str:
    """One parameter; a receiver in its short form, ``&self`` rather than ``self: &Self``."""
    rendered = render_type(typ)
    if name == "self" and rendered in ("Self", "&Self", "&mut Self"):
        return rendered.removesuffix("Self") + "self"
    return f"{name}: {rendered}"


def _function_signature(name: str, function: rustdoc.Function) -> str:
    header = function.header
    prefix = ("const " if header.is_const else "") + ("unsafe " if header.is_unsafe else "")
    args = ", ".join(_render_input(arg_name, typ) for arg_name, typ in function.sig.inputs)
    out = function.sig.output
    ret = f" -> {render_type(out)}" if out is not None else ""
    return f"{prefix}fn {name}{_render_generics(function.generics)}({args}){ret}"


def _kind_and_signature(
    name: str, inner: rustdoc.Inner, index: Mapping[rustdoc.Id, rustdoc.Item]
) -> tuple[ItemKind, str] | None:
    """The entry an item makes, or ``None`` for a kind that is structure rather than surface.

    ``impl`` and ``use`` are walked for what they say about other items, and fields, variants and
    associated items are parts of an item already emitted, except that a trait's associated types
    are part of its signature: ``Self::Context`` in its methods means nothing without them. A
    module is an entry: its doc is where a
    crate states what holds across its items (a hazard, a setting the items need), and the items'
    own docs point there. Whether it gets one depends on its path, which :meth:`CrateDocs.items`
    decides. A ``macro``'s declaration
    is passed through verbatim: rustdoc hands over the matchers with the bodies elided, which is the
    call signature and none of the expansion.
    """
    match inner:
        case rustdoc.ModuleInner():
            return ItemKind.MODULE, f"mod {name}"
        case rustdoc.MacroInner(macro=declaration):
            return ItemKind.MACRO, declaration
        case rustdoc.ProcMacroInner(proc_macro=rustdoc.ProcMacro(kind="derive")):
            return ItemKind.PROC_DERIVE, f"#[derive({name})]"
        case rustdoc.ProcMacroInner(proc_macro=rustdoc.ProcMacro(kind="attr")):
            return ItemKind.PROC_ATTRIBUTE, f"#[{name}]"
        case rustdoc.ProcMacroInner(proc_macro=rustdoc.ProcMacro(kind="bang")):
            return ItemKind.PROC_MACRO, f"{name}!"
        case rustdoc.FunctionInner(function=function):
            return ItemKind.FUNCTION, _function_signature(name, function)
        case rustdoc.StructInner(struct=d):
            return ItemKind.STRUCT, f"struct {name}{_render_generics(d.generics)}"
        case rustdoc.UnionInner(union=d):
            return ItemKind.UNION, f"union {name}{_render_generics(d.generics)}"
        case rustdoc.EnumInner(enum=d):
            return ItemKind.ENUM, f"enum {name}{_render_generics(d.generics)}"
        case rustdoc.TraitInner(trait_=d):
            assoc = [
                f"type {member.name};"
                for member_id in d.items
                if (member := index.get(member_id)) is not None
                and isinstance(member.inner, rustdoc.AssocTypeInner)
            ]
            body = f" {{ {' '.join(assoc)} }}" if assoc else ""
            return ItemKind.TRAIT, f"trait {name}{_render_generics(d.generics)}{body}"
        case rustdoc.TraitAliasInner(trait_alias=d):
            return ItemKind.TRAIT_ALIAS, f"trait {name}{_render_generics(d.generics)}"
        case rustdoc.TypeAliasInner(type_alias=alias):
            generics = _render_generics(alias.generics)
            return ItemKind.TYPE_ALIAS, f"type {name}{generics} = {render_type(alias.type_)}"
        case rustdoc.ConstantInner(constant=value):
            return ItemKind.CONSTANT, f"const {name}: {render_type(value.type_)}"
        case rustdoc.StaticInner(static=value):
            return ItemKind.STATIC, f"static {name}: {render_type(value.type_)}"
        case _:
            return None


# ---------------------------------------------------------------------------------------------
# what an item's attributes say


#: rustdoc hands most attributes over as their source text. ``doc(cfg(...))`` is how a crate
#: tells rustdoc about a gate it documents with every feature on.
_CFG_ATTRS = (
    re.compile(r"#\[cfg\((?P<predicate>.*)\)\]", re.DOTALL),
    re.compile(r"#\[doc\(cfg\((?P<predicate>.*)\)\)\]", re.DOTALL),
)
#: A ``cfg`` the compiler has already evaluated is handed over as the ``Debug`` form of its parsed
#: predicate instead, spans and all: ``#[attr = CfgTrace([NameValue { name: "feature", value:
#: Some("std"), span: ... }])]``. The list is a conjunction.
_CFG_TRACE = re.compile(r"#\[attr = CfgTrace\(\[(?P<predicates>.*)\]\)\]", re.DOTALL)
_SINGLE_FEATURE = re.compile(r'feature\s*=\s*"(?P<feature>[^"]+)"')


def gate_of(attrs: Sequence[str | dict[str, JsonValue]]) -> Gate | None:
    """The ``cfg`` an item is compiled under, from its ``cfg`` or ``doc(cfg)`` attributes.

    A predicate that is exactly one feature is a :class:`FeatureGate`; anything else is reported
    whole, since naming one feature out of ``any(...)`` or ``all(...)`` would misstate it.
    """
    predicates: list[str] = []
    for attr in attrs:
        text = _attr_text(attr).strip()
        if (trace := _CFG_TRACE.fullmatch(text)) is not None:
            predicates += _CfgTraceReader(trace["predicates"]).predicates()
            continue
        predicates += [
            match["predicate"].strip()
            for pattern in _CFG_ATTRS
            if (match := pattern.fullmatch(text)) is not None
        ]
    unique = list(dict.fromkeys(predicates))
    if not unique:
        return None
    if len(unique) == 1 and (feature := _SINGLE_FEATURE.fullmatch(unique[0])) is not None:
        return FeatureGate(feature["feature"])
    return CfgGate(unique[0] if len(unique) == 1 else f"all({', '.join(unique)})")


class _CfgTraceReader:
    """Reads the ``Debug`` form of rustc's parsed ``cfg`` predicates back into ``cfg`` syntax.

    It is rustc's internal type printed, not a format, so it is read leniently: a span is skipped
    wherever it appears, and a shape this does not know makes the whole attribute read as no
    gate. Reporting no gate is the failure that leaves the entry's other facts true.
    """

    _TOKEN = re.compile(r'\s*("(?:[^"\\]|\\.)*"|[A-Za-z_][A-Za-z0-9_]*|.)', re.DOTALL)

    def __init__(self, text: str) -> None:
        self._tokens = [m.group(1) for m in self._TOKEN.finditer(text) if m.group(1).strip()]
        self._at = 0

    def predicates(self) -> list[str]:
        try:
            found = self._list("")
        except ValueError:
            return []
        return found if self._at == len(self._tokens) else []

    def _peek(self) -> str | None:
        return self._tokens[self._at] if self._at < len(self._tokens) else None

    def _take(self) -> str:
        token = self._peek()
        if token is None:
            raise ValueError("unexpected end")
        self._at += 1
        return token

    def _expect(self, token: str) -> None:
        if self._take() != token:
            raise ValueError(f"expected {token}")

    def _skip_to(self, closer: str) -> None:
        """Skips everything up to and including the ``closer`` that ends the current group."""
        depth = 0
        while (token := self._take()) != closer or depth:
            if token in "([{":
                depth += 1
            elif token in ")]}":
                depth -= 1

    def _list(self, closer: str) -> list[str]:
        out: list[str] = []
        while self._peek() not in (closer, None):
            out.append(self._predicate())
            if self._peek() == ",":
                self._take()
        return out

    def _predicate(self) -> str:
        kind = self._take()
        match kind:
            case "NameValue":
                self._expect("{")
                fields: dict[str, str] = {}
                while self._peek() != "}":
                    key = self._take()
                    self._expect(":")
                    if key == "value" and self._peek() == "Some":
                        self._take()
                        self._expect("(")
                        fields[key] = self._take()
                        self._expect(")")
                    elif key in ("name", "value"):
                        fields[key] = self._take()
                    else:
                        self._skip_field()
                    if self._peek() == ",":
                        self._take()
                self._expect("}")
                name = fields.get("name", "").strip('"')
                if not name:
                    raise ValueError("a name-value predicate without a name")
                value = fields.get("value", "None")
                return name if value == "None" else f"{name} = {value}"
            case "Not":
                self._expect("(")
                inner = self._predicate()
                self._skip_to(")")
                return f"not({inner})"
            case "Any" | "All":
                self._expect("(")
                self._expect("[")
                inner = self._list("]")
                self._expect("]")
                self._skip_to(")")
                return f"{kind.lower()}({', '.join(inner)})"
            case _:
                raise ValueError(f"unknown predicate {kind}")

    def _skip_field(self) -> None:
        """Skips one field's value: up to the next top-level ``,`` or the closing ``}``."""
        depth = 0
        while (token := self._peek()) is not None:
            if depth == 0 and token in (",", "}"):
                return
            if token in "([{":
                depth += 1
            elif token in ")]}":
                depth -= 1
            self._take()


def _attr_text(attr: str | dict[str, JsonValue]) -> str:
    """An attribute's source text: a bare string, or the ``other`` arm of the attribute enum."""
    if isinstance(attr, str):
        return attr
    other = attr.get("other")
    return other if isinstance(other, str) else ""


def _deprecation_of(deprecation: rustdoc.Deprecation | None) -> str | None:
    if deprecation is None:
        return None
    note = deprecation.note or "no reason given"
    since = f" (since {deprecation.since})" if deprecation.since else ""
    return f"{note}{since}"


# ---------------------------------------------------------------------------------------------
# paths


@dataclass(frozen=True)
class DocumentedCrate:
    """One crate as the corpus describes it: the walk's output, and everything after the walk
    reads this rather than rustdoc."""

    name: str
    version: str
    items: tuple[Item, ...]
    origin: Origin = Published()


# ---------------------------------------------------------------------------------------------
# the manifest


def _leaves(items: list[Item]) -> list[str]:
    """The header leaf for each item, disambiguated only where a name is not unique.

    Names collide: ``cvlr-log`` exports both the ``cvlr_log!`` macro and the ``cvlr_log`` function
    it expands into, and ``cvlr-spec`` does the same four times over. The leaf is the key of the
    manual product, and the importer numbers a repeated header path as the next part of one
    section, so a collision silently merges two items into a single entry.

    Qualified by kind first, which is the distinction in every real case and reads as English, and
    by the defining path only when even that is shared. Nothing is renamed that does not have to
    be: an agent reaches these sections by searching for a bare identifier, and a uniform
    ``name (kind)`` scheme would put a parenthesis in the middle of every header in the corpus.
    """
    by_name = Counter(i.name for i in items)
    kinded = [f"{i.name} ({i.kind.label})" for i in items]
    by_kind = Counter(kinded)
    leaves = [
        item.name if by_name[item.name] == 1
        else kind_leaf if by_kind[kind_leaf] == 1
        else item.path or kind_leaf
        for item, kind_leaf in zip(items, kinded)
    ]
    if duplicated := [n for n, count in Counter(leaves).items() if count > 1]:
        raise RustdocUnavailable(
            f"{items[0].crate if items else '?'}: {', '.join(duplicated)} name more than one item "
            f"each, and not even the defining path tells them apart. The manual product keys on "
            f"the header path, so these entries would overwrite each other."
        )
    return leaves


def _surface_section(docs: DocumentedCrate) -> ManualSection:
    """The closed-world listing: every item this crate exports, in one block.

    This is the only row that supports "does X exist?". A vector search always returns its nearest
    rows, so an empty result cannot tell absence from an oddly phrased query; a caller who reads
    this list can say a name is not in it.
    """
    items = docs.items
    lines = [f"`{i.name}` — {i.kind.label}" for i in items]
    listing = "\n".join(f"- {line}" for line in lines)
    return ManualSection(
        headers=ApiPath(docs.name, docs.version, SURFACE_HEADING).headers(),
        blocks=[
            ManualBlock(
                kind=ManualBlockKind.TEXT,
                body=(
                    f"Every item `{docs.name}` {docs.version} defines, in full — {len(items)} "
                    f"items. This list is closed: an item that is not on it is not defined in "
                    f"`{docs.name}` {docs.version}. What a crate re-exports from another CVLR "
                    f"crate is listed under the crate that defines it, and each entry gives the "
                    f"paths it is reachable by.\n\n{listing}"
                ),
            )
        ],
    )


# ---------------------------------------------------------------------------------------------
# the examples


def _compiled_source(body: str) -> str:
    """What a block is compiled as, and so what the corpus shows once it has compiled.

    Hidden lines are shown rather than stripped: they are the setup the example needs, and an
    example the reader can copy whole is the one the check actually vouches for.
    """
    return reveal_hidden_lines(body)


def gated_sources(crates: Sequence[DocumentedCrate]) -> dict[str, list[str]]:
    """Every distinct example rustdoc would build, by compiled source, with the items carrying it.

    Keyed by source rather than by item because the family repeats itself — ``cvlr_lemma!`` and
    ``CvlrLemma`` share an example — and the same source compiles the same way wherever it is.
    """
    found: dict[str, list[str]] = {}
    for docs in sorted(crates, key=lambda c: c.name):
        for item in docs.items:
            for fence in fences(item.docs or ""):
                if fence.kind is FenceClass.COMPILED:
                    found.setdefault(_compiled_source(fence.body), []).append(
                        f"{docs.name}::{item.name}"
                    )
    return found


#: Put ahead of a block that was not compiled, so a reader cannot take it for checked Rust.
_NOT_COMPILED = (
    "_Not compiled (marked `{info}` upstream); read it as a sketch, not as checked Rust:_"
)
#: The examples compile with every family crate declared (:func:`_examples_crate`), as a doctest
#: of any one of them would; a scaffolded project declares fewer, and an example's
#: ``use cvlr_spec::...`` is ``E0432`` there.
_COMPILED = (
    "_Compiled against the pinned crates, each declared directly; in a scaffolded project, "
    "write the paths their entries give:_"
)
_DROPPED = "_An example here did not compile against the pinned crates and has been removed._"


@dataclass(frozen=True)
class ExampleGate:
    """The verdict on every compiled example, and how an item's prose is rewritten from them."""

    #: By compiled source (:func:`gated_sources`'s keys).
    verdicts: Mapping[str, Verdict]
    #: The items each source appears under, for the report. Empty where nobody needs it.
    owners: Mapping[str, Sequence[str]] = MappingProxyType({})

    def render(self, docs: str) -> str:
        """``docs`` with each code block labelled by what was done with it.

        A block that compiled is shown as compiled, hidden lines included; one that failed is
        replaced by a line saying so, which keeps the prose around it from pointing at nothing; one
        rustdoc would not build keeps its own fence under a label saying it was not compiled.
        """
        out: list[str] = []
        cursor = 0
        for fence in fences(docs):
            out.append(docs[cursor : fence.start])
            cursor = fence.end
            trailing = "\n" if docs[fence.start : fence.end].endswith("\n") else ""
            match fence.kind:
                case FenceClass.COMPILED:
                    source = _compiled_source(fence.body)
                    verdict = self.verdicts.get(source)
                    if verdict is None:
                        raise GateUnavailable(
                            f"an example reached the corpus without being compiled:\n{source}"
                        )
                    if isinstance(verdict, Failed):
                        out.append(_DROPPED + trailing)
                    else:
                        marker = fence_marker(source)
                        out.append(f"{_COMPILED}\n{marker}rust\n{source}{marker}{trailing}")
                case FenceClass.COMPILE_FAIL | FenceClass.IGNORED | FenceClass.NOT_RUST:
                    label = _NOT_COMPILED.format(info=fence.info)
                    marker = fence_marker(fence.body, fence.info)
                    out.append(f"{label}\n{marker}{fence.info}\n{fence.body}{marker}{trailing}")
        out.append(docs[cursor:])
        return "".join(out)

    @staticmethod
    def combined(gates: Sequence["ExampleGate"]) -> "ExampleGate":
        """One gate over several generations' compiles.

        A crate the generations share carries its examples into each, and the corpus holds it
        once, so an example is kept only if it compiled in every generation that checked it.
        """
        verdicts: dict[str, Verdict] = {}
        owners: dict[str, list[str]] = {}
        for gate in gates:
            for source, verdict in gate.verdicts.items():
                if not isinstance(verdicts.get(source), Failed):
                    verdicts[source] = verdict
            for source, items in gate.owners.items():
                seen = owners.setdefault(source, [])
                seen += [i for i in items if i not in seen]
        return ExampleGate(verdicts=verdicts, owners=owners)

    def failures(self) -> list[tuple[str, Failed]]:
        return [(s, v) for s, v in self.verdicts.items() if isinstance(v, Failed)]

    def summary(self) -> str:
        failed = len(self.failures())
        return (
            f"examples: {len(self.verdicts)} compiled, {len(self.verdicts) - failed} passed, "
            f"{failed} dropped"
        )

    def failure_report(self) -> list[str]:
        """Markdown lines naming each dropped example, where it is, and rustc's first complaint."""
        lines: list[str] = []
        for source, verdict in self.failures():
            where = ", ".join(f"`{o}`" for o in self.owners.get(source, ())) or "(unknown item)"
            first = next((ln for ln in verdict.diagnostics.splitlines() if ln.strip()), "")
            lines.append(f"- {where}: `{first.strip()}`")
        return lines


def _examples_crate(
    root: pathlib.Path,
    reference: ChainReference,
    family: Sequence[tuple[str, str]],
    sources: Mapping[str, LocalCheckout],
) -> None:
    """The crate the examples compile in: the reference set plus every family crate, direct.

    A doctest can name its own crate whichever it is, so an example in ``cvlr-macros`` may write
    ``use cvlr_macros::...``. Declaring the whole family at the versions the probe resolved is
    that context for every crate at once. It is wider than a scaffolded project's, which declares
    only the reference set and reaches the rest through the facade.
    """
    documented = reference.documented()
    pinned = {c.name for c in documented.crates()}
    extra = "".join(f'{name} = "={version}"\n' for name, version in family if name not in pinned)
    _write_manifest(
        root, EXAMPLES_PACKAGE, documented.cargo_dependencies() + "\n" + extra, documented, sources
    )


def gate_examples(
    crates: Sequence[DocumentedCrate],
    reference: ChainReference,
    workdir: pathlib.Path,
    *,
    sources: Mapping[str, LocalCheckout] = MappingProxyType({}),
) -> ExampleGate:
    """Compile every example the corpus would carry; :func:`document_family` must have run here.

    The probe's lockfile is copied so the examples compile against the releases rustdoc read.
    """
    owners = gated_sources(crates)
    root = workdir / "example-check"
    _examples_crate(root, reference, [(c.name, c.version) for c in crates], sources)
    shutil.copyfile(workdir / "Cargo.lock", root / "Cargo.lock")
    ordered = list(owners)
    verdicts = check_examples(root, ordered)
    gate = ExampleGate(verdicts=dict(zip(ordered, verdicts)), owners=owners)
    _log.info(gate.summary())
    for line in gate.failure_report():
        _log.warning("example dropped: %s", line.removeprefix("- "))
    return gate


def build_manifest(
    crates: Sequence[DocumentedCrate], source: str, examples: ExampleGate
) -> RagManifest:
    """Both retrieval products for the whole family.

    The two want opposite things and are laid out separately rather than derived from each other:
    the manual product keeps every item addressable, because an exact lookup of
    ``NativeIntU64::u64_max`` has to find it; the embedded product is what a natural-language
    question lands on. Trait-impl methods are collapsed by :meth:`CrateDocs.trait_impls` before either sees
    them, which is the grouping judgement made as a rule rather than a guess.
    """
    manual: list[ManualSection] = []
    embedded: list[EmbeddedGroup] = []
    for docs in sorted(crates, key=lambda c: c.name):
        manual.append(_surface_section(docs))
        for item, leaf in zip(docs.items, _leaves(list(docs.items))):
            headers = ApiPath(docs.name, docs.version, leaf).headers()
            body = replace(item, docs=examples.render(item.docs) if item.docs else None).body()
            manual.append(
                ManualSection(
                    headers=headers,
                    blocks=[
                        ManualBlock(
                            kind=ManualBlockKind.CODE if k == "code" else ManualBlockKind.TEXT,
                            body=text,
                        )
                        for k, text in body
                    ],
                )
            )
            embedded.append(
                EmbeddedGroup(
                    headers=headers,
                    blocks=[
                        EmbeddedBlock(
                            kind=EmbeddedBlockKind.CODE if k == "code"
                            else EmbeddedBlockKind.PARAGRAPH,
                            body=text,
                        )
                        for k, text in body
                    ],
                )
            )
    return RagManifest(
        knowledge_base="cvlr_api_kb",
        source=source,
        manual_sections=manual,
        embedded_groups=embedded,
    )


# ---------------------------------------------------------------------------------------------
# driving cargo


def cvlr_packages(checkout: Workspace) -> tuple[CratePackage, ...]:
    """The CVLR packages a checkout defines.

    Taken from ``cargo metadata`` rather than by reading manifests, because a workspace member
    inherits its version and edition from the root table, and cargo is the thing that knows how to
    follow that.

    A checkout that defines none is refused rather than ignored. It is the one outcome a caller
    cannot tell from success: the build would finish, and describe the published releases.
    """
    found = tuple(m for m in checkout.members if m in checkout.family(CVLR_PREFIX))
    if not found:
        offered = ", ".join(sorted(m.name for m in checkout.members)) or "none"
        raise RustdocUnavailable(
            f"{checkout.root} defines no CVLR crate, so documenting it would describe the "
            f"published releases while looking like it had used the checkout. It defines: "
            f"{offered}"
        )
    return found


def _read_workspace(root: pathlib.Path, *, no_deps: bool) -> Workspace:
    workspace = asyncio.run(Workspace.read(root, offline=True, no_deps=no_deps))
    if not isinstance(workspace, Workspace):
        raise RustdocUnavailable(f"cargo metadata failed in {root}: {workspace.describe()}")
    return workspace


def _revision(root: pathlib.Path) -> str:
    """``git describe`` of a checkout, or a statement that there is none.

    The ``-dirty`` suffix is the point: the common case for this flag is documentation that has
    not been committed anywhere yet, and a corpus built from it has no other way to be identified.
    """
    result = subprocess.run(
        ["git", "-C", str(root), "describe", "--always", "--dirty", "--tags"],
        capture_output=True, text=True, check=False,
    )
    return result.stdout.strip() if result.returncode == 0 and result.stdout.strip() else (
        "no git revision"
    )


def crate_sources(roots: Sequence[pathlib.Path]) -> dict[str, LocalCheckout]:
    """Every CVLR crate the given checkouts define, by cargo package name.

    Two checkouts claiming one crate is refused rather than resolved by order: which of the two a
    corpus describes is not a thing to pick quietly, and the entries would not say which won.
    """
    sources: dict[str, LocalCheckout] = {}
    for root in roots:
        resolved = root.expanduser().resolve()
        if not (resolved / "Cargo.toml").is_file():
            raise RustdocUnavailable(f"{resolved} has no Cargo.toml, so it is not a checkout.")
        revision = _revision(resolved)
        workspace = _read_workspace(resolved, no_deps=True)
        packages = cvlr_packages(workspace)
        if resolved != workspace.root:
            # A member directory: cargo reports the whole workspace from it.
            packages = tuple(p for p in packages if p.root == resolved)
            if not packages:
                raise RustdocUnavailable(f"{resolved} is not the root of a CVLR crate.")
        for package in packages:
            if (prior := sources.get(package.name)) is not None:
                raise RustdocUnavailable(
                    f"both {prior.root} and {resolved} define {package.name}. Pass one of them: "
                    f"which copy the corpus would describe is not something this can choose for "
                    f"you."
                )
            sources[package.name] = LocalCheckout(
                root=resolved, crate_dir=package.root, version=package.version, revision=revision
            )
    return sources


def sources_for(
    reference: ChainReference, sources: Mapping[str, LocalCheckout]
) -> dict[str, LocalCheckout]:
    """The checkouts one generation can take: all but those of a crate it pins at another version.

    A ``cvlr-solana`` checkout is one release line, and the generations pin different ones.
    Patched into the other generation's probe cargo would not read it, so it is left to the
    generation it belongs to. A crate the reference set does not pin, such as ``cvlr-asserts``
    under the core, is taken by every generation. A checkout no generation takes is refused by
    :func:`document_generations`.
    """
    pinned = {c.name: c.version for c in reference.documented().crates()}
    return {
        name: source
        for name, source in sources.items()
        if pinned.get(name, source.version) == source.version
    }


def probe_lockfile(reference: ChainReference) -> pathlib.Path:
    """The checked-in ``Cargo.lock`` for ``reference``'s probe crate."""
    slug = re.sub(r"[^a-z0-9.]+", "-", reference.platform.label.lower()).strip("-")
    return PROBE_LOCKS_DIR / f"{slug}.lock"


def _probe_crate(
    root: pathlib.Path, reference: ChainReference, sources: Mapping[str, LocalCheckout]
) -> None:
    """A crate whose only purpose is to make the reference set resolvable.

    The dependency block comes from the reference set itself, so the corpus is built against
    exactly the releases a run pins, and a bump of the pin is a bump of the corpus.

    A checkout enters as ``[patch.crates-io]`` rather than as a dependency, which is what keeps
    those two questions apart: the pin still says which crates resolve and at what version, and
    the patch only redirects where their source is read from. cargo ignores a patch whose version
    has moved off what the graph requires, and exits 0, so :func:`document_family` checks what it
    resolved rather than producing a corpus quietly describing the published release. An
    unpublished release enters the same way, from its commit, unless a checkout replaces it.
    """
    documented = reference.documented()
    _write_manifest(root, PROBE_PACKAGE, documented.cargo_dependencies(), documented, sources)


def _write_manifest(
    root: pathlib.Path,
    package: str,
    dependencies: str,
    reference: ChainReference,
    sources: Mapping[str, LocalCheckout],
) -> None:
    """An empty library crate with these dependencies, patched to the reference set's unpublished
    releases and to the checkouts."""
    (root / "src").mkdir(parents=True, exist_ok=True)
    (root / "src" / "lib.rs").write_text("")
    entries = {
        patch.name: patch.commit.patch_line(patch.name) for patch in reference.from_commits()
    }
    entries |= {name: f'{name} = {{ path = "{source.crate_dir}" }}' for name, source in sources.items()}
    patches = "".join(f"{entries[name]}\n" for name in sorted(entries))
    (root / "Cargo.toml").write_text(
        "[package]\n"
        f'name = "{package}"\n'
        'version = "0.0.0"\n'
        'edition = "2021"\n\n'
        "[dependencies]\n" + dependencies.rstrip("\n") + "\n"
        + (f"\n[patch.crates-io]\n{patches}" if patches else "")
    )


def _family_packages(probe: Workspace) -> list[CratePackage]:
    """Every CVLR crate the probe resolved.

    The family is not declared anywhere — ``cvlr`` pulls in ``cvlr-asserts``, ``cvlr-log`` and the
    rest as ordinary dependencies — so it is recognized by name, exactly as
    :mod:`composer.spec.cvlr.crates` does for a target.
    """
    return sorted(
        (p for p in probe.family(CVLR_PREFIX) if p not in probe.members),
        key=lambda p: (p.name, p.version),
    )


def _check_sources_resolved(probe: Workspace, sources: Mapping[str, LocalCheckout]) -> None:
    """Refuse a build in which cargo did not read a checkout it was given.

    A ``[patch]`` whose version does not satisfy what the graph requires is not an error to
    cargo: it resolves the registry release, records the patch as unused and exits 0. The
    corpus would then describe the published crate under a source line naming the checkout.
    """
    for name, source in sorted(sources.items()):
        resolved = probe.resolved(name)
        if not any(p.is_local and p.root == source.crate_dir for p in resolved):
            got = ", ".join(f"{p.version} from {p.root}" for p in resolved) or "nothing"
            raise RustdocUnavailable(
                f"cargo did not read {name} from {source.crate_dir} (version {source.version}); "
                f"it resolved {got}. A checkout must be at the version the reference set's "
                f"crates require, or cargo ignores it."
            )


def _rustdoc(probe: Workspace, package: CratePackage, toolchain: str) -> pathlib.Path:
    if package.lib is None:
        raise RustdocUnavailable(f"{package.name} {package.version} has no library to document.")
    out = probe.target_directory / "doc" / f"{package.lib.artifact_stem}.json"
    out.unlink(missing_ok=True)
    result = subprocess.run(
        [
            "cargo", f"+{toolchain}", "rustdoc", "-q", "--offline", "--locked",
            "-p", f"{package.name}@{package.version}",
            "-Z", "unstable-options", "--output-format", "json",
        ],
        cwd=probe.root,
        capture_output=True,
        text=True,
    )
    if result.returncode != 0 or not out.is_file():
        raise RustdocUnavailable(
            f"cargo +{toolchain} rustdoc failed for {package.name} (exit {result.returncode}, "
            f"expected {out}). rustdoc JSON needs a nightly toolchain and a warm cargo "
            f"registry.\n{result.stderr.strip()}"
        )
    return out


def load(path: pathlib.Path, name: str, version: str) -> CrateDocs:
    try:
        crate = rustdoc.parse_crate(path.read_text())
    except rustdoc.UnreadableRustdoc as exc:
        raise RustdocUnavailable(f"{name} {version}: {exc}") from exc
    return CrateDocs(name=name, version=version, crate=crate)


def update_probe_lockfile(reference: ChainReference, *, offline: bool = False) -> pathlib.Path:
    """Resolve ``reference``'s probe crate and write its checked-in ``Cargo.lock``.

    Seeds from the existing checked-in lockfile when one is present, so bumping a CVLR pin in
    :mod:`composer.spec.cvlr.reference` updates only the affected edges instead of moving unrelated
    transitive dependencies. Delete the lockfile first to resolve it from scratch.
    """
    if shutil.which("cargo") is None:
        raise RustdocUnavailable("cargo is not on PATH, so no lockfile can be updated.")
    target = probe_lockfile(reference)
    with tempfile.TemporaryDirectory(prefix="cvlr-probe-lock-") as tmp:
        workdir = pathlib.Path(tmp)
        _probe_crate(workdir, reference, {})
        if target.is_file():
            shutil.copyfile(target, workdir / "Cargo.lock")
        cmd = ["cargo", "fetch", "-q", *(("--offline",) if offline else ())]
        result = subprocess.run(cmd, cwd=workdir, capture_output=True, text=True, check=False)
        if result.returncode != 0 or not (workdir / "Cargo.lock").is_file():
            raise RustdocUnavailable(
                f"cargo could not resolve the probe for {reference.platform.label} "
                f"(exit {result.returncode}).\n{result.stderr.strip()}"
            )
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(workdir / "Cargo.lock", target)
    _log.info("wrote %s", target)
    return target


def document_family(
    reference: ChainReference,
    workdir: pathlib.Path,
    *,
    sources: Mapping[str, LocalCheckout] = MappingProxyType({}),
    toolchain: str = PINNED_NIGHTLY,
    fetch: bool = False,
) -> list[DocumentedCrate]:
    """Build the probe, run rustdoc over the whole family, resolve re-exports across it, and walk
    each crate.

    Reads the checked-in lockfile from :func:`probe_lockfile` and passes ``--locked`` unless
    ``sources`` patches in a local checkout, in which case the lockfile seeds the graph so only
    edges affected by the checkout move. ``fetch`` downloads any missing locked crates over the
    network first, for a cold registry. Without it the build is offline unless a release is read
    from a commit.
    """
    if shutil.which("cargo") is None:
        raise RustdocUnavailable("cargo is not on PATH, so there is nothing to document.")
    lockfile = probe_lockfile(reference)
    if not lockfile.is_file():
        raise RustdocUnavailable(
            f"no checked-in probe lockfile for {reference.platform.label} at {lockfile}. "
            f"Generate it with `uv run --no-sync python -m composer.scripts.cvlr_api_docs "
            f"--update-locks`."
        )
    _probe_crate(workdir, reference, sources)
    shutil.copyfile(lockfile, workdir / "Cargo.lock")
    commits = _commits(reference, sources)
    # A commit cargo has not fetched is not in the registry cache, so fetching one needs the
    # network, and so does the rest of a graph the cache has never held. Fetching it once lets every
    # rustdoc below stay offline and locked.
    online = fetch or bool(commits)
    fetch_cmd = [
        "cargo", "fetch", "-q",
        *(("--locked",) if not sources else ()),
        *(("--offline",) if not online else ()),
    ]
    fetched = subprocess.run(fetch_cmd, cwd=workdir, capture_output=True, text=True, check=False)
    if fetched.returncode != 0 or not (workdir / "Cargo.lock").is_file():
        hint = (
            "Refresh the checked-in lockfile with "
            "`uv run --no-sync python -m composer.scripts.cvlr_api_docs --update-locks` "
            "if the pins in reference.py moved"
        )
        if not online:
            hint += ", or pass --fetch if the cargo registry cache is cold"
        raise RustdocUnavailable(
            f"cargo could not resolve the reference set against {lockfile} "
            f"(exit {fetched.returncode}). {hint}.\n{fetched.stderr.strip()}"
        )
    probe = _read_workspace(workdir, no_deps=False)
    _check_sources_resolved(probe, sources)
    packages = _family_packages(probe)
    if not packages:
        raise RustdocUnavailable(
            f"the probe crate resolved no CVLR packages. Its dependencies were:\n"
            f"{reference.documented().cargo_dependencies()}"
        )
    crates: list[tuple[CrateDocs, Origin]] = []
    for package in packages:
        origin: Origin = sources.get(package.name) or commits.get(package.name) or Published()
        _log.info("rustdoc: %s %s from %s", package.name, package.version, origin.describe())
        doc = _rustdoc(probe, package, toolchain)
        crates.append((load(doc, package.name, package.version), origin))
    family = index_family([docs for docs, _ in crates])
    declared = DeclaredCrates.of(reference)
    documented: list[DocumentedCrate] = []
    for docs, origin in crates:
        writable = tuple(docs.items(family, declared))
        if not writable:
            # A crate the corpus listed with nothing in it would read as one that exports nothing.
            _log.info("%s: nothing in it is writable from a scaffolded project; no entries", docs.name)
            continue
        documented.append(DocumentedCrate(docs.name, docs.version, writable, origin))
    return documented


def writable_from(item: Item, declared: Container[str]) -> bool:
    """Whether a project declaring the crates ``declared`` names (in module spelling) can write
    one of ``item``'s paths.

    A crate the scaffold does not declare is reachable only through the facade's re-exports, so an
    item it defines that nothing re-exports is one the corpus would list and the author could not
    use. An associated item has no path of its own and is reached through its type.
    """
    if item.path is None:
        return True
    return any(p.split("::")[0] in declared for p in (item.path, *item.aliases))


def _commits(
    reference: ChainReference, sources: Mapping[str, LocalCheckout]
) -> dict[str, ReleaseCommit]:
    """The unpublished releases the probe reads from their commits: those no checkout replaces."""
    return {
        patch.name: ReleaseCommit(patch.commit)
        for patch in reference.documented().from_commits()
        if patch.name not in sources
    }


def document_generations(
    references: Sequence[ChainReference],
    workdir: pathlib.Path,
    sources: Mapping[str, LocalCheckout],
    *,
    toolchain: str = PINNED_NIGHTLY,
    fetch: bool = False,
) -> tuple[list[DocumentedCrate], ExampleGate]:
    """Every generation's crates, each documented and its examples compiled in a probe of its
    own, a crate the generations share (the core) once.

    One probe per generation, because the generations cannot share one: their chain crates are
    bound to different platform crates, which is the reason there are two.
    """
    taken = {name for reference in references for name in sources_for(reference, sources)}
    if untaken := sorted(set(sources) - taken):
        pins = sorted(
            {f"{c.name} {c.version}" for r in references for c in r.documented().crates()}
        )
        listed = "; ".join(
            f"{name} {sources[name].version} at {sources[name].crate_dir}" for name in untaken
        )
        raise RustdocUnavailable(
            f"no generation pins these checkouts at their versions, so no build would read "
            f"them: {listed}. Pinned: {', '.join(pins)}."
        )
    crates: dict[tuple[str, str], DocumentedCrate] = {}
    gates: list[ExampleGate] = []
    for n, reference in enumerate(references):
        probe = workdir / f"generation-{n}"
        probe.mkdir(parents=True, exist_ok=True)
        generation_sources = sources_for(reference, sources)
        family = document_family(
            reference, probe, sources=generation_sources, toolchain=toolchain, fetch=fetch
        )
        gates.append(gate_examples(family, reference, probe, sources=generation_sources))
        for docs in family:
            crates.setdefault((docs.name, docs.version), docs)
    return list(crates.values()), ExampleGate.combined(gates)


def documented_generations(chain: str) -> tuple[ChainReference, ...]:
    """The generations whose CVLR includes a chain crate.

    A harness-shim generation (jiminy, Pinocchio) pins the core alone and stands in a module of
    its own for the chain crate, so it has nothing to document that the SDK generations, which pin
    the same core, do not.
    """
    documented = tuple(r for r in generations(chain) if r.shim is None)
    if not documented:
        raise SystemExit(f"cvlr_api_docs: no {chain} generation pins a CVLR chain crate.")
    return documented


def manifest_source(reference: ChainReference, sources: Mapping[str, LocalCheckout]) -> str:
    """What the manifest records about where it came from.

    The only durable trace that a checkout was read: the rows deliberately carry none, so this is
    all that someone looking at an ingested corpus and asking why it disagrees with crates.io has
    to go on.
    """
    pinned = ", ".join(f"{c.name} {c.version}" for c in reference.documented().crates())
    base = f"rustdoc over the CVLR family pinned at {pinned}"
    if commits := _commits(reference, sources):
        by_commit: dict[str, list[str]] = {}
        for name, commit in sorted(commits.items()):
            by_commit.setdefault(commit.describe(), []).append(name)
        read = "; ".join(f"{where}: {', '.join(names)}" for where, names in by_commit.items())
        base += f", reading these unpublished releases from their release commits — {read}"
    if not sources:
        return base
    by_checkout: dict[str, list[str]] = {}
    for name, source in sorted(sources.items()):
        by_checkout.setdefault(source.describe(), []).append(name)
    read = "; ".join(f"{where}: {', '.join(names)}" for where, names in by_checkout.items())
    return f"{base}, reading these from local checkouts rather than the published releases — {read}"


def undocumented_report(crates: Sequence[DocumentedCrate], examples: ExampleGate) -> str:
    """Every corpus item with no prose documentation, grouped by crate, then every example that
    did not compile.

    The corpus can only carry what the crates carry. rustdoc gives existence, signature, defining
    crate and feature gate with no doc comment at all, but *what an item is for* has to be written
    by someone, and this is the list of what nobody has written yet.

    An example that does not compile is the same kind of ask: the corpus drops it, so the item
    reads as having no example at all.

    Regenerate rather than edit: the point of the list is to shrink.
    """
    lines: list[str] = []
    total = undocumented = 0
    summary: list[tuple[str, int, int]] = []
    for docs in sorted(crates, key=lambda c: c.name):
        items = docs.items
        missing = [i for i in items if not i.docs]
        total += len(items)
        undocumented += len(missing)
        summary.append((f"{docs.name} {docs.version}", len(missing), len(items)))
        if not missing:
            continue
        lines.append(f"\n### {docs.name} {docs.version} — {len(missing)} of {len(items)}\n")
        for item in missing:
            gate = f"  *({item.gate.label()})*" if item.gate is not None else ""
            lines.append(f"- `{item.name}` — {item.kind.label}{gate}")
            lines.append(f"  - `{item.signature.splitlines()[0]}`")
    header = [
        f"{undocumented} of {total} items carry no prose documentation.\n",
        "| crate | undocumented | items |",
        "| --- | --- | --- |",
    ]
    header += [f"| `{name}` | {miss} | {count} |" for name, miss, count in summary]
    checkouts = sorted(
        {c.origin.describe() for c in crates if isinstance(c.origin, LocalCheckout)}
    )
    if checkouts:
        # Without this the list reads as a measurement of the published crates, and the whole
        # reason to run it over a checkout is to watch it shrink before the crates are published.
        header += [
            "",
            "Read from local checkouts rather than the published releases: "
            + "; ".join(checkouts)
            + ".",
        ]
    if failures := examples.failure_report():
        lines += [
            f"\n### Examples that do not compile — {len(failures)} of {len(examples.verdicts)}\n",
            *failures,
        ]
    return "\n".join(header + lines) + "\n"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--output", "-o", type=pathlib.Path, default=pathlib.Path("cvlr_api_kb.rag.json"),
        help="Where to write the manifest. Feed it to composer.scripts.rag_import.",
    )
    parser.add_argument(
        "--chain",
        help="Which chain to document (solana, soroban): every platform generation it binds "
             "through a chain crate. Required unless --update-locks is passed, in which case "
             "omitting it refreshes every chain.",
    )
    parser.add_argument(
        "--keep", type=pathlib.Path, default=None,
        help="Build the probe crate here and leave it, instead of in a temporary directory.",
    )
    parser.add_argument(
        "--crate-source", type=pathlib.Path, action="append", default=[], metavar="PATH",
        help="A local CVLR checkout to document instead of the published crates. Repeatable. A "
             "workspace root contributes every CVLR package in it, a crate directory that crate "
             "alone. Each replaces the crates.io release, so the pin still decides which "
             "crates the corpus holds and the checkout decides what is in them. The entries it "
             "emits are identical to the ones the same crates produce once published; the "
             "manifest's source line is what records that a checkout was read.",
    )
    parser.add_argument(
        "--toolchain", default=PINNED_NIGHTLY,
        help=f"The rustup toolchain rustdoc runs under (default {PINNED_NIGHTLY}). rustdoc JSON "
             f"is nightly-only and this parser speaks format {rustdoc.FORMAT_VERSION} only. The example "
             "check runs under the default toolchain, whatever `cargo` resolves to.",
    )
    parser.add_argument(
        "--fetch", action="store_true",
        help="Fetch any locked crates missing from the cargo registry over the network before "
             "documenting them, for a cold cargo registry. Without it the build is offline, "
             "except for a release the reference set reads from a commit.",
    )
    parser.add_argument(
        "--update-locks", action="store_true",
        help="Refresh the checked-in probe Cargo.lock files under "
             "composer/scripts/cvlr_probe_locks/ and exit. Seeds from each existing lockfile so "
             "bumping a CVLR pin moves only the affected edges; delete a lockfile first to "
             "resolve it from scratch.",
    )
    parser.add_argument(
        "--undocumented", action="store_true",
        help="Instead of a manifest, write the list of items that carry no prose documentation. "
             "That list is the ask against the CVLR crates, and it is meant to shrink.",
    )
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")

    if args.update_locks:
        if args.crate_source or args.undocumented:
            parser.error(
                "--update-locks cannot be combined with --crate-source or --undocumented."
            )
        chains = (args.chain,) if args.chain else tuple(REFERENCE_SET)
        references = tuple(r for chain in chains for r in documented_generations(chain))
        try:
            for reference in references:
                update_probe_lockfile(reference)
        except RustdocUnavailable as exc:
            raise SystemExit(f"cvlr_api_docs: {exc}") from exc
        return

    if not args.chain:
        parser.error("--chain is required.")

    references = documented_generations(args.chain)
    try:
        sources = crate_sources(args.crate_source)
        if args.keep is not None:
            args.keep.mkdir(parents=True, exist_ok=True)
            crates, examples = document_generations(
                references, args.keep, sources, toolchain=args.toolchain, fetch=args.fetch
            )
        else:
            with tempfile.TemporaryDirectory(prefix="cvlr-api-docs-") as tmp:
                crates, examples = document_generations(
                    references, pathlib.Path(tmp), sources, toolchain=args.toolchain,
                    fetch=args.fetch,
                )
    except (RustdocUnavailable, GateUnavailable) as exc:
        raise SystemExit(f"cvlr_api_docs: {exc}") from exc

    if args.undocumented:
        args.output.write_text(undocumented_report(crates, examples))
        _log.info("wrote %s", args.output)
        return
    source = " | ".join(
        f"{r.platform.label}: {manifest_source(r, sources_for(r, sources))}" for r in references
    )
    manifest = build_manifest(crates, source, examples)
    args.output.write_text(manifest.model_dump_json(indent=1))
    _log.info(
        "wrote %s: %d sections, %d embedded groups",
        args.output, len(manifest.manual_sections), len(manifest.embedded_groups),
    )


if __name__ == "__main__":
    sys.exit(main())
