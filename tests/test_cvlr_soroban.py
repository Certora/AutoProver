"""The Soroban arm of the CVLR backend: the wasm build contract, the conf, the scaffold, and the
backend/CLI reached through the chain value. No cargo, network or prover: workspace objects are
built directly, and the generated build script runs against a Python stand-in command.
"""

import asyncio
import json
import subprocess
import sys
import tomllib
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from composer.cargo import wasm
from composer.cargo.metadata import CratePackage, LibTarget, Workspace
from composer.cargo.sbf import PLATFORM_TOOLS_ROOT, build_command_path
from composer.cargo.session import CargoSession, HostCheck
from composer.cargo.wasm import WASM_TARGET, WasmBuild, WasmIdentity, wasm_artifact, wasm_manifest
from composer.prover.conf import SelectRules
from composer.sandbox.config import SandboxConfig
from composer.spec.cvlr import entry
from composer.spec.cvlr.chains import SOLANA_CVLR, SOROBAN_CVLR
from composer.spec.cvlr.conf import (
    BASE_CONF,
    SOROBAN_BASE_CONF,
    SOROBAN_RUST_TOOLCHAIN,
    InlineRecursion,
    OptimisticRecursion,
    RunOverlay,
    TunableConf,
    soroban_conf,
    soroban_tunable_conf,
)
from composer.spec.cvlr.guidance import SOROBAN_CVLR_GUIDANCE, solana_cvlr_guidance
from composer.spec.cvlr.harness import HarnessModule
from composer.spec.cvlr.manifest import (
    ManifestCorrupt,
    ManifestMissing,
    rule_names_in,
    rule_names_in_wasm,
)
from composer.spec.cvlr.pipeline import CvlrBackend, CvlrFormalizer
from composer.spec.cvlr.preflight import session_settings
from composer.spec.cvlr.reference import SOROBAN, SOROBAN_V22, SOROBAN_V25, SOROBAN_V30, generations
from composer.spec.cvlr.scaffold import (
    ENVS_DIR,
    SOROBAN_NONDET,
    SOROBAN_SCAFFOLD,
    SOROBAN_TOKEN_MODEL,
    ScaffoldStale,
    Write,
    apply,
    plan_scaffold,
    scaffold_for,
    select_generation,
)
from composer.spec.cvlr.verify import BuildPermit, HarnessTarget, gate_tools
from composer.spec.types import PropertyFormulation
from composer.templates.loader import load_jinja_template

CONTRACT = """\
use soroban_sdk::{contract, contractimpl};

#[contract]
pub struct Token;

#[contractimpl]
impl Token {
    pub fn init(_e: soroban_sdk::Env) {}
}
"""

MANIFEST = """\
[package]
name = "token"
version = "0.1.0"
edition = "2021"

[lib]
crate-type = ["cdylib"]

[dependencies]
soroban-sdk = "22.0.8"
"""


def _project(
    root: Path,
    *,
    manifest: str = MANIFEST,
    sdk_version: str | None = "22.0.8",
) -> tuple[Workspace, CratePackage]:
    (root / "src").mkdir(parents=True, exist_ok=True)
    for path, contents in (
        (root / "Cargo.toml", manifest),
        (root / "src" / "lib.rs", CONTRACT),
    ):
        if not path.exists():
            path.write_text(contents)
    package = CratePackage(
        name="token",
        version="0.1.0",
        manifest_path=root / "Cargo.toml",
        lib=LibTarget(name="token", src_path=root / "src" / "lib.rs", crate_types=("cdylib",)),
        features=(),
        source=None,
    )
    resolved = [package]
    links: dict[CratePackage, tuple[CratePackage, ...]] = {}
    if sdk_version is not None:
        sdk = CratePackage(
            name="soroban-sdk",
            version=sdk_version,
            manifest_path=root / "vendor" / "soroban-sdk" / "Cargo.toml",
            lib=None,
            features=(),
            source="registry+https://github.com/rust-lang/crates.io-index",
        )
        resolved.append(sdk)
        # The generation gate reads what the contract links, not every resolved package.
        links[package] = (sdk,)
    workspace = Workspace(
        root=root,
        target_directory=root / "target",
        members=(package,),
        packages=tuple(resolved),
        links=links,
    )
    return workspace, package


# ---------------------------------------------------------------------------------------------
# The wasm build


def _identity(root: Path, package_dir: str = ".") -> WasmIdentity:
    return WasmIdentity(
        workspace_root=root,
        package_dir=Path(package_dir),
        target_directory=root / "target",
        artifact_stem="token",
    )


def _build(root: Path, features: tuple[str, ...] = ()) -> WasmBuild:
    return WasmBuild(
        manifest_path=root / "Cargo.toml", identity=_identity(root), features=features
    )


def test_wasm_argv_names_the_release_wasm_target(tmp_path):
    argv = _build(tmp_path, ("certora", "unit_a")).argv()
    start = argv.index("rustc")
    assert argv[start : start + 5] == ["rustc", "--lib", "--target", WASM_TARGET, "--release"]
    assert argv[argv.index("--features") + 1] == "certora unit_a"


