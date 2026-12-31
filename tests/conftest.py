"""
Shared fixtures for composer tool infrastructure tests.
"""


import json
import os
import sys
import re
import uuid
from pathlib import Path

# certora_autosetup.setup.setup_summaries hard-exits at IMPORT time when
# ANTHROPIC_API_KEY is absent, which would crash test collection for any test
# module importing it. The autosetup tests never call the LLM (skip-llm paths),
# so a placeholder satisfies the check without masking a real key.
os.environ.setdefault("ANTHROPIC_API_KEY", "dummy-key-for-tests")
from typing import Any, AsyncIterator, Iterator, Callable, Iterable, TYPE_CHECKING, Sequence
from contextlib import asynccontextmanager
import dataclasses
from dataclasses import dataclass, field
from urllib.parse import urlparse

import numpy as np
import psycopg
import pytest
from pytest import MonkeyPatch
import pytest_asyncio
from numpy import ndarray

from langchain_core.tools import BaseTool
from langchain_core.language_models.fake import FakeListLLM

from psycopg.rows import dict_row
from psycopg.connection_async import AsyncConnection
from psycopg.sql import SQL, Identifier, Literal
from psycopg_pool.pool_async import AsyncConnectionPool as PGAsyncPool

import composer.diagnostics.timing as timing_mod
from composer.llm.bedrock import (
    BACKEND_ENV_VAR,
    MAX_TOKENS_ENV_VAR,
)
from composer.prover.core import ProverFailure, ProverOptions, ProverReport, RunFailed
from composer.rag.db import PostgresRag, RagLocation
from composer.sandbox.config import SandboxConfig
from composer.sandbox.policy import ensure_available
from composer.sandbox.recipes import CARGO_HOME_ENV
from composer.spec.cvlr.entry import build_confinement
from composer.spec.cvlr.reference import ChainReference, CrateRelease, GitCommit
from composer.spec.source.prover import get_prover_tool, in_situ_project, LLM

if TYPE_CHECKING:
    from sentence_transformers import SentenceTransformer
    from testcontainers.postgres import PostgresContainer

try:
    from testcontainers.postgres import PostgresContainer

    _HAS_TESTCONTAINERS = True
except ImportError:
    _HAS_TESTCONTAINERS = False

def _external_pg_url() -> str | None:
    """Admin DSN of an already-running postgres to use INSTEAD of testcontainers.

    Set by the containerized test flow (docs/crucible-demo.md (PR3)) so DB-backed tests
    run inside the crucible container against the compose `postgres` service — no
    docker-in-docker. Must be a superuser DSN (tests CREATE ROLE/DATABASE)."""
    return os.environ.get("COMPOSER_TEST_PG_URL") or None


needs_postgres = pytest.mark.skipif(
    not (_HAS_TESTCONTAINERS or _external_pg_url()),
    reason="no postgres: install testcontainers[postgres] or set COMPOSER_TEST_PG_URL",
)


class _ExternalPostgres:
    """Minimal ``PostgresContainer`` stand-in for an already-running postgres, so
    DB-backed tests run unchanged against the compose `postgres` service. Only the
    surface the tests use is implemented."""

    def __init__(self, url: str) -> None:
        p = urlparse(url)
        self.username = p.username or "postgres"
        self.password = p.password or ""
        self._host = p.hostname or "localhost"
        self._port = p.port or 5432
        self._db = (p.path or "/postgres").lstrip("/") or "postgres"

    def get_connection_url(self, host: str | None = None, driver: str | None = "psycopg2") -> str:
        scheme = "postgresql" if not driver else f"postgresql+{driver}"
        return f"{scheme}://{self.username}:{self.password}@{self._host}:{self._port}/{self._db}"

    def get_container_host_ip(self) -> str:
        return self._host

    def get_exposed_port(self, port: int) -> int:
        return self._port


@pytest.fixture(autouse=True)
def _isolate_run_summary():
    """Keep the run-summary context var from leaking between tests."""
    tok = timing_mod._run_summary.set(None)
    try:
        yield
    finally:
        timing_mod._run_summary.reset(tok)


@pytest.fixture(scope="session", autouse=True)
def _sandbox_cargo_home(tmp_path_factory: pytest.TempPathFactory) -> Iterator[None]:
    """Keep the tests out of the cargo home real runs fetch into."""
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv(CARGO_HOME_ENV, str(tmp_path_factory.mktemp("sandbox-cargo-home")))
        yield


