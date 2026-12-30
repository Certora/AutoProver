"""The CVLR research sub-agent and the API search tools it reads.

Two things are worth holding still here, and neither is about a model's judgement.

The **authority ordering** is the whole reason there are two corpora rather than one with a header
root: a retrieval hit carries no provenance, so what tells an agent whether a claim came from the
crates or from prose is which tool answered. That lives in tool names, tool docstrings and one
paragraph of the researcher's prompt, all of which are editable text, so the tests assert the text
says it, because nothing else can.

The **not-found contract** is the other. A vector search always returns its nearest rows, so
"nothing came back" cannot distinguish absence from an awkward query, and the corpus's answer to
"does X exist" is a closed listing. A tool that softened that into a plausible guess would fail
nothing else.
"""

import contextlib
import re
from pathlib import Path

import pytest
import pytest_asyncio

from composer.rag.db import CVLR_API_CORPUS, CVLR_CORPUS, KNOWLEDGE_BASES, SqliteRag
from composer.rag.cvlr_api import API_ROOT, SURFACE_HEADING, ApiPath
from composer.rag.types import KeywordQuery, ManualRef, ManualSection, ManualSectionHit
from composer.scripts.cvlr_api_docs import (
    DocumentedCrate,
    ExampleGate,
    Item,
    ItemKind,
    build_manifest,
)
from composer.spec import cvlr_research
from composer.tools.cvlr_api_rag import ApiCorpus, get_tools
from composer.ui.tool_display import CommonTools

_ASSERT_LE = Item(
    name="cvlr_assert_le", kind=ItemKind.MACRO, crate="cvlr-asserts", path="cvlr_asserts::cvlr_assert_le",
    signature="macro_rules! cvlr_assert_le {\n    ($lhs:expr, $rhs:expr) => { ... };\n}",
)
#: Re-exported by the facade under another name, as `cvlr::clog` is `cvlr_log`.
_ASSUME = Item(
    name="cvlr_assume", kind=ItemKind.MACRO, crate="cvlr-asserts", path="cvlr_asserts::cvlr_assume",
    signature="macro_rules! cvlr_assume { ... }", docs="Assume a condition holds.",
    aliases=("cvlr::asserts::cvt_assume",),
)
_SATISFY = Item(
    name="cvlr_satisfy", kind=ItemKind.MACRO, crate="cvlr-asserts", path="cvlr_asserts::cvlr_satisfy",
    signature="macro_rules! cvlr_satisfy { ... }", docs="Satisfy, and unlike an assume.",
    aliases=("cvlr::asserts::cvt_satisfy",),
)
_U64_MAX = Item(
    name="NativeIntU64::u64_max", kind=ItemKind.FUNCTION, crate="cvlr-mathint", path=None,
    signature="fn u64_max() -> Self",
)
#: A crate root, reached through the facade module that globs it.
_MATHINT_ROOT = Item(
    name="cvlr_mathint", kind=ItemKind.MODULE, crate="cvlr-mathint", path="cvlr_mathint",
    signature="mod cvlr_mathint", docs="Integers without a bit width.",
    aliases=("cvlr::mathint",),
)
_DESERIALIZE = Item(
    name="cvlr_deserialize_nondet_accounts", kind=ItemKind.FUNCTION, crate="cvlr-solana",
    path="cvlr_solana::cvlr_deserialize_nondet_accounts",
    signature="fn cvlr_deserialize_nondet_accounts() -> [AccountInfo; 16]",
    docs="Nondeterministic accounts for a rule.",
)


def _db(*crates: DocumentedCrate) -> "_FakeDB":
    gate = ExampleGate(verdicts={})
    return _FakeDB(build_manifest(list(crates), "test", gate).manual_sections)


def _solana(version: str) -> DocumentedCrate:
    return DocumentedCrate("cvlr-solana", version, (_DESERIALIZE,))


_ASSERTS = DocumentedCrate("cvlr-asserts", "0.6.1", (_ASSERT_LE, _ASSUME, _SATISFY))


# ---------------------------------------------------------------------------------------------
# the corpora


def test_the_two_corpora_do_not_share_a_file():
    # A copy-pasted constant would silently merge them again, and the merge is invisible: both
    # tool sets would work, and answers would just quietly cross over.
    assert CVLR_CORPUS != CVLR_API_CORPUS
    assert len({c.location for c in cvlr_research.CVLR_CORPORA}) == len(cvlr_research.CVLR_CORPORA)


