"""LLM-driven grouping of inferred properties into high-level audit claims.

A structured LLM call takes the `FormalizedProperty` list and partitions it into high-level
`PropertyGroup`s (the "P-NN" headings) — each property in exactly one group, while the rules those
properties are formalized by may surface under several groups. Each group's status is rolled up from
its members' rules' verdicts. Groups are identified by the slug the LLM assigns — a per-run snapshot.

A response that misses the schema costs the report every heading it has, so one thing stands
between a malformed answer and the fallback: the call is retried once with the rejection appended.

A single ``general`` fallback group (every property in one group) is used by `build` when the LLM
call raises, validation rejects the grouping, or the grouping covers no properties.
"""
import logging
from collections.abc import Collection, Iterable

from langchain_core.exceptions import OutputParserException
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import HumanMessage, SystemMessage
from pydantic import BaseModel, Field, ValidationError

from composer.llm.structured import with_structured_output
from composer.templates.loader import load_jinja_template
from composer.spec.source.report.schema import (
    FormalizedProperty, GroupStatus, Outcome, PropertyGroup, PropertyKey, RuleRef,
    RuleVerdict,
)

_log = logging.getLogger(__name__)

FALLBACK_SLUG = "general"
FALLBACK_TITLE = "General"


def aggregate_status(outcomes: Iterable[Outcome]) -> GroupStatus:
    """Roll member-rule `Outcome`s up into a `GroupStatus`:
      - any BAD                            -> BAD
      - all GOOD                           -> GOOD
      - some GOOD but not all (no BAD)     -> PARTIAL
      - none GOOD, none BAD                -> UNKNOWN
    """
    all_good = True
    any_good = False
    for o in outcomes:
        if o == Outcome.BAD:
            return GroupStatus.BAD
        if o == Outcome.GOOD:
            any_good = True
        else:
            all_good = False
    if any_good:
        return GroupStatus.GOOD if all_good else GroupStatus.PARTIAL
    return GroupStatus.UNKNOWN


# ---------------------------------------------------------------------------
# LLM grouping I/O (structured-output shapes)
# ---------------------------------------------------------------------------

class PropertyGroupDraft(BaseModel):
    """One high-level property group proposed by the grouping LLM."""
    slug: str = Field(
        ..., min_length=1, max_length=64,
        description="kebab-case ASCII lower-case identifier for the grouping.",
    )
    title: str = Field(description="A 5-12 word human-readable headline for the high-level property.")
    description: str = Field(
        description="1-3 plain-English sentences summarising what the group establishes; "
        "do not name the CVL rules or the individual property titles."
    )
    members: list[PropertyKey] = Field(
        description="The [component, title] pairs in this group; every input property must appear "
        "in exactly one group."
    )


class GroupingResult(BaseModel):
    """The high-level property groups covering every input property exactly once."""
    groups: list[PropertyGroupDraft] = Field(
        description="The high-level property groups; collectively they cover every input property "
        "exactly once."
    )


async def call_grouping_llm(
    *,
    llm: BaseChatModel,
    contract_name: str,
    properties: list[FormalizedProperty],
    max_attempts: int = 2,
) -> GroupingResult:
    """One structured LLM call: the property list in, a `GroupingResult` out, via langchain's
    `with_structured_output`. The model + token budget come from the passed `llm`.

    A response that does not match the schema is retried once with the rejection appended, the
    way `spec/prioritize.py` corrects a ranking. Without it a single malformed response costs the
    report every heading it has, and the caller's fallback is meant for a grouping that could not
    be obtained at all, not for one the model would have got right on a second look. The
    correction is appended to the original request rather than sent as a follow-up turn, so the
    retry stays one self-contained user message."""
    system = load_jinja_template("autoprove_report_grouping_system.j2")
    user = load_jinja_template(
        "autoprove_report_grouping_prompt.j2",
        contract_name=contract_name,
        properties=properties,
    )
    bound = with_structured_output(llm, GroupingResult)

    prompt = user
    for attempt in range(max_attempts):
        try:
            result = await bound.ainvoke([SystemMessage(system), HumanMessage(prompt)])
        except (OutputParserException, ValidationError) as e:
            if attempt == max_attempts - 1:
                raise
            _log.warning("report grouping rejected (attempt %d): %s", attempt + 1, e)
            prompt = (
                f"{user}\n\nA previous attempt was rejected:\n\n{e}\n\n"
                "Return the corrected grouping as structured output matching the schema."
            )
            continue
        assert isinstance(result, GroupingResult)
        return result
    raise AssertionError("unreachable: the loop returns or raises")


def build_groups(
    drafts: list[PropertyGroupDraft],
    props_by_key: dict[PropertyKey, FormalizedProperty],
    rules: dict[RuleRef, RuleVerdict],
    narrowed: Collection[PropertyKey] = (),
) -> list[PropertyGroup]:
    """Turn the LLM's drafts into final `PropertyGroup`s, rolling each group's status up from the
    rules its member properties are formalized by (see `group_status`)."""
    return [
        PropertyGroup(
            slug=d.slug,
            title=d.title,
            description=d.description,
            status=group_status(
                [p for k in d.members if (p := props_by_key.get(k)) is not None], rules, narrowed
            ),
            members=d.members,
        )
        for d in drafts
    ]


def group_status(
    members: list[FormalizedProperty],
    rules: dict[RuleRef, RuleVerdict],
    narrowed: Collection[PropertyKey] = (),
) -> GroupStatus:
    """`aggregate_status` over the members' rules, except that a group whose rules are all GOOD
    is PARTIAL when its claim is not wholly established: a member names a part its rules leave
    out, rests on a rule that drives a stand-in rather than the program, or is one of the
    ``narrowed`` ones, which the run checked at only some of the entry points they name."""
    refs = [ref for p in members for ref in p.rule_refs]
    status = aggregate_status(
        rules[ref].outcome if ref in rules else Outcome.UNKNOWN for ref in refs
    )
    qualified = any(p.unestablished is not None or p.key in narrowed for p in members) or any(
        ref in rules and rules[ref].stand_in is not None for ref in refs
    )
    return GroupStatus.PARTIAL if status is GroupStatus.GOOD and qualified else status


def build_fallback_grouping(properties: list[FormalizedProperty]) -> GroupingResult:
    """A single bucket holding every property, used when structured grouping is unavailable. The
    reason is logged by the caller, not shown to the user."""
    return GroupingResult(groups=[
        PropertyGroupDraft(
            slug=FALLBACK_SLUG,
            title=FALLBACK_TITLE,
            description="All properties.",
            members=[p.key for p in properties],
        )
    ])
