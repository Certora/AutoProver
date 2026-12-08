"""Matching a section's header path against a partial path given by the model.

A stored path starts with levels the model rarely knows (the corpus label and the document title,
as in ``cvl > The Certora Verification Language > Types``), so a path given to a search or lookup
may start at any level: ``["Types", "Syntax"]`` names the headings ``Types`` then ``Syntax``,
wherever they sit. A path *reaches into* a section when it appears as consecutive headings of the
section's full path, and is a *suffix* of the section's path when those are its last headings
(the whole path is a suffix of itself).
"""

from collections.abc import Sequence

#: The columns both backends store a header path in, h1 first; depth beyond a path is NULL.
HEADER_COLUMNS = ("h1", "h2", "h3", "h4", "h5", "h6")


def clean_path(path: Sequence[str]) -> list[str]:
    """``path`` without empty headings, which a stored path never holds."""
    return [h for h in path if h]


def clean_paths(paths: Sequence[Sequence[str]]) -> list[list[str]]:
    """Each of ``paths`` cleaned, leaving out those left empty."""
    return [c for p in paths if (c := clean_path(p))]


def leading_headers(columns: Sequence[str | None]) -> list[str]:
    """The path stored in the header columns ``columns``."""
    out: list[str] = []
    for h in columns:
        if h is None:
            break
        out.append(h)
    return out


def reaches_into(path: Sequence[str], headers: Sequence[str]) -> bool:
    """Whether ``path`` appears as consecutive headings of ``headers``."""
    n = len(path)
    return any(list(headers[i:i + n]) == list(path) for i in range(len(headers) - n + 1))


#: One column's condition: it holds the heading, or with None, it is empty.
type ColumnTest = tuple[str, str | None]


def path_alternatives(path: Sequence[str], *, is_suffix: bool) -> list[list[ColumnTest]]:
    """Where ``path`` reaches into a row's path (``is_suffix=False``) or is a suffix of it
    (``is_suffix=True``), as alternatives over the header columns: a row matches when every test of
    one alternative holds. No alternative means no row matches. ``path`` must not be empty."""
    assert path
    alternatives: list[list[ColumnTest]] = []
    for start in range(len(HEADER_COLUMNS) - len(path) + 1):
        end = start + len(path)
        tests: list[ColumnTest] = list(zip(HEADER_COLUMNS[start:end], path))
        if is_suffix and end < len(HEADER_COLUMNS):
            tests.append((HEADER_COLUMNS[end], None))
        alternatives.append(tests)
    return alternatives