def test_the_build_keeps_names_and_debug_info_and_nothing_else(tmp_path):
    argv = _build(tmp_path).argv()
    overrides = [argv[i + 1] for i, a in enumerate(argv) if a == "--config"]
    assert overrides == ["profile.release.strip=false", "profile.release.debug=2"]
    # Global options, so they reach the build whichever subcommand follows.
    assert argv.index("--config") < argv.index("rustc")


def test_the_target_is_the_one_cvlr_declares_its_env_imports_for():
    # CVLR gates `wasm_import_module = "env"` on `target_os = "none"`, which only this target has.
    assert WASM_TARGET == "wasm32v1-none"


def test_wasm_argv_hands_the_link_flag_to_rustc_after_the_features(tmp_path):
    """One symbol still needs ``--allow-undefined``. After ``--`` it is rustc's, and only the
    contract's own link sees it."""
    argv = _build(tmp_path, ("certora",)).argv()
    split = argv.index("--")
    assert argv[split + 1 :] == list(wasm.LINK_ARGS) == ["-C", "link-arg=--allow-undefined"]
    assert argv.index("--features") < split


def test_wasm_manifest_covers_the_package_and_the_workspace_manifests(tmp_path):
    (tmp_path / "Cargo.lock").write_text("")
    manifest = wasm_manifest(_identity(tmp_path, "contracts/token"))
    assert manifest.project_directory == tmp_path
    assert manifest.executables == f"target/{WASM_TARGET}/release/token.wasm"
    assert "contracts/token/**/*.rs" in manifest.sources
    assert "contracts/token/Cargo.toml" in manifest.sources
    assert "Cargo.toml" in manifest.sources and "Cargo.lock" in manifest.sources
    assert manifest.solana_inlining == () and manifest.solana_summaries == ()


def test_wasm_manifest_for_a_root_package_globs_the_root(tmp_path):
    assert "**/*.rs" in wasm_manifest(_identity(tmp_path)).sources


async def _script_for(tmp_path: Path) -> Path:
    session = CargoSession(workdir=tmp_path, sandbox=SandboxConfig())
    into = tmp_path / "submissions"
    into.mkdir()
    return await wasm.write_build_script(session, _build(tmp_path), into=into, name="unit_a")


def _rig_command(script: Path, py: str) -> None:
    """Swap the recorded build argv for a Python stand-in, keeping everything else real."""
    command_file = build_command_path(script)
    command = json.loads(command_file.read_text())
    command["argv"] = [sys.executable, "-c", py]
    command_file.write_text(json.dumps(command))


@pytest.mark.asyncio
async def test_the_script_and_its_command_file_are_named_for_the_submission(tmp_path):
    script = await _script_for(tmp_path)
    assert script == (tmp_path / "submissions" / "unit_a.py").resolve()
    assert build_command_path(script).is_file()


@pytest.mark.asyncio
async def test_build_script_prints_what_the_prover_requires(tmp_path):
    script = await _script_for(tmp_path)
    _rig_command(script, "pass")
    result = subprocess.run(
        [sys.executable, str(script), "--json", "-l"], capture_output=True, text=True
    )
    assert result.returncode == 0, result.stderr
    payload = json.loads(result.stdout)
    # certoraParseBuildScript.run_rust_build's required keys, verbatim.
    assert all(k in payload for k in ("success", "project_directory", "sources", "executables"))
    assert payload["success"] is True
    assert payload["executables"].endswith("token.wasm")


