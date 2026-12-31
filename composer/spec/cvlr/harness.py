"""A CVLR harness module, written into the crate under verification.

The prover sees it only as part of that crate's build. The artifact store
writes it under the package's ``src/certora/specs/``
(:mod:`composer.spec.cvlr.scaffold`). The modules are ``pub`` because the
program's own file reaches into ``specs``
(:func:`composer.spec.cvlr.scaffold._harness_files`).
"""

from collections.abc import Collection, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import override

from pydantic import BaseModel, Field

from composer.authoring.state import SkippedProperty
from composer.cargo.features import CargoFeature
from composer.diagnostics.timing import RunSummary
from composer.spec.artifacts import ArtifactStore
from composer.spec.cvlr.conf import TunableConf
from composer.spec.cvlr.scaffold import SPECS_DIR, UNIT_FEATURE_PREFIX
from composer.spec.cvlr.state import Indirect, PropertyRuleMapping, RuleSubject
from composer.spec.cvlr.tuning import SummaryDirective
from composer.spec.gen_types import CVLR_DELIVERABLE_DIR, CVLR_INTERNAL_DIR, CVLR_REPORT_DIR
from composer.spec.source.munge.edit_store import AppliedEdit
from composer.spec.source.report.collect import RuleNote
from composer.spec.source.report.schema import Lemma, StandIn
from composer.spec.types import CheckName, PropertyTitle, RuleName
from composer.spec.util import ensure_dir

@dataclass(frozen=True)
class HarnessModule:
    #: A ``snake_case`` module name, from
    #: :func:`~composer.spec.util.slugify_rust_module`. Unique within the program.
    module: str

    @property
    def stem(self) -> str:
        return f"cvlr_{self.module}"

    @property
    def feature(self) -> CargoFeature:
        """The cargo feature that compiles this unit, and only this unit.

        The name is prefixed with ``certora_unit_``. It shares a namespace with the
        project's own features. A module such as ``serde`` would otherwise select
        the project's feature.
        """
        return CargoFeature(f"{UNIT_FEATURE_PREFIX}{self.module}")

    @property
    def artifact_file(self) -> str:
        return f"{self.module}.rs"


class GeneratedHarness(BaseModel):
    """A published harness: the module source, what it claims, and where it ran."""

    commentary: str
    harness: str
    skipped: list[SkippedProperty] = Field(default_factory=list)
    property_rules: list[PropertyRuleMapping] = Field(default_factory=list)
    #: What each rule drives: a program function, or harness code standing in for
    #: one. A verdict on a stand-in is not a verdict on the program.
    rule_subjects: list[RuleSubject] = Field(default_factory=list)
    #: Rule name to the author's account of the defect it shows, for each rule meant to fail.
    expected_failures: dict[CheckName, str] = Field(default_factory=dict)
    #: Points-to summaries the author added. Each replaces a function with a
    #: stand-in, so the verdicts depend on the summary being sound here.
    summaries: list[SummaryDirective] = Field(default_factory=list)
    #: The editor's account of each edit to the program's source. The verdicts
    #: are about the edited program. The report reads these as ``source_edits``.
    applied_edits: list[AppliedEdit] = Field(default_factory=list)
    #: The edited files, whole, by project-relative path. The report diffs these
    #: against the project.
    vfs: dict[str, str] = Field(default_factory=dict)
    #: What each file in ``vfs`` was edited from
    #: (:attr:`~composer.spec.source.munge.edit_store.StoredEdit.edited_from`).
    edited_from: dict[str, str | None] = Field(default_factory=dict)
    #: The rules the last verifying build listed in its ``.cvlr_rules`` section. Empty when no
    #: build listed them, which is also what a result cached before this field loads as.
    declared_rules: list[RuleName] = Field(default_factory=list)
    #: The conf settings the published harness was checked under. ``None`` on a result cached
    #: before they were recorded.
    settings: TunableConf | None = None
    final_link: str | None = None

    def property_checks(self) -> list[tuple[PropertyTitle, list[CheckName]]]:
        return [(m.property_title, list(m.rules)) for m in self.property_rules]

    def unestablished_parts(self) -> dict[PropertyTitle, str]:
        return {
            m.property_title: m.unestablished
            for m in self.property_rules
            if m.unestablished is not None
        }

    def rule_notes(self) -> dict[RuleName, RuleNote]:
        return {
            s.rule: RuleNote(family=s.family, indirect=_indirect(s)) for s in self.rule_subjects
        }

    @property
    def artifact_text(self) -> str:
        return self.harness

    @property
    def output_link(self) -> str | None:
        return self.final_link