def test_the_api_manifest_tag_resolves_for_the_importer():
    """``cvlr_api_docs`` emits a manifest tagged ``cvlr_api_kb``, and ``rag_import`` has no other way
    to find the corpus it names. It must be the corpus the API tools search."""
    assert KNOWLEDGE_BASES["cvlr_api_kb"] == CVLR_API_CORPUS




def test_both_corpora_bind_their_tools():
    """A corpus is opened at each search, so binding reads no file: this checks the wiring alone."""
    names = {t.name for t in cvlr_research.corpus_tools(object(), pinned={})}  # type: ignore[arg-type]
    assert names == {
        "cvlr_manual_search", "cvlr_keyword_search", "cvlr_get_section",
        "cvlr_api_search", "cvlr_api_lookup", "cvlr_api_surface",
    }


def test_a_corpus_that_cannot_be_opened_leaves_the_other(monkeypatch: pytest.MonkeyPatch):
    real = cvlr_research.open_rag_db

    def opener(location: SqliteRag, model: object):
        if location == CVLR_CORPUS:
            raise RuntimeError("corpus file unreadable")
        return real(location, model)  # type: ignore[arg-type]

    monkeypatch.setattr(cvlr_research, "open_rag_db", opener)
    names = {t.name for t in cvlr_research.corpus_tools(object(), pinned={})}  # type: ignore[arg-type]
    assert names == {"cvlr_api_search", "cvlr_api_lookup", "cvlr_api_surface"}


# ---------------------------------------------------------------------------------------------
# the tools


class _FakeDB:
    """A corpus that answers from a manifest, so the tools are tested over real emitted rows."""

    def __init__(self, sections):
        self._sections = {tuple(s.headers): s for s in sections}

    def _content(self, section) -> str:
        return "\n\n".join(b.body for b in section.blocks)

    async def manual_headers(self, prefix):
        return [list(h) for h in self._sections if h[: len(prefix)] == tuple(prefix)]

    async def search_manual_keywords(self, query: KeywordQuery, *, min_depth=0, limit=10):
        """Every word of the first alternative must occur in the section's text, where, as in the
        FTS tokenizer, `_` and `:` separate words. The headers are not searched."""
        [alternative] = query.any_of
        words = re.findall(r"[A-Za-z0-9]+", " ".join(alternative.all_of).lower())
        return [
            ManualSectionHit(headers=list(h), relevance=1.0)
            for h, s in self._sections.items()
            if all(w in re.findall(r"[A-Za-z0-9]+", self._content(s).lower()) for w in words)
        ][:limit]

    async def find_manual_sections(self, path):
        """Exact paths only; the tools never pass a partial one."""
        section = self._sections.get(tuple(path))
        return [] if section is None else [ManualSection(list(path), self._content(section))]

    async def find_refs(self, query, similarity_cutoff=0.5, top_k=10, manual_section=()):
        return [
            ManualRef(headers=list(h), content=self._content(s), similarity=0.9)
            for h, s in list(self._sections.items())[:top_k]
        ]


@pytest.fixture
def corpus():
    return _db(_ASSERTS, DocumentedCrate("cvlr-mathint", "0.6.1", (_MATHINT_ROOT, _U64_MAX)))


@pytest.fixture
def tools(corpus):
    return {t.name: t for t in get_tools(corpus, {})}  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_lookup_returns_the_entry_in_one_call(tools):
    # A caller with an identifier gets the entry itself, not a list of sections to fetch.
    out = await tools["cvlr_api_lookup"].ainvoke({"name": "cvlr_assert_le"})
    assert "macro_rules! cvlr_assert_le" in out
    assert "cvlr-asserts" in out


@pytest.mark.asyncio
async def test_lookup_is_by_name_not_by_the_words_in_it(tools):
    """Full-text search splits an identifier at `_`, so `cvlr_assert` there is `cvlr & assert`
    and matches every `cvlr_assert_*` entry and the surface listing. The corpus has no
    `cvlr_assert`, so the answer is that there is no such entry."""
    out = await tools["cvlr_api_lookup"].ainvoke({"name": "cvlr_assert"})
    assert out.startswith("No entry")
    assert "macro_rules!" not in out


@pytest.mark.asyncio
async def test_lookup_finds_a_method_by_its_bare_name(tools):
    out = await tools["cvlr_api_lookup"].ainvoke({"name": "u64_max"})
    assert "NativeIntU64::u64_max" in out


