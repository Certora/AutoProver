"""Running Lusterna on the claims chosen for a unit, with a stand-in for its tools."""

import asyncio
import json
import stat
import subprocess
from pathlib import Path, PurePosixPath

import pytest
from langchain_core.runnables import RunnableLambda

from composer.spec.blocker import Blocker, BlockerKind
from composer.spec.lusterna import claims, desk as desk_module, review, select
from composer.spec.lusterna.audit import altered_files, is_filled_in, parse_axioms, statement_of
from composer.spec.lusterna.claims import (
    CheckedClaim, ClaimCheck, Contradicted, Overstated, ProposedClaim, Stands, validate_check,
)
from composer.spec.lusterna.desk import LusternaDesk, Unsettled
from composer.spec.lusterna.engine import LusternaEngine, outcome_of, stage_spend
from composer.spec.lusterna.functions import FunctionIndex, functions_in
from composer.spec.lusterna.launcher import Exited, Launcher, Stopped
from composer.spec.lusterna.review import ReviewedStatement, StatementReview
from composer.spec.lusterna.select import (
    Candidate, LeftOpen, ProverOutlook, TimedOutRule, Triage, TriageReport,
)
from composer.spec.lusterna.workspace import copy_as_shipped
from composer.spec.source.report.build import build_report
from composer.spec.source.report.render import render_html
from composer.spec.source.report.schema import (
    ClaimDisputed, ClaimRestated, LeanOpen, LeanProved, LeanRefuted,
)
from composer.spec.types import PropertyFormulation
from composer.templates.loader import load_jinja_template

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

#: Plays ``lusterna`` and ``lake``. ``$SCENARIO`` picks how the proving step ends.
_FAKE = """\
#!/usr/bin/env python3
import json, os, pathlib, sys, time
root = pathlib.Path(sys.argv[1]); os.chdir(root)
command = sys.argv[2:]
scenario = os.environ.get("SCENARIO", "")
if command[0] == "lake":
    if "build" in command:
        sys.exit(0)
    assert "import Spec.Overmint" in pathlib.Path(command[-1]).read_text()
    print("'Spec.Overmint.rounds_down' depends on axioms: [propext,\\n Demo.fmt]")
    hole = "" if scenario == "all proved" else ", sorryAx"
    print(f"'Spec.Overmint.exact' depends on axioms: [propext{hole}]")
    sys.exit(0)
crate = pathlib.Path(command[command.index("--crate-root") + 1]) / "lusterna"
stage = command[command.index("--stop-after") + 1]
cap = command[command.index("--stage-max-budget") + 1]
lean, out = crate / "lean", crate / "submissions"
print(f"[now INFO  {stage}] starting attempt 1/5, remaining budget: {cap}/{cap} USD", flush=True)
if stage == "translate":
    assert json.loads(pathlib.Path("lusterna.json").read_text())["entrypoints"] == ["crate::math::mul_div"]
    (lean / "Extraction").mkdir(parents=True); out.mkdir()
    os.rename("lusterna.json", crate / "lusterna.json")
    (lean / "Extraction/Funs.lean").write_text("def mul_div := 0\\n")
    (crate / "../src/math.rs").write_text("pub fn mul_div(a: u64) -> u64 { a / 1 }\\n")
    (out / "translate.json").write_text(json.dumps({"rust_changes": [
        {"file": "src/math.rs", "items": ["mul_div"], "replaced": "Plain division."}]}))
elif stage == "formalize":
    (lean / "Spec").mkdir()
    (lean / "Spec/Overmint.lean").write_text(STATEMENTS)
    (out / "formalize.json").write_text(json.dumps({"property_status": {"1": {"Formalized": {
        "file": "Spec/Overmint.lean",
        "theorems": ["Spec.Overmint.rounds_down", "Spec.Overmint.exact"], "exceptions": {}}}}}))
else:
    if scenario == "hang":
        (lean / "Spec/Overmint.lean").write_text(PROVED)
        time.sleep(60)
    (lean / "Spec/Overmint.lean").write_text(PROVED)
    if scenario == "tampers":
        (lean / "Extraction/Funs.lean").write_text("def mul_div := 1\\n")
    if scenario == "out of budget":
        print(f"[now INFO  prove] stage spent {cap}/{cap} USD (agent)")
        print("Error: Error in Prove stage: budget exhausted")
        sys.exit(1)
    (out / "prove.json").write_text(json.dumps({"theorems": {
        "Spec.Overmint.rounds_down": "Proven",
        "Spec.Overmint.exact": {"Refuted": {"reason": "a = 3", "summary": ""}}}}))
print(f"[now INFO  {stage}] stage spent 2.50/{cap} USD (agent: 2.50 USD, judge: 0.00 USD)")
"""


