"""A RAG corpus in a single SQLite file.

Corpora are small (hundreds to a few thousand chunks), read-only once built, and derived entirely
from the docs, so one file per corpus, shipped in the package, replaces a database server:

- semantic search is an exact, brute-force cosine scan over every embedding, held in memory as one
  matrix — at this size it costs well under a millisecond and needs no approximate index. The
  embedding is of the chunk with code samples written as ``<code-ref-N>`` tags; the stored chunk
  has the samples inlined;
- keyword search is an FTS5 index over that same tagged text, so a query does not match inside a
  code sample;
- section retrieval is a plain lookup by header path and returns the stored text, code included.

Each of these takes well under a millisecond, so queries run on the calling thread, each on a
connection of its own; only embedding a query (in :class:`ComposerRAGDB`) is moved off the event
loop.

A corpus is written by :meth:`SqliteRAGDatabase.build` into a scratch file that replaces the target
only once the whole build succeeds, so a reader never sees a half-built or emptied corpus.
"""

import os
import pathlib
import sqlite3
from collections.abc import AsyncIterator, Callable, Sequence
from contextlib import AbstractContextManager, asynccontextmanager, closing, nullcontext
from dataclasses import dataclass
from typing import TYPE_CHECKING, cast, override

import numpy as np
from numpy import ndarray

from composer.rag.base import ComposerRAGDB
from composer.rag.fts_query import to_fts5_query
from composer.rag.header_paths import (
    HEADER_COLUMNS, ColumnTest, clean_paths, leading_headers, path_alternatives, reaches_into,
)
from composer.rag.models import EMBEDDING_MODEL
from composer.rag.text import expand_code_refs
from composer.rag.types import (
    BlockChunk, HeaderColumns, KeywordQuery, ManualRef, ManualSection, ManualSectionHit,
    header_columns, join_parts,
)

if TYPE_CHECKING:
    from sentence_transformers import SentenceTransformer

#: The file's ``PRAGMA user_version``. Bumped whenever the tables below change shape; a reader
#: refuses a file of any other version.
SCHEMA_VERSION = 2

_HEADER_LIST = ", ".join(HEADER_COLUMNS)
_HEADER_DECLS = ", ".join(f"{c} TEXT" for c in HEADER_COLUMNS)


def _placeholders(n: int) -> str:
    return ", ".join("?" * n)


_SCHEMA = f"""
CREATE TABLE meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE documents (
    id INTEGER PRIMARY KEY,
    content TEXT NOT NULL,
    embedding BLOB NOT NULL,
    {_HEADER_DECLS}
);

CREATE TABLE manual_sections (
    id INTEGER PRIMARY KEY,
    -- The section with its code samples inlined: what retrieval returns.
    content TEXT NOT NULL,
    -- The same section with each sample written as a <code-ref-N> tag: what the FTS index covers.
    fts_text TEXT NOT NULL,
    {_HEADER_DECLS},
    part INTEGER NOT NULL,
    UNIQUE ({_HEADER_LIST}, part)
);

CREATE VIRTUAL TABLE manual_sections_fts USING fts5(
    fts_text,
    content='manual_sections',
    content_rowid='id',
    tokenize='porter unicode61 remove_diacritics 2'
);

PRAGMA user_version = {SCHEMA_VERSION};
"""


class CorpusFileError(Exception):
    """The corpus file is missing, or was built for a different schema or embedding model."""


def _sql_condition(alternatives: list[list[ColumnTest]]) -> tuple[str, list[str]]:
    """``alternatives`` as an SQL condition over ``?`` parameters, and those parameters."""
    if not alternatives:
        return "FALSE", []
    params = [h for tests in alternatives for _, h in tests if h is not None]
    condition = " OR ".join(
        "(" + " AND ".join(f"{c} IS NULL" if h is None else f"{c} = ?" for c, h in tests) + ")"
        for tests in alternatives
    )
    return f"({condition})", params


@dataclass(frozen=True)
class _VectorIndex:
    #: One unit-norm row per document.
    matrix: ndarray
    contents: list[str]
    headers: list[HeaderColumns]


