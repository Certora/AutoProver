"""The CVLR author's gates, without an LLM.

Everything here is a property of the machinery around the agent rather than of the agent, which is
what makes it testable in the routine env — and the machinery is where the interesting failures are:

* **The publish gate's ground truth.** ``validate_property_rules`` checks the declared mapping
  against the rules a build listed, both directions. A property claiming a rule that was not
  listed is a hallucinated deliverable; a listed rule nobody claimed is prover time nobody chose
  to spend. The draft text below is an example of what an author writes. These tests pass the
  list in.
* **The shared module declaration.** ``specs/mod.rs`` names every unit, each behind its own cargo
  feature. A module behind a disabled ``cfg`` is never compiled, so a sibling that has not written
  its file yet does not fail this unit's gate.
* **What "accounted for" means.** The prover gate passes with a violated rule in it, provided the
  author marked it. Getting that wrong in either direction is bad: demanding green pushes the author
  to weaken rules until findings disappear, and accepting anything makes the gate decorative.
"""

from pathlib import Path

import asyncio
import contextlib
import dataclasses
from types import SimpleNamespace
from typing import Literal

import pytest
from langchain_core.messages import AIMessage
from langgraph.store.memory import InMemoryStore

from composer.authoring.state import SkippedProperty, checked_digest, draft_digest
from composer.diagnostics.budget import ConstraintType
from composer.prover.conf import SelectRules
from composer.prover.ptypes import StatusCodes
from composer.prover.results import UnreadableAlertReport
from composer.spec.cvlr.conf import OptimisticLoop, RunOverlay, TunableConf, solana_conf
from composer.spec.cvlr.deliverable import source_digest
from composer.spec.cvlr.externals import ExternalWarnings
from composer.spec.cvlr.prover import Submission as CvlrSubmission
from composer.spec.cvlr.harness import (
    CvlrArtifactStore,
    GeneratedHarness,
    HarnessModule,
)
from composer.spec.cvlr.state import (
    PROVER_STAMPER,
    PROVER_VALIDATION_KEY,
    Indirect,
    LastVerdicts,
    PropertyRuleMapping,
    RuleSubject,
    checked_program_digest,
    feedback_stamper,
    tuning_history,
    validate_property_rules,
    validate_rule_subjects,
)
from composer.spec.cvlr import author
from composer.spec.cvlr import verify as verify_mod
from composer.spec.cvlr.tuning import SummaryDirective
from composer.spec.cvlr.verify import CexAnalysis, externals_note, _unverdicted, _verdicts_note, unaccounted
from composer.spec.source.cex_capture import CexAnalysisStore
from composer.spec.source.munge.edit_store import EditStore, MungeEditor
from composer.spec.types import CheckName

_DRAFT_NO_RULES = "//! Every property blocked; see the skips.\n"

DRAFT = """
use cvlr::prelude::*;

/// solvency_holds
#[rule]
pub fn rule_solvency() {
    let x: u64 = nondet();
    clog!(x);
    cvlr_assert!(x == x);
}

cvlr_rules! {
    name: "no_underflow",
    spec: my_spec,
    bases: [base_withdraw, base_deposit],
}
"""

#: The names a build's ``.cvlr_rules`` section listed for ``DRAFT``. Not parsed from it.
DECLARED = ("rule_solvency", "no_underflow_withdraw", "no_underflow_deposit")


def _mapping(**pairs: list[str]) -> list[PropertyRuleMapping]:
    return [
        PropertyRuleMapping(property_title=title, rules=rules) for title, rules in pairs.items()
    ]


def test_a_mapping_that_matches_the_draft_is_accepted():
    # The parametric invocation's *generated* names are what a property may claim — naming the
    # invocation would be naming something the prover never reports.
    err = validate_property_rules(
        _mapping(
            solvency_holds=["rule_solvency"],
            withdraw_never_underflows=["no_underflow_withdraw", "no_underflow_deposit"],
        ),
        [],
        ["solvency_holds", "withdraw_never_underflows"],
        DECLARED,
    )
    assert err is None


def test_a_blank_account_of_what_is_unestablished_is_refused():
    """The report would show it as a property established only in part, with nothing said."""
    mapping = PropertyRuleMapping(property_title="p", rules=["r"], unestablished=" ")
    err = validate_property_rules([mapping], [], ["p"], ["r"])
    assert err is not None and "empty `unestablished`" in err


def test_a_property_cannot_claim_a_rule_the_draft_does_not_declare():
    # The hallucination this gate exists for: a mapping that reads plausibly and names nothing real.
    err = validate_property_rules(
        _mapping(solvency_holds=["rule_solvency_v2"]), [], ["solvency_holds"], DECLARED
    )
    assert err is not None
    assert "rule_solvency_v2" in err


def test_a_declared_rule_must_be_tied_back_to_a_property():
    # The other direction. A rule nobody claimed still costs a prover run every iteration, and it is
    # how a harness accumulates work nobody asked for.
    err = validate_property_rules(
        _mapping(solvency_holds=["rule_solvency"]), [], ["solvency_holds"], DECLARED
    )
    assert err is not None
    assert "no_underflow_withdraw" in err


def test_a_property_that_is_neither_skipped_nor_mapped_is_rejected():
    err = validate_property_rules(
        _mapping(
            solvency_holds=["rule_solvency"],
            withdraw_never_underflows=["no_underflow_withdraw", "no_underflow_deposit"],
        ),
        [],
        ["solvency_holds", "withdraw_never_underflows", "forgotten_one"],
        DECLARED,
    )
    assert err is not None and "forgotten_one" in err


# ---------------------------------------------------------------------------------------------
# What each rule drives
#
# The authoring loop's first real run published two units whose every rule drove a hand-written
# mirror of the handler — a `fn deposit_balance_update`, a `fn withdraw_logic` — because [3308] made
# the real handlers unanalyzable. The prover verified them, the judge accepted them, and the only
# record of the substitution was a doc comment nothing downstream read. The prompts are what stop
# that happening (`tests/test_cvlr_knowledge.py`); this is what stops it happening *silently*.


