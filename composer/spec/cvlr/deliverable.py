"""Each unit's deliverable: the patch that carries its harness back to the project as shipped.

A CVLR harness is not a file beside the program: it is a module inside the crate, wired in through
the crate's ``Cargo.toml`` and ``lib.rs``, with tuning files next to it. A consumer that takes only
:data:`~composer.spec.gen_types.CVLR_DELIVERABLE_DIR` gets none of that, so every unit with a
harness gets a directory under :data:`COMPONENTS_DIR`, and a delivered unit a conf under
:data:`CONFS_DIR`::

    components/<module>/
      <module>.patch   # git apply to the project as shipped: this unit's proved tree
      files/<path>     # each file the patch adds, as a file
    confs/<module>.conf  # rerun its rules, from the package directory

The conf is not in the unit's directory because consumers recognize a CVLR conf by
``cvlr/confs/<module>.conf``; the report's ``unit_deliverables`` is what pairs the two.

The patch is the unit's tree diffed against the baseline (:mod:`composer.spec.cvlr.baseline`).
Diffing the whole tree, rather than a list of what each step wrote, keeps the patch complete:
preflight's scaffold is not the only writer, and one added later does not have to be registered.

The unit's tree is the project as the run left it, narrowed to this one unit (:class:`UnitTree`), so
each patch stands alone and reproduces a tree a prover run checked. No patch combines units: edits to
the program are per unit and may conflict, and a merged tree is one no prover run checked. The
patches are applied one at a time, each to the clean project: every one of them creates the scaffold,
so a second one has nothing to apply onto.

Edits to files the project already has are in the patch only. The ``files/`` copies are there so a
reader who does not apply patches can still read the harness.
"""

import hashlib
import os
import re
import shutil
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from composer.cargo.features import CargoFeature
from composer.prover.conf import Conf, dump_conf
from composer.spec.cvlr.baseline import ProjectSources, is_source
from composer.spec.cvlr.scaffold import only_unit_feature, without_unit_features
from composer.spec.gen_types import CVLR_DELIVERABLE_DIR
from composer.spec.source.munge.vfs_diff import compute_diff
from composer.spec.source.report.schema import UnitDeliverable

#: One directory per unit. Under :data:`CVLR_DELIVERABLE_DIR`, so no unit's patch diffs another in.
COMPONENTS_DIR = CVLR_DELIVERABLE_DIR / "components"
#: One prover conf per delivered unit, for rerunning its rules.
CONFS_DIR = CVLR_DELIVERABLE_DIR / "confs"
#: Where, inside a unit's directory, the files its patch adds are copied.
FILES_DIR = "files"

#: A harness module name, which is the only name a unit's directory is given.
_MODULE_STEM = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


class UndeliverableEdit(ValueError):
    """An edit to the program that no patch to the project can carry."""


class StaleEdit(ValueError):
    """An edit made to another version of the program than this run's."""


def program_sources(scaffolded: Mapping[str, str], *, manifest: str) -> dict[str, str]:
    """``scaffolded`` with no unit's feature in the package ``manifest``: what an edit was made to,
    the same for every unit and whichever units a run has. The edit store keeps one record for two
    units that make the same edit."""
    sources = dict(scaffolded)
    if manifest in sources:
        sources[manifest] = without_unit_features(sources[manifest])
    return sources


def source_digest(sources: Mapping[str, str], path: str) -> str | None:
    """A digest of the file an editor's ``path`` names in ``sources``. ``None`` when it is not
    there."""
    text = sources.get(PurePosixPath(path).as_posix())
    return None if text is None else hashlib.sha256(text.encode("utf-8")).hexdigest()


def stale_edits(
    edits: Mapping[str, str], edited_from: Mapping[str, str | None], sources: Mapping[str, str]
) -> list[str]:
    """The files in ``edits`` that were not made from their text in ``sources``, sorted. Edits are
    whole files, so one of these undoes whatever changed in between. A file ``edited_from`` has
    nothing for is among them: what it was made from is not known."""
    return sorted(
        path
        for path in edits
        if path not in edited_from or edited_from[path] != source_digest(sources, path)
    )