@pytest.mark.asyncio
async def test_build_script_puts_the_provers_features_on_the_cargo_side(tmp_path):
    """``--cargo_features`` must land before ``--``: after it, rustc would get ``--features``."""
    script = await _script_for(tmp_path)
    seen = tmp_path / "argv.json"
    _rig_command(script, f"import json, sys; open({str(seen)!r}, 'w').write(json.dumps(sys.argv[1:]))")
    result = subprocess.run(
        [sys.executable, str(script), "--json", "-l", "--cargo_features", "certora"],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    assert json.loads(seen.read_text()) == ["--features", "certora", "--", *wasm.LINK_ARGS]


@pytest.mark.asyncio
async def test_build_script_reports_a_failed_build_as_failure(tmp_path):
    script = await _script_for(tmp_path)
    _rig_command(script, "raise SystemExit(1)")
    result = subprocess.run([sys.executable, str(script)], capture_output=True, text=True)
    assert result.returncode == 1
    assert json.loads(result.stdout)["success"] is False


def test_wasm_artifact_is_under_the_release_target(tmp_path):
    assert wasm_artifact(tmp_path / "target", "token") == (
        tmp_path / "target" / WASM_TARGET / "release" / "token.wasm"
    )


def test_a_soroban_session_checks_on_the_host_with_its_own_pinned_toolchain():
    # Not the project's: Phoenix pins 1.81, which predates wasm32v1-none.
    settings = session_settings("soroban")
    assert settings.check_with == HostCheck()
    assert settings.toolchain == SOROBAN_RUST_TOOLCHAIN
    assert tuple(map(int, settings.toolchain.split("."))) >= (1, 85)


def test_the_stellar_cli_version_keeps_up_with_the_newest_generation():
    # soroban-sdk 30's build script refuses a wasm build unless the stellar-cli major it names is
    # at least the sdk's, so the value has to move with the newest line the reference set offers.
    cli_major = int(session_settings("soroban").extra_env["STELLAR_CLI_VERSION"].split(".")[0])
    newest = max(int(g.platform.sdk_crates[0].line) for g in generations("soroban"))
    assert cli_major >= newest


# ---------------------------------------------------------------------------------------------
# The rule list a wasm build carries


def _leb(n: int) -> bytes:
    out = bytearray()
    while True:
        byte = n & 0x7F
        n >>= 7
        out.append(byte | (0x80 if n else 0))
        if not n:
            return bytes(out)


def _custom(name: str, payload: bytes) -> bytes:
    body = _leb(len(name)) + name.encode() + payload
    return b"\x00" + _leb(len(body)) + body


def _module(*sections: bytes) -> bytes:
    # A type section (id 1, empty vector) in front, so the reader has to skip a non-custom one.
    return b"\x00asm\x01\x00\x00\x00" + b"\x01\x01\x00" + b"".join(sections)


#: What ``cvlr-log`` links into every program: the ``.cvlr_rules`` anchor record and nothing else.
_ANCHOR_ONLY = b"\x00" + (3).to_bytes(4, "little") + b"CV1"


def test_the_soroban_rule_list_is_read_from_certora_rules(tmp_path):
    """``cvlr_soroban_derive``'s ``#[rule]`` writes NUL-terminated names into ``certora_rules``,
    the section certoraSorobanProver reads. ``.cvlr_rules`` holds only the anchor on a Soroban
    build, so reading it would list no rules and every submission would be refused."""
    wasm_file = tmp_path / "token.wasm"
    wasm_file.write_bytes(
        _module(
            _custom("certora_rules", b"mint_conserves\0burn_auth\0"),
            _custom(".cvlr_rules", _ANCHOR_ONLY),
        )
    )
    assert rule_names_in_wasm(wasm_file) == {"mint_conserves", "burn_auth"}
    # By suffix, so the gate needs no chain of its own.
    assert rule_names_in(wasm_file) == {"mint_conserves", "burn_auth"}


def test_a_wasm_without_certora_rules_did_not_list_its_rules(tmp_path):
    wasm_file = tmp_path / "token.wasm"
    wasm_file.write_bytes(_module(_custom(".cvlr_rules", _ANCHOR_ONLY)))
    with pytest.raises(ManifestMissing):
        rule_names_in_wasm(wasm_file)


def test_a_truncated_certora_rules_section_is_not_trusted(tmp_path):
    wasm_file = tmp_path / "token.wasm"
    wasm_file.write_bytes(_module(_custom("certora_rules", b"mint_conserves\0burn")))
    with pytest.raises(ManifestCorrupt):
        rule_names_in_wasm(wasm_file)


# ---------------------------------------------------------------------------------------------
# The conf


def test_soroban_conf_owns_the_run_keys():
    conf = soroban_conf(TunableConf(), RunOverlay(build_script=Path("/subs/unit_a.py")))
    assert conf["build_script"] == "/subs/unit_a.py"
    assert conf["precise_bitwise_ops"] is True
    # The wasm prover registers its vacuity check at ``advanced``; ``basic`` would run none.
    assert conf["rule_sanity"] == "advanced"
    assert conf["loop_iter"] == "2"


def test_soroban_conf_selects_rules_and_sanitizes_msg():
    conf = soroban_conf(
        TunableConf(),
        RunOverlay(
            build_script=Path("b.py"), rules=SelectRules(("init_*",)), msg="Deposit & Balance"
        ),
    )
    assert conf["rule"] == ["init_*"]
    assert "&" not in conf["msg"]


def test_soroban_conf_refuses_summaries():
    with pytest.raises(ValueError, match="solana_summaries"):
        soroban_conf(
            TunableConf(), RunOverlay(build_script=Path("b.py"), summaries=(Path("s.txt"),))
        )


def test_soroban_conf_joins_the_job_group_it_is_given():
    # feature/solana's ``--group-id`` has to reach the wasm prover too, or a Soroban job lands
    # outside its group with no error.
    run = RunOverlay(build_script=Path("b.py"), group_id="0d7c4b1e-1f0a-4c3e-9b0f-2a5a1d6c7e88")
    assert soroban_conf(TunableConf(), run)["group_id"] == run.group_id
    assert "group_id" not in soroban_conf(TunableConf(), RunOverlay(build_script=Path("b.py")))


def test_a_soroban_recursion_bound_renders_as_the_wasm_provers_entry_limit():
    # The wasm inliner's limit counts how often the callee is already on the stack, so it allows
    # that many levels of recursion; Solana's bound counts activations, so bound B is limit B - 1.
    conf = soroban_tunable_conf(TunableConf(recursion=InlineRecursion(3)))
    assert conf["prover_args"] == ["-recursionEntryLimit 2"]
    optimistic = InlineRecursion(1, OptimisticRecursion(why="the depth is bounded by the input"))
    conf = soroban_tunable_conf(TunableConf(recursion=optimistic))
    assert conf["prover_args"] == ["-recursionEntryLimit 0", "-recursionErrorAsAssert false"]
    assert not any(a.startswith("-solana") for a in conf["prover_args"])


def test_a_soroban_heap_bound_is_refused_rather_than_dropped():
    with pytest.raises(ValueError, match="heap bound"):
        soroban_tunable_conf(TunableConf(heap_size=4194304))
    with pytest.raises(ValueError, match="heap bound"):
        soroban_conf(TunableConf(heap_size=4194304), RunOverlay(build_script=Path("b.py")))


def test_precise_bitwise_is_already_on_for_soroban():
    assert soroban_tunable_conf(TunableConf(precise_bitwise=True)) == soroban_tunable_conf(
        TunableConf()
    )


def test_the_soroban_base_carries_no_solana_keys_or_flags():
    conf = soroban_tunable_conf(TunableConf())
    assert not any(k.startswith("solana") or k.startswith("cargo_tools") for k in conf)
    assert "prover_args" not in conf
    # The timeout is the same on both chains. ``rule_sanity`` is not: on wasm the vacuity check
    # runs only at ``advanced``.
    assert SOROBAN_BASE_CONF["smt_timeout"] == BASE_CONF["smt_timeout"]
    assert BASE_CONF["rule_sanity"] == "basic"
    assert SOROBAN_BASE_CONF["rule_sanity"] == "advanced"


def test_the_soroban_master_prover_pin_is_still_tracked_as_a_ship_blocker():
    """``prover_version: master`` is for development only. This fails once the pin is removed, so
    whoever removes it also updates cvlr-todo U25."""
    todo = (Path(__file__).parent.parent / "docs" / "cvlr-todo.md").read_text()
    assert soroban_tunable_conf(TunableConf()).get("prover_version") == "master"
    assert "`SOROBAN_BASE_CONF` pins `prover_version: master` too" in todo


# ---------------------------------------------------------------------------------------------
# The scaffold


def _planned_files(plan) -> set[str]:
    return {c.path.as_posix() for c in plan.changes if isinstance(c, Write)}


def _scaffolded(tmp_path: Path, reference=SOROBAN_V22, policy=SOROBAN_SCAFFOLD, **kw) -> dict:
    workspace, package = _project(tmp_path, **kw)
    plan = plan_scaffold(workspace, package, reference, policy)
    assert not plan.blocked, plan.blocked
    assert apply(plan, workspace.root)
    return tomllib.loads((tmp_path / "Cargo.toml").read_text())


def test_soroban_scaffold_plans_no_solana_furniture(tmp_path):
    workspace, package = _project(tmp_path)
    plan = plan_scaffold(workspace, package, SOROBAN_V22, SOROBAN_SCAFFOLD)
    assert not plan.blocked
    assert not any(ENVS_DIR.as_posix() in f for f in _planned_files(plan)), "no tuning files"
    parsed = _scaffolded(tmp_path)
    assert "metadata" not in parsed.get("package", {})
    assert "no-entrypoint" not in parsed["features"]["certora"]
    # No forks: the only redirects are the chain crate's own commit pins.
    assert set(parsed["patch"]["crates-io"]) == {"cvlr-soroban", "cvlr-soroban-derive"}


def test_the_soroban_harness_gets_the_sdk_nondet_helpers(tmp_path):
    _scaffolded(tmp_path)
    harness = tmp_path / "src" / "certora"
    assert f"pub mod {SOROBAN_NONDET};" in (harness / "mod.rs").read_text()
    helpers = (harness / f"{SOROBAN_NONDET}.rs").read_text()
    for name in ("nondet_address", "nondet_i128", "nondet_vec_internal", "nondet_map_internal"):
        assert f"pub fn {name}" in helpers, name
    # The prover does not model the `small` builtins, and an amount is an i128.
    assert "cvlr_nondet_small" not in helpers.replace("Not `cvlr_nondet_small_i128`", "")


@pytest.mark.parametrize(("reference", "sdk", "muxed"), [(SOROBAN_V22, "22.0.8", False), (SOROBAN_V25, "25.1.1", True)])
def test_the_muxed_address_helper_is_written_only_where_the_sdk_has_the_type(
    tmp_path, reference, sdk, muxed
):
    _scaffolded(tmp_path, reference=reference, sdk_version=sdk)
    helpers = (tmp_path / "src" / "certora" / f"{SOROBAN_NONDET}.rs").read_text()
    assert ("nondet_muxedaddress" in helpers) is muxed


def test_the_solana_harness_gets_no_soroban_helpers():
    assert not scaffold_for("solana").nondet_helpers


TOKEN_CONTRACT = """\
use soroban_sdk::{contract, contractimpl, token, Address, Env};

#[contract]
pub struct Vault;

#[contractimpl]
impl Vault {
    pub fn pay(e: Env, token: Address, to: Address, amount: i128) {
        token::Client::new(&e, &token).transfer(&e.current_contract_address(), &to, &amount);
    }
}
"""


#: The scaffold with the token model turned on, as ``--token-model`` does.
WITH_TOKEN_MODEL = replace(SOROBAN_SCAFFOLD, token_model=True)


def _token_project(tmp_path: Path) -> None:
    (tmp_path / "src").mkdir(parents=True, exist_ok=True)
    (tmp_path / "src" / "lib.rs").write_text(TOKEN_CONTRACT)


def test_the_token_model_is_off_unless_a_run_asks_for_it(tmp_path):
    assert not SOROBAN_SCAFFOLD.token_model
    _token_project(tmp_path)
    _scaffolded(tmp_path)
    harness = tmp_path / "src" / "certora"
    assert SOROBAN_TOKEN_MODEL not in (harness / "mod.rs").read_text()
    assert not (harness / f"{SOROBAN_TOKEN_MODEL}.rs").exists()
    # The contract keeps calling the real token: nothing is added above its import.
    assert (tmp_path / "src" / "lib.rs").read_text().startswith(TOKEN_CONTRACT)


def test_only_the_soroban_cli_offers_the_token_model_and_it_defaults_off():
    assert entry.build_parser("soroban").parse_args(["root", "src/lib.rs:Vault"]).token_model is False
    assert entry.build_parser("soroban").parse_args(
        ["root", "src/lib.rs:Vault", "--token-model"]
    ).token_model is True
    assert entry.build_parser("solana").parse_args(["root", "src/lib.rs:vault"]).token_model is False
    with pytest.raises(SystemExit):
        entry.build_parser("solana").parse_args(["root", "src/lib.rs:vault", "--token-model"])


@pytest.mark.parametrize(
    ("reference", "sdk", "muxed"), [(SOROBAN_V22, "22.0.8", False), (SOROBAN_V25, "25.1.1", True)]
)
def test_a_contract_calling_a_token_gets_the_token_model(tmp_path, reference, sdk, muxed):
    _token_project(tmp_path)
    _scaffolded(tmp_path, reference=reference, policy=WITH_TOKEN_MODEL, sdk_version=sdk)
    harness = tmp_path / "src" / "certora"
    assert f"pub mod {SOROBAN_TOKEN_MODEL};" in (harness / "mod.rs").read_text()
    model = (harness / f"{SOROBAN_TOKEN_MODEL}.rs").read_text()
    for name in ("balance_of", "set_balance", "allowance_of"):
        assert f"pub fn {name}" in model, name
    assert ("impl Recipient for MuxedAddress" in model) is muxed
    lib = (tmp_path / "src" / "lib.rs").read_text()
    assert "use crate::certora::soroban_token_model as token;" in lib
    # The original import stays, gated off; nothing the contract had is gone.
    assert 'not(feature = "certora"))]' in lib
    assert all(line in lib for line in TOKEN_CONTRACT.splitlines())


def test_a_contract_calling_no_token_gets_no_token_model(tmp_path):
    _scaffolded(tmp_path, policy=WITH_TOKEN_MODEL)
    harness = tmp_path / "src" / "certora"
    assert SOROBAN_TOKEN_MODEL not in (harness / "mod.rs").read_text()
    assert not (harness / f"{SOROBAN_TOKEN_MODEL}.rs").exists()


def test_the_token_model_scaffold_is_idempotent(tmp_path):
    _token_project(tmp_path)
    _scaffolded(tmp_path, policy=WITH_TOKEN_MODEL)
    workspace, package = _project(tmp_path)
    again = plan_scaffold(workspace, package, SOROBAN_V22, WITH_TOKEN_MODEL)
    assert again.changes == ()
    assert any("already points `token` at the token model" in s for s in again.satisfied)


def test_a_source_changed_after_planning_stops_the_token_edit(tmp_path):
    _token_project(tmp_path)
    workspace, package = _project(tmp_path)
    plan = plan_scaffold(workspace, package, SOROBAN_V22, WITH_TOKEN_MODEL)
    (tmp_path / "src" / "lib.rs").write_text(TOKEN_CONTRACT + "\n// edited meanwhile\n")
    with pytest.raises(ScaffoldStale):
        apply(plan, workspace.root)


def test_a_token_call_the_scaffold_cannot_redirect_is_a_note_in_the_plan(tmp_path):
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "lib.rs").write_text(
        TOKEN_CONTRACT.replace("token::Client::new", "soroban_sdk::token::Client::new")
    )
    workspace, package = _project(tmp_path)
    plan = plan_scaffold(workspace, package, SOROBAN_V22, WITH_TOKEN_MODEL)
    [note] = plan.notes
    assert note.startswith("src/lib.rs:9: `soroban_sdk::token::Client`")
    assert f"  note {note}" in plan.describe()