@pytest.fixture(autouse=True)
def _default_llm_backend(monkeypatch: MonkeyPatch) -> None:
    """Run every test on the default (Anthropic API) backend with Bedrock's max_tokens cap
    at its default, whatever the developer's shell exports. A shell set up for Bedrock
    would otherwise route model builders in unrelated tests to Bedrock. Tests of the
    Bedrock backend set these variables themselves."""
    for var in (
        BACKEND_ENV_VAR,
        MAX_TOKENS_ENV_VAR,
    ):
        monkeypatch.delenv(var, raising=False)


# =========================================================================
# Mock embedding model
# =========================================================================

EMBEDDING_DIM = 768

def _random_unit_vector(rng: np.random.RandomState) -> ndarray:
    vec = rng.randn(EMBEDDING_DIM).astype(np.float32)
    vec /= np.linalg.norm(vec)
    return vec


def _perturb(vec: ndarray, rng: np.random.RandomState, epsilon: float = 0.05) -> ndarray:
    """Small perturbation of a unit vector — stays close in cosine distance."""
    noise = rng.randn(EMBEDDING_DIM).astype(np.float32)
    noise /= np.linalg.norm(noise)
    perturbed = vec + epsilon * noise
    perturbed /= np.linalg.norm(perturbed)
    return perturbed


class MockSentenceTransformer:
    """Fake SentenceTransformer that returns pre-registered vectors, falling
    back to deterministic hash-based vectors for unknown text.

    Handles both calling conventions:
    - RAG DB: ``encode_query(str) -> 1-D ndarray``
    - DefaultEmbedder: ``encode_query([str, ...]) -> 2-D ndarray``
    """

    def __init__(self) -> None:
        self._vectors: dict[str, ndarray] = {}

    def register(self, text: str, vector: ndarray) -> None:
        self._vectors[text] = vector

    def _resolve(self, text: str) -> ndarray:
        if text in self._vectors:
            return self._vectors[text]
        import hashlib
        seed = int.from_bytes(hashlib.sha256(text.encode()).digest()[:4])
        rng = np.random.RandomState(seed)
        vec = _random_unit_vector(rng)
        return vec

    def encode_query(self, text: str | list[str], **_: Any) -> ndarray:
        if isinstance(text, list):
            return np.array([self._resolve(t) for t in text])
        return self._resolve(text)

    def encode_document(self, texts: list[str], **_: Any) -> ndarray:
        return np.array([self._resolve(t) for t in texts])

@dataclass
class QnATransformer:
    underlying: MockSentenceTransformer
    rng: np.random.RandomState = field(default_factory=lambda: np.random.RandomState())

    @property
    def as_transformer(self) -> "SentenceTransformer":
        return self.underlying #type: ignore[trust me bro]

    def register(self, doc: str, questions: Sequence[str] = ()):
        answer_doc = _random_unit_vector(self.rng)
        self.underlying.register(doc, answer_doc)
        for q in questions:
            self.underlying.register(q, _perturb(answer_doc, self.rng))

@pytest.fixture(scope="session")
def qna_factory() -> Callable[[], QnATransformer]:
    return lambda: QnATransformer(MockSentenceTransformer())

# =========================================================================
# Testcontainers: Postgres + indexed store
# =========================================================================

import pathlib
import shutil

@dataclass
class ScenarioProvider:
    _test_roots: pathlib.Path
    _work_dir: pathlib.Path

    def by_name(self, nm: str) -> pathlib.Path:
        """Return a private copy of the scenario, made under this test's tmp dir.

        The pipeline runs in-place — it materializes fixed-name spec/conf files
        and dumps artifacts into the scenario directory — so tests sharing the
        checked-in directory race under xdist and pollute the working tree.
        """
        src = self._test_roots / nm
        assert src.is_dir(), f"{nm} is not a valid scenario name"
        dst = self._work_dir / nm
        shutil.copytree(
            src,
            dst,
            ignore=shutil.ignore_patterns(".certora_internal", ".CertoraProverLiteReports", "emv-*"),
        )
        return dst


@pytest.fixture
def scenario_provider(tmp_path: pathlib.Path) -> ScenarioProvider:
    scenario_dir = pathlib.Path(__file__).parent.parent / "test_scenarios"
    return ScenarioProvider(scenario_dir, tmp_path)