@pytest.mark.asyncio
async def test_lookup_finds_an_item_by_the_name_a_re_export_gives_it():
    """`cvlr::asserts::cvt_assume` is `cvlr_assume` under another name, as `cvlr::clog` is
    `cvlr_log`. The entry is filed under the defining name, so no header leaf spells it."""
    lookup = {t.name: t for t in get_tools(_db(_ASSERTS), {})}["cvlr_api_lookup"]  # type: ignore[arg-type]
    out = await lookup.ainvoke({"name": "cvt_assume"})
    assert "cvlr-asserts > 0.6.1 > cvlr_assume" in out
    assert "cvlr_satisfy" not in out


@pytest.mark.asyncio
async def test_lookup_finds_a_module_by_its_name(tools):
    """A module's doc is where a crate states what holds across its items. A crate root's entry
    also names the facade module a scaffolded project reaches it through."""
    out = await tools["cvlr_api_lookup"].ainvoke({"name": "cvlr_mathint"})
    assert out.startswith("----\nCVLR API > cvlr-mathint > 0.6.1 > cvlr_mathint\n")
    assert "mod cvlr_mathint" in out
    assert "`cvlr::mathint`" in out


@pytest.mark.asyncio
async def test_lookup_that_finds_nothing_points_at_the_closed_listing(tools):
    """Not-found has to hand the caller the one tool that can settle existence.

    Otherwise the honest answer ('I did not find it') and the dangerous one ('it does not exist')
    are the same string, and an agent will pick whichever suits it.
    """
    out = await tools["cvlr_api_lookup"].ainvoke({"name": "nondet_option_of_nothing"})
    assert "cvlr_api_surface" in out
    assert "does not exist" not in out.lower()


@pytest.mark.asyncio
async def test_the_surface_listing_is_closed_and_says_so(tools):
    out = await tools["cvlr_api_surface"].ainvoke({"crate": "cvlr-asserts"})
    assert "closed" in out.lower()
    assert "`cvlr_assert_le`" in out
    assert "`NativeIntU64::u64_max`" not in out, "that belongs to another crate"


@pytest.mark.asyncio
async def test_an_unknown_crate_is_reported_as_unusable_rather_than_missing(tools):
    # A crate this build does not pin cannot be used whatever it offers, and saying so is more
    # useful than "no results".
    out = await tools["cvlr_api_surface"].ainvoke({"crate": "cvlr-imaginary"})
    assert "is not one this build gives you" in out
    # The crates it does have, so the next call is not another guess.
    assert "`cvlr-asserts`, `cvlr-mathint`" in out


@pytest.mark.asyncio
async def test_a_crate_is_found_by_either_spelling(tools):
    out = await tools["cvlr_api_surface"].ainvoke({"crate": "cvlr_asserts"})
    assert "`cvlr_assert_le`" in out


@pytest.mark.asyncio
async def test_a_pinned_crate_the_corpus_lacks_is_reported_as_a_stale_corpus():
    """Telling the agent it cannot use a crate its build pins would steer it off the crate."""
    tools = _scoped(_db(_solana("0.5.1")), {"cvlr-solana": "0.6.1"})
    out = await tools["cvlr_api_surface"].ainvoke({"crate": "cvlr-solana"})
    assert "pins `cvlr-solana` 0.6.1" in out and "out of date" in out
    assert "cannot use" not in out


@pytest.mark.asyncio
async def test_an_empty_vector_search_denies_being_evidence_of_absence(corpus):
    empty = _FakeDB([])
    search = {t.name: t for t in get_tools(empty, {})}["cvlr_api_search"]  # type: ignore[arg-type]
    out = await search.ainvoke({"query": "anything at all"})
    assert "does not mean the item does not exist" in out
    assert "cvlr_api_surface" in out


def test_every_api_tool_states_the_authority_ordering(tools):
    """The ordering is only ever carried by text, so the text is what there is to test.

    An agent decides whether to trust a row by which tool returned it; a docstring that omitted
    this would leave that decision to the model's priors.
    """
    for name, tool in tools.items():
        assert "authoritative" in tool.description, name
        assert "manual" in tool.description, name


