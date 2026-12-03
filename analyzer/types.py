from typing import Annotated, Protocol, Literal
from dataclasses import dataclass

from composer.input.types import Arg, ModelOptions, LanggraphOptions
from composer.rag.db import CVL_CORPUS

Ecosystem = Literal["evm", "soroban", "move", "solana"]

class AnalyzerRAGDBOptions(Protocol):
    """The analyzer's ``--rag-db``. Unlike :class:`composer.input.types.RAGDBOptions` it stays a
    string, because library callers of :func:`analyzer.analyze_with_calltraces` pass one; the
    analyzer parses it where it opens the corpus."""
    rag_db: Annotated[str, Arg(
        help="CVL manual corpus for manual search: a PostgreSQL connection URI or a corpus file path",
        default=str(CVL_CORPUS.path),
    )]

class AnalysisArgs(ModelOptions, LanggraphOptions, AnalyzerRAGDBOptions, Protocol):
    folder: str
    rule: str
    method: str | None
    quiet: bool
    ecosystem: Ecosystem

@dataclass
class AnalysisArgsD():
    folder: str
    rule: str
    quiet: bool
    recursion_limit: int
    thinking_tokens: int
    tokens: int
    ecosystem: Ecosystem
    model: str
    rag_db: str
    model: str
    interleaved_thinking: bool = True
    method: str | None = None
    thread_id: str | None = None
    checkpoint_id: str | None = None
    memory_tool: bool = False

def __typechecker_stub(s: AnalysisArgs):
    pass

def __typechecker_sanity(s: AnalysisArgsD):
    __typechecker_stub(s)
