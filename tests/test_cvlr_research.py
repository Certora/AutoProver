"""The CVLR research sub-agent and the API search tools it reads.

Two things are worth holding still here, and neither is about a model's judgement.

The **authority ordering** is the whole reason there are two corpora rather than one with a header
root: a retrieval hit carries no provenance, so what tells an agent whether a claim came from the
crates or from prose is which tool answered. That lives in tool names, tool docstrings and one
paragraph of the researcher's prompt, all of which are editable text — so the tests assert the
text says it, because nothing else can.

The **not-found contract** is the other. A vector search always returns its nearest rows, so
"nothing came back" cannot distinguish absence from an awkward query, and the corpus's answer to
"does X exist" is a closed listing. A tool that softened that into a plausible guess would fail
nothing else.
"""

import json
from pathlib import Path

import pytest

from composer.rag.db import CVLR_API_CORPUS, CVLR_CORPUS, KNOWLEDGE_BASES, SqliteRag
from composer.spec import cvlr_research
from composer.rag.types import ManualRef, ManualSection, ManualSectionHit
from composer.cargo.doctest import Passed
from composer.scripts.cvlr_api_docs import CrateDocs, ExampleGate, build_manifest, gated_sources
from composer.tools.cvlr_api_rag import API_ROOT, SURFACE_HEADING, ApiCorpus, get_tools
from composer.ui.tool_display import CommonTools

_DATA = Path(__file__).parent / "data" / "cvlr_rustdoc"


# ---------------------------------------------------------------------------------------------
# the corpora


def test_the_two_corpora_do_not_share_a_file():
    # A copy-pasted constant would silently merge them again, and the merge is invisible: both
    # tool sets would work, and answers would just quietly cross over.
    assert CVLR_CORPUS != CVLR_API_CORPUS
    assert len({c.location for c in cvlr_research.CVLR_CORPORA}) == len(cvlr_research.CVLR_CORPORA)


def test_the_api_manifest_tag_resolves_for_the_importer():
    """``cvlr_api_docs`` emits a manifest tagged ``cvlr_api_kb``, and ``rag_import`` has no other way
    to find the corpus it names. It must be the corpus the researcher searches."""
    assert KNOWLEDGE_BASES["cvlr_api_kb"] == CVLR_API_CORPUS


def test_both_corpora_bind_their_tools():
    """A corpus is opened at each search, so binding reads no file: this checks the wiring alone."""
    names = {t.name for t in cvlr_research.corpus_tools(object(), pinned={}, chain="solana")}  # type: ignore[arg-type]
    assert names == {
        "cvlr_manual_search", "cvlr_keyword_search", "cvlr_get_section",
        "cvlr_api_search", "cvlr_api_lookup", "cvlr_api_surface",
    }


def test_a_soroban_run_searches_the_api_corpus_and_not_the_solana_manual():
    """The manual is Solana prose: a Soroban run that searched it would take Solana idiom for
    authority, and the first dev Soroban runs would be judged against answers from the wrong
    chain's methodology. The API corpus stays: it shows the run its pinned crates' rows and
    refuses the other chain's (`test_a_run_is_refused_the_crates_it_does_not_build`)."""
    names = {t.name for t in cvlr_research.corpus_tools(object(), pinned={}, chain="soroban")}  # type: ignore[arg-type]
    assert names == {"cvlr_api_search", "cvlr_api_lookup", "cvlr_api_surface"}


def test_every_cvlr_chain_is_served_by_some_corpus():
    """A chain whose tag no corpus lists would run with a researcher over nothing; a new chain
    must decide what it searches when it is added."""
    from composer.spec.cvlr.chains import SOLANA_CVLR, SOROBAN_CVLR

    for chain in (SOLANA_CVLR, SOROBAN_CVLR):
        assert any(
            chain.tag in corpus.chains for corpus in cvlr_research.CVLR_CORPORA
        ), chain.tag