def test_every_declared_rule_must_say_what_it_drives():
    err = validate_rule_subjects(
        [RuleSubject(rule="rule_solvency", function="crate::vault_program::deposit")],
        DECLARED,
    )
    assert err is not None
    assert "no_underflow_deposit" in err and "no_underflow_withdraw" in err


def test_a_subject_cannot_name_a_rule_the_draft_does_not_declare():
    err = validate_rule_subjects(
        [RuleSubject(rule="rule_solvency_v2", function="crate::f")], DECLARED
    )
    assert err is not None and "rule_solvency_v2" in err and "did not list" in err


def test_rules_one_declaration_generated_share_a_family():
    subjects = [
        RuleSubject(rule="rule_solvency", function="crate::vault_program::deposit"),
        RuleSubject(rule="no_underflow_deposit", function="crate::vault_program::deposit",
                    family="no_underflow"),
        RuleSubject(rule="no_underflow_withdraw", function="crate::vault_program::withdraw",
                    family="no_underflow"),
    ]
    assert validate_rule_subjects(subjects, DECLARED) is None


def test_a_family_of_one_rule_is_refused():
    subjects = [
        RuleSubject(rule="rule_solvency", function="crate::vault_program::deposit",
                    family="solvency_rules"),
        RuleSubject(rule="no_underflow_deposit", function="crate::vault_program::deposit"),
        RuleSubject(rule="no_underflow_withdraw", function="crate::vault_program::withdraw"),
    ]
    err = validate_rule_subjects(subjects, DECLARED)
    assert err is not None and "solvency_rules" in err and "rule_solvency" in err


def test_a_mirror_is_accepted_but_must_say_what_it_stands_in_for():
    """The point is not to forbid the stand-in — today [3308] leaves no alternative for some
    handlers — but to make it a declaration rather than a doc comment."""
    subjects = [
        RuleSubject(rule="rule_solvency", function="crate::vault_program::deposit"),
        RuleSubject(
            rule="no_underflow_withdraw",
            function="crate::vault_program::withdraw",
            indirect=Indirect(
                kind="stand_in",
                reason="[3308] on the #[error_code] path; summarizing and weakening both failed",
            ),
        ),
        RuleSubject(
            rule="no_underflow_deposit",
            function="crate::vault_program::deposit",
            indirect=Indirect(
                kind="stand_in",
                reason="[3308] on the #[error_code] path; summarizing and weakening both failed",
            ),
        ),
    ]
    assert validate_rule_subjects(subjects, DECLARED) is None


def test_an_all_skipped_unit_can_satisfy_the_prover_gate():
    """The wall the honest exit ran into. A unit whose every property is blocked declares no rules,
    so `verify_rules` refused it, so no stamp, so `result` refused it, so `give_up` was the only way
    out — and a considered "nothing here is formalizable, and here is why" got reported as a
    failure. Measured: two of three units in an end-to-end run ended exactly this way."""
    state = _verify_state(_DRAFT_NO_RULES)
    state["skipped"] = [SkippedProperty(property_title="p", reason="[3308] on the handler")]
    tool = verify_mod.VerifyRules(state=state, tool_call_id="tc")
    stamped = tool._nothing_to_submit()
    assert not isinstance(stamped, str), stamped
    assert stamped.update["validations"][PROVER_VALIDATION_KEY] == checked_digest(
        state, tuning_history(state)
    )
    assert stamped.update["last_verdicts"].rules == ()


def test_an_all_skipped_unit_keeps_no_marking():
    state = _verify_state(_DRAFT_NO_RULES)
    state["skipped"] = [SkippedProperty(property_title="p", reason="[3308] on the handler")]
    state["expected_failures"] = {"rule_gone": "the fee is charged twice"}
    answer = verify_mod.VerifyRules(state=state, tool_call_id="tc")._nothing_to_submit()
    assert isinstance(answer, str) and "rule_gone" in answer


def test_a_draft_with_no_rules_and_no_skips_is_still_unfinished():
    """The other half, and the reason stamping the first case is safe rather than a hole: an empty
    draft with nothing declared and nothing skipped has said nothing at all."""
    tool = verify_mod.VerifyRules(state=_verify_state(_DRAFT_NO_RULES), tool_call_id="tc")
    answer = tool._nothing_to_submit()
    assert isinstance(answer, str) and "nothing to submit" in answer


def test_a_mirror_declaration_reaches_the_published_artifact():
    """A verdict on a stand-in is not a verdict on the program. The subject stays on the published
    harness, with the reason that says so."""
    mirror = RuleSubject(
        rule="rule_solvency", function="crate::vault_program::deposit",
        indirect=Indirect(kind="stand_in", reason="[3308]"),
    )
    published = GeneratedHarness(commentary="c", harness=DRAFT, rule_subjects=[mirror])
    assert published.rule_subjects == [mirror]
    assert published.rule_subjects[0].indirect == Indirect(kind="stand_in", reason="[3308]")


def test_a_skipped_property_may_be_absent_but_not_mapped():
    skipped = [SkippedProperty(property_title="forgotten_one", reason="no token model exists")]
    titles = ["solvency_holds", "withdraw_never_underflows", "forgotten_one"]
    full = _mapping(
        solvency_holds=["rule_solvency"],
        withdraw_never_underflows=["no_underflow_withdraw", "no_underflow_deposit"],
    )
    assert validate_property_rules(full, skipped, titles, DECLARED) is None
    # Claiming a rule for a property you also declared unformalizable is a contradiction.
    both = full + _mapping(forgotten_one=["rule_solvency"])
    assert validate_property_rules(both, skipped, titles, DECLARED) is not None


def test_every_unit_is_declared_before_any_unit_authors(tmp_path):
    # Each module is behind its own cargo feature. A module behind a disabled cfg is never
    # compiled, so a sibling that has not written its file yet does not fail this unit's build.
    store = CvlrArtifactStore(tmp_path, Path("programs/prog"))
    modules = [HarnessModule("deposit"), HarnessModule("withdraw")]
    mod_rs, *_ = store.declare_modules(modules)

    text = mod_rs.read_text()
    assert "pub mod deposit;" in text and "pub mod withdraw;" in text
    for module in modules:
        assert not (mod_rs.parent / module.artifact_file).exists()


