"""Search over ``cvlr_api_kb`` — the CVLR API, generated from the crates.

The tool names are the point. A retrieval hit carries no provenance — :meth:`find_refs` returns
headers, content and a similarity score, and nothing about where the row came from — so the only
thing telling an agent whether an answer is the crates' own account of themselves or a paragraph
of hand-written prose is **which tool returned it** (``docs/cvlr-api-docs-plan.md`` §4.1). Hence
``cvlr_api_*`` rather than more ``cvlr_*`` tools over a shared corpus.

Three tools for three questions, and the middle one is not the shape
:mod:`composer.tools.cvlr_rag` uses:

* *"what helper does X?"* — natural language over the item docs.
* *"what is the exact signature of X, and which crate defines it?"* — one call, not
  keyword-search-then-fetch. That two-step is right when you are exploring a manual and wrong when
  you already have an identifier, which by the live run's tool census is the dominant case.
* *"does X exist?"* — the closed-world read. A vector search always returns its nearest rows, so
  "nothing came back" cannot distinguish absence from an oddly phrased query. The producer emits
  one section per crate listing its whole public surface, and this is the tool that fetches it.
"""

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass

from langchain_core.tools import BaseTool
from pydantic import Field

from composer.rag.db import ComposerRAGDB
from composer.rag.types import KeywordAlternative, KeywordQuery, ManualSection
from graphcore.tools.schemas import WithAsyncDependencies

#: The heading a crate's complete-surface section is filed under, below its version level. The
#: producer writes it and :class:`CvlrApiSurface` reads it, so the string lives in one place.
SURFACE_HEADING = "Complete public surface"

#: Words every complete-surface section's text opens with. The keyword search reads a section's
#: text and not its headers, so this, not :data:`SURFACE_HEADING`, is what finds a surface.
SURFACE_PHRASE = "exports, in full"

#: Item kinds worth an entry. Everything else rustdoc emits is structure rather than surface —
#: ``impl`` and ``use`` are walked for what they tell us about other items, and ``variant``,
#: ``struct_field`` and the ``assoc_*`` kinds are parts of an item already emitted. A ``module``
#: gets an entry when a caller can write its path: its doc is where a crate states what holds
#: across its items — a hazard, a setting the items need — and the items' own docs point there.
DOCUMENTED_KINDS = frozenset(
    {
        "module",
        "function",
        "macro",
        "proc_macro",
        "proc_attribute",
        "proc_derive",
        "struct",
        "enum",
        "union",
        "trait",
        "trait_alias",
        "type_alias",
        "constant",
        "static",
    }
)


def kind_leaf(name: str, kind: str) -> str:
    """An entry's header leaf when its name is shared by entries of other kinds:
    ``cvlr_log (macro)`` beside ``cvlr_log (function)``."""
    return f"{name} ({kind.replace('_', ' ')})"

#: The root of every header path in this corpus. Present in the path so a row read out of context
#: still says which corpus it came from.
API_ROOT = "CVLR API"

_AUTHORITY = (
    "This corpus is generated from the CVLR crates at the releases this build pins, so it is "
    "authoritative on what exists and what its signature is. Where it disagrees with the CVLR "
    "manual, with a past project, or with recall, it is right and they are stale. Its code "
    "examples are labelled: one 'compiled against the pinned crates' was type-checked against "
    "those releases; one 'not compiled' is a sketch."
)


#: How many rows to ask the database for, per row a tool returns. Rows of another chain or another
#: platform generation are dropped after the query (:meth:`ApiCorpus.admits`), and a run on one of
#: two chains with three generations each refuses close to half the table; a query that lands on a
#: name both chains export, such as a nondet constructor, sees that half concentrated at the top.
_OVERFETCH = 5


def _header_string(s: list[str]) -> str:
    return " > ".join(i for i in s if i)


