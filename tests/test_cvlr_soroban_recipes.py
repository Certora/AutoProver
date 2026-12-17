"""Each chain's results carry that chain's recipes, and no other's.

A recipe names one Prover's flags and one author's tools. ``verify_rules`` is the same tool on every
chain, so what it attaches to a result has to be chosen by the chain the result came from: a Soroban
author told to end its rule with ``core::mem::forget(accounts)`` is being sent after something that
does not exist in its harness.
"""

import re
from pathlib import Path

import pytest
import yaml
from pydantic import ValidationError

from composer.kb.kb_context import (
    CVLR_BUNDLES,
    CVLR_RECIPES,
    CVLR_SOROBAN_BUNDLE,
    CVLR_SOROBAN_RECIPES,
    CvlrSorobanChannel,
    CvlrSorobanRecipe,
    GeneratedSymptom,
    IndexModel,
    JobSymptom,
    PushedRecipe,
    StatusSymptom,
    Symptom,
    _kb_model,
    context_documents,
    cvlr_recipe_set,
    pushed_recipes,
    recipes_pushed_on,
)
from composer.kb.knowledge_base import kb_tools
from composer.prover.core import ProverReport
from composer.prover.ptypes import GeneratedKind, IncompleteCheck, RulePath, StatusCodes
from composer.spec.cvlr.chains import SOLANA_CVLR, SOROBAN_CVLR
from composer.spec.cvlr.conf import TunableConf, soroban_tunable_conf
from composer.spec.cvlr.verify import TIMEOUT_STREAK_WARNING, _verdicts_note, symptoms
from composer.spec.types import PropertyFormulation
from composer.templates.loader import load_jinja_template
from composer.ui.tool_display import CommonTools

_RESOURCES = Path(__file__).parent.parent / "composer" / "kb" / "resources"

#: What only a Solana author can act on: its two tools the Soroban author does not hold, and the
#: account-array idiom that is the most common advice in the Solana recipes.
_SOLANA_ONLY = ("summarize_for_prover", "code_editor", "mock_fn", "forget(accounts)", "CPI")


def _report(status: dict[str, StatusCodes], **fields) -> ProverReport:
    return ProverReport(
        raw_rule_status={RulePath(rule=name): code for name, code in status.items()},
        result_str="",
        link="L",
        certora_run_stdout="",
        **fields,
    )


def _note(report: ProverReport, chain: str) -> str:
    status = report.rule_outcomes()
    incomplete = {path.rule: check for path, check in report.incomplete.items()}
    return _verdicts_note(
        status, incomplete, sorted(status), [], chain=chain, symptoms=symptoms(report),
        stamped=False,
    )


def _unwinding() -> ProverReport:
    stopped = IncompleteCheck(GeneratedKind.LOOP_UNWINDING, "Unwinding condition in a loop")
    return _report({"r": "VIOLATED"}, incomplete={RulePath(rule="r"): stopped})


def _recursion() -> ProverReport:
    stopped = IncompleteCheck(GeneratedKind.RECURSION_LIMIT, "Recursion bound reached")
    return _report({"r": "VIOLATED"}, incomplete={RulePath(rule="r"): stopped})


#: Results a Soroban run produces, each of which pushes a recipe on Solana.
_RESULTS = {
    "vacuous": lambda: _report({"r": "SANITY_FAILED", "s": "VERIFIED"}),
    "timed out": lambda: _report({"r": "TIMEOUT", "s": "VERIFIED"}),
    "halted": lambda: _report({"r": "TIMEOUT", "s": "VERIFIED"}, halted=True),
    "unwinding": _unwinding,
    "recursion": _recursion,
}


@pytest.mark.parametrize("result", _RESULTS)
def test_a_soroban_result_is_never_given_a_solana_recipe(result: str):
    report = _RESULTS[result]()
    assert "### K" in _note(report, "solana"), "the result no longer pushes anything on Solana"
    note = _note(report, "soroban")
    assert "### K" not in note
    for name in _SOLANA_ONLY:
        assert name not in note, name


