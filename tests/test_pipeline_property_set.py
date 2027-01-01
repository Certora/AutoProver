"""The run's property set: written by every run, and read back in place of system analysis and
property extraction (``--predefined-properties``).

The contract under test is the round trip — feeding a run's own property set back yields the
formalization input (units + properties) and report input that run had — plus the stop that ends
a run once its property set is written (``--stop-after-properties``).

Stubs throughout — no LLM, no DB, no backend wheel.
"""

import asyncio
import dataclasses
import json
import subprocess
from pathlib import Path

import pytest
from pydantic import BaseModel

import composer.pipeline.core as core
from composer.pipeline.core import run_pipeline
from composer.pipeline.ecosystem import EVM, main_instance
from composer.pipeline.modes import ModeSupport
from composer.pipeline.ptypes import GaveUp
from composer.pipeline.property_set import (
    PropertyRank, PropertySet, PropertySetComponent, git_head,
)
from composer.pipeline.run_mode import RunMode
from composer.spec.context import MainTarget
from composer.spec.source.report.collect import Abandoned
from composer.spec.source.report.schema import RunScopedProperty
from composer.spec.types import (
    PropertyFormulation, PropertyTitle, ScopedPropertyFormulation, SourceIdentifier,
)
from composer.spec.source.harness import (
    HarnessDef, HarnessedContract, SystemDescriptionHarnessed, lift_harnessed,
)
from composer.spec.system_model import (
    ComponentInteraction, ContractComponent, ExternalDependency, SourceApplication,
    SourceExplicitContract, SourceExternalActor,
)

from tests.test_evaluate_mode import _EntryPoint, _Impl, _install, _loader_for
from tests.test_pipeline_staged_formalizer import (
    _Backend, _Cache, _Env, _FeatCtx, _Formalizer, _Prepared, _Run, _Store, _Unit, _prop,
)

pytestmark = pytest.mark.asyncio

UNITS = {"deposits": ["a", "b"], "admin": ["c"]}


class _Model(BaseModel):
    """Stands in for the ecosystem's analyzed model; only its JSON round trip matters."""
    application_type: str
    components: list[str]


ANALYZED = _Model(application_type="vault", components=list(UNITS))


class _RecStore(_Store):
    def __init__(self):
        self.property_set: PropertySet | None = None
        self.reports: list = []

    def write_property_set(self, property_set, **_kw):
        self.property_set = property_set
        return "property_set.json"

    def write_report(self, report): self.reports.append(report)


class _ReportingFormalizer(_Formalizer):
    """Enough formalizer for the driver to reach the report call."""

    async def source_edits(self, _outcomes, _run): return []
    def build_environment(self): return None


class _RecPrepared(_Prepared):
    def __init__(self, formalizer):
        super().__init__(formalizer)
        self.prepared_formalization = False
        self.prepared_external_mode = False

    async def prepare_formalization(self, run):
        self.prepared_formalization = True
        return await super().prepare_formalization(run)

    async def prepare_external_mode(self, run, *, build):
        self.prepared_external_mode = True
        return ModeSupport()


class _RecBackend(_Backend):
    def __init__(self, prepared):
        super().__init__(prepared)
        self.artifact_store = _RecStore()
        self.analyzed: object = None

    async def prepare_system(self, analyzed, run, preflight):
        self.analyzed = analyzed
        return await super().prepare_system(analyzed, run, preflight)


class _ReportingEnv(_Env):
    def llm_lite(self): return None


class _CachingRun(_Run):
    """A run whose root context opens awaitable children, as the property-set loader needs,
    and whose env reaches the report call."""
    ctx = _Cache()  # type: ignore[assignment]
    env = _ReportingEnv()  # type: ignore[assignment]


def _units() -> list[_Unit]:
    return [_Unit(name, i) for i, name in enumerate(UNITS)]


#: EVM, but enumerating stub units and validating the stub model.
ECOSYSTEM = dataclasses.replace(EVM, system_model=_Model, units=lambda _main: _units())  # type: ignore[arg-type]


class _Drive:
    def __init__(self, formalizer: _ReportingFormalizer | None = None):
        self.formalizer = formalizer or _ReportingFormalizer()
        self.prepared = _RecPrepared(self.formalizer)
        self.backend = _RecBackend(self.prepared)
        self.report_components: list | None = None
        self.run_scoped: list[RunScopedProperty] = []
        self.result = None


