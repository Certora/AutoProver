"""Runs of several main entities: the property set's schema 2, the units of every main and the
cross unit, the EVM cross unit, the command line, and the checks that keep several mains to the
runs and property sources that handle them.

Stubs throughout: no LLM, no DB, no backend wheel.
"""

import dataclasses
from contextlib import asynccontextmanager
from typing import Any

import pytest

import composer.pipeline.core as core
from composer.pipeline.cli import parse_main_contracts
from composer.pipeline.core import run_pipeline
from composer.pipeline.property_generators import PropertyGeneratorImpl
from composer.pipeline.property_set import PropertyRank, PropertySet, PropertySetComponent
from composer.pipeline.run_mode import RunMode
from composer.spec.context import MainTarget
from composer.spec.source.harness import lift_unharnessed
from composer.spec.system_model import (
    ContractInstance, CrossContractComponentInstance, CrossUnitHasNoContract,
)
from composer.spec.types import ComponentName, SourceIdentifier

from tests.test_pipeline_property_set import (
    ANALYZED, ECOSYSTEM, _CachingRun, _Drive,
)
from tests.test_pipeline_staged_formalizer import _Source, _prop
from tests.test_project_build import _APP

pytestmark = pytest.mark.asyncio

MAINS = ("Vault", "Token")
UNITS = {"Vault": ["deposits", "admin"], "Token": ["admin"]}


class _OwnedUnit:
    """The minimum ``FeatureUnit`` the driver touches, with its owner."""

    def __init__(self, owner: str, name: str, index: int):
        self.owner, self.display_name, self.unit_index, self.slug = owner, name, index, name

    def cache_material(self) -> str: return f"{self.owner}/{self.display_name}"
    def context_tag(self) -> dict: return {}
    def feature_json(self) -> dict: return {}


def _units_of(main: str) -> list[_OwnedUnit]:
    return [_OwnedUnit(main, name, i) for i, name in enumerate(UNITS[main])]


SEVERAL = dataclasses.replace(
    ECOSYSTEM,
    units=_units_of,  # type: ignore[arg-type]
    cross_unit=lambda mains, name, index: _OwnedUnit("cross", name, index),  # type: ignore[arg-type]
)


class _SeveralSource(_Source):
    mains = tuple(MainTarget(SourceIdentifier(m), f"src/{m}.sol") for m in MAINS)


def _component(owner: str | None, name: str, index: int, *titles: str) -> PropertySetComponent:
    return PropertySetComponent(
        name=name, unit_index=index, owner=owner, properties=[_prop(t) for t in titles],
    )


def _several_set(**update: Any) -> PropertySet:
    ps = PropertySet.of(
        ecosystem="evm", mains=[SourceIdentifier(m) for m in MAINS],
        run_mode=RunMode.PROPERTY_GENERATION, system_model=ANALYZED.model_dump(mode="json"),
        property_components=[
            _component("Vault", "deposits", 0, "v_dep"),
            _component("Vault", "admin", 1, "v_admin"),
            _component("Token", "admin", 0, "t_admin"),
            _component("cross", "Settlement", 0, "x_flow"),
            _component("cross", "Custody", 1, "x_custody"),
        ],
        ranking=[PropertyRank(component="admin", title="t_admin", owner="Token", rank=1)],
    )
    return ps.model_copy(update=update)


class _Generator(PropertyGeneratorImpl[Any]):
    several_mains = True

    def __init__(self, result: PropertySet) -> None:
        self.result = result

    async def generate(self, ctx): return self.result


class _OneMainGenerator(_Generator):
    several_mains = False


class _SeveralPrepared:
    """Records what the driver hands on; ``mains`` are the located mains, one per source main."""

    mains = MAINS

    async def prepare_formalization(self, _run):
        raise AssertionError("a run of several mains does not formalize")


