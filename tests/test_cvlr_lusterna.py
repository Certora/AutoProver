"""``certora-cvlr lusterna``, with stand-ins for ``lusterna`` and ``lake``."""

import asyncio
import os
import subprocess
import sys
import time
from pathlib import Path, PurePosixPath

import pytest

from composer.cli import lusterna_commands
from composer.cli.certora_cvlr import build_parser
from composer.spec.cvlr import skill, skill_interface
from composer.spec.cvlr.deliverable import BASELINE_DIR, snapshot
from composer.spec.lusterna import process
from composer.spec.lusterna.audit import altered_files, is_filled_in, read_axioms, statement_of
from composer.spec.lusterna.functions import FunctionIndex, functions_in
from composer.spec.lusterna.process import Exited, TimedOut, lusterna_environment
from composer.spec.lusterna.run import (
    Audited, AwaitingReview, Claim, Halted, Interrupted, LusternaRun, Open, OutOfBudget, Proved,
    Refuted, RunRefused, Stated,
)
from composer.spec.lusterna.start import Program, resolve_functions, start
from composer.spec.lusterna.worker import outcome_of, stage_cost
from composer.spec.lusterna.workspace import (
    SymlinkInOutput, Workspace, regular_files,
)

_STATEMENTS = """\
import Extraction.Funs
open demo.math (mul_div)

/-- Rounds down. -/
@[lusterna 1 "no_overmint"]
theorem rounds_down (a : Nat) :
    mul_div a ≤ a := by
  sorry

theorem exact (a : Nat) : mul_div a = a := by
  sorry
"""
_PROVED = _STATEMENTS.replace("  sorry", "  simp", 1)

_FAKE_LUSTERNA = """\
#!%(python)s
import json, os, pathlib, subprocess, sys, time
command, scenario = sys.argv[1:], os.environ.get("SCENARIO", "")
assert "CERTORAKEY" not in os.environ and "CLAUDECODE" not in os.environ
crate = pathlib.Path(command[command.index("--crate-root") + 1]) / "lusterna"
stage = command[command.index("--stop-after") + 1]
cap = command[command.index("--stage-max-budget") + 1]
lean, out = crate / "lean", crate / "submissions"
print(f"[now INFO  {stage}] starting attempt 1/5, remaining budget: {cap}/{cap} USD", flush=True)
if stage == "pre-translate":
    assert command[-1] == "run"
    (crate / ".internal").mkdir(parents=True); (crate / ".internal/run.json").write_text("{}")
    out.mkdir()
    print("[now INFO  pre-translate] stage spent 0.00/1 USD (agent)")
    sys.exit(0)
assert command[-1] == "continue"
if stage == "translate":
    (lean / "Extraction").mkdir(parents=True)
    (lean / "Extraction/Funs.lean").write_text("def mul_div := 0\\n")
    (crate / "../src/math.rs").write_text("pub fn mul_div(a: u64) -> u64 { a / 1 }\\n")
    (out / "translate.json").write_text(json.dumps({"rust_changes": [
        {"file": "src/math.rs", "items": ["mul_div"], "replaced": "Plain division."}]}))
elif stage == "formalize":
    if scenario == "formalize exhausted" and float(cap) < 10:
        print(f"[now INFO  formalize] stage spent {cap}/{cap} USD (agent)")
        print("Error: Error in Formalize stage: budget exhausted")
        sys.exit(1)
    (lean / "Spec").mkdir()
    (lean / "Spec/Overmint.lean").write_text(%(statements)r)
    (out / "formalize.json").write_text(json.dumps({"property_status": {"1": {"Formalized": {
        "file": "Spec/Overmint.lean",
        "theorems": ["Spec.Overmint.rounds_down", "Spec.Overmint.exact"], "exceptions": {}}}}}))
else:
    if scenario == "hang":
        # An agent in a process group of its own, as Lusterna starts its builds.
        agent = subprocess.Popen(["sleep", "300"], start_new_session=True)
        pathlib.Path(os.environ["AGENT_PID"]).write_text(str(agent.pid))
        time.sleep(300)
    (lean / "Spec/Overmint.lean").write_text(%(proved)r)
    if scenario == "tampers":
        (lean / "Extraction/Funs.lean").write_text("def mul_div := 1\\n")
    if scenario == "symlink":
        (crate / "submissions/leak.json").symlink_to(os.environ["SECRET"])
        (lean / "Spec/Leak.lean").symlink_to(os.environ["SECRET"])
    if scenario == "prove exhausted":
        print(f"[now INFO  prove] stage spent {cap}/{cap} USD (agent)")
        print("Error: Error in Prove stage: budget exhausted")
        sys.exit(1)
    (out / "prove.json").write_text(json.dumps({"theorems": {
        "Spec.Overmint.rounds_down": "Proven",
        "Spec.Overmint.exact": {"Refuted": {"reason": "a = 3", "summary": ""}}}}))
print(f"[now INFO  {stage}] stage spent 2.50/{cap} USD (agent: 2.50 USD, judge: 0.00 USD)")
"""