async def _drive(
    monkeypatch, *,
    predefined: PropertySet | None = None,
    stop_after_properties: bool = False,
    run_mode: RunMode = RunMode.COMPREHENSIVE,
    interactive: bool = False,
    drive: _Drive | None = None,
) -> _Drive:
    """``drive`` lets a test that expects the run to raise still inspect the stubs."""
    d = drive or _Drive()

    async def fake_analysis(*_a, **_kw): return ANALYZED

    async def fake_extract_all(*_a, **_kw):
        return core.ExtractionResult(
            [
                core._Batch(u, [_prop(t) for t in UNITS[u.display_name]], _FeatCtx())  # type: ignore[arg-type]
                for u in _units()
            ],
            [],
        )

    async def fake_report(*_a, components, run_scoped, **_kw):
        d.report_components = components
        d.run_scoped = run_scoped
        return object()

    async def never(*_a, **_kw):
        raise AssertionError("a predefined property set must not reach analysis or extraction")

    async def no_ranking(**_kw):
        raise AssertionError("a predefined property set must not be re-ranked")

    if predefined is None:
        monkeypatch.setattr(core, "run_component_analysis", fake_analysis)
        monkeypatch.setattr(core, "_extract_all", fake_extract_all)
    else:
        monkeypatch.setattr(core, "run_component_analysis", never)
        monkeypatch.setattr(core, "_extract_all", never)
        monkeypatch.setattr(core, "rank_properties", no_ranking)
    monkeypatch.setattr(core, "build_report", fake_report)

    run = _CachingRun()
    run.run_mode = run_mode  # type: ignore[misc]
    d.result = await run_pipeline(
        d.backend, run, max_bug_rounds=1, ecosystem=ECOSYSTEM,  # type: ignore[arg-type]
        interactive=interactive, predefined=predefined,
        stop_after_properties=stop_after_properties,
    )
    return d


def _report_input(d: _Drive) -> list[tuple[str, list[str]]]:
    assert d.report_components is not None
    return [(c.name, [p.title for p in c.props]) for c in d.report_components]


async def _recorded(monkeypatch, tmp_path: Path) -> tuple[_Drive, PropertySet]:
    """A normal run, and its property set as read back from disk."""
    d = await _drive(monkeypatch)
    written = d.backend.artifact_store.property_set
    assert written is not None
    path = tmp_path / "property_set.json"
    path.write_text(written.model_dump_json())
    return d, PropertySet.load(path)


async def test_a_normal_run_records_what_it_formalizes(monkeypatch, tmp_path):
    d, ps = await _recorded(monkeypatch, tmp_path)

    assert ps.ecosystem == "evm"
    assert ps.mains == ["Vault"]
    assert ps.run_mode is RunMode.COMPREHENSIVE
    assert ps.system_model == ANALYZED.model_dump(mode="json")
    assert [(c.name, c.unit_index, [p.title for p in c.properties]) for c in ps.property_components] == [
        ("deposits", 0, ["a", "b"]), ("admin", 1, ["c"]),
    ]
    assert sorted(d.formalizer.calls) == [("formalize:admin", ["c"]), ("formalize:deposits", ["a", "b"])]


async def test_a_recorded_set_reproduces_the_run_s_formalization_and_report_input(monkeypatch, tmp_path):
    original, ps = await _recorded(monkeypatch, tmp_path)

    replay = await _drive(monkeypatch, predefined=ps)

    assert replay.backend.analyzed == ANALYZED
    assert sorted(replay.formalizer.calls) == sorted(original.formalizer.calls)
    assert _report_input(replay) == _report_input(original)
    # The replay records the same set again, so a set survives any number of round trips.
    assert replay.backend.artifact_store.property_set == ps


async def test_a_prioritized_set_is_not_re_ranked(monkeypatch, tmp_path):
    _, ps = await _recorded(monkeypatch, tmp_path)
    # What a prioritized run records: its single focus batch.
    focus = ps.model_copy(update={
        "run_mode": RunMode.PRIORITIZED, "property_components": ps.property_components[:1],
    })

    replay = await _drive(monkeypatch, predefined=focus, run_mode=RunMode.PRIORITIZED)

    assert replay.formalizer.calls == [("formalize:deposits", ["a", "b"])]


