"""Where an unconfined cargo command about an untrusted project runs.

``cargo metadata`` and ``cargo fetch`` run no build script and no proc-macro, but cargo reads
``.cargo/config.toml`` from the directory it runs in and every directory above it, and that file can
name programs cargo starts itself: ``build.rustc``, ``build.rustc-wrapper``, a registry's
``credential-provider``, or an ``[alias]`` that shadows an installed subcommand. rustup reads
``rust-toolchain.toml`` from the same directories, and it can name a toolchain kept in the project.

So the command runs in an empty directory and names the project with ``--manifest-path``. That
directory is not in the shared ``/tmp``, where another user could put a config file above it. The
settings that decide where crates come from are carried there, because the confined build reads them
in the project and has to find what the fetch downloaded.

Cargo also reads ``$CARGO_HOME``, wherever it runs. :func:`~composer.sandbox.recipes.sandbox_cargo_home`
keeps projects and builds out of that one.
"""

import logging
import os
import tempfile
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import tomlkit
from tomlkit.exceptions import TOMLKitError

from composer.sandbox.recipes import cargo_setup_root, user_cargo_home

_log = logging.getLogger(__name__)

#: The keys carried of each ``[source.<name>]``. Cargo reads a path relative to the directory that
#: holds ``.cargo``.
_SOURCE_KEYS = frozenset(
    {"replace-with", "registry", "git", "branch", "tag", "rev", "directory", "local-registry"}
)
_SOURCE_PATHS = frozenset({"directory", "local-registry"})

#: The keys carried of each ``[registries.<name>]``. ``credential-provider`` names a program.
_REGISTRY_KEYS = frozenset({"index", "protocol", "token"})


def _table(value: object) -> Mapping[str, Any]:
    """``value`` if it is a table. Cargo reports a setting of the wrong type itself, when the
    confined build reads the project's own file."""
    return value if isinstance(value, Mapping) else {}


def _each(tables: object, keep: Callable[[Mapping[str, Any]], dict[str, Any]]) -> dict[str, Any]:
    """``keep`` of each table, without the ones it leaves empty: cargo rejects an empty source."""
    return {
        name: kept for name, table in _table(tables).items() if (kept := keep(_table(table)))
    }


def _absolute(table: Mapping[str, Any], keys: frozenset[str], base: Path) -> dict[str, Any]:
    return {
        key: str(base / value) if key in keys and isinstance(value, str) else value
        for key, value in table.items()
    }


def _patched(crates: Mapping[str, Any], base: Path) -> dict[str, Any]:
    """A patch is a table, or a version on its own."""
    return {
        name: _absolute(spec, frozenset({"path"}), base) if isinstance(spec, Mapping) else spec
        for name, spec in crates.items()
        if isinstance(spec, Mapping | str)
    }


def _carried(config: Mapping[str, Any], base: Path) -> dict[str, Any]:
    """The settings of one config file that name no program to run. ``base`` holds its ``.cargo``."""
    build = {k: v for k, v in _table(config.get("build")).items() if k == "target-dir"}
    carried = {
        "source": _each(
            config.get("source"),
            lambda t: _absolute(
                {k: v for k, v in t.items() if k in _SOURCE_KEYS}, _SOURCE_PATHS, base
            ),
        ),
        "registries": _each(
            config.get("registries"),
            lambda t: {k: v for k, v in t.items() if k in _REGISTRY_KEYS},
        ),
        "patch": _each(
            config.get("patch"),
            lambda crates: _patched(crates, base),
        ),
        "resolver": dict(_table(config.get("resolver"))),
        "build": _absolute(build, frozenset({"target-dir"}), base),
    }
    return {name: table for name, table in carried.items() if table}


def _merged(near: Mapping[str, Any], far: Mapping[str, Any]) -> dict[str, Any]:
    """Cargo's own precedence: the file nearest the project wins, key by key."""
    merged = dict(far)
    for key, value in near.items():
        below = merged.get(key)
        merged[key] = (
            _merged(value, below)
            if isinstance(value, Mapping) and isinstance(below, Mapping)
            else value
        )
    return merged


