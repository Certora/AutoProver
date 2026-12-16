"""The ``certora/`` tree a CVLR project needs before a rule can be written.

The shape is a harness module behind a cargo feature, two tuning files, and a few ``Cargo.toml``
stanzas. What to write is read from ``cargo metadata`` and from the reference set. Two cases are
refused (:class:`Blocked`) instead of guessed: a package that builds no loadable object, and a
CVLR pin that does not match the platform generation the project is already on.

The result, for a program package inside a workspace. Files marked ``*`` are the project's and
are edited. The rest are AutoProver's. Without a ``[workspace]`` the package is the root, and the
root manifest gets no ``[workspace.dependencies]`` pins::

    <workspace>/
    ├── Cargo.toml *                  [workspace.dependencies] pins, [patch.crates-io] forks
    ├── .gitignore *                  prover build output
    ├── <local path dependency>/
    │   └── Cargo.toml *              a `certora` feature the program's forwards to
    └── <package>/
        ├── Cargo.toml *              `certora` feature, CVLR dependencies,
        │                             [package.metadata.certora]
        └── src/
            ├── lib.rs *              #[cfg(feature = "certora")] mod certora;
            └── certora/
                ├── mod.rs
                ├── specs/mod.rs      where authored rules land
                └── envs/
                    ├── cvlr_inlining.txt     generated from the starting configuration
                    └── cvlr_summaries.txt    the same

What the files under ``envs/`` mean is :mod:`composer.spec.cvlr.tuning`.

AutoProver's files are rewritten whenever they differ from what the scaffold would write
(:class:`Write`), so a harness left by an earlier run or by hand is replaced, and a newer
starting configuration reaches the build. Nothing else under ``src/certora/`` is touched.

The project's files are edited, never replaced. Each edit is planned only when what it adds is
missing, so a second run changes nothing. A source file gains lines: the harness declaration at its
end, on Soroban its contract types' arbitrary values, and a token client's twin under the feature
when the run models tokens (:mod:`composer.spec.cvlr.soroban_tokens`). A manifest is edited as a
TOML document
(:class:`~composer.cargo.manifest.ManifestEditor`): keys go into the tables that already hold
them, and everything the scaffold does not add comes back as it was, comments included. A
framework program's sources are the exception: a file that makes the crate ``no_std`` or installs
an allocator or panic handler is rewritten whole to gate those off under the feature
(:class:`SourceEdit`), and :func:`apply` writes that rewrite only over the text it was planned
against.

``sources`` includes ``Cargo.toml``. ``.certora_sources`` is what the report and the counterexample
analyzer read, and a source tree with no manifest cannot be rebuilt. CVLR versions come from the
reference set.
"""

import os
import re
from collections import Counter
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass, replace
from importlib.resources import files
from pathlib import Path

from composer.cargo.features import CargoFeature
from composer.cargo.manifest import (
    AddEntries,
    AddTable,
    Comment,
    Dependency,
    Manifest,
    ExtendArray,
    ManifestAddition,
    ManifestConflict,
    ManifestEditor,
    TableItem,
    TomlValue,
    read_manifest,
)
from composer.cargo.metadata import CratePackage, GitSource, Workspace
from composer.spec.cvlr.conf import DEFAULT_FEATURE
from composer.spec.cvlr.env_paths import PathDialect, dialect_for
from composer.spec.cvlr import forks, soroban_tokens, soroban_types
from composer.spec.cvlr.tuning import ENV_FAMILIES, INLINING, SUMMARIES, compose_env
from composer.spec.cvlr.reference import (
    ChainReference,
    CrateRelease,
    CrateRequirement,
    HarnessShim,
    commit_patches,
)

#: Where the harness module goes in the target package.
HARNESS_DIR = Path("src") / "certora"
SPECS_DIR = HARNESS_DIR / "specs"
ENVS_DIR = HARNESS_DIR / "envs"

#: Build output the prover leaves in the project.
GITIGNORE_LINES = (".certora", ".certora_internal", "certora_out")

#: The crate type a Solana program's library target must have. Without it cargo produces no
#: loadable object, and the prover has nothing to read.
SHARED_OBJECT_TYPE = "cdylib"

#: The Solana convention for compiling a program without its ``entrypoint!``, which exports an
#: ``entrypoint`` symbol and installs a global allocator. Two programs linked into one object
#: collide on both, so a local dependency that is itself a program needs it on. For the verified
#: program it keeps the instruction dispatch, and the allocator and panic handler the macro
#: installs, out of the build. Enabled by ``certora`` when the package already has it. Not added
#: when it does not: a package with no entrypoint to suppress does not need one. The examples'
#: ``first_example`` has ``certora = []``.
NO_ENTRYPOINT_FEATURE = CargoFeature("no-entrypoint")

#: An invocation of an ``entrypoint!`` or ``entrypoint_no_alloc!`` macro. On a platform whose macro
#: installs an allocator the calling crate can switch off
#: (:attr:`~composer.spec.cvlr.reference.PlatformGeneration.heap_opt_out`), ``certora`` turns that
#: switch on for a package that calls the macro and has no ``no-entrypoint`` to turn off: stake's
#: program calls ``entrypoint!`` unconditionally. Searched with comments removed (:data:`_COMMENT`).
_ENTRYPOINT_MACRO = re.compile(r"\bentrypoint(?:_no_alloc)?!\s*[(\[{]")

#: A Rust line or block comment. Block comments nest in Rust; a nested one leaves its tail behind,
#: which only matters if that tail spells a macro call.
_COMMENT = re.compile(r"//[^\n]*|/\*.*?\*/", re.DOTALL)


# ---------------------------------------------------------------------------------------------
# what a scaffolding run would change


@dataclass(frozen=True)
class Write:
    """One of AutoProver's files, planned whenever the file on disk differs from ``contents``.

    Whatever is at the path is replaced.
    """

    path: Path
    contents: str
    why: str


@dataclass(frozen=True)
class AppendSection:
    """Text appended at the end of one of the project's files, which is created if absent."""

    path: Path
    contents: str
    why: str


@dataclass(frozen=True)
class SourceEdit:
    """One of the project's own source files, rewritten.

    The whole file is recorded as planned and as it will be, so :func:`apply` writes ``after`` only
    over the text that was planned against and is :class:`ScaffoldStale` otherwise.
    """

    path: Path
    before: str
    after: str
    why: str


@dataclass(frozen=True)
class Addition:
    """One thing the plan adds to a manifest, and why."""

    edit: ManifestAddition
    why: str


@dataclass(frozen=True)
class EditManifest:
    """One of the project's manifests, with every addition the plan makes to it, in order.

    :func:`apply` makes them against the file as it is then, so a change to it since planning is
    kept. One that already has something the plan adds is :class:`ScaffoldStale`.
    """

    path: Path
    additions: tuple[Addition, ...]


type Change = Write | AppendSection | SourceEdit | EditManifest


@dataclass(frozen=True)
class Blocked:
    """A decision the scaffold will not make, with what would resolve it.

    A plan that contains one applies nothing.
    """

    path: Path
    problem: str
    resolution: str


@dataclass(frozen=True)
class ScaffoldPlan:
    """What scaffolding a project would change, computed without touching it."""

    package: str
    changes: tuple[Change, ...]
    #: What was already in place. "Did nothing" and "found everything already there" look the
    #: same in a diff.
    satisfied: tuple[str, ...]
    blocked: tuple[Blocked, ...]
    #: How this target spells platform paths. Computed once, with the plan, so a later compose of
    #: the same tuning files uses the same spelling.
    dialect: PathDialect = PathDialect()
    #: What the scaffold saw and left alone, that a reader of the results should know about.
    notes: tuple[str, ...] = ()

    def describe(self) -> str:
        lines = [f"CVLR scaffold for {self.package}:"]
        for change in self.changes:
            match change:
                case Write(path=path, why=why):
                    lines.append(f"  write {path} — {why}")
                case AppendSection(path=path, why=why):
                    lines.append(f"  extend {path} — {why}")
                case SourceEdit(path=path, why=why):
                    lines.append(f"  rewrite {path} — {why}")
                case EditManifest(path=path, additions=additions):
                    lines += [f"  edit {path} {a.edit.describe()} — {a.why}" for a in additions]
        lines += [f"  ok {note}" for note in self.satisfied]
        lines += [f"  note {note}" for note in self.notes]
        lines += [f"  BLOCKED {b.path}: {b.problem} — {b.resolution}" for b in self.blocked]
        return "\n".join(lines)