@pytest.mark.parametrize(
    "written, loaded",
    [
        (RunMode.COMPREHENSIVE, RunMode.PRIORITIZED),
        (RunMode.PRIORITIZED, RunMode.COMPREHENSIVE),
        (RunMode.PRIORITIZED, RunMode.EVALUATE),
        (RunMode.EVALUATE, RunMode.PRIORITIZED),
    ],
    ids=[
        "comprehensive-into-prioritized", "prioritized-into-comprehensive",
        "prioritized-into-evaluate", "evaluate-into-prioritized",
    ],
)
async def test_a_set_from_another_run_mode_is_rejected(monkeypatch, tmp_path, written, loaded):
    _, ps = await _recorded(monkeypatch, tmp_path)
    _install(monkeypatch, _EntryPoint("evaluate", _loader_for(_Impl(), [])))
    with pytest.raises(ValueError, match=f"written by a {written.value} run"):
        await _drive(
            monkeypatch, predefined=ps.model_copy(update={"run_mode": written}), run_mode=loaded,
        )


async def test_an_evaluate_run_records_the_set_it_hands_to_the_mode(monkeypatch):
    impl = _Impl()
    _install(monkeypatch, _EntryPoint("evaluate", _loader_for(impl, [])))

    d = await _drive(monkeypatch, run_mode=RunMode.EVALUATE)

    ps = d.backend.artifact_store.property_set
    assert ps is not None and ps.run_mode is RunMode.EVALUATE
    [ctx] = impl.seen
    assert [(c.name, [p.title for p in c.properties]) for c in ps.property_components] == [
        (b.feat.display_name, [p.title for p in b.props]) for b in ctx.batches
    ]
    assert not d.prepared.prepared_formalization


@pytest.mark.parametrize(
    "written", [RunMode.COMPREHENSIVE, RunMode.EVALUATE], ids=["comprehensive", "evaluate"],
)
async def test_an_evaluate_run_hands_a_predefined_set_to_the_mode(monkeypatch, tmp_path, written):
    _, ps = await _recorded(monkeypatch, tmp_path)
    impl = _Impl()
    _install(monkeypatch, _EntryPoint("evaluate", _loader_for(impl, [])))

    d = await _drive(
        monkeypatch, predefined=ps.model_copy(update={"run_mode": written}),
        run_mode=RunMode.EVALUATE,
    )

    [ctx] = impl.seen
    assert [(b.feat.display_name, [p.title for p in b.props]) for b in ctx.batches] == [
        ("deposits", ["a", "b"]), ("admin", ["c"]),
    ]
    assert list(ctx.extraction_failures) == []
    assert d.prepared.prepared_external_mode


async def test_an_evaluate_run_stopped_after_the_properties_never_reaches_the_mode(monkeypatch):
    impl = _Impl()
    _install(monkeypatch, _EntryPoint("evaluate", _loader_for(impl, [])))

    d = await _drive(monkeypatch, run_mode=RunMode.EVALUATE, stop_after_properties=True)

    assert d.backend.artifact_store.property_set is not None
    assert impl.seen == []
    assert not d.prepared.prepared_external_mode and not d.prepared.prepared_formalization
    assert d.backend.artifact_store.reports == []
    assert d.result is not None and (d.result.n_components, d.result.n_properties) == (2, 3)


@pytest.mark.parametrize("predefined", [False, True], ids=["inferred", "predefined"])
async def test_stop_after_properties_ends_the_run_once_the_set_is_written(
    monkeypatch, tmp_path, predefined: bool,
):
    ps = (await _recorded(monkeypatch, tmp_path))[1] if predefined else None

    d = await _drive(monkeypatch, predefined=ps, stop_after_properties=True)

    assert d.backend.artifact_store.property_set is not None
    assert not d.prepared.prepared_formalization
    assert d.formalizer.calls == []
    assert d.report_components is None
    assert d.result is not None
    assert (d.result.n_components, d.result.n_properties) == (2, 3)
    assert d.result.failures == [] and not d.result.all_failed


