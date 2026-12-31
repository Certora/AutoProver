"""State types and the publish gate for the CVLR harness author.

The generic authoring state (:mod:`composer.authoring.state`) supplies the
buffer, the skip list, the expected-failure markings, the validation stamps,
and the digest gate. CVLR adds:

* ``last_verdicts`` — the latest run that produced verdicts: its job link, the
  rules it checked, and what it treated as external (:class:`LastVerdicts`).
* ``property_rules`` — the mapping the publish gate validates.
* ``rule_subjects`` — per rule, the program function it calls, or the program
  function harness code stands in for or a lemma serves (``indirect``).
  Checked before publish.
* ``summaries`` — points-to summaries (:mod:`composer.spec.cvlr.tuning`).
  They enter the digest through ``version_history``. A summary changes what
  the prover checked.
* ``vfs`` and ``version_history`` — edits to the program's source, as whole
  files over the project, and the edit-store ids that produced them. The
  history uses the same digest channel. The edits reach the report through
  ``source_edits``.

Summaries, edits, and the optimistic settings in ``prover_settings`` are also
what the feedback judge sees beyond the draft (:class:`HarnessAssumptions`).
None of them appears in the harness source.

The mapping gate's ground truth is the rule list stored with the verifying
run, read from that build's ``.cvlr_rules`` section. ``#[rule]`` and
``cvlr_rules!`` are how an author writes a rule. Outside the budget wrap-up the
mapping is checked against the list, and publish is refused unless that run was
of the draft as it stands. The wrap-up stores the mapping as given.
"""

import dataclasses
import hashlib
import json
from collections.abc import Collection, Sequence
from textwrap import indent
from typing import Annotated, Literal, NotRequired

from langgraph.graph import MessagesState
from pydantic import BaseModel, Field

from graphcore.graph import FlowInput

from composer.authoring.state import (
    CheckingExtra,
    MappingVocab,
    SkippedProperty,
    check_completion,
    checks_digest,
    draft_digest,
    make_verdict_stamper,
    validate_check_mapping,
)
from composer.prover.ptypes import StatusCodes
from composer.prover.results import UnreadableAlertReport
from composer.spec.context import CacheKey, CvlrGeneration, CvlrJudge
from composer.spec.cvlr.conf import TunableConf, conf_history, merge_settings
from composer.spec.cvlr.externals import ExternalFunctions, ExternalWarnings, grouped
from composer.spec.cvlr.tuning import (
    SummaryDirective,
    SummaryEffect,
    merge_summaries,
    summary_history,
)
from composer.spec.source.live_explorer import VersionedHistory
from composer.spec.source.munge.edit_store import AppliedEdit
from composer.spec.types import CheckName, PropertyTitle, RuleName

#: Stamped when every rule the build listed is accounted for. There is no
#: separate stamp for ``cargo check``. A prover run builds first and reports
#: the compiler's message without submitting when that fails
#: (:class:`composer.spec.cvlr.prover.BuildRejected`).
PROVER_VALIDATION_KEY = "prover"

FEEDBACK = "feedback"

PROVER_STAMPER = make_verdict_stamper(PROVER_VALIDATION_KEY)
#: WorkflowContext child key for the feedback judge (derives its memory namespace and thread ids).
CVLR_JUDGE_KEY = CacheKey[CvlrGeneration, CvlrJudge]("judge")


class PropertyRuleMapping(BaseModel):
    """Maps one property from the batch to the CVLR rule(s) that demonstrate it."""

    property_title: PropertyTitle = Field(
        description="The unique snake_case title of the property (from the batch listing) that "
        "these rules demonstrate"
    )
    rules: list[RuleName] = Field(
        description="The names of the rules in your draft that demonstrate this property. A "
        "`#[rule]` function's name is the rule name; a `cvlr_rules!` invocation named \"solvency\" "
        "over bases `[base_deposit, base_withdraw]` declares `solvency_deposit` and "
        "`solvency_withdraw`, so name those rather than the invocation."
    )
    unestablished: str | None = Field(
        default=None,
        description="What part of the property these rules do not establish, and why: a conjunct "
        "whose rules timed out and were dropped, an entry point no rule reaches, a range a rule "
        "holds only under a pinned value. Leave it unset only when the rules establish the whole "
        "property as stated. The report shows it beside the property's verdicts.",
    )


