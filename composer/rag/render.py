"""Model-facing rendering of RAG search results.

Every corpus's search tools (CVL, CVLR, Foundry) sit on the same result types and present them
the same way, so that one description of the output format fits all of them. A section path
is always joined with `>`, which is how the search tools teach the model to name a section back to
the get-section tools.
"""

from composer.rag.types import ManualRef, ManualSection, ManualSectionHit

_NO_RESULTS = "No results found."


def header_path(headers: list[str]) -> str:
    return " > ".join(h for h in headers if h)


def render_section_hits(hits: list[ManualSectionHit]) -> str:
    if not hits:
        return _NO_RESULTS
    return "\n".join(
        f"{header_path(h.headers)} [relevance: {h.relevance:.4f}]" for h in hits
    )


def render_refs(refs: list[ManualRef]) -> str:
    if not refs:
        return _NO_RESULTS
    return "\n".join(
        f"----\nSection: {header_path(r.headers)}\n\n{r.content}\n\n"
        f"Similarity: {r.similarity:.4f}"
        for r in refs
    )


def section_path_description(example: list[str]) -> str:
    """The description of a get-section tool's path argument, with ``example`` (a path in that
    tool's corpus) as the example. It states the rule :meth:`ComposerRAGDB.find_manual_sections`
    implements and what :func:`render_section_lookup` returns."""
    return (
        "The heading path of the section to read, as a list of headings. The search tools print a "
        f"section's full path with `>` separators; pass {example!r} for a section printed as "
        f"'... > {header_path(example)}'. The path must be a suffix of the full path of the "
        "section you want: you may leave out leading headings, but not any after them. If the "
        "path is exactly some section's full path, the tool returns that section. Otherwise, if "
        "one section's full path ends with it, the tool returns that section; if several do, it "
        "lists their full paths so you can pass more of one; if none does, it says so."
    )


def render_section_lookup(path: list[str], sections: list[ManualSection]) -> str:
    """What a get-section tool returns for ``path``: the section, or why there is none."""
    match sections:
        case []:
            return f"No section found for {header_path(path)!r}"
        case [section]:
            return section.content
        case _:
            return (
                f"Several sections end with {header_path(path)!r}; pass more of the path to pick "
                "one:\n" + "\n".join(header_path(s.headers) for s in sections)
            )