async def test_a_predefined_set_cannot_be_refined_interactively(monkeypatch, tmp_path):
    _, ps = await _recorded(monkeypatch, tmp_path)
    with pytest.raises(ValueError, match="interactively"):
        await _drive(monkeypatch, predefined=ps, interactive=True)


async def test_a_predefined_set_for_another_contract_is_rejected(monkeypatch, tmp_path):
    _, ps = await _recorded(monkeypatch, tmp_path)
    with pytest.raises(ValueError, match="is for Other, not Vault"):
        await _drive(monkeypatch, predefined=ps.model_copy(update={"mains": ["Other"]}))


async def test_a_set_that_does_not_match_the_units_fails_before_the_setup_starts(monkeypatch, tmp_path):
    _, ps = await _recorded(monkeypatch, tmp_path)
    renamed = ps.model_copy(update={"property_components": [
        ps.property_components[0].model_copy(update={"name": "gone"}), *ps.property_components[1:],
    ]})
    d = _Drive()
    with pytest.raises(ValueError, match="'gone' of 'Vault' matches no unit"):
        await _drive(monkeypatch, predefined=renamed, drive=d)
    await asyncio.sleep(0.01)  # an orphaned setup task would get to run here
    assert not d.prepared.prepared_formalization


async def test_the_set_is_written_before_a_formalization_setup_failure(monkeypatch):
    async def broken_setup(self, run):
        raise RuntimeError("autosetup failed")

    monkeypatch.setattr(_RecPrepared, "prepare_formalization", broken_setup)
    d = _Drive()
    with pytest.raises(RuntimeError, match="autosetup failed"):
        await _drive(monkeypatch, drive=d)
    assert d.backend.artifact_store.property_set is not None
    assert [c.name for c in d.backend.artifact_store.property_set.property_components] == [
        "deposits", "admin",
    ]


def _set(*components: tuple[str, int]) -> PropertySet:
    return PropertySet(
        ecosystem="evm", mains=["Vault"], run_mode=RunMode.COMPREHENSIVE, system_model={},
        property_components=[
            PropertySetComponent(name=n, unit_index=i, owner="Vault", properties=[_prop("p")])
            for n, i in components
        ],
    )


def test_a_ranking_names_only_properties_of_the_set():
    ranked = _set(("deposits", 0), ("admin", 1)).model_copy(update={"ranking": [
        PropertyRank(component="admin", title="p", owner="Vault", rank=1),
    ]})
    assert PropertySet.model_validate(ranked.model_dump()).ranking == ranked.ranking
    assert ranked.ranking_of({("Vault", "deposits", "p")}) == []


@pytest.mark.parametrize(
    "ranking, match",
    [
        ([("gone", "p")], "does not hold"),
        ([("admin", "q")], "does not hold"),
        ([("admin", "p"), ("admin", "p")], "more than once"),
    ],
    ids=["unknown-component", "unknown-title", "duplicate"],
)
def test_a_ranking_of_other_properties_is_rejected(ranking, match):
    data = _set(("admin", 1)).model_dump()
    data["ranking"] = [
        {"component": c, "title": t, "owner": "Vault", "rank": i + 1} for i, (c, t) in enumerate(ranking)
    ]
    with pytest.raises(ValueError, match=match):
        PropertySet.model_validate(data)


def test_a_set_without_a_ranking_loads_unranked(tmp_path):
    path = tmp_path / "set.json"
    path.write_text(_set(("admin", 1)).model_dump_json(exclude={"ranking"}))
    assert PropertySet.load(path).ranking is None


def test_match_units_pairs_in_file_order():
    units = _units()
    paired = _set(("admin", 1), ("deposits", 0)).match_units(units)  # type: ignore[arg-type]
    assert [u.display_name for u, _ in paired] == ["admin", "deposits"]


@pytest.mark.parametrize(
    "components, units, match",
    [
        ([("gone", 0)], _units(), "matches no unit"),
        ([("admin", 0)], _units(), "unit index"),
        ([("admin", 1)], [_Unit("admin", 1), _Unit("admin", 2)], "matches several units"),
    ],
    ids=["missing", "wrong-index", "ambiguous"],
)
def test_match_units_rejects_any_disagreement(components, units, match):
    with pytest.raises(ValueError, match=match):
        _set(*components).match_units(units)