def test_the_surface_heading_is_shared_by_the_producer_and_the_tool():
    # The producer writes this heading and `cvlr_api_surface` fetches by it. Two spellings would
    # make the closed listing unreachable, and nothing else would fail.
    headers = [
        list(s.headers)
        for s in build_manifest([_ASSERTS], "t", ExampleGate(verdicts={})).manual_sections
    ]
    assert [API_ROOT, "cvlr-asserts", "0.6.1", SURFACE_HEADING] in headers


# ---------------------------------------------------------------------------------------------
# one corpus, two platform generations


@pytest.fixture
def two_generations():
    """``cvlr-solana`` at both release lines, and a core crate the generations share."""
    return _db(_solana("0.5.1"), _solana("0.6.0"), _ASSERTS)


def _scoped(db, pinned):
    return {t.name: t for t in get_tools(db, pinned)}  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_a_run_is_shown_only_the_release_it_builds(two_generations):
    """An SDK 3 run told about 0.5.1 is told, with full authority, about an API its build lacks."""
    tools = _scoped(two_generations, {"cvlr-solana": "0.6.0", "cvlr": "0.6.1"})
    for out in (
        await tools["cvlr_api_lookup"].ainvoke({"name": "cvlr_deserialize_nondet_accounts"}),
        await tools["cvlr_api_surface"].ainvoke({"crate": "cvlr-solana"}),
    ):
        assert "cvlr-solana > 0.6.0" in out
        assert "0.5.1" not in out
    # The fake's vector search ignores the query, so what it returns says nothing about ranking;
    # what it must not return is the other generation.
    out = await tools["cvlr_api_search"].ainvoke({"query": "nondeterministic accounts"})
    assert "0.5.1" not in out


@pytest.mark.asyncio
async def test_a_run_is_not_shown_a_chain_crate_of_another_generation(two_generations):
    """A Pinocchio run pins the core alone, and has no cvlr-solana at any release."""
    tools = {t.name: t for t in get_tools(two_generations, {"cvlr": "0.6.1"})}  # type: ignore[arg-type]
    lookup = await tools["cvlr_api_lookup"].ainvoke({"name": "cvlr_deserialize_nondet_accounts"})
    assert lookup.startswith("No entry")
    surface = await tools["cvlr_api_surface"].ainvoke({"crate": "cvlr-solana"})
    assert "another platform generation" in surface
    assert "cvlr_deserialize_nondet_accounts" not in surface
    search = await tools["cvlr_api_search"].ainvoke({"query": "nondeterministic accounts"})
    assert "cvlr-solana" not in search
    # The core's sub-crates are still shown: no generation pins them.
    assert "cvlr-asserts > 0.6.1" in await tools["cvlr_api_lookup"].ainvoke({"name": "cvlr_assert_le"})


@pytest.mark.asyncio
async def test_a_crate_the_run_does_not_pin_is_shown_at_the_version_the_corpus_holds(
    two_generations,
):
    """The core's sub-crates are shared by the generations, and pinned through the core only."""
    tools = _scoped(two_generations, {"cvlr-solana": "0.5.1"})
    out = await tools["cvlr_api_lookup"].ainvoke({"name": "cvlr_assert_le"})
    assert "cvlr-asserts > 0.6.1" in out


@pytest.mark.asyncio
async def test_a_patch_release_reads_the_corpus_of_an_earlier_patch_on_its_line(two_generations):
    """A corpus seeded at 0.6.0 serves a run on 0.6.1, and says so: a patch release may add
    items, so the listing is closed only for the release it was generated from."""
    tools = _scoped(two_generations, {"cvlr-solana": "0.6.1"})
    for out in (
        await tools["cvlr_api_surface"].ainvoke({"crate": "cvlr-solana"}),
        await tools["cvlr_api_lookup"].ainvoke({"name": "cvlr_deserialize_nondet_accounts"}),
    ):
        assert "cvlr-solana > 0.6.0" in out
        assert "This build pins 0.6.1" in out
        assert "0.5.1" not in out


@pytest.mark.asyncio
async def test_a_search_hit_from_an_earlier_patch_release_says_so(two_generations):
    tools = _scoped(two_generations, {"cvlr-solana": "0.6.1"})
    out = await tools["cvlr_api_search"].ainvoke({"query": "nondeterministic accounts"})
    assert "cvlr-solana > 0.6.0" in out and "This build pins 0.6.1" in out


