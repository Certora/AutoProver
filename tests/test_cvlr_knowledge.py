"""What the CVLR prompts say: the backend guidance, the author's prompt and the judge's.

The mount these tests used to cover is gone (``docs/cvlr-api-docs-plan.md`` §5). What it carried
that nothing else did was *version identity*: every path was ``cvlr-asserts-0.6.1/src/core.rs``, so
an answer taken from it could not be about a release the build does not compile — the risk table's
"reading the wrong CVLR" row, and sharp because ``RUST_FORBIDDEN_READ`` hides ``Cargo.lock`` so an
agent cannot notice the disagreement.

Two things carry that property now, and only one of them is testable here. The corpus is built
against the releases §2 pins, which is the mechanism; the prompt saying so is what an agent acts
on. So the prompt assertions below are load-bearing rather than cosmetic, in the same way the old
"this source is authoritative" assertion was.

No toolchain, no network, no LLM.
"""
from typing import get_args

import pytest

from composer.pipeline.ecosystem import SOLANA, SOLANA_PROPERTY_SYSTEM_TEMPLATE
from composer.spec.cvlr.guidance import solana_cvlr_guidance
from composer.spec.cvlr.author import CvlrVersionParams, Rebuttal
from composer.spec.cvlr.reference import HarnessShim
from composer.spec.prop_inference import PropertySystemPromptParams
from composer.spec.types import PropertyFormulation
from composer.templates.loader import load_jinja_template


# --------------------------------------------------------------------------------------------
# backend guidance
# --------------------------------------------------------------------------------------------


def _property_system_prompt() -> str:
    params: PropertySystemPromptParams = {
        "sort": "existing",
        "backend_guidance": solana_cvlr_guidance(),
    }
    return SOLANA_PROPERTY_SYSTEM_TEMPLATE.bind(params).render_to(load_jinja_template)


def test_the_guidance_reaches_the_property_extractors_system_prompt():
    assert "Certora Solana Prover" in _property_system_prompt()
    assert "cannot be made to panic" in _property_system_prompt()


def test_the_guidance_asks_for_one_property_over_many_handlers():
    """``cvlr_rules!`` instantiates one property per handler."""
    assert "cheaper, not dearer" in solana_cvlr_guidance()


def test_panic_freedom_is_excluded_rather_than_advertised():
    """An earlier version called "cannot be made to panic" real, checkable and frequently violated.
    It is none of the three here.

    A panic aborts the instruction and the runtime rolls back every account mutation, exactly as a
    returned error does — so a panicking path cannot leave state that violates an invariant, and the
    analysis prunes those paths to agree with the runtime. A reachable panic is an availability
    concern. And the flag that would report panics as violations is per-conf while one conf covers a
    whole component, so it cannot be turned on for one property without corrupting its neighbours'
    verdicts.

    Measured cost of getting this wrong: a gate run extracted two panic-freedom properties, wrote
    them up as real attacks the prover was hiding, and skipped both — two of that unit's eight skips
    spent on a property class that has no rule.

    Arithmetic that *wraps* is a different matter and stays in the checkable list: the wrong value
    survives the call, so a rule catches it.
    """
    assert "Panic freedom" in solana_cvlr_guidance()
    excluded = _flat(solana_cvlr_guidance().split("should not be extracted as a property")[1])
    assert "Panic freedom" in excluded
    assert "rolls back every account mutation" in excluded
    assert "is a different matter and belongs above" in excluded


def test_the_guidance_scopes_verification_below_the_dispatcher():
    """The manual's Methodology §4: a rule that starts at ``process_instruction`` is the single most
    reliable way to produce one that times out."""
    assert "process_instruction" in solana_cvlr_guidance()


def test_the_extractor_is_not_asked_for_what_the_author_must_skip():
    """The author skips a PDA derivation property (recipe K13), and an error return on Anchor."""
    asked, excluded = solana_cvlr_guidance().split("should not be extracted as a property")
    assert "PDA" not in asked and "derivation" not in asked
    assert "How a PDA is derived" in excluded
    assert "on a program that does not use Anchor" in _flat(asked)


def test_the_guidance_ranks_design_invariants_above_account_checks():
    ranked = solana_cvlr_guidance().split("in order of\nvalue:")[1]
    assert ranked.index("Design invariants") < ranked.index("Authority over value and control")
def test_no_soroban_guidance_has_been_guessed():
    """§4.4 ship order. A second constant written before Solana verifies a real property would be a
    guess dressed as a deliverable — and the place it would be imported from is here."""
    import composer.spec.cvlr.guidance as guidance

    assert not [name for name in vars(guidance) if "SOROBAN" in name]


# --------------------------------------------------------------------------------------------
# Anchor harness idioms in the author's system prompt
# --------------------------------------------------------------------------------------------


def _author_system_prompt(
    caveats: tuple[str, ...] = (), shim: HarnessShim | None = None, conf: dict | None = None
) -> str:
    """Everything the author is told: the CVLR knowledge bundle that goes in front of every CVLR
    agent, plus this agent's own system prompt.

    Both, because a fact moving between the two changes *which* agents can see it, not whether this
    one can — and these tests are about what the author knows.

    Separate from :func:`_property_system_prompt`: that one is the *extraction* agent's, which
    decides which properties to state, and this one is the agent that writes the Rust.
    """
    from composer.kb.kb_context import CVLR_SOLANA_BUNDLE, context_documents
    from composer.spec.cvlr.author import (
        CvlrAuthorSystemParams,
        _PropertyGenSysTemplate,
    )
    from composer.spec.cvlr.conf import TunableConf, tunable_conf
    from composer.spec.cvlr.example import anchor_handler_shape

    params: CvlrAuthorSystemParams = {
        "cvlr_versions": "cvlr 0.6.1",
        "caveats": list(caveats),
        "module": "spec",
        "anchor_shape": None if shim is not None else anchor_handler_shape(None),
        "conf": tunable_conf(TunableConf()) if conf is None else conf,
        "shim": shim,
    }
    return "\n".join([
        *context_documents(CVLR_SOLANA_BUNDLE),
        _PropertyGenSysTemplate.bind(params).render_to(load_jinja_template),
    ])


def test_the_author_is_told_which_prover_settings_are_its_own_and_which_are_not():
    """The tool covers two settings and the prompt has to draw two lines, not one: between what
    the author may move and what it may not, and — inside what it may — between the one that is
    sound and the one that is not. A `rule_sanity` downgrade is the withheld one that most looks
    like the obvious remedy, for a rule that keeps coming back vacuous."""
    prompt = _flat(_author_system_prompt())

    assert "adjust_prover_config" in prompt
    assert "optimistic_loop" in prompt and "rule_sanity" in prompt
    # The sound one is named as sound rather than merely permitted ...
    assert "never what a green verdict means" in prompt
    # ... and the one that is not is not quietly filed alongside them.
    assert "conditional on an assumption nothing checked" in prompt


def test_raising_the_loop_bound_is_placed_last_on_its_ladder():
    from composer.kb.kb_context import CVLR_SOLANA_RECIPES, kb_loader

    recipe = kb_loader(CVLR_SOLANA_RECIPES)("K4")
    assert recipe is not None
    ladder = _flat(recipe)
    loop_rung = ladder.index("Raise the bound, having tried the first two")
    assert ladder.index("Constrain what determines the trip count") < loop_rung


def test_the_author_is_told_to_call_the_handler_not_anchors_dispatch():
    """A rule starting at ``entry`` pays for Anchor's whole dispatch — discriminator matching,
    account validation, serialization — to reach a handler it could have called directly, and no
    property in a batch is about any of that.

    The prover also cannot analyze ``entry`` on a program with an ``#[error_code]`` enum
    (``docs/upstream-defects.md`` P4), but that is deliberately not the reason given: see
    :func:`test_avoiding_the_dispatcher_is_justified_by_cost_not_by_pointer_analysis`."""
    prompt = _author_system_prompt()
    assert "Call the handler, not the dispatcher" in prompt
    assert "crate::entry" in prompt