class ScaffoldStale(RuntimeError):
    """A file the plan edits changed after planning: a manifest gained something the plan adds,
    or a source file the plan rewrites is no longer the text it was planned against."""


class ScaffoldBlocked(RuntimeError):
    """:func:`apply` was called on a plan that still has :class:`Blocked` entries."""

    def __init__(self, blocked: tuple[Blocked, ...]) -> None:
        self.blocked = blocked
        super().__init__(
            "the project needs a decision no template can make:\n"
            + "\n".join(f"  {b.path}: {b.problem}\n    {b.resolution}" for b in blocked)
        )


# ---------------------------------------------------------------------------------------------
# the content


#: What the scaffold writes on every line it adds to a manifest.
_ADDED = "added by AutoProver"


@dataclass(frozen=True)
class ChainScaffold:
    """The facts on which the scaffold's steps diverge per chain. Everything else — the harness
    module tree, the feature gate, the gitignore, the cdylib requirement, the forks and commit
    patches the reference set names — is shared."""

    chain: str
    #: Whether the chain's prover reads tuning files. Without them the scaffold plans no ``envs/``
    #: files and no ``[package.metadata.certora]``, which is how ``cargo certora-sbf`` learns the
    #: sources and tuning files; the wasm build composes its manifest itself.
    tuning_files: bool
    #: Whether contracts are ``#![no_std]``. ``soroban-sdk`` defines ``panic_impl``, so core ``cvlr``
    #: (default feature ``cvlr-nondet/std``) must be ``default-features = false`` or the wasm build
    #: dies on a duplicate lang item. A host ``cargo check`` passes either way.
    no_std: bool
    #: Whether the harness gets :data:`SOROBAN_NONDET`, arbitrary values of the Soroban SDK's types.
    nondet_helpers: bool = False
    #: Whether a token client the contract calls is pointed at :data:`SOROBAN_TOKEN_MODEL`. Off in
    #: every policy here and turned on per run (``--token-model``), until the Soroban Prover reads
    #: the model's ``#[contracttype]`` keys reliably: a contract that publishes an event loses
    #: their digests on a prover without the EVMVerifier fix on ``cnandi/soroban-event-key-digest``,
    #: and Phoenix's soroban-sdk 22 build loses them without one. Two reads of one balance then
    #: disagree, and a balance rule fails on a counterexample that is not real.
    token_model: bool = False


SOLANA_SCAFFOLD = ChainScaffold(chain="solana", tuning_files=True, no_std=False)
SOROBAN_SCAFFOLD = ChainScaffold(
    chain="soroban", tuning_files=False, no_std=True, nondet_helpers=True
)

#: The harness module holding the Soroban SDK's arbitrary values (``harness_files/``).
SOROBAN_NONDET = "soroban_nondet"
#: The harness module holding the in-process token model (``harness_files/``), written only for a
#: contract whose token client the scaffold points at it (:mod:`composer.spec.cvlr.soroban_tokens`).
SOROBAN_TOKEN_MODEL = soroban_tokens.TOKEN_MODEL

_SCAFFOLDS = {s.chain: s for s in (SOLANA_SCAFFOLD, SOROBAN_SCAFFOLD)}


def scaffold_for(chain: str) -> ChainScaffold:
    """The scaffold policy for ``chain``, same key set as ``reference.REFERENCE_SET``."""
    try:
        return _SCAFFOLDS[chain]
    except KeyError:
        raise KeyError(
            f"no scaffold policy for chain {chain!r} (have: {', '.join(sorted(_SCAFFOLDS))})"
        ) from None


def _harness_source(relative: Path) -> str:
    """What the scaffold writes at ``relative`` under :data:`HARNESS_DIR`.

    Kept under ``harness_files/`` at the same path, named ``<stem>.template.rs``: copied into a
    project as it is, never compiled as part of AutoProver.
    """
    template = relative.with_name(f"{relative.stem}.template{relative.suffix}")
    return files(__package__).joinpath("harness_files", *template.parts).read_text()


def _soroban_nondet_source(reference: ChainReference) -> str:
    """:data:`SOROBAN_NONDET`'s source for ``reference``'s SDK generation. ``MuxedAddress`` exists
    from soroban-sdk 23, so its helper is written only for a generation that has the type."""
    source = _harness_source(Path(f"{SOROBAN_NONDET}.rs"))
    if int(_generation(reference.platform.witnesses[0].line)) >= 23:
        source += _harness_source(Path(f"{SOROBAN_NONDET}_muxed.rs"))
    return source


def _soroban_token_model_source(reference: ChainReference) -> str:
    """:data:`SOROBAN_TOKEN_MODEL`'s source for ``reference``'s SDK generation. From soroban-sdk
    23 a transfer's recipient is a ``MuxedAddress``, so the model accepts one only from there."""
    source = _harness_source(Path(f"{SOROBAN_TOKEN_MODEL}.rs"))
    if int(_generation(reference.platform.witnesses[0].line)) >= 23:
        source += _harness_source(Path(f"{SOROBAN_TOKEN_MODEL}_muxed.rs"))
    return source


def _harness_files(
    dialect: PathDialect,
    shim: HarnessShim | None = None,
    *,
    tuning_files: bool = True,
    nondet_helpers: str | None = None,
    token_model: str | None = None,
) -> tuple[Write, ...]:
    """AutoProver's files, with paths relative to the package root.

    ``mod.rs`` declares ``specs`` as ``pub``. ``cvlr::mock_fn(with = crate::certora::specs::…)``
    expands in the program's own file, outside ``certora``, so the path has to be visible from
    there. ``certora`` itself stays private. Under the feature gate the module exists only in a
    verification build, and it adds nothing to the crate's public API. A ``shim`` is declared the
    same way, beside ``specs``, for the same reason.

    ``specs/mod.rs`` is written empty so the module exists before any rule file does. A module
    created later is one a later step can forget to declare.
    """
    root = _harness_source(Path("mod.rs"))
    helpers: tuple[Write, ...] = ()
    if shim is not None:
        root += f"pub mod {shim.module};\n"
        helpers += (
            Write(
                path=HARNESS_DIR / f"{shim.module}.rs",
                contents=_harness_source(Path(f"{shim.template}.rs")),
                why=f"the {shim.module} account helpers, which no published CVLR crate provides",
            ),
        )
    if nondet_helpers is not None:
        root += f"pub mod {SOROBAN_NONDET};\n"
        helpers += (
            Write(
                path=HARNESS_DIR / f"{SOROBAN_NONDET}.rs",
                contents=nondet_helpers,
                why="arbitrary values of the Soroban SDK's types",
            ),
        )
    if token_model is not None:
        root += f"pub mod {SOROBAN_TOKEN_MODEL};\n"
        helpers += (
            Write(
                path=HARNESS_DIR / f"{SOROBAN_TOKEN_MODEL}.rs",
                contents=token_model,
                why="the tokens the contract calls, modelled in-process",
            ),
        )
    return (
        Write(
            path=HARNESS_DIR / "mod.rs",
            contents=root,
            why="the harness module root",
        ),
        *helpers,
        Write(
            path=SPECS_DIR / "mod.rs",
            contents=_harness_source(Path("specs") / "mod.rs"),
            why="where authored rules land",
        ),
        *(
            Write(
                path=ENVS_DIR / family.composite,
                contents=compose_env(family, dialect=dialect),
                why=f"the {family.kind.lower()} the build reports to the prover",
            )
            for family in (ENV_FAMILIES if tuning_files else ())
        ),
    )