def _component(name: str) -> ContractComponent:
    return ContractComponent(
        name=name, description="d", external_entry_points=[f"{name}()"],
        state_variables=["uint total"], requirements=["r"],
        interactions=[
            ComponentInteraction(contract_name="Token", component="transfers", description="d"),
            ExternalDependency(external_actor="Owner", description="d"),
        ],
    )


def _contract(name: str, components: list[str]) -> SourceExplicitContract:
    return SourceExplicitContract(
        sort="singleton", name=name, solidity_identifier=name, description="d",
        path=f"src/{name}.sol", components=[_component(c) for c in components],
    )


#: A main contract that is not the application's first, with several components, next to a
#: sibling contract and an external actor.
EVM_APP = SourceApplication(
    application_type="vault", description="d",
    components=[
        _contract("Token", ["transfers"]),
        _contract("Vault", ["deposits", "admin", "fees"]),
        SourceExternalActor(name="Owner", description="d", assumptions=[], path=None),
    ],
)


def _harness(harnessed: list[str]) -> SystemDescriptionHarnessed:
    """A harness-agent result that harnesses the named contracts."""
    return SystemDescriptionHarnessed(
        non_trivial_state="s", erc20_contracts=[], external_interfaces=[],
        transitive_closure=[
            HarnessedContract(
                solidity_identifier=f"{c}Harness", link_fields=[], path=f"harness/{c}Harness.sol",
                harness_definition=HarnessDef(harness_of=c, harness_source="contract H {}"),
            )
            for c in harnessed
        ],
    )


_VAULT = MainTarget(SourceIdentifier("Vault"), "src/Vault.sol")


def _evm_units(app: SourceApplication, sys_desc: SystemDescriptionHarnessed):
    """The prover's unit enumeration: harness lift, main-contract lookup, ``EVM.units``."""
    return EVM.units(main_instance(lift_harnessed(app, sys_desc), _VAULT))


def test_the_evm_system_model_survives_the_round_trip_byte_for_byte():
    # The per-unit cache key hashes ``app.model_dump_json()``, and the model's unions carry no
    # discriminator — so a reloaded model must not just compare equal, it must serialize the same.
    ps = PropertySet(
        ecosystem="evm", mains=["Vault"], run_mode=RunMode.COMPREHENSIVE,
        system_model=EVM_APP.model_dump(mode="json"), property_components=[],
    )

    reloaded = PropertySet.model_validate_json(ps.model_dump_json()).analyzed(SourceApplication)

    assert reloaded.model_dump_json() == EVM_APP.model_dump_json()
    assert [type(c) for c in reloaded.components] == [
        SourceExplicitContract, SourceExplicitContract, SourceExternalActor,
    ]


def test_a_reloaded_evm_model_rebuilds_the_same_units_whatever_the_harness(tmp_path):
    original = _evm_units(EVM_APP, _harness([]))
    ps = PropertySet(
        ecosystem="evm", mains=["Vault"], run_mode=RunMode.COMPREHENSIVE,
        system_model=EVM_APP.model_dump(mode="json"),
        property_components=[
            PropertySetComponent(name=u.display_name, unit_index=u.unit_index, owner="Vault", properties=[_prop("p")])
            for u in original
        ],
    )
    path = tmp_path / "property_set.json"
    path.write_text(ps.model_dump_json())
    loaded = PropertySet.load(path)

    # The harness agent is not deterministic: the reload's run harnesses differently.
    rebuilt = _evm_units(loaded.analyzed(SourceApplication), _harness(["Vault", "Token"]))
    paired = loaded.match_units(rebuilt)

    assert [(u.display_name, u.unit_index) for u, _ in paired] == [
        ("deposits", 0), ("admin", 1), ("fees", 2),
    ]
    assert [u.feature_json() for u, _ in paired] == [u.feature_json() for u in original]
    assert [h.name for h in paired[0][0].contract.harnesses] == ["VaultHarness"]  # type: ignore[attr-defined]


def test_a_malformed_file_is_reported_with_its_path(tmp_path):
    path = tmp_path / "bad.json"
    path.write_text('{"schema_version": 2}')
    with pytest.raises(ValueError, match="bad.json"):
        PropertySet.load(path)


