"""Where an unconfined cargo command about an untrusted project runs.

``cargo metadata`` and ``cargo fetch`` run no build script and no proc-macro, but cargo reads
``.cargo/config.toml`` from the directory it runs in and every directory above it, and that file can
name programs cargo starts itself: ``build.rustc``, ``build.rustc-wrapper``, a registry's
``credential-provider``, or an ``[alias]`` that shadows an installed subcommand. rustup reads
``rust-toolchain.toml`` from the same directories, and it can name a toolchain kept in the project.

So the command runs in an empty directory and names the project with ``--manifest-path``. The
settings that decide where crates come from are carried there, because the confined build reads them
in the project and has to find what the fetch downloaded.
"""

import logging
import tempfile
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import tomlkit
from tomlkit.exceptions import TOMLKitError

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
    return {name: keep(_table(table)) for name, table in _table(tables).items()}


def _absolute(table: Mapping[str, Any], keys: frozenset[str], base: Path) -> dict[str, Any]:
    return {
        key: str(base / value) if key in keys and isinstance(value, str) else value
        for key, value in table.items()
    }


def _carried(config: Mapping[str, Any], base: Path) -> dict[str, Any]:
    """The settings of one config file that name no program to run. ``base`` holds its ``.cargo``."""
    build = {k: v for k, v in _table(config.get("build")).items() if k == "target-dir"}
    net = {k: v for k, v in _table(config.get("net")).items() if k == "git-fetch-with-cli"}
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
            lambda crates: _each(crates, lambda t: _absolute(t, frozenset({"path"}), base)),
        ),
        "resolver": dict(_table(config.get("resolver"))),
        "build": _absolute(build, frozenset({"target-dir"}), base),
        "net": net,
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


def carried_config(project: Path) -> dict[str, Any]:
    """What the cargo config files that apply in ``project`` say about where crates come from."""
    config: dict[str, Any] = {}
    project = project.resolve()
    for base in (project, *project.parents):
        # Cargo reads ``config`` when both are there.
        path = next(
            (p for name in ("config", "config.toml") if (p := base / ".cargo" / name).is_file()),
            None,
        )
        if path is None:
            continue
        try:
            parsed = tomlkit.parse(path.read_text()).unwrap()
        except (OSError, UnicodeDecodeError, TOMLKitError) as exc:
            _log.warning("cargo config %s was not read: %s", path, exc)
            continue
        config = _merged(config, _carried(parsed, base))
    return config


@contextmanager
def cargo_setup_dir(project: Path | None = None) -> Iterator[Path]:
    """An empty directory to run an unconfined cargo command in, deleted afterwards.

    ``project`` is the directory whose crate sources apply. ``None`` for a command that is about no
    project.
    """
    with tempfile.TemporaryDirectory(prefix="cargo-setup-") as made:
        directory = Path(made)
        if project is not None and (config := carried_config(project)):
            (directory / ".cargo").mkdir()
            (directory / ".cargo" / "config.toml").write_text(tomlkit.dumps(config))
        yield directory


def manifest_of(directory: Path) -> Path:
    """The manifest cargo would find from ``directory``: its own, or the nearest one above it."""
    found = (d / "Cargo.toml" for d in (directory, *directory.parents))
    return next((m for m in found if m.is_file()), directory / "Cargo.toml")
