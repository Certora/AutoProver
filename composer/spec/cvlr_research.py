"""CVLR research sub-agent: answers questions about CVLR out of the two corpora.

The peer of :mod:`composer.spec.cvl_research`, and deliberately close to it — divergence between
two agents doing the same job costs review attention that neither earns. What differs is the two
things CVLR has that CVL does not.

**Two corpora, and an ordering between them.** ``cvlr_api_kb`` is generated from the CVLR crates'
rustdoc, and every doc-comment example it presents as Rust was type-checked against the pinned
crates (the rest are labelled as not compiled); ``cvlr_kb`` is the Solana Prover manual,
hand-written and allowed to lag. A retrieval hit carries no provenance, so the ordering cannot live
in the rows — it lives in this agent, which holds both tool sets and is told which wins. That is what the source mount
used to do by being the code (``docs/cvlr-api-docs-plan.md`` §5).

**Nothing run-specific reaches it.** The version pin (§2) means the corpus describes exactly the
releases the build resolves, and ``--withhold-crate`` is a statement about the *target* rather than
about what CVLR this run may know (§2.3). So the researcher takes no per-run input beyond the
question — which is the precondition for the cross-run answer cache, and the cache is not optional:
the live run's tool census recorded 50 crate-source calls in a single run, and each one of those
becomes a sub-agent invocation unless it is answered from the index.
"""

from collections.abc import Callable, Iterable, Mapping
from typing import TYPE_CHECKING, Any, NotRequired, TypedDict, override

from dataclasses import dataclass
import hashlib
import logging

from langchain_core.tools import BaseTool
from langgraph.graph import MessagesState
from langgraph.graph.state import CompiledStateGraph
from langgraph.store.base import BaseStore
from pydantic import BaseModel, Field

from graphcore.graph import Builder, FlowInput
from graphcore.tools.schemas import WithInjectedId

from composer.kb.kb_context import with_cvlr_facts
from composer.rag.db import CVLR_API_CORPUS, CVLR_CORPUS, ComposerRAGDB, SqliteRag, open_rag_db
from composer.spec.agent_index import (
    AgentIndex,
    AgentIndexConfig,
    IndexedTool,
    RetrieveDocumentTool,
)
from composer.spec.cvlr.reference import CrateRelease, every_pinned_crate
from composer.spec.gen_types import TypedTemplate
from composer.spec.graph_builder import bind_standard, run_to_completion
from composer.spec.service_host import ModelProvider
from composer.spec.util import uniq_thread_id
from composer.tools import cvlr_api_rag, cvlr_rag
from composer.tools.thinking import RoughDraftState, get_rough_draft_tools
from composer.ui.tool_display import CommonTools, tool_display_of

if TYPE_CHECKING:
    from sentence_transformers import SentenceTransformer

_log = logging.getLogger(__name__)


@dataclass(frozen=True)
class CvlrCorpus:
    """One of the two corpora the researcher searches: where it lives and the tools over it."""

    name: str
    location: SqliteRag
    #: The chains whose runs search it. The manual is Solana prose, hand-written against the
    #: Solana Prover, and a Soroban run that searched it would take Solana idiom for authority.
    #: The API corpus is generated from every chain's and every platform generation's crates,
    #: and shows a run only the releases it builds (the pin) and nothing of the crates it does
    #: not (the exclusion), so it serves every chain.
    chains: frozenset[str]
    #: Given the run's pinned releases, crate to release label, and the crates the run does not
    #: build (:func:`excluded_crates`). The manual is not versioned and ignores both.
    tools: Callable[[ComposerRAGDB, Mapping[str, str], frozenset[str]], Iterable[BaseTool]]


#: Both corpora, opened by their locations rather than resolved by a registered name. The
#: researcher takes every corpus that serves the run's chain or none at all: the chain picks
#: statically, nothing configures one at run time, and no wheel declares either.
CVLR_CORPORA: tuple[CvlrCorpus, ...] = (
    CvlrCorpus(
        "cvlr_kb",
        CVLR_CORPUS,
        frozenset({"solana"}),
        lambda db, _pinned, _excluded: cvlr_rag.get_tools(db),
    ),
    CvlrCorpus(
        "cvlr_api_kb",
        CVLR_API_CORPUS,
        frozenset({"solana", "soroban"}),
        cvlr_api_rag.get_tools,
    ),
)