async def _drive(
    monkeypatch, generator: _Generator | None, *, run_mode: RunMode = RunMode.PROPERTY_GENERATION,
    predefined: PropertySet | None = None,
) -> _Drive:
    d = _Drive()
    d.backend._prepared = _SeveralPrepared()  # type: ignore[assignment]

    async def never(*_a, **_kw):
        raise AssertionError("a run of several mains must not reach the native analysis or extraction")

    @asynccontextmanager
    async def fake_load(name, _unit_type):
        yield generator if name is not None else None

    monkeypatch.setattr(core, "run_component_analysis", never)
    monkeypatch.setattr(core, "_extract_all", never)
    monkeypatch.setattr(core, "load_property_generator", fake_load)

    run = _CachingRun()
    run.source = _SeveralSource()  # type: ignore[assignment]
    run.run_mode = run_mode  # type: ignore[misc]
    run.property_generator = "fake" if generator is not None else None  # type: ignore[misc]
    d.result = await run_pipeline(
        d.backend, run, max_bug_rounds=1, ecosystem=SEVERAL,  # type: ignore[arg-type]
        predefined=predefined,
    )
    return d


# -- the property set -------------------------------------------------------------------------


def test_a_set_of_one_main_is_schema_1_without_owners() -> None:
    ps = PropertySet.of(
        ecosystem="evm", mains=[SourceIdentifier("Vault")], run_mode=RunMode.COMPREHENSIVE,
        system_model={}, property_components=[_component("Vault", "deposits", 0, "a")],
        ranking=[PropertyRank(component="deposits", title="a", owner="Vault", rank=1)],
    )
    assert ps.schema_version == 1 and ps.contract_name == "Vault" and ps.mains is None
    assert ps.property_components[0].owner is None and ps.ranking is not None
    assert ps.ranking[0].owner is None
    assert ps.keys() == {("Vault", "deposits", "a")}


def test_a_set_of_several_mains_is_schema_2_with_owners() -> None:
    ps = _several_set()
    assert ps.schema_version == 2 and ps.mains == ["Vault", "Token"] and ps.contract_name is None
    assert ps.main_ids() == ["Vault", "Token"]
    assert ps.keys() == {
        ("Vault", "deposits", "v_dep"), ("Vault", "admin", "v_admin"),
        ("Token", "admin", "t_admin"), ("cross", "Settlement", "x_flow"),
        ("cross", "Custody", "x_custody"),
    }


def test_a_schema_2_set_round_trips() -> None:
    ps = _several_set()
    assert PropertySet.model_validate_json(ps.model_dump_json()) == ps


@pytest.mark.parametrize(("update", "message"), [
    ({"property_components": [_component("Other", "admin", 0, "a")]}, "'Other' is not one of"),
    ({"property_components": [_component(None, "admin", 0, "a")]}, "None is not one of"),
    ({"mains": ["Vault"]}, "lists several mains"),
    ({"mains": ["Vault", "Vault"]}, "more than once"),
    ({"contract_name": "Vault"}, "no contract_name"),
])
def test_a_schema_2_set_names_its_mains_and_owners(update: dict, message: str) -> None:
    raw = _several_set().model_dump(mode="json")
    raw.update({k: v.model_dump() if hasattr(v, "model_dump") else v for k, v in update.items()})
    if "property_components" in update:
        raw["property_components"] = [c.model_dump() for c in update["property_components"]]
        raw["ranking"] = None
    with pytest.raises(ValueError, match=message):
        PropertySet.model_validate(raw)


def test_a_schema_1_set_names_no_owners() -> None:
    with pytest.raises(ValueError, match="names no owners"):
        PropertySet(
            ecosystem="evm", contract_name="Vault", run_mode=RunMode.COMPREHENSIVE,
            system_model={}, property_components=[_component("Vault", "deposits", 0, "a")],
        )


def test_units_of_the_same_name_are_matched_by_owner() -> None:
    units = [
        *_units_of("Vault"), *_units_of("Token"),
        _OwnedUnit("cross", "Settlement", 0), _OwnedUnit("cross", "Custody", 1),
    ]
    paired = _several_set().match_units(units)  # type: ignore[arg-type]
    assert [(u.owner, u.display_name, [p.title for p in props]) for u, props in paired] == [
        ("Vault", "deposits", ["v_dep"]), ("Vault", "admin", ["v_admin"]),
        ("Token", "admin", ["t_admin"]), ("cross", "Settlement", ["x_flow"]),
        ("cross", "Custody", ["x_custody"]),
    ]


