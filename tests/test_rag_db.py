"""Tests for composer.rag.db — every corpus backend's insert and retrieval, against one corpus."""

from typing import AsyncIterator, TYPE_CHECKING, Iterator
from dataclasses import dataclass, field

import numpy as np
import pytest
import pytest_asyncio
from numpy import ndarray
import psycopg.sql as sql
from psycopg_pool.pool_async import AsyncConnectionPool

from composer.rag.db import (
    BlockChunk, ComposerRAGDB, PostgreSQLRAGDatabase, SqliteRag, _tsquery, rag_build_context,
    rag_context,
)
from composer.rag.fts_query import STOP_WORDS
from composer.rag.text import code_ref_tag, expand_code_refs
from composer.rag.render import render_section_lookup
from composer.rag.types import KeywordAlternative, KeywordQuery, ManualSection

from .conftest import MockSentenceTransformer, EMBEDDING_DIM

if TYPE_CHECKING:
    from sentence_transformers import SentenceTransformer


def alt(*all_of: str, none_of: tuple[str, ...] = ()) -> KeywordAlternative:
    return KeywordAlternative(all_of=list(all_of), none_of=list(none_of))


def kq(*alternatives: KeywordAlternative) -> KeywordQuery:
    return KeywordQuery(any_of=list(alternatives))


# ── Test corpus ──

@dataclass
class MockManualSection:
    text: str
    question: str | None = None
    code_refs: list[str] = field(default_factory=list)

type ManualSectionPart = str | tuple[str, str] | MockManualSection

type TestCorpus = dict[
    tuple[str, ...],
    ManualSectionPart | list[ManualSectionPart]
]

_TEST_CORPUS : TestCorpus  = {
    ("CVL", "Invariants"): "Invariants must hold across all transactions in the smart contract.",
    ("CVL", "Invariants", "Checking"): (
         "How are invariants verified?",
         "Invariants are properties that must hold before and after every transaction. They are assumed in the prestate and asserted in the post state"
    ),
    ("CVL", "Rules"): "Rules describe expected behavior of specific contract functions.",
    ("CVL", "Rules", "Example"): MockManualSection(
        text = f"Example usage: {code_ref_tag(0)}",
        question = "show me a CVL example",
        code_refs=["rule sanity { assert true; }"]
    ),
    ("CVL", "Ghosts"): "Ghost variables track abstract state not present in the contract.",
    ("CVL", "Long Topic"): [
        "Part one of the long section.",
        "Part two of the long section.",
    ],
    ("CVL", "Hooks", "Syntax"): MockManualSection(
        code_refs=["hook Sstore uint256 uint256 {}"],
        text=f"Hook example: {code_ref_tag(0)}",
    ),
    ("CVL", "Hooks"): (
        "What are hooks in CVL?",
        "What are hooks in CVL?"
    ),
    # A second "Syntax" section, and a path that ends with another section's whole path.
    ("CVL", "Rules", "Syntax"): "Rule syntax: a name, parameters and a body.",
    ("Appendix", "CVL", "Ghosts"): "Appendix notes on ghost declarations.",
}

def _random_unit_vector(rng: np.random.RandomState) -> ndarray:
    vec = rng.randn(EMBEDDING_DIM).astype(np.float32)
    vec /= np.linalg.norm(vec)
    return vec


def _perturb(vec: ndarray, rng: np.random.RandomState, epsilon: float = 0.05) -> ndarray:
    """Small perturbation of a unit vector — stays close in cosine distance."""
    noise = rng.randn(EMBEDDING_DIM).astype(np.float32)
    noise /= np.linalg.norm(noise)
    perturbed = vec + epsilon * noise
    perturbed /= np.linalg.norm(perturbed)
    return perturbed

def content_iter() -> Iterator[tuple[tuple[str, ...], int, MockManualSection]]:
    for (k, sec) in _TEST_CORPUS.items():
        if not isinstance(sec, list):
            sec = [sec]
        for (part, content) in enumerate(sec):
            if isinstance(content, tuple):
                yield (k, part, MockManualSection(text=content[1], question=content[0]))
            elif isinstance(content, str):
                yield (k, part, MockManualSection(text=content))
            else:
                yield (k, part, content)

