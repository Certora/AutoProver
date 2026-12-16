"""The CVLR knowledge bundle, and the line between it and an agent's own prompt.

The bundle is a cached prefix: its documents are read once per process and sit behind a cache
marker, in front of the CVLR agents. That is what makes it cheap to give the same facts to the
author, the judge, the munge reviewer and the researcher, and it is also the constraint — a document
that varies per run cannot live here, and one that names a tool only the author holds should not.
"""

import re
from pathlib import Path

import pytest
from pydantic import ValidationError

from composer.kb.kb_context import (
    CVLR_BUNDLE,
    CVLR_FACTS_BUNDLE,
    CVLR_RECIPES,
    AlertSymptom,
    CvlrChannel,
    CvlrRecipe,
    IndexModel,
    _kb_model,
    context_documents,
    recipes_pushed_on,
)
from composer.prover.ptypes import AnalysisErrorKind

_RESOURCES = Path(__file__).parent.parent / "composer" / "kb" / "resources"
_FACTS = _RESOURCES / "cvlr_baseline_facts.md"
_AUTHOR_PROMPT = (
    Path(__file__).parent.parent
    / "composer"
    / "templates"
    / "cvlr_property_generation_system_prompt.j2"
)


def _headings(text: str) -> set[str]:
    return set(re.findall(r"^#{2,3} (.+)$", text, re.MULTILINE))


def test_the_bundle_carries_no_per_run_material():
    """A jinja expression that reaches a resource file is not rendered — it is handed to the model
    verbatim, as `{{ example.handler }}`. The failure is silent and reads as a corrupted prompt, so
    the guard is worth more than the thing it checks."""
    assert "{{" not in _FACTS.read_text() and "{%" not in _FACTS.read_text()


def test_no_section_is_in_both_the_bundle_and_the_author_prompt():
    """Both are in the author's context at once, so a section in both is the same text twice —
    which is what the factoring was for."""
    assert not (_headings(_FACTS.read_text()) & _headings(_AUTHOR_PROMPT.read_text()))


def test_the_author_prompt_keeps_what_only_the_author_can_act_on():
    """The split is by *audience*, not by topic: the tools, the publish contract and the run's own
    conf mean nothing to a judge or an editor, and the author cannot work without them."""
    kept = _headings(_AUTHOR_PROMPT.read_text())
    assert {"Output shape", "Tools", "Workflow tools"} <= kept
    assert any("prover configuration" in h for h in kept)


def test_the_bundle_keeps_what_every_cvlr_agent_needs():
    facts = _headings(_FACTS.read_text())
    assert any("Nondeterminism" in h for h in facts)
    assert any("Assumptions" in h for h in facts)
    assert any("nonlinear" in h for h in facts)


def test_the_recipe_index_is_a_document_and_the_facts_are_another():
    """Two delivery shapes, on purpose: the facts are what every CVLR agent should already know, and
    the index is a list of situations it should recognise and then go read about."""
    docs = context_documents(CVLR_BUNDLE)
    assert len(docs) == 2
    assert "CVLR and the Certora Solana Prover" in docs[0]
    assert "get_cvlr_recipe" in docs[1]


def test_the_index_says_what_each_channel_means():
    """A channel tells a stuck agent whether the fix is in its action space, which it cannot do if
    only the index file on disk says what the name stands for."""
    index = context_documents(CVLR_BUNDLE)[1]
    assert "`SKIP`" in index and "record_skip" in index
    assert "`CONF`" in index and "loop bound" in index


def test_every_recipe_points_at_a_file_that_exists():
    for recipe in _kb_model(CVLR_RECIPES).recipes:
        assert (_RESOURCES / recipe.file).is_file(), f"{recipe.id} points at {recipe.file}"


def test_the_facts_bundle_is_the_same_facts_without_the_index():
    """For the readers with no `get_cvlr_recipe`. The index tells its reader to retrieve a file and
    names the author's tools in its channels, so it is only for an agent that can act on it; the
    facts are the same document either way, so the two cannot drift."""
    assert context_documents(CVLR_FACTS_BUNDLE) == context_documents(CVLR_BUNDLE)[:1]
    assert "get_cvlr_recipe" not in "".join(context_documents(CVLR_FACTS_BUNDLE))


def test_a_recipe_is_pushed_only_on_a_kind_the_prover_names():
    """A kind misspelled in the index would push its recipe on nothing, and no run would say so."""
    with pytest.raises(ValidationError):
        IndexModel[CvlrChannel, CvlrRecipe].model_validate(
            {"channels": {}, "recipes": [{"id": "R0", "name": "n", "triggers": [], "file": "f.md",
                                          "channel": "RULE",
                                          "pushed_on": [{"generated": "loopUnwound"}]}]}
        )


def test_a_recipe_is_pushed_only_on_a_code_the_build_lists():
    with pytest.raises(ValidationError):
        IndexModel[CvlrChannel, CvlrRecipe].model_validate(
            {"channels": {}, "recipes": [{"id": "R0", "name": "n", "triggers": [], "file": "f.md",
                                          "channel": "RULE", "pushed_on": [{"error": 9999}]}]}
        )


@pytest.mark.parametrize(
    "code", [AnalysisErrorKind.STACK_FRAME_OVERFLOW, AnalysisErrorKind.STACK_FRAME_OVER_COMPILED_SIZE]
)
def test_an_oversized_frame_warning_finds_the_frame_recipe(code: AnalysisErrorKind):
    """The Prover warns ``[6003]`` for a frame over 4096 bytes that passes no stack arguments, and
    ``[6002]`` for one that does. The report caveat in K19 applies to both."""
    pushed = recipes_pushed_on([AlertSymptom(alert=code)])
    assert [r.id for r in pushed] == ["K19"]