def _program(path: Path, text: str) -> Path:
    path.write_text(text)
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


@pytest.fixture
def engine(tmp_path: Path) -> LusternaEngine:
    project = tmp_path / "project"
    (project / "demo/src/certora").mkdir(parents=True)
    (project / "demo/src/math.rs").write_text("pub fn mul_div(a: u64) -> u64 { a }\n")
    (project / "demo/src/certora/mod.rs").write_text("fn harness_only() {}\n")
    (project / "target").mkdir()
    (project / "certora/cvlr/lusterna").mkdir(parents=True)
    shipped = tmp_path / "shipped"
    copy_as_shipped(
        project, shipped, baseline=project / "none", deliverables=PurePosixPath("certora/cvlr"),
        harness=PurePosixPath("demo/src/certora"),
    )
    return LusternaEngine(
        launcher=Launcher(_program(
            tmp_path / "launcher",
            _FAKE.replace("write_text(STATEMENTS)", f"write_text({_STATEMENTS!r})")
            .replace("write_text(PROVED)", f"write_text({_PROVED!r})"),
        )),
        shipped=shipped,
        crate=PurePosixPath("demo"),
        harness_modules=("certora",),
        work_dir=tmp_path / "work",
        project=project,
        deliverables=PurePosixPath("certora/cvlr/lusterna"),
    )


_PROPERTY = PropertyFormulation(
    title="no_overmint", sort="safety_property", description="never mints too many"
)


def _candidate(outlook: ProverOutlook) -> Candidate:
    return Candidate(
        kind="candidate", functions=["crate::math::mul_div"], claim="rounds down",
        left_out="the handler", importance=50, outlook=outlook,
    )


class _Model:
    """Answers the three structured calls."""

    def __init__(self, outlook: ProverOutlook = ProverOutlook.UNCERTAIN, fidelity="faithful"):
        self.outlook, self.fidelity, self.asked = outlook, fidelity, []
        self.verdict = Stands(kind="stands")

    def bind(self, _llm, schema):
        def answer(_messages):
            self.asked.append(schema)
            if schema is TriageReport:
                return TriageReport(triaged=[Triage(
                    property_title="no_overmint", rules=["r"] if self.rules else [],
                    decision=_candidate(self.outlook),
                )])
            if schema is ClaimCheck:
                return ClaimCheck(claims=[
                    CheckedClaim(property_title="no_overmint", verdict=self.verdict)
                ])
            return StatementReview(statements=[
                ReviewedStatement(theorem=f"Spec.Overmint.{t}", why="w", fidelity=self.fidelity)
                for t in ("rounds_down", "exact")
            ])
        return RunnableLambda(answer)

    rules = True


@pytest.fixture
def model(monkeypatch: pytest.MonkeyPatch) -> _Model:
    model = _Model()
    monkeypatch.setattr(select, "with_structured_output", lambda llm, s: model.bind(llm, s))
    monkeypatch.setattr(review, "with_structured_output", lambda llm, s: model.bind(llm, s))
    monkeypatch.setattr(claims, "with_structured_output", lambda llm, s: model.bind(llm, s))
    return model


_TIMED_OUT = Unsettled("mul_div(1)", [TimedOutRule("r", None)], [], {})
_LEFT_OPEN = Unsettled(
    "mul_div(1)", [], [LeftOpen("no_overmint", "x", Blocker(kind=BlockerKind.TIMEOUT, functions=[]))], {}
)