def test_a_corpus_that_cannot_be_opened_leaves_the_other(monkeypatch: pytest.MonkeyPatch):
    real = cvlr_research.open_rag_db

    def opener(location: SqliteRag, model: object):
        if location == CVLR_CORPUS:
            raise RuntimeError("corpus file unreadable")
        return real(location, model)  # type: ignore[arg-type]

    monkeypatch.setattr(cvlr_research, "open_rag_db", opener)
    names = {t.name for t in cvlr_research.corpus_tools(object(), pinned={}, chain="solana")}  # type: ignore[arg-type]
    assert names == {"cvlr_api_search", "cvlr_api_lookup", "cvlr_api_surface"}


# ---------------------------------------------------------------------------------------------
# the tools


class _FakeDB:
    """A corpus that answers from a manifest, so the tools are tested over real emitted rows."""

    def __init__(self, sections):
        self._sections = {tuple(s.headers): s for s in sections}

    def _content(self, section) -> str:
        return "\n\n".join(b.body for b in section.blocks)

    async def search_manual_keywords(self, query, *, min_depth=0, limit=10):
        """A section matches an alternative when every ``all_of`` term occurs in its text and no
        ``none_of`` term does. Like the real full-text search, the headers are not searched: a tool
        that found a row by its headers would pass this fake and find nothing in the real corpus."""
        def matches(text: str) -> bool:
            return any(
                all(t in text for t in alt.all_of) and not any(t in text for t in alt.none_of)
                for alt in query.any_of
            )
        hits = [
            ManualSectionHit(headers=list(h), relevance=1.0)
            for h, s in self._sections.items()
            if matches(self._content(s))
        ]
        return hits[:limit]

    async def find_manual_sections(self, path):
        """The full path if one matches it exactly, else every path it is a suffix of."""
        exact = self._sections.get(tuple(path))
        found = (
            [(tuple(path), exact)] if exact is not None
            else [(h, s) for h, s in self._sections.items() if h[-len(path):] == tuple(path)]
        )
        return [ManualSection(headers=list(h), content=self._content(s)) for h, s in found]

    async def find_refs(self, query, similarity_cutoff=0.5, top_k=10, manual_section=()):
        return [
            ManualRef(headers=list(h), content=self._content(s), similarity=0.9)
            for h, s in list(self._sections.items())[:top_k]
        ]


def _passing(crates: list[CrateDocs]) -> ExampleGate:
    return ExampleGate(verdicts={source: Passed() for source in gated_sources(crates)})


@pytest.fixture
def corpus():
    crates = [
        CrateDocs("cvlr-asserts", "0.6.1", json.loads((_DATA / "cvlr_asserts.json").read_text())),
        CrateDocs("cvlr-mathint", "0.6.1", json.loads((_DATA / "cvlr_mathint.json").read_text())),
    ]
    return _FakeDB(build_manifest(crates, "test", _passing(crates)).manual_sections)


@pytest.fixture
def tools(corpus):
    return {t.name: t for t in get_tools(corpus, {})}  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_lookup_returns_the_entry_in_one_call(tools):
    # Keyword-search-then-fetch is right when you are exploring a manual and wrong when you
    # already have an identifier, which the live run's census says is the dominant case.
    out = await tools["cvlr_api_lookup"].ainvoke({"name": "cvlr_assert_le"})
    assert "macro_rules! cvlr_assert_le" in out
    assert "cvlr-asserts" in out


@pytest.mark.asyncio
async def test_lookup_puts_the_entry_named_exactly_first(tools):
    """Every item of a crate names its crate root in its path, so a keyword search for the root's
    name matches dozens of short rows; the root's own entry has to come first regardless."""
    out = await tools["cvlr_api_lookup"].ainvoke({"name": "cvlr_mathint", "limit": 1})
    assert out.startswith("----\nCVLR API > cvlr-mathint > 0.6.1 > cvlr_mathint\n")
    assert "mod cvlr_mathint" in out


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
    assert "cannot use it" in out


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
    crates = [CrateDocs("cvlr-asserts", "0.6.1", json.loads((_DATA / "cvlr_asserts.json").read_text()))]
    headers = [list(s.headers) for s in build_manifest(crates, "t", _passing(crates)).manual_sections]
    assert [API_ROOT, "cvlr-asserts", "0.6.1", SURFACE_HEADING] in headers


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