def _open_checked(path: pathlib.Path) -> sqlite3.Connection:
    """A read-only connection to the corpus file at ``path``, once it is checked to be a corpus
    this code can read; :class:`CorpusFileError` if it is not."""
    if not path.is_file():
        raise CorpusFileError(
            f"RAG corpus file {path} does not exist. The built-in corpora ship in the package "
            "(composer/rag/corpora); scripts/refresh_rag.sh rebuilds them from the docs, except "
            "the CVLR corpora (cvlr.sqlite, cvlr_api.sqlite), which scripts/populate_cvlr_rag.sh "
            "builds."
        )
    conn = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)
    try:
        (schema_version,) = conn.execute("PRAGMA user_version").fetchone()
        model = (
            conn.execute("SELECT value FROM meta WHERE key = 'embedding_model'").fetchone()
            if schema_version == SCHEMA_VERSION else None
        )
    except sqlite3.DatabaseError as e:
        conn.close()
        raise CorpusFileError(f"{path} is not a RAG corpus file: {e}") from e
    built_for = {"schema version": schema_version, "embedding model": model and model[0]}
    expected = {"schema version": SCHEMA_VERSION, "embedding model": EMBEDDING_MODEL}
    if built_for != expected:
        conn.close()
        raise CorpusFileError(
            f"{path} was built for {built_for}, but this code expects {expected}; rebuild the corpus"
        )
    return conn