class Indirect(BaseModel):
    """What a rule checks when it does not call the program function it is about."""

    kind: Literal["stand_in", "lemma"] = Field(
        description="`stand_in` when harness code takes the program function's place in the rule. "
        "`lemma` when the rule verifies a lemma that the proof about the function uses."
    )
    reason: str = Field(
        description="For a stand-in, why the program function itself could not be called: the "
        "prover error it produced, and what you tried before reimplementing it. For a lemma, "
        "which lemma, and what it is for."
    )


class RuleSubject(BaseModel):
    """The program function one rule is about, and how when the rule does not call it."""

    rule: RuleName = Field(description="The rule this describes")
    function: str = Field(
        description="The path of the program function the rule calls, the one harness code stands "
        "in for, or the one whose proof uses the lemma the rule verifies, spelled as the harness "
        "writes it — e.g. `crate::vault_program::deposit`."
    )
    indirect: Indirect | None = Field(
        default=None,
        description="Set only when the rule does not call `function`: what it checks instead. Omit "
        "when the rule calls the program function.",
    )
    family: str | None = Field(
        default=None,
        description="Set when this rule is one of several generated from one declaration: the "
        "name of the `macro_rules!` macro that declares it, or the `name` of the `cvlr_rules!` "
        "invocation. Give every rule that declaration generates the same family. Omit for a rule "
        "declared on its own.",
    )


#: A path into the program under verification starts with this. The harness is
#: a module inside that crate (``src/certora/specs/<unit>.rs``), so the
#: program's items are ``crate::…``. Any other root names a dependency.
_PROGRAM_ROOT = "crate::"
#: Harness code: the units' modules and the scaffold's.
_HARNESS_ROOT = "crate::certora::"


def _outside_the_program(path: str) -> bool:
    """Whether ``path`` is rooted in a dependency. ``<crate::Vault as Trait>::f`` is the program's."""
    return not path.removeprefix("<").startswith(_PROGRAM_ROOT)


def _in_the_harness(path: str) -> bool:
    return path.removeprefix("<").startswith(_HARNESS_ROOT)


def validate_rule_subjects(subjects: list[RuleSubject], declared: Collection[str]) -> str | None:
    """None when every listed rule has exactly one subject naming code in the program.

    A rule may call a dependency, such as ``anchor_lang``'s ``Signer::try_from``,
    verify, and be mapped to a property of the program while establishing
    nothing about the program. The subject names that path, so this check can
    reject it. The mapping gate and the verdict cannot.

    ``declared`` is the rule list the verifying build stored. It is not read
    from the draft.
    """
    listed = set(declared)
    seen: set[RuleName] = set()
    errors: list[str] = []
    for subject in subjects:
        if subject.rule not in listed:
            errors.append(
                f"`rule_subjects` names {subject.rule!r}, which the build did not list."
            )
        elif subject.rule in seen:
            errors.append(f"Rule {subject.rule!r} appears more than once in `rule_subjects`.")
        seen.add(subject.rule)
        if subject.indirect is not None and not subject.indirect.reason.strip():
            errors.append(
                f"Rule {subject.rule!r} has an empty `reason` in `indirect`. Give one, or omit "
                "`indirect` when the rule calls the program function."
            )
        named = subject.function
        if _in_the_harness(named):
            errors.append(
                f"Rule {subject.rule!r} names {named!r}, which is harness code, not the program's. "
                "Name the program function it stands in for, with `indirect` saying why the rule "
                "cannot call that one. For a rule that verifies a lemma, name the program function "
                "whose proof uses the lemma, with an `indirect` of kind `lemma`."
            )
        if _outside_the_program(named):
            errors.append(
                f"Rule {subject.rule!r} names {named!r}, which is not in the program under "
                f"verification: the harness is a module inside that crate, so its own items are "
                f"reachable as `{_PROGRAM_ROOT}…` and anything else is a dependency. A rule that "
                f"drives a dependency proves a property of that dependency, however well it maps to "
                f"the property's words. Drive the program's own code, or skip the property and say "
                f"this is why."
            )
    for name in sorted(listed - seen):
        errors.append(
            f"Rule {name!r} has no entry in `rule_subjects`: say which program function it drives, "
            "or set `indirect` when it does not call one."
        )
    families: dict[str, list[RuleName]] = {}
    for subject in subjects:
        if subject.family is not None:
            families.setdefault(subject.family, []).append(subject.rule)
    for family, rules in sorted(families.items()):
        if len(rules) == 1:
            errors.append(
                f"Only {rules[0]!r} names the family {family!r}. A family is the declaration that "
                "generated several rules: give it to each of them, or omit it for a rule declared "
                "on its own."
            )
    return "\n".join(errors) if errors else None