def test_the_worked_example_unwraps_the_handler_rather_than_branching_on_it():
    """The example in this prompt taught ``if handler(..).is_ok() { assert }``, and every authoring
    run copied it — which is how a whole phase came to be reported as blocked on Anchor.

    ``.unwrap()`` makes the failure path a panic, which the prover prunes because ``assert_on_panic``
    defaults to false, so the error value is never built. ``.is_ok()`` keeps that path live and merges
    it back, forcing the analysis through the ``#[error_code]`` enum's generated ``Display`` and its
    ``String`` allocation, which comes back as ``[3308]`` and no verdict at all.

    Measured as two rules in one job, same program and same property, differing in nothing else: the
    ``.unwrap()`` rule VERIFIED with its vacuity check passing, the ``.is_ok()`` rule ERRORed
    (``docs/upstream-defects.md`` P4, the correction). The two forms check the assertion over the same
    states, so this costs the rule nothing.

    Pinned as an example-shape test rather than a prose test because the prose was never the problem.
    """
    prompt = _author_system_prompt()
    assert ".unwrap();" in prompt
    assert "if crate::vault_program::deposit(ctx, amount).is_ok()" not in _flat(prompt)
    assert _flat("Consume the handler's `Result` with `.unwrap()`, not by branching on it") in _flat(
        prompt
    )


def test_a_rejection_property_is_written_as_its_contrapositive():
    """Reviewers of the stake run found 26 rules of the form ``assume(x); assert(handler(..).is_err())``.
    ``handler(..).unwrap(); assert(!x)`` states the same property and lets the prover prune every
    error path, which is a smaller formula, and on Anchor the difference between [3308] and a verdict.
    """
    prompt = _flat(_author_system_prompt())
    assert _flat("A rejection property takes the same shape, by its contrapositive") in prompt
    assert "cvlr_assert!(!x);" in prompt


def test_the_author_is_warned_that_re_reading_an_account_yields_pre_state():
    """The idiom that silently produces a *wrong answer* rather than an error, so it is the one worth
    guarding. An Anchor ``Account<T>`` is a deserialized copy written back only in ``exit``, which
    nothing calls when a rule invokes a handler directly — so a rule that re-deserializes to observe
    post-state fails against a correct program, and the failure looks like a finding.

    Measured both ways on a real Anchor handler: re-reading gave a counterexample, and reading
    through the borrowed struct verified the same property (``docs/cvlr-backend-plan.md`` §7.6.2).
    """
    prompt = _author_system_prompt()
    assert "never by deserializing the account" in prompt
    assert "pre-state" in prompt
    assert "looks exactly like a real finding" in prompt


def test_the_author_is_told_to_heap_the_account_array_without_pinning_its_lifetime():
    """Two halves, and the second was found by the first draft of the prompt's own example failing
    to compile: heap the array, and do not annotate its lifetime. A wrapper returning
    ``[AccountInfo<'static>; 16]`` forces the borrow to be ``'static`` too and the accounts struct
    then will not build."""
    prompt = _author_system_prompt()
    assert "Box::new(cvlr_deserialize_nondet_accounts())" in prompt
    assert "do not annotate that array's lifetime" in prompt


def test_the_author_gets_a_worked_anchor_rule_rather_than_only_rules():
    """Four idioms stated as prose is a checklist somebody can satisfy individually and still get
    wrong together. The example is what shows them composing — construction, the pre-read, the
    borrow, and the post-read through the same struct.

    **The example compiles.** Verified 2026-09-01 against ``test_scenarios/solana_vault_idl``
    scaffolded with the Anchor fork; to re-verify, paste it into that project's
    ``src/certora/specs/mod.rs`` inside a ``#[rule] pub fn`` with
    ``use anchor_lang::prelude::*; use cvlr::prelude::*;`` and
    ``use cvlr_solana::cvlr_deserialize_nondet_accounts;``, then ``cargo check --features certora``.
    A worked example that does not compile is worse than none, and the first draft of this one did
    not — see the lifetime caution it now carries."""
    prompt = _author_system_prompt()
    assert "Context::new(&crate::ID" in prompt
    # the pre-read and the post-read must both go through the same binding
    assert "let before = ix.vault.balance;" in prompt
    assert "cvlr_assert!(ix.vault.balance == before + amount);" in prompt


def test_the_author_is_told_a_cpi_moves_nothing_in_the_model():
    """Measured by `tests/test_cvlr_dropped_writes.py`: after a successful `invoke` transfer the
    payer's lamports are unchanged. The prompt used to call the CPI an "unconstrained stand-in",
    which points the wrong way — it makes a property about the CPI's effect sound merely unprovable,
    when it fails, and it hides that a property needing the lamports *not* to move passes unchecked."""
    prompt = _flat(_author_system_prompt())
    assert "a cross-program invocation is replaced by an unconstrained stand-in" not in prompt
    assert "What a CPI does is not modelled" in prompt
    assert "passes having checked nothing" in prompt


# --------------------------------------------------------------------------------------------
# What the rule is allowed to be about
# --------------------------------------------------------------------------------------------
#
# The authoring loop's first real run delivered three units, and two of them formalized every
# property against a hand-written mirror of the handler rather than the handler: a `fn
# deposit_balance_update` and a `fn withdraw_logic`, each with a doc comment explaining that
# `[3308]` made the real one unanalyzable, each transcribing the handler's arithmetic by hand. Both
# passed the prover, both passed the judge, both published. Nothing downstream could tell.
#
# The author did not go off-script. Four things in these prompts left the door open, and these are
# the tests for having closed them.


def _recipe(id: str) -> str:
    """A CVLR recipe's body, wrapping collapsed as :func:`_flat` does."""
    from composer.kb.kb_context import CVLR_SOLANA_RECIPES, kb_loader

    body = kb_loader(CVLR_SOLANA_RECIPES)(id)
    assert body is not None, id
    return _flat(body)


def _flat(text: str) -> str:
    """Prompt text with line wrapping collapsed.

    These templates are hand-wrapped at 100 columns, so a phrase worth pinning routinely straddles a
    newline and a literal substring check fails for a reason that has nothing to do with the prompt.
    """
    return " ".join(text.split())


def _author_task_prompt(*, focused: bool = False) -> str:
    from composer.spec.cvlr.author import CvlrPropertyGenParams, _PropertyGenTemplate

    params: CvlrPropertyGenParams = {
        "context": None,
        "properties": [
            PropertyFormulation(title="p", sort="invariant", description="the balance rises")
        ],
        "program": "vault",
        "module": "spec",
        "cvlr_versions": "cvlr 0.6.1",
        "sort": "existing",
        "focused": focused,
    }
    return _PropertyGenTemplate.bind(params).render_to(load_jinja_template)


def _judge_system_prompt(caveats: tuple[str, ...] = ()) -> str:
    from composer.spec.cvlr.author import _JudgeSystemTemplate

    params: CvlrVersionParams = {"cvlr_versions": "cvlr 0.6.1", "caveats": list(caveats)}
    return _JudgeSystemTemplate.bind(params).render_to(load_jinja_template)


def test_an_older_generation_tells_the_author_and_the_judge_where_the_manual_is_wrong():
    """The manual sends token CPIs to `cvlr_spl_token`, which the 1.18 line does not have. A run on
    that line has to hear so from both agents' system prompts, and a run on the newest line hears
    nothing extra."""
    from composer.spec.cvlr.reference import SOLANA_V1_18

    caveats = SOLANA_V1_18.caveats
    for prompt in (_author_system_prompt(caveats), _judge_system_prompt(caveats)):
        flat = _flat(prompt)
        assert "Where the manual is wrong for this build" in flat
        assert all(_flat(c) in flat for c in caveats)
    assert "Where the manual is wrong" not in _author_system_prompt()
    assert "Where the manual is wrong" not in _judge_system_prompt()