async def test_the_report_is_told_why_each_component_produced_nothing(monkeypatch):
    """The author's own reason for a give-up; for a crash, its kind and not its text."""
    class _Failing(_ReportingFormalizer):
        async def formalize(self, _label, feat, *_a):
            if feat.display_name == "deposits":
                return GaveUp(reason="the solver never returns")
            raise RuntimeError("secret path /home/x")

    d = await _drive(monkeypatch, drive=_Drive(_Failing()))

    assert d.report_components is not None
    deposits, admin = (c.formalized for c in d.report_components)
    assert deposits == Abandoned("the solver never returns")
    assert isinstance(admin, Abandoned)
    assert "RuntimeError" in admin.reason and "secret" not in admin.reason


# --- what a replay keeps from the run that wrote the set -----------------------------------------

SCOPED = ScopedPropertyFormulation(
    sort="invariant", title=PropertyTitle("scoped"), description="holds at deposit and withdraw",
    checked_at=["deposit"], excluded=["withdraw"],
)


def test_a_narrowed_property_keeps_its_scope_through_the_round_trip(tmp_path):
    ps = _set(("deposits", 0))
    ps.property_components[0].properties = [SCOPED, _prop("plain")]
    path = tmp_path / "set.json"
    path.write_text(ps.model_dump_json())

    loaded = PropertySet.load(path).property_components[0].properties

    assert loaded == [SCOPED, _prop("plain")]
    assert [type(p) for p in loaded] == [ScopedPropertyFormulation, PropertyFormulation]


async def test_a_replayed_narrowing_is_still_reported(monkeypatch, tmp_path):
    _, ps = await _recorded(monkeypatch, tmp_path)
    component = ps.property_components[0]
    component.properties = [SCOPED]

    d = await _drive(monkeypatch, predefined=ps)

    assert d.run_scoped == [RunScopedProperty(component=component.name, **SCOPED.model_dump())]


async def test_a_run_records_the_commit_of_the_project_it_ran_on(monkeypatch):
    asked: list[Path] = []

    def fake_head(root: Path) -> str:
        asked.append(root)
        return "c0ffee"

    monkeypatch.setattr(core, "git_head", fake_head)
    d = await _drive(monkeypatch)

    written = d.backend.artifact_store.property_set
    assert written is not None and written.target_commit == "c0ffee"
    assert asked == [Path(_CachingRun.source.project_root)]


@pytest.mark.parametrize(
    "recorded, head, warns",
    [("a" * 40, "b" * 40, True), ("a" * 40, "a" * 40, False),
     ("a" * 40, None, False), (None, "b" * 40, False)],
    ids=["moved", "same-commit", "not-a-checkout", "nothing-recorded"],
)
async def test_a_replay_warns_when_the_project_has_moved(
    monkeypatch, tmp_path, caplog, recorded, head, warns
):
    _, ps = await _recorded(monkeypatch, tmp_path)
    monkeypatch.setattr(core, "git_head", lambda _root: head)

    with caplog.at_level("WARNING"):
        await _drive(monkeypatch, predefined=ps.model_copy(update={"target_commit": recorded}))

    assert any("property set was written at commit" in r.message for r in caplog.records) is warns


def test_git_head_reads_the_checkout_and_is_none_outside_one(tmp_path):
    assert git_head(tmp_path) is None
    git = ["git", "-C", str(tmp_path), "-c", "user.name=t", "-c", "user.email=t@example.com"]
    subprocess.run([*git, "init", "-q"], check=True)
    subprocess.run([*git, "commit", "-q", "--allow-empty", "-m", "x"], check=True)
    head = git_head(tmp_path)
    assert head is not None and len(head) == 40


@pytest.mark.parametrize("edit", [{"excluded": ...}, {"checked_at": ...}, {"checked_at": []}])
def test_a_scope_that_is_not_whole_is_rejected(tmp_path, edit):
    """Read as a property without a scope, it would be checked at every entry point it names."""
    entry = {**SCOPED.model_dump(), **edit}
    entry = {k: v for k, v in entry.items() if v is not ...}
    data = _set(("deposits", 0)).model_dump(mode="json")
    data["property_components"][0]["properties"] = [entry]
    path = tmp_path / "set.json"
    path.write_text(json.dumps(data))
    with pytest.raises(ValueError, match="scoped"):
        PropertySet.load(path)
