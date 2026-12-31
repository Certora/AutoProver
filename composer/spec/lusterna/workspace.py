"""The copy of a program one Lusterna run works in.

Lusterna rewrites the program and commits as it goes, so each run gets a repository of its own, made
from the project as it was before setup. Once Lusterna has run in it, its agents may have written
anything there. It is then read as data: no git command runs in it, whose configuration can name
programs to run, and no symlink in it is followed.
"""

import json
import os
import shutil
import stat
import subprocess
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path, PurePath, PurePosixPath
from typing import Any

from composer.spec.source.munge.text_diff import file_diff

#: Build output, history and this tool's own files. None of them is part of the program.
_LEFT_BEHIND = shutil.ignore_patterns(
    "target", ".git", "node_modules", ".certora_internal", "certora_out"
)
_BUILD_OUTPUT = frozenset({"target", ".git", ".lake"})
#: What the skill writes under the project's ``certora`` directory.
_SKILL_OUTPUT = (
    "analysis", "cvlr", "logs", "lusterna", "properties", "propgen", "report",
)
#: Where Lusterna looks for its input, relative to the workspace.
SPEC = "lusterna.json"
_LEAN_SOURCE_NAMES = frozenset({"lean-toolchain", "lake-manifest.json"})
_LEAN_SOURCE_SUFFIXES = frozenset({".lean", ".toml"})
#: Settings of the user's git that would stop Lusterna's commits or run a program at each one.
_REPOSITORY_SETTINGS = {
    "user.name": "autoprover",
    "user.email": "autoprover@localhost",
    "commit.gpgsign": "false",
    "core.hooksPath": os.devnull,
}


class SymlinkInOutput(ValueError):
    """A directory Lusterna was to write is a symlink, which could lead anywhere."""

    def __init__(self, path: PurePath) -> None:
        super().__init__(f"{path} is a symlink")


def regular_files(root: Path, directory: PurePosixPath) -> Iterator[PurePosixPath]:
    """The regular files under ``directory``, a path in ``root``, relative to it.

    Symlinks below it are left out, and so is build output. Raises :class:`SymlinkInOutput` when one is on the way to it.
    """
    at = root
    for part in directory.parts:
        at /= part
        if at.is_symlink():
            raise SymlinkInOutput(at)
    for parent, directories, files in os.walk(at, followlinks=False):
        directories[:] = sorted(set(directories) - _BUILD_OUTPUT)
        for name in sorted(files):
            path = Path(parent) / name
            if stat.S_ISREG(path.lstat().st_mode):
                yield PurePosixPath(path.relative_to(at).as_posix())


def copy_as_shipped(
    project: Path, destination: Path, *, baseline: Path, harness: PurePath
) -> None:
    """Copy ``project`` to ``destination`` as it was before setup.

    ``baseline`` holds the text files as they were then. ``harness`` is where setup puts the
    harness, and what ``baseline`` does not have of it is left out. So is what the skill wrote:
    an earlier run's proofs must not be in front of this one.
    """
    shutil.copytree(project, destination, ignore=_LEFT_BEHIND, symlinks=True)
    shutil.rmtree(destination / harness, ignore_errors=True)
    shutil.copytree(baseline, destination, ignore=_LEFT_BEHIND, symlinks=True, dirs_exist_ok=True)
    for name in _SKILL_OUTPUT:
        shutil.rmtree(destination / "certora" / name, ignore_errors=True)


@dataclass(frozen=True)
class Workspace:
    """A repository Lusterna runs in, and where it keeps its files."""

    root: Path
    #: The verified crate, relative to :attr:`root`.
    crate: PurePosixPath

    def initialize(self, spec: Mapping[str, Any]) -> None:
        """Make the program at :attr:`root` a repository of one commit, with ``spec`` beside it."""
        _git(self.root, "init", "--quiet")
        for name, value in _REPOSITORY_SETTINGS.items():
            _git(self.root, "config", name, value)
        _git(self.root, "add", "--all")
        _git(self.root, "commit", "--quiet", "--message", "The program as shipped")
        (self.root / SPEC).write_text(json.dumps(spec, indent=2))

    @property
    def _output(self) -> PurePosixPath:
        return self.crate / "lusterna"

    @property
    def lean(self) -> Path:
        return self.root / self.crate / "lusterna" / "lean"

    @property
    def started(self) -> bool:
        """Whether Lusterna has a run here to continue."""
        return (self.root / self._output / ".internal" / "run.json").is_file()

    def submission(self, stage: str) -> dict[str, Any] | None:
        """What ``stage`` reported, or None when it did not finish."""
        submissions = self._output / "submissions"
        name = PurePosixPath(f"{stage}.json")
        if name not in regular_files(self.root, submissions):
            return None
        return json.loads((self.root / submissions / name).read_text())

    def lean_sources(self) -> dict[str, str]:
        """The files of the Lean project that decide what a theorem in it means, by path relative
        to it."""
        return {
            str(file): (self.lean / file).read_text(errors="replace")
            for file in regular_files(self.root, self._output / "lean")
            if file.suffix in _LEAN_SOURCE_SUFFIXES or file.name in _LEAN_SOURCE_NAMES
        }

    def discard_lean_build(self) -> None:
        build = self.lean / ".lake" / "build"
        if any(p.is_symlink() for p in (self.lean, build.parent, build)):
            raise SymlinkInOutput(build)
        if build.exists():
            shutil.rmtree(build)

    def rust_sources(self) -> dict[str, str]:
        """The program's Rust sources and manifests, by path relative to :attr:`root`."""
        return {
            str(file): (self.root / file).read_text(errors="replace")
            for file in regular_files(self.root, PurePosixPath())
            if file.suffix in (".rs", ".toml") and not file.is_relative_to(self._output)
        }

    def deliver(self, directory: Path, *, shipped: Mapping[str, str], logs: Sequence[Path]) -> None:
        """Write what a reader needs to check the run to ``directory``, replacing what is there.

        ``shipped`` is :meth:`rust_sources` as it was before the run.
        """
        shutil.rmtree(directory, ignore_errors=True)
        directory.mkdir(parents=True)
        for file in regular_files(self.root, self._output):
            if str(file) == "report.md" or file.parts[0] in ("lean", "submissions"):
                target = directory / file
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(self.root / self._output / file, target)
        now = self.rust_sources()
        (directory / "program.patch").write_text("".join(
            file_diff(path, shipped.get(path), now.get(path, ""))
            for path in sorted(shipped.keys() | now.keys())
        ))
        for log in logs:
            shutil.copyfile(log, directory / log.name)


def _git(root: Path, *arguments: str) -> None:
    subprocess.run(["git", *arguments], cwd=root, check=True, capture_output=True)
