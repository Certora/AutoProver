import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

from composer.pipeline.ecosystem import EVM, main_instance
from composer.pipeline.run_mode import RunMode
from composer.pipeline.user_properties import (
    USER_PROPERTIES_ENV, PropertySuite, UserPropertiesGenerator, UserPropertyFile, user_property_set,
    verification_results_owners,
)
from composer.spec.source.harness import lift_unharnessed
from composer.spec.context import MainTarget
from composer.verification_results.model import VerificationResults
from tests.test_verification_results_check import valid
from composer.spec.types import SourceIdentifier
from composer.spec.system_model import SourceApplication


def _component(name: str, description: str = "What it does.") -> dict[str, str]:
    return {"name": name, "description": description}


def _prop(pid: str, group: str | None = None, description: str = "holds") -> dict[str, Any]:
    return {"id": pid, "description": description, **({"group": group} if group else {})}


ACCOUNTING = {
    "component": _component("Accounting", "Minting and burning shares."),
    "groups": [{"name": "Supply", "description": "The total supply."}],
    "properties": [
        {"id": "total_supply_matches_shares", "description": "totalSupply equals the sum of all shares.",
         "sort": "invariant", "group": "Supply"},
        {"id": "mint_rounding", "description": "Minting rounds against the user.",
         "source": "property_generator"},
    ],
}
EXITS = {
    "component": _component("Exits", "Withdrawing and redeeming."),
    "properties": [_prop("Withdraw-Is.Bounded")],
}
EMPTY = {"component": _component("Empty"), "properties": []}
FULL = {"imports": ["accounting.property-suite.json", "empty.property-suite.json", "exits.property-suite.json"]}


def _write(root: Path, name: str, data: dict[str, Any]) -> Path:
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data))
    return path


def _full(root: Path) -> Path:
    _write(root, "accounting.property-suite.json", ACCOUNTING)
    _write(root, "exits.property-suite.json", EXITS)
    _write(root, "empty.property-suite.json", EMPTY)
    return _write(root, "full.property-suite.json", FULL)


VAULT = MainTarget(SourceIdentifier("Vault"), "src/Vault.sol")
TOKEN = MainTarget(SourceIdentifier("Token"), "src/Token.sol")


def _set(suite: Path):
    return user_property_set(
        PropertySuite.load(suite), ecosystem="evm", mains=[VAULT], owners=None,
        run_mode=RunMode.COMPREHENSIVE,
    )


def test_each_file_that_defines_properties_is_a_component_of_the_main_contract(tmp_path: Path) -> None:
    ps = _set(_full(tmp_path))

    # A file that only imports is no component, and a component with no property is left out.
    assert [(c.name, c.unit_index, [p.title for p in c.properties]) for c in ps.property_components] == [
        ("Accounting", 0, ["total_supply_matches_shares", "mint_rounding"]),
        ("Exits", 1, ["Withdraw-Is.Bounded"]),
    ]
    # A property without a sort is a safety property.
    assert ps.property_components[1].properties[0].sort == "safety_property"


def test_the_set_rebuilds_the_units_the_driver_matches(tmp_path: Path) -> None:
    ps = _set(_full(tmp_path))
    app = ps.analyzed(SourceApplication)
    main = main_instance(lift_unharnessed(app), MainTarget(SourceIdentifier("Vault"), "src/Vault.sol"))
    units = EVM.units(main)

    assert [u.component.description for u in units] == ["Minting and burning shares.", "Withdrawing and redeeming."]
    paired = ps.match_units(units)
    assert [(u.display_name, len(props)) for u, props in paired] == [("Accounting", 2), ("Exits", 1)]


def test_a_component_keeps_its_file_and_its_properties_groups_and_sources(tmp_path: Path) -> None:
    suite = PropertySuite.load(_full(tmp_path))

    accounting = suite.components[0]
    assert accounting.file == (tmp_path / "accounting.property-suite.json").resolve()
    assert [(p.id, p.group, p.source) for p in accounting.properties] == [
        ("total_supply_matches_shares", "Supply", "user"), ("mint_rounding", None, "property_generator"),
    ]


