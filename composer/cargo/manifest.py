"""Reading and editing a ``Cargo.toml``.

Only the tables the CVLR scaffold consults are declared. Everything else in a manifest is
accepted and ignored, so a manifest cargo takes is not refused here for a table this module
never reads.

Parsing is ``tomlkit``'s for reading and editing alike, so what is validated is what is edited.
:class:`ManifestEditor` keeps everything it does not change as it was, comments included.
"""

from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

import tomlkit
from pydantic import BaseModel, ConfigDict, ValidationError, model_validator
from tomlkit.container import OutOfOrderTableProxy
from tomlkit.exceptions import TOMLKitError
from tomlkit.items import Array, InlineTable, Item, Table

from composer.cargo.features import CargoFeature


class MalformedManifest(RuntimeError):
    """A ``Cargo.toml`` could not be read, parsed, or does not have cargo's shape."""


class _ManifestModel(BaseModel):
    model_config = ConfigDict(frozen=True, extra="ignore")


class Dependency(_ManifestModel):
    """One dependency entry, from ``[dependencies]``, ``[workspace.dependencies]``, or a patch
    table.

    The fields are not exclusive: cargo allows ``version`` beside ``path`` or ``git``, where the
    version is what a publish of the dependent uses.
    """

    #: The crate's name, when the entry's key is another name for it.
    package: str | None = None
    version: str | None = None
    git: str | None = None
    path: str | None = None
    #: ``workspace = true``: the entry inherits the root's ``[workspace.dependencies]`` one.
    workspace: bool = False
    optional: bool = False
    #: The features this entry turns on. With ``workspace = true``, the root's entry may turn on
    #: more.
    features: tuple[str, ...] = ()

    @model_validator(mode="before")
    @classmethod
    def _bare_requirement(cls, data: object) -> object:
        """``foo = "1.0"`` is cargo's shorthand for ``foo = { version = "1.0" }``."""
        return {"version": data} if isinstance(data, str) else data


class CertoraMetadata(_ManifestModel):
    """``[package.metadata.certora]``, the prover's build settings. Its keys are not read here."""


class PackageMetadata(_ManifestModel):
    """``[package.metadata]``. Free-form: cargo passes it to tools without reading it, so only the
    tool tables something here consults are declared."""

    certora: CertoraMetadata | None = None


class PackageTable(_ManifestModel):
    metadata: PackageMetadata = PackageMetadata()


class WorkspaceTable(_ManifestModel):
    dependencies: dict[str, Dependency] = {}


class TargetTable(_ManifestModel):
    """``[target.'<platform>']``: what cargo adds on a matching target only."""

    dependencies: dict[str, Dependency] = {}


class Manifest(_ManifestModel):
    #: ``None`` for a virtual workspace manifest.
    package: PackageTable | None = None
    #: ``None`` when the manifest has no ``[workspace]``. An empty ``[workspace]`` still makes
    #: the manifest a workspace root.
    workspace: WorkspaceTable | None = None
    dependencies: dict[str, Dependency] = {}
    #: Keyed by the platform as written: a target triple or a ``cfg(...)`` expression.
    target: dict[str, TargetTable] = {}
    features: dict[CargoFeature, list[str]] = {}
    #: Keyed by the source being patched (``crates-io``, or a registry or git URL), then by crate.
    patch: dict[str, dict[str, Dependency]] = {}

    def declares(self, crate: str) -> bool:
        """Whether ``crate`` is a normal dependency under its own name, on any target."""
        return any(name == crate for name, _ in self.every_dependency())

    def every_dependency(self) -> Iterator[tuple[str, Dependency]]:
        """Each normal dependency with the name it goes by, those for some targets only
        included."""
        yield from self.dependencies.items()
        for table in self.target.values():
            yield from table.dependencies.items()

    @property
    def workspace_dependencies(self) -> dict[str, Dependency]:
        return self.workspace.dependencies if self.workspace is not None else {}

    @property
    def certora_metadata(self) -> CertoraMetadata | None:
        return self.package.metadata.certora if self.package is not None else None


_UNPARSEABLE = (TOMLKitError, ValidationError)


def _parsed(text: str) -> tuple[tomlkit.TOMLDocument, Manifest]:
    document = tomlkit.parse(text)
    return document, Manifest.model_validate(document.unwrap())


def parse_manifest(text: str) -> Manifest:
    return ManifestEditor(text).manifest


def read_manifest(path: Path) -> Manifest:
    return ManifestEditor.read(path).manifest


#: A table's name, one key per level: ``("package", "metadata", "certora")``.
type TablePath = tuple[str, ...]

#: ``Table``, ``InlineTable``, or an ``OutOfOrderTableProxy``. A table whose sub-tables are declared
#: apart from it, as ``[package]`` is when ``[package.metadata.solana]`` follows ``[lints]``, reads
#: back as the proxy. An edit through the proxy lands in the fragment that holds the key.
_Table = Table | InlineTable | OutOfOrderTableProxy

#: A value :class:`ManifestEditor` writes. A mapping is written as an inline table.
type TomlValue = str | bool | Sequence[str] | Mapping[str, str | bool | Sequence[str]]


@dataclass(frozen=True)
class Comment:
    """A comment line inside a table :class:`AddTable` creates."""

    text: str


type TableItem = tuple[str, TomlValue] | Comment