def test_declaring_modules_never_clobbers_an_authored_harness(tmp_path):
    # Re-declaration happens on a resumed run, and by then some units have real content.
    store = CvlrArtifactStore(tmp_path, Path("."))
    store.declare_modules([HarnessModule("deposit")])
    authored = tmp_path / "src" / "certora" / "specs" / "deposit.rs"
    authored.write_text("#[rule]\nfn rule_real() {}\n")

    store.declare_modules([HarnessModule("deposit"), HarnessModule("withdraw")])
    assert "rule_real" in authored.read_text()


def test_a_marked_rule_does_not_block_the_gate_but_an_unmarked_failure_does():
    status: dict[str, StatusCodes] = {"rule_a": "VERIFIED", "rule_b": "VIOLATED", "rule_c": "VIOLATED"}
    expected = {"rule_b": "the program really does underflow here"}
    # rule_b is a finding the author took responsibility for; rule_c is unfinished work.
    assert unaccounted(status, expected, ()) == ["rule_c"]


def test_a_declared_rule_the_report_gives_no_verdict_for_blocks_the_gate():
    """The roll-up sees only the rules the report names. A declared rule missing from it would
    otherwise leave the draft stamped as if every rule had been checked."""
    status: dict[str, StatusCodes] = {"rule_a": "VERIFIED"}
    assert _unverdicted(["rule_a", "rule_b"], status) == ["rule_b"]
    assert unaccounted(status, {}, ()) == []


def _external_warning(names: str) -> ExternalWarnings:
    return ExternalWarnings((f"The following functions are neither inlined nor summarized. [{names}]",))


def test_the_author_is_told_which_functions_were_external_and_what_that_means():
    """Not a gate: the starting configuration keeps most platform code external on purpose. But a
    rule that reads what one of these may write reads arbitrary values, and the author cannot see
    that from the verdict."""
    assert externals_note(ExternalWarnings()) is None
    note = externals_note(_external_warning("solana_account_info::AccountInfo::resize"))
    assert note is not None
    assert "solana_account_info::AccountInfo::resize" in note
    assert "may write everything its pointer arguments reach" in note
    assert "cannot add inlining directives" in note
    assert "`summarize_for_prover`" in note and "`reads_only`" in note


def test_the_author_is_told_first_which_external_functions_may_write():
    """Squads reported sorted, unique members VERIFIED with the sort external, when an external call
    wrote nothing. The sort was in the list, among drop glue and error formatting."""
    sort = "core::slice::sort::shared::smallsort::insertion_sort_shift_left_0"
    drop = "core::ptr::drop_in_place<solana_account_info::AccountInfo>"
    fmt = "<anchor_lang::error::ErrorCode as core::fmt::Display>::fmt"
    note = externals_note(_external_warning(f"{fmt}, {drop}, {sort}"))
    assert note is not None
    writes = note.index("These may write through their arguments")
    assert writes < note.index(sort) < note.index("Drop glue") < note.index(drop)
    assert note.index(fmt) > note.index("formatting")


def test_a_note_with_only_a_panic_says_the_path_goes_on():
    note = externals_note(_external_warning("core::panicking::assert_failed"))
    assert note is not None
    assert "core::panicking::assert_failed" in note and "The path goes on past one" in note
    assert "These may write through their arguments" not in note


def test_the_author_is_shown_how_to_bound_an_external_value_with_edits_it_can_ask_for():
    """Without this the note's only remedies were commentary and skips, so a property over the stake
    program's activation math, which an author can bound with two edits, went unchecked."""
    note = externals_note(
        _external_warning("solana_stake_interface::state::Delegation::stake_activating_and_deactivating")
    )
    assert note is not None
    assert "an extraction" in note and "`mock_fn`" in note and "commentary of every rule" in note


def test_a_rule_marked_expected_to_fail_that_verifies_is_reported():
    # The more interesting direction: either the defect is not there or the rule does not test for
    # it, and both want the author's attention before the run is called finished.
    status: dict[str, StatusCodes] = {"rule_b": "VERIFIED"}
    marked = {"rule_b": "should underflow"}
    note = _verdicts_note(status, {}, marked, unaccounted(status, marked, ()), [], stamped=False)
    assert "marked as expected failures but VERIFIED: rule_b" in note


def test_the_published_result_carries_the_harness_and_the_property_map():
    harness = GeneratedHarness(
        commentary="ok",
        harness=DRAFT,
        property_rules=_mapping(solvency_holds=["rule_solvency"]),
        final_link="https://prover.certora.com/output/1/abc",
    )
    assert harness.artifact_text == DRAFT
    assert harness.output_link == "https://prover.certora.com/output/1/abc"
    assert harness.property_checks() == [("solvency_holds", ["rule_solvency"])]


# ---------------------------------------------------------------------------
# The prover submission names the rules the build listed
# ---------------------------------------------------------------------------

class _StopProbe(Exception):
    """Cuts the tool off once the submission is captured; no prover is involved."""


async def _stubbed_stage(draft, summaries=(), overlay={}) -> verify_mod.StagedUnit:
    # Builds go through the module's build and write functions, which each test replaces.
    return verify_mod.StagedUnit(
        SimpleNamespace(require_held=lambda: None),  # type: ignore[arg-type]
        SimpleNamespace(session=None),  # type: ignore[arg-type]
    )


#: What a unit's target builds with: the shared feature and the unit's own.
_FEATURES = ("certora", "certora_unit_vault")


def _stubbed_slot() -> contextlib.nullcontext[SimpleNamespace]:
    return contextlib.nullcontext(SimpleNamespace(stage=_stubbed_stage))


def _verify_state(draft: str) -> dict:
    return {
        "messages": [],
        "curr_spec": draft,
        "expected_failures": {},
        "skipped": [],
        "property_rules": [],
        "rule_subjects": [],
        "summaries": [],
        "vfs": {},
        "version_history": [],
        "prover_settings": TunableConf(),
        "required_validations": [],
        "validations": {},
        "failed": None,
        "budget_curtailed": False,
    }