def test_a_jiminy_run_is_told_how_to_reach_a_jiminy_handler_instead_of_an_anchor_one():
    """A jiminy handler takes an `Abr` and `AccountHandle`s, so the Anchor mechanics (an accounts
    struct, `Context::new`, an `AccountInfo` array kept from dropping) would send the author after
    types the program does not have. What applies to both stays: `.unwrap()`, the contrapositive,
    and that a CPI is not modelled."""
    from composer.spec.cvlr.reference import SOLANA_JIMINY

    prompt = _flat(_author_system_prompt(SOLANA_JIMINY.caveats, SOLANA_JIMINY.shim))
    assert "Reaching a handler on a jiminy program" in prompt
    assert "cvlr_jiminy_abr()" in prompt and "cvlr_jiminy_accounts()" in prompt
    assert "Reaching a handler on an Anchor program" not in prompt
    assert "Context::new" not in prompt
    assert "core::mem::forget(accounts);`.**" not in prompt
    assert "Token movements are the exception" not in prompt
    assert "Consume the handler's `Result` with `.unwrap()`" in prompt
    assert "What a CPI does is not modelled" in prompt

    anchor = _flat(_author_system_prompt())
    assert "Reaching a handler on an Anchor program" in anchor
    assert "jiminy program" not in anchor and "cvlr_jiminy_" not in anchor


@pytest.mark.parametrize(
    "generation, account, key, owner, other_account",
    [
        ("SOLANA_PINOCCHIO_0_11", "AccountView", "address()", "owned_by(&id)", "AccountInfo; 16"),
        ("SOLANA_PINOCCHIO_0_10", "AccountView", "address()", "owned_by(&id)", "AccountInfo; 16"),
        ("SOLANA_PINOCCHIO_0_9", "AccountInfo", "key()", "owner()", "AccountView"),
        ("SOLANA_PINOCCHIO_0_8", "AccountInfo", "key()", "owner()", "AccountView"),
    ],
)
def test_a_pinocchio_run_is_told_its_own_account_type(
    generation, account, key, owner, other_account
):
    """Pinocchio's account type changed name and accessors at 0.10, so each line is told the
    spellings its program compiles with, and none of the Anchor mechanics. A copy is a `clone()`
    everywhere: `AccountInfo` is not `Copy` before 0.9.1, and `AccountView` is only under a feature."""
    from composer.spec.cvlr import reference

    ref = getattr(reference, generation)
    prompt = _flat(_author_system_prompt(ref.caveats, ref.shim))
    assert "Reaching a handler on a Pinocchio program" in prompt
    assert "cvlr_pinocchio_accounts()" in prompt
    assert f"[{account}; 16]" in prompt
    assert f"a.{key} != b.{key}" in prompt
    assert f"`{key}`, `{owner}`" in prompt
    assert "= (accounts[0].clone(), accounts[1].clone());" in prompt
    assert other_account not in prompt
    assert "Reaching a handler on an Anchor program" not in prompt
    assert "Context::new" not in prompt
    assert "Token movements are the exception" not in prompt
    assert "What a CPI does is not modelled" in prompt
    anchor = _flat(_author_system_prompt())
    assert "Pinocchio program" not in anchor and "cvlr_pinocchio_" not in anchor


def test_the_author_is_told_the_subject_of_a_rule_is_the_programs_code():
    """The system prompt used to define a rule body as "call the code under test" and never say
    whose code that was. The properties are stated behaviourally, so a faithful mirror satisfies
    them on their own terms."""
    prompt = _flat(_author_system_prompt())
    assert "The code under test is the program's, always" in prompt
    assert "A rule that drives a function *you* wrote proves a property of your function" in prompt


def test_descending_below_the_handler_is_allowed_only_into_the_program_s_own_code():
    """This replaces a flat "the handler is the floor" rule, which over-shot.

    That rule was written to stop rules driving a harness-authored *copy* of a handler, and it did —
    but it also forbade the move every shipped verification project makes when a CPI is in the way:
    drive the program's own accounting core with nondet domain structs. The prover does not model
    what a CPI does, so a post-state property across one is often out of reach at handler level, and
    forbidding the descent leaves the author with only bad options.

    What matters is authorship, not depth: ``crate::<module>::<fn>`` narrows scope honestly, a ``fn``
    in the spec module verifies the author. So the prompt must keep prefering the handler, permit the
    descent into program code, and require it be declared and its cost stated.
    """
    prompt = _flat(_author_system_prompt())
    assert "Start at the handler, and descend only for a reason you can name" in prompt
    # the authorship line stays standing; the shape and its obligations are recipe K7
    assert "The function must be the program's" in prompt and "Recipe K7" in prompt
    recipe = _recipe("K7")
    assert "a version of it written in the harness is a reimplementation" in recipe
    # the descent has to reach the report, or it is a silent narrowing
    assert "Declare it" in recipe
    assert "Say what it costs, in the commentary" in recipe


def test_avoiding_the_dispatcher_is_justified_by_cost_not_by_pointer_analysis():
    """The paragraph this replaces said not to start at ``entry`` because the program's own
    ``#[error_code]`` reaches string formatting the pointer analysis rejects. That is true, and it
    is a worked example of *routing around a pointer-analysis failure by moving the call target* —
    which is exactly the move both failing units then made one level deeper, in headers that
    paraphrase it. The reasons to prefer a handler are cost and scope; keep the technique out of
    them."""
    prompt = _flat(_author_system_prompt())
    body = prompt.split("Call the handler, not the dispatcher")[1].split("Start at the handler")[0]
    assert "pointer analysis" not in body
    assert "all of which the prover pays for" in body


def test_the_ladder_has_a_rung_for_a_rule_the_prover_cannot_analyze():
    """Step 3 enumerated four outcomes — compile error, VIOLATED, vacuous, timeout — and [3308] is
    none of them: it is an error, not a verdict. Every listed remedy was "change your rule", so an
    author facing an unnamed outcome generalized the pattern until the prover was happy."""
    prompt = _flat(_author_task_prompt())
    assert "A rule the prover could not analyze" in prompt
    for code in ("[3308]", "[3006]"):
        assert code in prompt


def test_the_three_remedies_are_named_and_reimplementation_is_not_one_of_them():
    prompt = _flat(_author_task_prompt())
    rung = prompt.split("A rule the prover could not analyze")[1].split("Step 4")[0]
    assert "summarize_for_prover(symbol_pattern, why, returns)" in rung
    assert "weaken the rule to a sub-property" in rung
    assert "skip the property" in rung
    assert "Do not respond by verifying your own copy of the program's code" in rung


def test_an_unanalyzable_handler_is_a_legitimate_skip():
    """The deeper cause under all four gaps: with the honest exits closed — the skip guidance is a
    list of discouragements, and an expected failure means "the program is defective", which was not
    true here — the mirror was the only door left open."""
    prompt = _flat(_author_task_prompt())
    assert "the prover cannot analyze the handler the property is about" in prompt
    assert "not an admission of defeat" in prompt


def test_publishing_requires_saying_what_each_rule_drives():
    assert "result(commentary, property_rules, rule_subjects)" in _author_task_prompt()
    assert "rule_subjects" in _author_system_prompt()


def test_the_judge_is_asked_what_code_is_under_test_before_anything_else():
    """The six-item checklist had no item a mirror would fail. It is non-vacuous, its assertion
    matches the property's words, coverage is complete, the logging is fine. Ordering is claimed to
    be by frequency, and this is what actually went wrong most."""
    prompt = _flat(_judge_system_prompt())
    assert prompt.index("What code is actually under test") < prompt.index("Vacuity")
    assert "proves a property of that helper" in prompt