def excluded_crates(pinned: Mapping[str, str]) -> frozenset[str]:
    """The crates the API corpus holds that a run with this pin does not build.

    The corpus is one table for every chain, and a run pins only its own generation's crates, so
    every other crate some generation pins (:func:`~composer.spec.cvlr.reference.every_pinned_crate`)
    is another chain's or another generation's: ``cvlr-solana`` to a Soroban run, ``cvlr-soroban``
    to a Solana run, ``cvlr-spl-token`` to a ``solana-program`` 1.18 run. The pin alone cannot
    refuse them, since it admits an unpinned crate at any version for the core's sub-crates, which
    no generation pins and every run resolves.
    """
    return every_pinned_crate() - frozenset(pinned)


def corpus_tools(
    model: "SentenceTransformer", *, pinned: Mapping[str, str], chain: str
) -> tuple[BaseTool, ...]:
    """The search tools over the CVLR corpora that serve ``chain``, querying with ``model``.

    ``pinned`` maps each CVLR crate the run builds to its release label. The API corpus holds every
    chain's and every platform generation's releases and shows only these, or an earlier patch
    release of one, and nothing of the crates the run does not build
    (:class:`composer.tools.cvlr_api_rag.ApiCorpus`, :func:`excluded_crates`). The manual is
    Solana-only, so a Soroban run gets no tools over it rather than searching another chain's
    methodology.

    A corpus that cannot be opened contributes no tools rather than failing the run: search is an
    aid, and what is load-bearing is in the bundle. A corpus is opened at each search, so an
    unusable corpus file surfaces at the first search rather than here.
    """
    tools: list[BaseTool] = []
    excluded = excluded_crates(pinned)
    for corpus in CVLR_CORPORA:
        if chain not in corpus.chains:
            _log.info("CVLR corpus %s does not serve %s runs; searching without it",
                      corpus.name, chain)
            continue
        try:
            tools.extend(corpus.tools(open_rag_db(corpus.location, model), pinned, excluded))
        except Exception as e:  # noqa: BLE001 — a search aid must never fail a run
            _log.warning("CVLR corpus %s unavailable (%s); searching without it", corpus.name, e)
    return tuple(tools)

#: Where cached answers live. Shared across runs on purpose: the pin and §2.3 together mean an
#: answer about CVLR is a fact about the pinned release, not about the run that asked.
DEFAULT_CVLR_AGENT_INDEX_NS: tuple[str, ...] = ("cvlr_research", "cached")


def research_cache_ns(crates: Iterable[CrateRelease]) -> tuple[str, ...]:
    """The cache namespace for answers about these releases.

    A build supports more than one platform generation, and an answer about one generation's
    releases is not a fact about the other's, so the releases are part of the key. A commit is part
    of a release's identity while it is unpublished: the release it stands in for has not been cut.
    """
    pins = sorted(
        f"{c.name}={c.version}" + (f"@{c.commit.rev}" if c.commit else "")
        for c in crates
    )
    return (*DEFAULT_CVLR_AGENT_INDEX_NS, hashlib.sha256("|".join(pins).encode()).hexdigest())

CVLR_RESEARCH_BASE_DOC = (
    "Delegate a question about CVLR — the Rust specification language the Certora Solana Prover "
    "checks — to a research sub-agent. It searches the generated CVLR API reference and the CVLR "
    "manual, then delivers one synthesized answer.\n\n"
    "Use it for what exists and how to write it: whether a helper exists, what its exact "
    "signature is, which crate defines it, what a macro takes, how to express something in a "
    "rule. It reads the CVLR crates' own documentation, so it is a better authority on the "
    "language than your recollection of it.\n\n"
    "It knows nothing about the program under verification and nothing about your other tools — "
    "ask it about CVLR only. An answer of 'I could not establish that' is a real answer: it means "
    "the corpus does not support the claim, not that the question should be retried."
)


class CvlrResearchSysParams(TypedDict):
    """What the system prompt renders.

    ``context_instructions`` is the index's own preamble, present only when the researcher is
    indexed — which it always is here, but the template fuzzer constructs both, so the parameter
    is declared rather than assumed.
    """

    context_instructions: str | None