_CERTORA_OFF = f'not(feature = "{DEFAULT_FEATURE}")'
_GATE = f"#[cfg({_CERTORA_OFF})]"

#: The start of a crate-level attribute, which is all ``no_std`` can be. Anchored at a line's start
#: so a ``//!`` doc line that quotes one is left alone.
_INNER_ATTRIBUTE = re.compile(r"^(?P<indent>[ \t]*)#!\[", re.MULTILINE)

#: A framework macro that installs a global allocator or a panic handler, called by any path, or
#: the ``#[panic_handler]`` attribute. ``program_entrypoint!`` installs neither and is not matched.
_RUNTIME_ITEM = re.compile(
    r"^(?P<indent>[ \t]*)(?P<item>#\[\s*panic_handler\s*\]"
    r"|(?:::)?(?:\w+\s*::\s*)*"
    r"(?:entrypoint|entrypoint_with_r2|lazy_entrypoint|default_allocator|no_allocator"
    r"|nostd_panic_handler)\s*!)",
    re.MULTILINE,
)


def _closing(source: str, start: int) -> int | None:
    """The index of the bracket that closes the one at ``start``, or ``None`` if it is unclosed.

    String literals are skipped, so a ``]`` or ``)`` in a ``feature = "…"`` does not count.
    """
    depth = 0
    quoted = False
    i = start
    while i < len(source):
        c = source[i]
        if quoted:
            if c == "\\":
                i += 1
            elif c == '"':
                quoted = False
        elif c == '"':
            quoted = True
        elif c in "([{":
            depth += 1
        elif c in ")]}":
            depth -= 1
            if depth == 0:
                return i
        i += 1
    return None


def _top_level_args(text: str) -> list[str]:
    """``text`` split at the commas outside any bracket or string, each part stripped."""
    parts: list[str] = []
    depth = 0
    quoted = False
    begin = 0
    for i, c in enumerate(text):
        if quoted:
            quoted = c != '"' or text[i - 1] == "\\"
        elif c == '"':
            quoted = True
        elif c in "([{":
            depth += 1
        elif c in ")]}":
            depth -= 1
        elif c == "," and depth == 0:
            parts.append(text[begin:i].strip())
            begin = i + 1
    parts.append(text[begin:].strip())
    return [part for part in parts if part]


def _std_attribute(body: str, indent: str) -> str | None:
    """The crate attribute ``#![body]`` with ``no_std`` gated off under the feature, or ``None``
    when it does not make the crate ``no_std`` or already leaves it ``std`` under the feature.

    In a ``cfg_attr`` that applies several attributes, only ``no_std`` moves to an attribute of its
    own. The others keep the condition they had.
    """
    body = body.strip()
    if body == "no_std":
        return f"{indent}#![cfg_attr({_CERTORA_OFF}, no_std)]"
    opened = re.match(r"cfg_attr\s*\(", body)
    if opened is None or _closing(body, opened.end() - 1) != len(body) - 1:
        return None
    condition, *attributes = _top_level_args(body[opened.end() : -1])
    if "no_std" not in attributes or _CERTORA_OFF in condition:
        return None
    rest = [a for a in attributes if a != "no_std"]
    kept = f"{indent}#![cfg_attr({condition}, {', '.join(rest)})]\n" if rest else ""
    return f"{kept}{indent}#![cfg_attr(all({condition}, {_CERTORA_OFF}), no_std)]"


def _with_std(source: str) -> str:
    """``source`` as it has to be to compile with the harness, which links ``std`` through cvlr.

    ``no_std`` is gated off under the feature, so a rule can use what ``std`` has. ``std`` brings
    its own panic handler, so one the crate defines is a duplicate of it and is gated off. So are
    the framework's allocators: the bump allocator writes the heap at a fixed address, and a rule
    that allocates through ``__rust_alloc`` beside it fails with Prover error 3309. ``entrypoint!``
    installs both, and goes with them, as ``no-entrypoint`` takes it out of an SDK program.
    """
    pieces: list[str] = []
    copied = 0
    for match in _INNER_ATTRIBUTE.finditer(source):
        if match.start() < copied:
            continue
        close = _closing(source, match.end() - 1)
        if close is None:
            break
        rewritten = _std_attribute(source[match.end() : close], match.group("indent"))
        if rewritten is not None:
            pieces += [source[copied : match.start()], rewritten]
            copied = close + 1
    source = "".join(pieces) + source[copied:]

    def gate(match: re.Match[str]) -> str:
        preceding = source[: match.start()].rstrip("\n").rsplit("\n", 1)[-1].strip()
        if preceding == _GATE:
            return match.group(0)
        return f"{match.group('indent')}{_GATE}\n{match.group(0)}"

    return _RUNTIME_ITEM.sub(gate, source)


def _lib_declaration() -> str:
    """The line that pulls the harness into the crate.

    The ``cfg`` is on this declaration, so the harness's submodules need no gate of their own.
    """
    return f'\n#[cfg(feature = "{DEFAULT_FEATURE}")]\nmod certora;\n'


def _metadata_table(*, inlining: Path, summaries: Path) -> tuple[TableItem, ...]:
    """``[package.metadata.certora]``. Tuning-file paths are relative to the package root."""
    return (
        Comment('"Cargo.toml" is included: `.certora_sources` is what the report and the'),
        Comment("counterexample analyzer read, and a source tree with no manifest cannot be"),
        Comment("rebuilt."),
        ("sources", ["Cargo.toml", "src/**/*.rs"]),
        ("solana_inlining", [str(inlining)]),
        ("solana_summaries", [str(summaries)]),
    )


# ---------------------------------------------------------------------------------------------
# planning


_MOD_CERTORA = re.compile(r"^[ \t]*(?:pub[ \t]+)?mod[ \t]+certora[ \t]*;", re.MULTILINE)


def _project_relative(path: Path, root: Path) -> Path:
    """``path`` spelled against ``root``.

    Raises when ``path`` is outside ``root``. Every path here comes from ``cargo metadata``, so
    one outside the workspace means the workspace was read from somewhere other than the project
    being scaffolded.
    """
    try:
        return path.resolve().relative_to(root.resolve())
    except ValueError:
        raise ScaffoldOutsideProject(f"{path} is not under {root}") from None


class ScaffoldOutsideProject(RuntimeError):
    """A path in the plan is outside the project root."""


def _dependency(
    *, inherit: bool, crate: CrateRelease, default_features: bool = True
) -> Mapping[str, str | bool | Sequence[str]]:
    """A CVLR dependency entry. ``optional`` is what makes ``dep:`` usable in the feature, and
    what keeps CVLR out of a release build."""
    pin: dict[str, str | bool | Sequence[str]] = (
        {"workspace": True} if inherit else {"version": f"={crate.version}"}
    )
    if crate.features:
        pin["features"] = list(crate.features)
    if not default_features:
        pin["default-features"] = False
    return {**pin, "optional": True}


def _default_features(
    crate: CrateRelease, reference: ChainReference, chain: ChainScaffold
) -> bool:
    """False only for the core crate on a ``no_std`` chain (:attr:`ChainScaffold.no_std`)."""
    return not (chain.no_std and crate.name == reference.core.name)