@dataclasses.dataclass(frozen=True)
class LastVerdicts:
    """The last prover run that produced verdicts, or the last build that listed no rules.

    ``verify_rules`` judges it again under the current markings, and stamps
    without submitting when the draft has not changed since and every rule is
    accounted for.
    """

    status: dict[str, StatusCodes]
    #: Rules that stopped on an assertion the prover generated.
    incomplete: list[str]
    #: Rules the build listed that the report gave no verdict for.
    unverdicted: list[str]
    #: :func:`checked_program_digest` at that run.
    checked: str
    #: The names the build listed, sorted. Empty when the section was present and
    #: named no rules.
    rules: tuple[str, ...]
    #: The job link. ``None`` when nothing was submitted.
    link: str | None
    #: The run's warnings about functions it treated as external.
    external_functions: ExternalWarnings | UnreadableAlertReport
    #: How many runs in a row, ending with this one, had a rule come back
    #: ``TIMEOUT``. A job with one runs to its time limit.
    timeout_streak: int = 0


class LastCvlrAttempt(BaseModel):
    """What a unit carries out of one run and into the next.

    The peer of ``cvl_generation._LastAttemptCache`` and of the EVM author's ``_LastAttemptEdits``
    together, because a CVLR draft is not self-contained: the rules call handlers the program's
    *edits* made reachable, so a draft restored without them does not compile. The edits are carried
    as their edit-store ids, and the working copy is restored as the store's snapshot of the last
    one — every id in the store was reviewed and compiled before it got there.
    """

    spec: str
    version_history: list[str] = []


class CvlrGenerationExtra(CheckingExtra, VersionedHistory):
    property_rules: list[PropertyRuleMapping]
    #: One entry per declared rule: the program function it calls, or the one a
    #: stand-in replaces. See :class:`RuleSubject`.
    rule_subjects: list[RuleSubject]
    #: Points-to summaries, in the order added, the latest for each pattern. Several
    #: ``summarize_for_prover`` calls can land in one graph step, so the reducer
    #: merges them.
    summaries: Annotated[list[SummaryDirective], merge_summaries]
    #: The unit's edits to the program's source: whole files by project-relative
    #: path, laid over the project. Replaced wholesale. ``commit_edit`` and
    #: ``revert_to_edit`` each write a complete snapshot from the edit store,
    #: which is what ``version_history`` names.
    vfs: dict[str, str]
    #: The prover settings this unit submits under. Every unit starts from the
    #: defaults. One unit's change must not reach a sibling.
    #:
    #: ``adjust_prover_config`` writes only the fields it set, and the reducer
    #: applies them, so several calls in one graph step each land.
    prover_settings: Annotated[TunableConf, merge_settings]
    #: Absent until a prover run has produced verdicts.
    last_verdicts: NotRequired[LastVerdicts]
    failed: bool | None
    #: Set when the budget monitor's wrap-up alert fires, in the same update that
    #: lifts the validation gates. The published result is a partial.
    budget_curtailed: bool
    #: The draft as the wrap-up alert found it, before the author prunes it to what can be
    #: published. Absent when there was no alert, or no draft yet.
    before_wrapup: NotRequired[LastCvlrAttempt]


class CvlrGenerationInput(CvlrGenerationExtra, FlowInput):
    pass


class CvlrGenerationState(CvlrGenerationExtra, MessagesState):
    result: NotRequired[str]


def attempt_in(state: CvlrGenerationExtra) -> LastCvlrAttempt | None:
    """The draft ``state`` holds and the edits it was written against, or ``None`` without a draft."""
    draft = state["curr_spec"]
    if not draft:
        return None
    return LastCvlrAttempt(spec=draft, version_history=list(state["version_history"]))


def tuning_history(state: CvlrGenerationExtra) -> tuple[str, ...]:
    """What a verdict depends on besides the draft, as ``version_history`` tokens.

    A summary changes what the prover analyzed without changing the draft. An
    edit to the program is named by its id in ``version_history``. The conf
    decides the loop bound, the solver flags, and whether vacuity is checked.
    Every stamp site passes this, so a change to any of the three after a green
    run drops that run's stamp.
    """
    return (
        summary_history(tuple(state["summaries"]))
        + tuple(state["version_history"])
        + conf_history(state["prover_settings"])
    )