@pytest.mark.parametrize(("data", "message"), [
    ({"component": _component("C"), "properties": [_prop("a"), _prop("a")]}, "more than once"),
    ({"component": _component("C"), "groups": [{"name": "g"}, {"name": "g"}]}, "more than once"),
    ({"properties": [_prop("a")]}, "names its component"),
    ({"component": _component(""), "properties": [_prop("a")]}, "at least 1 character"),
    ({"component": _component("C", ""), "properties": [_prop("a")]}, "at least 1 character"),
    ({"component": {"name": "C"}, "properties": [_prop("a")]}, "Field required"),
])
def test_a_file_must_be_well_formed(data: dict[str, Any], message: str) -> None:
    with pytest.raises(ValueError, match=message):
        UserPropertyFile.model_validate(data)


def test_a_file_that_only_imports_needs_no_component() -> None:
    assert UserPropertyFile.model_validate(FULL).component is None


def test_a_suite_is_the_components_of_its_file_and_of_every_file_it_imports(tmp_path: Path) -> None:
    _write(tmp_path, "common/base.property-suite.json", {"component": _component("Base"), "properties": [_prop("supply")]})
    _write(tmp_path, "common/shared.property-suite.json", {
        "component": _component("Shared"), "imports": ["base.property-suite.json"],
        "properties": [_prop("solvency")],
    })
    _write(tmp_path, "exits.property-suite.json", {
        "component": _component("Exits"), "imports": ["common/base.property-suite.json"],
        "properties": [_prop("exit")],
    })
    # The base file is reached along two paths: it counts once. A file that defines properties and
    # imports others is the component of its own properties only.
    suite = PropertySuite.load(_write(tmp_path, "all.property-suite.json", {
        "component": _component("Own"),
        "imports": ["common/shared.property-suite.json", "exits.property-suite.json"],
        "properties": [_prop("own")],
    }))

    assert [(c.component.name, [p.id for p in c.properties]) for c in suite.components] == [
        ("Own", ["own"]), ("Shared", ["solvency"]), ("Base", ["supply"]), ("Exits", ["exit"]),
    ]
    assert [p.id for p in suite.properties] == ["own", "solvency", "supply", "exit"]


def test_a_cycle_of_imports_is_an_error(tmp_path: Path) -> None:
    _write(tmp_path, "b.property-suite.json", {"imports": ["a.property-suite.json"]})
    a = _write(tmp_path, "a.property-suite.json", {"imports": ["b.property-suite.json"]})

    with pytest.raises(ValueError, match="cycle"):
        PropertySuite.load(a)


def test_an_id_two_files_define_is_an_error(tmp_path: Path) -> None:
    _write(tmp_path, "b.property-suite.json", {"component": _component("B"), "properties": [_prop("same", description="other")]})
    a = _write(tmp_path, "a.property-suite.json", {
        "component": _component("A"), "imports": ["b.property-suite.json"], "properties": [_prop("same")],
    })

    with pytest.raises(ValueError, match="'same' is defined in"):
        PropertySuite.load(a)


def test_a_component_two_files_name_is_an_error(tmp_path: Path) -> None:
    _write(tmp_path, "b.property-suite.json", {"component": _component("Same"), "properties": [_prop("b")]})
    a = _write(tmp_path, "a.property-suite.json", {
        "component": _component("Same"), "imports": ["b.property-suite.json"], "properties": [_prop("a")],
    })

    with pytest.raises(ValueError, match="component 'Same' is named in"):
        PropertySuite.load(a)