@dataclass(frozen=True)
class ApiCorpus:
    """The corpus as one run sees it: the releases that run builds.

    The corpus holds every chain's and every platform generation's crates (``cvlr-solana`` 0.5.x
    and 0.6.x side by side, ``cvlr-soroban`` beside them), and each row's header path is
    ``[API_ROOT, crate, release, ...]``. A row for a crate the run pins on another release line is
    another generation's; a row for a crate the run does not build at all is another chain's or
    another generation's; and a tool that showed either would describe, with full authority, an
    API the run's build does not have (:meth:`admits`).
    """

    db: ComposerRAGDB
    #: Crate name → the release this run builds
    #: (:attr:`composer.spec.cvlr.reference.CrateRelease.documented_version`). A crate neither
    #: pinned nor excluded, such as one of the core's sub-crates, is admitted at any version: the
    #: generations share it.
    pinned: Mapping[str, str]
    #: Crates the run does not build but some generation pins, so the corpus holds them: the other
    #: chain's crates, and this chain's that the run's generation leaves out. Refused outright.
    #: :func:`composer.spec.cvlr_research.excluded_crates` computes it from the pin.
    excluded: frozenset[str] = frozenset()

    def admits(self, headers: Sequence[str]) -> bool:
        """A pinned crate's row is admitted from an earlier release of the pin's semver line, not
        only from the pin itself; an excluded crate's row never.

        A compatible release only adds to its line's API, so an earlier one describes a subset of
        what the build has, and the corpus need not be re-seeded for a patch release. A later
        release may describe items the build lacks, and is refused like another line.

        A release read from a commit is labelled with its commit
        (:attr:`composer.spec.cvlr.reference.CrateRelease.documented_version`), which is not
        ``major.minor.patch`` and so matches only itself: the Soroban 22 and 25 lines each pin
        ``cvlr-soroban`` 0.4.0 from a branch of their own, and neither's rows describe the
        other's build."""
        if len(headers) < 3:
            return True
        crate, version = headers[1], headers[2]
        if crate in self.excluded:
            return False
        pin = self.pinned.get(crate)
        if pin is None or version == pin:
            return True
        row, pinned = _semver(version), _semver(pin)
        if row is None or pinned is None:
            return False
        return _release_line(row) == _release_line(pinned) and row <= pinned


def _semver(version: str) -> tuple[int, int, int] | None:
    """``major.minor.patch``, or ``None`` for anything else (a pre-release, build metadata)."""
    parts = version.split(".")
    if len(parts) != 3 or not all(p.isdigit() for p in parts):
        return None
    major, minor, patch = (int(p) for p in parts)
    return major, minor, patch


def _release_line(version: tuple[int, int, int]) -> tuple[int, ...]:
    """Cargo's caret compatibility: the leading components up to and including the first
    non-zero one. ``0.5.2`` is on ``0.5``, ``1.4.0`` on ``1``, ``0.0.3`` only on itself."""
    for i, part in enumerate(version):
        if part != 0:
            return version[: i + 1]
    return version


class CvlrApiSearch(WithAsyncDependencies[str, ApiCorpus]):
    __doc__ = (
        "Search the generated CVLR API reference with a natural-language question. Use it when "
        "you know what you want to *do* but not what it is called — 'how do I give an account "
        "field a nondeterministic value?', 'what gives me an unbounded integer?'.\n\n"
        f"{_AUTHORITY}\n\n"
        "If you already have an identifier, use `cvlr_api_lookup` instead; it returns the "
        "signature in one call. To ask whether something exists at all, use `cvlr_api_surface` — "
        "this tool always returns its nearest matches, so an unhelpful answer here is not "
        "evidence of absence."
    )

    query: str = Field(description="A single natural-language question about the CVLR API.")
    similarity_cutoff: float = Field(
        default=0.5, description="Minimum cosine similarity threshold for results."
    )
    max_results: int = Field(default=10, description="Maximum number of results to return.")

    async def run(self) -> str:
        with self.tool_deps() as corpus:
            res = [
                r
                for r in await corpus.db.find_refs(
                    self.query,
                    similarity_cutoff=self.similarity_cutoff,
                    top_k=self.max_results * _OVERFETCH,
                )
                if corpus.admits(r.headers)
            ][: self.max_results]
            if not res:
                return (
                    "(No results found. This does not mean the item does not exist — vector "
                    "search returns nearest matches, so rephrase, or call `cvlr_api_surface` for "
                    "the crate to settle existence.)"
                )
            return "\n".join(
                f"----\nSection: {_header_string(r.headers)}\n\n{r.content}\n"
                f"Similarity: {r.similarity:.4f}"
                for r in res
            )