@pytest.fixture(scope="session")
def mock_model() -> "SentenceTransformer":
    to_ret = MockSentenceTransformer()
    rng = np.random.RandomState(seed=123456789)
    for (_, _, sec) in content_iter():
        content_vector = _random_unit_vector(rng)
        content : str = sec.text
        if sec.question is not None:
            to_ret.register(f"search_query: {sec.question}", _perturb(content_vector, rng))
        to_ret.register(f"search_document: {content}", content_vector)
    return to_ret #type: ignore

async def _populate(db: ComposerRAGDB) -> None:
    for (sec, part, content) in content_iter():
        mock_chunk = BlockChunk(
            code_refs=content.code_refs,
            part=part,
            chunk=content.text,
            headers=list(sec)
        )
        await db.add_manual_section(mock_chunk)
        await db.add_chunks_batch([mock_chunk])


@pytest_asyncio.fixture(scope="session")
async def postgres_rag(session_pg_database: AsyncConnectionPool | None, mock_model: "SentenceTransformer") -> AsyncIterator[PostgreSQLRAGDatabase | None]:
    if session_pg_database is None:
        yield None
        return
    to_ret = PostgreSQLRAGDatabase(
        conn_string=session_pg_database,
        model=mock_model
    )
    await to_ret.test_connection()
    await _populate(to_ret)
    yield to_ret


@pytest_asyncio.fixture(scope="session")
async def sqlite_rag(tmp_path_factory: pytest.TempPathFactory, mock_model: "SentenceTransformer") -> AsyncIterator[ComposerRAGDB]:
    # Built and then reopened read-only, the way a corpus file baked into an image is used.
    location = SqliteRag(tmp_path_factory.mktemp("sqlite") / "corpus.sqlite")
    async with rag_build_context(location, mock_model) as db:
        await _populate(db)
    async with rag_context(location, mock_model) as db:
        yield db


@pytest_asyncio.fixture(scope="session", params=["sqlite", "postgres"])
async def rag_db(
    request: pytest.FixtureRequest,
    postgres_rag: PostgreSQLRAGDatabase | None,
    sqlite_rag: ComposerRAGDB
) -> AsyncIterator[ComposerRAGDB]:
    if request.param == "sqlite":
        yield sqlite_rag
    else:
        if postgres_rag is None:
            pytest.skip("PG Containers not installed")
            return
        yield postgres_rag

def test_a_code_sample_is_not_scanned_for_tags() -> None:
    # One substitution pass: a sample that contains a tag is stored as written.
    stored = expand_code_refs(
        f"before {code_ref_tag(0)} after",
        [f"sample {code_ref_tag(1)} stays"],
    )
    assert stored == f"before sample {code_ref_tag(1)} stays after"


# ── Manual section tests (no embeddings needed) ──


async def _paths(db: ComposerRAGDB, path: list[str]) -> list[list[str]]:
    return [s.headers for s in await db.find_manual_sections(path)]


