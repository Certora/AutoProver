"""Shared base for run-scoped artifact writers.

Each workflow's ``ArtifactStore`` owns its own deliverable layout so the path
conventions live in one place rather than smeared across the pipeline. This base
hosts what is *identical* across workflows — the analysis-phase
``properties.json``, the ``{property title: [demonstrating names]}`` map, and
``commentary.md`` — keyed off a per-component ``stem`` plus two abstract
directories. The workflow-specific bundles (CVL ``.spec``/``.conf`` for the prover,
``.t.sol`` metadata for foundry) live in the subclasses, which translate their
domain objects into ``stem``s and call these primitives.
"""

import json
import logging
from abc import ABC, abstractmethod
from pathlib import Path
from collections.abc import Mapping
from typing import TypedDict, Unpack

from pydantic import BaseModel

from composer.diagnostics.timing import RunSummary
from composer.spec.gen_types import PROPERTIES_SUBDIR, under_project
from composer.spec.types import CheckName, PropertyFormulation, PropertyTitle, VerificationArtifact
from composer.spec.util import ensure_dir
from .types import ArtifactIdentifier, FormalResult
from composer.spec.source.report.schema import AutoProverReport

_log = logging.getLogger(__name__)

#: Terminal suffix for artifacts persisted from a budget-curtailed generation. The
#: suffix keeps the file inert — no conf can reference a ``.spec.unverified`` and
#: forge won't compile a ``.t.sol.unverified`` — while stating exactly what's wrong
#: with it: the content never passed the validation gates.
QUARANTINE_SUFFIX = ".unverified"


def artifact_names(i: ArtifactIdentifier) -> tuple[str, str]:
    """The file names ``i``'s artifact is written under: as a deliverable, and quarantined."""
    return (i.artifact_file, i.artifact_file + QUARANTINE_SUFFIX)


class StoreConfiguration(TypedDict):
    internal_dir: Path | str
    deliverable_dir: Path | str
    report_dir : Path | str