def test_prover_evidence_does_not_license_verifying_a_copy_of_the_handler():
    """Without this the judge fix is inert: ``prover_output`` rebuttals are near-binding, and the
    author had a genuine [3308] transcript. Any objection would have been conceded away."""
    carve = _flat(_judge_system_prompt()).split("One carve-out")[1]
    assert "never binds you on *whether* the rule reaches the program" in carve


def test_the_first_remedy_names_a_tool_that_exists():
    """The gap that made the previous fix half-inert. The ladder told the author to "summarize the
    offending call", and nothing could: the tuning files are written once by the scaffold and
    `put_harness` writes the harness module. It worked that out itself — *"the only writing tool
    available is put_harness (writes this module only)"* — and reimplemented the handler instead."""
    prompt = _flat(_author_task_prompt())
    assert "summarize_for_prover(symbol_pattern, why, returns)" in prompt
    assert "summarize_for_prover" in _flat(_author_system_prompt())


def test_the_author_is_warned_that_a_summary_is_unsound():
    """It is a sharper instrument than the mirror it replaces: summarizing the code a property is
    about gives a passing rule that checked nothing, and unlike a mirror it leaves no trace in the
    harness at all."""
    assert "never the handler" in _flat(_author_task_prompt())
    assert "summarizing the code a property is *about*" in _recipe("K10")


def test_the_judge_weighs_summaries_the_same_way_it_weighs_mirrors():
    prompt = _flat(_judge_system_prompt())
    item_one = prompt.split("2. **Vacuity")[0]
    assert "the summaries and the edits to the program, the same way" in item_one
    assert "hollows out" in item_one


def _judge_loop_item() -> str:
    return _flat(_judge_system_prompt()).split("5. **What the loops")[1].split("6. **A satisfy")[0]


def test_every_bundle_section_the_judge_cites_exists():
    """The judge defers to the bundle rather than restating it, which is what let its own copy of
    the loop ladder go stale when `optimistic_loop` became an author tool. A deferral to a heading
    that was renamed is the same failure again, so every cited heading is checked against the
    bundle."""
    import re
    from importlib.resources import files

    cited = re.findall(r'the section "([^"]+)"', _flat(_judge_system_prompt()))
    bundle = (files("composer.kb") / "resources" / "cvlr_baseline_facts.md").read_text()
    headings = set(re.findall(r"^## (.+)$", bundle, re.MULTILINE))
    assert len(cited) == 3  # vacuity (2), clog! (7), values the program cannot produce (8)
    assert set(cited) <= headings, set(cited) - headings


def test_every_recipe_the_judge_cites_exists():
    """The judge defers to recipes as it does to bundle sections, and a renumbered recipe would
    leave it pointing at nothing."""
    import re

    from composer.kb.kb_context import CVLR_SOLANA_RECIPES, _kb_model

    cited = set(re.findall(r"recipe (K\d+)", _flat(_judge_system_prompt())))
    assert "K4" in cited
    assert cited <= {r.id for r in _kb_model(CVLR_SOLANA_RECIPES).recipes}


def test_the_judge_is_told_a_missing_clog_can_make_a_counterexample_wrong():
    """Recipe K2's case, which the bundle's `clog!` section does not cover: without the log the
    rule can fail on a value the program never produces, so an expected failure resting on such a
    counterexample is a finding nobody should believe yet."""
    from composer.kb.kb_context import CVLR_SOLANA_RECIPES, _kb_model

    item = _flat(_judge_system_prompt()).split("7. **`clog!` discipline")[1].split("8. **")[0]
    assert "recipe K2" in item and "expected-to-fail" in item
    assert "K2" in {r.id for r in _kb_model(CVLR_SOLANA_RECIPES).recipes}


def test_the_author_is_told_sysvars_are_read_directly():
    """The stake run split handlers in six of seven components to pass `Clock` and `Rent` in as
    parameters, because the tuning files made `Sysvar::from_account_info` external. With that fixed,
    the recipe is what keeps an author from reaching for the workaround out of habit."""
    from composer.kb.kb_context import CVLR_SOLANA_RECIPES, _kb_model, kb_loader

    (k3,) = [r for r in _kb_model(CVLR_SOLANA_RECIPES).recipes if r.id == "K3"]
    assert "from_account_info" in k3.search_terms
    text = kb_loader(CVLR_SOLANA_RECIPES)("K3")
    assert text is not None and "cvlr_assume!(*clock_info.key == sysvar::clock::id());" in text


def test_the_judge_is_told_where_optimistic_loop_is_and_what_justifies_it():
    """The setting is in the conf, which the judge never reads. What justifies it is one
    observation — the reported iteration rising with the bound — and anything short of that leaves
    the sound remedies open."""
    item = _judge_loop_item()
    assert "listed at the end of your input" in item
    assert "the reported iteration rose with it" in item
    assert "Reject it and say which remedy to try" in item


def test_the_judge_is_told_optimistic_loop_reaches_every_rule_in_the_unit():
    """The author turns it on for one loop and every rule in the submission inherits it; a judge
    checking only the rule that hit the loop passes the rest unexamined."""
    item = _judge_loop_item()
    assert "every rule in the unit" in item
    assert "`record_skip` naming the loop" in item


def test_the_judge_is_told_a_summary_drops_writes_rather_than_allowing_anything():
    """The Prover models a summarized call as returning an arbitrary value and writing nothing
    beyond the cells the summary names (`sbf/tac/TACDefaultSummarizer.kt`). The prompt used to say
    "assume anything could happen", which points the judge at the milder half — a result a rule
    reads — and away from the unsound one: a dropped write, whose state keeps its old value."""
    item_one = _flat(_judge_system_prompt()).split("2. **Vacuity")[0]
    assert "anything could happen" not in item_one
    assert "writes nothing" in item_one and "Check the writes first" in item_one


def test_the_judge_is_told_the_instruments_are_in_its_input_and_nowhere_else():
    """The gap this closed. The prompt instructed a review of the summaries and ``input_parts``
    handed the judge only the draft, the rules, the skips and the rebuttals — so the instruction
    was addressed to something the judge had never seen. A judge told to weigh what it was not
    given goes looking, and the tuning files it would find hold the scaffold's canonical directives
    and every sibling unit's, none of which this author added."""
    item_one = _flat(_judge_system_prompt()).split("2. **Vacuity")[0]
    assert "listed at the end of your input" in item_one
    assert "`get_harness` will not show you either" in item_one


def test_the_judge_is_told_early_panic_makes_a_rejection_property_vacuous():
    """The unsoundness specific to this munge, and one the verdict cannot show: `early_panic`
    deletes the error path, so a rule asserting that bad input is refused goes green over a program
    that no longer has a way to refuse it. Only the ``is_err()`` form: the contrapositive the author
    is taught counts a panic as a non-success, so the judge must not reject that one."""
    item_one = _flat(_judge_system_prompt()).split("2. **Vacuity")[0]
    assert "fatal to a rejection rule written as" in item_one
    assert "is vacuous" in item_one
    assert "The contrapositive form is unaffected" in item_one


def test_the_judge_is_told_a_mock_is_the_mirror_problem_one_level_down():
    """`mock_fn` is the one munge kind that can put the author's own code under a rule while the
    rule still names a program function. So it has to face the question item 1 already asks, rather
    than being waved through because the attribute sits on real source."""
    item_one = _flat(_judge_system_prompt()).split("2. **Vacuity")[0]
    assert "harness-mirror problem wearing an attribute" in item_one
    assert "whose code is at the bottom" in item_one


