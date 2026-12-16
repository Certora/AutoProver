"""Per-call work directories and isolated outputs for the autosetup build, fixconf and
summary tools.

Covers ``BuildDirs``, ``with_build_dir`` and ``build_json_path``'s explicit build dir, the
workaround loop's per-compilation ``--build_dir``, ``SetupProver`` artifact and import patch
routing under a work dir, ``certora-fixconf --work-dir``, ``certora-autosetup --work-dir`` and
``--skip-sanity-coverage-analysis``, and ``certora-setup-summaries --out-dir`` / ``--json-out``.
No solc, certoraRun, LLM or prover runs.
"""

import asyncio
import json
import subprocess
import sys
from pathlib import Path

import pytest

from certora_autosetup.autosetup import cli as autosetup_cli
from certora_autosetup.autosetup.cli_args import create_parser
from certora_autosetup.cache.cache_fs import init_cache_fs
from certora_autosetup import fixconf as fixconf_module
from certora_autosetup.fixconf import create_parser as create_fixconf_parser
from certora_autosetup.fixconf import fix_conf
from certora_autosetup.setup import setup_summaries
from certora_autosetup.setup.oz_math_rounding import classify_scene_rounding
from certora_autosetup.setup.setup_prover import SetupProver
from certora_autosetup.setup.setup_summaries import SummarySetup
from certora_autosetup.utils.paths import internal_work_dir_conf_dir
from certora_autosetup.setup import solidity_import_patch
from certora_autosetup.utils.build_json import (
    BUILD_JSON_NAME,
    BuildDirs,
    build_json_path,
    with_build_dir,
)
from certora_autosetup.utils.compilation_workarounds import CompilationWorkaroundManager
from certora_autosetup.utils.scope import Scope
from certora_autosetup.utils.types import ContractHandle


# ---------------------------------------------------------------------------
# BuildDirs / build_json_path
# ---------------------------------------------------------------------------


def test_build_dirs_hand_out_fresh_nonexistent_dirs(tmp_path):
    (tmp_path / "build-0").mkdir()
    dirs = BuildDirs(tmp_path)
    first = dirs.fresh()
    second = dirs.fresh()
    assert first == tmp_path / "build-1"
    assert second == tmp_path / "build-2"
    assert not first.exists() and not second.exists()
    assert dirs.last() == second


def test_with_build_dir_appends_fresh_dir_and_leaves_cmd_unchanged(tmp_path):
    dirs = BuildDirs(tmp_path)
    cmd = ["certoraRun", "a.conf", "--compilation_steps_only"]
    run_cmd = with_build_dir(cmd, dirs)
    assert cmd == ["certoraRun", "a.conf", "--compilation_steps_only"]
    assert run_cmd == [*cmd, "--build_dir", str(tmp_path / "build-0")]


def test_with_build_dir_without_build_dirs_returns_cmd():
    cmd = ["certoraRun", "a.conf"]
    assert with_build_dir(cmd, None) is cmd


def test_with_build_dir_names_work_dir_outside_cwd_absolutely(tmp_path, monkeypatch):
    """A work dir given relative to the cwd and lying outside it (``../w``) yields a
    ``--build_dir`` that names the same directory as an absolute path: certoraRun resolves a
    relative build dir against its own source tree, where ``../w`` names somewhere else."""
    run_dir = tmp_path / "proj"
    run_dir.mkdir()
    monkeypatch.chdir(run_dir)
    run_cmd = with_build_dir(["certoraRun", "a.conf"], BuildDirs(Path("../w")))
    build_dir = Path(run_cmd[run_cmd.index("--build_dir") + 1])
    assert build_dir.is_absolute()
    assert build_dir == (tmp_path / "w" / "build-0").resolve()


def test_build_dirs_last_before_any_command_raises(tmp_path):
    with pytest.raises(RuntimeError):
        BuildDirs(tmp_path).last()


def _write_latest(project: Path) -> Path:
    run = project / ".certora_internal" / "run_a"
    run.mkdir(parents=True)
    (run / BUILD_JSON_NAME).write_text("{}")
    (project / ".certora_internal" / "latest").symlink_to("run_a", target_is_directory=True)
    return project / ".certora_internal" / "latest" / BUILD_JSON_NAME