@pytest.mark.parametrize(
    "result, recipe",
    [("vacuous", "S1"), ("unwinding", "S2"), ("timed out", "S3"), ("halted", "S3")],
)
def test_a_soroban_result_is_given_the_soroban_recipe_for_it(result: str, recipe: str):
    assert f"### {recipe}." in _note(_RESULTS[result](), "soroban")
    assert f"### {recipe}." not in _note(_RESULTS[result](), "solana")


def test_a_chain_with_no_recipe_set_is_pushed_nothing():
    """Not Solana's, which is what an unkeyed lookup gave every chain."""
    found: set[Symptom] = {StatusSymptom(status="SANITY_FAILED"), JobSymptom(job="halted")}
    assert cvlr_recipe_set("sui") is None
    assert pushed_recipes("sui", found) == []
    assert pushed_recipes("solana", found) and pushed_recipes("soroban", found)


def test_the_two_chains_share_no_recipe():
    solana = {r.id for r in _kb_model(CVLR_RECIPES).recipes}
    soroban = {r.id for r in _kb_model(CVLR_SOROBAN_RECIPES).recipes}
    assert solana and soroban and not solana & soroban
    files = [r.file for s in (CVLR_RECIPES, CVLR_SOROBAN_RECIPES) for r in _kb_model(s).recipes]
    assert len(files) == len(set(files))


def test_every_registered_bundle_serves_recipes_a_result_can_push():
    """The registry's type cannot say this, and ``pushed_recipes`` reads ``pushed_on`` off whatever
    it holds."""
    assert set(CVLR_BUNDLES) == {SOLANA_CVLR.tag, SOROBAN_CVLR.tag}
    for chain, bundle in CVLR_BUNDLES.items():
        assert bundle.recipes is not None, chain
        assert bundle.recipes.tool_name in CommonTools.kb_displays(), chain
        recipes = _kb_model(bundle.recipes).recipes
        assert recipes and all(isinstance(r, PushedRecipe) for r in recipes), chain
        assert [t.name for t in kb_tools(bundle)] == [bundle.recipes.tool_name], chain


def test_the_long_timeout_streak_note_names_the_chains_own_recipe():
    status: dict[str, StatusCodes] = {"b": "TIMEOUT"}

    def note(chain: str) -> str:
        return _verdicts_note(
            status, {}, ["b"], [], chain=chain, stamped=False,
            timeout_streak=TIMEOUT_STREAK_WARNING,
        )

    assert "recipe K8" in note("solana") and "recipe S3" not in note("solana")
    soroban = note("soroban")
    assert "Do not restate" in soroban and "recipe S3" in soroban
    assert not re.search(r"\bK\d+\b", soroban)
    assert "stand-in" not in soroban and "handler" not in soroban


# ---------------------------------------------------------------------------------------------
# The Soroban recipe set itself


def _soroban_recipes() -> list[CvlrSorobanRecipe]:
    return _kb_model(CVLR_SOROBAN_RECIPES).recipes


def test_every_soroban_recipe_points_at_a_file_headed_with_its_id_and_channels():
    """The index and the body each state the channels, and the author reads both."""
    ids = [r.id for r in _soroban_recipes()]
    assert len(ids) == len(set(ids))
    for recipe in _soroban_recipes():
        body = (_RESOURCES / recipe.file).read_text()
        (heading,) = re.findall(r"^### (.+)$", body, re.MULTILINE)
        assert heading.startswith(f"{recipe.id}. "), recipe.id
        assert set(re.findall(r"`\[([A-Z]+)\]`", heading)) == set(recipe.channel), recipe.id
        assert "{{" not in body and "{%" not in body, recipe.id


def test_every_soroban_recipe_is_pushed_on_something():
    """This set exists for what ``verify_rules`` attaches by itself, and a misspelled ``pushed_on``
    key loads as a recipe that is pushed on nothing."""
    raw = yaml.safe_load((_RESOURCES / CVLR_SOROBAN_RECIPES.index_resource).read_text())
    for entry, recipe in zip(raw["recipes"], _soroban_recipes(), strict=True):
        assert recipe.pushed_on, recipe.id
        assert len(recipe.pushed_on) == len(entry["pushed_on"]), recipe.id
    by_symptom = {
        "S1": StatusSymptom(status="SANITY_FAILED"),
        "S2": GeneratedSymptom(generated=GeneratedKind.LOOP_UNWINDING),
    }
    for id, symptom in by_symptom.items():
        assert [r.id for r in recipes_pushed_on(CVLR_SOROBAN_RECIPES, {symptom})] == [id]