def _built_so(path: Path, payload: bytes):
    """A stand-in chain build whose artifact is ``path``."""
    from composer.cargo.sbf import Built, SbfRun

    path.write_bytes(payload)

    async def build(_session, _submission):
        return SbfRun(
            duration_ms=1,
            verdict=Built(manifest=SimpleNamespace(artifact=path)),  # type: ignore[arg-type]
            confined=True,
        )

    return build


def _unbound_analysis() -> CexAnalysis:
    """Counterexample analysis whose model was never bound.

    ``verify_rules`` builds the handler only once a conf is about to be
    submitted. These runs stop before that. An unbound model fails if a
    handler is built any earlier.
    """
    return CexAnalysis(store=CexAnalysisStore(store=InMemoryStore(), namespace=("t",)))


@pytest.mark.asyncio
async def test_the_submission_names_the_rules_the_build_listed(tmp_path, monkeypatch):
    """The conf's ``rule`` entry is the names in the ``.so``, not names parsed from the draft.

    A regression guard on a real outage, not a hypothetical. This line was once
    ``rules=deps.submission.rules`` — a self-assignment — so every submission inherited from a base
    conf that names no rules. A cloud job with no rule selection ends in FAILED with no report and
    nothing on disk, so the authoring loop saw only "status FAILED" and simplified its harness
    until it was a tautology, which failed identically.

    The draft below declares a name the ELF does not. A reader that scanned the source would submit
    that name. The section lists the two rules the conf must name.
    """

    from tests.test_cvlr_manifest import elf_with_cvlr_rules, record

    so = tmp_path / "prog.so"
    payload = (
        record(0, b"CV1")
        + record(1, b"rule_only_authority_withdraws")
        + record(1, b"rule_balance_conserved")
    )
    captured: dict = {}

    async def write(_session, submission, *, into):
        captured["rules"] = submission.rules
        captured["settings"] = submission.settings
        raise _StopProbe

    async def run(*_args, **_kwargs):
        pytest.fail("write_submission is where this test stops")

    monkeypatch.setattr(verify_mod, "build_for_submission", _built_so(so, elf_with_cvlr_rules(payload)))
    monkeypatch.setattr(verify_mod, "write_submission", write)
    monkeypatch.setattr(verify_mod, "run_submission", run)

    deps = verify_mod.VerifyDeps(
        target=SimpleNamespace(  # type: ignore[arg-type]
            session=None,
            build_slot=_stubbed_slot,
            features=_FEATURES,
        ),
        # What the run started from. The state below carries different settings, which is what a
        # settings edit would have produced and what the submission must actually use.
        submission=CvlrSubmission(manifest_path=Path("/w/Cargo.toml"), stem="unit", msg="m"),
        submission_dir=Path("/w/submissions"),
        prover_opts=None,  # type: ignore[arg-type]
        analysis=_unbound_analysis(),
    )
    token = verify_mod.VerifyRules._dep_ctx.set(deps)
    try:
        # A decoy. The ELF does not list it, so a source scan would name the wrong rule.
        state = {
            **_verify_state("#[rule]\nfn rule_decoy_not_in_the_elf() {}\n"),
            "prover_settings": TunableConf(loop_iter=5),
        }
        tool = verify_mod.VerifyRules(state=state, tool_call_id="tc")
        with pytest.raises(_StopProbe):
            await tool.run()
    finally:
        verify_mod.VerifyRules._dep_ctx.reset(token)

    assert captured["rules"] == SelectRules(
        ("rule_balance_conserved", "rule_only_authority_withdraws")
    )
    # The settings come from state, not from the deps the run was constructed with: they are the
    # author's to change, and a submission built from the starting copy would send the old settings
    # while `version_history` had already recorded the new ones.
    assert captured["settings"] == TunableConf(loop_iter=5)
    # And the selection actually reaches the conf as a `rule` entry.
    conf = solana_conf(
        TunableConf(), RunOverlay(build_script=Path("/w/b.py"), rules=captured["rules"])
    )
    assert conf["rule"] == ["rule_balance_conserved", "rule_only_authority_withdraws"]


@pytest.mark.asyncio
async def test_a_missing_rule_section_writes_no_conf(tmp_path, monkeypatch):
    from tests.test_cvlr_manifest import elf_without_cvlr_rules

    so = tmp_path / "prog.so"

    async def write(*_args, **_kwargs):
        pytest.fail("a missing section must not write a conf")

    monkeypatch.setattr(verify_mod, "build_for_submission", _built_so(so, elf_without_cvlr_rules()))
    monkeypatch.setattr(verify_mod, "write_submission", write)

    deps = SimpleNamespace(
        target=SimpleNamespace(session=None, build_slot=_stubbed_slot, features=_FEATURES),
        submission=CvlrSubmission(manifest_path=Path("/w/Cargo.toml"), stem="unit", msg="m"),
        unit_submission=CvlrSubmission(manifest_path=Path("/w/Cargo.toml"), stem="unit", msg="m"),
        submission_dir=Path("/w/submissions"),
        prover_opts=None,
        analysis=_unbound_analysis(),
    )
    token = verify_mod.VerifyRules._dep_ctx.set(deps)
    try:
        answer = await verify_mod.VerifyRules(
            state=_verify_state("#[rule]\nfn rule_decoy() {}\n"), tool_call_id="tc"
        ).run()
    finally:
        verify_mod.VerifyRules._dep_ctx.reset(token)
    assert isinstance(answer, str)
    assert ".cvlr_rules" in answer and "Nothing was submitted" in answer