@pytest.mark.asyncio
async def test_a_run_is_shown_one_release_of_a_crate_whole():
    """An item 0.6.1 removed is not shown from 0.6.0 beside 0.6.1's surface, which lacks it."""
    gone = Item(name="gone", kind=ItemKind.FUNCTION, crate="cvlr-solana",
                path="cvlr_solana::gone", signature="fn gone()")
    older = DocumentedCrate("cvlr-solana", "0.6.0", (_DESERIALIZE, gone))
    tools = _scoped(_db(older, _solana("0.6.1")), {"cvlr-solana": "0.6.1"})
    assert (await tools["cvlr_api_lookup"].ainvoke({"name": "gone"})).startswith("No entry")


@pytest.mark.asyncio
async def test_the_newest_admitted_release_wins():
    tools = _scoped(_db(_solana("0.6.0"), _solana("0.6.1")), {"cvlr-solana": "0.6.1"})
    for out in (
        await tools["cvlr_api_surface"].ainvoke({"crate": "cvlr-solana"}),
        await tools["cvlr_api_lookup"].ainvoke({"name": "cvlr_deserialize_nondet_accounts"}),
    ):
        assert "cvlr-solana > 0.6.1" in out
        assert "0.6.0" not in out


# ---------------------------------------------------------------------------------------------
# over the real full-text index
#
# `cvlr_api_lookup` finds a re-exported name through full-text search, whose tokenizer the fake
# above only imitates.

#: The function `nondet`, also exported as `cvlr::cvlr_nondet`; and the crate root, named
#: `cvlr_nondet` itself.
_NONDET = Item(
    name="nondet", kind=ItemKind.FUNCTION, crate="cvlr-nondet", path="cvlr::nondet",
    signature="fn nondet<T>() -> T", aliases=("cvlr::cvlr_nondet", "cvlr_nondet::nondet"),
)
_NONDET_ROOT = Item(
    name="cvlr_nondet", kind=ItemKind.MODULE, crate="cvlr-nondet", path="cvlr::nondet",
    signature="mod cvlr_nondet", docs="Values the Prover chooses.", aliases=("cvlr_nondet",),
)
#: Exported as `NativeInt`; and a module whose prose cites it by that path.
_NATIVE_INT = Item(
    name="NativeIntU64", kind=ItemKind.STRUCT, crate="cvlr-mathint", path="cvlr::mathint::NativeInt",
    signature="struct NativeIntU64", aliases=("cvlr_mathint::NativeInt",),
)
_CITES = Item(
    name="cvlr_fixed", kind=ItemKind.MODULE, crate="cvlr-fixed", path="cvlr::fixed",
    signature="mod cvlr_fixed", docs="Fixed point over [`cvlr_mathint::NativeInt`].",
)


@contextlib.asynccontextmanager
async def _indexed(tmp_path, *crates: DocumentedCrate):
    from composer.rag.db import BlockChunk, SqliteRag, rag_build_context, rag_context
    from tests.conftest import MockSentenceTransformer

    model = MockSentenceTransformer()
    location = SqliteRag(tmp_path / "cvlr_api.sqlite")
    sections = build_manifest(list(crates), "test", ExampleGate(verdicts={})).manual_sections
    async with rag_build_context(location, model) as db:  # type: ignore[arg-type]
        for section in sections:
            chunk = BlockChunk(code_refs=[], part=0, headers=list(section.headers),
                               chunk="\n\n".join(b.body for b in section.blocks))
            await db.add_manual_section(chunk)
    async with rag_context(location, model) as db:  # type: ignore[arg-type]
        yield {t.name: t for t in get_tools(db, {})}


@pytest_asyncio.fixture
async def indexed(tmp_path):
    async with _indexed(
        tmp_path,
        DocumentedCrate("cvlr-nondet", "0.6.2", (_NONDET, _NONDET_ROOT)),
        DocumentedCrate("cvlr-mathint", "0.6.2", (_NATIVE_INT,)),
        DocumentedCrate("cvlr-fixed", "0.6.2", (_CITES,)),
    ) as tools:
        yield tools


@pytest.mark.asyncio
async def test_a_name_that_is_one_entry_s_own_and_another_s_re_export_finds_both(indexed):
    out = await indexed["cvlr_api_lookup"].ainvoke({"name": "cvlr_nondet"})
    assert "cvlr-nondet > 0.6.2 > cvlr_nondet\n" in out
    assert "cvlr-nondet > 0.6.2 > nondet\n" in out
    # The entry the name is spelled by comes first.
    assert out.index("> cvlr_nondet\n") < out.index("> nondet\n")


