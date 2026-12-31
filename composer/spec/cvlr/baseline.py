"""The project's sources without what AutoProver writes into them.

A run writes its scaffold and harness modules into the project, so the project on disk is not what
a unit's patch (:mod:`composer.spec.cvlr.deliverable`) has to apply to. The baseline is a copy taken
before the first write. A later run brings it up to date with the user's own changes, which it tells
from AutoProver's by the record each run leaves of what it wrote.
"""

import logging
import subprocess
import tempfile
from collections.abc import Collection, Mapping
from dataclasses import dataclass
from pathlib import Path

from pydantic import BaseModel

from composer.spec.cvlr.scaffold import has_scaffold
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
    #: Files whose changes could not be told apart, so that ``original`` lacks the user's. Each with
    #: AutoProver's version, whose lines are what has to go from the file to settle it.
    unresolved: dict[str, str] = {}
    #: Harness modules AutoProver has written or may write, which are never the user's.
    harnesses: frozenset[str] = frozenset()


@dataclass(frozen=True)
class ProjectSources:
    """The project's source files at one moment, by project-relative POSIX path."""

    #: Without AutoProver's changes.
    original: Mapping[str, str]
    #: As the run left them, without any harness module.
    scaffolded: Mapping[str, str]


def is_source(relative: Path) -> bool:
    """Whether a patch may carry the project-relative file ``relative``."""
    return relative.name not in ("", _LOCKFILE) and not not_project_source(relative)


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


def _has_none_of_ours(now: str, *, before: str | None, ours: str) -> bool:
    """Whether every line AutoProver added to ``before`` to make ``ours`` is gone from ``now``."""
    added = set(ours.splitlines()) - set((before or "").splitlines()) - {""}
    return bool(added) and added.isdisjoint(now.splitlines())


def _without_ours(now: str, *, before: str | None, ours: str) -> str | None:
    """``now``, a file AutoProver left as ``ours`` and the user has changed, without AutoProver's
    changes. ``None`` when the two cannot be told apart."""
    if _has_none_of_ours(now, before=before, ours=ours):
        return now
    return _rebased(before or "", written=ours, on_disk=now)


def _brought_up_to_date(earlier: _Baseline, on_disk: Mapping[str, str]) -> _Baseline:
    original = dict(earlier.original)
    unresolved: dict[str, str] = {}
    for path in (original.keys() | on_disk.keys()) - earlier.harnesses:
        now, before = on_disk.get(path), original.get(path)
        if now is None:
            # AutoProver deletes none of the project's files, so the user did.
            del original[path]
            continue
        if now == before:
            continue
        if path in earlier.unresolved:
            # Not rebased: a later run has written to the file since.
            ours = earlier.unresolved[path]
            theirs = now if _has_none_of_ours(now, before=before, ours=ours) else None
        elif earlier.written is None:
            ours, theirs = now, None
        elif (left := earlier.written.get(path)) is None:
            original[path] = now
            continue
        elif now == left:
            continue
        else:
            ours, theirs = left, _without_ours(now, before=before, ours=left)
        if theirs is None:
            unresolved[path] = ours
        else:
            original[path] = theirs
    return _Baseline(original=original, unresolved=unresolved, harnesses=earlier.harnesses)


def update_baseline(root: Path) -> None:
    """Take the baseline, or bring an earlier run's up to date with what the user changed. Call
    before writing to the project, and :func:`record_written` after."""
    on_disk = source_files(root)
    earlier = _load(root)
    baseline = (
        _Baseline(original=dict(on_disk))
        if earlier is None
        else _brought_up_to_date(earlier, on_disk)
    )
    _store(root, baseline)
    if already := sorted(
        path
        for path, text in baseline.original.items()
        if Path(path).name == "Cargo.toml" and has_scaffold(text)
    ):
        _log.warning(
            "cvlr: AutoProver had already changed this project when it took its copy of the "
            "original sources: %s has its scaffold. This run's patches are made against the "
            "project with that scaffold, and will not apply to it as it was before AutoProver. To "
            "fix that, restore your own version of the project and delete %s.",
            ", ".join(already),
            BASELINE_FILE,
        )
    if baseline.unresolved:
        _log.warning(
            "cvlr: cannot tell your changes from AutoProver's in %s. This run's patches are made "
            "against an older version of each, and may not apply to yours. To fix that, take "
            "AutoProver's lines out of the file, or restore your own version of the project and "
            "delete %s.",
            ", ".join(sorted(baseline.unresolved)),
            BASELINE_FILE,
        )


def record_written(root: Path, *, harnesses: Collection[str] = ()) -> ProjectSources:
    """Record what AutoProver has written since :func:`update_baseline`, for the next run's.
    ``harnesses`` are the modules this run may still write."""
    baseline = _load(root)
    if baseline is None:
        raise ValueError(f"{root} has no baseline: update_baseline was not called")
    on_disk = source_files(root)
    # A module that is gone is not AutoProver's any more: the user may put a file there.
    owned = baseline.harnesses.intersection(on_disk).union(harnesses)
    scaffolded = {path: text for path, text in on_disk.items() if path not in owned}
    _store(
        root,
        baseline.model_copy(
            update={
                "written": {
                    path: text
                    for path, text in scaffolded.items()
                    if baseline.original.get(path) != text
                },
                "harnesses": owned,
            }
        ),
    )
    return ProjectSources(original=baseline.original, scaffolded=scaffolded)
