"""Reading ``.certora_build.json``, certoraRun's record of what it actually compiled.

The file is keyed by compilation unit; each unit holds a ``contracts`` list, and a
contract reached through several units appears once per unit.
"""

import json
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional

from certora_autosetup.utils.constants import DIR_CERTORA_INTERNAL

BUILD_JSON_NAME = ".certora_build.json"

#: Where certoraRun writes it under the run directory it reports as ``latest``.
BUILD_JSON_RELPATH = Path(DIR_CERTORA_INTERNAL) / "latest" / BUILD_JSON_NAME


class BuildDirs:
    """Fresh certoraRun build directories under one work directory.

    certoraRun's ``--build_dir`` must name a directory that does not exist yet, so each
    command gets the next unused ``build-<n>`` under ``root``. The build a command produced
    is read from the directory it was given, never through ``.certora_internal/latest``.
    """

    def __init__(self, root: Path):
        self.root = root
        self._next = 0
        self._last: Optional[Path] = None

    def fresh(self) -> Path:
        """A build directory no earlier command was given and that does not exist."""
        while True:
            candidate = self.root / f"build-{self._next}"
            self._next += 1
            if not candidate.exists():
                self._last = candidate
                return candidate

    def last(self) -> Path:
        """The build directory handed to the most recent command.

        Raises:
            RuntimeError: If no command has been given one yet.
        """
        if self._last is None:
            raise RuntimeError(f"No certoraRun build has run under {self.root}")
        return self._last


def with_build_dir(cmd: List[str], build_dirs: Optional[BuildDirs]) -> List[str]:
    """``cmd`` as given without ``build_dirs``, otherwise a copy with ``--build_dir`` set to the
    absolute path of a fresh directory from it."""
    if build_dirs is None:
        return cmd
    return [*cmd, "--build_dir", str(build_dirs.fresh().resolve())]


def build_json_path(project_root: Path, build_dir: Optional[Path] = None) -> Optional[Path]:
    """The build json of ``build_dir`` when given, otherwise of the most recent run under
    ``project_root``; None when it does not exist."""
    if build_dir is not None:
        explicit = build_dir / BUILD_JSON_NAME
        return explicit if explicit.exists() else None
    latest = project_root / BUILD_JSON_RELPATH
    if latest.exists():
        return latest
    # `latest` is normally a symlink to the timestamped run dir; fall back to the
    # newest run dir by name (they sort chronologically) if it is absent.
    candidates = sorted(project_root.glob(f"{DIR_CERTORA_INTERNAL}/*/{BUILD_JSON_NAME}"))
    return candidates[-1] if candidates else None


def load_build_json(path: Path) -> Dict[str, Any]:
    return json.loads(path.read_text())


def iter_contracts(build_data: Dict[str, Any]) -> Iterator[Dict[str, Any]]:
    """Every contract record across all compilation units in the build.

    A contract reached through several units appears once per unit; callers that need
    a single record must disambiguate themselves.
    """
    for obj in build_data.values():
        if isinstance(obj, dict):
            for contract in obj.get("contracts", []):
                if isinstance(contract, dict):
                    yield contract


def contract_source_file(contract: Dict[str, Any]) -> str:
    """Where the contract was written, preferring the pre-instrumentation path.

    ``file`` points into the instrumented tree certora compiles; ``original_file`` is
    the project path the user knows, and is what a conf entry has to name.
    """
    return contract.get("original_file") or contract.get("file") or ""