@pytest.mark.asyncio
class TestManualSections:
    async def test_retrieve_by_full_path(self, rag_db: ComposerRAGDB) -> None:
        [section] = await rag_db.find_manual_sections(["CVL", "Invariants"])
        assert section.headers == ["CVL", "Invariants"]
        assert "Invariants must hold across all transactions" in section.content

    async def test_leading_headings_may_be_left_out(self, rag_db: ComposerRAGDB) -> None:
        assert await _paths(rag_db, ["Hooks", "Syntax"]) == [["CVL", "Hooks", "Syntax"]]
        assert await _paths(rag_db, ["Long Topic"]) == [["CVL", "Long Topic"]]

    async def test_the_path_ends_at_the_section(self, rag_db: ComposerRAGDB) -> None:
        # Not the subsection under it.
        assert await _paths(rag_db, ["Invariants"]) == [["CVL", "Invariants"]]

    async def test_every_section_the_path_ends_at(self, rag_db: ComposerRAGDB) -> None:
        assert await _paths(rag_db, ["Syntax"]) == [["CVL", "Hooks", "Syntax"], ["CVL", "Rules", "Syntax"]]

    async def test_a_full_path_wins(self, rag_db: ComposerRAGDB) -> None:
        assert await _paths(rag_db, ["CVL", "Ghosts"]) == [["CVL", "Ghosts"]]
        assert await _paths(rag_db, ["Ghosts"]) == [["Appendix", "CVL", "Ghosts"], ["CVL", "Ghosts"]]

    async def test_the_headings_must_be_consecutive(self, rag_db: ComposerRAGDB) -> None:
        assert await _paths(rag_db, ["CVL", "Syntax"]) == []

    async def test_an_empty_header_is_absent(self, rag_db: ComposerRAGDB) -> None:
        # Stored paths never hold "" (it is stored as absent), so a lookup must read it the same way.
        assert await _paths(rag_db, ["CVL", "Invariants", ""]) == [["CVL", "Invariants"]]
        assert await _paths(rag_db, [""]) == []

    async def test_retrieve_nonexistent(self, rag_db: ComposerRAGDB) -> None:
        assert await _paths(rag_db, ["Nonexistent", "Section"]) == []
        assert await _paths(rag_db, ["CVL"] * 7) == []

    async def test_multipart_section(self, rag_db: ComposerRAGDB) -> None:
        [section] = await rag_db.find_manual_sections(["CVL", "Long Topic"])
        assert section.content == "Part one of the long section.\nPart two of the long section."

    async def test_code_refs_expanded(self, rag_db: ComposerRAGDB) -> None:
        [section] = await rag_db.find_manual_sections(["CVL", "Hooks", "Syntax"])
        assert "hook Sstore uint256 uint256 {}" in section.content
        assert code_ref_tag(0) not in section.content

    async def test_a_keyword_query_does_not_match_inside_code(self, rag_db: ComposerRAGDB) -> None:
        # "Sstore" occurs only inside the hook's code sample. Keyword search indexes the tagged
        # text, so it does not match, and retrieving the section still returns the sample.
        hits = await rag_db.search_manual_keywords(kq(alt("Sstore")))
        assert [h.headers for h in hits] == []
        [section] = await rag_db.find_manual_sections(["CVL", "Hooks", "Syntax"])
        assert "Sstore" in section.content

    async def test_keyword_search(self, rag_db: ComposerRAGDB) -> None:
        hits = await rag_db.search_manual_keywords(kq(alt("invariants")))
        assert len(hits) > 0
        assert hits[0].headers == ["CVL", "Invariants"]

    async def test_headers_under_a_prefix(self, rag_db: ComposerRAGDB) -> None:
        # A multipart section is listed once.
        listed = await rag_db.manual_headers(["CVL", "Hooks"])
        assert sorted(listed) == [["CVL", "Hooks"], ["CVL", "Hooks", "Syntax"]]
        assert ["CVL", "Long Topic"] in await rag_db.manual_headers(["CVL"])
        assert len(await rag_db.manual_headers(["CVL"])) == sum(k[0] == "CVL" for k in _TEST_CORPUS)
        # Matched from the first level: ["CVL", "Ghosts"] is not under the prefix ["Ghosts"].
        assert await rag_db.manual_headers(["Ghosts"]) == []
        assert len(await rag_db.manual_headers([])) == len(_TEST_CORPUS)
        assert await rag_db.manual_headers(["Nonexistent"]) == []


# ── Embedding / vector search tests ──


