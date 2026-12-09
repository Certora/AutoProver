"""A run's resolved property set: the analyzed system model and the per-component properties
handed to formalization.

The whole system model is kept, not a per-component slice, because a unit is a view into it:
EVM's ``ContractComponentInstance`` reads its siblings, interactions and parent contract through
the application. Restoring the model and re-enumerating its units rebuilds the same units.

A set of one main entity is schema 1 and names it in ``contract_name``. A set of several is
schema 2: it lists them in ``mains``, and each component and ranking entry names its ``owner``,
one of the mains or ``cross`` for the properties about several of them together. Schema 2 is
written only for several mains, so a reader of schema 1 keeps reading every set of one.

The set does not pin the source code. Units are matched by name and index only, so a set replayed
against changed sources applies its properties to the changed code without notice; replay it
against the commit that wrote it.
"""

from pathlib import Path
from typing import Any, Literal

from collections.abc import Collection, Sequence

from pydantic import BaseModel, Field, ValidationError, model_validator

from composer.pipeline.ecosystem import ChainTag
from composer.pipeline.run_mode import RunMode
from composer.spec.system_model import BaseApplication, FeatureUnit
from composer.spec.types import (
    CROSS_OWNER, ComponentName, CrossOwner, PropertyFormulation, PropertyTitle, SourceIdentifier,
)

type Owner = SourceIdentifier | CrossOwner
#: A property's identity in a set: its owner, its component and its title.
type OwnedPropertyKey = tuple[Owner, ComponentName, PropertyTitle]


class PropertySetComponent(BaseModel):
    """One unit's identity among the rebuilt units, and its final properties."""
    name: ComponentName
    unit_index: int
    #: The unit's owner (``FeatureUnit.owner``). Schema 2 only; in schema 1 it is the set's
    #: one main.
    owner: Owner | None = None
    properties: list[PropertyFormulation]


class PropertyRank(BaseModel):
    """A property's place in its set's importance ranking."""
    component: ComponentName
    title: PropertyTitle
    #: The owner of the property's component. Schema 2 only, as for components.
    owner: Owner | None = None
    #: 1 is the most important.
    rank: int = Field(ge=1)


class PropertySet(BaseModel):
    schema_version: Literal[1, 2] = 1
    ecosystem: ChainTag
    #: The one main entity of a schema 1 set.
    contract_name: SourceIdentifier | None = None
    #: The main entities of a schema 2 set, at least two, each once.
    mains: list[SourceIdentifier] | None = None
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

    @model_validator(mode="after")
    def _schema_fits(self) -> "PropertySet":
        """Schema 1 names one main and no owners; schema 2 lists several mains and an owner
        for every component and ranking entry."""
        owners = [c.owner for c in self.property_components] + [r.owner for r in self.ranking or []]
        if self.schema_version == 1:
            if self.contract_name is None or self.mains is not None:
                raise ValueError("a schema 1 property set names contract_name and no mains")
            if any(o is not None for o in owners):
                raise ValueError("a schema 1 property set names no owners")
            return self
        if self.contract_name is not None or self.mains is None or len(self.mains) < 2:
            raise ValueError("a schema 2 property set lists several mains and no contract_name")
        if len(set(self.mains)) != len(self.mains):
            raise ValueError(f"the property set lists a main more than once: {self.mains}")
        allowed: set[Owner | None] = {*self.mains, CROSS_OWNER}
        for o in owners:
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
            key = (self._owner(r.owner), r.component, r.title)
            if key not in keys:
                raise ValueError(
                    f"the ranking names {r.title!r} of {r.component!r}, which the set does not hold"
                )
            if key in seen:
                raise ValueError(f"the ranking names {r.title!r} of {r.component!r} more than once")
            seen.add(key)
        return self

    @staticmethod
    def of(
        *, ecosystem: ChainTag, mains: Sequence[SourceIdentifier], run_mode: RunMode,
        system_model: dict[str, Any], property_components: list[PropertySetComponent],
        ranking: list[PropertyRank] | None,
    ) -> "PropertySet":
        """The set of a run of ``mains``: schema 1 for one main, schema 2 for several. The
        components and ranking entries name their owners; a schema 1 set leaves them out."""
        if len(mains) == 1:
            return PropertySet(
                ecosystem=ecosystem, contract_name=mains[0], run_mode=run_mode,
                system_model=system_model,
                property_components=[c.model_copy(update={"owner": None}) for c in property_components],
                ranking=None if ranking is None else [
                    r.model_copy(update={"owner": None}) for r in ranking
                ],
            )
        return PropertySet(
            schema_version=2, ecosystem=ecosystem, mains=list(mains), run_mode=run_mode,
            system_model=system_model, property_components=property_components, ranking=ranking,
        )

    def main_ids(self) -> list[SourceIdentifier]:
        """The set's main entities: ``mains``, or the one ``contract_name``."""
        if self.mains is not None:
            return list(self.mains)
        assert self.contract_name is not None, "checked by _schema_fits"
        return [self.contract_name]

    def _owner(self, owner: Owner | None) -> Owner:
        """``owner``, or the one main of a schema 1 set, which names no owners."""
        if owner is not None:
            return owner
        [main] = self.main_ids()
        return main

    def keys(self) -> set[OwnedPropertyKey]:
        """The ``(owner, component, title)`` of every property in the set."""
        return {
            (self._owner(c.owner), c.name, p.title)
            for c in self.property_components for p in c.properties
        }

    def ranking_of(self, keys: Collection[OwnedPropertyKey]) -> list[PropertyRank] | None:
        """This set's ranking restricted to ``keys``, for a set that holds only those properties;
        ``None`` when this set is unranked."""
        if self.ranking is None:
            return None
        return [r for r in self.ranking if (self._owner(r.owner), r.component, r.title) in keys]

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

    def analyzed[App: BaseApplication](self, ty: type[App]) -> App:
        return ty.model_validate(self.system_model)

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
            key = (self._owner(c.owner), c.name)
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
            paired.append((unit, c.properties))
        return paired