# ---------------------------------------------------------------------------------------------
# one corpus, two platform generations


@pytest.fixture
def two_generations():
    """``cvlr-solana`` at both release lines, and a core crate the generations share. The 0.5.x
    payload stands in for both lines: what is under test is which version a run is shown."""
    payload = json.loads((_DATA / "cvlr_solana.json").read_text())
    crates = [
        CrateDocs("cvlr-solana", "0.5.1", payload),
        CrateDocs("cvlr-solana", "0.6.0", payload),
        CrateDocs("cvlr-asserts", "0.6.1", json.loads((_DATA / "cvlr_asserts.json").read_text())),
    ]
    return _FakeDB(build_manifest(crates, "test", _passing(crates)).manual_sections)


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
async def test_a_crate_the_run_does_not_pin_is_shown_at_the_version_the_corpus_holds(
    two_generations,
):
    """The core's sub-crates are shared by the generations, and pinned through the core only."""
    tools = _scoped(two_generations, {"cvlr-solana": "0.5.1"})
    out = await tools["cvlr_api_lookup"].ainvoke({"name": "cvlr_assert_le"})
    assert "cvlr-asserts > 0.6.1" in out


@pytest.mark.asyncio
async def test_a_patch_release_reads_the_corpus_of_an_earlier_patch_on_its_line(two_generations):
    """A corpus seeded at 0.6.0 serves a run on 0.6.1: a patch release adds nothing the corpus
    would have to describe, so the corpus need not be re-seeded for one."""
    tools = _scoped(two_generations, {"cvlr-solana": "0.6.1"})
    out = await tools["cvlr_api_surface"].ainvoke({"crate": "cvlr-solana"})
    assert "cvlr-solana > 0.6.0" in out
    out = await tools["cvlr_api_lookup"].ainvoke({"name": "cvlr_deserialize_nondet_accounts"})
    assert "cvlr-solana > 0.6.0" in out
    assert "0.5.1" not in out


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
        # A release read from a commit is labelled with it, and two commits can carry one
        # version: the Soroban lines each pin 0.4.0 from their own branch.
        ("0.4.0+e69d7ac8cb67", "0.4.0+e69d7ac8cb67", True),
        ("0.4.0+e69d7ac8cb67", "0.4.0+f8ffb5cf1dc7", False),
        ("0.4.0+e69d7ac8cb67", "0.4.0", False),
        ("0.4.0", "0.4.0+e69d7ac8cb67", False),
    ],
)
def test_which_releases_a_pin_admits(row, pin, admitted):
    corpus = ApiCorpus(db=object(), pinned={"cvlr-solana": pin})  # type: ignore[arg-type]
    assert corpus.admits(["root", "cvlr-solana", row, "item"]) is admitted
    # A crate the run does not pin is admitted whatever its version.
    assert corpus.admits(["root", "cvlr-asserts", row, "item"])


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


# ---------------------------------------------------------------------------------------------
# one table, every chain: a run is refused the crates it does not build


