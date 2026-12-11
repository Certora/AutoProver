"""Render a :class:`~composer.rag.types.KeywordQuery` as an SQLite FTS5 ``MATCH`` expression.

Every term is emitted as an FTS5 string literal built only from the tokens FTS5's ``unicode61``
tokenizer would produce, so the output is valid FTS5 whatever the terms contain.

Two cases do not match the Postgres backend's ``tsquery`` for the same query:

- An alternative whose required terms are all stop words. Postgres reduces it to just its
  exclusions, which match nearly every section. FTS5's ``NOT`` needs a left operand, so the
  alternative is dropped and the query matches what its other alternatives match.
- A phrase that contains a stop word. This expression keeps the word, because FTS5 indexed it:
  ``the old value`` does not match a section that only says ``old value``. Postgres
  ``phraseto_tsquery`` drops the word and keeps the distance it occupied, so that phrase matches
  ``old value``, and ``cats and dogs`` matches ``cats or dogs``.
"""

import re

from composer.rag.types import KeywordAlternative, KeywordQuery

#: Function words, which say nothing about a section's topic. A term made only of these is ignored:
#: FTS5 has no stop-word list of its own and would require the word, and question words such as
#: "how" and "what" appear in only a small share of sections, so a query that lists them as terms
#: would lose most of its relevant matches. A phrase keeps them (see :func:`_phrase`).
#:
#: This is the Snowball project's English stop-word list (snowballstem.org), in the version
#: PostgreSQL distributes as ``src/backend/snowball/stopwords/english.stop``.
STOP_WORDS = frozenset("""
    i me my myself we our ours ourselves you your yours yourself yourselves he him his himself
    she her hers herself it its itself they them their theirs themselves what which who whom
    this that these those am is are was were be been being have has had having do does did
    doing a an the and but if or because as until while of at by for with about against between
    into through during before after above below to from up down in out on off over under again
    further then once here there when where why how all any both each few more most other some
    such no nor not only own same so than too very s t can will just don should now
""".split())

#: What ``unicode61`` keeps as token characters: letters and digits. ``_`` is a separator to it,
#: so ``require_invariant`` indexes as the two tokens ``require`` and ``invariant``.
_TOKEN = re.compile(r"[^\W_]+")


def _phrase(term: str) -> str | None:
    """The FTS5 phrase for one term, or ``None`` if it has no searchable token. A term of only stop
    words is dropped. A phrase keeps the stop words inside it, since FTS5 indexed them; Postgres
    drops those words (see the module doc)."""
    tokens = _TOKEN.findall(term.lower())
    if all(t in STOP_WORDS for t in tokens):
        return None
    return '"' + " ".join(tokens) + '"'


def _alternative(alternative: KeywordAlternative) -> str | None:
    required = [p for t in alternative.all_of if (p := _phrase(t)) is not None]
    if not required:
        return None
    excluded = [p for t in alternative.none_of if (p := _phrase(t)) is not None]
    # FTS5's NOT is binary and binds tighter than AND, so the required terms are grouped and each
    # exclusion applies to that group.
    return "(" + " AND ".join(required) + ")" + "".join(f" NOT {p}" for p in excluded)


def to_fts5_query(query: KeywordQuery) -> str | None:
    """The FTS5 ``MATCH`` expression for ``query``, or ``None`` when nothing in it is searchable
    (every alternative's required terms are stop words or punctuation)."""
    alternatives = [a for alt in query.any_of if (a := _alternative(alt)) is not None]
    if not alternatives:
        return None
    if len(alternatives) == 1:
        return alternatives[0]
    return " OR ".join(f"({a})" for a in alternatives)