class ArtifactStore[I: ArtifactIdentifier, FormT: FormalResult](ABC):
    """Persists a pipeline's outputs under a single project root.

    Holds only the run-constant project root, so it is cheap to construct ad hoc
    wherever a write is needed. Subclasses fix the deliverable / diagnostics
    directories and add their format-specific bundles.
    """

    def __init__(
        self,
        project_root: str | Path,
        property_suffix: str,
        **store_config: Unpack[StoreConfiguration]
    ):
        self._project_root = project_root
        self._property_suffix = property_suffix

        self.store_conf = store_config

    def write_properties(self, i: I, props: list[PropertyFormulation]):
        self._write_properties(i.stem, props)

    def write_artifact(self, i: I, artifact: FormT) -> Path:
        target_dir = ensure_dir(self._artifact_dir())
        target_path = (target_dir / i.artifact_file)
        target_path.write_text(artifact.artifact_text)
        self._write_commentary(i.stem, artifact.commentary)
        self._write_property_map(
            i.stem, self._property_suffix,
            {k: v for (k,v) in artifact.property_checks()},
        )
        return target_path.relative_to(self._project_root)

    def write_quarantined(self, i: I, artifact: FormT) -> Path:
        """Persist a budget-curtailed artifact for inspection under a poisoned name
        (``{artifact_file}.unverified``). Only the artifact text is written — no
        commentary, property map, or backend bundle — so nothing runnable or
        machine-readable points at content that never passed the validation gates."""
        target_dir = ensure_dir(self._artifact_dir())
        target_path = target_dir / (i.artifact_file + QUARANTINE_SUFFIX)
        target_path.write_text(artifact.artifact_text)
        return target_path.relative_to(self._project_root)

    def discard_artifact(self, i: I) -> None:
        """Delete what :meth:`write_artifact` or :meth:`write_quarantined` left for ``i``."""
        for name in artifact_names(i):
            (self._artifact_dir() / name).unlink(missing_ok=True)
        for path in (
            self._commentary_path(i.stem), self._property_map_path(i.stem, self._property_suffix)
        ):
            path.unlink(missing_ok=True)

    def write_plugin_artifact(
        self, i: I, plugin: str, artifact: VerificationArtifact
    ) -> Path:
        """A verification-supporting artifact a plugin's tool registered for unit
        ``i`` → ``{artifact_dir}/certificates/{stem}/{plugin}/{name}``. The name is
        reduced to its basename and namespaced per unit and plugin, so tools cannot
        traverse or collide. Returns the project-relative path (what the report
        records)."""
        target_dir = ensure_dir(
            self._artifact_dir() / "certificates" / i.stem / plugin
        )
        target_path = target_dir / Path(artifact.name).name
        target_path.write_text(artifact.content)
        return target_path.relative_to(self._project_root)

    def write_deliverable(self, relpath: str | Path, content: bytes | str) -> Path:
        """Write a file the run delivers to ``{deliverable}/{relpath}`` and return its
        project-relative path (what a report records).

        For a writer outside the store's own bundles (an external run mode's copied specs and
        confs, for one). ``relpath`` must stay inside the deliverable directory: an absolute path
        or one that climbs out with ``..`` raises ``ValueError``. An existing file is replaced,
        with a warning, as a leftover of an earlier run in the same project."""
        rel = Path(relpath)
        if rel.is_absolute() or ".." in rel.parts or not rel.parts:
            raise ValueError(f"deliverable path {relpath!r} must be relative and stay inside the deliverable directory")
        target = self._deliverable_dir() / rel
        if target.exists():
            _log.warning("deliverable %s already exists; replacing it", target)
        target.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(content, bytes):
            target.write_bytes(content)
        else:
            target.write_text(content)
        return target.relative_to(self._project_root)

    def _deliverable_dir(self) -> Path:
        """Absolute base dir (under the project root) for human-facing deliverables."""
        return ensure_dir(under_project(self._project_root, self.store_conf["deliverable_dir"]))

    def _internal_dir(self) -> Path:
        return ensure_dir(under_project(self._project_root, self.store_conf["internal_dir"]))
    
    def _report_dir(self) -> Path:
        return ensure_dir(under_project(self._project_root, self.store_conf["report_dir"]))

    @abstractmethod
    def _artifact_dir(self) -> Path:
        "absolute base dir for verification artifacts (tests, spec files)"
        ...

    def _properties_dir(self) -> Path:
        return ensure_dir(self._deliverable_dir() / PROPERTIES_SUBDIR)

    # -- shared per-component primitives ------------------------------------

    def _write_properties(self, stem: str, props: list[PropertyFormulation]) -> None:
        """Analysis-phase properties → ``{deliverable}/properties/{stem}.properties.json``.
        ``title`` is the cross-reference key used by the accompanying property map."""
        (self._properties_dir() / f"{stem}.properties.json").write_text(
            json.dumps([p.model_dump() for p in props], indent=2)
        )

    def _write_commentary(self, stem: str, commentary: str) -> None:
        self._commentary_path(stem).write_text(commentary)

    def _commentary_path(self, stem: str) -> Path:
        return self._properties_dir() / f"{stem}.commentary.md"

    def _write_property_map(
        self, stem: str, suffix: str, mapping: dict[PropertyTitle, list[CheckName]],
    ) -> None:
        """A ``{property title: [demonstrating names]}`` map → ``{stem}.{suffix}.json``.
        Titles are unique (enforced at extraction). ``suffix`` is the workflow's term
        for the demonstrators (``property_rules`` for CVL, ``property_tests`` for foundry)."""
        self._property_map_path(stem, suffix).write_text(json.dumps(mapping, indent=2))

    def _property_map_path(self, stem: str, suffix: str) -> Path:
        return self._properties_dir() / f"{stem}.{suffix}.json"

    def write_report(self, report: AutoProverReport):
        write_report_file(self._report_dir(), report)

    def write_ranking(self, ranking: BaseModel) -> Path:
        """A prioritized run's full property ranking → ``{internal}/property_ranking.json``.

        The report carries what a reader needs of it (``prioritization`` and ``deprioritized``),
        so this is a diagnostic, not a deliverable. It is written as soon as the ranking exists,
        so a run whose report phase fails still records the decision it acted on, and it is the
        only record of the claims the run did not choose."""
        out = ensure_dir(self._internal_dir()) / "property_ranking.json"
        out.write_text(ranking.model_dump_json(indent=2) + "\n")
        _log.info("prioritization: wrote %s", out)
        return out

    def write_property_set(self, property_set: BaseModel) -> Path:
        """The run's analyzed model + per-component properties → ``{report}/property_set.json``."""
        out = self._report_dir() / "property_set.json"
        out.write_text(property_set.model_dump_json(indent=2) + "\n")
        _log.info("wrote property set %s", out)
        return out


    # -- shared run-level ---------------------------------------------------

    def write_token_usage(self, summary: RunSummary) -> None:
        """The run's accumulated LLM token usage → ``{internal}/token_usage.json``.

        Raw counts only (``input`` / ``output`` / ``cache_read`` / ``cache_write``),
        broken down ``by_model`` / ``by_phase`` plus run-wide ``totals``. Captures every
        call through the LLM factory (including out-of-graph prover/CEX side-calls) via
        the usage callback attached at model construction."""
        payload = {"run_id": summary.run_id, **summary.token_usage_summary()}
        (ensure_dir(self._internal_dir()) / "token_usage.json").write_text(
            json.dumps(payload, indent=2)
        )

    def _job_info_payload(
        self, summary: RunSummary, *, user_id: str, run_mode: str
    ) -> dict[str, object]:
        """The job info body shared by every workflow (:func:`job_info_payload`).
        Subclasses extend it with any backend-specific usage they track."""
        return job_info_payload(summary, user_id=user_id, run_mode=run_mode)

    def write_job_info(self, summary: RunSummary, *, user_id: str, run_mode: str) -> None:
        """The run's identity + usage manifest → ``{report}/job_info.json``, next to
        ``report.json``. ``user_id`` and ``run_mode`` are passed in so this stays a pure
        serializer of run state; the body is :meth:`_job_info_payload`, which subclasses
        extend. ``run_mode`` is here rather than only in the report because this file is
        written on every path, crash included, and is what the cloud reads back to tell which
        mode a finished job ran under."""
        payload = self._job_info_payload(summary, user_id=user_id, run_mode=run_mode)
        write_job_info_file(self._report_dir(), payload)


