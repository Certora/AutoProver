"""Unified-diff core shared between the migration oracle and change summaries.

The diff is always computed the same way: an ``old`` resolver that answers "what
was at this path in the baseline view" plus the ``new`` overlay whose keys are the
edited files. Iterating the overlay is sufficient because VFS overlays only
accumulate — there is no delete-file tool — so a path missing from ``old`` is an
addition, never a deletion.
"""

import difflib
import io
import pathlib
from typing import Callable

from graphcore.tools.vfs import VFSState, VFSAccessor


#: What ``diff`` and ``git`` print after a line that ends its file without a newline. ``difflib``
#: prints nothing, which leaves that line run into the next and ``git apply`` rejects the patch.
_NO_NEWLINE = "\\ No newline at end of file\n"


def _lines(text: str) -> list[str]:
    """``text`` split where a patch splits it, at ``\\n`` alone. ``str.splitlines`` also splits at a
    form feed and at ``U+2028``."""
    return list(io.StringIO(text))


def file_diff(path: str, old: str | None, new: str) -> str:
    """Unified diff for a single file. ``old`` is ``None`` when the path isn't in
    the baseline view (an addition); identical content yields the empty string."""
    if old == new:
        return ""
    if old is None and not new:
        # It has no lines to put in a hunk, so this is the header ``git diff`` prints for it. The
        # blank line ends the header: without it ``git apply`` reads the next file's into this one.
        return f"diff --git a/{path} b/{path}\nnew file mode 100644\n\n"
    from_label = f"a/{path}" if old is not None else "/dev/null"
    return "".join(
        line if line.endswith("\n") else f"{line}\n{_NO_NEWLINE}"
        for line in difflib.unified_diff(
            _lines(old or ""), _lines(new), fromfile=from_label, tofile=f"b/{path}"
        )
    )


def compute_diff(old: Callable[[str], str | None], new: dict[str, str]) -> str:
    """Diff the ``old`` resolver against every path in the ``new`` overlay,
    concatenating the per-file unified diffs and dropping the unchanged files."""
    chunks = (file_diff(path, old(path), content) for path, content in new.items())
    return "".join(c for c in chunks if c)


def fs_resolver(root: pathlib.Path) -> Callable[[str], str | None]:
    """``old``-side resolver for the on-disk baseline under ``root`` (the V0
    view): missing or non-UTF-8 files resolve to ``None`` (an addition)."""

    def resolve(path: str) -> str | None:
        try:
            return (root / path).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            return None

    return resolve


def changed_paths(old: Callable[[str], str | None], new: dict[str, str]) -> list[str]:
    """The overlay paths whose content differs from the ``old`` view, sorted."""
    return sorted(path for path, content in new.items() if old(path) != content)


def diff_against_baseline(vfs: dict[str, str], root: pathlib.Path) -> str:
    """Cumulative unified diff from the on-disk baseline under ``root`` to the
    ``vfs`` overlay."""
    return compute_diff(fs_resolver(root), vfs)


def _decode(raw: bytes | None) -> str | None:
    if raw is None:
        return None
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return None


def summarize_changes(
    state: VFSState,
    accessor: VFSAccessor[VFSState],
    original: dict[str, str],
) -> str:
    """Summarize the edits in ``state`` relative to ``original`` as a unified diff.

    ``original`` is a baseline VFS overlay; the ``accessor`` resolves any path it
    doesn't carry through to the base fs_layer, so the comparison is against the
    original *view* (overlay over base), not just the overlay. Only the files
    edited in ``state`` (its overlay keys) are diffed."""
    baseline: VFSState = {"vfs": original}

    def old(path: str) -> str | None:
        return _decode(accessor.get(baseline, path))

    return compute_diff(old, state["vfs"])


def edited_paths(
    state: VFSState,
    accessor: VFSAccessor[VFSState],
    original: dict[str, str],
) -> list[str]:
    """The paths of ``state``'s overlay whose content differs from the ``original`` view, sorted —
    the files :func:`summarize_changes` would show a hunk for."""
    baseline: VFSState = {"vfs": original}
    return changed_paths(lambda path: _decode(accessor.get(baseline, path)), state["vfs"])