@pytest.mark.asyncio
class TestFindRefs:
    async def test_find_matching_document(self, rag_db: ComposerRAGDB) -> None:
        # "How are invariants verified?" is a registered query near the
        # Invariants/Checking doc vector
        results = await rag_db.find_refs("How are invariants verified?", similarity_cutoff=0.9)
        assert len(results) >= 1
        assert results[0].similarity > 0.99
        assert "Invariants are properties" in results[0].content

    async def test_best_match_ranked_first(self, rag_db: ComposerRAGDB) -> None:
        results = await rag_db.find_refs(
            "How are invariants verified?", similarity_cutoff=0.3, top_k=10
        )
        assert len(results) >= 1
        # The closest doc should be the invariants entry
        assert "Invariants" in results[0].content
        assert results[0].similarity > 0.99
        # Any additional results should be less similar
        for r in results[1:]:
            assert r.similarity < results[0].similarity

    async def test_similarity_cutoff_filters(self, rag_db: ComposerRAGDB) -> None:
        # Even the best Q/A pair has similarity ~0.999, not 1.0 —
        # a cutoff of 0.9999 should exclude everything
        results = await rag_db.find_refs(
            "How are invariants verified?", similarity_cutoff=0.9999
        )
        assert len(results) == 0

    async def test_code_refs_inlined_in_results(self, rag_db: ComposerRAGDB) -> None:
        # "show me a CVL example" is near the Rules/Example doc which has a code ref
        results = await rag_db.find_refs("show me a CVL example", similarity_cutoff=0.9)
        assert len(results) >= 1
        assert "rule sanity { assert true; }" in results[0].content
        assert code_ref_tag(0) not in results[0].content


# ── Keyword-query parity: a query matches the same sections on every backend ──


@pytest.mark.asyncio
class TestKeywordQuery:
    async def test_stop_words_are_not_required(self, rag_db: ComposerRAGDB) -> None:
        hits = await rag_db.search_manual_keywords(kq(alt("what", "are", "the", "invariants")))
        assert hits and hits[0].headers == ["CVL", "Invariants"]

    async def test_none_of_excludes(self, rag_db: ComposerRAGDB) -> None:
        hits = await rag_db.search_manual_keywords(kq(alt("invariants", none_of=("transactions",))))
        assert ["CVL", "Invariants"] not in [h.headers for h in hits]

    async def test_any_of_matches_either(self, rag_db: ComposerRAGDB) -> None:
        hits = await rag_db.search_manual_keywords(kq(alt("ghost"), alt("hooks")))
        found = {tuple(h.headers) for h in hits}
        assert ("CVL", "Ghosts") in found and ("CVL", "Hooks") in found

    async def test_an_exclusion_stays_in_its_alternative(self, rag_db: ComposerRAGDB) -> None:
        # The Rules section mentions "contract", but its alternative excludes nothing.
        hits = await rag_db.search_manual_keywords(
            kq(alt("ghost", none_of=("contract",)), alt("rules"))
        )
        assert ["CVL", "Rules"] in [h.headers for h in hits]
        assert ["CVL", "Ghosts"] not in [h.headers for h in hits]

    async def test_required_terms_stay_in_their_alternative(self, rag_db: ComposerRAGDB) -> None:
        # Ghosts matches the second alternative without containing "invariants".
        hits = await rag_db.search_manual_keywords(kq(alt("invariants", "transactions"), alt("ghost")))
        assert ["CVL", "Ghosts"] in [h.headers for h in hits]

    async def test_a_term_of_several_words_is_a_phrase(self, rag_db: ComposerRAGDB) -> None:
        hits = await rag_db.search_manual_keywords(kq(alt("must hold")))
        assert {tuple(h.headers) for h in hits} == {("CVL", "Invariants"), ("CVL", "Invariants", "Checking")}
        assert await rag_db.search_manual_keywords(kq(alt("hold must"))) == []

    async def test_punctuation_in_a_term_is_not_an_error(self, rag_db: ComposerRAGDB) -> None:
        hits = await rag_db.search_manual_keywords(kq(alt("invariants:", '"unbalanced (quote')))
        assert isinstance(hits, list)

    async def test_only_stop_words_matches_nothing(self, rag_db: ComposerRAGDB) -> None:
        assert await rag_db.search_manual_keywords(kq(alt("the", "of"))) == []

    async def test_min_depth(self, rag_db: ComposerRAGDB) -> None:
        hits = await rag_db.search_manual_keywords(kq(alt("invariants")), min_depth=3)
        assert [h.headers for h in hits] == [["CVL", "Invariants", "Checking"]]