def _db_url(pg: "PostgresContainer", database: str) -> str:
    return (
        f"postgresql://{pg.username}:{pg.password}"
        f"@{pg.get_container_host_ip()}:{pg.get_exposed_port(5432)}/{database}"
    )

_RAG_DB = "rag_db"
# DBs that hold pgvector embeddings and need the extension (the store role's DB
# + the RAG DB); checkpoint/memory are plain.
_VECTOR_DBS = ("langgraph_store_db", _RAG_DB)


# graphcore's Postgres memory backend doesn't self-create its schema; this mirrors
# the memories_fs DDL in graphcore/tests/conftest.py (keep in sync if that moves).
_MEMORIES_DDL = """
CREATE TABLE IF NOT EXISTS memories_fs(
    namespace TEXT NOT NULL,
    entry_name TEXT NOT NULL,
    full_path TEXT,
    parent_path TEXT,
    is_directory BOOL NOT NULL,
    contents TEXT,
    FOREIGN KEY(parent_path, namespace) REFERENCES memories_fs(full_path, namespace) ON DELETE CASCADE,
    UNIQUE (namespace, full_path),
    UNIQUE (namespace, parent_path, entry_name),
    CHECK (parent_path is NOT NULL OR (full_path = '/memories' AND is_directory AND entry_name = 'memories')),
    CHECK (parent_path is NULL OR (full_path = concat(parent_path, '/', entry_name))),
    CHECK (contents IS NOT NULL != is_directory)
);
CREATE INDEX IF NOT EXISTS memories_namespace_path ON memories_fs(namespace, full_path text_pattern_ops);
"""

@dataclass
class LanggraphDBSetup:
    rag_db: RagLocation

@pytest_asyncio.fixture(scope="session")
async def langgraph_db() -> AsyncIterator[LanggraphDBSetup | None]:
    if not _HAS_TESTCONTAINERS:
        pytest.skip("No pgcontainers")
    with PostgresContainer("pgvector/pgvector:pg16") as pg_container:
        import composer.workflow.services as services
        admin_url = pg_container.get_connection_url(driver=None)
        with psycopg.connect(admin_url, autocommit=True) as admin:
            for cfg in services._DATABASE_CONFIGS.values():
                admin.execute(SQL("CREATE ROLE {} LOGIN PASSWORD {}").format(
                    Identifier(cfg["user"]), Literal(cfg["password"])))
                admin.execute(SQL("CREATE DATABASE {} OWNER {}").format(
                    Identifier(cfg["database"]), Identifier(cfg["user"])))
            admin.execute(SQL("CREATE DATABASE {}").format(Identifier(_RAG_DB)))
        # pgvector must be installed by a superuser, so do it on the admin connection.
        for db in _VECTOR_DBS:
            with psycopg.connect(_db_url(pg_container, db), autocommit=True) as conn:
                conn.execute("CREATE EXTENSION IF NOT EXISTS vector")

        # The memory backend doesn't self-create its schema (the checkpointer/store do,
        # via .setup()), so create memories_fs as the memory role (its DB owner).
        mem = services._DATABASE_CONFIGS["memory"]
        mem_url = (
            f"postgresql://{mem['user']}:{mem['password']}"
            f"@{pg_container.get_container_host_ip()}:{pg_container.get_exposed_port(5432)}/{mem['database']}"
        )
        with psycopg.connect(mem_url, autocommit=True) as conn:
            conn.execute(_MEMORIES_DDL)

        with MonkeyPatch().context() as mp:
            mp.setenv("CERTORA_AI_COMPOSER_PGHOST", pg_container.get_container_host_ip())
            mp.setenv("CERTORA_AI_COMPOSER_PGPORT", str(pg_container.get_exposed_port(5432)))
            yield LanggraphDBSetup(PostgresRag(_db_url(pg_container, _RAG_DB)))



@pytest.fixture(scope="session")
def pg_container() -> Iterator["PostgresContainer | None"]:
    ext = _external_pg_url()
    if ext:
        yield _ExternalPostgres(ext)  # type: ignore[misc]
        return
    if not _HAS_TESTCONTAINERS:
        yield None
        return
    with PostgresContainer("pgvector/pgvector:pg16") as pg:
        yield pg