_ResearchSys = TypedTemplate[CvlrResearchSysParams]("cvlr_research_system_prompt.j2")


class _CvlrResearchInput(FlowInput, RoughDraftState):
    pass


class _CvlrResearchST(MessagesState, RoughDraftState):
    result: NotRequired[str]


_CompiledResearchGraph = CompiledStateGraph[_CvlrResearchST, None, _CvlrResearchInput, Any]


def _wrote_draft(s: _CvlrResearchST, _: object) -> str | None:
    """A draft before delivering, which is what keeps the answer grounded.

    The failure this prevents is the one the corpus exists to prevent: an answer assembled from
    recall that happens to read like a retrieval result.
    """
    if not s.get("drafted"):
        return "You must write a rough draft before delivering your answer"
    return None


def _build_research_graph(
    builder: Builder[None, None, None],
    corpus_tools: tuple[BaseTool, ...],
    with_index: bool,
) -> _CompiledResearchGraph:
    sys_templ = _ResearchSys.bind(
        CvlrResearchSysParams(
            context_instructions=AgentIndex.WITH_INDEX_SYS_COMMON if with_index else None
        )
    )
    return (
        bind_standard(builder, _CvlrResearchST, "Your research findings", validator=_wrote_draft)
        .with_input(_CvlrResearchInput)
        .with_tools(corpus_tools)
        .with_tools(get_rough_draft_tools(_CvlrResearchST))
        .inject(lambda g: sys_templ.render_to(g.with_sys_prompt_template))
        .with_initial_prompt(with_cvlr_facts("Answer the following question"))
        .compile_async()
    )


class CvlrResearchSchemaBase(BaseModel):
    question: str = Field(
        description="A specific question about CVLR. "
        "Good: 'What is the signature of cvlr_deserialize_nondet_accounts?' "
        "Good: 'How do I give an account field a nondeterministic value?' "
        "Good: 'Does cvlr-mathint have an unsigned max helper?' "
        "Bad: 'How does the withdraw handler work?' (that is about the program, not about CVLR)"
    )


@dataclass(frozen=True)
class _Researcher:
    """The compiled graph plus how a call into it is run."""

    graph: _CompiledResearchGraph
    recursion_limit: int

    async def answer(self, question: str, context: list[str], within_tool: str | None) -> str:
        state = await run_to_completion(
            graph=self.graph,
            context=None,
            description="CVLR research",
            thread_id=uniq_thread_id("cvlr-research"),
            recursion_limit=self.recursion_limit,
            input=_CvlrResearchInput(input=[question, *context], drafted=False, memory=None),
            within_tool=within_tool,
        )
        assert "result" in state
        return state["result"]


def cvlr_research_tools(
    models: ModelProvider,
    corpus_tools: tuple[BaseTool, ...],
    store: BaseStore,
    *,
    recursion_limit: int,
    index_config: AgentIndexConfig,
    doc: str = CVLR_RESEARCH_BASE_DOC,
) -> tuple[BaseTool, ...]:
    """The researcher and its document-ref companion, ready to bind onto an agent.

    Indexed from the start, where CVL's equivalent treats that as optional. The author asks the
    same API questions across units, across rounds and from the judge, and every one of them is
    otherwise a fresh sub-agent invocation — the traffic this replaces was a local grep.

    Runs on the lite tier, as CVL's does: this is a retrieval-and-synthesis job over a corpus that
    already holds the answer, not a reasoning one.
    """
    index = AgentIndex(store=store, config=index_config)
    researcher = _Researcher(
        graph=_build_research_graph(models.builder_lite(), corpus_tools, with_index=True),
        recursion_limit=recursion_limit,
    )

    @tool_display_of(CommonTools.cvlr_research)
    class CvlrResearcher(CvlrResearchSchemaBase, IndexedTool[AgentIndex], WithInjectedId):
        __doc__ = doc

        @override
        def get_question(self) -> str:
            return self.question

        @override
        async def answer_question(self, context: list[str]) -> str:
            return await researcher.answer(self.question, context, self.tool_call_id)

    return (
        CvlrResearcher.bind(index).as_tool("cvlr_research"),
        RetrieveDocumentTool.bind(index).as_tool("cvlr_document_ref"),
    )