async def _html(lean_runs) -> str:
    async def no_verdicts(_):
        return {}
    report = await build_report(
        contract_name="demo", backend="prover", components=[], llm=None,
        fetch_verdicts=no_verdicts, lean_runs=lean_runs,
    )
    assert report.coverage.total_rules == 0
    return render_html(type(report).model_validate_json(report.model_dump_json()))


async def _runs(engine: LusternaEngine, *, wait: float = 60, budget: float = 40, work=(_TIMED_OUT,)):
    async with LusternaDesk(engine, budget=budget, wait=wait) as desk:
        unit = desk.unit("Vault", "vault", [_PROPERTY], lambda: None)
        for w in work:
            (unit.timed_out if w.timed_out else unit.finished)(w)
        return await desk.settle()


@pytest.mark.asyncio
async def test_a_timeout_ends_in_checked_theorems(engine, model):
    (run,) = await _runs(engine)
    assert run.ended_early is None
    assert run.spent_usd == 7.5
    (attempt,) = run.attempts
    assert [s.outcome for s in attempt.statements] == [
        LeanProved(assumptions=["Demo.fmt"]), LeanRefuted(argument="a = 3"),
    ]
    assert "mul_div a ≤ a" in attempt.statements[0].text
    assert [r.items for r in run.rewritten] == [["mul_div"]]
    delivered = engine.project / run.artifacts
    assert "+pub fn mul_div(a: u64) -> u64 { a / 1 }" in (delivered / "program.patch").read_text()
    assert (delivered / "lean/Spec/Overmint.lean").read_text() == _PROVED
    assert not (delivered / "lean/AxiomQuery.lean").exists()


@pytest.mark.asyncio
async def test_proofs_finished_before_the_budget_ran_out_still_count(engine, model, monkeypatch):
    monkeypatch.setenv("SCENARIO", "out of budget")
    (run,) = await _runs(engine)
    assert "used up its budget of $35.00" in run.ended_early
    assert run.spent_usd == 40
    proved, unproved = run.attempts[0].statements
    assert isinstance(proved.outcome, LeanProved)
    assert unproved.outcome == LeanOpen(reason="The proof was not finished.")


@pytest.mark.asyncio
async def test_the_wait_ends_a_run_and_keeps_its_proofs(engine, model, monkeypatch):
    monkeypatch.setenv("SCENARIO", "hang")
    (run,) = await _runs(engine, wait=3)
    assert "before the `prove` step finished" in run.ended_early
    assert isinstance(run.attempts[0].statements[0].outcome, LeanProved)


@pytest.mark.asyncio
async def test_nothing_counts_when_the_translation_was_changed(engine, model, monkeypatch):
    monkeypatch.setenv("SCENARIO", "tampers")
    (run,) = await _runs(engine)
    assert all(
        "Extraction/Funs.lean" in s.outcome.reason for s in run.attempts[0].statements
    )


@pytest.mark.asyncio
async def test_statements_that_miss_the_claim_are_not_proved(engine, model):
    model.fidelity = "unfaithful"
    (run,) = await _runs(engine)
    assert run.spent_usd == 5
    assert "none was proved" in run.ended_early
    assert all(isinstance(s.outcome, LeanOpen) for s in run.attempts[0].statements)


def _claim_given_to_lusterna(engine: LusternaEngine, run) -> str:
    return json.loads((engine.project / run.artifacts / "lusterna.json").read_text())[
        "properties"][0]["natspec"]


@pytest.mark.asyncio
async def test_an_overstated_claim_is_narrowed_before_the_run(engine, model):
    model.verdict = Overstated(kind="overstated", counterexample="a = 0", restated="rounds down for a > 0")
    (run,) = await _runs(engine)
    (attempt,) = run.attempts
    assert attempt.claim == "rounds down for a > 0"
    assert attempt.doubt == ClaimRestated(first_claim="rounds down", counterexample="a = 0")
    assert _claim_given_to_lusterna(engine, run).endswith("Claim: rounds down for a > 0")
    assert "Possible counterexample to the first claim" in await _html([run])