def test_soroban_scaffold_declares_the_releases_and_reads_them_from_the_branch_commit(tmp_path):
    parsed = _scaffolded(tmp_path)
    deps = parsed["dependencies"]
    for crate in SOROBAN_V22.scaffold_crates():
        assert deps[crate.name]["version"] == f"={crate.version}"
        assert deps[crate.name]["optional"] is True
    # The core is a crates.io release; the chain crate and its derive crate are its branch's commit.
    assert "cvlr" not in parsed["patch"]["crates-io"]
    for name in ("cvlr-soroban", "cvlr-soroban-derive"):
        patch = parsed["patch"]["crates-io"][name]
        assert patch["git"] == "https://github.com/Certora/cvlr-soroban.git"
        assert patch["rev"] == SOROBAN_V22.binding.commit.rev  # type: ignore[union-attr]


def test_both_soroban_lines_share_solanas_core_release():
    # cvlr 0.6.2 is no_std and declares its env imports, so one core serves every chain.
    assert SOROBAN_V22.core == SOROBAN_V25.core
    assert SOROBAN_V22.core.commit is None


def test_soroban_scaffold_is_idempotent(tmp_path):
    _scaffolded(tmp_path)
    workspace, package = _project(tmp_path)
    again = plan_scaffold(workspace, package, SOROBAN_V22, SOROBAN_SCAFFOLD)
    assert again.changes == ()