def test_build_json_path_explicit_build_dir_ignores_latest(tmp_path):
    _write_latest(tmp_path)
    own = tmp_path / "work" / "build-0"
    own.mkdir(parents=True)
    (own / BUILD_JSON_NAME).write_text("{}")
    assert build_json_path(tmp_path, build_dir=own) == own / BUILD_JSON_NAME
    assert build_json_path(tmp_path, build_dir=tmp_path / "work" / "missing") is None


def test_build_json_path_default_still_reads_latest(tmp_path):
    latest = _write_latest(tmp_path)
    assert build_json_path(tmp_path) == latest


# ---------------------------------------------------------------------------
# Workaround loop: one fresh --build_dir per compilation
# ---------------------------------------------------------------------------


class _RecordingRun:
    """Fails once with ``first_output``, then succeeds; records every command."""

    def __init__(self, first_output: str):
        self.outputs = [first_output]
        self.cmds: list[list[str]] = []

    def __call__(self, cmd, **kwargs):
        self.cmds.append(list(cmd))
        if self.outputs:
            return subprocess.CompletedProcess(cmd, 1, stdout=self.outputs.pop(0), stderr="")
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")


_UNNAMED_RETURN = (
    "Compiling contracts/Foo.sol...\n"
    "Warning: Unnamed return variable can remain unassigned. Add an explicit return.\n"
)


def _run_workaround_loop(tmp_path, monkeypatch, build_dirs):
    fake = _RecordingRun(_UNNAMED_RETURN)
    monkeypatch.setattr("certora_autosetup.utils.compilation_workarounds.subprocess.run", fake)
    contracts = [ContractHandle(contract_name="Foo", source_file="contracts/Foo.sol")]
    cmd = ["certoraRun", "test.conf"]
    manager = CompilationWorkaroundManager(project_root=tmp_path, build_dirs=build_dirs)
    success, _, _ = manager.run_compilation_with_workarounds(
        cmd=cmd,
        config_file=tmp_path / "test.conf",
        compilation_config={"files": ["contracts/Foo.sol:Foo"]},
        contracts=contracts,
        updated_config_dict={},
    )
    return success, cmd, fake.cmds


def test_workaround_loop_gives_each_compilation_its_own_build_dir(tmp_path, monkeypatch):
    work = tmp_path / "work"
    build_dirs = BuildDirs(work)
    success, cmd, cmds = _run_workaround_loop(tmp_path, monkeypatch, build_dirs)
    assert success
    assert cmds == [
        ["certoraRun", "test.conf", "--build_dir", str(work / "build-0")],
        ["certoraRun", "test.conf", "--build_dir", str(work / "build-1")],
    ]
    assert cmd == ["certoraRun", "test.conf"]
    assert build_dirs.last() == work / "build-1"


def test_workaround_loop_without_build_dirs_runs_cmd_as_given(tmp_path, monkeypatch):
    success, _, cmds = _run_workaround_loop(tmp_path, monkeypatch, None)
    assert success
    assert cmds == [["certoraRun", "test.conf"], ["certoraRun", "test.conf"]]


# ---------------------------------------------------------------------------
# SetupProver: artifacts under the work dir, build read from the build dir it passed
# ---------------------------------------------------------------------------


def _setup_prover(tmp_path, work_dir):
    init_cache_fs(str(tmp_path), force=True)
    certora_dir = tmp_path / "certora"
    certora_dir.mkdir(exist_ok=True)
    return SetupProver(
        log=lambda *a, **k: None,
        certora_dir=certora_dir,
        script_dir=tmp_path,
        additional_contracts=[],
        extra_args=[],
        skip_llm=True,
        force_llm_regenerate=False,
        stop_after_summaries=True,
        scope=Scope(project_root=tmp_path),
        work_dir=work_dir,
    )


_BUILD = {
    "unit": {
        "contracts": [
            {
                "name": "Vault",
                "file": "src/Vault.sol",
                "original_file": "src/Vault.sol",
                "allMethods": [],
                "internalFunctions": {},
                "solidityTypes": [],
                "storageLayout": None,
            }
        ]
    }
}


def test_setup_prover_artifact_paths_follow_work_dir(tmp_path):
    work = tmp_path / "work"
    sp = _setup_prover(tmp_path, work)
    assert sp.getASTPath() == work / "all_asts.json"
    assert sp.getASTParentGraphPath() == work / "all_ast_parent_graph.json"
    assert sp.getAllSourcesPath() == work / "all_sources.json"
    assert sp.getBytesMappingsPath() == work / "bytes_mappings.json"