def test_a_soroban_recipe_cannot_name_a_channel_the_soroban_author_has_no_tool_for():
    for channel in ("MOCK", "EDIT"):
        with pytest.raises(ValidationError):
            IndexModel[CvlrSorobanChannel, CvlrSorobanRecipe].model_validate(
                {"channels": {}, "recipes": [{"id": "S0", "name": "n", "triggers": [],
                                              "file": "f.md", "channel": channel}]}
            )


def test_the_soroban_recipes_name_no_tool_of_the_solana_author():
    (index,) = context_documents(CVLR_SOROBAN_BUNDLE)
    bodies = [(_RESOURCES / r.file).read_text() for r in _soroban_recipes()]
    for text in (index, *bodies):
        for name in ("summarize_for_prover", "code_editor", "mock_fn", "CPI"):
            assert name not in text, name
        assert not re.search(r"\bK\d+\b", text)


def test_a_soroban_recipe_cites_only_soroban_recipes():
    ids = {r.id for r in _soroban_recipes()}
    for recipe in _soroban_recipes():
        cited = set(re.findall(r"\b[Rr]ecipe (S\d+)\b", (_RESOURCES / recipe.file).read_text()))
        assert cited <= ids, recipe.id


# ---------------------------------------------------------------------------------------------
# The Soroban author's prompt


def _soroban_prompts():
    props = [PropertyFormulation(title="p", sort="invariant", description="supply is conserved")]
    return SOROBAN_CVLR.prompts(
        None, props, program="token", module="unit_a", cvlr_versions="cvlr 0.6.2",
        caveats=(), conf=soroban_tunable_conf(TunableConf()), package_root=Path("/nonexistent"),
        shim=None, focused=False,
    )


def test_the_soroban_author_is_handed_the_soroban_index_and_no_solana_document():
    wrapped = _soroban_prompts().context("the task")
    assert isinstance(wrapped, list) and wrapped[-1] == "the task"
    (index,) = [d for d in wrapped if isinstance(d, str) and "<context-document>" in d]
    assert "Retrieval ID: S1" in index and "get_cvlr_recipe" in index
    assert "Certora Solana Prover" not in index and "Retrieval ID: K" not in index


def test_the_soroban_system_prompts_cite_no_recipe():
    """Both are also the Soroban skill's ``author.md`` and ``judge.md``, and that reference ships no
    recipes, so a recipe cited there sends the skill's reader after a file it was not given. The
    pipeline's agents get the index as a context document, and the recipes with their results."""
    prompts = _soroban_prompts()
    for name in ("author_system", "judge_system"):
        text = getattr(prompts, name).render_to(load_jinja_template)
        assert "get_cvlr_recipe" not in text, name
        assert not re.search(r"\b[Rr]ecipe [KS]\d+\b", text), name


def test_every_tool_a_soroban_recipe_sends_the_author_to_is_one_it_holds():
    """The Soroban system prompt lists neither of the two gate tools named here, so the binding is
    what is checked: ``gate_tools`` gives both to every chain."""
    import inspect

    from composer.spec.cvlr import verify

    held = {
        "put_harness", "cargo_check", "verify_rules", "record_skip", "expect_rule_failure",
        "explain_vacuity", "adjust_prover_config", "get_cvlr_recipe",
    }
    bodies = "".join((_RESOURCES / r.file).read_text() for r in _soroban_recipes())
    called = set(re.findall(r"`([a-z]+(?:_[a-z]+)+)(?:\([^`]*\))?`", bodies))
    tools = {name for name in called if not name.startswith(("cvlr_", "nondet_", "loop_", "optimistic_"))}
    assert tools <= held, tools - held
    gate = inspect.getsource(verify.gate_tools)
    assert '"explain_vacuity"' in gate and '"adjust_prover_config"' in gate
    assert gate.index('"adjust_prover_config"') < gate.index("if target.tuning is not None")