def test_soroban_scaffold_turns_off_core_cvlrs_std_default(tmp_path):
    """Core ``cvlr``'s default ``cvlr-nondet/std`` collides with ``soroban-sdk``'s ``panic_impl``
    in the wasm build; a host ``cargo check`` never sees it."""
    deps = _scaffolded(tmp_path)["dependencies"]
    assert deps[SOROBAN_V22.core.name]["default-features"] is False
    # Only the core: cvlr-soroban's defaults are empty, and upstream leaves them on.
    assert "default-features" not in deps[SOROBAN_V22.binding.name]  # type: ignore[union-attr]


def test_soroban_workspace_pin_also_turns_off_core_cvlrs_std_default(tmp_path):
    """Cargo ignores a member's ``default-features = false`` unless the workspace entry agrees."""
    parsed = _scaffolded(tmp_path, manifest="[workspace]\n" + MANIFEST)
    pins = parsed["workspace"]["dependencies"]
    assert pins[SOROBAN_V22.core.name]["default-features"] is False
    assert "default-features" not in pins[SOROBAN_V22.binding.name]  # type: ignore[union-attr]
    assert parsed["dependencies"][SOROBAN_V22.core.name]["workspace"] is True


@pytest.mark.parametrize(
    ("sdk", "expected"),
    [
        ("30.0.0", "30"),
        ("25.1.1", "25"),
        ("22.0.8", "22"),
        ("26.1.0", None),
        ("23.0.0", None),
        ("20.5.0", None),
    ],
)
def test_the_line_is_chosen_by_the_sdk_the_contract_links(tmp_path, sdk, expected):
    workspace, package = _project(tmp_path, sdk_version=sdk)
    chosen = select_generation(workspace, package, generations("soroban"))
    lines = {"30": SOROBAN_V30, "25": SOROBAN_V25, "22": SOROBAN_V22}
    assert chosen is (lines[expected] if expected else None)


