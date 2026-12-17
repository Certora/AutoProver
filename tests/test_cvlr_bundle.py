"""The CVLR knowledge bundle.

One facts document for every CVLR agent, and a recipe index for the agents that can retrieve a
recipe. The index names the author's tools, so a reader without that tool gets the facts alone.
"""

import re
from pathlib import Path

import pytest
from pydantic import ValidationError

from composer.kb.kb_context import (
    CVLR_SOLANA_BUNDLE,
    CVLR_SOLANA_FACTS_BUNDLE,
    CVLR_SOLANA_RECIPES,
    CvlrChannel,
    AlertSymptom,
    CvlrRecipe,
    ErrorSymptom,
    GeneratedSymptom,
    IndexModel,
    _kb_model,
    context_documents,
    kb_loader,
    pushed_recipes,
    recipe_bodies,
    recipes_pushed_on,
)
from composer.prover.ptypes import AnalysisErrorKind, GeneratedKind
from composer.kb.knowledge_base import kb_tools
from composer.ui.tool_display import CommonTools


def test_shipped_text_has_no_template_syntax():
    """Resource files are not rendered. A jinja delimiter in one is handed to the model verbatim."""
    texts = [spec.loader() for spec in CVLR_SOLANA_FACTS_BUNDLE.specs]
    loader = kb_loader(CVLR_SOLANA_RECIPES)
    for recipe in _kb_model(CVLR_SOLANA_RECIPES).recipes:
        body = loader(recipe.id)
        assert body is not None, recipe.id
        texts.append(body)
    for text in texts:
        assert "{{" not in text and "{%" not in text


def test_the_index_says_what_each_channel_means():
    """The agent reads the legend from the rendered index."""
    index = context_documents(CVLR_SOLANA_BUNDLE)[-1]
    for name, meaning in _kb_model(CVLR_SOLANA_RECIPES).channels.items():
        assert f"`{name}`" in index
        assert meaning in index


def test_every_recipe_resolves():
    """A dangling path is a miss when the agent asks, and nothing earlier reports it."""
    loader = kb_loader(CVLR_SOLANA_RECIPES)
    for recipe in _kb_model(CVLR_SOLANA_RECIPES).recipes:
        assert loader(recipe.id) is not None, recipe.id


def test_the_facts_bundle_is_the_same_facts_without_the_index():
    """An agent that cannot call ``get_cvlr_recipe`` gets the facts only. Both bundles load the
    same facts document."""
    assert context_documents(CVLR_SOLANA_FACTS_BUNDLE) == context_documents(CVLR_SOLANA_BUNDLE)[:1]
    assert "get_cvlr_recipe" not in "".join(context_documents(CVLR_SOLANA_FACTS_BUNDLE))


def test_the_index_names_the_recipe_tool():
    """Building the tool looks its name up in the display table. The index tells the agent to call
    that name."""
    (tool,) = kb_tools(CVLR_SOLANA_BUNDLE)
    assert tool.name in CommonTools.kb_displays()
    assert tool.name in context_documents(CVLR_SOLANA_BUNDLE)[-1]


def _index_pushing_on(symptom: object) -> object:
    return {
        "channels": {"RULE": "r"},
        "recipes": [{"id": "R0", "name": "n", "triggers": [], "file": "f.md", "channel": "RULE",
                     "pushed_on": [symptom]}],
    }


def test_a_recipe_is_pushed_only_on_a_kind_the_prover_names():
    """A kind misspelled in the index would push its recipe on nothing, and no run would say so."""
    with pytest.raises(ValidationError):
        IndexModel[CvlrChannel, CvlrRecipe].model_validate(
            _index_pushing_on({"generated": "loopUnwound"})
        )


def test_a_recipe_is_pushed_only_on_a_code_the_build_lists():
    with pytest.raises(ValidationError):
        IndexModel[CvlrChannel, CvlrRecipe].model_validate(_index_pushing_on({"error": 9999}))


def test_a_symptom_finds_the_recipe_the_index_pushes_on_it():
    pushed = recipes_pushed_on(
        CVLR_SOLANA_RECIPES, [GeneratedSymptom(generated=GeneratedKind.LOOP_UNWINDING)]
    )
    assert [r.id for r in pushed] == ["K4"]