def _indirect(subject: RuleSubject) -> StandIn | Lemma | None:
    match subject.indirect:
        case None:
            return None
        case Indirect(kind="stand_in", reason=reason):
            return StandIn(function=subject.function, reason=reason)
        case Indirect(reason=reason):
            return Lemma(function=subject.function, reason=reason)


class CvlrArtifactStore(ArtifactStore[HarnessModule, GeneratedHarness]):
    """Writes CVLR harnesses into the verified package, and everything else under ``certora/cvlr/``.

    ``package_dir`` is that package relative to the project root. In a workspace
    it is not the project root, and the harness still has to be written into the package.
    """

    def __init__(self, project_root: str | Path, package_dir: Path) -> None:
        super().__init__(
            project_root,
            "property_rules",
            deliverable_dir=CVLR_DELIVERABLE_DIR,
            internal_dir=CVLR_INTERNAL_DIR,
            report_dir=CVLR_REPORT_DIR,
        )
        self._package_dir = package_dir

    @override
    def _artifact_dir(self) -> Path:
        return ensure_dir(Path(self._project_root) / self._package_dir / SPECS_DIR)

    @override
    def _job_info_payload(
        self, summary: RunSummary, *, user_id: str, run_mode: str
    ) -> dict[str, object]:
        """Adds the prover-reported runtime to the shared manifest.

        Same field the autoprove store records. A manifest of model tokens alone
        cannot separate a run that spent its time in the prover from one that
        spent it in the model.
        """
        return {
            **super()._job_info_payload(summary, user_id=user_id, run_mode=run_mode),
            "prover_usage": summary.prover_usage_summary(),
        }

    def discard_harnesses(self, features: Collection[CargoFeature]) -> None:
        """Delete what an earlier run delivered for the units ``features`` select.

        Left behind, a unit that this run renames or gives up on would still build, with rules
        this run says nothing about.
        """
        modules = {p.name.split(".", 1)[0] for p in self._artifact_dir().glob("*.rs*")}
        for module in map(HarnessModule, sorted(modules)):
            if module.feature in features:
                self.discard_artifact(module)

    def declare_modules(self, modules: list[HarnessModule]) -> tuple[Path, ...]:
        """Write ``specs/mod.rs`` naming every unit (:func:`declare_modules`).

        Called once, before any unit stages a draft, so the file names every unit. Names are
        unique: component analysis rejects sibling components whose slugs collide.
        """
        return (declare_modules(self._artifact_dir(), modules),)


#: The module a skill run states its structural invariants in, compiled whenever the ``certora``
#: feature is on, so every unit's rules can assume them. The rules that prove them are a unit of
#: their own (:data:`composer.spec.cvlr.skill.INVARIANT_RULES`).
SHARED_INVARIANTS = "invariants"


def render_mod_rs(units: Sequence[HarnessModule], *, shared: Sequence[str] = ()) -> str:
    """The text of ``specs/mod.rs``: every unit's module behind its cargo feature, and each module
    in ``shared`` ungated.

    rustc does not read a module whose ``cfg`` is disabled, and that module does not enter
    dep-info: a missing file does not fail another unit's build, and one unit's draft does not
    rebuild another's. The units are never compiled together, so two ``impl Nondet for Foo`` do
    not collide (``E0119``). A shared module is compiled with every unit, so a trait impl it makes
    is one no unit may repeat.

    Raises :class:`ValueError` when a unit and a shared module have the same name.
    """
    if clashes := sorted({u.module for u in units} & set(shared)):
        raise ValueError(f"a unit module has the name of a shared module: {', '.join(clashes)}")
    declarations = "".join(f"pub mod {m};\n" for m in sorted(shared)) + "".join(
        f'#[cfg(feature = "{m.feature}")]\npub mod {m.module};\n'
        for m in sorted(units, key=lambda m: m.module)
    )
    header = (
        "//! The rules. One module per unit, each gated on its own cargo feature, so a\n"
        "//! build selects exactly one unit's rules.\n"
    )
    if shared:
        header += "//! The ungated modules are compiled with every unit.\n"
    return header + "\n" + declarations


def declare_modules(
    specs_dir: Path, units: Sequence[HarnessModule], *, shared: Sequence[str] = ()
) -> Path:
    """Write ``specs_dir/mod.rs`` (:func:`render_mod_rs`) and return its path."""
    mod_rs = specs_dir / "mod.rs"
    mod_rs.write_text(render_mod_rs(units, shared=shared))
    return mod_rs