def test_an_unanalyzable_handler_skip_names_the_tool_it_tried():
    prompt = _flat(_author_task_prompt())
    assert "`summarize_for_prover` and weakening both failed" in prompt


def test_the_author_is_told_a_directive_can_match_nothing():
    """Otherwise the only feedback is a repeat of the same error, and the response to that is to
    guess another spelling — which is what happened five times in one unit."""
    prompt = _recipe("K10")
    assert "matched **no symbol at all**" in prompt
    assert "the library function one level out" in prompt


def test_no_specific_symbol_is_offered_as_a_worked_example():
    """The example this replaces named `<vault::VaultError as core::fmt::Display>::fmt`, which is in
    no build of that program — the compiler inlines it. Two separate runs wrote it because the
    prompt did, kept it after being told it matched nothing, and paid a submission each time. A
    prompt cannot know a build's symbols; the report can, so it is the report's job."""
    prompt = _flat(_author_task_prompt()) + _recipe("K10")
    assert "VaultError" not in prompt


def test_the_author_is_told_when_to_stop_summarizing():
    """Nothing bounded the remedy, so it did not stop: eleven directives over nine submissions,
    seven matching real symbols, walking a formatting chain frame by frame while the error stayed
    identical. The code was inlined into the handler, where no summary reaches."""
    prompt = _recipe("K10")
    assert "Give up on this remedy after about three directives down one path" in prompt
    assert "inlined *into the handler itself*" in prompt


def test_the_author_knows_the_charter_without_holding_the_tool():
    """The charter as the author sees it (`docs/cvlr-backend-plan.md` §7.6.3).

    The author no longer applies a munge — `code_editor` commissions one — but it still has to know
    what is worth asking for, because it owns the diagnosis and the editor owns the remedy. The
    closed list is the point either way: the give-up boundary is the vocabulary, so a kind that is
    not on it has to become a skip rather than an improvisation, and here that arrives as the
    editor's refusal.
    """
    prompt = _flat(_author_system_prompt())
    assert "code_editor(request)" in prompt
    assert "You do not make it" in prompt
    assert "charter is fifteen kinds" in prompt
    assert "The editor can refuse, and a refusal is information" in prompt
    # early_panic must not be sold as the answer to the one thing it cannot do.
    assert "does **not** help an acceptance property" in prompt


def test_the_author_is_told_what_a_cpi_stand_in_cannot_do():
    """Both constraints were measured, not reasoned about (`docs/who-edits-the-program.md` §13.4).

    A stand-in that moves lamports or decodes the instruction payload does not work, and neither
    failure names itself: the first is a `[3003]` through `AccountInfo::lamports`'s `Rc`, and the
    second is not an error at all but a VIOLATED verdict whose counterexample no path in the program
    can produce. The 2026-09-21 run paid two prover jobs to find them, which is the cost this text
    exists to stop repeating.
    """
    assert "Recipe K6" in _flat(_author_system_prompt())
    prompt = _recipe("K6")
    assert "Move nothing." in prompt
    assert "Decode nothing." in prompt
    assert "[3003] dereference of a register with unknown provenance" in prompt
    assert "Instruction::new_with_bincode" in prompt
    prompt = _flat(_author_system_prompt())
    # And the reason the second one needs a *second* swap: the kind redirects a name, not a function.
    assert "swaps a whole module the same way" in prompt


def test_every_kind_the_editor_offers_is_named_to_the_author():
    """A request is only as good as the author's sense of what is available, and the skip rate is
    the metric this backend watches — so a kind the author does not know about is a skip that never
    had to happen. Extraction is the newest and the one two of a gate run's eight skips wanted."""
    prompt = _flat(_author_system_prompt())
    for kind in (
        "early_panic", "mock_fn", "inline_never", "hook_on_entry", "hook_on_exit",
        "redirect_module", "swap_import", "narrow_fixed", "native_muldiv", "narrow_wide_int",
        "mock_method", "exact_fixed", "native_math",
    ):
        assert kind in prompt, kind
    assert "an extraction" in prompt
    # And the narrowing it buys, since the author is the one who declares what a rule drives.
    assert "proves nothing about the checks that stayed in the enclosing function" in prompt


def test_the_author_is_warned_off_mocking_a_methods_caller():
    """The mistake that costs a whole run, because it produces no error to read.

    A `mock_fn` on the free function that *calls* an obstructing method lands, compiles, and
    abstracts nothing — the same prover error returns with nothing to show for the round trip.
    Observed on a real target: twelve rules, one munge, an identical [3308] each time.
    """
    prompt = _flat(_author_system_prompt())
    assert "an alias inside an `impl` block" in prompt
    assert "lands, compiles, and abstracts nothing" in prompt


def test_the_author_is_told_where_a_mock_stand_in_can_actually_live():
    """The tool's own example named ``crate::certora::mocks::…`` and the author has no way to put a
    file there: ``put_harness`` writes its harness module and nothing else. So the only stand-in an
    author can produce is a ``pub fn`` in that module — and until the scaffold's ``mod specs;``
    became ``pub``, even that path did not resolve from the program's file (E0603). A prompt naming
    an unreachable location costs a turn and a compile to discover.
    """
    prompt = _flat(_author_system_prompt())
    assert "crate::certora::specs::" in prompt
    assert "put a `pub fn` in this module" in prompt
    # And who writes it, since the editor cannot.
    assert _flat("**You write the stand-in, the editor never does**") in prompt
    # The kind whose sound use is narrow, said as a condition rather than a caution.
    assert "only when the property is not about what the stand-in computes" in prompt


def test_a_munge_is_ranked_last_among_the_ways_out():
    """It changes the program the verdicts are about, which nothing else on the tool list does."""
    prompt = _flat(_author_system_prompt())
    assert "most consequential thing in this run" in prompt
    assert _flat("a different rule; a summary, if the code in the way is not") in prompt


def test_shrinking_a_bounded_collection_is_offered_only_behind_the_sound_version():
    """It is a real munge and it is unsound in a direction nothing reports: a property proved for
    two entries is not proved for eight. `cvlr_assume!` on the length does the same work and puts
    the bound in the rule, where the report states it."""
    prompt = _flat(_author_system_prompt())
    assert "unsound in a direction nothing reports" in prompt
    assert "Use the assume" in prompt


def test_the_descent_example_is_real_code_against_the_test_scenario():
    """The workaround for P6 is the one the author is most likely to need and least able to check,
    so its example is not illustrative — it compiles.

    **Verified 2026-09-03** against ``test_scenarios/solana_vault_idl``, whose `vault_accounting`
    module is the accounting core this example descends to. To re-verify: add `cvlr` and
    `cvlr-solana` as optional deps behind a `certora` feature on the `vault` package, paste the
    block into a `#[cfg(feature = "certora")] pub mod` with `use super::*; use cvlr::prelude::*;`
    inside a `#[rule] pub fn`, and `cargo check -p vault --features certora`.

    The two details a first draft got wrong are pinned below: `nondet()` is implemented for scalars
    and not for `Pubkey` (``cvlr_nondet_pubkey()`` is), and the transition returns a `Split` rather
    than mutating an out-param.
    """
    prompt = _recipe("K7")
    assert "crate::vault_accounting::apply_withdrawal(&mut vault, amount, true).unwrap()" in prompt
    assert "authority: cvlr_nondet_pubkey()" in prompt
    assert "cvlr_assert!(before - vault.balance == amount);" in prompt


def test_the_test_scenario_still_has_the_core_the_example_descends_to():
    """The example above names a real function. If the fixture loses it the example becomes a lie
    that only an expensive run would catch."""
    from pathlib import Path

    vault = (
        Path(__file__).parent.parent
        / "test_scenarios/solana_vault_idl/programs/vault/src/lib.rs"
    ).read_text()
    assert "pub mod vault_accounting {" in vault
    assert "pub fn apply_withdrawal(" in vault
    assert "pub fn apply_deposit(" in vault
    # The `?` below the handler is what makes `early_panic` reachable at all — without it the
    # munge tool has no trigger anywhere in this fixture (plan §7.6.6).
    assert vault.count("?;") >= 1
    assert "vault_accounting::apply_withdrawal(" in vault, "the handler must call it"