def checked_program_digest(state: CvlrGenerationExtra) -> str:
    """What a prover run checks: the draft, and what :func:`tuning_history` adds to it.

    The skips and the markings are not in it. They change how a run is judged,
    not what it ran, so ``verify_rules`` can judge the same run again.
    """
    return checks_digest(state, tuning_history(state))


def run_of_this_draft(state: CvlrGenerationExtra) -> LastVerdicts | None:
    """The last run, when it checked the draft as it stands now.

    A stamp alone does not say so. Going back to a draft that was stamped before
    makes its stamp current again, while ``last_verdicts`` holds the run of the
    draft in between.
    """
    last = state.get("last_verdicts")
    if last is None or last.checked != checked_program_digest(state):
        return None
    return last


def accepted_run(state: CvlrGenerationExtra) -> LastVerdicts | None:
    """:func:`run_of_this_draft`, when the prover gate has also stamped the draft
    under its current markings."""
    stamp = PROVER_STAMPER(state, tuning_history(state))[PROVER_VALIDATION_KEY]
    if state["validations"].get(PROVER_VALIDATION_KEY) != stamp:
        return None
    return run_of_this_draft(state)


def feedback_stamper(
    state: CvlrGenerationExtra, version_history: Sequence[str] = ()
) -> dict[str, str]:
    """The judge's stamp. It covers everything the judge is briefed on.

    :func:`tuning_history` leaves the authors' reasons out, because rewording one
    does not change what the prover checked. The judge weighs those reasons, and
    the markings, so changing one has to bring the draft back to the judge.
    """
    settings = state["prover_settings"]
    optimistic = settings.optimistic_loop
    recursion = None if settings.recursion is None else settings.recursion.optimistic
    run = run_of_this_draft(state)
    briefed = [
        draft_digest(state, version_history),
        [d.why for d in state["summaries"]],
        None if optimistic is None else optimistic.why,
        None if recursion is None else recursion.why,
        sorted(state["expected_failures"].items()),
        None if run is None else repr(run.external_functions),
    ]
    return {FEEDBACK: hashlib.md5(json.dumps(briefed).encode()).hexdigest()}


@dataclasses.dataclass(frozen=True)
class HarnessAssumptions:
    """What a reviewer has to see besides the harness source.

    Summaries, source edits, and the optimistic settings each change what a green
    rule means, and none of them appears in the harness. The empty case is
    included. The judge's prompt tells it to weigh the summaries, and with no
    briefing it looks at the scaffold's tuning files and every sibling's
    directives.

    Expected-failure markings are included too. They are state, not source.
    """

    summaries: tuple[SummaryDirective, ...]
    #: The editor's account of each edit applied to the program, in the order applied.
    edits: tuple[AppliedEdit, ...] = ()
    #: A unified diff from the project's source to the unit's edited copy. Empty
    #: when there are no edits. The judge reads this along with the editor's
    #: summary.
    diff: str = ""
    #: The unit's prover settings. ``optimistic_loop`` assumes every loop finishes
    #: within ``loop_iter``, so the bound is part of the assumption, and likewise
    #: for optimistic recursion and its bound.
    settings: TunableConf = TunableConf()
    #: The last prover run's own warnings about functions it treated as external.
    #: A verdict that depends on one of them depends on writes the model dropped.
    external_functions: ExternalWarnings | UnreadableAlertReport = ExternalWarnings()
    #: Rule name to the author's reason it should fail. The marking is state, not
    #: source. The judge weighs each one as a claim that the program is defective.
    expected_failures: tuple[tuple[CheckName, str], ...] = ()

    def briefing(self) -> list[str]:
        """What a verdict on this harness depends on, and which rules are marked as meant to fail."""
        return self._conditions() + self._expected_failure_parts()

    def _expected_failure_parts(self) -> list[str]:
        if not self.expected_failures:
            return ["No rule is marked as expected to fail."]
        return [
            "Rules marked as expected to fail:",
            *(f"  {rule}\n{indent(reason, '    ')}" for rule, reason in self.expected_failures),
        ]

    def _conditions(self) -> list[str]:
        optimistic = self.settings.optimistic_loop
        recursion = self.settings.recursion
        optimistic_recursion = recursion.optimistic if recursion is not None else None
        if (
            not self.summaries
            and not self.edits
            and optimistic is None
            and optimistic_recursion is None
            and self.external_functions == ExternalWarnings()
        ):
            return [
                "No points-to summaries, no edits to the program's source, `optimistic_loop` off, "
                "and `optimistic_recursion` off."
            ]
        parts: list[str] = []
        if optimistic is not None:
            parts.append(
                f"`optimistic_loop` is on, loop bound of {self.settings.loop_iter}.\n"
                f"  {optimistic.why}"
            )
        if recursion is not None and optimistic_recursion is not None:
            parts.append(
                f"`optimistic_recursion` is on, recursion bound of {recursion.bound}: paths that "
                "recurse deeper are not checked.\n"
                f"  {optimistic_recursion.why}"
            )
        if self.summaries:
            parts.append("Points-to summaries:")
            parts += [
                f"  {d.pattern}\n"
                f"    Types: {', '.join(d.types)}\n"
                + ("    Writes no memory (reads_only)\n" if d.effect is SummaryEffect.READS_ONLY else "")
                + f"    {d.why}"
                for d in self.summaries
            ]
        if self.edits:
            parts.append("Edits to the program:")
            parts += [
                f"  {e.executive_summary}\n    {e.why_sound}" for e in self.edits
            ]
            if self.diff:
                parts.append(self.diff)
        match self.external_functions:
            case UnreadableAlertReport():
                parts.append(
                    "The last prover run's alert report could not be read, so which functions it "
                    "treated as external is unknown."
                )
            case ExternalWarnings(messages=messages) if messages:
                parts.extend(_external_parts(grouped(self.external_functions)))
            case ExternalWarnings():
                pass
        return parts


