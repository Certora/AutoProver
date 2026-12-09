"""The SQLite corpus file: its keyword-query rendering and its file-level guarantees. Retrieval
itself is covered against every backend in ``test_rag_db``."""

import argparse
import pathlib
import sqlite3
from typing import TYPE_CHECKING

import pytest

import composer.rag
from composer.input.parsing import add_protocol_args
from composer.input.types import RAGDBOptions
from composer.rag.db import (
    CVL_CORPUS, CVLR_API_CORPUS, CVLR_CORPUS, EXTENDED_CORPUS, FOUNDRY_CORPUS, ComposerRAGDB,
    PostgreSQLRAGDatabase, PostgresRag, SqliteRag, parse_rag_location, rag_build_context,
    rag_context,
)
from composer.rag.fts_query import to_fts5_query
from composer.rag.sqlite import SCHEMA_VERSION, CorpusFileError
from composer.rag.types import BlockChunk, KeywordQuery

from .conftest import MockSentenceTransformer
from .test_rag_db import alt, kq

if TYPE_CHECKING:
    from sentence_transformers import SentenceTransformer


@pytest.mark.parametrize(("query", "expected"), [
    (kq(alt("invariant")), '("invariant")'),
    (kq(alt("how", "are", "invariants", "checked")), '("invariants" AND "checked")'),
    (kq(alt("the old value")), '("the old value")'),
    (kq(alt("ghost"), alt("hook")), '(("ghost")) OR (("hook"))'),
    (kq(alt("ghost"), alt("hook", "sstore")), '(("ghost")) OR (("hook" AND "sstore"))'),
    (kq(alt("ghost", none_of=("hook",))), '("ghost") NOT "hook"'),
    (kq(alt("ghost", none_of=("old value",))), '("ghost") NOT "old value"'),
    (kq(alt("ghost variable"), alt("storage", none_of=("mapping",))),
     '(("ghost variable")) OR (("storage") NOT "mapping")'),
    (kq(alt("require_invariant")), '("require invariant")'),
    (kq(alt("Rule.sanity:", "x")), '("rule sanity" AND "x")'),
    (kq(alt('"unbalanced quote')), '("unbalanced quote")'),
    (kq(alt("ghost", none_of=("the",))), '("ghost")'),
    # An alternative whose required terms are all stop words has no FTS5 spelling (see the module
    # doc); it is dropped.
    (kq(alt("the", none_of=("hook",)), alt("storage")), '("storage")'),
])
def test_to_fts5_query(query: KeywordQuery, expected: str) -> None:
    assert to_fts5_query(query) == expected


@pytest.mark.parametrize("query", [
    kq(alt("the", "of", "and")), kq(alt("", "() : .")), kq(alt("the of")), kq(alt("-"), alt("or")),
])
def test_nothing_searchable(query: KeywordQuery) -> None:
    assert to_fts5_query(query) is None


@pytest.mark.parametrize("term", ['"a', "-", 'x "" y', "OR", "NOT AND", "a*", "^b", "c++ <=> d", "NEAR(a b)"])
def test_every_rendering_is_valid_fts5(term: str) -> None:
    match = to_fts5_query(kq(alt(term, "x", none_of=(term,))))
    assert match is not None
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE VIRTUAL TABLE t USING fts5(content)")
    conn.execute("SELECT * FROM t WHERE t MATCH ?", (match,)).fetchall()


_DOCS = {
    "d1": "ghost variable declared in a mapping",
    "d2": "storage layout and mapping",
    "d3": "storage slots",
    "d4": "ghost hook on storage",
    "d5": "hook syntax",
}


#: The matches Postgres gives for each query over _DOCS (to_tsvector('english', body) @@ the
#: query's tsquery). None of these phrases contains a stop word; a phrase that does is a
#: different query on each backend (see composer.rag.fts_query).
@pytest.mark.parametrize(("query", "matches"), [
    (kq(alt("ghost")), {"d1", "d4"}),
    (kq(alt("ghost"), alt("hook", "storage")), {"d1", "d4"}),
    (kq(alt("storage", none_of=("ghost",))), {"d2", "d3"}),
    (kq(alt("ghost variable"), alt("storage", none_of=("mapping",))), {"d1", "d3", "d4"}),
    (kq(alt("ghost", none_of=("hook",)), alt("storage")), {"d1", "d2", "d3", "d4"}),
    (kq(alt("storage", none_of=("mapping",)), alt("ghost")), {"d1", "d3", "d4"}),
    (kq(alt("mapping", "storage"), alt("hook")), {"d2", "d4", "d5"}),
    (kq(alt("variable declared", none_of=("slots",))), {"d1"}),
])
def test_matches_follow_postgres(query: KeywordQuery, matches: set[str]) -> None:
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE VIRTUAL TABLE t USING fts5(id UNINDEXED, body, tokenize='porter unicode61')")
    conn.executemany("INSERT INTO t (id, body) VALUES (?, ?)", _DOCS.items())
    match = to_fts5_query(query)
    assert match is not None
    found = {row[0] for row in conn.execute("SELECT id FROM t WHERE t MATCH ?", (match,))}
    assert found == matches