# -- the driver -------------------------------------------------------------------------------


async def test_a_generated_set_loads_the_units_of_every_main_and_a_cross_unit_per_name(monkeypatch):
    d = await _drive(monkeypatch, _Generator(_several_set()))

    recorded = d.backend.artifact_store.property_set
    assert recorded is not None and recorded.schema_version == 2
    assert recorded.mains == ["Vault", "Token"]
    assert [(c.owner, c.name) for c in recorded.property_components] == [
        ("Vault", "deposits"), ("Vault", "admin"), ("Token", "admin"),
        ("cross", "Settlement"), ("cross", "Custody"),
    ]
    assert recorded.ranking == _several_set().ranking


async def test_a_predefined_set_of_several_mains_loads_like_a_generated_one(monkeypatch):
    d = await _drive(monkeypatch, None, predefined=_several_set())
    recorded = d.backend.artifact_store.property_set
    assert recorded is not None and recorded.mains == ["Vault", "Token"]


async def test_a_set_for_other_mains_is_rejected(monkeypatch):
    with pytest.raises(ValueError, match="is for Vault, Pool, not Vault, Token"):
        await _drive(monkeypatch, _Generator(_several_set(mains=["Vault", "Pool"])))


async def test_several_mains_need_a_run_that_writes_no_specs(monkeypatch):
    with pytest.raises(ValueError, match="writes no specs"):
        await _drive(monkeypatch, _Generator(_several_set()), run_mode=RunMode.COMPREHENSIVE)


async def test_several_mains_need_a_property_source_that_supports_them(monkeypatch):
    with pytest.raises(ValueError, match="property generator that supports several mains"):
        await _drive(monkeypatch, None)


async def test_a_generator_for_one_main_rejects_several(monkeypatch):
    with pytest.raises(ValueError, match="handles one main entity"):
        await _drive(monkeypatch, _OneMainGenerator(_several_set()))


# -- the EVM cross unit -----------------------------------------------------------------------


def test_the_evm_cross_unit_belongs_to_no_one_contract() -> None:
    app = lift_unharnessed(_APP)
    unit = CrossContractComponentInstance.of(
        [ContractInstance(0, app), ContractInstance(1, app)], ComponentName("Settlement"), 1,
    )
    assert unit.owner == "cross"
    assert (unit.display_name, unit.unit_index) == ("Settlement", 1)
    assert "Vault, Token" in unit.component.description
    with pytest.raises(CrossUnitHasNoContract):
        unit.contract


def test_a_cross_unit_needs_several_mains() -> None:
    with pytest.raises(ValueError, match="several main contracts"):
        CrossContractComponentInstance.of([], ComponentName("Settlement"), 0)


# -- the command line -------------------------------------------------------------------------


def test_one_main_contract_on_the_command_line() -> None:
    assert parse_main_contracts("src/Vault.sol:Vault") == [("src/Vault.sol", "Vault")]


def test_several_main_contracts_on_the_command_line() -> None:
    assert parse_main_contracts("src/Vault.sol:Vault, src/Token.sol:Token") == [
        ("src/Vault.sol", "Vault"), ("src/Token.sol", "Token"),
    ]


@pytest.mark.parametrize("arg", ["src/Vault.sol", "src/Vault.sol:Vault,", ":Vault"])
def test_a_main_contract_is_path_and_name(arg: str) -> None:
    with pytest.raises(ValueError, match="is not path:Name"):
        parse_main_contracts(arg)


def test_an_external_mode_for_one_main_rejects_several() -> None:
    class _OneMainMode:
        several_mains = False

    with pytest.raises(ValueError, match="evaluate mode implementation .* handles one main"):
        core._check_several_mains(  # type: ignore[arg-type]
            RunMode.EVALUATE, _Generator(_several_set()), None, _OneMainMode(),
        )