def _included(include: object) -> Iterator[str]:
    """The paths of an ``include``: a path, or a list of paths and of tables that hold one."""
    for entry in include if isinstance(include, list) else [include]:
        path = entry.get("path") if isinstance(entry, Mapping) else entry
        if isinstance(path, str):
            yield path


def _read(path: Path, including: Iterable[Path] = ()) -> dict[str, Any]:
    """The settings carried of the config file at ``path`` and of the files it includes.

    The file's own settings win over an included file's, and a later include over an earlier one.
    ``including`` is the chain of files that led here.
    """
    try:
        parsed = tomlkit.parse(path.read_text()).unwrap()
    except (OSError, UnicodeDecodeError, TOMLKitError) as exc:
        _log.warning("cargo config %s was not read: %s", path, exc)
        return {}
    config = _carried(parsed, path.parent.parent)
    chain = (*including, path)
    below: dict[str, Any] = {}
    for name in _included(parsed.get("include")):
        included = (path.parent / name).resolve()
        if included not in chain and included.is_file():
            below = _merged(_read(included, chain), below)
    return _merged(config, below)


def carried_config(project: Path) -> dict[str, Any]:
    """What the cargo config files that apply in ``project`` say about where crates come from.

    Without the user's own cargo home, which a project under ``$HOME`` has above it. Cargo reads
    that one as ``$CARGO_HOME``, whole.
    """
    config: dict[str, Any] = {}
    project = project.resolve()
    users_own = user_cargo_home().resolve()
    for base in (project, *project.parents):
        if (base / ".cargo").resolve() == users_own:
            continue
        # Cargo reads ``config`` when both are there.
        path = next(
            (p for name in ("config", "config.toml") if (p := base / ".cargo" / name).is_file()),
            None,
        )
        if path is not None:
            config = _merged(config, _read(path))
    return config


@contextmanager
def cargo_setup_dir(project: Path | None = None) -> Iterator[Path]:
    """An empty directory to run an unconfined cargo command in, deleted afterwards.

    It is in :func:`~composer.sandbox.recipes.cargo_setup_root`, which no build can read or write:
    the settings carried here can hold a registry token.

    ``project`` is the directory whose crate sources apply. ``None`` for a command that is about no
    project.
    """
    parent = cargo_setup_root()
    parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=parent) as made:
        directory = Path(made)
        if project is not None and (config := carried_config(project)):
            (directory / ".cargo").mkdir()
            (directory / ".cargo" / "config.toml").write_text(tomlkit.dumps(config))
        yield directory


def manifest_of(directory: Path) -> Path:
    """The manifest cargo would find from ``directory``: its own, or the nearest one above it."""
    found = (d / "Cargo.toml" for d in (directory, *directory.parents))
    return next((m for m in found if m.is_file()), directory / "Cargo.toml")


class MisplacedLockfile(RuntimeError):
    """A project's ``Cargo.lock`` is a link to something that is not a lockfile."""

    def __init__(self, lockfile: Path):
        super().__init__(
            f"{lockfile} is a link that does not lead to a Cargo.lock. Cargo would write the "
            "lockfile where it points."
        )


def refuse_misplaced_lockfile(manifest: Path) -> None:
    """Raise :class:`MisplacedLockfile` when cargo would write the lockfile of ``manifest``'s
    workspace through a link to a new file, or to one of another name.

    The workspace is the package's own directory, one above it, or the one its manifest names.
    """
    roots = [manifest.parent, *manifest.parent.parents]
    try:
        package = _table(tomlkit.parse(manifest.read_text()).unwrap().get("package"))
    except (OSError, UnicodeDecodeError, TOMLKitError):
        package = {}
    if isinstance(named := package.get("workspace"), str):
        roots.append(manifest.parent / named)
    for root in roots:
        lockfile = root / "Cargo.lock"
        if not lockfile.is_symlink():
            continue
        target = Path(os.path.realpath(lockfile))
        if target.name != "Cargo.lock" or not target.is_file():
            raise MisplacedLockfile(lockfile)