def _external_parts(functions: ExternalFunctions) -> list[str]:
    parts = ["Functions the last prover run treated as external:"]
    if functions.may_write:
        parts.append("  May write what their arguments reach, left arbitrary:")
        parts += [f"    {name}" for name in functions.may_write]
    for label, names in (
        ("Drop glue", functions.drop),
        ("Comparisons, result arbitrary", functions.comparison),
        ("Text formatting", functions.formatting),
        ("Panics the Prover does not end the path at", functions.panic),
        ("Recursive, not inlined", functions.recursive),
    ):
        if names:
            parts.append(f"  {label}: {', '.join(names)}")
    parts += [f"  {message}" for message in functions.unread]
    return parts


def harness_assumptions(
    state: CvlrGenerationExtra,
    edits: tuple[AppliedEdit, ...] = (),
    diff: str = "",
) -> HarnessAssumptions:
    """The judge-facing view of what :func:`tuning_history` feeds the digest.

    ``edits`` and ``diff`` are passed in. ``state`` holds edit ids and file
    contents. The accounts live in the edit store, and the diff needs the
    project.
    """
    run = run_of_this_draft(state)
    return HarnessAssumptions(
        summaries=tuple(state["summaries"]),
        edits=edits,
        diff=diff,
        settings=state["prover_settings"],
        external_functions=ExternalWarnings() if run is None else run.external_functions,
        expected_failures=tuple(state["expected_failures"].items()),
    )


def check_cvlr_completion(state: CvlrGenerationExtra) -> str | None:
    return check_completion(
        state,
        (PROVER_STAMPER, feedback_stamper),
        tuning_history(state),
        nothing_written="no harness written yet.",
    )


#: Wording for this backend's publish-time mapping. ``ran_source`` names the
#: list the verifying build stored. The shared sentence is "no rule by that
#: name ran in {ran_source}".
_CVLR_MAPPING = MappingVocab(
    check_noun="rule",
    field_name="property_rules",
    ran_source="the `.cvlr_rules` section of the build that verified this draft",
)


def validate_property_rules(
    property_rules: list[PropertyRuleMapping],
    skipped: list[SkippedProperty],
    titles: list[PropertyTitle],
    declared: Collection[str],
) -> str | None:
    """Check the property-to-rule mapping against the rules the build listed.

    No property may claim a rule the build did not list, and no listed rule
    may go untied to a property. ``declared`` is that list. It is not read
    from the draft.
    """
    for mapping in property_rules:
        if mapping.unestablished is not None and not mapping.unestablished.strip():
            return (
                f"Completion REJECTED: property {mapping.property_title!r} has an empty "
                "`unestablished`. Say what its rules leave out, or omit it when they establish the "
                "whole property."
            )
    return validate_check_mapping(
        [(m.property_title, m.rules) for m in property_rules],
        skipped,
        titles,
        _CVLR_MAPPING,
        ran=[RuleName(name) for name in declared],
    )