class _PlanBuilder:
    """A :class:`ScaffoldPlan` as the planning steps assemble it.

    Each step records into one builder what it would change, what it found already in place, and
    what stops the scaffold. Manifests are keyed by project-relative path. Several steps can add
    to one file: a package at the workspace root gets the workspace pins, the forks, and its own
    entries in one ``Cargo.toml``. Each file becomes one :class:`EditManifest`.
    """

    def __init__(self, root: Path) -> None:
        self._root = root
        self._read: dict[Path, Manifest] = {}
        self._additions: dict[Path, list[Addition]] = {}
        self._changes: list[Change] = []
        self._satisfied: list[str] = []
        self._notes: list[str] = []
        self._blocked: list[Blocked] = []

    def read(self, relative: Path) -> Manifest:
        if relative not in self._read:
            self._read[relative] = read_manifest(self._root / relative)
        return self._read[relative]

    def add_manifest_edit(self, relative: Path, edit: ManifestAddition, why: str) -> None:
        self._additions.setdefault(relative, []).append(Addition(edit, why))

    def add_change(self, change: Change) -> None:
        self._changes.append(change)

    def add_satisfied(self, note: str) -> None:
        self._satisfied.append(note)

    def add_note(self, note: str) -> None:
        self._notes.append(note)

    def add_blocked(self, blocked: Blocked) -> None:
        self._blocked.append(blocked)

    def build(self, package: str, dialect: PathDialect) -> ScaffoldPlan:
        manifest_edits = [
            EditManifest(path=relative, additions=tuple(additions))
            for relative, additions in self._additions.items()
        ]
        return ScaffoldPlan(
            package=package,
            changes=tuple(self._changes + manifest_edits),
            satisfied=tuple(self._satisfied),
            blocked=tuple(self._blocked),
            dialect=dialect,
            notes=tuple(self._notes),
        )


def _generation(version: str) -> str:
    """The platform generation a version belongs to: its major component, or major.minor below 2.

    ``solana-program`` 2.2 and 2.3 are the same generation. 1.18 and 2.2 are not, and each
    generation has its own ``AccountInfo`` type. Before 2.0, Solana's minor releases broke
    compatibility: ``cvlr-solana`` 0.4 requires ``^1.18``, and 1.17's ``solana-frozen-abi`` pins an
    ``ahash`` the current platform tools cannot compile."""
    major, _, rest = version.partition(".")
    if major in ("0", "1"):
        return f"{major}.{rest.split('.', maxsplit=1)[0]}"
    return major


@dataclass(frozen=True)
class _OnGeneration:
    """The package links the reference's generation of its platform crates."""

    witness: CrateRequirement | None = None
    #: The versions of ``witness`` linked into the package.
    builds: tuple[str, ...] = ()


@dataclass(frozen=True)
class _OffGeneration:
    """The package links a copy of ``witness`` from another generation. ``witness`` is the crate at
    the newest line the generation accepts, which is what a refusal tells the author to move to."""

    witness: CrateRequirement
    builds: tuple[str, ...]


def _read_platform(
    workspace: Workspace, package: CratePackage, reference: ChainReference
) -> _OnGeneration | _OffGeneration | None:
    """Which generation ``package`` is on, as far as ``reference`` can tell. ``None`` when it links
    none of the reference's witnesses.

    The first witness the package resolves decides, and later witnesses are not consulted. The list
    is most-specific first, because a newer generation resolves only the specific crate. A crate
    listed at several lines is one witness, on the generation at any of them. Every copy of that
    witness linked into ``package`` has to be on the generation. A copy from another generation
    still meets CVLR's types when a dependent passes an account to a helper. A copy that only
    another member links, or that only a dev-dependency pulls in, is not compiled with the harness.
    """
    linked = workspace.linked_into(package)
    witnesses = reference.platform.witnesses
    for name in dict.fromkeys(w.name for w in witnesses):
        copies = [c for c in linked if c.name == name]
        if not copies:
            continue
        lines = [w for w in witnesses if w.name == name]
        on = {_generation(w.line) for w in lines}
        off = tuple(c.version for c in copies if _generation(c.version) not in on)
        if off:
            return _OffGeneration(lines[0], off)
        return _OnGeneration(lines[0], tuple(c.version for c in copies))
    return None


def select_generation(
    workspace: Workspace, package: CratePackage, candidates: Sequence[ChainReference]
) -> ChainReference | None:
    """The reference set in ``candidates`` for the platform generation ``package`` is on.

    ``None`` when the package links none of their witnesses. The set is specialized to the
    workspace (:meth:`~composer.spec.cvlr.reference.ChainReference.for_target`): a conditional
    crate is declared when the workspace resolves its trigger. ``candidates`` are newest first
    (:data:`~composer.spec.cvlr.reference.REFERENCE_SET`), and the first match wins, with one
    exception. A framework's generation matches only a package that declares the framework itself.
    A framework a dependency links is that dependency's business: the program's handlers take the
    account type of whatever it does declare. Such a package still matches when no other
    generation does, so that :func:`_check_shim_dependency` can say what it is missing.
    """
    on = [
        reference
        for reference in candidates
        if isinstance(_read_platform(workspace, package, reference), _OnGeneration)
    ]
    manifest = read_manifest(package.root / "Cargo.toml")
    chosen = next(
        (r for r in on if r.shim is None or manifest.declares(r.shim.requires)),
        next(iter(on), None),
    )
    return None if chosen is None else chosen.for_target(lambda name: bool(workspace.resolved(name)))


def _check_platform(
    workspace: Workspace, package: CratePackage, reference: ChainReference, plan: _PlanBuilder
) -> None:
    """Refuse to pin a CVLR release the project's platform generation cannot use.

    ``solana-program`` 1.18 and ``cvlr-solana`` 0.5.x have different ``AccountInfo`` types, and the
    chain crate's helpers return the other generation's type, so that combination does not compile.
    The reference records the generation a chain crate requires
    (:class:`~composer.spec.cvlr.reference.PlatformGeneration`). This check runs before the pin is
    written. :func:`_read_platform` reads the generation.
    """
    match _read_platform(workspace, package, reference):
        case _OffGeneration(witness=witness, builds=builds):
            plan.add_blocked(
                Blocked(
                    path=Path("Cargo.toml"),
                    problem=(
                        f"this project builds {witness.name} {', '.join(builds)}, and the CVLR "
                        f"line this build supports ({reference.line()}) requires "
                        f"{reference.platform.label}"
                    ),
                    resolution=f"move the project to {witness.name} {witness.line}",
                )
            )
        case _OnGeneration(witness=witness, builds=builds) if witness is not None:
            _check_patch_level(witness, builds, reference, plan)
        case _OnGeneration() | None:
            pass


def _version_tuple(version: str) -> tuple[int, ...]:
    """A version as integers, for comparison. A non-numeric tail (``-rc1``) ends the parse, so a
    prerelease compares as its release rather than refusing a project over a suffix."""
    out: list[int] = []
    for part in version.split("."):
        digits = ""
        for ch in part:
            if not ch.isdigit():
                break
            digits += ch
        if not digits:
            break
        out.append(int(digits))
    return tuple(out)


def _check_patch_level(
    witness: CrateRequirement,
    builds: tuple[str, ...],
    reference: ChainReference,
    plan: _PlanBuilder,
) -> None:
    """Refuse a project *locked* below the patch the chain crate's own requirement names.

    The generation matches, so nothing is incompatible: cargo cannot resolve the two, and reports
    it as a version conflict that names neither the CVLR crate nor the lockfile. The manifest's own
    range usually already admits the newer patch, so the fix is a lockfile update.
    """
    minimum = reference.platform.minimum
    if minimum is None:
        return
    below = [v for v in builds if _version_tuple(v) < _version_tuple(minimum)]
    if not below:
        return
    plan.add_blocked(
        Blocked(
            path=Path("Cargo.toml"),
            problem=(
                f"this project is locked to {witness.name} {', '.join(below)}, and the CVLR line "
                f"for {reference.platform.label} ({reference.line()}) requires at least {minimum}"
            ),
            resolution=(
                f"run `cargo update -p {witness.name}` (the manifest's range normally already "
                f"allows {minimum}), or pin {witness.name} to {minimum} or newer"
            ),
        )
    )


@dataclass(frozen=True)
class _Pinned:
    """The project states a version requirement for a CVLR crate."""

    requirement: str


