"""
Workflow context, services protocol, builder type aliases, and cache infrastructure.

Ported from composer/spec/context.py on the jtoman/auto-prover branch.
WorkspaceContext has been factored into WorkflowContext: workflow-specific data
(project root, contract name, etc.) is no longer part of the context and must
be passed explicitly to agents that need it.
"""

from graphcore.tools.vfs import GlobalExcludeArg
from dataclasses import dataclass
from typing import Annotated, Callable, overload, Awaitable

from pydantic import BaseModel, ValidationError

from langgraph.store.base import BaseStore
from langchain_core.tools import BaseTool

from graphcore.graph import Builder

from composer.input.files import Document
from composer.io.mnemonic_store import assign_mnemonic
from composer.core.user import user_data_ns
from composer.spec.types import SourceIdentifier
from composer.diagnostics.budget import budget_pressure


# ---------------------------------------------------------------------------
# Workflow input types
# ---------------------------------------------------------------------------

@dataclass
class SystemDoc:
    """Input when only a design document is available (natspec)."""
    content: Document


@dataclass(frozen=True)
class MainTarget:
    """One main entity of a run, on any chain: a contract on EVM and Soroban, a program on Solana.

    ``identifier`` is its source identifier (a Solidity identifier on EVM, the program's crate
    identifier on Solana), the ``<Name>`` half of a ``path:Name`` CLI argument;
    ``relative_path`` is the file that declares it (the ``.sol`` file, or the crate root),
    relative to the project root.
    """
    identifier: SourceIdentifier
    relative_path: str


class SeveralMainsError(ValueError):
    """Raised where a run of several main entities reaches code that handles only one."""


@dataclass
class SourceFields:
    """Input when source code is also available (source_spec).

    ``mains`` are the run's main entities, at least one and each once. Most run modes handle
    exactly one; ``contract_name`` and ``relative_path`` give that one and raise
    :class:`SeveralMainsError` in a run of several.
    """
    project_root: str
    mains: tuple[MainTarget, ...]
    forbidden_read: GlobalExcludeArg

    def __post_init__(self) -> None:
        if not self.mains:
            raise ValueError("a run names at least one main entity")
        ids = [m.identifier for m in self.mains]
        if len(set(ids)) != len(ids):
            raise ValueError(f"a run names a main entity more than once: {ids}")

    @property
    def main(self) -> MainTarget:
        """The run's one main entity.

        Raises:
            SeveralMainsError: If the run has several.
        """
        if len(self.mains) != 1:
            raise SeveralMainsError(
                f"this step handles one main entity, and the run has {len(self.mains)}: "
                f"{', '.join(m.identifier for m in self.mains)}"
            )
        return self.mains[0]

    @property
    def contract_name(self) -> SourceIdentifier:
        """The identifier of the run's one main entity (see :attr:`main`)."""
        return self.main.identifier

    @property
    def relative_path(self) -> str:
        """The file of the run's one main entity (see :attr:`main`)."""
        return self.main.relative_path

@dataclass
class SourceCode(SourceFields):
    """Input when source code is available (source_spec).

    ``content`` is the design document if one was supplied or discovered, or
    ``None`` for a source-only run. When no design doc exists the pipeline
    degrades gracefully: component analysis derives the breakdown from source
    alone (see ``run_component_analysis``), which is the sole consumer of the
    doc on the source/prover path. Kept separate from ``SystemDoc`` — whose
    ``content`` is always present — so the natspec-only mode keeps its invariant.
    """
    content: Document | None

# ---------------------------------------------------------------------------
# Services protocol
# ---------------------------------------------------------------------------

type MemoryFactory = Callable[[str], BaseTool]
type WorkflowServices = MemoryFactory

# ---------------------------------------------------------------------------
# Builder phantom markers and type aliases
# ---------------------------------------------------------------------------

class SOURCE_TOOLS:
    """Builder has fs_tools bound (source code file access)."""

class CVL_TOOLS:
    """Builder has cvl_manual_tools bound (CVL manual RAG search)."""

type SourceBuilder = Annotated[Builder[None, None, None], SOURCE_TOOLS]
type CVLOnlyBuilder = Annotated[Builder[None, None, None], CVL_TOOLS]


type PlainBuilder = Builder[None, None, None]


# ---------------------------------------------------------------------------
# Cache hierarchy types
# ---------------------------------------------------------------------------

type CacheTypes = None | BaseModel | Marker

MNEMONIC_KEYS = ("thread_mnemonics",)


class CacheKey[Parent, Curr]:
    """Names one step's cache entry, and the child context that writes it.

    ``survives_budget_pressure`` marks a key whose value is a *resume buffer* rather than a
    result. ``cache_put`` otherwise drops writes made under budget pressure, because rushed
    output should not be handed to a later run as though it were finished — right for a
    result, and exactly backwards for a buffer, whose only job is to carry unfinished work
    across the cut that produced it.
    """

    def __init__(self, key: str, *, survives_budget_pressure: bool = False):
        self.key = key
        self.survives_budget_pressure = survives_budget_pressure

    def __str__(self) -> str:
        return self.key


# Phantom marker types for the cache hierarchy.
class Properties:
    """Grouping step for property-level analysis."""

class ComponentGroup:
    """A single application component under analysis."""

class CVLJudge:
    """CVL property feedback judge step."""

class FoundryJudge:
    """Foundry test feedback judge step."""

class CVLGeneration:
    """Abstraction for the CVL generation pipeline."""

class FoundryGeneration:
    """Abstraction for the foundry test-generation pipeline."""

class CvlrJudge:
    """CVLR harness feedback judge step."""

class CvlrGeneration:
    """Abstraction for the CVLR harness-generation pipeline."""

class Contract:
    """An individual contract"""