@pytest.mark.asyncio
async def test_a_corrupt_rule_section_writes_no_conf(tmp_path, monkeypatch, caplog):
    import logging

    from tests.test_cvlr_manifest import elf_with_cvlr_rules, record

    so = tmp_path / "prog.so"

    async def write(*_args, **_kwargs):
        pytest.fail("a corrupt section must not write a conf")

    monkeypatch.setattr(
        verify_mod,
        "build_for_submission",
        _built_so(so, elf_with_cvlr_rules(record(2, b"SECRET_SECTION_BYTES"))),
    )
    monkeypatch.setattr(verify_mod, "write_submission", write)

    deps = SimpleNamespace(
        target=SimpleNamespace(session=None, build_slot=_stubbed_slot, features=_FEATURES),
        submission=CvlrSubmission(manifest_path=Path("/w/Cargo.toml"), stem="unit", msg="m"),
        unit_submission=CvlrSubmission(manifest_path=Path("/w/Cargo.toml"), stem="unit", msg="m"),
        submission_dir=Path("/w/submissions"),
        prover_opts=None,
        analysis=_unbound_analysis(),
    )
    token = verify_mod.VerifyRules._dep_ctx.set(deps)
    try:
        with caplog.at_level(logging.WARNING):
            answer = await verify_mod.VerifyRules(
                state=_verify_state("fn helper() {}"), tool_call_id="tc"
            ).run()
    finally:
        verify_mod.VerifyRules._dep_ctx.reset(token)
    assert isinstance(answer, str) and "offset 0" in answer
    assert str(so) in caplog.text and "offset 0" in caplog.text
    assert "SECRET_SECTION_BYTES" not in caplog.text


@pytest.mark.asyncio
async def test_an_empty_rule_section_submits_nothing(tmp_path, monkeypatch):
    from tests.test_cvlr_manifest import elf_with_cvlr_rules

    so = tmp_path / "prog.so"

    async def write(*_args, **_kwargs):
        pytest.fail("an empty listing must not write a conf")

    monkeypatch.setattr(verify_mod, "build_for_submission", _built_so(so, elf_with_cvlr_rules(b"")))
    monkeypatch.setattr(verify_mod, "write_submission", write)

    deps = SimpleNamespace(
        target=SimpleNamespace(session=None, build_slot=_stubbed_slot, features=_FEATURES),
        submission=CvlrSubmission(manifest_path=Path("/w/Cargo.toml"), stem="unit", msg="m"),
        unit_submission=CvlrSubmission(manifest_path=Path("/w/Cargo.toml"), stem="unit", msg="m"),
        submission_dir=Path("/w/submissions"),
        prover_opts=None,
        analysis=_unbound_analysis(),
    )
    token = verify_mod.VerifyRules._dep_ctx.set(deps)
    try:
        answer = await verify_mod.VerifyRules(
            state=_verify_state("fn helper() {}"), tool_call_id="tc"
        ).run()
    finally:
        verify_mod.VerifyRules._dep_ctx.reset(token)
    assert isinstance(answer, str) and "nothing to submit" in answer


def _stamped(draft: str, *, rules: tuple[str, ...] | None) -> dict:
    """A draft whose prover stamp matches, with the rule list a run stored unless ``rules`` is None."""
    state = _verify_state(draft)
    state["required_validations"] = [PROVER_VALIDATION_KEY]
    history = tuning_history(state)
    state["validations"] = PROVER_STAMPER(state, history)
    if rules is not None:
        state["last_verdicts"] = LastVerdicts(
            status={}, incomplete=[], unverdicted=[], checked=checked_program_digest(state), rules=rules,
            link=None, external_functions=ExternalWarnings(),
        )
    return state


async def _publish(state: dict, rules: list[str], subjects: list[RuleSubject]):
    tool = author.PublishResultTool(
        state=state,  # type: ignore[arg-type]
        tool_call_id="tc",
        commentary="the account",
        property_rules=_mapping(solvency_holds=rules),
        rule_subjects=subjects,
    )
    token = author.PublishResultTool._dep_ctx.set(["solvency_holds"])
    try:
        return await tool.run()
    finally:
        author.PublishResultTool._dep_ctx.reset(token)


@pytest.mark.asyncio
async def test_publish_checks_the_stored_listing_and_not_the_draft():
    """The draft's `#[rule]` name is a decoy. The stored list is what the mapping is checked against."""
    state = _stamped(
        "#[rule]\nfn rule_decoy_not_in_the_elf() {}\n",
        rules=("rule_solvency",),
    )
    out = await _publish(
        state,
        ["rule_solvency"],
        [RuleSubject(rule="rule_solvency", function="crate::vault::deposit")],
    )
    assert not isinstance(out, str)
    assert out.update["result"] == "the account"

    refused = await _publish(
        state,
        ["rule_decoy_not_in_the_elf"],
        [RuleSubject(rule="rule_decoy_not_in_the_elf", function="crate::vault::deposit")],
    )
    assert isinstance(refused, str) and "rule_decoy_not_in_the_elf" in refused


@pytest.mark.asyncio
async def test_publish_refuses_a_draft_whose_rules_were_not_listed():
    state = _stamped("#[rule]\nfn rule_solvency() {}\n", rules=None)
    answer = await _publish(
        state,
        ["rule_solvency"],
        [RuleSubject(rule="rule_solvency", function="crate::vault::deposit")],
    )
    assert isinstance(answer, str) and "not of this draft" in answer


_SUBJECT = RuleSubject(rule="rule_solvency", function="crate::vault::deposit")


@pytest.mark.asyncio
async def test_publish_refuses_a_stamped_draft_whose_last_run_was_of_another():
    """Going back to an accepted draft makes its stamps current again, and the stored run is still
    the one in between."""
    state = _stamped("// first\n", rules=("rule_solvency",))
    between = {**state, "curr_spec": "// second\n"}
    state["last_verdicts"] = dataclasses.replace(
        state["last_verdicts"], checked=checked_program_digest(between)
    )
    answer = await _publish(state, ["rule_solvency"], [_SUBJECT])
    assert isinstance(answer, str) and "not of this draft" in answer


def _beside(state: dict, *tools: str) -> dict:
    """``state`` as a tool sees it when the model called ``tools`` in one turn."""
    calls = [{"name": name, "args": {}, "id": f"c{i}"} for i, name in enumerate(tools)]
    return {**state, "messages": [AIMessage(content="", tool_calls=calls)]}