def test_the_author_is_not_sent_to_a_file_it_cannot_write():
    """``put_harness`` replaces one file — this unit's module under ``specs/`` — and the munge editor
    writes the program's own source. Nothing writes the harness siblings the scaffold creates.

    The prompt used to say to add a ``CvlrLog`` impl "in `certora/log.rs`", attached to the habit it
    calls the highest-return one on this backend, and no tool could carry that out. A trait impl is
    legal anywhere in the crate when the type is the crate's own, so the instruction costs nothing to
    honour in the place the author can actually write.
    """
    prompt = _author_system_prompt()
    assert "certora/log.rs" not in prompt
    assert "in your own harness module" in prompt
    # And it says so, rather than leaving the agent to discover it by failing.
    assert "no tool that writes the module tree" in prompt


def test_the_author_is_told_how_to_quantify_over_an_enum():
    """``nondet()`` covers scalars and a struct can be written field by field, but a variant of an
    enum has no inline spelling — so a program with enum inputs needs a ``Nondet`` impl, and the
    first real target's hand-written harness is three of them out of four.

    The catch-all arm is asserted because its absence is the silent failure: a ``match`` naming only
    the discriminants it lists quantifies over a subset of the enum while reading like a proof about
    all of it."""
    prompt = _author_system_prompt()
    assert "impl cvlr::nondet::Nondet for" in prompt
    assert "match nondet::<u64>()" in prompt
    assert "catch-all arm" in prompt


# --------------------------------------------------------------------------------------------
# where CVLR itself comes from
# --------------------------------------------------------------------------------------------


def test_both_prompts_point_at_the_researcher_for_cvlr():
    """The author and the judge, because the judge needs it more.

    Its most useful and most dangerous move is "use helper X instead", and a judge that cannot
    check whether X exists sends the author after a name the compiler will reject.
    """
    for prompt in (_author_system_prompt(), _judge_system_prompt()):
        assert "cvlr_research" in prompt


def test_neither_prompt_still_offers_a_source_mount():
    # A prompt naming a tool that is not bound is worse than one naming none: the agent spends a
    # turn discovering it, and the turn reads as a tool failure rather than as a stale prompt.
    for prompt in (_author_system_prompt(), _judge_system_prompt(), _author_task_prompt()):
        assert "cvlr_source_" not in prompt
        assert "mounted" not in prompt
        assert "crate source" not in prompt
        assert "crate_source" not in prompt


def test_the_judge_prompt_names_every_empirical_evidence_kind_a_rebuttal_can_carry():
    kinds = get_args(Rebuttal.model_fields["evidence_type"].annotation)
    prompt = _judge_system_prompt()
    for kind in kinds:
        if kind != "reasoned":
            assert f"`{kind}`" in prompt


def test_both_prompts_name_the_release_the_answers_are_about():
    """What the mount used to carry in every path it returned.

    Nothing else the agent holds is version-bound: a project it remembers, a manual entry about
    verification practice and its own recollection are all from whenever they were written. The pin
    is what makes the claim true; this is where the agent is told it.
    """
    for prompt in (_author_system_prompt(), _judge_system_prompt()):
        assert "cvlr 0.6.1" in prompt
    assert "no other release" in _flat(_author_system_prompt())


# --------------------------------------------------------------------------------------------
# Design properties over implementation checks (docs/cvlr-design-properties-plan.md, step 1)
# --------------------------------------------------------------------------------------------


def test_the_guidance_ranks_design_invariants_above_account_checks():
    """Certora's reviewers on the stake run: the spec described the code, not the design. The
    guidance had called account validation "the highest-value properties on this chain"."""
    assert "highest-value properties" not in solana_cvlr_guidance()
    ranked = solana_cvlr_guidance().split("in order of\nvalue:")[1]
    assert ranked.index("Design invariants") < ranked.index("Authority over value and control")


def test_the_rent_exempt_minimum_is_not_excluded_as_rent_economics():
    """The exclusion kept half of the stake program's solvency condition off the property list."""
    excluded = _flat(solana_cvlr_guidance().split("should not be extracted as a property")[1])
    assert "The rent-exempt minimum an account must keep is not economics" in excluded


def _stake_component_prompt(ind: int) -> str:
    from composer.pipeline.ecosystem import _render_solana_property_prompt
    from composer.spec.solana.model import (
        SolanaApplication,
        SolanaComponentInstance,
        SolanaProgramInstance,
    )

    app = SolanaApplication.model_validate(
        {
            "application_type": "Staking",
            "description": "One program, one account type every instruction writes.",
            "components": [
                {
                    "name": "Stake",
                    "program_identifier": "stake",
                    "program_id": None,
                    "description": "The program.",
                    "account_types": ["StakeState: all of the program's state."],
                    "instructions": [
                        {
                            "name": name,
                            "description": f"{name} a stake account.",
                            "args": [],
                            "accounts": [],
                            "signers": [],
                            "cpis": [],
                            "requirements": [],
                        }
                        for name in ("split", "merge", "withdraw")
                    ],
                    "components": [
                        {
                            "name": "Split & Merge",
                            "description": "Split and merge.",
                            "instructions": ["split", "merge"],
                            "account_types": ["StakeState"],
                            "requirements": [],
                            "interactions": [],
                        },
                        {
                            "name": "Withdrawal",
                            "description": "Withdraw lamports.",
                            "instructions": ["withdraw"],
                            "account_types": ["StakeState"],
                            "requirements": [],
                            "interactions": [],
                        },
                    ],
                }
            ],
        }
    )
    unit = SolanaComponentInstance(ind=ind, _program=SolanaProgramInstance(0, app))
    return _render_solana_property_prompt(unit, "existing", [])


def test_a_component_may_state_an_invariant_over_its_siblings_instructions():
    """The prompt forbade properties about sibling components, so solvency came out of the stake run
    as four partial properties, one per component. Sibling instructions are listed by name so a
    property can say which handlers it ranges over."""
    prompt = _stake_component_prompt(1)
    assert "do not write properties about them" not in prompt
    assert "name every instruction it ranges over" in _flat(prompt)
    assert "**Split & Merge** (`split`, `merge`)" in prompt


def test_computations_reach_the_extractor_with_a_warning_against_restating_them():
    """Naming where the arithmetic lives invites properties that restate the formula, which hold
    for this implementation only: the reviewers' complaint in a new form. Bounds, not formulas."""
    prompt = _flat(_stake_component_prompt(1))
    assert "Do not restate how the result is computed" in prompt
    assert "cite the source line each such property rests on" in prompt


def test_the_analysis_is_told_not_to_describe_a_computation_by_its_formula():
    from composer.templates.loader import load_jinja_template

    text = _flat(load_jinja_template("solana/analysis_prompt.j2", has_doc=False))
    assert "Do not give the formula or its constants" in text


def test_the_narrow_fixed_point_kind_carries_its_caveats_to_the_judge():
    """`narrow_fixed` changes every result in the unit, by a bounded and known amount. The judge is
    where that becomes a verdict, so the three consequences have to be stated there: rounding is
    unprovable, small factors vanish, and large amounts are assumed away."""
    prompt = _flat(_judge_system_prompt())
    assert "narrow_fixed" in prompt
    assert "A property about rounding, precision or dust cannot have a green verdict" in prompt
    assert "A value below `2^-NFrac` is zero" in prompt
    assert "cvlr_satisfy!" in prompt