@dataclass(frozen=True)
class _Unpinned:
    """The project names a CVLR crate without a version: a git or path dependency.

    Which release that checkout is cannot be read from the manifest, and the gate cannot pass
    something it cannot read.
    """

    #: How the manifest names it, as the phrase that goes in the refusal — "as a git dependency".
    how: str


def _declaration(
    workspace: Workspace, package: CratePackage, crate: str
) -> _Pinned | _Unpinned | None:
    """How this project declares ``crate``, or ``None`` when it does not.

    Both manifests that can name a dependency are consulted, and ``workspace = true`` is followed
    to the root's ``[workspace.dependencies]``. A crate declared only in that table is still a
    declaration: no member depends on it yet, so the resolved graph does not mention it, but the
    scaffold is about to make a member inherit it.
    """
    spec = read_manifest(package.root / "Cargo.toml").dependencies.get(crate)
    if spec is None or spec.workspace:
        spec = read_manifest(workspace.root / "Cargo.toml").workspace_dependencies.get(crate)
    match spec:
        case None:
            return None
        case Dependency(version=str(version)):
            return _Pinned(version)
        case Dependency(git=str()):
            return _Unpinned("as a git dependency")
        case Dependency(path=str()):
            return _Unpinned("as a path dependency")
        case _:
            return _Unpinned("without a version")


def _check_pins(
    workspace: Workspace, package: CratePackage, reference: ChainReference, plan: _PlanBuilder
) -> None:
    """Refuse a project that is on a CVLR release other than the one this build is pinned to.

    One line is supported per platform generation, and ``reference`` is the set
    :func:`select_generation` picked for this project. Everything this scaffold writes belongs to
    it: the pins, the specializations added beside them, and the env files
    :mod:`composer.spec.cvlr.tuning` composes. A project already on another line cannot be given
    those without putting two CVLR generations in one graph, which does not compile, so it is
    refused.

    Two readings, because neither alone covers the project. The resolved graph is exact and
    settles a crate some member already depends on. The manifests settle a crate declared in
    ``[workspace.dependencies]`` that no member depends on yet — absent from the graph, and about
    to be inherited by the member this scaffold is setting up.

    A crate the project does not name at all is not checked. That is
    :class:`~composer.spec.cvlr.crates.Absent`, the ordinary state of a specialization the project
    has no use for, and refusing it would refuse every project this scaffold exists to set up.
    """
    for release in reference.crates():
        supported = f"this build supports only {release.name} {release.version}"
        fix = f"move the project to {release.name} {release.version}"
        off = [c.version for c in workspace.resolved(release.name) if c.version != release.version]
        if off:
            builds = ", ".join(off)
            plan.add_blocked(
                Blocked(
                    path=Path("Cargo.toml"),
                    problem=f"this project builds {release.name} {builds}, and {supported}",
                    resolution=fix,
                )
            )
            continue
        match _declaration(workspace, package, release.name):
            case _Pinned(requirement) if requirement.removeprefix("=") != release.version:
                plan.add_blocked(
                    Blocked(
                        path=Path("Cargo.toml"),
                        problem=(
                            f"this project declares {release.name} {requirement}, and {supported}"
                        ),
                        resolution=fix,
                    )
                )
            case _Unpinned(how):
                plan.add_blocked(
                    Blocked(
                        path=Path("Cargo.toml"),
                        problem=(
                            f"this project declares {release.name} {how}, so its release cannot "
                            f"be checked, and {supported}"
                        ),
                        resolution=(
                            f"declare {release.name} {release.version} as a registry dependency"
                        ),
                    )
                )
            case _:
                pass


def _plan_workspace_manifest(
    reference: ChainReference, chain: ChainScaffold, plan: _PlanBuilder
) -> None:
    """Pins in ``[workspace.dependencies]``, when the root manifest has a ``[workspace]``."""
    path = Path("Cargo.toml")
    root = plan.read(path)
    if root.workspace is None:
        return

    declared = root.workspace.dependencies
    pins: list[tuple[str, TomlValue]] = []
    for crate in reference.scaffold_crates():
        if crate.name in declared:
            plan.add_satisfied(
                f"{crate.name} is already a workspace dependency, so it is left as it is; its "
                f"release is checked on its own"
            )
            continue
        pin: dict[str, str | bool] = {"version": f"={crate.version}"}
        # A member's `default-features = false` is ignored unless the workspace entry says it too.
        if not _default_features(crate, reference, chain):
            pin["default-features"] = False
        pins.append((crate.name, pin))
    if pins:
        plan.add_manifest_edit(
            path,
            AddEntries(("workspace", "dependencies"), tuple(pins)),
            "pin the CVLR releases the reference set names, for the whole workspace",
        )


def local_dependencies(workspace: Workspace, package: CratePackage) -> tuple[CratePackage, ...]:
    """The workspace crates ``package`` depends on by path, in manifest order.

    Read from the manifest's ``path =`` entries, not from the resolved graph. The question is
    which crates this project owns. A registry crate that a patch table resolves to a workspace
    member is still somebody else's code.
    """
    declared = read_manifest(package.root / "Cargo.toml").dependencies
    named = [name for name, spec in declared.items() if spec.path is not None]
    return tuple(
        found for name in named if (found := workspace.member(name)) is not None
    )


#: Directories beside a library's root that cargo builds as other targets, or writes to.
_NOT_LIBRARY = frozenset({"target", "tests", "examples", "benches"})


def _library_sources(package: CratePackage) -> Iterator[tuple[Path, str]]:
    """The ``.rs`` files of ``package``'s library, with their text, ``lib.rs`` included.

    Every file under the library root's directory, which is where its modules are, except the
    harness, and except what is not the library's when that directory is the package root: build
    output, the other cargo targets, hidden directories and other packages. A file that is not
    UTF-8 is skipped. It is not Rust source cargo would compile, and nothing could be written back
    over it.
    """
    if package.lib is None:
        return
    top = package.lib.src_path.parent
    harness = package.root / HARNESS_DIR
    for directory, subdirectories, names in os.walk(top):
        here = Path(directory)
        subdirectories[:] = sorted(
            d
            for d in subdirectories
            if not d.startswith(".")
            and not (here == package.root and d in _NOT_LIBRARY)
            and here / d != harness
            and not (here / d / "Cargo.toml").is_file()
        )
        for name in sorted(n for n in names if n.endswith(".rs")):
            try:
                yield here / name, (here / name).read_text()
            except UnicodeDecodeError:
                continue


def _calls_entrypoint(package: CratePackage) -> bool:
    """Whether ``package``'s library calls ``entrypoint!`` or ``entrypoint_no_alloc!``."""
    return any(
        _ENTRYPOINT_MACRO.search(_COMMENT.sub(" ", text)) for _, text in _library_sources(package)
    )


def _entrypoint_switch(package: CratePackage, reference: ChainReference) -> CargoFeature | None:
    """The feature that keeps ``package``'s entrypoint, and the allocator it installs, out of a
    verification build: ``no-entrypoint`` when the package declares it, else the platform's
    :attr:`~composer.spec.cvlr.reference.PlatformGeneration.heap_opt_out` when it calls
    ``entrypoint!``, else nothing."""
    if NO_ENTRYPOINT_FEATURE in package.features:
        return NO_ENTRYPOINT_FEATURE
    heap_opt_out = reference.platform.heap_opt_out
    if heap_opt_out is not None and _calls_entrypoint(package):
        return heap_opt_out
    return None


def _certora_feature(package: CratePackage, reference: ChainReference) -> list[str]:
    """What ``package``'s ``certora`` feature turns on within ``package`` itself: the CVLR
    crates, and the entrypoint switch (:func:`_entrypoint_switch`)."""
    enables = [f"dep:{c.name}" for c in reference.scaffold_crates()]
    if (switch := _entrypoint_switch(package, reference)) is not None:
        enables.insert(0, switch)
    return enables