def test_the_newest_line_is_the_one_named_for_callers_without_a_project():
    assert SOROBAN is SOROBAN_V30 is generations("soroban")[0]


def test_a_project_locked_below_the_branchs_patch_is_told_to_update_its_lockfile(tmp_path):
    """Phoenix's case: on SDK 22, locked to 22.0.7, and the 22 branch needs 22.0.8. Cargo would
    report a conflict naming neither; the scaffold names the fix."""
    workspace, package = _project(tmp_path, sdk_version="22.0.7")
    plan = plan_scaffold(workspace, package, SOROBAN_V22, SOROBAN_SCAFFOLD)
    (blocked,) = plan.blocked
    assert "22.0.7" in blocked.problem and "22.0.8" in blocked.problem
    assert "cargo update -p soroban-sdk" in blocked.resolution


def test_soroban_platform_gate_refuses_the_wrong_sdk_generation(tmp_path):
    workspace, package = _project(tmp_path, sdk_version="20.5.0")
    plan = plan_scaffold(workspace, package, SOROBAN_V22, SOROBAN_SCAFFOLD)
    assert plan.blocked
    assert any("soroban-sdk" in b.problem for b in plan.blocked)


def test_scaffold_for_knows_both_chains_and_refuses_others():
    assert scaffold_for("soroban") is SOROBAN_SCAFFOLD
    assert scaffold_for("solana").chain == "solana"
    with pytest.raises(KeyError):
        scaffold_for("sui")


# ---------------------------------------------------------------------------------------------
# The backend and CLI, reached through the chain value


def _prompts(chain, component=None, package_root=Path("/nonexistent"), *, focused=False):
    props = [PropertyFormulation(title="p", sort="invariant", description="supply is conserved")]
    bound = chain.prompts(
        component, props, program="token", module="unit_a", cvlr_versions="cvlr 0.6.2",
        caveats=(), conf=soroban_tunable_conf(TunableConf()), package_root=package_root,
        shim=None, focused=focused,
    )
    return {
        name: " ".join(getattr(bound, name).render_to(load_jinja_template).split())
        for name in ("author_system", "author_task", "judge_system", "judge_task")
    }