@asynccontextmanager
async def get_test_database(pg_container: "PostgresContainer", for_rag: bool = False) -> AsyncIterator[PGAsyncPool | None]:
    uniq_db = "test_store_" + uuid.uuid4().hex[:16]
    admin_url = pg_container.get_connection_url(driver=None)

    with psycopg.connect(admin_url, autocommit=True) as admin:
        admin.execute(SQL("CREATE DATABASE {}").format(Identifier(uniq_db)))

    conn_string = (
        f"postgresql://{pg_container.username}:{pg_container.password}"
        f"@{pg_container.get_container_host_ip()}"
        f":{pg_container.get_exposed_port(5432)}/{uniq_db}"
    )

    res = PGAsyncPool(
        conn_string,
        connection_class=AsyncConnection,
        kwargs={"autocommit": True, "row_factory": dict_row} if not for_rag else {},
    )    
    async with res:
        yield res

    with psycopg.connect(admin_url, autocommit=True) as admin:
        admin.execute(SQL("DROP DATABASE {}").format(Identifier(uniq_db)))


@pytest_asyncio.fixture
async def pg_database_opt(pg_container: "PostgresContainer | None") -> AsyncIterator[PGAsyncPool | None]:
    if pg_container is None:
        yield None
        return
    async with get_test_database(pg_container) as pool:
        yield pool

@pytest_asyncio.fixture(scope="session")
async def session_pg_database(pg_container: "PostgresContainer | None") -> AsyncIterator[PGAsyncPool | None]:
    if pg_container is None:
        yield None
        return
    async with get_test_database(pg_container, for_rag=True) as pool:
        yield pool


@pytest_asyncio.fixture
async def pg_database(pg_database_opt: PGAsyncPool | None) -> AsyncIterator[PGAsyncPool]:
    if not _HAS_TESTCONTAINERS:
        pytest.skip("No pgcontainers")
    assert pg_database_opt is not None
    yield pg_database_opt

type ProverToolResponse = ProverReport | str

#: rule/invariant declarations of a CVL spec — the ground truth the mocked
#: ``declared_rules_list`` derives from the spec text instead of running
#: certoraRun + the typechecker's ``-listRules``.
SPEC_DECL_RE = re.compile(r"^\s*(?:rule|invariant)\s+([A-Za-z_]\w*)", re.MULTILINE)


def conf_of_prover_call(folder: Path, args: list[str]) -> dict:
    """The conf json a prover entry point was invoked with: ``args[0]``, which
    verify_spec passes project-root-relative."""
    conf_path = Path(args[0])
    if not conf_path.is_absolute():
        conf_path = folder / conf_path
    return json.loads(conf_path.read_text())


def spec_of_prover_conf(folder: Path, conf: dict) -> str:
    """The text of the spec a prover conf verifies (its ``verify`` target)."""
    spec_path = Path(conf["verify"].split(":", 1)[1])
    if not spec_path.is_absolute():
        spec_path = folder / spec_path
    return spec_path.read_text()


@dataclass
class ProverCall:
    """One mocked ``run_prover`` invocation: where it ran, its argv, and the conf
    verify_spec wrote for it (snapshotted at call time — the file is unlinked when
    the run context exits)."""
    folder: Path
    args: list[str]
    conf: dict


class ProverMock:
    """Binder over the mocked prover seams: call it with the ``run_prover`` response
    script to get the verify_spec tool; ``calls`` records every mocked run."""

    def __init__(
        self,
        bind: Callable[[Iterable[ProverToolResponse]], BaseTool],
        calls: list[ProverCall],
        bind_buffers: Callable[[dict[str, ProverToolResponse]], list[BaseTool]],
    ) -> None:
        self._bind = bind
        self.calls = calls
        self._bind_buffers = bind_buffers

    def __call__(self, l: Iterable[ProverToolResponse]) -> BaseTool:
        return self._bind(l)

    def buffers(self, responses_by_name: dict[str, ProverToolResponse]) -> list[BaseTool]:
        """The multi-buffer submit_buffer / collect_results tools, wired to return ``responses_by_name``
        keyed by buffer name (jobs run concurrently, so responses can't be order-scripted)."""
        return self._bind_buffers(responses_by_name)


@pytest.fixture
def fake_llm():
    return FakeListLLM(responses=["Foo", "Bar"])