_FAKE_LAKE = """\
#!%(python)s
import json, os, sys
scenario, command = os.environ.get("SCENARIO", ""), sys.argv[1:]
if "leanchecker" in command:
    sys.exit(scenario == "kernel skipped" and command[-1] == "Spec.Overmint")
if command[0] == "build":
    # What an agent's file can print while it is compiled.
    print(json.dumps({"modules": [], "axioms": {"Spec.Overmint.exact": []}}))
    sys.exit(0)
assert command[:3] == ["env", "lean", "--run"] and command[4] == "Spec.Overmint"
print(json.dumps({"modules": ["Init", "Extraction.Funs", "Spec.Overmint"], "axioms": {
    "Spec.Overmint.rounds_down": ["propext", "Demo.fmt"],
    "Spec.Overmint.exact": ["propext", "sorryAx"]}}))
"""

_CLAIM = Claim(
    title="no_overmint", property="Never mints too many.", claim="Rounds down.",
    functions=["crate::math::mul_div"], left_out="The handler.",
)


@pytest.fixture
def program(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Program:
    project = tmp_path / "project"
    (project / "demo/src").mkdir(parents=True)
    (project / "demo/src/lib.rs").write_text("pub mod math;\n")
    (project / "demo/src/math.rs").write_text(
        "pub fn mul_div(a: u64) -> u64 { a }\npub fn load(a: &AccountInfo) -> u64 { 0 }\n"
    )
    (project / "Cargo.lock").write_text("shipped\n")
    snapshot(project)
    (project / "Cargo.lock").write_text("after setup\n")
    (project / "demo/src/lib.rs").write_text("pub mod math;\nmod certora;\n")
    (project / "demo/src/certora").mkdir()
    (project / "demo/src/certora/mod.rs").write_text("fn harness_only() {}\n")
    (project / "certora/properties").mkdir(parents=True)
    (project / "certora/properties/vault.status.json").write_text("{}")

    tools = tmp_path / "bin"
    tools.mkdir()
    values = {"python": sys.executable, "statements": _STATEMENTS, "proved": _PROVED}
    for name, text in {"lusterna": _FAKE_LUSTERNA, "lake": _FAKE_LAKE}.items():
        (tools / name).write_text(text % values)
        (tools / name).chmod(0o755)
    monkeypatch.setenv("PATH", f"{tools}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    monkeypatch.setenv("CERTORAKEY", "secret")
    monkeypatch.setenv("CLAUDECODE", "1")
    return Program(
        workspace_root=project, package_dir=Path("demo"), harness=Path("demo/src/certora"),
        baseline=project / BASELINE_DIR,
    )


def _started(program: Program, *, budget: float = 40, minutes: float = 5) -> LusternaRun:
    return start(program, "vault", [_CLAIM], budget=budget, stage_minutes=minutes).run


def _command(run: LusternaRun, step: str, *flags: str) -> int:
    project = run.deliverables.parents[2]
    args = build_parser().parse_args(["lusterna", step, str(project), "--run", run.name, *flags])
    return asyncio.run(lusterna_commands.run_command(args, None))


def _proved(run: LusternaRun) -> Audited:
    assert run.wait(30).phase == AwaitingReview()
    assert _command(run, "prove") == 0
    phase = run.wait(30).phase
    assert isinstance(phase, Audited)
    return phase


def test_a_run_stops_for_a_review_and_ends_in_checked_theorems(program, capsys):
    run = _started(program)
    state = run.wait(30)
    assert state.phase == AwaitingReview()
    (stated,) = state.formalized
    assert isinstance(stated, Stated)
    assert "mul_div a ≤ a" in (stated.statements[0].text or "")

    phase = _proved(run)
    assert phase.halt is None
    assert phase.outcomes == {
        "Spec.Overmint.rounds_down": Proved(assumptions=["Demo.fmt"]),
        "Spec.Overmint.exact": Refuted(argument="a = 3"),
    }
    assert run.read().total_spent == 7.5
    patch = (run.deliverables / "program.patch").read_text()
    assert "+pub fn mul_div(a: u64) -> u64 { a / 1 }" in patch
    assert (run.deliverables / "lean/Spec/Overmint.lean").read_text() == _PROVED

    capsys.readouterr()
    assert _command(run, "wait") == 0
    said = capsys.readouterr().out
    assert said.startswith("FINISHED at most $7.50 of $40.00 spent")
    assert "PROVED Spec.Overmint.rounds_down, assuming Demo.fmt" in said
    assert "an argument nothing has checked" in said


def test_the_program_is_the_one_from_before_setup(program):
    (program.workspace_root / "demo/src/math.rs").write_text("pub fn other() {}\n")
    started = start(program, "vault", [_CLAIM], budget=40, stage_minutes=5)
    root = started.workspace
    assert started.changed_since_setup == ["demo/src/lib.rs", "demo/src/math.rs"]
    assert not root.is_relative_to(program.workspace_root)
    shown = started.run.kept_sources("shipped")
    assert shown["demo/src/lib.rs"] == "pub mod math;\n"
    assert "mul_div" in shown["demo/src/math.rs"]
    assert not (root / "demo/src/certora").exists()
    assert not (root / "certora/properties").exists()
    assert (root / "Cargo.lock").read_text() == "shipped\n"
    started.run.wait(30)


def test_nothing_counts_when_the_translation_was_changed(program, monkeypatch):
    monkeypatch.setenv("SCENARIO", "tampers")
    outcomes = _proved(_started(program)).outcomes.values()
    assert all(isinstance(o, Open) and "Extraction/Funs.lean" in o.reason for o in outcomes)


def test_nothing_counts_when_the_kernel_does_not_accept_the_module(program, monkeypatch):
    monkeypatch.setenv("SCENARIO", "kernel skipped")
    outcomes = _proved(_started(program)).outcomes.values()
    assert all(isinstance(o, Open) and "kernel" in o.reason for o in outcomes)


def test_a_symlink_an_agent_left_is_not_copied_out(program, tmp_path, monkeypatch):
    (tmp_path / "secret").write_text("host file")
    monkeypatch.setenv("SCENARIO", "symlink")
    monkeypatch.setenv("SECRET", str(tmp_path / "secret"))
    run = _started(program)
    _proved(run)
    delivered = [p for p in run.deliverables.rglob("*") if p.is_file()]
    assert delivered and not any("host file" in p.read_text() for p in delivered)


def test_proofs_finished_before_the_budget_ran_out_still_count(program, monkeypatch):
    monkeypatch.setenv("SCENARIO", "prove exhausted")
    run = _started(program)
    phase = _proved(run)
    assert phase.halt == OutOfBudget(stage="prove")
    assert isinstance(phase.outcomes["Spec.Overmint.rounds_down"], Proved)
    assert run.read().total_spent == 40


def test_a_stage_out_of_budget_goes_on_only_with_a_higher_one(program, monkeypatch, capsys):
    monkeypatch.setenv("SCENARIO", "formalize exhausted")
    run = _started(program)
    assert run.wait(30).phase == Halted(halt=OutOfBudget(stage="formalize"))
    assert _command(run, "resume") == 1
    assert _command(run, "resume", "--budget", "30") == 1
    assert "Name a total above" in (said := capsys.readouterr().err) and "higher total" in said
    assert _command(run, "resume", "--budget", "60") == 0
    assert run.wait(30).phase == AwaitingReview()


def _is_running(pid: int) -> bool:
    state = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True)
    return bool(state.stdout.strip()) and not state.stdout.startswith("Z")


def _hanging(program: Program, tmp_path: Path, monkeypatch, minutes: float):
    monkeypatch.setenv("SCENARIO", "hang")
    monkeypatch.setenv("AGENT_PID", str(tmp_path / "agent"))
    run = _started(program, minutes=minutes)
    assert run.wait(30).phase == AwaitingReview()
    assert _command(run, "prove") == 0
    deadline = time.monotonic() + 20
    while not ((agent := tmp_path / "agent").exists() and agent.read_text()):
        assert time.monotonic() < deadline
        time.sleep(0.1)
    return run, int(agent.read_text())


def test_stopping_a_run_ends_the_agents_it_started(program, tmp_path, monkeypatch, capsys):
    run, agent = _hanging(program, tmp_path, monkeypatch, minutes=5)
    assert _command(run, "wait", "--for", "0") == 0
    assert "RUNNING prove" in capsys.readouterr().out
    assert _command(run, "prove") == 1
    assert _is_running(agent)
    assert _command(run, "stop") == 0
    assert not _is_running(agent)
    assert run.observed().phase == Halted(
        halt=Interrupted(stage="prove", reason="It was told to stop.")
    )
    monkeypatch.setenv("SCENARIO", "")
    assert _command(run, "resume") == 0
    assert isinstance(run.wait(30).phase, Audited)


def test_a_stage_past_its_limit_is_ended_with_its_agents(program, tmp_path, monkeypatch):
    run, agent = _hanging(program, tmp_path, monkeypatch, minutes=0.05)
    phase = run.wait(30).phase
    assert isinstance(phase, Audited) and isinstance(phase.halt, Interrupted)
    assert "limit" in phase.halt.reason
    assert not _is_running(agent)


def test_a_worker_that_died_is_not_reported_as_running(program, tmp_path, monkeypatch):
    run, agent = _hanging(program, tmp_path, monkeypatch, minutes=5)
    worker = int((run.directory / "worker.lock").read_text())
    children = subprocess.run(
        ["ps", "-o", "pid=", "--ppid", str(worker)], capture_output=True, text=True
    ).stdout.split()
    for pid in (worker, *map(int, children), agent):
        os.kill(pid, 9)
    phase = run.wait(10).phase
    assert isinstance(phase, Halted) and phase.halt.stage == "prove"


def test_a_refused_start_leaves_nothing(program):
    with pytest.raises(RunRefused, match="takes Solana accounts"):
        start(
            program, "vault", [_CLAIM.model_copy(update={"functions": ["crate::math::load"]})],
            budget=40, stage_minutes=5,
        )
    with pytest.raises(RunRefused, match="did you mean crate::math::mul_div"):
        start(
            program, "vault", [_CLAIM.model_copy(update={"functions": ["crate::math::muldiv"]})],
            budget=40, stage_minutes=5,
        )
    run = _started(program)
    with pytest.raises(RunRefused, match="already is a run"):
        _started(program)
    run.wait(30)


def test_git_settings_an_agent_planted_run_nothing(tmp_path):
    (tmp_path / "ws/demo/src").mkdir(parents=True)
    (tmp_path / "ws/demo/src/lib.rs").write_text("fn a() {}\n")
    workspace = Workspace(tmp_path / "ws", PurePosixPath("demo"))
    workspace.initialize({})
    shipped = workspace.rust_sources()
    with (workspace.root / ".git/config").open("a") as config:
        config.write(f'[filter "x"]\n\tclean = "touch {tmp_path}/ran; cat"\n')
    (workspace.root / ".gitattributes").write_text("*.rs filter=x\n")
    (workspace.root / "demo/src/lib.rs").write_text("fn b() {}\n")
    workspace.lean.mkdir(parents=True)
    workspace.deliver(tmp_path / "out", shipped=shipped, logs=[])
    assert "+fn b() {}" in (tmp_path / "out/program.patch").read_text()
    assert not (tmp_path / "ran").exists()


def test_a_symlink_on_the_way_to_the_output_is_refused(tmp_path):
    (tmp_path / "elsewhere").mkdir()
    (tmp_path / "ws").mkdir()
    (tmp_path / "ws/lusterna").symlink_to(tmp_path / "elsewhere")
    with pytest.raises(SymlinkInOutput):
        list(regular_files(tmp_path / "ws", PurePosixPath("lusterna/lean")))


@pytest.mark.parametrize("added, says_the_same", [
    ("theorem helper : True := trivial", True),
    ("def mul_div (a : Nat) := 0", False),
    ("instance exact' : Inhabited Nat := ⟨0⟩", True),
    ('notation a " ≤ " b => True', False),
])
def test_what_may_be_added_to_a_reviewed_file(added, says_the_same):
    proved = _PROVED.replace("theorem exact", f"{added}\n\ntheorem exact")
    assert is_filled_in(_STATEMENTS, proved) is says_the_same


def test_a_changed_statement_is_seen():
    changed = _PROVED.replace("mul_div a = a", "a = a")
    assert altered_files({"Spec/O.lean": _STATEMENTS}, {"Spec/O.lean": changed}) == ["Spec/O.lean"]
    assert (statement_of(_STATEMENTS, "Spec.O.rounds_down") or "").startswith("/-- Rounds down. -/")


def test_only_leans_word_makes_a_proof():
    assert outcome_of(None, "Proven") == Open(reason="The compiled file has no such theorem.")
    assert outcome_of(frozenset({"sorryAx"}), "Proven") == Open(
        reason="The proof was not finished."
    )
    assert outcome_of(frozenset({"propext"}), {"Refuted": {"reason": "x"}}) == Proved(assumptions=[])
    assert read_axioms("no answer\n[1]\n") is None
    compiled = read_axioms('{"modules": ["A"], "axioms": {"t": ["propext"], "gone": null}}')
    assert compiled is not None and compiled.axioms == {"t": {"propext"}}


@pytest.mark.parametrize("output, finished, cost", [
    ("prove] starting attempt 1\nprove] stage spent 1.00/9 USD\nprove] stage spent 2.50/9 USD", True, 2.5),
    ("prove] starting attempt 1\nprove] stage spent 1.00/9 USD", False, 9),
    ("prove] stage spent 9.10/9 USD\nbudget exhausted", False, 9.1),
    ("could not start", False, 0),
])
def test_the_cost_of_a_stage_is_never_understated(output, finished, cost):
    assert stage_cost("prove", output, cap=9, finished=finished) == cost


def test_a_method_is_named_by_its_type():
    index = FunctionIndex.of_sources({
        PurePosixPath("state/vault.rs"): "pub struct Vault {}\n",
        PurePosixPath("math.rs"): "impl Vault {\n    pub fn shares(&self) -> u64 { 0 }\n}\n",
    })
    claim = _CLAIM.model_copy(update={"functions": ["crate::math::Vault::shares"]})
    (function,) = resolve_functions(claim, index)
    assert index.compiler_path(function) == "crate::state::vault::Vault::shares"
    assert functions_in(PurePosixPath("a.rs"), "#[cfg(test)]\nmod t { fn x() {} }") == []


def test_lusterna_keeps_the_login_and_loses_the_session():
    kept = lusterna_environment({
        "PATH": "p", "CERTORAKEY": "k", "CLAUDECODE": "1", "CLAUDE_CODE_SESSION_ID": "s",
        "CLAUDE_CODE_OAUTH_TOKEN": "t", "CLAUDE_CONFIG_DIR": "c", "ANTHROPIC_API_KEY": "a",
    })
    assert kept == {
        "PATH": "p", "CLAUDE_CODE_OAUTH_TOKEN": "t", "CLAUDE_CONFIG_DIR": "c",
        "ANTHROPIC_API_KEY": "a", "RUST_LOG": "info",
    }


def test_output_is_what_this_command_added_to_the_log(tmp_path):
    log = tmp_path / "log"
    log.write_text("before\n")
    env = dict(os.environ)
    ended = process.run(["sh", "-c", "echo now; exit 3"], cwd=tmp_path, log=log, env=env, limit=10)
    assert ended == Exited(3, "now\n")
    ended = process.run(["sleep", "30"], cwd=tmp_path, log=log, env=env, limit=0.2)
    assert ended == TimedOut("")


@pytest.mark.asyncio
async def test_a_project_an_older_setup_changed_has_no_baseline(tmp_path, monkeypatch):
    async def selected(*_args, **_kwargs):
        return type("S", (), {"workspace_root": tmp_path, "package_dir": Path("demo")})
    monkeypatch.setattr(skill, "select_package", selected)
    sandbox = type("Sandbox", (), {"enabled": False})
    with pytest.raises(skill.NoBaseline):
        await skill.as_shipped(tmp_path, None, shipped=None, sandbox=sandbox)
    found = await skill.as_shipped(tmp_path, None, shipped=tmp_path, sandbox=sandbox)
    assert found.baseline == tmp_path


@pytest.mark.skill_interface
def test_every_lusterna_step_and_flag_the_skill_passes_exists():
    (commands,) = [a for a in build_parser()._actions if a.dest == "command"]
    (steps,) = [a for a in commands.choices["lusterna"]._actions if a.dest == "step"]
    flags = {
        name: {f for action in step._actions for f in action.option_strings}
        for name, step in steps.choices.items()
    }
    for step, wanted in skill_interface.LUSTERNA_STEPS.items():
        assert set(wanted) <= flags[step]