def test_the_soroban_prompts_name_the_soroban_rule_attribute():
    prompts = _prompts(SOROBAN_CVLR)
    assert "use cvlr_soroban_derive::rule;" in prompts["author_system"]
    assert "Certora Soroban Prover" in prompts["author_system"]
    assert "Soroban contract `token`" in prompts["judge_task"]


def test_the_soroban_prompts_offer_no_tool_a_soroban_run_does_not_bind():
    # No tuning files (so no summaries) and no editor charter yet (so no program edits): a prompt
    # that names either sends the author after a tool that is not there.
    for name, text in _prompts(SOROBAN_CVLR).items():
        assert "summarize_for_prover" not in text, name
        assert "code_editor" not in text, name


def test_the_soroban_prompts_teach_the_scaffolds_arbitrary_values():
    prompts = _prompts(SOROBAN_CVLR)
    assert "crate::certora::soroban_nondet" in prompts["author_system"]
    assert "Config::nondet()" in prompts["author_system"]
    # The judge must not send the author after these as invented names.
    assert "soroban_nondet" in prompts["judge_system"]
    # cvlr's own rule forms write a section the Soroban prover does not read.
    assert "cvlr_rules!" in prompts["author_system"]


def test_the_soroban_author_reads_balances_through_the_token_model_only_when_there_is_one(tmp_path):
    without = _prompts(SOROBAN_CVLR)["author_system"]
    assert "does not follow a call into another contract" in without
    assert "cannot be proven here" in without
    assert "balance_of" not in without

    _token_project(tmp_path)
    _scaffolded(tmp_path, policy=WITH_TOKEN_MODEL)
    prompts = _prompts(SOROBAN_CVLR, package_root=tmp_path)
    author = prompts["author_system"]
    assert "the scaffold made `token` in `src/lib.rs` name `crate::certora::soroban_token_model`" in author
    assert "soroban_token_model::balance_of(&e, &token, &holder)" in author
    assert "cannot be proven here" not in author
    # The judge must not reject the model's helpers as the author reimplementing the contract.
    assert "soroban_token_model" in prompts["judge_system"]


def test_the_soroban_author_is_steered_off_the_assert_false_rejection_form():
    # This backend's conf runs the vacuity check, which reports a rule that can only end inside a
    # failing call as vacuous — so the spelling Certora's own panics confs use comes back failed here.
    prompts = _prompts(SOROBAN_CVLR)
    assert "cvlr_assert!(authorized)" in prompts["author_system"]
    assert "cvlr_assert!(false)" in prompts["judge_system"]


def test_the_solana_prompts_are_still_solanas():
    prompts = _prompts(SOLANA_CVLR)
    assert "summarize_for_prover" in prompts["author_system"]
    assert "Solana program `token`" in prompts["judge_task"]


def test_a_focused_soroban_author_is_told_its_properties_cannot_be_skipped():
    # A prioritized run protects its batch from record_skip and gates give_up on either chain, so
    # the Soroban author has to be told so too.
    focused = _prompts(SOROBAN_CVLR, focused=True)["author_task"]
    assert "`record_skip` will refuse them" in focused
    assert "sort='environment'" in focused
    assert "use `record_skip(property_title, reason)`" not in focused
    unfocused = _prompts(SOROBAN_CVLR)["author_task"]
    assert "use `record_skip(property_title, reason)`" in unfocused
    assert "will refuse them" not in unfocused


def test_the_soroban_prompts_refuse_a_harness_shim():
    # Shims are for Solana framework programs; no Soroban reference set carries one.
    with pytest.raises(ValueError, match="no harness shim"):
        SOROBAN_CVLR.prompts(
            None, [], program="token", module="unit_a", cvlr_versions="", caveats=(), conf={},
            package_root=Path("/nonexistent"), shim=object(), focused=False,  # type: ignore[arg-type]
        )


def test_each_chain_wraps_its_prompts_in_its_own_knowledge_bundle():
    """A bundle is written for one Prover. Soroban's is its recipe index alone, because that
    author's facts are inline in its system prompt."""
    def documents(chain):
        bound = chain.prompts(
            None, [], program="token", module="unit_a", cvlr_versions="",
            caveats=(), conf={}, package_root=Path("/nonexistent"), shim=None, focused=False,
        )
        marker = object()
        wrapped = bound.context(marker)
        assert wrapped[-1] is marker
        return [d for d in wrapped if isinstance(d, str)]

    (soroban,) = documents(SOROBAN_CVLR)
    assert "Retrieval ID: S1" in soroban
    assert "Solana" not in soroban.replace("The manual was written for Solana", "")
    solana = documents(SOLANA_CVLR)
    assert len(solana) == 2 and "Certora Solana Prover" in solana[0]
    assert "Retrieval ID: K1" in solana[1] and "Retrieval ID: S1" not in solana[1]