@pytest.fixture
def certora_prover(
    tmp_path,
    fake_llm: LLM,
    monkeypatch
) -> ProverMock:
    response_script : list[ProverToolResponse] | None = None
    response_ptr = 0
    # Per-buffer responses, keyed by buffer name (the multi-buffer submit/collect path). Keyed rather
    # than ordered because buffer jobs run concurrently, so call order is nondeterministic.
    buffer_responses: dict[str, ProverToolResponse] = {}
    calls: list[ProverCall] = []

    def _buffer_of_conf(conf: dict) -> str | None:
        # verify target "Dummy:certora/specs/<name>.spec" -> buffer name (the spec stem).
        return Path(conf["verify"].split(":", 1)[1]).stem

    def _select_rules(resp: ProverToolResponse, conf: dict) -> ProverToolResponse:
        # Mirror the prover's rule selection: keep only the rules the conf's rule/exclude_rule ask for.
        if isinstance(resp, str) or ("rule" not in conf and "exclude_rule" not in conf):
            return resp
        if "rule" in conf:
            keep = lambda rp: rp.rule in set(conf["rule"])
        else:
            keep = lambda rp: rp.rule not in set(conf["exclude_rule"])
        selected = {rp: st for rp, st in resp.raw_rule_status.items() if keep(rp)}
        return dataclasses.replace(resp, raw_rule_status=selected)

    async def mock_declared_rules(folder: Path, args: list[str]) -> list[str]:
        return SPEC_DECL_RE.findall(spec_of_prover_conf(folder, conf_of_prover_call(folder, args)))

    async def mock_prover(
        folder: Path, args: list[str], *rest, **kwargs
    ) -> ProverReport | ProverFailure:
        resp = _scripted(folder, args)
        # A script names a failure by its text; ``run_prover`` returns it typed.
        return RunFailed(resp) if isinstance(resp, str) else resp

    def _scripted(folder: Path, args: list[str]) -> ProverToolResponse:
        conf = conf_of_prover_call(folder, args)
        calls.append(ProverCall(folder=folder, args=list(args), conf=conf))
        if buffer_responses:
            name = _buffer_of_conf(conf)
            assert name in buffer_responses, f"no buffer response for {name!r}"
            # Honour the conf's rule selection, as the real prover does: a rule-striped run reports only
            # its selected rules, so completion has to union several runs.
            return _select_rules(buffer_responses[name], conf)
        assert response_script is not None
        nonlocal response_ptr
        assert response_ptr < len(response_script)
        to_ret = response_script[response_ptr]
        response_ptr += 1
        return to_ret

    monkeypatch.setattr("composer.spec.source.prover.run_prover", mock_prover)
    monkeypatch.setattr("composer.spec.source.prover.declared_rules_list", mock_declared_rules)
    monkeypatch.setattr("composer.spec.source.prover.get_stream_writer", lambda: (
        lambda _: None
    ))

    toolset = get_prover_tool(
        prover_opts=ProverOptions(app="evm"),
        llm=fake_llm,
        main_contract="Dummy",
        project_directory=in_situ_project(str(tmp_path)),
    )

    def bind_tool(l: Iterable[ProverToolResponse]) -> BaseTool:
        nonlocal response_script
        response_script = list(l)
        return toolset.verify_spec

    def bind_buffers(responses_by_name: dict[str, ProverToolResponse]) -> list[BaseTool]:
        buffer_responses.clear()
        buffer_responses.update(responses_by_name)
        return toolset.make_buffer_tools()

    return ProverMock(bind_tool, calls, bind_buffers)


# ---------------------------------------------------------------------------
# Rust ABI payloads (``composer.rustapp.wire`` / ``.descriptor``)
#
# The seam carries no defaults on the side that deserializes: both halves ship together, so an
# absent field is a drifted mirror, not an older wheel. That is right for the ABI and wrong for a
# fixture — a test spelling all fifteen descriptor fields to exercise one of them buries what it is
# testing. These builders stand in for the wheel that would have sent the rest, so what they
# produce is exactly what a real wheel emits. Scaffolding, not tolerance.
# ---------------------------------------------------------------------------

def wire_phase(key: str, label: str, order: int, role: str = "grouping") -> dict[str, Any]:
    """One ``PhaseSpec``. ``role`` defaults to grouping — a phase declaring no step of its own."""
    return {"key": key, "label": label, "order": order, "role": role}


