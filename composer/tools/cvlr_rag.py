from typing import Iterable

from langchain_core.tools import BaseTool
from pydantic import Field

from composer.rag.db import ComposerRAGDB
from composer.rag.types import KeywordQuery
from composer.rag.render import render_section_lookup, render_refs, render_section_hits
from graphcore.tools.schemas import WithAsyncDependencies


class CvlrKeywordSearch(WithAsyncDependencies[str, ComposerRAGDB]):
    """
    Search the CVLR knowledge base by keyword (full text search). Use this when you know the
    identifier you are looking for — a macro (`cvlr_assert`, `cvlr_assume`, `clog`), a derive
    (`Nondet`, `CvlrLog`), a conf option (`solana_inlining`), or a cargo feature.

    Returns matching section titles in relevance order; read one with `cvlr_get_section`.
    """

    query: KeywordQuery = Field(description=(
        "The keywords to search for. For example, sections with the phrase 'module redirect', or "
        "with 'cfg_attr' but not 'soroban': "
        '{"any_of": [{"all_of": ["module redirect"]}, {"all_of": ["cfg_attr"], "none_of": ["soroban"]}]}'
    ))
    limit: int = Field(default=10, description="Maximum number of results to return.")

    async def run(self) -> str:
        with self.tool_deps() as db:
            return render_section_hits(
                await db.search_manual_keywords(self.query, limit=self.limit)
            )


class CvlrVectorSearch(WithAsyncDependencies[str, ComposerRAGDB]):
    """
    Search the CVLR knowledge base with a natural-language question. Covers the CVLR API (what a
    macro does, what a helper's signature is) and the methodology around it (how to mock an SDK
    boundary, how to make a counterexample readable, when a rule should be parametric).

    Returns the section title, the relevant text, and a relevance score.
    """

    query: str = Field(description=(
        "A single natural-language question. For example, 'how do I give an account field a "
        "nondeterministic value?' or 'how do I stub a cross-program invocation?'"
    ))
    similarity_cutoff: float = Field(
        default=0.5, description="Minimum cosine similarity threshold for results."
    )
    max_results: int = Field(default=10, description="Maximum number of results to return.")

    async def run(self) -> str:
        with self.tool_deps() as db:
            return render_refs(
                await db.find_refs(
                    self.query,
                    similarity_cutoff=self.similarity_cutoff,
                    top_k=self.max_results,
                )
            )


class CvlrSectionGet(WithAsyncDependencies[str, ComposerRAGDB]):
    """
    Retrieve a whole section of the CVLR knowledge base by its heading path.
    """

    section_names: list[str] = Field(description=(
        "The heading path identifying the section to read. The search tools print paths with "
        "`>` separators, so 'Mocking & Munging > Module redirect' is passed as "
        "['Mocking & Munging', 'Module redirect']. A path that is some section's whole path "
        "returns that section's text. Otherwise the tool returns the text of the one section "
        "the path ends at, lists the full paths when several sections end that way, or says "
        "that none does. Leading headings may be left out."
    ))

    async def run(self) -> str:
        with self.tool_deps() as db:
            return render_section_lookup(
                self.section_names, await db.find_manual_sections(self.section_names)
            )


def get_tools(db: ComposerRAGDB) -> Iterable[BaseTool]:
    return [
        CvlrSectionGet.bind(db).as_tool("cvlr_get_section"),
        CvlrVectorSearch.bind(db).as_tool("cvlr_manual_search"),
        CvlrKeywordSearch.bind(db).as_tool("cvlr_keyword_search"),
    ]