def test_the_crates_a_run_does_not_build_are_the_rest_of_every_pin():
    """The exclusion is what some generation pins and this run does not. The core's sub-crates
    are on no pin, so they are never excluded; a Soroban run excludes the Solana crates and the
    other way round; the 1.18 Solana line, which pins `cvlr-solana` alone, also excludes the
    stake and token crates it does not build."""
    from composer.spec.cvlr.reference import SOLANA_V1_18, SOLANA_V3, SOROBAN_V25

    def pin(reference):
        return {c.name: c.documented_version for c in reference.crates()}

    assert cvlr_research.excluded_crates(pin(SOROBAN_V25)) == {
        "cvlr-solana", "cvlr-solana-stake", "cvlr-spl-token",
    }
    assert cvlr_research.excluded_crates(pin(SOLANA_V3)) == {"cvlr-soroban", "cvlr-soroban-derive"}
    assert cvlr_research.excluded_crates(pin(SOLANA_V1_18)) == {
        "cvlr-soroban", "cvlr-soroban-derive", "cvlr-solana-stake", "cvlr-spl-token",
    }
    for reference in (SOROBAN_V25, SOLANA_V3, SOLANA_V1_18):
        assert "cvlr-asserts" not in cvlr_research.excluded_crates(pin(reference))
        assert "cvlr" not in cvlr_research.excluded_crates(pin(reference))


def test_a_run_is_refused_the_crates_it_does_not_build():
    """A Soroban author's researcher must not be handed `cvlr-solana` entries as authoritative
    API, nor a Solana one `cvlr-soroban`: the corpus is one table, and the pin alone admits any
    unpinned crate at any version (for the core's sub-crates). The exclusion closes that."""
    from composer.spec.cvlr.reference import SOLANA_V3, SOROBAN_V25

    def corpus(reference):
        pinned = {c.name: c.documented_version for c in reference.crates()}
        return ApiCorpus(  # type: ignore[arg-type]
            db=object(), pinned=pinned, excluded=cvlr_research.excluded_crates(pinned)
        )

    soroban, solana = corpus(SOROBAN_V25), corpus(SOLANA_V3)
    assert not soroban.admits(["CVLR API", "cvlr-solana", "0.6.1", "cvlr_deserialize_nondet_accounts"])
    assert not soroban.admits(["CVLR API", "cvlr-spl-token", "0.5.2", "x"])
    assert soroban.admits(["CVLR API", "cvlr-soroban", "0.4.0+e69d7ac8cb67", "nondet_address"])
    assert not soroban.admits(["CVLR API", "cvlr-soroban", "0.5.0+e9b0abca04b5", "nondet_address"])
    assert not solana.admits(["CVLR API", "cvlr-soroban", "0.4.0+e69d7ac8cb67", "nondet_address"])
    assert not solana.admits(["CVLR API", "cvlr-soroban-derive", "0.5.0+e9b0abca04b5", "rule"])
    assert solana.admits(["CVLR API", "cvlr-solana", "0.6.1", "x"])
    # Shared under the core by both: neither pins it, neither excludes it.
    for run in (soroban, solana):
        assert run.admits(["CVLR API", "cvlr-asserts", "0.6.6", "cvlr_assert!"])
        assert run.admits(["CVLR API", "cvlr", "0.6.6", "Complete public surface"])
        assert run.admits(["CVLR API"])  # a root row carries no crate


def test_corpus_tools_hands_every_corpus_the_pin_and_the_exclusion(monkeypatch):
    """The exclusion is computed once per run, in `corpus_tools`, and reaches the API corpus's
    tools beside the pin; the manual's tools take and ignore both."""
    from composer.spec.cvlr.reference import SOROBAN_V25

    seen: list[tuple[str, dict, frozenset]] = []
    corpora = tuple(
        cvlr_research.CvlrCorpus(
            c.name, c.location, c.chains,
            lambda db, pinned, excluded, name=c.name: (seen.append((name, dict(pinned), excluded)) or ()),
        )
        for c in cvlr_research.CVLR_CORPORA
    )
    monkeypatch.setattr(cvlr_research, "CVLR_CORPORA", corpora)
    monkeypatch.setattr(cvlr_research, "open_rag_db", lambda location, model: object())
    pinned = {c.name: c.documented_version for c in SOROBAN_V25.crates()}

    cvlr_research.corpus_tools(object(), pinned=pinned, chain="soroban")  # type: ignore[arg-type]
    assert seen == [("cvlr_api_kb", pinned, cvlr_research.excluded_crates(pinned))]