def _plan_feature_forwarding(
    workspace: Workspace,
    package: CratePackage,
    reference: ChainReference,
    chain: ChainScaffold,
    plan: _PlanBuilder,
) -> None:
    """Give each library crate the program depends on its own ``certora`` feature.

    A cargo feature is a named on/off switch that a crate (a Rust package) declares. Code marked
    with a feature is compiled only when that feature is on. The libraries in question are the
    crates in this project that the program uses by folder path, not ones downloaded from a
    registry.

    Sometimes verification needs to change code inside one of those libraries. That change must
    not end up in a normal build, so it is marked with a feature, and it has to be a feature that
    library declares itself. Turning on the program's ``certora`` feature turns on each library's
    ``certora`` feature too.

    Each verification unit also has its own feature (``certora_unit_x``). Those features are
    empty and affect only the program's own code (:func:`declare_unit_features`). If they were
    passed down to the libraries (``certora_unit_x = ["library/certora_unit_x"]``), every unit
    would build the libraries with different switches, so cargo would recompile them for each
    unit. Passing down only the shared ``certora`` feature means every unit builds the libraries
    the same way. The trade-off is that a library change marked this way is on for every unit,
    not only the one that needed it.

    This runs at setup, not when the first library change is made. Cargo decides which features
    are on when a build starts, so a feature added to a library after that is not seen by that
    build.
    """
    for dep in local_dependencies(workspace, package):
        path = dep.root.resolve().relative_to(workspace.root.resolve()) / "Cargo.toml"
        manifest = plan.read(path)
        if DEFAULT_FEATURE in manifest.features:
            plan.add_satisfied(f"{dep.name} already declares a `{DEFAULT_FEATURE}` feature")
            continue
        missing = [c for c in reference.scaffold_crates() if c.name not in manifest.dependencies]
        plan.add_manifest_edit(
            path,
            AddEntries(("features",), ((DEFAULT_FEATURE, _certora_feature(dep, reference)),)),
            f"so a verification-only edit inside {dep.name} can be gated — the program's "
            f"`{DEFAULT_FEATURE}` forwards to it",
        )
        if missing:
            plan.add_manifest_edit(
                path,
                AddEntries(
                    ("dependencies",),
                    tuple(
                        (
                            c.name,
                            _dependency(
                                inherit=False,
                                crate=c,
                                default_features=_default_features(c, reference, chain),
                            ),
                        )
                        for c in missing
                    ),
                ),
                f"the CVLR crates {dep.name}'s `{DEFAULT_FEATURE}` feature enables",
            )


def _plan_package_manifest(
    workspace: Workspace,
    package: CratePackage,
    relative: Path,
    reference: ChainReference,
    chain: ChainScaffold,
    plan: _PlanBuilder,
    *,
    inherit: bool,
) -> None:
    """Plan the edits to the scaffolded package's own ``Cargo.toml``.

    Three things go there, each skipped when the manifest already has it:

    - the CVLR crates, as optional dependencies, so a release build does not compile them;
    - the ``certora`` feature, which turns those dependencies on, along with the entrypoint switch
      (:func:`_entrypoint_switch`) and every local dependency's own ``certora`` feature
      (:func:`_plan_feature_forwarding`);
    - ``[package.metadata.certora]``, which tells the prover where the sources and tuning files
      are.

    ``inherit`` writes each dependency as ``workspace = true``. It is set when the root manifest
    has a ``[workspace]``, where :func:`_plan_workspace_manifest` puts the pins.

    Two things stop the scaffold here: a package that builds no ``cdylib``, since the prover has
    no object to read, and a ``certora`` feature that exists while no CVLR crate is a dependency,
    since the name then means something the scaffold should not extend.
    """
    manifest_rel = relative / "Cargo.toml"
    manifest = plan.read(manifest_rel)

    if package.lib is None or not package.lib.builds_shared_object:
        plan.add_blocked(
            Blocked(
                path=manifest_rel,
                problem=(
                    f"{package.name} builds no {SHARED_OBJECT_TYPE}, so there is no program for "
                    f"the prover to read"
                ),
                resolution=(
                    f'add `crate-type = ["{SHARED_OBJECT_TYPE}"]` to `[lib]` if this package is '
                    f"the on-chain program, or scaffold the package that is"
                ),
            )
        )

    wanted = reference.scaffold_crates()
    missing = [c for c in wanted if c.name not in manifest.dependencies]
    for crate in wanted:
        if crate not in missing:
            plan.add_satisfied(f"{crate.name} is already a dependency of {package.name}")

    features = manifest.features
    if DEFAULT_FEATURE in features:
        plan.add_satisfied(
            f"the `{DEFAULT_FEATURE}` feature already exists as {features[DEFAULT_FEATURE]!r}"
        )
        if missing and len(missing) < len(wanted):
            # A crate the reference set has added since this project was set up: declared below,
            # and turned on here, or the `certora` build never compiles it.
            plan.add_manifest_edit(
                manifest_rel,
                ExtendArray(
                    ("features",), DEFAULT_FEATURE, tuple(f"dep:{c.name}" for c in missing)
                ),
                f"turn on the CVLR crates added since the project was set up "
                f"({', '.join(c.name for c in missing)})",
            )
        if len(missing) == len(wanted):
            plan.add_blocked(
                Blocked(
                    path=manifest_rel,
                    problem=(
                        f"`{DEFAULT_FEATURE}` is already a feature but no CVLR crate is a "
                        f"dependency, so the name means something else in this package"
                    ),
                    resolution=(
                        "rename that feature, or add the CVLR dependencies to it by hand and re-run"
                    ),
                )
            )
    else:
        # Cargo features don't cross crate boundaries: the program's `certora` turns on a
        # library's only by naming it here. See :func:`_plan_feature_forwarding`.
        enables = _certora_feature(package, reference) + [
            f"{dep.name}/{DEFAULT_FEATURE}" for dep in local_dependencies(workspace, package)
        ]
        # A feature cargo does not know cannot be enabled, so the heap opt-out is declared when the
        # package has not declared it.
        heap_opt_out = reference.platform.heap_opt_out
        declared: tuple[tuple[str, TomlValue], ...] = (
            ((heap_opt_out, []),)
            if heap_opt_out is not None and heap_opt_out in enables and heap_opt_out not in features
            else ()
        )
        plan.add_manifest_edit(
            manifest_rel,
            AddEntries(("features",), (*declared, (DEFAULT_FEATURE, enables))),
            f"the feature that compiles the harness in ({', '.join(enables)})",
        )

    if missing:
        plan.add_manifest_edit(
            manifest_rel,
            AddEntries(
                ("dependencies",),
                tuple(
                    (
                        c.name,
                        _dependency(
                            inherit=inherit,
                            crate=c,
                            default_features=_default_features(c, reference, chain),
                        ),
                    )
                    for c in missing
                ),
            ),
            "the CVLR dependencies a verification build compiles",
        )

    if not chain.tuning_files:
        pass
    elif manifest.certora_metadata is not None:
        plan.add_satisfied("[package.metadata.certora] already declares sources and tuning files")
    else:
        plan.add_manifest_edit(
            manifest_rel,
            AddTable(
                ("package", "metadata", "certora"),
                _metadata_table(
                    inlining=ENVS_DIR / INLINING.composite,
                    summaries=ENVS_DIR / SUMMARIES.composite,
                ),
            ),
            "the sources and tuning files the prover reads",
        )