def _edited_source(root: Path, path: str) -> str:
    """The source file under ``root`` that an editor's ``path`` names.

    Raises :class:`UndeliverableEdit` when it is outside the project, :func:`is_source` refuses it,
    or it is reached through a symlink. The run's tree has a copy in place of the link, and
    ``git apply`` does not write through one.
    """
    relative = PurePosixPath(path)
    if relative.is_absolute() or ".." in relative.parts or not is_source(Path(relative)):
        raise UndeliverableEdit(f"{path} is not one of the project's source files")
    if os.path.realpath(root / relative) != os.path.join(os.path.realpath(root), relative):
        raise UndeliverableEdit(f"{path} is reached through a symlink")
    return relative.as_posix()


@dataclass(frozen=True)
class UnitTree:
    """How one unit's tree differs from the project as the run left it. Paths are project-relative
    and POSIX."""

    #: The unit's own harness files, whole: its module, the module index naming it alone, its
    #: summaries.
    own: Mapping[str, str]
    #: The unit's edits to the program, whole, keyed by the path the editor wrote.
    edits: Mapping[str, str]
    #: The :func:`source_digest` of each edited file as it was before the unit's edits.
    edited_from: Mapping[str, str | None]
    #: The package manifest, and the one unit feature it declares.
    manifest: str
    feature: CargoFeature

    def over(self, root: Path, scaffolded: Mapping[str, str]) -> dict[str, str]:
        """The unit's tree, given the scaffolded sources of the project at ``root``."""
        program = program_sources(scaffolded, manifest=self.manifest)
        if stale := stale_edits(self.edits, self.edited_from, program):
            raise StaleEdit(
                f"its edits to {', '.join(stale)} were made to another version of the program, and "
                "a patch would undo what changed since. Its result is from an earlier run: rerun "
                "without --cache-ns, or with a new one, to verify the program as it is now"
            )
        tree = dict(scaffolded)
        for path, text in self.edits.items():
            tree[_edited_source(root, path)] = text
        # After the edits: an edit to the manifest is a whole file from the run's shared tree, so it
        # declares other units' features too, of an earlier run's when it is replayed from the cache.
        if self.manifest in tree:
            tree[self.manifest] = only_unit_feature(tree[self.manifest], self.feature)
        tree.update(self.own)
        return dict(sorted(tree.items()))


def clear_components(root: Path) -> None:
    """Remove every unit's directory and conf, so a unit this run does not deliver keeps none from
    an earlier run."""
    shutil.rmtree(root / COMPONENTS_DIR, ignore_errors=True)
    shutil.rmtree(root / CONFS_DIR, ignore_errors=True)


def _write(path: Path, text: str) -> None:
    """Write ``text`` with the line endings it has."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.encode("utf-8"))


def write_unit(
    root: Path, module: str, sources: ProjectSources, tree: UnitTree, conf: Conf | None
) -> UnitDeliverable:
    """Write ``module``'s directory under :data:`COMPONENTS_DIR` and, given a ``conf``, its conf
    under :data:`CONFS_DIR`, replacing any already there, and return their paths relative to
    ``root``.

    ``sources`` are from when the run copied the project into the tree its units build in, and not
    read again here: what the user or another unit has written since is in no tree this unit was
    verified in.

    Raises :class:`ValueError` when ``module`` is not a harness module name,
    :class:`UndeliverableEdit` when the patch could not carry one of the unit's edits, and
    :class:`StaleEdit` when it would undo a change to the program.
    """
    if not _MODULE_STEM.fullmatch(module):
        raise ValueError(f"not a harness module name: {module!r}")
    base = sources.original
    files = tree.over(root, sources.scaffolded)

    directory = root / COMPONENTS_DIR / module
    shutil.rmtree(directory, ignore_errors=True)
    patch = directory / f"{module}.patch"
    _write(patch, compute_diff(base.get, files))
    for path, text in files.items():
        if path not in base:
            _write(directory / FILES_DIR / path, text)
    conf_path = root / CONFS_DIR / f"{module}.conf"
    conf_path.unlink(missing_ok=True)
    if conf is not None:
        _write(conf_path, dump_conf(conf))
    return UnitDeliverable(
        patch=patch.relative_to(root).as_posix(),
        conf=None if conf is None else conf_path.relative_to(root).as_posix(),
    )
