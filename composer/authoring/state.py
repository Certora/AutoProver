"""The state an authoring session carries, and the gate that reads it.

The publish gate is a *digest* gate, not a flag: a checker or judge that accepts the draft stamps
the digest of the buffer it accepted into ``validations``, and :func:`check_completion`
requires every ``required_validations`` key to carry a stamp equal to the digest of the buffer as it
stands now. Editing the spec after a green run therefore invalidates that run without anything
having to remember to clear it — the stamp simply stops matching.

The digest covers the skip declarations as well as the spec text, because "this property is skipped,
here is why" is part of what a judge accepted. In a session that runs named checks, the stamp of a
gate that reports those checks' verdicts covers what the run depended on (:func:`checks_digest`),
which leaves the skips out: a run checks the same thing whichever properties are skipped. It also
covers which checks are marked as expected to fail (:func:`make_verdict_stamper`): a run passes only
relative to the markings, so a marking changed after a green run invalidates that run the same way
an edit does. A judge is not shown the markings and a build does not depend on them, so their stamps
leave them out.
"""

import hashlib
from dataclasses import dataclass
from collections.abc import Iterable
from typing import Annotated, Protocol, Sequence
from typing_extensions import TypedDict

from pydantic import BaseModel, Field

from composer.core.state import merge_validation
from composer.spec.blocker import Blocker
from composer.spec.types import CheckName, PropertyTitle


class SkippedProperty(BaseModel):
    """A property the agent explicitly decided not to formalize."""
    property_title: PropertyTitle = Field(description="The unique snake_case title of the property from the batch listing")
    reason: str = Field(description="Justification for why this property was skipped")
    blocker: Blocker | None = Field(
        default=None,
        description="The Prover limitation behind the skip. None when the cause is not one, or when "
        "the backend does not record it.",
    )


def merge_skips(
    left: list[SkippedProperty],
    right: list[SkippedProperty],
) -> list[SkippedProperty]:
    """State reducer: merge by property_title (new justification replaces old).

    An entry with an empty reason is a sentinel for "unskipped" — it removes
    the property from the skip list.
    """
    by_title = {s.property_title: s for s in left}
    for s in right:
        by_title[s.property_title] = s
    return sorted(
        (s for s in by_title.values() if s.reason),
        key=lambda s: s.property_title,
    )


def merge_expected_failures(
    left: dict[CheckName, str], right: dict[CheckName, str]
) -> dict[CheckName, str]:
    """State reducer for the check-name → reason map of checks expected to fail.

    An empty reason removes the marking. The marking tools reject an empty reason, so an empty
    value only comes from the tool that withdraws a marking.

    LangGraph types a reducer as ``(Value, Value) -> Value``. This channel stores
    ``dict[CheckName, str]``, so the update has to be that same map. An empty string is the
    removal signal that fits in it."""
    to_ret = left.copy()
    for k, v in right.items():
        if not v:
            to_ret.pop(k, None)
        else:
            to_ret[k] = v
    return to_ret


class AuthoringExtra(TypedDict):
    """The state every authoring session has, whatever it is authoring. A backend extends this with
    its own mapping type and whatever its gate tools record."""

    curr_spec: str | None
    skipped: Annotated[list[SkippedProperty], merge_skips]
    validations: Annotated[dict[str, str], merge_validation]
    required_validations: list[str]


def spec_digest(
    curr_spec: str,
    skipped: list[SkippedProperty],
    version_history: Sequence[str] = (),
) -> str:
    """The publish surface's identity: the buffered spec, the skip declarations, and — in the
    editing-enabled source pipeline — the applied-edit history, so a stamp earned before a source
    edit goes stale with it. Stamps from gate tools are this value, so any later edit to any of the
    three invalidates them. Sessions without source editing pass no history and hash identically."""
    digester = hashlib.md5()
    digester.update(curr_spec.encode())
    for s in skipped:
        digester.update(f"{s.property_title}:{s.reason}".encode())
        if s.blocker is not None:
            digester.update(f"blocker:{s.blocker.model_dump_json()}".encode())
    for edit_id in version_history:
        digester.update(f"edit:{edit_id}".encode())
    return digester.hexdigest()


class CheckingExtra(AuthoringExtra):
    """An authoring session whose gate runs named checks, any of which the author can mark as
    expected to fail."""

    expected_failures: Annotated[dict[CheckName, str], merge_expected_failures]


def draft_digest(state: AuthoringExtra, version_history: Sequence[str] = ()) -> str:
    """:func:`spec_digest` of the draft as it stands."""
    return spec_digest(state["curr_spec"] or "", state["skipped"], version_history)


def checks_digest(state: AuthoringExtra, version_history: Sequence[str] = ()) -> str:
    """:func:`spec_digest` of what a run of the checks depends on: the spec and the edit history.
    The skip declarations are left out."""
    return spec_digest(state["curr_spec"] or "", [], version_history)


def marked_digest(draft: str, expected_failures: Iterable[CheckName]) -> str:
    """``draft`` bound to the names of the checks marked as expected to fail. The reasons are left
    out: rewording one changes nothing a run checked."""
    digester = hashlib.md5()
    digester.update(draft.encode())
    for name in sorted(expected_failures):
        digester.update(f"expect:{name}".encode())
    return digester.hexdigest()


def checked_digest(state: CheckingExtra, version_history: Sequence[str] = ()) -> str:
    """The digest a verdict stamp carries (:func:`make_verdict_stamper`): what the checks ran on,
    and the markings."""
    return marked_digest(checks_digest(state, version_history), state["expected_failures"])