def _plan_token_model(package: CratePackage, relative: Path, plan: _PlanBuilder) -> bool:
    """Point the package's token clients at :data:`SOROBAN_TOKEN_MODEL`
    (:mod:`composer.spec.cvlr.soroban_tokens`). Returns whether the package has one, and so needs
    the model.

    Planned before anything appends to the same files: a :class:`SourceEdit` applies only over
    the text it was planned from.
    """
    edits = soroban_tokens.plan_token_edits(package.root, skip=package.root / HARNESS_DIR)

    def rel(path: Path) -> Path:
        return relative / path.relative_to(package.root)

    for site in edits.sites:
        if site.done:
            plan.add_satisfied(
                f"{rel(site.path)}:{site.line} already points `{site.name}` at the token model"
            )
    for path, (original, edited) in edits.edited.items():
        names = ", ".join(
            f"`{s.name}`" for s in edits.sites if s.path == path and not s.done
        )
        plan.add_change(
            SourceEdit(
                path=rel(path),
                before=original,
                after=edited,
                why=f"under the feature, {names} is the in-process token model",
            )
        )
    for note in edits.notes:
        plan.add_note(f"{rel(note.path)}:{note.line}: {note.text}")
    return bool(edits.sites)


def _plan_harness(
    package: CratePackage,
    relative: Path,
    dialect: PathDialect,
    reference: ChainReference,
    chain: ChainScaffold,
    plan: _PlanBuilder,
    *,
    token_model: bool = False,
) -> None:
    shim = reference.shim
    if shim is not None:
        _check_shim_dependency(package, relative, shim, plan)
    helpers = _soroban_nondet_source(reference) if chain.nondet_helpers else None
    model = _soroban_token_model_source(reference) if token_model else None
    for file in _harness_files(
        dialect, shim, tuning_files=chain.tuning_files, nondet_helpers=helpers, token_model=model
    ):
        on_disk = package.root / file.path
        if on_disk.is_file() and on_disk.read_text() == file.contents:
            plan.add_satisfied(f"{relative / file.path} is current")
        else:
            plan.add_change(replace(file, path=relative / file.path))


_STD_WHY = (
    "gate no_std, the panic handler and the allocator off under the feature: cvlr links std, "
    "whose panic handler would be a second one (E0152), and a rule's allocations would collide "
    "with the bump allocator's (Prover error 3309)"
)
_DECLARATION_WHY = "pull the harness into the crate, gated on the feature"


def _plan_sources(
    package: CratePackage, relative: Path, shim: HarnessShim | None, plan: _PlanBuilder
) -> None:
    """The changes to the library's own sources: the harness module's declaration in its root, and
    for a program on a framework (``shim``), its runtime gated off under the feature
    (:func:`_with_std`), as hand-written Pinocchio verification projects do.

    An SDK program needs no rewrite. It builds with ``std``, and ``no-entrypoint`` or the
    platform's heap switch takes its allocator out. A framework program has neither, and may
    install its allocator or panic handler anywhere in the library, so every file is read. A root
    that needs both gets one :class:`SourceEdit` that carries the declaration too.
    """
    if package.lib is None:
        return
    lib = package.lib.src_path
    lib_rel = relative / _project_relative(lib, package.root)
    # cargo metadata reports a `[lib] path` without checking the file exists.
    if not lib.is_file():
        plan.add_blocked(
            Blocked(
                path=relative / "Cargo.toml",
                problem=(
                    f"{package.name}'s library source, {lib_rel}, does not exist, so there is no "
                    f"crate to add the harness to"
                ),
                resolution=(
                    "point `[lib] path` at the program's source, or scaffold the package that has it"
                ),
            )
        )
        return

    root_text: str | None = None
    for source, before in _library_sources(package):
        if source == lib:
            root_text = before
            continue
        after = _with_std(before) if shim is not None else before
        if after != before:
            plan.add_change(
                SourceEdit(
                    path=relative / _project_relative(source, package.root),
                    before=before,
                    after=after,
                    why=_STD_WHY,
                )
            )
    if root_text is None:
        plan.add_blocked(
            Blocked(
                path=lib_rel,
                problem=f"{lib_rel} is not UTF-8 text, so the harness cannot be declared in it",
                resolution="save it as UTF-8",
            )
        )
        return

    before = root_text
    after = _with_std(before) if shim is not None else before
    declared = _MOD_CERTORA.search(before) is not None
    if declared:
        plan.add_satisfied(f"{lib_rel} already declares the harness module")
    if after != before:
        plan.add_change(
            SourceEdit(
                path=lib_rel,
                before=before,
                after=after if declared else after + _lib_declaration(),
                why=_STD_WHY if declared else f"{_STD_WHY}; {_DECLARATION_WHY}",
            )
        )
    elif not declared:
        plan.add_change(
            AppendSection(path=lib_rel, contents=_lib_declaration(), why=_DECLARATION_WHY)
        )


def _plan_nondet_impls(
    package: CratePackage, relative: Path, reference: ChainReference, plan: _PlanBuilder
) -> None:
    """Append ``Nondet`` implementations of the package's contract types to the files defining them
    (:mod:`composer.spec.cvlr.soroban_types`).

    A name defined in two files is left out: ``use super::*`` in a third file could mean either.
    """
    sources = soroban_types.package_sources(package.root / "src", skip=package.root / HARNESS_DIR)
    defined = {path: soroban_types.parse_contract_types(path.read_text(errors="replace")) for path in sources}
    counts = Counter(t.name for types in defined.values() for t in types)
    muxed = int(_generation(reference.platform.witnesses[0].line)) >= 23
    implemented = frozenset(
        t.name
        for t in soroban_types.implementable(
            [t for types in defined.values() for t in types if counts[t.name] == 1], muxed=muxed
        )
    )
    for path, types in defined.items():
        mine = [t for t in types if t.name in implemented]
        if not mine:
            continue
        rel = relative / path.relative_to(package.root)
        if soroban_types.has_nondet_module(path.read_text(errors="replace")):
            plan.add_satisfied(f"{rel} already has its contract types' arbitrary values")
            continue
        plan.add_change(
            AppendSection(
                path=rel,
                contents=soroban_types.render_nondet_module(
                    mine, implemented, muxed=muxed, feature=DEFAULT_FEATURE
                ),
                why=f"arbitrary values of {', '.join(t.name for t in mine)}, for rules over them",
            )
        )


def _check_shim_dependency(
    package: CratePackage, relative: Path, shim: HarnessShim, plan: _PlanBuilder
) -> None:
    """Refuse a package whose manifest does not name the crate ``shim``'s ``use`` lines name.

    A crate can only name its own dependencies, so a framework the package reaches only through
    another crate leaves the shim unable to compile. The manifest is read rather than the graph:
    the graph does not say under which name the package declares the crate. A declaration for some
    targets only counts: the harness is built for the one the program is.
    """
    if plan.read(relative / "Cargo.toml").declares(shim.requires):
        return
    plan.add_blocked(
        Blocked(
            path=relative / "Cargo.toml",
            problem=(
                f"{package.name} does not declare {shim.requires} as a dependency of its own, and "
                f"{shim.describe()} names it"
            ),
            resolution=f"add {shim.requires} to {package.name}'s [dependencies], unrenamed",
        )
    )


def _plan_forks(
    workspace: Workspace, package: CratePackage, reference: ChainReference, plan: _PlanBuilder
) -> None:
    """Add ``[patch.crates-io]`` entries for the chain's verification forks.

    The table is workspace-level, so it goes on the workspace manifest with the rest of the plan.
    What each fork fixes is on the fork (:mod:`composer.spec.cvlr.forks`). A version the fork
    does not cover becomes a
    :class:`Blocked` on that manifest. The run stops instead of building a project that later
    fails with a pointer-analysis error.

    Crates the manifest already redirects are left alone. :func:`forks.already_patched` reads the
    patch table. The resolved graph is checked too, because a redirect shows up there as a git
    source.
    """
    path = Path("Cargo.toml")
    match forks.plan_overrides(
        workspace,
        package,
        reference.forks,
        already_redirected=forks.already_patched(plan.read(path)),
    ):
        case forks.ForkRefused(blocked):
            for b in blocked:
                plan.add_blocked(Blocked(path=path, problem=b.problem, resolution=b.resolution))
        case forks.ForkPlan() as overrides:
            for override, table in forks.patch_tables(overrides):
                plan.add_manifest_edit(
                    path,
                    table,
                    f"verify {override.crate} {override.version} against {override.branch} of "
                    f"the fork",
                )
            for note in overrides.notes():
                plan.add_satisfied(note)