@pytest.mark.asyncio
async def test_a_claim_that_shows_a_violation_is_kept(engine, model):
    model.verdict = Contradicted(kind="contradicted", counterexample="a = 7")
    (run,) = await _runs(engine)
    (attempt,) = run.attempts
    assert attempt.claim == "rounds down"
    assert attempt.doubt == ClaimDisputed(counterexample="a = 7")
    assert _claim_given_to_lusterna(engine, run).endswith("Claim: rounds down")
    assert "Possible violation of the property" in await _html([run])


@pytest.mark.asyncio
async def test_a_failing_claim_check_does_not_stop_the_run(engine, model, monkeypatch):
    def fail(_llm, _schema):
        raise RuntimeError("no model")
    monkeypatch.setattr(claims, "with_structured_output", fail)
    (run,) = await _runs(engine)
    assert run.ended_early is None
    assert run.attempts[0].doubt is None


@pytest.mark.parametrize("checked, problem", [
    ([], "not decided"),
    ([CheckedClaim(property_title="p", verdict=Stands(kind="stands"))] * 2, "more than once"),
    ([CheckedClaim(property_title="p", verdict=Overstated(
        kind="overstated", counterexample="x", restated=" c "))], "not restated"),
    ([CheckedClaim(property_title="q", verdict=Stands(kind="stands"))], "not properties"),
])
def test_a_claim_check_must_decide_every_claim(checked, problem):
    assert problem in validate_check(ClaimCheck(claims=checked), [ProposedClaim("p", "d", "c", [], [], [])])


@pytest.mark.asyncio
@pytest.mark.parametrize("fidelity, settled", [("faithful", ["no_overmint"]), ("narrower", [])])
async def test_the_unit_is_told_of_claims_proved_in_full(
    engine, model, monkeypatch, fidelity, settled
):
    model.fidelity = fidelity
    monkeypatch.setenv("SCENARIO", "all proved")
    async with LusternaDesk(engine, budget=40, wait=60) as desk:
        unit = desk.unit("Vault", "vault", [_PROPERTY], lambda: None)
        other = desk.unit("Farm", "farm", [_PROPERTY], lambda: None)
        assert unit.established() == []
        unit.timed_out(_TIMED_OUT)
        await desk.settle()
        assert [a.property_title for a in unit.established()] == settled
        assert other.established() == []


@pytest.mark.asyncio
async def test_a_claim_with_an_unproved_statement_is_not_settled(engine, model):
    async with LusternaDesk(engine, budget=40, wait=60) as desk:
        unit = desk.unit("Vault", "vault", [_PROPERTY], lambda: None)
        unit.timed_out(_TIMED_OUT)
        await desk.settle()
        assert unit.established() == []


@pytest.mark.asyncio
async def test_a_unit_sends_one_run(engine, model):
    assert len(await _runs(engine, work=(_TIMED_OUT, _TIMED_OUT, _LEFT_OPEN))) == 1
    assert model.asked.count(TriageReport) == 1


@pytest.mark.asyncio
async def test_what_the_prover_will_likely_settle_waits_for_the_author_to_stop(engine, model):
    model.outlook = ProverOutlook.LIKELY
    assert await _runs(engine) == []


@pytest.mark.asyncio
async def test_a_property_left_open_is_sent_at_the_end(engine, model):
    model.rules = False
    assert len(await _runs(engine, work=(_LEFT_OPEN,))) == 1


@pytest.mark.asyncio
async def test_a_run_is_not_started_on_too_little_money(engine, model):
    (run,) = await _runs(engine, budget=desk_module.PER_CLAIM - 1)
    assert run.ended_early == "The Lusterna budget was used up."
    assert [a.property_title for a in run.attempts] == ["no_overmint"]
    assert run.artifacts is None


@pytest.fixture
def three_open(model, monkeypatch):
    """Three properties left open at the unit's end, each a candidate."""
    titles = ["a", "b", "no_overmint"]
    monkeypatch.setattr(select, "with_structured_output", lambda llm, s: RunnableLambda(
        lambda _messages: TriageReport(triaged=[
            Triage(property_title=t, rules=[], decision=_candidate(ProverOutlook.UNLIKELY))
            for t in titles
        ])
    ))
    return [
        PropertyFormulation(title=t, sort="safety_property", description=f"about {t}") for t in titles
    ], Unsettled("mul_div(1)", [], [
        LeftOpen(t, "x", Blocker(kind=BlockerKind.TIMEOUT, functions=[])) for t in titles
    ], {})


