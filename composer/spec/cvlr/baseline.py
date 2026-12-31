"""The project's sources without what AutoProver writes into them.

A run writes its scaffold and harness modules into the project, so the project on disk is not what
a unit's patch (:mod:`composer.spec.cvlr.deliverable`) has to apply to. The baseline is a copy taken
before the first write. A later run brings it up to date with the user's own changes, which it tells
from AutoProver's by the record each run leaves of what it wrote.
"""

import logging
import subprocess
import tempfile
from collections.abc import Collection
from pathlib import Path

from pydantic import BaseModel

from composer.spec.cvlr.tree import not_project_source
from composer.spec.gen_types import CVLR_INTERNAL_DIR

_log = logging.getLogger(__name__)

BASELINE_FILE = CVLR_INTERNAL_DIR / "baseline.json"

#: Cargo rewrites the lockfile on the consumer's first build. A patch that carried the run's copy
#: would fail to apply against any lockfile that moved since.
_LOCKFILE = "Cargo.lock"


class _Baseline(BaseModel):
    """Files are whole, keyed by project-relative POSIX path."""

    original: dict[str, str]
    #: The files AutoProver left different from ``original``, as it left them. ``None`` while a run
    #: is writing: if that run is killed, nothing says which changes are the user's.
    written: dict[str, str] | None = None
    #: Paths that belong to AutoProver whatever they hold: every harness module it declared.
    harnesses: frozenset[str] = frozenset()


def is_source(relative: Path) -> bool:
    """Whether a patch may carry the project-relative file ``relative``."""
    return relative.name != _LOCKFILE and not not_project_source(relative.parent)


def source_files(root: Path) -> dict[str, str]:
    """The text files under ``root`` that a patch may carry, by project-relative POSIX path. Line
    endings are kept, since ``git apply`` compares them."""
    files: dict[str, str] = {}
    for directory, subdirectories, names in root.walk():
        relative = directory.relative_to(root)
        subdirectories[:] = [d for d in subdirectories if not not_project_source(relative / d)]
        for name in names:
            path = directory / name
            if not is_source(relative / name) or path.is_symlink() or not path.is_file():
                continue
            try:
                files[(relative / name).as_posix()] = path.read_bytes().decode("utf-8")
            except (OSError, UnicodeDecodeError):
                continue
    return files


def _load(root: Path) -> _Baseline | None:
    path = root / BASELINE_FILE
    return _Baseline.model_validate_json(path.read_bytes()) if path.is_file() else None


def _store(root: Path, baseline: _Baseline) -> None:
    path = root / BASELINE_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    partial = path.with_name(path.name + ".partial")
    partial.write_text(baseline.model_dump_json(), encoding="utf-8")
    partial.replace(path)


def _rebased(original: str, *, written: str, on_disk: str) -> str | None:
    """``original`` with the changes that turned ``written`` into ``on_disk``. ``None`` when they
    overlap AutoProver's own, or git is not installed."""
    with tempfile.TemporaryDirectory() as scratch:
        paths = [Path(scratch, name) for name in ("on_disk", "written", "original")]
        for path, text in zip(paths, (on_disk, written, original)):
            path.write_bytes(text.encode("utf-8"))
        try:
            merged = subprocess.run(
                ["git", "merge-file", "-p", "--quiet", *map(str, paths)],
                cwd=scratch,
                capture_output=True,
            )
        except FileNotFoundError:
            return None
    return merged.stdout.decode("utf-8") if merged.returncode == 0 else None


def _with_user_changes(baseline: _Baseline, on_disk: dict[str, str]) -> dict[str, str]:
    if baseline.written is None:
        return baseline.original
    original = dict(baseline.original)
    for path in (original.keys() | on_disk.keys()) - baseline.harnesses:
        now, written = on_disk.get(path), baseline.written.get(path)
        if written is None:
            if now is None:
                del original[path]
            else:
                original[path] = now
            continue
        before = original.get(path)
        if now is None or before is None or now in (written, before):
            continue
        rebased = _rebased(before, written=written, on_disk=now)
        if rebased is None:
            _log.warning(
                "cvlr: %s changed since the last run where that run had edited it. This run's "
                "patches carry the change, so they apply to the file as it was before.", path
            )
            continue
        original[path] = rebased
    return original


def update_baseline(root: Path) -> None:
    """Take the baseline, or bring an earlier run's up to date. Call before writing anything to the
    project, and :func:`record_written` after."""
    on_disk = source_files(root)
    earlier = _load(root)
    _store(
        root,
        _Baseline(original=on_disk)
        if earlier is None
        else _Baseline(
            original=_with_user_changes(earlier, on_disk), harnesses=earlier.harnesses
        ),
    )


def record_written(root: Path, *, harnesses: Collection[str] = ()) -> None:
    """Record what AutoProver has written so far, for the next run's :func:`update_baseline`.
    ``harnesses`` are the modules this run may still write. Does nothing without a baseline."""
    baseline = _load(root)
    if baseline is None:
        return
    owned = baseline.harnesses | frozenset(harnesses)
    written = {
        path: text
        for path, text in source_files(root).items()
        if path not in owned and baseline.original.get(path) != text
    }
    _store(root, _Baseline(original=baseline.original, written=written, harnesses=owned))


def baseline_files(root: Path) -> dict[str, str] | None:
    """The project's sources as they are without AutoProver's changes. ``None`` when no run has
    taken a baseline."""
    baseline = _load(root)
    return None if baseline is None else baseline.original