def _plan_unpublished(workspace: Workspace, reference: ChainReference, plan: _PlanBuilder) -> None:
    """Add ``[patch.crates-io]`` entries for releases cargo reads from a commit
    (:class:`~composer.spec.cvlr.reference.GitCommit`).

    The patches are the crates :meth:`~composer.spec.cvlr.reference.ChainReference.scaffold_crates`
    gives the project. A patch for a crate nothing depends on makes cargo warn on every build.

    A crate the project's patch table already names is checked against the resolved graph. Cargo
    refuses a second entry for one crate. The pinned commit is recorded as satisfied. So is a crate
    the graph does not resolve yet, because the graph can be older than the table. Any other source
    blocks: replacing the project's entry would verify a release this build does not pin.
    """
    path = Path("Cargo.toml")
    patched = forks.already_patched(plan.read(path))
    preamble: tuple[TableItem, ...] = (
        Comment("Unreleased CVLR crates, read from the commit each release was cut from until"),
        Comment("crates.io has it."),
    )
    for patch in commit_patches(reference.scaffold_crates()):
        commit = patch.commit
        if patch.name not in patched:
            plan.add_manifest_edit(
                path,
                AddTable(("patch", "crates-io", patch.name), (*preamble, *commit.patch_body())),
                f"read {patch.name} {patch.version} from {commit.repo} at {commit.rev} "
                f"until it is on crates.io",
            )
            preamble = ()
            continue
        sources = [c.source for c in workspace.resolved(patch.name)]
        if not sources:
            plan.add_satisfied(
                f"{patch.name} is already redirected in this workspace's [patch.crates-io] table"
            )
        elif all(
            isinstance(s, GitSource) and s.is_from(commit.repo) and s.commit == commit.rev
            for s in sources
        ):
            plan.add_satisfied(
                f"{patch.name} {patch.version} is already read from {commit.repo} at "
                f"{commit.rev}"
            )
        else:
            elsewhere = ", ".join(
                s.spelling if s is not None else "a path in this workspace" for s in sources
            )
            plan.add_blocked(
                Blocked(
                    path=path,
                    problem=(
                        f"this project's [patch.crates-io] table reads {patch.name} from "
                        f"{elsewhere}, and this build pins {patch.name} {patch.version} at "
                        f"{commit.repo} {commit.rev}"
                    ),
                    resolution=f"remove the [patch.crates-io] entry for {patch.name}",
                )
            )


def _plan_gitignore(workspace: Workspace, plan: _PlanBuilder) -> None:
    path = workspace.root / ".gitignore"
    existing = path.read_text() if path.is_file() else None
    ignored = {line.strip() for line in (existing or "").splitlines()}
    absent = [line for line in GITIGNORE_LINES if line not in ignored]
    if not absent:
        plan.add_satisfied("prover build output is already gitignored")
        return
    plan.add_change(
        AppendSection(
            path=Path(".gitignore"),
            contents=("" if existing is None else "\n")
            + "# Certora Prover build output\n"
            + "".join(f"{line}\n" for line in absent),
            why=f"ignore {', '.join(absent)}",
        )
    )


def plan_scaffold(
    workspace: Workspace,
    package: CratePackage,
    reference: ChainReference,
    chain: ChainScaffold = SOLANA_SCAFFOLD,
) -> ScaffoldPlan:
    """What scaffolding ``package`` would change, without changing anything.

    Every path is relative to ``workspace.root``, which is also what :func:`apply` writes under.
    """
    relative = _project_relative(package.root, workspace.root)
    plan = _PlanBuilder(workspace.root)
    inherit = plan.read(Path("Cargo.toml")).workspace is not None
    dialect = dialect_for(workspace, package, reference)

    _plan_workspace_manifest(reference, chain, plan)
    # Before anything appends to the same files: a SourceEdit applies only over the text it was
    # planned from.
    token_model = chain.token_model and _plan_token_model(package, relative, plan)
    _plan_harness(package, relative, dialect, reference, chain, plan, token_model=token_model)
    _plan_sources(package, relative, reference.shim, plan)
    if chain.nondet_helpers:
        _plan_nondet_impls(package, relative, reference, plan)
    _plan_gitignore(workspace, plan)
    _plan_feature_forwarding(workspace, package, reference, chain, plan)
    _plan_forks(workspace, package, reference, plan)
    _plan_unpublished(workspace, reference, plan)
    _plan_package_manifest(workspace, package, relative, reference, chain, plan, inherit=inherit)
    # Unconditional, both of them: the scaffold always writes the reference-set pin now, so the
    # reference set's platform generation always describes what will be built.
    _check_pins(workspace, package, reference, plan)
    _check_platform(workspace, package, reference, plan)
    return plan.build(package.name, dialect)


# ---------------------------------------------------------------------------------------------
# applying


def declare_unit_features(
    manifest: Path, features: Sequence[CargoFeature]
) -> tuple[CargoFeature, ...]:
    """Declare one empty cargo feature per name, and return the ones this call added.

    ``--features certora,certora_unit_x`` fails with "Package does not contain this feature"
    unless ``certora_unit_x`` is declared. The features are empty. A feature that enabled a
    dependency feature would change that dependency's resolved feature set and rebuild it per
    unit. Empty means only this crate's own code varies with the feature.

    A feature that is already declared is left as it is.
    """
    edited = ManifestEditor.read(manifest)
    wanted = [f for f in dict.fromkeys(features) if f not in edited.manifest.features]
    if not wanted:
        return ()
    edited.apply(AddEntries(("features",), tuple((f, []) for f in wanted)), note=_ADDED)
    manifest.write_text(edited.text())
    return tuple(wanted)


def withdraw_unit_features(manifest: str, features: Sequence[CargoFeature]) -> str:
    """``manifest`` without the declarations of ``features``: the inverse of
    :func:`declare_unit_features`, for a tree that carries fewer units than the run declared."""
    edited = ManifestEditor(manifest)
    edited.remove(("features",), features)
    return edited.text()


def apply(plan: ScaffoldPlan, root: Path) -> tuple[Path, ...]:
    """Carry out ``plan`` under ``root``, returning the paths it touched, in order.

    Refuses a plan that still has a :class:`Blocked` entry. A partial scaffold leaves the next
    build with two possible causes. For the same reason every file's new text is worked out, and
    every :class:`ScaffoldStale` raised, before the first one is written.
    """
    if plan.blocked:
        raise ScaffoldBlocked(plan.blocked)

    texts: dict[Path, str] = {}

    def current(target: Path) -> str | None:
        if target in texts:
            return texts[target]
        return target.read_text() if target.is_file() else None

    for change in plan.changes:
        target = root / change.path
        # Every path in a plan comes from constants and from cargo metadata. A path outside the
        # project root is a planner bug. Do not write it.
        if not target.resolve().is_relative_to(root.resolve()):
            raise ScaffoldOutsideProject(f"{target} escapes {root}")
        match change:
            case Write(contents=contents):
                texts[target] = contents
            case AppendSection(contents=contents):
                texts[target] = (current(target) or "") + contents
            case SourceEdit(before=before, after=after):
                if current(target) != before:
                    raise ScaffoldStale(f"{change.path} changed after the scaffold was planned")
                texts[target] = after
            case EditManifest(additions=additions):
                existing = current(target)
                if existing is None:
                    raise ScaffoldStale(f"{change.path} was removed after the scaffold was planned")
                edited = ManifestEditor(existing, origin=str(change.path))
                for addition in additions:
                    try:
                        edited.apply(addition.edit, note=_ADDED)
                    except ManifestConflict as exc:
                        raise ScaffoldStale(
                            f"{change.path} changed after the scaffold was planned: {exc}"
                        ) from exc
                texts[target] = edited.text()

    for target, text in texts.items():
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text)
    return tuple(change.path for change in plan.changes)