class ValidationStamper[S: AuthoringExtra](Protocol):
    def __call__(self, state: S, version_history: Sequence[str] = ()) -> dict[str, str]: ...


def make_validation_stamper(key: str) -> ValidationStamper[AuthoringExtra]:
    """A ``state -> {key: digest}`` a gate tool merges into ``validations`` when it accepts the
    draft. Returned rather than inlined so the stamping tool never spells the digest itself."""
    def stamp(state: AuthoringExtra, version_history: Sequence[str] = ()) -> dict[str, str]:
        return {key: draft_digest(state, version_history)}
    return stamp


def make_verdict_stamper(key: str) -> ValidationStamper[CheckingExtra]:
    """:func:`make_validation_stamper` for a gate that accepts the draft on its checks' verdicts,
    which mean what they mean only under the markings."""
    def stamp(state: CheckingExtra, version_history: Sequence[str] = ()) -> dict[str, str]:
        return {key: checked_digest(state, version_history)}
    return stamp


def check_completion[S: AuthoringExtra](
    state: S,
    stampers: Iterable[ValidationStamper[S]],
    version_history: Sequence[str] = (),
    *,
    nothing_written: str = "no spec written yet.",
) -> str | None:
    """None if the publish gate is satisfied, else the reason it is not.

    ``stampers`` are the ones the session's gate tools stamp with. Each required key has to carry
    the stamp its stamper would give the draft as it stands now. A stamp that doesn't match is stale
    (the agent changed something that stamp covers after it was issued) and is reported the same way
    as a missing one — from the gate's point of view they are the same thing: nothing has accepted
    *this* draft."""
    if state["curr_spec"] is None:
        return f"Completion REJECTED: {nothing_written}"
    current: dict[str, str] = {}
    for stamper in stampers:
        current.update(stamper(state, version_history))
    validations = state["validations"]
    for key in state["required_validations"]:
        if key not in current:
            raise ValueError(f"no stamper for the required validation {key!r}")
        if validations.get(key) != current[key]:
            return f"Completion REJECTED: {key} validation not satisfied or stale."
    return None


@dataclass(frozen=True)
class MappingVocab:
    """How one backend words the property→check mapping it validates at publish time. Only wording:
    the checks themselves are the same everywhere."""

    #: What one check is called to the agent — "rule", "test", "check". Per-backend because the
    #: model does better with its own domain's word than with the framework's generic one.
    check_noun: str
    #: The name of the publish tool's mapping argument, so a rejection names the field to fix.
    field_name: str
    #: Where ground truth came from, for the message that rejects a check that never ran. Only read
    #: when :func:`validate_check_mapping` is given a ``ran`` set.
    ran_source: str = ""


def validate_check_mapping(
    mapping: Sequence[tuple[PropertyTitle, Sequence[CheckName]]],
    skipped: list[SkippedProperty],
    titles: Sequence[PropertyTitle],
    vocab: MappingVocab,
    *,
    ran: Sequence[CheckName] | None = None,
) -> str | None:
    """Validate the property→checks mapping declared at completion time. None if valid, otherwise
    one message enumerating every problem.

    Always checked: every non-skipped property is mapped to at least one non-empty check name, no
    skipped property is mapped, every referenced title is one of the batch's, and no title appears
    twice.

    ``ran`` is the set of check names the gating run actually executed, when the backend's checker
    reports them (forge names every test it ran; a backend whose checker does not is passed
    ``None``). Given it, the mapping is checked against ground truth in *both* directions — no
    claimed check that didn't run, no check that ran without being tied back to a property — which
    is what stops the agent from mapping a property to a check it never wrote.
    """
    valid_titles = set(titles)
    skipped_titles = {s.property_title for s in skipped}
    ran_names = set(ran) if ran is not None else None
    noun = vocab.check_noun
    errors: list[str] = []
    mapped: set[PropertyTitle] = set()
    claimed: set[CheckName] = set()
    for title, names_declared in mapping:
        if title not in valid_titles:
            errors.append(f"Unknown property title {title!r} (not one of the batch's properties).")
            continue
        if title in mapped:
            errors.append(f"Property {title!r} appears more than once in the mapping.")
            continue
        mapped.add(title)
        if title in skipped_titles:
            errors.append(
                f"Property {title!r} is marked as skipped and must not appear "
                "in the mapping (un-skip it or remove it)."
            )
            continue
        names = [CheckName(n.strip()) for n in names_declared if n.strip()]
        if not names:
            errors.append(f"Property {title!r} must map to at least one non-empty {noun} name.")
            continue
        if ran_names is None:
            continue
        for name in names:
            claimed.add(name)
            if name not in ran_names:
                errors.append(
                    f"Property {title!r} claims {noun} {name!r}, but no {noun} by that "
                    f"name ran in {vocab.ran_source}."
                )
    for title in titles:
        if title in skipped_titles or title in mapped:
            continue
        errors.append(f"Property {title!r} is neither skipped nor mapped to any {noun}s.")
    for name in sorted((ran_names or set()) - claimed):
        errors.append(
            f"{noun.capitalize()} {name!r} ran but is not tied back to any property in the "
            f"mapping. Every {noun} in the file must demonstrate one of the batch's properties."
        )
    if errors:
        return (
            f"Completion REJECTED: the {vocab.field_name} mapping is invalid. Fix all of the "
            "following and resubmit:\n- " + "\n- ".join(errors)
        )
    return None