def test_generate_reads_the_file_the_environment_names(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _full(tmp_path / "certora")
    ctx = cast(Any, SimpleNamespace(
        run=SimpleNamespace(
            source=SimpleNamespace(project_root=str(tmp_path), mains=(VAULT,)),
            run_mode=RunMode.COMPREHENSIVE,
        ),
        ecosystem=EVM,
    ))

    monkeypatch.delenv(USER_PROPERTIES_ENV, raising=False)
    with pytest.raises(ValueError, match=USER_PROPERTIES_ENV):
        asyncio.run(UserPropertiesGenerator().generate(ctx))

    monkeypatch.setenv(USER_PROPERTIES_ENV, "certora/full.property-suite.json")
    ps = asyncio.run(UserPropertiesGenerator().generate(ctx))
    assert ps.mains == ["Vault"] and ps.ecosystem == "evm"
    assert ps.keys() == {
        ("Vault", "Accounting", "total_supply_matches_shares"),
        ("Vault", "Accounting", "mint_rounding"), ("Vault", "Exits", "Withdraw-Is.Bounded"),
    }


# -- several main contracts ----------------------------------------------------------------------

OWNERS: dict[Any, Any] = {
    "total_supply_matches_shares": "Vault", "mint_rounding": "cross",
    "Withdraw-Is.Bounded": "Token",
}


def test_several_mains_place_each_property_under_its_owner(tmp_path: Path) -> None:
    ps = user_property_set(
        PropertySuite.load(_full(tmp_path)), ecosystem="evm", mains=[VAULT, TOKEN],
        owners=OWNERS, run_mode=RunMode.EVALUATE,
    )

    assert ps.schema_version == 2 and ps.mains == ["Vault", "Token"]
    # Accounting has a property of Vault and one about both contracts: it is a component of
    # Vault and a cross unit.
    assert [(c.owner, c.name, c.unit_index, [p.title for p in c.properties])
            for c in ps.property_components] == [
        ("Vault", "Accounting", 0, ["total_supply_matches_shares"]),
        ("Token", "Exits", 0, ["Withdraw-Is.Bounded"]),
        ("cross", "Accounting", 0, ["mint_rounding"]),
    ]
    app = ps.analyzed(SourceApplication)
    assert [(c.solidity_identifier, [k.name for k in c.components])
            for c in app.contract_components] == [("Vault", ["Accounting"]), ("Token", ["Exits"])]


def test_several_mains_need_the_owners_of_the_results_file(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="needs a verification results file"):
        user_property_set(
            PropertySuite.load(_full(tmp_path)), ecosystem="evm", mains=[VAULT, TOKEN],
            owners=None, run_mode=RunMode.EVALUATE,
        )


def test_several_mains_need_every_property_owned(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="'mint_rounding' names no owner"):
        user_property_set(
            PropertySuite.load(_full(tmp_path)), ecosystem="evm", mains=[VAULT, TOKEN],
            owners={k: v for k, v in OWNERS.items() if k != "mint_rounding"},
            run_mode=RunMode.EVALUATE,
        )


def _results(owners: dict[str, str], mains: list[str]) -> VerificationResults:
    raw = valid()
    raw["run"]["main_contracts"] = mains
    raw["run"]["main_contract"] = mains[0]
    raw["properties"] = [{**raw["properties"][0], "id": pid, "owner": o} for pid, o in owners.items()]
    raw["findings"] = []
    return VerificationResults.model_validate(raw)


def test_the_results_file_names_each_owner_by_its_main() -> None:
    results = _results(
        {"a": "src/Vault.sol:Vault", "b": "cross", "c": "src/Token.sol:Token"},
        ["src/Vault.sol:Vault", "src/Token.sol:Token"],
    )
    assert verification_results_owners(results, [VAULT, TOKEN]) == {
        "a": "Vault", "b": "cross", "c": "Token",
    }


def test_the_results_file_is_for_the_runs_mains() -> None:
    results = _results({"a": "src/Vault.sol:Vault"}, ["src/Vault.sol:Vault", "src/Pool.sol:Pool"])
    with pytest.raises(ValueError, match="are for src/Vault.sol:Vault, src/Pool.sol:Pool"):
        verification_results_owners(results, [VAULT, TOKEN])


def test_the_results_file_names_owners_among_its_mains() -> None:
    results = _results(
        {"a": "src/Vault.sol:Vault", "b": "src/Pool.sol:Pool"},
        ["src/Vault.sol:Vault", "src/Token.sol:Token"],
    )
    with pytest.raises(ValueError, match="'b' is owned by src/Pool.sol:Pool"):
        verification_results_owners(results, [VAULT, TOKEN])