@pytest.mark.asyncio
@pytest.mark.parametrize("other", ["put_harness", "verify_rules", "feedback_tool", "give_up"])
async def test_publish_is_refused_in_one_turn_with_a_call_that_can_change_what_it_checks(other: str):
    state = _beside(_stamped(DRAFT, rules=("rule_solvency",)), other, "result")
    assert isinstance(await _publish(state, ["rule_solvency"], [_SUBJECT]), str)


async def _feedback(state: dict, deps: object = None):
    token = author.FeedbackTool._dep_ctx.set(deps)  # type: ignore[arg-type]
    try:
        return await author.FeedbackTool(state=state, tool_call_id="tc").run()  # type: ignore[arg-type]
    finally:
        author.FeedbackTool._dep_ctx.reset(token)


@pytest.mark.asyncio
async def test_the_judge_is_not_run_on_a_draft_the_prover_gate_has_not_stamped():
    """The judge is told what the last run showed, so there has to be one, of this draft."""
    unstamped = {**_stamped(DRAFT, rules=("rule_solvency",)), "validations": {}}
    marked = {**_stamped(DRAFT, rules=("rule_solvency",)), "expected_failures": {"rule_solvency": "r"}}
    for state in (unstamped, marked):
        answer = await _feedback(state)
        assert isinstance(answer, str) and "has not stamped this draft" in answer


@pytest.mark.asyncio
async def test_the_judge_is_refused_in_one_turn_with_a_change():
    state = _beside(_stamped(DRAFT, rules=("rule_solvency",)), "put_harness", "feedback_tool")
    answer = await _feedback(state)
    assert isinstance(answer, str) and "has not stamped" not in answer


def _changes_to_what_the_judge_weighs() -> list:
    summary = SummaryDirective(pattern="^f$", why="a better reason", types=("r0:num",))
    loops = TunableConf(optimistic_loop=OptimisticLoop(why="a better reason"))
    return [
        pytest.param({"summaries": [summary]}, id="a summary's reason"),
        pytest.param({"prover_settings": loops}, id="optimistic_loop's reason"),
        pytest.param({"expected_failures": {"rule_a": "a better reason"}}, id="a marking's reason"),
        pytest.param({"expected_failures": {}}, id="a marking"),
        pytest.param({"curr_spec": "// other\n"}, id="the draft"),
    ]


@pytest.mark.parametrize("change", _changes_to_what_the_judge_weighs())
def test_the_judges_stamp_covers_what_the_judge_weighs(change: dict):
    state = _verify_state(DRAFT) | {
        "summaries": [SummaryDirective(pattern="^f$", why="w", types=("r0:num",))],
        "prover_settings": TunableConf(optimistic_loop=OptimisticLoop(why="w")),
        "expected_failures": {"rule_a": "w"},
    }

    def stamp(s: dict) -> dict[str, str]:
        return feedback_stamper(s, tuning_history(s))  # type: ignore[arg-type]

    assert stamp(state) == stamp(dict(state))
    assert stamp(state) != stamp({**state, **change})


def test_the_judges_stamp_covers_the_external_functions_it_was_shown():
    state = _stamped(DRAFT, rules=("rule_solvency",))
    before = feedback_stamper(state, tuning_history(state))  # type: ignore[arg-type]
    for external in (ExternalWarnings(("[sort]",)), UnreadableAlertReport()):
        run = dataclasses.replace(state["last_verdicts"], external_functions=external)
        changed = {**state, "last_verdicts": run}
        assert feedback_stamper(changed, tuning_history(changed)) != before  # type: ignore[arg-type]


@pytest.mark.parametrize("indirect", [None, Indirect(kind="stand_in", reason="[3308]")])
def test_a_harness_function_is_not_a_subject(indirect: Indirect | None):
    """A copy of a handler in the spec module is ``crate::…`` too. A rule over it says nothing about
    the program unless the subject names what it stands in for."""
    for function in ("crate::certora::specs::vault::deposit_copy", "<crate::certora::specs::V as T>::f"):
        err = validate_rule_subjects([RuleSubject(rule="r", function=function, indirect=indirect)], ["r"])
        assert err is not None and "harness code" in err
    program = RuleSubject(rule="r", function="crate::certora_fees::charge")
    assert validate_rule_subjects([program], ["r"]) is None


@pytest.mark.parametrize("kind", ["stand_in", "lemma"])
def test_an_empty_reason_is_refused(kind: Literal["stand_in", "lemma"]):
    subject = RuleSubject(
        rule="r", function="crate::vault::deposit", indirect=Indirect(kind=kind, reason="  ")
    )
    err = validate_rule_subjects([subject], ["r"])
    assert err is not None and "empty `reason`" in err


def test_a_trait_method_of_the_program_is_the_programs_code():
    subject = RuleSubject(rule="r", function="<crate::Vault as Ledger>::credit")
    assert validate_rule_subjects([subject], ["r"]) is None


def test_the_published_harness_says_which_rules_are_expected_to_fail():
    """Without them a report shows a VIOLATED rule and not the claim it stands for."""
    published = GeneratedHarness(
        commentary="c", harness=DRAFT, settings=TunableConf(),
        expected_failures={CheckName("rule_solvency"): "the fee is charged twice"},
    )
    again = GeneratedHarness.model_validate_json(published.model_dump_json())
    assert again.expected_failures == published.expected_failures


@pytest.mark.asyncio
async def test_the_run_work_directory_is_not_inside_a_prover_internal_directory():
    """Where the run's workspace lives changes what the prover receives.

    The collector skips paths under ``.certora_internal``, so a workspace placed there uploads its
    ``.so`` and tuning files and none of its Rust. Nothing reports it: the job still runs and still
    returns verdicts, and only the report and the counterexample analyzer — which read
    ``.certora_sources`` — come up empty, much later. Confirmed by moving one project between the
    two paths with nothing else changed: seven ``.rs`` files collected from a plain path, zero from
    under ``.certora_internal``.
    """
    from composer.spec.cvlr.pipeline import run_work_directory

    async with run_work_directory() as work:
        assert work.is_dir()
        assert ".certora_internal" not in work.parts
    assert not work.exists()


