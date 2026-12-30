"""The manual's search tools bind."""

from composer.tools.cvlr_rag import get_tools


def test_get_tools_binds_the_three_search_tools():
    # bind() does not open the database or load an embedding model.
    names = {t.name for t in get_tools(object())}  # type: ignore[arg-type]
    assert names == {"cvlr_get_section", "cvlr_manual_search", "cvlr_keyword_search"}