def test_a_pushed_recipe_arrives_as_its_body():
    (body,) = pushed_recipes(
        CVLR_SOLANA_RECIPES, [GeneratedSymptom(generated=GeneratedKind.RECURSION_LIMIT)]
    )
    assert body == kb_loader(CVLR_SOLANA_RECIPES)("K21")


def test_a_stack_size_error_finds_the_frame_recipe():
    """``[6000]`` is a frame over the run's whole stack. Its help names a setting the author does
    not have, and K19's remedies are the ones left."""
    pushed = recipes_pushed_on(
        CVLR_SOLANA_RECIPES, [ErrorSymptom(error=AnalysisErrorKind.STACK_SIZE_EXCEEDED)]
    )
    assert [r.id for r in pushed] == ["K19"]


def test_recipe_bodies_are_keyed_by_index_id():
    bodies = recipe_bodies(CVLR_SOLANA_RECIPES)
    loader = kb_loader(CVLR_SOLANA_RECIPES)
    assert list(bodies) == [r.id for r in _kb_model(CVLR_SOLANA_RECIPES).recipes]
    assert all(body == loader(id) for id, body in bodies.items())


def test_each_recipe_heading_matches_its_index_entry():
    """The agent reads the channels from both the index and the recipe's heading, and each is
    written by hand."""
    loader = kb_loader(CVLR_SOLANA_RECIPES)
    for recipe in _kb_model(CVLR_SOLANA_RECIPES).recipes:
        body = loader(recipe.id)
        assert body is not None
        heading = next(line for line in body.splitlines() if line.startswith("### "))
        assert heading.startswith(f"### {recipe.id}. "), heading
        assert re.findall(r"`\[([A-Z]+)\]`", heading) == recipe.channel, recipe.id


def test_every_recipe_the_text_names_is_in_the_index():
    loader = kb_loader(CVLR_SOLANA_RECIPES)
    ids = [r.id for r in _kb_model(CVLR_SOLANA_RECIPES).recipes]
    texts = [spec.loader() for spec in CVLR_SOLANA_FACTS_BUNDLE.specs]
    texts += [body for id in ids if (body := loader(id)) is not None]
    named = {m for text in texts for m in re.findall(r"\bK\d+\b", text)}
    assert named <= set(ids), sorted(named - set(ids))


@pytest.mark.parametrize(
    "code", [AnalysisErrorKind.STACK_FRAME_OVERFLOW, AnalysisErrorKind.STACK_FRAME_OVER_COMPILED_SIZE]
)
def test_an_oversized_frame_warning_finds_the_frame_recipe(code: AnalysisErrorKind):
    """The Prover warns ``[6003]`` for a frame over 4096 bytes that passes no stack arguments, and
    ``[6002]`` for one that does. The report caveat in K19 applies to both."""
    pushed = recipes_pushed_on(CVLR_SOLANA_RECIPES, [AlertSymptom(alert=code)])
    assert [r.id for r in pushed] == ["K19"]


_FACTS = Path(__file__).parent.parent / "composer" / "kb" / "resources" / "cvlr_baseline_facts.md"
_AUTHOR_PROMPT = (
    Path(__file__).parent.parent / "composer" / "templates" / "cvlr_property_generation_system_prompt.j2"
)


def _headings(text: str) -> set[str]:
    return set(re.findall(r"^#{2,3} (.+)$", text, re.MULTILINE))


def test_no_section_is_in_both_the_bundle_and_the_author_prompt():
    """Both are in the author's context at once, so a section in both is the same text twice."""
    assert not (_headings(_FACTS.read_text()) & _headings(_AUTHOR_PROMPT.read_text()))


def test_the_author_prompt_keeps_what_only_the_author_can_act_on():
    """The tools, the publish contract and the run's own conf mean nothing to a judge or an editor,
    and the author cannot work without them."""
    kept = _headings(_AUTHOR_PROMPT.read_text())
    assert {"Output shape", "Tools", "Workflow tools"} <= kept
    assert any("prover configuration" in h for h in kept)


def test_the_bundle_keeps_what_every_cvlr_agent_needs():
    facts = _headings(_FACTS.read_text())
    assert any("Nondeterminism" in h for h in facts)
    assert any("Assumptions" in h for h in facts)
    assert any("nonlinear" in h for h in facts)