@pytest.mark.asyncio
async def test_stop_words_are_postgres_english(session_pg_database: AsyncConnectionPool | None) -> None:
    if session_pg_database is None:
        pytest.skip("PG Containers not installed")
    async with session_pg_database.connection() as conn:
        cur = await conn.execute("SELECT setting FROM pg_config WHERE name = 'SHAREDIR'")
        row = await cur.fetchone()
        assert row is not None
        cur = await conn.execute("SELECT pg_read_file(%s)", (f"{row[0]}/tsearch_data/english.stop",))
        row = await cur.fetchone()
        assert row is not None
    assert STOP_WORDS == frozenset(row[0].split())


@pytest.mark.asyncio
async def test_postgres_drops_a_stop_word_inside_a_phrase(
    session_pg_database: AsyncConnectionPool | None,
) -> None:
    """Postgres ``phraseto_tsquery`` drops a stop word inside a phrase, so ``the old value``
    matches text that only says ``old value``."""
    if session_pg_database is None:
        pytest.skip("PG Containers not installed")
    tsquery, params = _tsquery(kq(alt("the old value")))
    statement = sql.SQL("SELECT to_tsvector('english', %s) @@ ({tsquery})").format(tsquery=tsquery)
    async with session_pg_database.connection() as conn:
        for text in ("the old value", "old value here"):
            cur = await conn.execute(statement, (text, *params))
            row = await cur.fetchone()
            assert row is not None and row[0] is True


async def _filtered(db: ComposerRAGDB, *paths: list[str]) -> set[tuple[str, ...]]:
    refs = await db.find_refs(
        "How are invariants verified?", similarity_cutoff=-1.0, top_k=100,
        manual_section=list(paths),
    )
    return {tuple(r.headers) for r in refs}


@pytest.mark.asyncio
class TestFindRefsSectionFilter:
    async def test_a_heading_takes_everything_under_it(self, rag_db: ComposerRAGDB) -> None:
        assert await _filtered(rag_db, ["Rules"]) == {
            ("CVL", "Rules"), ("CVL", "Rules", "Example"), ("CVL", "Rules", "Syntax"),
        }

    async def test_a_path_starts_at_any_level(self, rag_db: ComposerRAGDB) -> None:
        assert await _filtered(rag_db, ["Rules", "Syntax"]) == {("CVL", "Rules", "Syntax")}

    async def test_the_headings_must_be_consecutive(self, rag_db: ComposerRAGDB) -> None:
        assert await _filtered(rag_db, ["CVL", "Syntax"]) == set()

    async def test_several_paths_are_alternatives(self, rag_db: ComposerRAGDB) -> None:
        assert await _filtered(rag_db, ["Long Topic"], ["Hooks", "Syntax"]) == {
            ("CVL", "Long Topic"), ("CVL", "Hooks", "Syntax"),
        }

    async def test_no_paths_is_no_filter(self, rag_db: ComposerRAGDB) -> None:
        assert len(await _filtered(rag_db)) == len(await _filtered(rag_db, [""], []))
        assert ("Appendix", "CVL", "Ghosts") in await _filtered(rag_db)


def test_a_lookup_renders_the_section_or_the_choices() -> None:
    one = ManualSection(headers=["CVL", "Hooks", "Syntax"], content="hook syntax")
    other = ManualSection(headers=["CVL", "Rules", "Syntax"], content="rule syntax")
    assert render_section_lookup(["Syntax"], [one]) == "hook syntax"
    assert render_section_lookup(["Nope"], []) == "No section found for 'Nope'"
    listing = render_section_lookup(["Syntax"], [one, other])
    assert "CVL > Hooks > Syntax" in listing and "CVL > Rules > Syntax" in listing