def test_the_author_is_sent_to_k15_before_asking_for_a_narrower_type():
    """The recipe holds the choice of `NFrac` and the witness obligation; the editor refuses a
    request that names no `NFrac`, so the author has to have read it first."""
    assert "recipe K15" in _flat(_author_system_prompt())
    recipe = _recipe("K15")
    assert "NarrowFixedU128" in recipe
    assert "Decide it when the unit starts" in recipe
    assert "cvlr_satisfy!" in recipe


def test_k15_says_narrowing_does_not_reach_a_wide_integer_built_from_the_bits():
    """The narrow type keeps the wide encoding, so a program's own `U256` arithmetic on a value's
    bits keeps its cost. A unit narrowed on that program's valuation properties got no verdict from
    it, and K16 used to name K15 as the lever after its redirect."""
    recipe = _recipe("K15")
    assert "What it does not reach: wide arithmetic on the type's bits" in recipe
    assert "uint_types::U256::div_impl" in recipe
    assert "K15's narrower type is the next lever" not in _recipe("K16")
    assert "narrowing does not reach it" in _recipe("K8")


def test_k15_has_the_author_check_the_programs_constants_before_narrowing():
    """A lending program's minimum position value (1e-6) was below `2^-14`. Two minimum-value rules
    verified narrowed and the judge rejected both; the author had chosen `NFrac` without looking at
    the constants its properties compared against."""
    recipe = _recipe("K15")
    assert "Check the program's constants before you ask" in recipe
    assert "`2^(64 - NFrac + Frac)`" in recipe
    assert "which of the program's constants to check first" in _flat(_author_system_prompt())


def test_an_indeterminate_stack_access_pushes_k16():
    """`[3001]` on 256-bit arithmetic is cleared by redirecting the integer type, and summaries do
    not clear it. Without the push, an author spent submissions on summaries and an `inline_never`
    edit and skipped every property that went through the type."""
    from composer.kb.kb_context import CVLR_SOLANA_RECIPES, ErrorSymptom, recipes_pushed_on
    from composer.prover.ptypes import AnalysisErrorKind

    pushed = recipes_pushed_on(CVLR_SOLANA_RECIPES, {ErrorSymptom(error=AnalysisErrorKind.INDETERMINATE_STACK_ACCESS)})
    assert [r.id for r in pushed] == ["K16"]
    recipe = _recipe("K16")
    assert "redirect_module" in recipe
    assert "exactly the same values with the same panics" in recipe
    assert "Read K16" in _recipe("K10")


@pytest.mark.parametrize(
    ("kind", "recipe"),
    [("HEAP_BOUND", "K18"), ("STACK_FRAME_OVERFLOW", "K19"), ("UNKNOWN_PROVENANCE_DEREF", "K20")],
)
def test_a_heap_frame_or_byte_compare_error_pushes_its_recipe(kind: str, recipe: str):
    from composer.kb.kb_context import CVLR_SOLANA_RECIPES, ErrorSymptom, recipes_pushed_on
    from composer.prover.ptypes import AnalysisErrorKind

    pushed = recipes_pushed_on(CVLR_SOLANA_RECIPES, {ErrorSymptom(error=AnalysisErrorKind[kind])})
    assert [r.id for r in pushed] == [recipe]


def test_the_heap_bound_names_the_string_builders_and_a_setting_the_author_does_not_own():
    recipe = _recipe("K18")
    assert "`to_string`" in recipe
    assert "the next power of two" in recipe
    assert "`record_skip` naming it" in recipe


def test_the_error_enum_s_name_is_summarized_under_its_full_path_not_a_fixed_module():
    k10 = _recipe("K10")
    assert "spec_to_string" in k10
    assert "not a fixed `error` module" in k10
    assert "::error::<Enum>::name" not in k10


def test_a_reachability_probe_is_allowed_beside_an_assertion_and_needs_a_reached_control():
    judge = _flat(_judge_system_prompt())
    assert "a reachability probe" in judge
    assert "a control, the same setup with `cvlr_satisfy!(true)`" in judge
    assert "never instead of one" in _flat(_author_system_prompt())
    from importlib.resources import files

    bundle = _flat((files("composer.kb") / "resources" / "cvlr_baseline_facts.md").read_text())
    assert "reports it `SANITY_FAILED`" in bundle
    assert "from Anchor 0.29.0 on" in bundle


def _munge_prompt(name: str) -> str:
    from composer.templates.loader import load_jinja_template

    return _flat(load_jinja_template(name))


def test_the_editor_and_reviewer_know_the_two_wide_integer_kinds():
    """A cap decided by a lending program's own `U256` arithmetic timed out with the `fixed` type
    narrowed. It verified only with the multiply-by-ratio helper computed as one native `muldiv`
    and the `U256`'s multiply and divide computed in 128 bits, so both have to be kinds the editor
    has rather than improvisations it refuses."""
    editor = _munge_prompt("cvlr_munge_editor_system.j2")
    assert "Fifteen kinds, and the closed list *is* your boundary." in editor
    assert "### `native_muldiv`" in editor
    assert "### `narrow_wide_int`" in editor
    assert "**This kind is exact, and that is all that makes it acceptable.**" in editor
    assert "a `narrow_wide_int` request states no bound the unit's values fit within" in editor
    review = _munge_prompt("cvlr_munge_review_system.j2")
    assert "limited to fifteen verification-only kinds" in review
    assert "**On a `native_muldiv`: is it the same function?**" in review
    assert "**On a `narrow_wide_int`: is it narrow where it says and exact everywhere else?**" in review


def test_the_judge_weighs_a_narrowed_wide_integer_and_not_an_exact_muldiv():
    """`narrow_wide_int` assumes values at or above `2^128` away; `native_muldiv` changes nothing a
    verdict means. The judge has to know which is which."""
    prompt = _flat(_judge_system_prompt())
    assert "a rule whose values in that type can reach `2^128` is proved only below it" in prompt
    assert "it changes no verdict's meaning" in prompt


def test_k17_orders_the_exact_kind_first_and_says_a_proof_may_still_need_splitting():
    recipe = _recipe("K17")
    assert "`native_muldiv`, first, because it is exact." in recipe
    assert "**State the bound the unit's values fit within**" in recipe
    assert "**What may remain: a proof that has to be split.**" in recipe
    assert "recipe K17" in _flat(_author_system_prompt())
    assert "fetch K17" in _recipe("K16")
    assert "K17 one that is decided by it" in _recipe("K8")


def test_one_method_has_a_kind_of_its_own():
    """A stand-in for one inherent method (`Reserve::queued_liquidity_amount`, which a borrow cap only
    consumes) was refused because the only kind that reached a method replaced the whole file. The
    method kind delegates to the author's stand-in, and the reviewer holds the gated body to a call."""
    editor = _munge_prompt("cvlr_munge_editor_system.j2")
    assert "### `mock_method`, the kind for one method" in editor
    assert "When the code in the way is one method, `mock_method` is the kind" in editor
    assert "Never write a `mock_fn`, `mock_method` or `swap_import` stand-in yourself." in editor
    review = _munge_prompt("cvlr_munge_review_system.j2")
    assert "**On a `mock_method`: is the gated copy only a call?**" in review
    assert "if it is one method, `mock_method` does" in review
    author = _flat(_author_system_prompt())
    assert "**`mock_method`** is `mock_fn` for a **method**" in author
    assert "a `mock_method` if it is a method" in _recipe("K8")
    assert "a `mock_method` is the same thing for a method" in _flat(_judge_system_prompt())


