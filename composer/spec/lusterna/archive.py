"""Lean results kept beside the program, for a later run on the same program to take over."""

import hashlib
import logging
from collections.abc import Collection
from dataclasses import dataclass
from pathlib import Path

from pydantic import BaseModel, ValidationError

from composer.spec.source.report.schema import LeanAttempt, LeanOpen, LeanProved, LeanRun
from composer.spec.types import ComponentName, PropertyTitle

_log = logging.getLogger(__name__)

_RECORD = "run.json"


def program_digest(root: Path) -> str:
    """Identifies the Rust code and manifests under ``root``."""
    digest = hashlib.sha256()
    for path in sorted((*root.rglob("*.rs"), *root.rglob("Cargo.toml"))):
        if path.is_file():
            for part in (path.relative_to(root).as_posix().encode(), path.read_bytes()):
                digest.update(len(part).to_bytes(8))
                digest.update(part)
    return digest.hexdigest()


class _Record(BaseModel):
    program: str
    run: LeanRun


def concluded(attempts: Collection[LeanAttempt]) -> set[PropertyTitle]:
    """The properties with nothing left to try: every statement is proved or refuted."""
    return {
        a.property_title for a in attempts
        if a.statements and not any(isinstance(s.outcome, LeanOpen) for s in a.statements)
    }


def established(attempt: LeanAttempt) -> bool:
    """Whether every statement of the claim is proved and was read as saying what the claim says."""
    return bool(attempt.statements) and all(
        isinstance(s.outcome, LeanProved)
        and s.review is not None
        and s.review.fidelity == "faithful"
        for s in attempt.statements
    )


@dataclass(frozen=True)
class Archive:
    """The directory that holds one directory per Lusterna run."""

    root: Path

    def new_directory(self, slug: str) -> str:
        """A name no run has used, for a run of the unit ``slug``."""
        number = 1
        while (self.root / (name := slug if number == 1 else f"{slug}_{number}")).exists():
            number += 1
        return name

    def record(self, directory: str, program: str, run: LeanRun) -> None:
        (self.root / directory / _RECORD).write_text(
            _Record(program=program, run=run).model_dump_json(indent=1)
        )

    def runs_on(self, program: str, component: ComponentName) -> list[LeanRun]:
        """The recorded runs of ``component`` on ``program`` that concluded some property."""
        found: list[LeanRun] = []
        for path in sorted(self.root.glob(f"*/{_RECORD}")):
            try:
                record = _Record.model_validate_json(path.read_text())
            except (OSError, ValidationError):
                _log.warning("lusterna: %s cannot be read, so its results are not reused", path)
                continue
            if (
                record.program == program
                and record.run.component == component
                and concluded(record.run.attempts)
            ):
                found.append(record.run.model_copy(update={"carried_over": True}))
        return found