def test_the_default_conf_enables_vacuity_checking():
    """A blocked author's escape route is to assume the conclusion, and only sanity catches it.

    Both halves of the publish gate pass such a rule: it VERIFIES, and it maps to its property. That
    is not an oversight in the gate — "accounted for, not all green" exists so a violated rule need
    not be smoothed away, and the same choice means the gate has no notion of rule *strength*.
    Vacuity checking is what supplies it, both public examples enable it, and this default had not.
    """
    conf = solana_conf(TunableConf(), RunOverlay(build_script=Path("/w/b.py")))
    assert conf["rule_sanity"] == "basic"


@pytest.mark.parametrize(
    "raw,expected",
    [
        # The one that actually happened, twice in one run.
        ("vault: Deposit & Balance Tracking (8 properties)",
         "vault: Deposit Balance Tracking (8 properties)"),
        ("Withdrawal & Fee Distribution", "Withdrawal Fee Distribution"),
        # Other prose a display name can carry. Non-ASCII is dropped rather than transliterated.
        ("A#B+C;D?E!F", "A B C D E F"),
        ("Café — naïve", "Caf na ve"),
        # Already safe: unchanged, punctuation and all.
        ("ok-name_1.2 [x]", "ok-name_1.2 [x]"),
    ],
)
def test_a_display_name_is_reduced_to_what_the_prover_accepts(raw, expected):
    """``msg`` is built from a component's display name, which is prose written by a model.

    ``certoraRun`` *raises* on a character outside its set, before reading a single rule, so an
    ampersand is enough to fail every submission a unit ever makes — and the author cannot fix it,
    because the name is not in the harness. Two units in one run spent 6 and 13+ submissions on
    exactly this, one of them holding a finished ten-rule harness with three claimed findings.
    """
    from composer.prover.conf import safe_msg

    assert safe_msg(raw) == expected


def test_the_accepted_character_set_stays_a_subset_of_the_cli_s():
    """Ours must be a subset of ``certoraValidateFuncs.validate_msg``'s, not merely similar.

    A subset is what makes drift safe in the direction that matters: if the CLI ever *narrows* its
    set, a strict subset stays valid with no edit here. Being a superset by even one character —
    ``;`` was, on the first cut of this — reintroduces the whole failure for the inputs containing
    it, and the test that would catch it is this one rather than any round-trip.
    """
    import string

    from composer.prover.conf import _MSG_SAFE

    cli_extra = {"(", " ", ",", "/", "[", "'", "-", '"', "_", "]", ".", ")", ":", "\\", "=", "*", "$"}
    cli = set(string.ascii_letters) | set(string.digits) | cli_extra
    assert _MSG_SAFE <= cli, f"not accepted by the CLI: {_MSG_SAFE - cli}"


def test_a_rule_declared_against_a_dependency_is_refused():
    """A rule can drive a *library* function, verify cleanly, and map onto a program property.

    Measured: an end-to-end run shipped
    ``cvlr_assume!(!accounts[1].is_signer); cvlr_assert!(Signer::try_from(..).is_err())`` against a
    property named "depositor must sign". It was GOOD, it was the only assertion in its unit, and it
    establishes a fact about ``anchor_lang`` rather than about the program. Neither the mapping gate
    nor the verdict can see that; the declaration can, because the author named the dependency
    honestly.

    The harness is a module inside the program's crate, so the program's own items are always
    reachable as ``crate::…``. That makes this a spelling rule rather than a guess about which crates
    count as "the program".
    """
    subjects = [
        RuleSubject(
            rule="rule_signer_rejects_non_signer",
            function="anchor_lang::accounts::signer::Signer::try_from",
        )
    ]
    err = validate_rule_subjects(subjects, ["rule_signer_rejects_non_signer"])
    assert err is not None
    assert "not in the program under verification" in err
    assert "anchor_lang" in err


def test_a_rule_declared_against_the_program_s_own_code_is_accepted_at_any_depth():
    """The check is about authorship, not depth: descending to the accounting core a handler wraps is
    the sanctioned move when a CPI blocks a handler-level property (``docs/upstream-defects.md`` P6),
    so it must pass."""
    subjects = [
        RuleSubject(
            rule="rule_core",
            function="crate::vault_accounting::apply_withdrawal",
        )
    ]
    assert validate_rule_subjects(subjects, ["rule_core"]) is None


def test_a_mirror_must_also_name_program_code_as_what_it_stands_in_for():
    """A stand-in's whole claim is "this reproduces *that*". Pointing it at a dependency makes the
    claim unfalsifiable and the caveat meaningless."""
    subjects = [
        RuleSubject(
            rule="rule_mirror",
            function="anchor_lang::accounts::account::Account::try_from",
            indirect=Indirect(kind="stand_in", reason="the real one could not be analyzed"),
        )
    ]
    err = validate_rule_subjects(subjects, ["rule_mirror"])
    assert err is not None
    assert "not in the program under verification" in err


def _harness_with(subjects: list) -> GeneratedHarness:
    return GeneratedHarness(
        commentary="",
        harness="",
        property_rules=[],
        rule_subjects=subjects,
        skipped=[],
        summaries=[],
    )


def test_a_harness_with_no_rules_is_not_a_harness_that_verifies_itself():
    """The gate's reach predicate asked "does any rule drive the program", which answers *no* both
    for a harness of pure mirrors and for one that skipped every property with a reason. Those are
    opposite outcomes, and a run produced the second — seven skips naming the CPI havoc (P6), the
    summaries attempted, and the absent accounting core — and the gate failed the run for it.

    Pinned here rather than in ``test_cvlr_gate``, whose module-level marker makes every test in it
    an expensive live-prover run.
    """
    from tests.test_cvlr_gate import _verifies_only_its_own_code

    assert not _verifies_only_its_own_code(_harness_with([]))

    mirror_only = [
        RuleSubject(
            rule="rule_mirror",
            function="crate::vault_program::deposit",
            indirect=Indirect(kind="stand_in", reason="[3308]"),
        )
    ]
    assert _verifies_only_its_own_code(_harness_with(mirror_only))

    mixed = [*mirror_only, RuleSubject(
        rule="rule_real", function="crate::vault_program::withdraw"
    )]
    assert not _verifies_only_its_own_code(_harness_with(mixed))