class CvlrApiLookup(WithAsyncDependencies[str, ApiCorpus]):
    __doc__ = (
        "Look up one CVLR item by name and get its entry in full: the signature, the crate that "
        "*defines* it, its feature gate, and whatever the crate documents about it. Use this "
        "whenever you have an identifier — a macro (`cvlr_assert_le`, `clog`), a function "
        "(`nondet`, `cvlr_deserialize_nondet_accounts`), a trait, a derive, a type or a module "
        "(`native_math`, whose entry is the module's own documentation).\n\n"
        f"{_AUTHORITY}\n\n"
        "The defining crate is what you get back, not the facade path: `cvlr` re-exports almost "
        "everything, so the item you reach as `cvlr::x::y` usually lives in a sibling crate. "
        "Write what compiles, which is whichever path the entry gives."
    )

    name: str = Field(description=(
        "The exact identifier, without a `!` and without a path — `cvlr_assert_le`, not "
        "`cvlr::cvlr_assert_le!`."
    ))
    limit: int = Field(default=5, description="How many candidate entries to return at most.")

    async def run(self) -> str:
        with self.tool_deps() as corpus:
            db = corpus.db
            # The entry named exactly comes first. Keyword ranking alone buries a long entry
            # under short ones that mention its name: every item of `native_math` names the
            # module in its path, and BM25 favours the short rows.
            exact: list[ManualSection] = []
            for leaf in (self.name, *(kind_leaf(self.name, k) for k in sorted(DOCUMENTED_KINDS))):
                exact.extend(
                    s for s in await db.find_manual_sections([leaf]) if corpus.admits(s.headers)
                )
            seen = {tuple(s.headers) for s in exact}
            query = KeywordQuery(any_of=[KeywordAlternative(all_of=[self.name])])
            hits = [
                hit
                for hit in await db.search_manual_keywords(query, limit=self.limit * _OVERFETCH)
                if corpus.admits(hit.headers) and tuple(hit.headers) not in seen
            ][: max(self.limit - len(exact), 0)]
            if not exact and not hits:
                return (
                    f"Nothing in the generated CVLR API reference matches {self.name!r}. Check "
                    f"the spelling, then call `cvlr_api_surface` for the crate you expect it in — "
                    f"that section lists the whole public surface and settles whether it exists."
                )
            sections = [
                f"----\n{_header_string(section.headers)}\n\n{section.content}" for section in exact
            ]
            for hit in hits:
                sections.extend(
                    f"----\n{_header_string(section.headers)}\n\n{section.content}"
                    for section in await db.find_manual_sections(hit.headers)
                )
            if not sections:
                return (
                    f"Matched {len(hits)} entries for {self.name!r} but none could be read back; "
                    f"the corpus may be mid-rebuild."
                )
            return "\n".join(sections)


class CvlrApiSurface(WithAsyncDependencies[str, ApiCorpus]):
    __doc__ = (
        "List a CVLR crate's **complete** public surface — every item it exports, at the release "
        "this build pins or an earlier patch release of it.\n\n"
        "This is the tool that answers *does X exist?*, and it is the only one that can: it "
        "returns a closed list, so a name that is absent from it is a name you do not have. Do "
        "not infer absence from an empty search, and do not write a helper you could not find "
        "here.\n\n"
        f"{_AUTHORITY}"
    )

    crate: str = Field(description=(
        "The crate name as cargo spells it — `cvlr-asserts`, `cvlr-solana`, `cvlr-mathint`. Pass "
        "the crate that *defines* the item if you know it; the facade `cvlr` lists only what it "
        "defines itself, which is mostly the modules that re-export its sibling crates."
    ))

    async def run(self) -> str:
        with self.tool_deps() as corpus:
            db = corpus.db
            # The version level sits between the root and the crate, and a caller does not know
            # it — the point of the pin is that they never have to. Keyword search over the
            # surface text finds the crate's surface rows, one per version the corpus holds, and
            # the run's pin chooses among them.
            query = KeywordQuery(any_of=[KeywordAlternative(all_of=[self.crate, SURFACE_PHRASE])])
            hits = await db.search_manual_keywords(query, limit=10)
            for hit in hits:
                headers = list(hit.headers)
                if self.crate in headers and SURFACE_HEADING in headers and corpus.admits(headers):
                    for section in await db.find_manual_sections(headers):
                        return f"{_header_string(section.headers)}\n\n{section.content}"
            return (
                f"No public-surface listing for a crate named {self.crate!r}. Either the name is "
                f"misspelled or this build does not pin that crate — in which case you cannot use "
                f"it, whatever it offers."
            )


def get_tools(
    db: ComposerRAGDB, pinned: Mapping[str, str], excluded: frozenset[str] = frozenset()
) -> Iterable[BaseTool]:
    """The three tools over ``db``, showing only the releases in ``pinned`` and nothing of the
    crates in ``excluded`` (:class:`ApiCorpus`)."""
    corpus = ApiCorpus(db, pinned, excluded)
    return [
        CvlrApiSearch.bind(corpus).as_tool("cvlr_api_search"),
        CvlrApiLookup.bind(corpus).as_tool("cvlr_api_lookup"),
        CvlrApiSurface.bind(corpus).as_tool("cvlr_api_surface"),
    ]
