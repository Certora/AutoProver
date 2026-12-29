"""The copy of a program one Lusterna run works in.

Lusterna rewrites the program and commits as it goes, so each run gets a repository of its own, made
from the project as shipped. The harness this backend writes into the project is not in it.
"""

import json
import shutil
import subprocess
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path, PurePath, PurePosixPath
from typing import Any

#: Build output, history and this tool's own files. None of them is part of the program.
_LEFT_BEHIND = shutil.ignore_patterns(
    "target", ".git", "node_modules", ".certora_internal", "certora_out"
)
#: Where Lusterna looks for its input, relative to the workspace.
_SPEC = "lusterna.json"
#: The files of the Lean project that decide what a theorem in it means.
_LEAN_SOURCES = ("*.lean", "*.toml", "lean-toolchain", "lake-manifest.json")


def copy_as_shipped(
    project: Path, destination: Path, *, baseline: Path, deliverables: PurePath, harness: PurePath
) -> None:
    """Copy ``project`` to ``destination`` as it was before any run touched it.

    ``baseline`` holds the text files an earlier run found, when there was one. ``deliverables`` is
    where runs write their results, relative to the project: an earlier run's proofs must not be in
    front of this one. ``harness`` is where runs put their harness, and what ``baseline`` does not
    have of it is left out.
    """
    shutil.copytree(project, destination, ignore=_LEFT_BEHIND, symlinks=True)
    if baseline.is_dir():
        shutil.rmtree(destination / harness, ignore_errors=True)
        shutil.copytree(baseline, destination, dirs_exist_ok=True)
    shutil.rmtree(destination / deliverables, ignore_errors=True)


@dataclass(frozen=True)
class Workspace:
    """A repository Lusterna runs in, and where it keeps its files."""

    root: Path
    #: The verified crate, relative to :attr:`root`.
    crate: PurePosixPath
    #: The commit that holds the program as shipped.
    base: str

    @classmethod
    def create(
        cls, shipped: Path, root: Path, crate: PurePosixPath, spec: Mapping[str, Any]
    ) -> "Workspace":
        shutil.copytree(shipped, root, symlinks=True)
        _git(root, "init", "--quiet")
        _git(root, "add", "--all")
        _git(
            root, "-c", "user.name=autoprover", "-c", "user.email=autoprover@localhost",
            "commit", "--quiet", "--message", "The program as shipped",
        )
        (root / _SPEC).write_text(json.dumps(spec, indent=2))
        return cls(root, crate, _git(root, "rev-parse", "HEAD").strip())

    @property
    def lusterna(self) -> Path:
        return self.root / self.crate / "lusterna"

    @property
    def lean(self) -> PurePosixPath:
        """The Lean project, relative to :attr:`root`."""
        return self.crate / "lusterna" / "lean"

    def submission(self, stage: str) -> dict[str, Any] | None:
        """What ``stage`` reported, or None when it did not finish."""
        path = self.lusterna / "submissions" / f"{stage}.json"
        return json.loads(path.read_text()) if path.is_file() else None

    def lean_sources(self) -> dict[str, str]:
        """The Lean project's files, by path relative to it."""
        project = self.root / self.lean
        return {
            path.relative_to(project).as_posix(): path.read_text()
            for pattern in _LEAN_SOURCES
            for path in project.rglob(pattern)
            if ".lake" not in path.relative_to(project).parts
        }

    def discard_lean_build(self) -> None:
        shutil.rmtree(self.root / self.lean / ".lake" / "build", ignore_errors=True)

    def program_patch(self) -> str:
        """The program as Lusterna left it, as a diff against the program as shipped."""
        _git(self.root, "add", "--all")
        return _git(
            self.root, "diff", "--cached", self.base, "--", ".",
            f":(exclude){self.crate / 'lusterna'}", f":(exclude){_SPEC}",
        )

    def deliver(self, directory: Path, logs: Sequence[Path]) -> None:
        """Write what a reader needs to check the run to ``directory``, replacing an earlier run's."""
        shutil.rmtree(directory, ignore_errors=True)
        directory.mkdir(parents=True)
        for name in ("lusterna.json", "report.md"):
            if (source := self.lusterna / name).is_file():
                shutil.copy2(source, directory / name)
        for name in ("lean", "submissions"):
            if (tree := self.lusterna / name).is_dir():
                shutil.copytree(tree, directory / name, ignore=shutil.ignore_patterns(".lake"))
        (directory / "program.patch").write_text(self.program_patch())
        for log in logs:
            if log.is_file():
                shutil.copy2(log, directory / log.name)


def _git(root: Path, *arguments: str) -> str:
    return subprocess.run(
        ["git", *arguments], cwd=root, check=True, capture_output=True, text=True, errors="replace"
    ).stdout