# ---------------------------------------------------------------------------------------------
# carrying a draft between runs


class _FakeGraph:
    """Just enough of the compiled graph for ``_remember_attempt``: a last checkpoint."""

    def __init__(self, values: dict[str, object] | None = None, raises: bool = False):
        self._values = values or {}
        self._raises = raises

    async def aget_state(self, _config: object) -> object:
        if self._raises:
            raise RuntimeError("checkpointer is gone")
        return SimpleNamespace(values=self._values)


class _RecordingCtx:
    """``ctx.child(KEY).cache_{get,put}(...)`` without a store behind it."""

    def __init__(self, held: object = None):
        self.put: object = None
        self._held = held

    def child(self, _key: object) -> "_RecordingCtx":
        return self

    async def cache_get(self, _ty: object) -> object:
        return self._held

    async def cache_put(self, value: object) -> None:
        self.put = value


def test_a_units_draft_and_its_edits_are_carried_to_the_next_run():
    """The expensive half is authoring, and a budget-cut unit used to lose all of it: measured on
    the stake benchmark as thousands of lines re-written at full price. The edits travel as their
    edit-store ids, as EVM's do: every id in the store was reviewed and compiled before it got
    there, and the next run restores the working copy from the last one."""
    ctx = _RecordingCtx()
    graph = _FakeGraph({
        "curr_spec": "#[rule]\npub fn rule_x() {}",
        "version_history": ["edit-1", "edit-2"],
    })

    asyncio.run(author._remember_attempt(ctx, graph, "tid"))  # type: ignore[arg-type]

    assert ctx.put is not None
    assert ctx.put.spec == "#[rule]\npub fn rule_x() {}"
    assert ctx.put.version_history == ["edit-1", "edit-2"]


def test_a_unit_that_authored_nothing_caches_nothing():
    # An empty draft would seed the next run with "here is your last draft" and then nothing,
    # which is worse than starting clean.
    ctx = _RecordingCtx()
    asyncio.run(author._remember_attempt(ctx, _FakeGraph({"curr_spec": ""}), "tid"))  # type: ignore[arg-type]
    assert ctx.put is None


def test_losing_the_cache_never_loses_the_error_that_caused_it():
    """This runs in a `finally`, often while a BudgetExceeded is already unwinding. A raise here
    would replace the real failure with a bookkeeping one."""
    ctx = _RecordingCtx()
    asyncio.run(author._remember_attempt(ctx, _FakeGraph(raises=True), "tid"))  # type: ignore[arg-type]
    assert ctx.put is None


def _alerted(state: dict, sort: ConstraintType = "token") -> dict:
    """``state`` after the budget monitor's wrap-up alert."""
    return {**state, **author._wrap_up(state, sort)}  # type: ignore[arg-type]


def _cached_after(state: dict, held: author.LastCvlrAttempt | None = None):
    ctx = _RecordingCtx(held=held)
    asyncio.run(author._remember_attempt(ctx, _FakeGraph(state), "tid"))  # type: ignore[arg-type]
    return ctx.put


async def _restore(sources: dict[str, str]):
    store = EditStore(InMemoryStore(), ("edits",))
    edit_id = await store.commit(
        {"src/lib.rs": "// edited\n"}, executive_summary="s", why_sound="w",
        attribution=MungeEditor(),
        edited_from={"src/lib.rs": source_digest({"src/lib.rs": "// shipped\n"}, "src/lib.rs")},
    )
    return await author._restored_edits(edit_id, store, sources)


def test_the_last_attempts_edits_are_restored_only_onto_the_program_they_were_made_to():
    """They are whole files, so on a changed program they would undo the change."""
    edit, account = asyncio.run(_restore({"src/lib.rs": "// shipped\n"}))
    assert edit is not None and edit.vfs == {"src/lib.rs": "// edited\n"}
    assert "have been restored" in account

    edit, account = asyncio.run(_restore({"src/lib.rs": "// fixed\n"}))
    assert edit is None
    assert "were not restored" in account


def test_a_curtailed_unit_caches_the_draft_the_alert_found():
    """The wrap-up order has it delete every rule it cannot stand behind, so its last draft is often
    a fraction of what it held."""
    full = {**_verify_state("// ten rules\n"), "version_history": ["edit-1"]}
    pruned = {**_alerted(full), "curr_spec": "// one rule\n", "version_history": ["edit-1", "edit-2"]}
    expected = author.LastCvlrAttempt(spec="// ten rules\n", version_history=["edit-1"])
    assert _cached_after(pruned) == expected
    # The other budget's alert comes while the author is pruning.
    assert _cached_after(_alerted(pruned, "time")) == expected


def test_a_unit_curtailed_twice_keeps_what_the_second_run_added():
    """Each run starts from the draft the one before it cached."""
    first = _cached_after(_alerted(_verify_state("// one rule\n")))
    second = _cached_after(_alerted(_verify_state("// one rule and nine more\n")), held=first)
    assert second.spec == "// one rule and nine more\n"


def test_a_unit_alerted_before_it_wrote_anything_caches_what_it_wrote_after():
    empty = {**_verify_state(""), "curr_spec": None}
    assert _cached_after(_alerted(empty)) is None
    assert _cached_after({**_alerted(empty), "curr_spec": "// one rule\n"}).spec == "// one rule\n"


def test_a_unit_that_finished_on_its_own_terms_still_overwrites():
    # Not curtailed: the last draft is the considered one even when it is smaller, and CVL's
    # unconditional overwrite is the behaviour to keep here.
    held = author.LastCvlrAttempt(spec="#[rule]\n" * 40)
    ctx = _RecordingCtx(held=held)
    graph = _FakeGraph({"curr_spec": "#[rule]\npub fn rule_considered() {}", "version_history": []})

    asyncio.run(author._remember_attempt(ctx, graph, "tid"))  # type: ignore[arg-type]

    assert ctx.put is not None and ctx.put.spec == "#[rule]\npub fn rule_considered() {}"