def test_a_phrase_keeps_its_stop_words() -> None:
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE VIRTUAL TABLE t USING fts5(id UNINDEXED, body, tokenize='porter unicode61')")
    conn.executemany(
        "INSERT INTO t (id, body) VALUES (?, ?)",
        [("with", "the old value"), ("without", "old value here")],
    )
    match = to_fts5_query(kq(alt("the old value")))
    assert match is not None
    found = {row[0] for row in conn.execute("SELECT id FROM t WHERE t MATCH ?", (match,))}
    assert found == {"with"}


def test_parse_rag_location() -> None:
    assert parse_rag_location("postgresql://u:p@h:5432/rag_db") == PostgresRag("postgresql://u:p@h:5432/rag_db")
    assert parse_rag_location("postgres://h/db") == PostgresRag("postgres://h/db")
    assert parse_rag_location("rag/cvl.sqlite") == SqliteRag(pathlib.Path("rag/cvl.sqlite"))


def test_the_rag_db_flag_parses_to_a_location() -> None:
    parser = argparse.ArgumentParser()
    add_protocol_args(parser, RAGDBOptions)
    assert parser.parse_args([]).rag_db == CVL_CORPUS
    assert parser.parse_args(["--rag-db", "kb.sqlite"]).rag_db == SqliteRag(pathlib.Path("kb.sqlite"))
    assert parser.parse_args(["--rag-db", "postgresql://h/db"]).rag_db == PostgresRag("postgresql://h/db")


@pytest.fixture
def model() -> "SentenceTransformer":
    return MockSentenceTransformer()  # type: ignore[return-value]


def _chunk(text: str) -> BlockChunk:
    return BlockChunk(headers=["Doc", text], part=0, code_refs=[], chunk=text)


async def _build(location: SqliteRag, model: "SentenceTransformer", *texts: str) -> None:
    async with rag_build_context(location, model) as db:
        for t in texts:
            await db.add_manual_section(_chunk(t))
            await db.add_chunks_batch([_chunk(t)])


async def _contents(db: ComposerRAGDB, name: str) -> list[str]:
    return [s.content for s in await db.find_manual_sections(["Doc", name])]


@pytest.mark.asyncio
async def test_a_missing_file_fails_on_open(tmp_path: pathlib.Path, model: "SentenceTransformer") -> None:
    with pytest.raises(CorpusFileError, match="does not exist") as e:
        async with rag_context(SqliteRag(tmp_path / "absent.sqlite"), model):
            pass
    # The message says how to get one back.
    assert "scripts/refresh_rag.sh" in str(e.value)
    # Opening for search must not leave an empty corpus behind for the next open to "succeed" on.
    assert not (tmp_path / "absent.sqlite").exists()


@pytest.mark.asyncio
async def test_the_legacy_entry_point_opens_a_corpus_file(
    tmp_path: pathlib.Path, model: "SentenceTransformer"
) -> None:
    # An external caller opens its corpus through PostgreSQLRAGDatabase.rag_context(model,
    # location), and the location it is given may be a corpus file.
    location = SqliteRag(tmp_path / "kb.sqlite")
    await _build(location, model, "alpha")
    async with PostgreSQLRAGDatabase.rag_context(model, str(location.path)) as db:
        assert await _contents(db, "alpha") == ["alpha"]


@pytest.mark.asyncio
async def test_the_legacy_entry_point_takes_a_parsed_rag_db_flag(
    tmp_path: pathlib.Path, model: "SentenceTransformer"
) -> None:
    # An external caller may register --rag-db through RAGDBOptions and hand the parsed value on.
    location = SqliteRag(tmp_path / "kb.sqlite")
    await _build(location, model, "alpha")
    parser = argparse.ArgumentParser()
    add_protocol_args(parser, RAGDBOptions)
    args = parser.parse_args(["--rag-db", str(location.path)])
    async with PostgreSQLRAGDatabase.rag_context(model, args.rag_db) as db:
        assert await _contents(db, "alpha") == ["alpha"]