def job_info_payload(summary: RunSummary, *, user_id: str, run_mode: str) -> dict[str, object]:
    """The job info body shared by every workflow: the tenant ``user_id``, the run's
    ``run_id``, its ``run_mode``, and the accumulated LLM ``token_usage``. A workflow
    adds the usage it tracks beyond that (prover time, for one) before writing."""
    return {
        "user_id": user_id,
        "run_id": summary.run_id,
        "run_mode": run_mode,
        "token_usage": summary.token_usage_summary(),
    }


REPORT_FILE = "report.json"


def report_file_bytes(report: AutoProverReport) -> bytes:
    """The bytes of ``report.json`` for ``report``."""
    return (report.model_dump_json(indent=2) + "\n").encode()


def write_report_file(report_dir: Path, report: AutoProverReport) -> Path:
    """Write ``report`` to ``{report_dir}/report.json`` and return the path."""
    out = ensure_dir(report_dir) / REPORT_FILE
    out.write_bytes(report_file_bytes(report))
    return out


def write_job_info_file(report_dir: Path, payload: Mapping[str, object]) -> Path:
    """Write a job info body to ``{report_dir}/job_info.json`` and return the path.

    The cloud bills a run from this file, keyed by the report directory it sits in.
    A command that is not a pipeline (an out-of-tree plugin's standalone entry point)
    writes its job info through here with :func:`job_info_payload` as the body, without
    an :class:`ArtifactStore` of its own."""
    out = ensure_dir(report_dir) / "job_info.json"
    out.write_text(json.dumps(dict(payload), indent=2) + "\n")
    _log.info("job info: wrote %s", out)
    return out