@pytest.mark.asyncio
async def test_a_re_export_is_found_however_many_entries_out_rank_it(tmp_path):
    """Other entries' prose can mention a name more than the entry that exports it does, and
    full text ranks them first; they must not crowd it out."""
    citing = tuple(
        Item(name=f"helper_{n}", kind=ItemKind.FUNCTION, crate="cvlr-fixed",
             path=f"cvlr::fixed::helper_{n}", signature=f"fn helper_{n}()",
             docs=" ".join(["cvlr_nondet"] * 40))
        for n in range(80)
    )
    async with _indexed(
        tmp_path,
        DocumentedCrate("cvlr-nondet", "0.6.2", (_NONDET,)),
        DocumentedCrate("cvlr-fixed", "0.6.2", citing),
    ) as tools:
        out = await tools["cvlr_api_lookup"].ainvoke({"name": "cvlr_nondet"})
    assert "cvlr-nondet > 0.6.2 > nondet\n" in out
    assert "helper_" not in out


@pytest.mark.asyncio
async def test_a_re_export_is_matched_on_the_entry_s_paths_not_its_prose(indexed):
    out = await indexed["cvlr_api_lookup"].ainvoke({"name": "NativeInt"})
    assert "cvlr-mathint > 0.6.2 > NativeIntU64" in out
    assert "cvlr_fixed" not in out


@pytest.mark.parametrize(
    ("row", "pin", "admitted"),
    [
        ("0.5.1", "0.5.1", True),
        ("0.5.1", "0.5.2", True),
        # A later release may describe items this build lacks.
        ("0.5.2", "0.5.1", False),
        # Another line is another generation.
        ("0.5.1", "0.6.1", False),
        ("0.6.0", "0.5.2", False),
        ("1.2.0", "1.4.1", True),
        ("1.2.0", "2.0.0", False),
        # 0.0.x has no compatible releases.
        ("0.0.3", "0.0.4", False),
        # Anything that is not plain major.minor.patch matches only itself.
        ("0.5.1-rc.1", "0.5.2", False),
        ("0.5.1-rc.1", "0.5.1-rc.1", True),
    ],
)
def test_which_releases_a_pin_admits(row, pin, admitted):
    corpus = ApiCorpus(db=object(), pinned={"cvlr-solana": pin}, generational=frozenset())  # type: ignore[arg-type]
    assert corpus.admits(ApiPath("cvlr-solana", row, "item")) is admitted
    # A crate the run does not pin is admitted whatever its version.
    assert corpus.admits(ApiPath("cvlr-asserts", row, "item"))


# ---------------------------------------------------------------------------------------------
# the sub-agent


def test_the_prompt_states_which_corpus_wins():
    """The researcher is the one place the ordering is applied, so its prompt has to carry it.

    This replaces what the source mount did by simply being the code.
    """
    prompt = (
        Path(__file__).parent.parent
        / "composer" / "templates" / "cvlr_research_system_prompt.j2"
    ).read_text()
    assert "authoritative" in prompt
    assert "the API reference is right and" in prompt
    assert "stale" in prompt


def test_the_prompt_forbids_inferring_absence_from_an_empty_search():
    prompt = (
        Path(__file__).parent.parent
        / "composer" / "templates" / "cvlr_research_system_prompt.j2"
    ).read_text()
    assert "cvlr_api_surface" in prompt
    assert "Never infer absence" in prompt


def test_the_tool_doc_tells_the_caller_that_not_found_is_an_answer():
    """The caller needs this as much as the sub-agent does.

    An agent that reads "I could not establish that" as a failure will retry the same question, or
    worse, fall back to writing the helper it had in mind.
    """
    from composer.spec.cvlr_research import CVLR_RESEARCH_BASE_DOC

    assert "is a real answer" in CVLR_RESEARCH_BASE_DOC
    assert "not that the question should be retried" in CVLR_RESEARCH_BASE_DOC


def test_the_researcher_takes_nothing_run_specific():
    """Its answers are cached across runs, so a per-run input would be a correctness bug.

    The pin makes the version run-invariant and `--withhold-crate` is a statement about the
    target, so the question is the whole input. If that stops being true, the shared namespace has
    to go with it.
    """
    import inspect

    from composer.spec.cvlr_research import CvlrResearchSchemaBase, cvlr_research_tools

    assert set(CvlrResearchSchemaBase.model_fields) == {"question"}
    params = inspect.signature(cvlr_research_tools).parameters
    assert "reference" not in params and "preflight" not in params