@pytest.mark.asyncio
async def test_a_rebuild_replaces_the_corpus(tmp_path: pathlib.Path, model: "SentenceTransformer") -> None:
    location = SqliteRag(tmp_path / "kb.sqlite")
    await _build(location, model, "alpha")
    await _build(location, model, "beta")
    async with rag_context(location, model) as db:
        assert await _contents(db, "alpha") == []
        assert await _contents(db, "beta") == ["beta"]


@pytest.mark.asyncio
async def test_a_failed_build_leaves_the_old_corpus(tmp_path: pathlib.Path, model: "SentenceTransformer") -> None:
    location = SqliteRag(tmp_path / "kb.sqlite")
    await _build(location, model, "alpha")
    with pytest.raises(RuntimeError, match="boom"):
        async with rag_build_context(location, model) as db:
            await db.add_manual_section(_chunk("beta"))
            raise RuntimeError("boom")
    async with rag_context(location, model) as db:
        assert await _contents(db, "alpha") == ["alpha"]
    assert sorted(p.name for p in tmp_path.iterdir()) == ["kb.sqlite"]


@pytest.mark.asyncio
async def test_a_corpus_is_read_only_once_built(tmp_path: pathlib.Path, model: "SentenceTransformer") -> None:
    location = SqliteRag(tmp_path / "kb.sqlite")
    await _build(location, model, "alpha")
    async with rag_context(location, model) as db:
        with pytest.raises(sqlite3.OperationalError, match="readonly"):
            await db.add_manual_section(_chunk("beta"))


@pytest.mark.asyncio
async def test_a_corpus_from_another_embedding_model_is_refused(
    tmp_path: pathlib.Path, model: "SentenceTransformer"
) -> None:
    path = tmp_path / "kb.sqlite"
    await _build(SqliteRag(path), model, "alpha")
    with sqlite3.connect(path) as conn:
        conn.execute("UPDATE meta SET value = 'some/other-model' WHERE key = 'embedding_model'")
    with pytest.raises(CorpusFileError, match="rebuild the corpus"):
        async with rag_context(SqliteRag(path), model):
            pass


@pytest.mark.asyncio
async def test_a_corpus_of_another_schema_version_is_refused(
    tmp_path: pathlib.Path, model: "SentenceTransformer"
) -> None:
    path = tmp_path / "kb.sqlite"
    await _build(SqliteRag(path), model, "alpha")
    with sqlite3.connect(path) as conn:
        conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION + 1}")
    with pytest.raises(CorpusFileError, match="rebuild the corpus"):
        async with rag_context(SqliteRag(path), model):
            pass


@pytest.mark.asyncio
async def test_a_file_that_is_not_a_corpus_is_refused(
    tmp_path: pathlib.Path, model: "SentenceTransformer"
) -> None:
    path = tmp_path / "kb.sqlite"
    path.write_text("not a database")
    with pytest.raises(CorpusFileError, match="not a RAG corpus file"):
        async with rag_context(SqliteRag(path), model):
            pass


@pytest.mark.asyncio
@pytest.mark.parametrize("corpus", [CVL_CORPUS, EXTENDED_CORPUS, FOUNDRY_CORPUS])
async def test_the_built_in_corpora_ship_in_the_package(
    corpus: SqliteRag, model: "SentenceTransformer"
) -> None:
    """Each committed corpus opens (so it was built for this schema and embedding model), has
    documents, and answers a keyword query. Foundry ships with no manual sections, so that query
    matches nothing there; the others match their invariants section."""
    assert corpus.path.is_relative_to(pathlib.Path(composer.rag.__file__).parent)
    async with rag_context(corpus, model) as db:
        assert await db.find_refs("anything", similarity_cutoff=-1.0, top_k=1)
        hits = await db.search_manual_keywords(kq(alt("invariant")))
        if corpus == FOUNDRY_CORPUS:
            assert hits == []
        else:
            assert any(h.headers[-1] == "Invariants" for h in hits)


@pytest.mark.asyncio
@pytest.mark.parametrize("corpus", [CVLR_CORPUS, CVLR_API_CORPUS])
async def test_the_cvlr_corpora_ship_in_the_package(
    corpus: SqliteRag, model: "SentenceTransformer"
) -> None:
    """Each committed CVLR corpus opens (built for this schema and embedding model), has
    documents, and a keyword hit reads back as a section."""
    assert corpus.path.is_relative_to(pathlib.Path(composer.rag.__file__).parent)
    async with rag_context(corpus, model) as db:
        assert await db.find_refs("anything", similarity_cutoff=-1.0, top_k=1)
        [hit, *_] = await db.search_manual_keywords(kq(alt("nondet")))
        assert await db.find_manual_sections(hit.headers)
