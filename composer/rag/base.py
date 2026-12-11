import asyncio
from abc import ABC, abstractmethod
from collections.abc import Sequence
from typing import TYPE_CHECKING, cast

from numpy import ndarray

from composer.rag.header_paths import clean_path
from composer.rag.models import ENCODE_LOCK
from composer.rag.types import (
    BlockChunk, KeywordQuery, ManualRef, ManualSection, ManualSectionHit,
)

if TYPE_CHECKING:
    from sentence_transformers import SentenceTransformer


class ComposerRAGDB(ABC):
    """A RAG corpus: embedded chunks for semantic search, plus whole manual sections for keyword
    search and exact retrieval by header path."""

    def __init__(self, model: "SentenceTransformer"):
        self.tr = model

    @abstractmethod
    async def add_chunks_batch(self, chunks: list[BlockChunk]) -> None:
        """Add chunks to the database in batches."""
        ...

    @abstractmethod
    async def add_manual_section(self, ch: BlockChunk) -> None:
        """Add a manual section for keyword search and exact retrieval."""
        ...

    @abstractmethod
    async def find_refs(self, query: str, similarity_cutoff: float = 0.5, top_k: int = 10,
                        manual_section: Sequence[Sequence[str]] | None = None) -> list[ManualRef]:
        """Search for similar documents using semantic similarity. With ``manual_section``, only
        documents that one of those header paths reaches into (see
        :mod:`composer.rag.header_paths`)."""
        ...

    @abstractmethod
    async def search_manual_keywords(self, query: KeywordQuery, *, min_depth: int = 0,
                                     limit: int = 10) -> list[ManualSectionHit]:
        """Search sections by keywords using full-text search, best match first."""
        ...

    async def find_manual_sections(self, path: Sequence[str]) -> list[ManualSection]:
        """The sections a get-section tool returns for ``path``. If ``path`` is exactly some
        section's full header path, that one section. Otherwise every section whose full path has
        ``path`` as a suffix: one section, several to choose between, or none.

        For example, with the sections ``A > B`` and ``X > A > B``, the path ``["A", "B"]`` returns
        just ``A > B``, and ``["B"]`` returns both."""
        cleaned = clean_path(path)
        if not cleaned:
            return []
        sections = await self._sections_with_suffix(cleaned)
        return [s for s in sections if s.headers == cleaned] or sections

    @abstractmethod
    async def manual_headers(self, prefix: Sequence[str]) -> list[list[str]]:
        """The full header path of every section at or below ``prefix``, each once, in no order.
        ``prefix`` is matched from the first level, unlike a path given to
        :meth:`find_manual_sections`.

        The exact counterpart of :meth:`search_manual_keywords`, for a caller that knows the
        header it wants rather than words in the section's text."""
        ...

    @abstractmethod
    async def _sections_with_suffix(self, path: Sequence[str]) -> list[ManualSection]:
        """Every section whose full header path ends with the headings of the non-empty ``path``
        (``path`` is a suffix of it, possibly all of it), each with its full path and its whole
        text."""
        ...

    @abstractmethod
    async def open(self) -> None:
        """Connect, and fail now if the corpus is unreachable or unusable. Every other method
        connects on first use, so calling this first is optional."""
        ...

    @abstractmethod
    async def aclose(self) -> None:
        ...

    # Encodes race when concurrent (see ENCODE_LOCK in composer.rag.models — the lock
    # is shared with the sync DefaultEmbedder so neither path can race the other).
    def _encode_query_locked(self, query: str) -> ndarray:
        with ENCODE_LOCK:
            return cast(ndarray, self.tr.encode_query(query, show_progress_bar=False))

    def _encode_docs_locked(self, docs: list[str]) -> list[ndarray]:
        with ENCODE_LOCK:
            return cast(list[ndarray], self.tr.encode_document(docs, show_progress_bar=False))

    async def embed_query(
        self, query: str
    ) -> ndarray:
        return await asyncio.to_thread(
            self._encode_query_locked, f"search_query: {query}"
        )

    async def embed_docs(
        self, doc: list[BlockChunk]
    ) -> list[ndarray]:
        """An embedding of each chunk with its code samples written as ``<code-ref-N>`` tags.
        The text the database stores has the samples inlined."""
        return await asyncio.to_thread(
                self._encode_docs_locked, [f"search_document: {d.chunk}" for d in doc]
            )