def test_setup_prover_artifact_paths_default(tmp_path):
    sp = _setup_prover(tmp_path, None)
    assert sp.getASTPath() == Path(".certora_internal/all_asts.json")
    assert sp.getAllSourcesPath() == Path(".certora_internal/all_sources.json")


def test_process_build_json_reads_own_build_dir_and_writes_into_work_dir(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    # A `latest` pointing at some other run's build must not be read.
    other = tmp_path / ".certora_internal" / "other_run"
    other.mkdir(parents=True)
    (other / BUILD_JSON_NAME).write_text(json.dumps({"x": {"contracts": [{"name": "Other"}]}}))
    (tmp_path / ".certora_internal" / "latest").symlink_to("other_run", target_is_directory=True)

    work = Path("work")
    sp = _setup_prover(tmp_path, work)
    assert sp._build_dirs is not None
    own = sp._build_dirs.fresh()
    own.mkdir(parents=True)
    (own / BUILD_JSON_NAME).write_text(json.dumps(_BUILD))
    (own / ".asts.json").write_text("{}")

    signature_dumps: list[Path] = []
    monkeypatch.setattr(sp, "generate_ast_graph", lambda _p: None)
    monkeypatch.setattr(
        sp, "generate_signature_database_json", lambda p: signature_dumps.append(p)
    )

    assert sp.process_certora_build_json()
    assert signature_dumps == [own / BUILD_JSON_NAME]
    for name in ("all_methods.json", "all_user_defined_types.json", "all_sources.json",
                 "all_asts.json", "bytes_mappings.json"):
        assert (work / name).is_file(), name
        assert not (tmp_path / ".certora_internal" / name).exists(), name


class _RecordingImportPatch:
    """Stands in for create_patch / apply_patch / revert_patch, recording the patch file."""

    def __init__(self, monkeypatch, module):
        self.calls: list[tuple[str, Path]] = []
        for name in ("create_patch", "apply_patch", "revert_patch"):
            monkeypatch.setattr(module, name, self._recorder(name))

    def _recorder(self, name):
        def record(*args):
            self.calls.append((name, Path(args[-1])))
        return record


def test_setup_prover_import_patch_record_goes_to_work_dir(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    patch = _RecordingImportPatch(monkeypatch, solidity_import_patch)
    sp = _setup_prover(tmp_path, Path("work"))
    assert sp._run_import_patch()
    assert sp._revert_import_patch()
    record = Path("work") / "import_patch.json"
    assert patch.calls == [
        ("create_patch", record), ("apply_patch", record), ("revert_patch", record),
    ]


def test_setup_prover_import_patch_record_default(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    patch = _RecordingImportPatch(monkeypatch, solidity_import_patch)
    sp = _setup_prover(tmp_path, None)
    assert sp._run_import_patch()
    assert patch.calls[0] == ("create_patch", Path(solidity_import_patch.PATCH_FILE))


# ---------------------------------------------------------------------------
# certora-autosetup --work-dir / --skip-sanity-coverage-analysis
# ---------------------------------------------------------------------------


def test_autosetup_work_dir_and_skip_coverage_default_off():
    args = create_parser().parse_args(["--main-contract", "src/V.sol:V"])
    assert args.skip_sanity_coverage_analysis is False
    assert args.work_dir is None


def test_autosetup_work_dir_and_skip_coverage_parse():
    args = create_parser().parse_args([
        "--main-contract", "src/V.sol:V", "--build-only", "out.json", "--work-dir", "w",
        "--skip-sanity-coverage-analysis",
    ])
    assert args.work_dir == Path("w")
    assert args.build_only == "out.json"
    assert args.skip_sanity_coverage_analysis is True


def test_autosetup_work_dir_requires_build_only(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sys, "argv", ["certora-autosetup", "--main-contract", "src/V.sol:V",
                                      "--work-dir", "w"])
    with pytest.raises(SystemExit) as exc:
        autosetup_cli.main()
    assert exc.value.code == 2


# ---------------------------------------------------------------------------
# certora-fixconf --work-dir
# ---------------------------------------------------------------------------


def test_fixconf_parser_work_dir():
    assert create_fixconf_parser().parse_args(["a.conf"]).work_dir is None
    assert create_fixconf_parser().parse_args(["a.conf", "--work-dir", "w"]).work_dir == Path("w")


def test_fixconf_work_dir_keeps_builds_under_it_and_its_conf_under_the_project(
    tmp_path, monkeypatch
):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "Foo.sol").write_text("pragma solidity ^0.8.0;\ncontract Foo {}\n")
    conf = tmp_path / "foo.conf"
    conf.write_text(json.dumps({"files": ["src/Foo.sol:Foo"], "solc": "solc8.28"}))
    conf_dir = internal_work_dir_conf_dir(Path("."), Path("w"))

    seen: list[tuple[list[str], bool, bool]] = []

    def fake_run(cmd, **kwargs):
        seen.append((list(cmd), (conf_dir / "fixconf_working.conf").is_file(),
                     (conf_dir / "fixconf_dummy.spec").is_file()))
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr("certora_autosetup.utils.compilation_workarounds.subprocess.run", fake_run)
    monkeypatch.setattr("certora_autosetup.fixconf.subprocess.run", fake_run)

    assert fix_conf(conf, no_build_system=True, verbose=0, profile=None, work_dir=Path("w"))
    assert seen == [(
        ["certoraRun", str(conf_dir / "fixconf_working.conf"), "--compilation_steps_only",
         "--build_dir", str((tmp_path / "w" / "build-0").resolve())],
        True,
        True,
    )]
    assert conf_dir.parent == Path(".certora_internal")
    assert [p.name for p in (tmp_path / ".certora_internal").iterdir()] == [conf_dir.name]
    assert (tmp_path / "foo.fixed.conf").is_file()


def test_work_dir_conf_dir_is_per_work_dir(tmp_path):
    a = internal_work_dir_conf_dir(tmp_path, tmp_path / "a")
    assert a == internal_work_dir_conf_dir(tmp_path, tmp_path / "a")
    assert a != internal_work_dir_conf_dir(tmp_path, tmp_path / "b")
    assert a.parent == tmp_path / ".certora_internal"


def test_fixconf_work_dir_keeps_import_patch_record_under_it(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "Foo.sol").write_text("pragma solidity ^0.8.0;\ncontract Foo {}\n")
    conf = tmp_path / "foo.conf"
    conf.write_text(json.dumps({"files": ["src/Foo.sol:Foo"], "solc": "solc8.28"}))

    def failing_run(cmd, **kwargs):
        return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="")

    monkeypatch.setattr(
        "certora_autosetup.utils.compilation_workarounds.subprocess.run", failing_run
    )
    patch = _RecordingImportPatch(monkeypatch, fixconf_module)

    assert not fix_conf(conf, no_build_system=True, verbose=0, profile=None, work_dir=Path("w"))
    record = Path("w") / "import_patch.json"
    assert patch.calls == [
        ("create_patch", record), ("apply_patch", record), ("revert_patch", record),
    ]


# ---------------------------------------------------------------------------
# certora-setup-summaries: output dir, prune scope, JSON listing
# ---------------------------------------------------------------------------


def _lib_method(name, contract, units):
    return {
        "name": name,
        "contractName": contract,
        "definingContract": contract,
        "originatingContracts": units,
        "isLibrary": True,
        "fullSignature": ["uint256", "uint256", "uint256"],
        "returns": ["uint256"],
        "visibility": "internal",
        "stateMutability": "pure",
    }


@pytest.fixture
def scene(tmp_path, monkeypatch):
    """A project whose scene inputs live outside .certora_internal; Main's unit uses
    Uniswap's FullMath.mulDiv."""
    monkeypatch.chdir(tmp_path)
    inputs = tmp_path / "inputs"
    inputs.mkdir()
    methods = inputs / "methods.json"
    methods.write_text(json.dumps([_lib_method("mulDiv", "FullMath", ["Main"])]))
    types = inputs / "types.json"
    types.write_text("[]")
    return methods, types


def _summary_setup(methods, types, out_dir):
    setup = SummarySetup(methods_json=methods, types_json=types, out_dir=out_dir)
    assert setup.configure(main_contract="Main", contract_files=["src/Main.sol"])
    return setup


def _run_scene(setup):
    asyncio.run(setup.on_contracts_entered_scene(["Main"], "Main"))


def test_out_dir_receives_specs_and_aggregator_imports_them(scene, tmp_path, monkeypatch):
    methods, types = scene
    monkeypatch.setattr(setup_summaries, "resolve_summary_specs", lambda *a, **k: None)
    setup = _summary_setup(methods, types, Path("out/Main"))
    _run_scene(setup)

    out = tmp_path / "out" / "Main"
    aggregator = out / "Main_base_summaries.spec"
    assert (out / "Uniswap" / "Uniswap_FullMath.spec").is_file()
    assert 'import "Uniswap/Uniswap_FullMath.spec";' in aggregator.read_text()
    assert not (tmp_path / "certora" / "specs" / "summaries").exists()
    assert not (tmp_path / ".certora_internal" / "all_methods.json").exists()


def test_out_dir_prune_leaves_default_summaries_dir_untouched(scene, tmp_path, monkeypatch):
    methods, types = scene
    shared = tmp_path / "certora" / "specs" / "summaries"
    shared.mkdir(parents=True)
    unrelated = shared / "Other_base_summaries.spec"
    unrelated.write_text("methods {\n    function Other.f() internal => NONDET;\n}\n")
    before = unrelated.read_text()

    pruned: list[tuple[list[Path], Path]] = []
    monkeypatch.setattr(
        setup_summaries, "resolve_summary_specs",
        lambda specs, methods_path, **k: pruned.append(([Path(p) for p in specs], methods_path)),
    )
    setup = _summary_setup(methods, types, Path("out"))
    _run_scene(setup)

    specs, methods_path = pruned[-1]
    out = (tmp_path / "out").resolve()
    assert specs
    assert all(spec.resolve().is_relative_to(out) for spec in specs)
    assert methods_path == methods
    assert unrelated.read_text() == before


def test_written_outputs_lists_aggregator_specs_and_matches(scene, monkeypatch):
    methods, types = scene
    monkeypatch.setattr(setup_summaries, "resolve_summary_specs", lambda *a, **k: None)
    setup = _summary_setup(methods, types, Path("out"))
    _run_scene(setup)

    outputs = json.loads(json.dumps(setup.written_outputs()))
    assert outputs["main_contract"] == "Main"
    assert outputs["aggregator"] == "out/Main_base_summaries.spec"
    # Math.spec is in the copied import closure of Uniswap_FullMath.spec.
    assert outputs["specs"] == [
        "out/Main_base_summaries.spec", "out/Math.spec", "out/Uniswap/Uniswap_FullMath.spec",
    ]
    assert outputs["companions"] == []
    assert outputs["companion_conf_entries"] == []
    assert outputs["matched"] == [{
        "key": "Uniswap_FullMath_mulDiv",
        "description": setup.function_summaries["Uniswap_FullMath_mulDiv"]["description"],
        "summary_file": "specs/summaries/Uniswap/Uniswap_FullMath.spec",
    }]


def test_setup_summaries_cli_json_out(scene, tmp_path, monkeypatch):
    methods, types = scene
    monkeypatch.setattr(setup_summaries, "resolve_summary_specs", lambda *a, **k: None)
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "Main.sol").write_text("contract Main {}\n")
    monkeypatch.setattr(sys, "argv", [
        "certora-setup-summaries", "src/Main.sol", "--main-contract", "Main",
        "--methods-json", str(methods), "--types-json", str(types), "--out-dir", "out",
        "--json-out", "listing.json",
    ])
    with pytest.raises(SystemExit) as exc:
        setup_summaries.main()
    assert exc.value.code == 0
    listing = json.loads((tmp_path / "listing.json").read_text())
    assert listing["aggregator"] == "out/Main_base_summaries.spec"
    assert [m["key"] for m in listing["matched"]] == ["Uniswap_FullMath_mulDiv"]


def test_rounding_classification_reads_explicit_types_json(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    types = tmp_path / "types.json"
    types.write_text(json.dumps([{
        "typeName": "Rounding",
        "typeCategory": "UserDefinedEnum",
        "containingContract": "Math",
        "main_contract": "Main",
        "canonicalId": "lib/Math.sol|Math.Rounding",
        "enumMembers": [{"name": m} for m in ("Floor", "Ceil", "Trunc", "Expand")],
    }]))
    log = lambda *a, **k: None  # noqa: E731
    assert classify_scene_rounding({"Main"}, "Main", log).kind == "none"
    assert classify_scene_rounding({"Main"}, "Main", log, types).kind != "none"


def test_setup_summaries_cli_rejects_missing_methods_json(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sys, "argv", [
        "certora-setup-summaries", "--main-contract", "Main", "--methods-json", "nope.json",
    ])
    with pytest.raises(SystemExit) as exc:
        setup_summaries.main()
    assert exc.value.code == 2