def test_the_exact_fixed_point_kind_comes_before_narrowing():
    """A lending program's constants span 1e-15 to 1e15, which no 64-bit narrowing holds, and its
    dust threshold needs the precision narrowing removes. The borrow cap verified only once `*` and
    `/` on the full type ran as native `muldiv`s. That is a kind of its own, tried before
    `narrow_fixed`, and the judge is told it changes no verdict's meaning."""
    editor = _munge_prompt("cvlr_munge_editor_system.j2")
    assert "### `exact_fixed`, the first kind for a 128-bit fixed-point type" in editor
    assert "cvlr_fixed::exact::ExactFixedU128<fixed::types::extra::U60>" in editor
    assert "prefer it to `narrow_fixed` whenever a request leaves the choice to you" in editor
    review = _munge_prompt("cvlr_munge_review_system.j2")
    assert "**On an `exact_fixed` or a `narrow_fixed`: is it the type and nothing else?**" in review
    assert "So is an **`exact_fixed`**" in _flat(_judge_system_prompt())
    author = _flat(_author_system_prompt())
    assert "the editor's `exact_fixed` kind computes that type's multiplication and division" in author
    assert "Ask for it first when a timeout sits in `fixed`'s own operations" in author
    recipe = _recipe("K15")
    assert "**First: `exact_fixed`.**" in recipe


def test_the_frame_recipe_checks_rules_under_the_warning_and_does_not_assume_try_accounts():
    recipe = _recipe("K19")
    assert "every rule still checked" in recipe
    assert "may not hold on chain" in recipe
    assert "cannot redirect nodes that might represent the program stack" in recipe
    assert "request_elevation_group" in recipe


def test_checked_arithmetic_has_an_exact_kind():
    """A `SafeMath`-style helper is the standard library's checked and saturating operations, and
    the only kind that reached it was a `redirect_module` that assumes overflow away. `native_math`
    calls `cvlr::mathint::native_math`'s namesakes instead, which fail where the originals fail, so
    the author asks for it first, the reviewer holds the gated copy to the replaced calls, and the
    judge is told it changes no verdict's meaning."""
    editor = _munge_prompt("cvlr_munge_editor_system.j2")
    assert "### `native_math`, the kind for checked and saturating integer arithmetic" in editor
    assert "cvlr::mathint::native_math::i128_ops::checked_mul(self, v)" in editor
    assert "Everything else in the gated copy stays as written, the error mapping included." in editor
    assert "`saturating_neg`, `wrapping_sub`, `unsigned_abs`" in editor
    assert "`<feature> = [\"dep:cvlr\"]`" in editor
    review = _munge_prompt("cvlr_munge_review_system.j2")
    assert "**On a `native_math`: is the only change the calls?**" in review
    assert "check 0 allows that line and no other" in review
    assert "optional `cvlr` dependency in such a crate (check 11)" in review
    assert "The kind covers these standard-library namesakes, and nothing else" in review
    assert "`native_math` comes first" in editor
    assert "tried and its rules still did not finish" in editor
    assert "narrows (check 12)" in review
    author = _flat(_author_system_prompt())
    assert "Ask for it before a `redirect_module` of the helper" in author
    assert "Ask for it when a rule times out" in author
    assert "`saturating_neg`" in author and "`neg`" not in author
    assert "covers `native_muldiv` and `narrow_wide_int`" in author
    assert "So is a **`native_math`**" in _flat(_judge_system_prompt())
    from importlib.resources import files

    bundle = _flat((files("composer.kb") / "resources" / "cvlr_baseline_facts.md").read_text())
    assert "a rule through it times out, ask the editor for `native_math` before any redirect." in bundle
    assert "Do not ask for it before a timeout" in bundle


def test_the_recursion_bound_assertion_pushes_k21():
    from composer.kb.kb_context import CVLR_SOLANA_RECIPES, GeneratedSymptom, recipes_pushed_on
    from composer.prover.ptypes import GeneratedKind

    pushed = recipes_pushed_on(CVLR_SOLANA_RECIPES, {GeneratedSymptom(generated=GeneratedKind.RECURSION_LIMIT)})
    assert [r.id for r in pushed] == ["K21"]


# -- the arithmetic guidance, moved from the worked-example tests ----------------------------------


def test_the_prompt_connects_the_timeout_symptom_to_its_two_causes() -> None:
    """The run this was written for died twice on nonlinear arithmetic with nothing in the prompt
    naming the symptom, so the author had the remedy and no reason to reach for it."""
    rendered = _author_system_prompt()

    assert "nonlinear" in rendered.lower()
    # The symptom as the job reports it.
    assert "HALTs" in rendered or "HALT" in rendered
    # The remedy for each of the two sources.
    assert "redirect_module" in rendered
    assert "cvlr_lemma!" in rendered and ".apply(&ctx)" in rendered


def test_the_prompt_does_not_claim_native_int_removes_nonlinearity() -> None:
    """`NativeInt` removes the bit width, not the multiplication — an author told otherwise would
    convert the rule and resubmit into the same timeout."""
    rendered = _author_system_prompt()

    assert "`NativeInt` does not make a product linear" in rendered


def test_bounding_is_taught_as_soundness_rather_than_speed() -> None:
    """An author who reads it as a performance tip skips it under time pressure, and the run that
    did got a counterexample at ~2.7e62 that it could not tell from a real defect."""
    rendered = _author_system_prompt()

    assert "soundness step, not a speed one" in rendered
    # And the trap is named where the widening is introduced, not only where it bites.
    assert "Where a bound is lost" in rendered


def test_the_judge_is_told_to_recognise_the_lemma_shape_not_the_macro() -> None:
    """The author who first used the discipline hand-rolled it — assert the hypotheses, assume the
    conclusion — and never wrote `cvlr_lemma!`. A judge keyed on the macro sees no lemma at all."""
    rendered = _judge_system_prompt()

    assert "Judge the shape, not the macro" in rendered
    assert "cvlr_assert!" in rendered and "cvlr_assume!" in rendered


# -- the conf the author works under --------------------------------------------------------------


def test_the_author_is_shown_the_conf_rather_than_told_about_it() -> None:
    """Three of its settings used to be paraphrased in hand-written prose, which could drift from
    the dict and did not say what the loop bound *is* — while the same section asked the author to
    report when the bound was too low."""
    rendered = _author_system_prompt(
        conf={"loop_iter": "7", "prover_args": ["-solanaTACMathInt true"]}
    )

    assert '"loop_iter": "7"' in rendered
    assert "-solanaTACMathInt true" in rendered
    # And the old paraphrase, which asserted a bound the conf may not carry, is gone.
    assert "unrolls loops a fixed number of times" not in rendered


def test_the_judge_is_told_a_rule_without_a_lemma_can_still_be_legitimate() -> None:
    """The judge's lemma check treats a discharged lemma as the mark of rigour, which would make it
    read a rule with no lemma, its hard arithmetic asserted directly, as a corner cut. That shape is
    weaker as an artifact and not unsound, and the judge has to be able to tell those apart."""
    rendered = _judge_system_prompt()

    assert "The absence of a lemma is not itself a finding" in rendered
    # And what it does cost is still named, so this is not a blanket permission.
    assert "not an unsound one" in rendered and "weaker" in rendered


def test_the_judge_checks_balance_rules_for_an_effect_preserving_stand_in() -> None:
    """With the real CPI and no munge, the prover's model moves no tokens, so a no-dilution or
    no-spend rule verifies having checked nothing. Two did, on the vault benchmark, before their
    authors added stand-ins; the judge's munge-keyed CPI check never fired, because there was no
    munge to read."""
    rendered = _judge_system_prompt()

    assert "That holds with no munge at all" in rendered
    assert "cvlr_solana::token::spl_token_transfer" in rendered


def test_the_judge_is_told_a_verified_lemma_is_not_an_over_assumption() -> None:
    """`.apply()` ends by assuming its conclusion, which reads like the thing the judge exists to
    reject; unflagged, the mechanism is unusable."""
    rendered = _judge_system_prompt()

    assert "cvlr_lemma!" in rendered
    assert ".verify()" in rendered