@dataclass(frozen=True)
class AddEntries:
    """Keys added to ``table``, which is created when the manifest has none."""

    table: TablePath
    entries: tuple[tuple[str, TomlValue], ...]

    def describe(self) -> str:
        return f"[{'.'.join(self.table)}] {', '.join(key for key, _ in self.entries)}"


@dataclass(frozen=True)
class AddTable:
    """A table the manifest does not have yet, created with ``body`` in order. The tables above
    it are created as needed, without headers of their own."""

    table: TablePath
    body: tuple[TableItem, ...]

    def describe(self) -> str:
        return f"[{'.'.join(self.table)}]"


@dataclass(frozen=True)
class ExtendArray:
    """Strings appended to the array at ``key`` in ``table``, each one the array lacks."""

    table: TablePath
    key: str
    values: tuple[str, ...]

    def describe(self) -> str:
        return f"[{'.'.join(self.table)}] {self.key} += {', '.join(self.values)}"


type ManifestAddition = AddEntries | AddTable | ExtendArray


class ManifestConflict(ValueError):
    """An addition collides with what the manifest already has."""


class ManifestEditor:
    """One ``Cargo.toml``, parsed once, to read and to edit.

    Edits add, or take out what an earlier edit added. A new table is built whole before it is placed, which is what keeps its keys
    together and its spacing like the tables around it.
    """

    def __init__(self, text: str, *, origin: str = "Cargo.toml") -> None:
        """``origin`` names the file in a :class:`MalformedManifest`."""
        try:
            self._document, self.manifest = _parsed(text)
        except _UNPARSEABLE as exc:
            raise MalformedManifest(f"{origin}: {exc}") from exc
        self._original = text

    @classmethod
    def read(cls, path: Path) -> "ManifestEditor":
        try:
            text = path.read_text()
        except OSError as exc:
            raise MalformedManifest(f"{path}: {exc}") from exc
        return cls(text, origin=str(path))

    def apply(self, addition: ManifestAddition, *, note: str) -> None:
        """Make ``addition``. ``note`` is a comment on each added line, once on a new table's
        header, or on an extended array unless it already carries one. Raises
        :class:`ManifestConflict` when a key or table it adds is already there, or when the array
        it extends is not."""
        match addition:
            case AddEntries(table=table, entries=entries):
                existing = self._find(table)
                if existing is None:
                    self._add_table(table, entries, note=note)
                else:
                    for key, value in entries:
                        _insert(existing, table, key, value, note=note)
            case AddTable(table=table, body=body):
                self._add_table(table, body, note=note)
            case ExtendArray(table=table, key=key, values=values):
                self._extend(table, key, values, note=note)

    def noted(self, table: TablePath, *, note: str) -> tuple[str, ...]:
        """The keys of ``table`` whose line an earlier :meth:`apply` left ``note`` on."""
        existing = self._find(table)
        if existing is None:
            return ()
        return tuple(
            key for key in existing if existing[key].trivia.comment.lstrip("# ") == note
        )

    def remove(self, table: TablePath, keys: Sequence[str]) -> None:
        """Take ``keys`` out of ``table``, which has them."""
        existing = self._find(table)
        for key in keys:
            if existing is None or key not in existing:
                raise ManifestConflict(f"[{'.'.join(table)}] has no {key}")
            del existing[key]

    def text(self) -> str:
        """The manifest with the edits, ending in as many newlines as it did."""
        edited = tomlkit.dumps(self._document)
        ending = len(self._original) - len(self._original.rstrip("\n"))
        return edited.rstrip("\n") + "\n" * ending

    def _extend(self, table: TablePath, key: str, values: Sequence[str], *, note: str) -> None:
        existing = self._find(table)
        array = None if existing is None else existing.get(key)
        if not isinstance(array, Array):
            raise ManifestConflict(f"[{'.'.join(table)}] has no array {key}")
        added = [v for v in dict.fromkeys(values) if v not in array]
        for value in added:
            array.append(value)
        if added and not array.trivia.comment:
            array.comment(note)

    def _add_table(self, table: TablePath, body: Sequence[TableItem], *, note: str) -> None:
        if self._find(table) is not None:
            raise ManifestConflict(f"[{'.'.join(table)}] already exists")
        parent: tomlkit.TOMLDocument | Table | OutOfOrderTableProxy = self._document
        for name in table[:-1]:
            if name not in parent:
                parent[name] = tomlkit.table(is_super_table=True)
            found = parent[name]
            if not isinstance(found, Table | OutOfOrderTableProxy):
                raise ManifestConflict(f"{name} in [{'.'.join(table)}] is not a table")
            parent = found
        created = tomlkit.table()
        created.comment(note)
        for item in body:
            match item:
                case Comment(text=text):
                    created.add(tomlkit.comment(text))
                case (key, value):
                    created.add(key, _item(value))
        created.add(tomlkit.nl())
        parent[table[-1]] = created

    def _find(self, table: TablePath) -> _Table | None:
        container: object = self._document
        for name in table:
            if not isinstance(container, tomlkit.TOMLDocument | _Table):
                return None
            if name not in container:
                return None
            container = container[name]
        return container if isinstance(container, _Table) else None


def _insert(container: _Table, table: TablePath, key: str, value: TomlValue, *, note: str) -> None:
    if key in container:
        raise ManifestConflict(f"[{'.'.join(table)}] already has {key}")
    container[key] = _item(value)
    container[key].comment(note)


def _item(value: TomlValue) -> Item:
    if isinstance(value, Mapping):
        inline = tomlkit.inline_table()
        inline.update(value)
        return inline
    return tomlkit.item(value)