class SqliteRAGDatabase(ComposerRAGDB):
    """A corpus file. Open one for reading with :meth:`reader`, or build one with
    :meth:`build`."""

    def __init__(
        self,
        connection: Callable[[], AbstractContextManager[sqlite3.Connection]],
        model: "SentenceTransformer",
    ):
        super().__init__(model)
        self._connection = connection
        self._index: _VectorIndex | None = None

    @staticmethod
    def reader(path: pathlib.Path, model: "SentenceTransformer") -> "SqliteRAGDatabase":
        """A read-only view of the corpus at ``path``. Each call opens its own connection, and
        raises :class:`CorpusFileError` if the file is unusable."""
        return SqliteRAGDatabase(lambda: closing(_open_checked(path)), model)

    @staticmethod
    @asynccontextmanager
    async def build(
        path: pathlib.Path, model: "SentenceTransformer"
    ) -> AsyncIterator["SqliteRAGDatabase"]:
        """Build a fresh corpus at ``path``. It is written to a scratch file beside ``path`` and
        moved over it only when the block exits normally; on an exception ``path`` is untouched."""
        path.parent.mkdir(parents=True, exist_ok=True)
        scratch = path.with_name(path.name + ".partial")
        scratch.unlink(missing_ok=True)
        try:
            with closing(sqlite3.connect(scratch)) as conn:
                # The scratch file is discarded on any failure, so durability during the build buys
                # nothing.
                conn.execute("PRAGMA journal_mode=OFF")
                conn.execute("PRAGMA synchronous=OFF")
                conn.executescript(_SCHEMA)
                yield SqliteRAGDatabase(lambda: nullcontext(conn), model)
                conn.execute(
                    "INSERT INTO meta (key, value) VALUES ('embedding_model', ?)", (EMBEDDING_MODEL,)
                )
                conn.commit()
            os.replace(scratch, path)
        except BaseException:
            scratch.unlink(missing_ok=True)
            raise

    @override
    async def open(self) -> None:
        """A reader checks the file each time it connects (see :func:`_open_checked`), so
        connecting once is the check; a build has nothing to check."""
        with self._connection():
            pass

    @override
    async def aclose(self) -> None:
        self._index = None

    @override
    async def add_chunks_batch(self, chunks: list[BlockChunk]) -> None:
        if not chunks:
            return
        embeddings = await self.embed_docs(chunks)
        rows = [
            (
                expand_code_refs(chunk.chunk, chunk.code_refs),
                np.asarray(embedding, dtype=np.float32).tobytes(),
                *header_columns(chunk.headers),
            )
            for chunk, embedding in zip(chunks, embeddings)
        ]
        with self._connection() as conn:
            conn.executemany(
                f"INSERT INTO documents (content, embedding, {_HEADER_LIST}) "
                f"VALUES ({_placeholders(2 + len(HEADER_COLUMNS))})",
                rows,
            )
        self._index = None

    @override
    async def add_manual_section(self, ch: BlockChunk) -> None:
        with self._connection() as conn:
            cur = conn.execute(
                f"INSERT INTO manual_sections (content, fts_text, {_HEADER_LIST}, part) "
                f"VALUES ({_placeholders(3 + len(HEADER_COLUMNS))})",
                (
                    expand_code_refs(ch.chunk, ch.code_refs),
                    ch.chunk,
                    *header_columns(ch.headers),
                    ch.part,
                ),
            )
            section_id = cur.lastrowid
            conn.execute(
                "INSERT INTO manual_sections_fts (rowid, fts_text) VALUES (?, ?)",
                (section_id, ch.chunk),
            )

    def _load_index(self) -> _VectorIndex | None:
        """The documents' embeddings, loaded once; ``None`` while the corpus has no documents."""
        if self._index is None:
            with self._connection() as conn:
                rows = conn.execute(
                    f"SELECT content, embedding, {_HEADER_LIST} FROM documents ORDER BY id"
                ).fetchall()
            if not rows:
                return None
            matrix = np.stack([np.frombuffer(r[1], dtype=np.float32) for r in rows])
            norms = np.linalg.norm(matrix, axis=1, keepdims=True)
            self._index = _VectorIndex(
                matrix=matrix / np.where(norms == 0, 1, norms),
                contents=[r[0] for r in rows],
                headers=[cast(HeaderColumns, tuple(r[2:])) for r in rows],
            )
        return self._index

    @override
    async def find_refs(self, query: str, similarity_cutoff: float = 0.5,
                        top_k: int = 10,
                        manual_section: Sequence[Sequence[str]] | None = None) -> list[ManualRef]:
        query_vec = np.asarray(await self.embed_query(query), dtype=np.float32)
        norm = np.linalg.norm(query_vec)
        if norm != 0:
            query_vec = query_vec / norm
        index = self._load_index()
        if index is None:
            return []

        similarities = index.matrix @ query_vec
        candidates = np.arange(len(index.contents))
        paths = clean_paths(manual_section or [])
        if paths:
            candidates = np.array([
                i for i in candidates
                if any(reaches_into(p, leading_headers(index.headers[i])) for p in paths)
            ], dtype=np.int64)
        ranked = candidates[np.argsort(-similarities[candidates], kind="stable")][:top_k]

        refs: list[ManualRef] = []
        for i in ranked:
            similarity = float(similarities[i])
            if similarity < similarity_cutoff:
                break
            refs.append(ManualRef(
                headers=leading_headers(index.headers[i]),
                content=index.contents[i],
                similarity=similarity,
            ))
        return refs

    @override
    async def search_manual_keywords(self, query: KeywordQuery, *, min_depth: int = 0,
                                     limit: int = 10) -> list[ManualSectionHit]:
        if min_depth < 0 or min_depth > len(HEADER_COLUMNS):
            raise ValueError(f"min_depth must be between 0 and {len(HEADER_COLUMNS)}")
        match = to_fts5_query(query)
        if match is None:
            return []
        depth_clause = (
            f"AND s.{HEADER_COLUMNS[min_depth - 1]} IS NOT NULL" if min_depth > 0 else ""
        )
        section_headers = ", ".join(f"s.{c}" for c in HEADER_COLUMNS)
        with self._connection() as conn:
            rows = conn.execute(
                f"""
                SELECT bm25(manual_sections_fts) AS score, {section_headers}
                FROM manual_sections_fts
                JOIN manual_sections AS s ON s.id = manual_sections_fts.rowid
                WHERE manual_sections_fts MATCH ?
                {depth_clause}
                ORDER BY score
                LIMIT ?
                """,
                (match, limit),
            ).fetchall()
        # bm25() is lower-is-better; relevance is higher-is-better.
        return [
            ManualSectionHit(headers=[h for h in row[1:] if h is not None], relevance=-row[0])
            for row in rows
        ]

    @override
    async def manual_headers(self, prefix: Sequence[str]) -> list[list[str]]:
        if len(prefix) > len(HEADER_COLUMNS):
            raise ValueError(f"a header path has at most {len(HEADER_COLUMNS)} levels")
        condition = " AND ".join(f"{c} = ?" for c in HEADER_COLUMNS[:len(prefix)]) or "TRUE"
        with self._connection() as conn:
            rows = conn.execute(
                f"SELECT DISTINCT {_HEADER_LIST} FROM manual_sections WHERE {condition}",
                tuple(prefix),
            ).fetchall()
        return [leading_headers(row) for row in rows]

    @override
    async def _sections_with_suffix(self, path: Sequence[str]) -> list[ManualSection]:
        condition, params = _sql_condition(path_alternatives(path, is_suffix=True))
        with self._connection() as conn:
            rows = conn.execute(
                f"SELECT content, {_HEADER_LIST} FROM manual_sections WHERE {condition} "
                f"ORDER BY {_HEADER_LIST}, part",
                params,
            ).fetchall()
        return join_parts(
            (leading_headers(headers), content) for content, *headers in rows
        )