def test_the_two_corpora_are_displayed_apart():
    # Which corpus answered is how a reader of a transcript knows what a claim rests on; a UI that
    # flattened both into "CVLR search" would erase exactly the distinction the split exists for.
    displays = CommonTools.cvlr_research_displays()
    assert {"cvlr_api_lookup", "cvlr_api_search", "cvlr_api_surface"} <= set(displays)
    assert {"cvlr_manual_search", "cvlr_keyword_search", "cvlr_get_section"} <= set(displays)
    assert "cvlr_research" in displays


def test_the_prompt_makes_the_manual_a_second_resort_rather_than_a_confirmation():
    """The corpus-only run spent three of six turns in the manual after the API had answered.

    Most of those searches came back empty, which cost turns and told the caller nothing: prose
    cannot make a signature more true. The manual's two real jobs are a conceptual question and
    supplying a name the caller did not have, and the second one ends by going *back* to the API
    reference. Its cost is small — the whole researcher was ~$5 of the run's $82 — so this is
    about answers arriving settled, not about spend.
    """
    prompt = (
        Path(__file__).parent.parent
        / "composer" / "templates" / "cvlr_research_system_prompt.j2"
    ).read_text()
    assert "you are done retrieving" in prompt
    assert "Do not visit" in prompt and "manual to confirm" in prompt
    assert "An empty manual search is an answer" in prompt


def test_the_prompt_asks_for_the_path_that_compiles_over_the_defining_crate():
    """The defining crate is usually one a project does not declare.

    The scaffold gives a project four crates; the other eleven are transitive, so
    `use cvlr_log::log_u64;` is `E0433` however faithfully it names where the item lives. An
    instruction to prefer the defining path over the facade was pointing at the one that does not
    compile.
    """
    prompt = (
        Path(__file__).parent.parent
        / "composer" / "templates" / "cvlr_research_system_prompt.j2"
    ).read_text()
    assert "Give the path that compiles" in prompt
    assert "E0433" in prompt


def test_the_answer_cache_is_kept_apart_per_platform_generation():
    """Generations that pin different releases get different caches. The framework lines all pin
    the core alone, so the research agent reads the same corpus for each and they share one."""
    from composer.spec.cvlr.reference import generations

    keys = {cvlr_research.research_cache_ns(g.crates()) for g in generations("solana")}
    assert len(keys) == len({g.crates() for g in generations("solana")})
    for ns in keys:
        assert ns[: len(cvlr_research.DEFAULT_CVLR_AGENT_INDEX_NS)] == cvlr_research.DEFAULT_CVLR_AGENT_INDEX_NS
        assert "user_data" not in ns


def test_an_unpublished_release_is_keyed_by_its_commit():
    from composer.spec.cvlr.reference import CrateRelease, GitCommit

    def at(rev: str) -> tuple[str, ...]:
        return cvlr_research.research_cache_ns(
            [CrateRelease("cvlr-solana", "0.5.1", commit=GitCommit("https://x", rev))]
        )

    assert at("aaa") != at("bbb")
    assert at("aaa") == at("aaa")
    assert at("aaa") != cvlr_research.research_cache_ns([CrateRelease("cvlr-solana", "0.5.1")])


def test_an_answer_is_kept_apart_by_what_the_corpora_held(tmp_path):
    """An answer given without a corpus must not outlive its absence."""
    path = tmp_path / "api.sqlite"
    corpus = cvlr_research.CvlrCorpus("api", SqliteRag(path), lambda _db, _pinned: ())

    def key() -> tuple[str, ...]:
        return cvlr_research.research_cache_ns([], [corpus])

    absent = key()
    path.write_bytes(b"outdated")
    outdated = key()
    path.write_bytes(b"rebuilt")
    assert len({absent, outdated, key()}) == 3
    path.write_bytes(b"outdated")
    assert key() == outdated


def test_a_release_is_keyed_by_the_features_it_is_built_with():
    """They decide which items a harness can name."""
    from composer.spec.cvlr.reference import CrateRelease

    plain = CrateRelease("cvlr-fixed", "0.6.1")
    fixed = CrateRelease("cvlr-fixed", "0.6.1", features=("fixed",))
    assert cvlr_research.research_cache_ns([plain]) != cvlr_research.research_cache_ns([fixed])
