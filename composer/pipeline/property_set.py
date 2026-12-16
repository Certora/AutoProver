"""A run's resolved property set: the analyzed system model and the per-component properties
handed to formalization.

The whole system model is kept, not a per-component slice, because a unit is a view into it:
EVM's ``ContractComponentInstance`` reads its siblings, interactions and parent contract through
the application. Restoring the model and re-enumerating its units rebuilds the same units.

The set lists the run's main entities in ``mains``, and each component and ranking entry names
its ``owner``: one of the mains, or ``cross`` for the properties about several of them together.
A schema 1 file names one main in ``contract_name`` and no owners; it is read as a set of that
main, which owns every component.

Units are matched by name and index only, so a set replayed against changed sources applies its
properties to the changed code. The set records the target's commit, and a replay warns when the
checkout has moved past it (:meth:`PropertySet.check_target`). A warning rather than a refusal: the
analysis may still describe a checkout whose new commit touched other code, and a set refused on
every unrelated commit would be rewritten reflexively, which is how a stale one gets blessed.
"""

import logging
import subprocess
from pathlib import Path
from typing import Annotated, Any, Literal

from collections.abc import Collection, Mapping

from pydantic import BaseModel, Field, ValidationError, model_validator

from composer.pipeline.ecosystem import ChainTag
from composer.pipeline.run_mode import RunMode
from composer.spec.solana.model import SolanaApplication
from composer.spec.soroban.model import SorobanApplication
from composer.spec.system_model import BaseApplication, FeatureUnit, SourceApplication
from composer.spec.types import (
    CROSS_OWNER, ComponentName, CrossOwner, PropertyFormulation, PropertyTitle,
    ScopedPropertyFormulation, SourceIdentifier,
)

_log = logging.getLogger(__name__)

#: A property as the set holds it. A prioritized run's narrowed property keeps its ``checked_at``:
#: replayed without it, the property would be checked at every entry point it names, a wider claim
#: than the run that wrote the set made.
type RecordedProperty = Annotated[
    ScopedPropertyFormulation | PropertyFormulation, Field(union_mode="left_to_right")
]

type Owner = SourceIdentifier | CrossOwner
#: A property's identity in a set: its owner, its component and its title.
type OwnedPropertyKey = tuple[Owner, ComponentName, PropertyTitle]


class PropertySetComponent(BaseModel):
    """One unit's identity among the rebuilt units, and its final properties."""
    name: ComponentName
    unit_index: int
    #: The unit's owner (``FeatureUnit.owner``).
    owner: Owner
    properties: list[RecordedProperty]


class PropertyRank(BaseModel):
    """A property's place in its set's importance ranking."""
    component: ComponentName
    title: PropertyTitle
    #: The owner of the property's component.
    owner: Owner
    #: 1 is the most important.
    rank: int = Field(ge=1)


