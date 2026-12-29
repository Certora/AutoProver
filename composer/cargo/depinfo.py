"""Source files a cargo build compiled, from rustc's dep-info.

Same role as the EVM backend's ``EditsNotCompiled``: an edit in a file the
build never reads changes nothing, and the run then claims a verdict about code
it did not verify. On Solana that usually means an attribute in a file the
``certora`` feature gates out.

rustc writes a Makefile-style ``.d`` beside each crate's metadata. Where that is
depends on the cargo version (``target/<profile>/deps/``, or under
``build/<pkg>/<hash>/out/`` in newer layouts) and on the target directory, and
several feature variants of one crate leave their own ``.d`` in one
``target/``. So the dep-info is not searched for: :func:`dep_info_beside` takes
it from the metadata file cargo reported producing for this very build, which
it reports even when the build was fresh.
"""

import logging
import re
from collections.abc import Iterable
from pathlib import Path

_log = logging.getLogger(__name__)

#: rustc escapes a space in a path as ``\ ``; every other byte is literal.
_UNESCAPED_SPACE = re.compile(r"(?<!\\)\s+")


def _targets(text: str) -> list[list[str]]:
    """Dependency lists in one ``.d``, one per rule.

    A dep-info file has a rule per emitted artifact, then an empty rule per
    source. Empty right-hand sides are dropped, which removes those trailing
    stanzas.
    """
    lists: list[list[str]] = []
    for line in text.splitlines():
        _, sep, rhs = line.partition(": ")
        if not sep or not rhs.strip():
            continue
        lists.append([p.replace("\\ ", " ") for p in _UNESCAPED_SPACE.split(rhs.strip()) if p])
    return lists


def _resolve(raw: str, roots: tuple[Path, ...]) -> Path | None:
    """A dep-info path as an absolute path, or ``None`` if it does not exist here.

    Paths are relative to the directory cargo invoked rustc from: the workspace
    root for a workspace, the package root for a single crate. Those are often
    the same directory, so both are tried.
    """
    candidate = Path(raw)
    if candidate.is_absolute():
        return candidate.resolve() if candidate.exists() else None
    for root in roots:
        resolved = (root / candidate).resolve()
        if resolved.exists():
            return resolved
    return None


#: What a ``cargo check`` leaves for a library: its metadata, or a proc-macro's loadable object.
_LIBRARY_SUFFIXES = frozenset({".rmeta", ".so", ".dylib"})


def dep_info_beside(outputs: Iterable[Path], crate_name: str) -> Path | None:
    """The dep-info of the library ``crate_name``, from the files a build produced.

    rustc writes ``lib<crate>-<hash>.rmeta`` and ``<crate>-<hash>.d`` side by side. A crate name
    has no ``-``, so the prefix cannot match another crate's.
    """
    prefix = f"lib{crate_name}-"
    for output in outputs:
        if output.name.startswith(prefix) and output.suffix in _LIBRARY_SUFFIXES:
            return output.with_name(output.name.removeprefix("lib")).with_suffix(".d")
    return None


def compiled_sources(dep_info: Path, roots: tuple[Path, ...]) -> frozenset[Path] | None:
    """Absolute paths of every source the build that wrote ``dep_info`` read.

    ``roots`` are the directories a relative path in it may be spelled against. ``None`` means the
    file could not be read.
    """
    try:
        text = dep_info.read_text()
    except OSError:
        _log.info("cargo: cannot read dep-info %s", dep_info)
        return None
    return frozenset(
        p
        for sources in _targets(text)
        for raw in sources
        if (p := _resolve(raw, roots)) is not None
    )