async def _finish(engine, three_open, budget):
    properties, work = three_open
    async with LusternaDesk(engine, budget=budget, wait=60) as desk:
        desk.unit("Vault", "vault", properties, lambda: None).finished(work)
        return await desk.settle()


@pytest.mark.asyncio
async def test_runs_follow_one_another_once_the_author_has_stopped(engine, three_open):
    runs = await _finish(engine, three_open, budget=40)
    assert [[a.property_title for a in r.attempts] for r in runs] == [["a", "b"], ["no_overmint"]]
    assert [r.artifacts for r in runs] == ["certora/cvlr/lusterna/vault", "certora/cvlr/lusterna/vault_2"]


@pytest.mark.asyncio
async def test_what_the_money_does_not_reach_is_reported(engine, three_open):
    runs = await _finish(engine, three_open, budget=13)
    assert [[a.property_title for a in r.attempts] for r in runs] == [["a"], ["b", "no_overmint"]]
    assert runs[1].ended_early == "The Lusterna budget was used up."


@pytest.mark.asyncio
async def test_a_rerun_takes_over_what_is_settled(engine, model):
    await _runs(engine)
    model.asked.clear()
    (again,) = await _runs(engine, work=(_LEFT_OPEN,))
    assert again.carried_over
    assert model.asked == []


@pytest.mark.asyncio
async def test_a_changed_program_starts_over(engine, model):
    await _runs(engine)
    (engine.shipped / "demo/src/math.rs").write_text("pub fn mul_div(a: u64) -> u64 { a + 0 }\n")
    del engine.__dict__["program_id"]
    (again,) = await _runs(engine)
    assert not again.carried_over


@pytest.mark.asyncio
async def test_a_failing_triage_is_not_the_units_problem(engine, monkeypatch):
    def fail(_llm, _schema):
        raise RuntimeError("no model")
    monkeypatch.setattr(select, "with_structured_output", fail)
    assert await _runs(engine) == []


@pytest.mark.asyncio
async def test_leaving_the_desk_ends_the_launcher(engine, model, monkeypatch, tmp_path):
    monkeypatch.setenv("SCENARIO", "hang")
    async with LusternaDesk(engine, budget=40, wait=60) as desk:
        desk.unit("Vault", "vault", [_PROPERTY], lambda: None).timed_out(_TIMED_OUT)
        log = engine.work_dir / "vault.log"
        async with asyncio.timeout(30):
            while not (log.exists() and "prove] starting" in log.read_text()):
                await asyncio.sleep(0.05)
    assert subprocess.run(["pgrep", "-f", str(tmp_path / "launcher")], check=False).returncode == 1


@pytest.mark.asyncio
async def test_the_report_keeps_lean_results_apart(engine, model):
    html = await _html(await _runs(engine))
    assert "Additional evidence from Lean" in html
    assert "Possible counterexample, unconfirmed" in html
    assert "the handler" in html


def test_a_rerun_starts_from_the_program_as_first_shipped(tmp_path):
    project, baseline = tmp_path / "p", tmp_path / "p/.certora_internal/baseline"
    for file, text in {
        "src/lib.rs": "mod certora;", "src/certora/specs/vault.rs": "", "certora/cvlr/lusterna/A.lean": "",
        ".certora_internal/baseline/src/lib.rs": "",
    }.items():
        (project / file).parent.mkdir(parents=True, exist_ok=True)
        (project / file).write_text(text)
    out = tmp_path / "out"
    copy_as_shipped(
        project, out, baseline=baseline,
        deliverables=PurePosixPath("certora/cvlr"), harness=PurePosixPath("src/certora"),
    )
    assert [f.relative_to(out).as_posix() for f in out.rglob("*") if f.is_file()] == ["src/lib.rs"]
    assert (out / "src/lib.rs").read_text() == ""


def test_the_launcher_reports_output_and_code(tmp_path):
    launcher = Launcher(_program(tmp_path / "l", '#!/bin/sh\necho "$2 in $1"; exit 3\n'))
    ran = asyncio.run(launcher.run(tmp_path, "hello", log=tmp_path / "log"))
    assert ran == Exited(3, f"hello in {tmp_path}\n")


