from collections.abc import Iterable, Sequence
from itertools import groupby
from typing import TypedDict, cast
from dataclasses import dataclass

from pydantic import BaseModel, Field

@dataclass
class ManualRef:
    headers: list[str]
    content: str
    similarity: float

@dataclass
class ManualSection:
    headers: list[str]
    content: str


def join_parts(parts: Iterable[tuple[list[str], str]]) -> list[ManualSection]:
    """The sections whose parts ``parts`` lists as (path, text), each section's parts adjacent
    and in order."""
    return [
        ManualSection(headers=list(headers), content="\n".join(text for _, text in group))
        for headers, group in groupby(parts, key=lambda part: tuple(part[0]))
    ]

@dataclass
class ManualSectionHit:
    headers: list[str]
    relevance: float

@dataclass
class BlockChunk:
    """One piece of a corpus, as a builder hands it to the database.

    ``chunk`` is the text with each code sample replaced by a ``<code-ref-N>`` tag, and
    ``code_refs`` is those samples in tag order. The embedding, and a manual section's keyword
    index, are computed from ``chunk``. The stored text has the samples written back in."""
    headers: list[str]
    part: int
    code_refs: list[str]
    chunk: str


#: A section's header path as the six h1..h6 columns both backends store: depth beyond the path is
#: None.
type HeaderColumns = tuple[str | None, str | None, str | None, str | None, str | None, str | None]


def header_columns(headers: Sequence[str]) -> HeaderColumns:
    """``headers`` as the six header columns. An empty header counts as absent, and depth beyond
    six is dropped, the same on insert and on lookup, so a path finds what it was stored as."""
    cols = [h or None for h in headers[:6]] + [None] * (6 - min(len(headers), 6))
    assert len(cols) == 6
    return cast(HeaderColumns, tuple(cols))


class KeywordAlternative(BaseModel):
    """One way for a section to match a keyword query: it contains every `all_of` term and none of
    the `none_of` terms."""
    all_of: list[str] = Field(min_length=1, description=(
        "Terms the section must all contain. A one-word term also matches the word's other forms "
        "('invariant' matches 'invariants'). A term of several words must appear as that phrase. "
        "A very common word ('the', 'of', 'how', ...) is ignored when it is a whole term. Inside "
        "a phrase, a SQLite corpus keeps the word, so 'the old value' does not match text that "
        "only says 'old value'; a Postgres corpus drops the word and does match."
    ))
    none_of: list[str] = Field(default_factory=list, description=(
        "Terms the section must not contain, written like the all_of terms."
    ))


class KeywordQuery(BaseModel):
    """A full-text query over a corpus's manual sections: a section matches if it matches any one
    of the alternatives."""
    any_of: list[KeywordAlternative] = Field(min_length=1, description=(
        "The alternatives; a section matching any one of them is returned. Most searches need "
        "just one. Use several for synonyms: [{\"all_of\": [\"ghost\"]}, {\"all_of\": [\"hook\"]}]."
    ))