def wire_required_phases() -> list[dict[str, Any]]:
    """The four steps the driver runs itself, which every application must claim. A fresh list, so a
    caller can splice its own phase in without reaching into another test's fixture."""
    return [
        wire_phase("analysis", "A", 0, "analysis"),
        wire_phase("extraction", "E", 1, "extraction"),
        wire_phase("formalization", "F", 2, "formalization"),
        wire_phase("report", "R", 3, "report"),
    ]


def wire_descriptor(**overrides: Any) -> dict[str, Any]:
    """A complete ``AppDescriptor`` payload, with ``overrides`` applied."""
    return {
        "name": "demoprover",
        "header_text": "h",
        "ecosystem": "evm",
        "backend_tag": "prover",
        "backend_guidance": "g",
        "analysis_key": "k",
        "phases": wire_required_phases(),
        "args": [],
        "rag_db_default": None,
        "event_kinds": [],
        "artifact_layout": {
            "deliverable_dir": "d", "internal_dir": "i", "report_dir": "r", "artifact_dir": "a",
            "artifact_prefix": "p", "artifact_extension": "rs", "property_suffix": "s",
        },
        "deliverable_mode": {"mode": "per_component"},
        "serialize_toolchain": False,
        "confine_by_default": False,
        "component_noun": None,
        "check_noun": None,
        "evidence_kinds": ["build_failure", "check_output", "counterexample", "reasoned"],
        **overrides,
    }


def wire_check(prop: str, name: str, target: str | None = None) -> dict[str, Any]:
    """One check (``Check``); ``target`` null means the check is its own validation target."""
    return {"property": prop, "name": name, "target": target}


def wire_verdict(outcome: str, **overrides: Any) -> dict[str, Any]:
    """One ``Verdict`` — every diagnostic field null unless ``overrides`` says otherwise."""
    return {
        "outcome": outcome, "line": None, "duration_seconds": None,
        "unit_file": None, "detail": None, **overrides,
    }


def wire_prompt(instruction: str, system: str | None = None) -> dict[str, Any]:
    """One authoring ``Prompt``."""
    return {"instruction": instruction, "system": system}


def wire_workspace_prep(**overrides: Any) -> dict[str, Any]:
    """A ``WorkspacePrep`` plan that asks for nothing, plus ``overrides``."""
    return {"files": {}, "toolchain_request": {}, **overrides}


@pytest_asyncio.fixture
async def cvlr_confinement() -> SandboxConfig:
    """The command sandbox a CVLR gate builds under — production's, not the library default.

    Both CVLR gates used to take ``SandboxConfig.from_env()``, whose default is ``none``, so every
    run of them compiled the target's ``build.rs`` and proc-macros unconfined while
    ``docs/cvlr-backend-plan.md`` §3 item 3 says production does not. Worse, that is the one
    configuration a gate must not have quietly: a policy exercised only in production is a policy
    nobody has tested, and the two defects the first confined Anchor runs found (§7.8.4) were
    both invisible to an unconfined gate.

    So this is :func:`composer.spec.cvlr.entry.build_confinement` — confined unless
    ``COMPOSER_SANDBOX_PROVIDER`` says otherwise — and a provider that cannot confine *here* fails
    the test with its reason rather than degrading. Opting out stays possible, because the
    passthrough provider is the documented carve-out for a machine without Landlock; what is no
    longer possible is opting out by not thinking about it.
    """
    sandbox = build_confinement()
    if sandbox.enabled:
        await ensure_available(sandbox.resolve_provider())
    else:
        print("builds are UNCONFINED (COMPOSER_SANDBOX_PROVIDER=none)", file=sys.stderr)
    return sandbox


#: The commit ``cvlr-solana`` 0.5.1 was released from, on ``Certora/cvlr-solana``'s main branch.
CVLR_SOLANA_0_5_1_COMMIT = GitCommit(
    repo="https://github.com/Certora/cvlr-solana.git",
    rev="2e53877a4d9ffb10aff5dc21829fd073f00333a6",
)


def read_from_commit(reference: ChainReference, commit: GitCommit) -> ChainReference:
    """``reference`` with its chain crate and program models unpublished, read from ``commit``.

    For the tests of the git-commit path, which should not depend on whether any release the
    shipping reference sets pin is unpublished at the moment.
    """
    assert isinstance(reference.binding, CrateRelease)
    return dataclasses.replace(
        reference,
        binding=dataclasses.replace(reference.binding, commit=commit),
        models=tuple(
            dataclasses.replace(m, release=dataclasses.replace(m.release, commit=commit))
            for m in reference.models
        ),
    )