class PropertySet(BaseModel):
    schema_version: Literal[2] = 2
    ecosystem: ChainTag
    #: The run's main entities, at least one, each once.
    mains: list[SourceIdentifier] = Field(min_length=1)
    #: The mode of the run that wrote the set. A prioritized set holds only the chosen focus.
    run_mode: RunMode
    #: The analyzed model (``Ecosystem.system_model``), dumped with ``model_dump(mode="json")``.
    system_model: dict[str, Any]
    #: The batches handed to formalization, in order — after the post-inference plugins and, in a
    #: prioritized run, after the focus was chosen.
    property_components: list[PropertySetComponent]
    #: The importance ranking of the set's properties, from a property generator that ranks them;
    #: ``None`` when the set is unranked. Every entry names a property of the set, at most once.
    #: A ranking may leave properties out, and its ranks may have gaps.
    ranking: list[PropertyRank] | None = None
    #: The target checkout's commit when the set was written; ``None`` when the target is not a git
    #: checkout.
    target_commit: str | None = None

    @model_validator(mode="before")
    @classmethod
    def _from_schema_1(cls, data: object) -> object:
        """A schema 1 set, which names its one main in ``contract_name`` and no owners, as a set
        of that main that owns every component and ranking entry."""
        if not isinstance(data, Mapping) or "mains" in data:
            return data
        main: object = data.get("contract_name")
        raw: dict[str, object] = {k: v for k, v in data.items() if k != "contract_name"}
        components: object = data.get("property_components")
        ranking: object = data.get("ranking")
        return {
            **raw, "schema_version": 2, "mains": [main],
            "property_components": _owned(components, main),
            "ranking": None if ranking is None else _owned(ranking, main),
        }

    @model_validator(mode="after")
    def _owners_are_mains(self) -> "PropertySet":
        if len(set(self.mains)) != len(self.mains):
            raise ValueError(f"the property set lists a main more than once: {self.mains}")
        allowed: set[Owner] = {*self.mains, CROSS_OWNER}
        for o in [c.owner for c in self.property_components] + [r.owner for r in self.ranking or []]:
            if o not in allowed:
                raise ValueError(f"owner {o!r} is not one of the set's mains {self.mains} nor "
                                 f"{CROSS_OWNER!r}")
        return self

    @model_validator(mode="after")
    def _ranking_names_the_set_properties(self) -> "PropertySet":
        if self.ranking is None:
            return self
        keys = self.keys()
        seen: set[OwnedPropertyKey] = set()
        for r in self.ranking:
            key = (r.owner, r.component, r.title)
            if key not in keys:
                raise ValueError(
                    f"the ranking names {r.title!r} of {r.component!r}, which the set does not hold"
                )
            if key in seen:
                raise ValueError(f"the ranking names {r.title!r} of {r.component!r} more than once")
            seen.add(key)
        return self

    def keys(self) -> set[OwnedPropertyKey]:
        """The ``(owner, component, title)`` of every property in the set."""
        return {(c.owner, c.name, p.title) for c in self.property_components for p in c.properties}

    def ranking_of(self, keys: Collection[OwnedPropertyKey]) -> list[PropertyRank] | None:
        """This set's ranking restricted to ``keys``, for a set that holds only those properties;
        ``None`` when this set is unranked."""
        if self.ranking is None:
            return None
        return [r for r in self.ranking if (r.owner, r.component, r.title) in keys]

    @staticmethod
    def load(path: Path) -> "PropertySet":
        try:
            return PropertySet.model_validate_json(path.read_text())
        except ValidationError as e:
            raise ValueError(f"invalid property set {path}: {e}") from e

    def loadable_in(self, run_mode: RunMode) -> bool:
        """Whether a run in ``run_mode`` may load this set. A comprehensive, an evaluate and a
        property-generation set are the same thing: every inferred property of every component.
        A prioritized set holds only the chosen focus, so it loads only into a prioritized run."""
        if self.run_mode is run_mode:
            return True
        unranked = {RunMode.COMPREHENSIVE, RunMode.EVALUATE, RunMode.PROPERTY_GENERATION}
        return self.run_mode in unranked and run_mode in unranked

    def check_target(self, project_root: Path) -> None:
        """Warn when ``project_root`` is a checkout at a commit other than the one the set was
        written at."""
        if self.target_commit is None:
            return
        head = git_head(project_root)
        if head is None or head == self.target_commit:
            return
        _log.warning(
            "the property set was written at %s but %s is at %s; its analysis may no longer "
            "describe this source",
            self.target_commit[:12], project_root, head[:12],
        )

    def analyzed[App: BaseApplication](self, ty: type[App]) -> App:
        return ty.model_validate(self.system_model)

    def component_entry_points(self) -> dict[tuple[Owner, ComponentName], list[str]]:
        """The entry points each component of each main covers, as the analysis named them: the
        external functions of an EVM contract component, the instructions of a Solana program
        component, the functions of a Soroban contract component. Every component of a main is
        listed, not only those in ``property_components``."""
        match self.ecosystem:
            case "evm":
                evm = self.analyzed(SourceApplication)
                return {(c.solidity_identifier, comp.name): comp.external_entry_points
                        for c in evm.contract_components if c.solidity_identifier in self.mains
                        for comp in c.components}
            case "solana":
                solana = self.analyzed(SolanaApplication)
                return {(p.program_identifier, comp.name): comp.instructions
                        for p in solana.programs if p.program_identifier in self.mains
                        for comp in p.components}
            case "soroban":
                soroban = self.analyzed(SorobanApplication)
                return {(c.contract_identifier, comp.name): comp.functions
                        for c in soroban.contracts if c.contract_identifier in self.mains
                        for comp in c.components}

    def match_units[U: FeatureUnit](
        self, units: list[U]
    ) -> list[tuple[U, list[PropertyFormulation]]]:
        """Pair each recorded component with the rebuilt unit of the same owner, name and index.

        Any disagreement is fatal: a component formalized against the wrong unit, or silently
        dropped, would make the run's CVL incomparable with the run that wrote the file."""
        by_name: dict[tuple[Owner, str], U] = {}
        ambiguous: set[tuple[Owner, str]] = set()
        for u in units:
            key = (u.owner, u.display_name)
            if key in by_name:
                ambiguous.add(key)
            by_name[key] = u
        paired: list[tuple[U, list[PropertyFormulation]]] = []
        for c in self.property_components:
            key = (c.owner, c.name)
            if key in ambiguous:
                raise ValueError(f"property set component {c.name!r} matches several units")
            unit = by_name.get(key)
            if unit is None:
                raise ValueError(
                    f"property set component {c.name!r} of {key[0]!r} matches no unit "
                    f"(available: {sorted(f'{o}: {n}' for o, n in by_name)})"
                )
            if unit.unit_index != c.unit_index:
                raise ValueError(
                    f"property set component {c.name!r} has unit index {c.unit_index}, "
                    f"but the rebuilt unit has {unit.unit_index}"
                )
            paired.append((unit, [*c.properties]))
        return paired


def git_head(project_root: Path) -> str | None:
    """The checkout's commit, or ``None`` when it is not a git checkout or git is unavailable."""
    try:
        out = subprocess.run(
            ["git", "-C", str(project_root), "rev-parse", "HEAD"],
            capture_output=True, text=True, timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return (out.stdout.strip() or None) if out.returncode == 0 else None


def _owned(entries: object, main: object) -> object:
    """``entries`` (a schema 1 list of components or ranking entries) with ``main`` as the owner of
    each; anything else as it is, for the model to reject."""
    if not isinstance(entries, list):
        return entries
    return [{**e, "owner": main} if isinstance(e, Mapping) else e for e in entries]