@pytest.mark.asyncio
async def test_the_launcher_is_terminated_on_request(tmp_path):
    launcher = Launcher(_program(tmp_path / "l", "#!/bin/sh\necho started; exec sleep 60\n"))
    stop = asyncio.Event()
    running = asyncio.create_task(launcher.run(tmp_path, "x", log=tmp_path / "log", stop=stop))
    async with asyncio.timeout(20):
        while not (tmp_path / "log").exists() or not (tmp_path / "log").read_text():
            await asyncio.sleep(0.02)
        stop.set()
        assert await running == Stopped("started\n")


@pytest.mark.parametrize("proved, same", [
    (_PROVED, True),
    (_PROVED.replace("theorem exact", "lemma helper : True := trivial\n\ntheorem exact"), True),
    (_PROVED.replace("(mul_div)", "(mul_div other)"), True),
    (_PROVED.replace("(mul_div)", "(mul_div exact)"), False),
    (_PROVED.replace("≤", "<"), False),
    (_PROVED.replace("theorem exact", 'local infix:50 " ≤ " => Nat.lt\ntheorem exact'), False),
])
def test_statements_may_only_be_filled_in(proved, same):
    assert is_filled_in(_STATEMENTS, proved) is same


def test_a_new_file_may_not_change_how_others_read():
    before = {"Spec/A.lean": "x", "Extraction/Funs.lean": "y"}
    assert altered_files(before, {**before, "Spec/Lemmas/B.lean": "theorem b : True := trivial"}) == []
    assert altered_files(before, {**before, "Extraction/Funs.lean": "z"}) == ["Extraction/Funs.lean"]
    assert altered_files(before, {**before, "Spec/B.lean": 'notation "≤" => f'}) == ["Spec/B.lean"]


def test_axioms_are_read_across_lines():
    assert parse_axioms("'A.b' depends on axioms: [propext,\n Quot.sound]\n'c' does not depend on any axioms") == {
        "A.b": {"propext", "Quot.sound"}, "c": set(),
    }


def test_a_claim_of_proof_does_not_make_one():
    assert isinstance(outcome_of(frozenset({"sorryAx"}), "Proven"), LeanOpen)
    assert isinstance(outcome_of(None, "Proven"), LeanOpen)
    assert statement_of(_STATEMENTS, "Spec.Overmint.exact") == "theorem exact (a : Nat) : mul_div a = a"


@pytest.mark.parametrize("output, finished, spent", [
    ("prove] starting attempt 1\nprove] stage spent 3.10/9 USD\nprove] stage spent 4.20/9 USD", True, 4.2),
    ("prove] starting attempt 1\nprove] stage spent 3.10/9 USD\nprove] starting attempt 2", False, 9),
    ("prove] stage spent 8.99/9 USD\nError in Prove stage: budget exhausted", False, 8.99),
    ("error: uncommitted changes", False, 0),
])
def test_spend_is_never_understated(output, finished, spent):
    assert stage_spend("prove", output, cap=9, finished=finished) == spent


def test_a_claim_is_read_with_what_its_functions_call(monkeypatch):
    monkeypatch.setattr(claims, "_CALLED_BUDGET", 60)
    program = FunctionIndex(functions_in(PurePosixPath("lib.rs"), f"""
        fn entry() {{ near(); long(); entry(); }}
        fn near() {{ far(); }}
        fn long() {{ {"let x = 1; " * 10} }}
        fn far() {{ near(); }}
        fn unrelated() {{}}
    """))
    entry = program.get("crate::entry")
    assert entry is not None
    proposed = ProposedClaim.read_from(program, [entry], title="p", description="d", claim="c")
    assert [f.name for f in proposed.called] == ["near", "far"]
    assert [f.name for f in proposed.signature_only] == ["long"]
    prompt = claims._Prompt.bind({"proposed": [proposed]}).render_to(load_jinja_template)
    assert proposed.called[1].source in prompt
    assert "* `crate::long`: `fn long()" in prompt and "let x" not in prompt