type Abstraction = CVLGeneration | FoundryGeneration | CvlrGeneration

class EditorAgent:
    """editor for a single property"""

class EditorJudge:
    """judge for the editor"""


type Marker = (
    Properties | ComponentGroup
    | CVLJudge | FoundryJudge | CvlrJudge | Abstraction | Contract | EditorAgent | EditorJudge
)

# ---------------------------------------------------------------------------
# WorkflowContext
# ---------------------------------------------------------------------------

@dataclass
class WorkflowContext[K]:
    """
    Manages thread IDs, memory namespaces, and caching for workflows.

    Unlike the original WorkspaceContext, this does NOT hold workflow-specific
    data (project root, contract name, etc.). That data should be passed
    explicitly to agents that need it.

    - thread_id: Root for LangGraph checkpointing (sub-workflows derive from this)
    - memory_namespace: String namespace for persistent memory (memory_tool)
    - cache_namespace: Tuple namespace for store caching (None = no caching)
    - recursion_limit: LangGraph recursion limit applied to every sub-workflow
      run launched through this context
    """
    _services: WorkflowServices
    thread_id: str
    memory_namespace: str
    cache_namespace: tuple[str, ...] | None
    _store: BaseStore
    recursion_limit: int
    #: From the :class:`CacheKey` this context was derived through; see its docstring.
    _keep_under_pressure: bool = False

    def abstract[T: Abstraction](self, ty: type[T]) -> "WorkflowContext[T]":
        return self  # type: ignore[return-value]

    @staticmethod
    def create(
        services: WorkflowServices,
        thread_id: str,
        store: BaseStore,
        recursion_limit: int,
        memory_namespace: str | None = None,
        cache_namespace: tuple[str, ...] | None | str = None,
    ) -> "WorkflowContext[None]":
        cache_ns: tuple[str, ...] | None
        if isinstance(cache_namespace, str):
            cache_ns = (cache_namespace,)
        else:
            cache_ns = cache_namespace
        return WorkflowContext(
            _services=services,
            thread_id=thread_id,
            memory_namespace=memory_namespace or thread_id,
            cache_namespace=cache_ns,
            _store=store,
            recursion_limit=recursion_limit,
        )
    
    @overload
    def child[NXT](self, name_key: CacheKey[K, NXT]) -> "WorkflowContext[NXT]":
        ...

    @overload
    def child[NXT](self, name_key: CacheKey[K, NXT], tag: dict) -> Awaitable["WorkflowContext[NXT]"]:
        ...

    def _child_pure[NXT](
        self, name_key: CacheKey[K, NXT],
    ) -> tuple["WorkflowContext[NXT]", tuple[str, ...] | None]:
        name = name_key.key
        child_cache_ns = (*self.cache_namespace, name) if self.cache_namespace else None
        return (WorkflowContext(
            _services=self._services,
            thread_id=f"{self.thread_id}-{name}",
            memory_namespace=f"{self.memory_namespace}-{name}",
            cache_namespace=child_cache_ns,
            _store=self._store,
            recursion_limit=self.recursion_limit,
            _keep_under_pressure=name_key.survives_budget_pressure,
        ), child_cache_ns)

    async def _child_async[NXT](
        self, name_key: CacheKey[K, NXT], tag: dict
    ) -> "WorkflowContext[NXT]":
        (nxt, cache_key) = self._child_pure(name_key)
        if cache_key is not None:
            await self._store.aput(cache_key, "_desc", tag)
        return nxt
        
    def _child_sync[NXT](
        self, name_key: CacheKey[K, NXT]
    ) -> "WorkflowContext[NXT]":
        return self._child_pure(name_key)[0]

    def child[NXT](self, name_key: CacheKey[K, NXT], tag: dict | None = None) -> "WorkflowContext[NXT] | Awaitable[WorkflowContext[NXT]]":
        """Create a child context with derived namespaces."""
        if tag is None:
            return self._child_sync(name_key)
        else:
            return self._child_async(name_key, tag)

    async def cache_get(self, ty: type[K]) -> K | None:
        """Get a typed value from the cache. Returns None if caching disabled or not found."""
        if not issubclass(ty, BaseModel):
            raise ValueError(f"Cannot use cache with non-basemodel keys {ty}")
        if self.cache_namespace is None:
            return None
        if len(self.cache_namespace) < 1:
            raise ValueError("Cache prefix too small")
        full_key = self.cache_namespace[:-1]
        result = await self._store.aget(full_key, self.cache_namespace[-1])
        if result is None:
            return None
        try:
            return ty.model_validate(result.value)
        except ValidationError:
            await self._store.adelete(full_key, self.cache_namespace[-1])
            return None

    async def cache_put(self, value: K) -> None:
        """Put a typed value in the cache. No-op if caching disabled."""
        if budget_pressure() and not self._keep_under_pressure:
            # refuse to cache anything produced under budget pressure
            # It's likely incomplete or "rushed", and a future run with more money
            # should try again
            return None
        if not isinstance(value, BaseModel):
            raise ValueError("Caching not allowed for non-basemodel keys")
        if self.cache_namespace is None:
            return
        if len(self.cache_namespace) < 1:
            raise ValueError("Cache prefix too small")
        full_key = self.cache_namespace[:-1]
        await self._store.aput(full_key, self.cache_namespace[-1], value.model_dump())

    def get_memory_tool(self) -> BaseTool:
        """Get a memory tool for this context's memory namespace."""
        return self._services(self.memory_namespace)
    
    async def thread_and_mnemonic(self) -> tuple[str, str]:
        tid = self.thread_id
        mnem = await assign_mnemonic(tid, self._store, user_data_ns() + MNEMONIC_KEYS)
        return (tid, mnem)
