from typing import Iterable
from langchain_core.tools import BaseTool
from pydantic import Field

from composer.rag.db import ComposerRAGDB
from composer.rag.types import KeywordQuery
from composer.rag.render import render_section_lookup, render_refs, render_section_hits

from graphcore.tools.schemas import WithAsyncDependencies

class FoundryKeywordSearch(WithAsyncDependencies[str, ComposerRAGDB]):
    """
    Search for foundry cheatcodes using full text search.

    Returns the section titles that match in order of relevance. Use `get_foundry_cheatcode` to access
    the cheatcode documentation.
    """
    query: KeywordQuery = Field(description=(
        "The keywords to search for. For example, sections with the phrase 'mock calls', or "
        "with 'prank' but not 'logs': "
        '{"any_of": [{"all_of": ["mock calls"]}, {"all_of": ["prank"], "none_of": ["logs"]}]}'
    ))
    limit: int = Field(default=10, description="Maximum number of results to return.")

    async def run(self) -> str:
        with self.tool_deps() as db:
            return render_section_hits(
                await db.search_manual_keywords(self.query, limit=self.limit)
            )

class FoundryVectorSearch(WithAsyncDependencies[str, ComposerRAGDB]):
    """
    Search the foundry cheatcode manual for sections which match a natural language
    question. Returns the manual section title, the relevant text, and its relevance score.
    """
    query: str = Field(description=(
        "A single, natural language question to use to search for foundry cheatcodes. For example, "
        "'how do I mock an external call?' or 'what is the API of prank?'"
    ))
    similarity_cutoff: float = Field(
        default=0.5, description="Minimum cosine similarity for a result. Omitting it uses 0.5."
    )
    max_results: int = Field(default=10, description="Maximum number of search results to return (default: 10)")

    async def run(self) -> str:
        with self.tool_deps() as db:
            return render_refs(
                await db.find_refs(
                    self.query, similarity_cutoff=self.similarity_cutoff, top_k=self.max_results
                )
            )

class FoundrySectionGet(WithAsyncDependencies[str, ComposerRAGDB]):
    """
    Retrieve the contents of a section of the foundry cheatcodes manual by name.
    """
    section_names: list[str] = Field(description=(
        "The heading path of the cheatcode section to read. The search tools print paths with "
        "`>` separators, so 'Cheatcodes > prank > Examples' is passed as "
        "['Cheatcodes', 'prank', 'Examples']. A path that is some section's whole path returns "
        "that section's text. Otherwise the tool returns the text of the one section the path "
        "ends at, lists the full paths when several sections end that way, or says that none "
        "does. Leading headings may be left out."
    ))

    async def run(self) -> str:
        with self.tool_deps() as db:
            return render_section_lookup(
                self.section_names, await db.find_manual_sections(self.section_names)
            )


def get_tools(
    db: ComposerRAGDB
) -> Iterable[BaseTool]:
    return [
        FoundrySectionGet.bind(db).as_tool("foundry_cheatcodes_get_section"),
        FoundryVectorSearch.bind(db).as_tool("foundry_cheatcodes_manual_search"),
        FoundryKeywordSearch.bind(db).as_tool("foundry_cheatcodes_keyword_search"),
    ]