def _backend(chain):
    return CvlrBackend(
        chain=chain, artifact_store=None, prover_opts=None, sandbox=None,  # type: ignore[arg-type]
        cex_analysis=None, reference=None, editing=None, work_dir=None,  # type: ignore[arg-type]
    )


def test_the_backend_takes_its_guidance_and_cache_keys_from_the_chain():
    soroban, solana = _backend(SOROBAN_CVLR), _backend(SOLANA_CVLR)
    assert soroban.backend_guidance is SOROBAN_CVLR_GUIDANCE
    assert solana.backend_guidance == solana_cvlr_guidance()
    # Separate keys: the two analyses are different models, and a shared key would replay one as
    # the other.
    assert soroban.analysis_spec.analysis_key != solana.analysis_spec.analysis_key


def test_only_solana_hoists_shared_properties_into_a_protocol_unit():
    assert _backend(SOROBAN_CVLR).shared_unit is None
    assert _backend(SOLANA_CVLR).shared_unit is not None


def _formalizer(chain, tree: Path, *, target_directory: Path | None = None):
    project = tree.parent / "project"
    deps = SimpleNamespace(
        chain=chain,
        package_dir=Path("contracts/token"),
        preflight=SimpleNamespace(
            package="token",
            artifact_stem="token",
            workspace_root=project,
            target_directory=target_directory or project / "target",
        ),
    )
    return SimpleNamespace(deps=deps, build=SimpleNamespace(session=SimpleNamespace(workdir=tree)))


def test_a_soroban_submission_is_a_wasm_build_of_the_tree_with_no_summaries(tmp_path):
    tree = tmp_path / "build"
    sub = CvlrFormalizer._submission(
        _formalizer(SOROBAN_CVLR, tree),  # type: ignore[arg-type]
        HarnessModule("mint"), "Mint", has_tuning=False,
    )
    assert sub.summaries == ()
    ident = sub.wasm
    assert ident is not None
    # The build runs in the tree, so a target directory inside the project moves with it.
    assert ident.workspace_root == tree
    assert ident.target_directory == tree / "target"
    assert ident.package_dir == Path("contracts/token")
    assert sub.manifest_path == tree / "contracts/token/Cargo.toml"


def test_a_target_directory_outside_the_project_stays_where_it_is(tmp_path):
    elsewhere = tmp_path / "shared-target"
    sub = CvlrFormalizer._submission(
        _formalizer(SOROBAN_CVLR, tmp_path / "build", target_directory=elsewhere),  # type: ignore[arg-type]
        HarnessModule("mint"), "Mint", has_tuning=False,
    )
    assert sub.wasm is not None
    assert sub.wasm.target_directory == elsewhere


def test_a_solana_submission_still_names_its_units_summaries(tmp_path):
    sub = CvlrFormalizer._submission(
        _formalizer(SOLANA_CVLR, tmp_path / "build"),  # type: ignore[arg-type]
        HarnessModule("mint"), "Mint", has_tuning=True,
    )
    assert sub.wasm is None
    assert len(sub.summaries) == 1


def test_a_target_without_tuning_files_binds_no_summary_tool():
    target = SimpleNamespace(tuning=None, chain="soroban")
    names = [t.name for t in gate_tools(target, SimpleNamespace(), None)]  # type: ignore[arg-type]
    assert "summarize_for_prover" not in names
    assert {"cargo_check", "verify_rules", "adjust_prover_config"} <= set(names)


@pytest.mark.asyncio
async def test_staging_refuses_summaries_a_target_has_nowhere_to_put(tmp_path):
    target = HarnessTarget(
        session=None, package="token", package_root=tmp_path,  # type: ignore[arg-type]
        chain="soroban", tuning=None, unit=None, tree=None, build_sem=asyncio.Semaphore(1),  # type: ignore[arg-type]
    )
    permit = BuildPermit(target)
    await permit.acquire()
    try:
        with pytest.raises(ValueError, match="reads none"):
            await permit.stage("", summaries=[object()])  # type: ignore[list-item]
    finally:
        permit.release()


def test_the_soroban_cli_asks_for_a_contract():
    parser = entry.build_parser("soroban")
    assert "Soroban Prover" in (parser.description or "")
    args = parser.parse_args(["/proj", "contracts/token/src/lib.rs:Token"])
    assert args.main_contract == "contracts/token/src/lib.rs:Token"


def test_a_package_name_passed_as_a_soroban_contract_gets_the_soroban_repair():
    # The Solana repair (underscore the package name) is wrong here: a contract is named by its
    # contract type, which no package name spells.
    with pytest.raises(ValueError, match="cannot name a contract") as e:
        entry.parse_main_program("src/lib.rs:soroban-token", "soroban")
    assert "#[contract]" in str(e.value)
    assert "src/lib.rs:soroban_token" not in str(e.value)


def test_a_soroban_build_is_not_granted_platform_tools(monkeypatch):
    monkeypatch.delenv("COMPOSER_SANDBOX_PROVIDER", raising=False)
    assert PLATFORM_TOOLS_ROOT not in entry.build_confinement("soroban").extra_ro
    assert PLATFORM_TOOLS_ROOT in entry.build_confinement("solana").extra_ro
