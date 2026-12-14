"""Unit tests for cloud_results' fetch retry: re-fetch a *completed* job, never re-prove."""

import asyncio
import base64
import json
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

import composer.prover.cloud as cloud
from prover_output_utility.exceptions import JobNotFoundError
from yarl import URL


class _FakeAPI:
    """Stand-in for the POU results client whose fetch fails ``fail_times`` times, then succeeds."""

    def __init__(self, fail_times: int, files: list[str]):
        self.fail_times = fail_times
        self.files = files
        self.calls = 0

    def fetch_sources_and_treeview_files(self, job_id: str, dest: Path) -> None:
        self.calls += 1
        if self.calls <= self.fail_times:
            # a mid-transfer reset can leave a partial file behind
            (Path(dest) / f"partial_{self.calls}.txt").write_text("x")
            raise ConnectionResetError("Connection reset by peer")
        for name in self.files:
            (Path(dest) / name).write_text("ok")


@pytest.fixture(autouse=True)
def _no_backoff_wait(monkeypatch):
    # keep the test instant — exercise the retry loop, not the clock
    monkeypatch.setattr(cloud, "_FETCH_BACKOFF_BASE_S", 0.0)


def _fetch(fake: _FakeAPI, dest: Path, monkeypatch) -> None:
    monkeypatch.setattr(cloud, "_results_api", lambda: fake)
    asyncio.run(cloud._fetch_results("deadbeefcafebabe", dest))


def test_succeeds_after_transient_failures(tmp_path, monkeypatch):
    fake = _FakeAPI(fail_times=2, files=["a.json", "b.json"])
    _fetch(fake, tmp_path, monkeypatch)
    assert fake.calls == 3  # 2 transient failures, then success — the finished job is only re-read
    # each failed attempt's partial write was cleared before the next; only the good set remains
    assert {p.name for p in tmp_path.iterdir()} == {"a.json", "b.json"}


def test_gives_up_after_max_attempts(tmp_path, monkeypatch):
    fake = _FakeAPI(fail_times=99, files=["a.json"])
    with pytest.raises(ConnectionResetError):
        _fetch(fake, tmp_path, monkeypatch)
    assert fake.calls == cloud._FETCH_MAX_ATTEMPTS  # capped — it never loops forever


class _PermanentFailAPI:
    """A POU client whose fetch always raises a permanent error — retrying cannot change it."""

    def __init__(self):
        self.calls = 0

    def fetch_sources_and_treeview_files(self, job_id: str, dest: Path) -> None:
        self.calls += 1
        raise JobNotFoundError("no such job")


def test_permanent_error_is_not_retried(tmp_path, monkeypatch):
    fake = _PermanentFailAPI()
    monkeypatch.setattr(cloud, "_results_api", lambda: fake)
    with pytest.raises(JobNotFoundError):
        asyncio.run(cloud._fetch_results("deadbeefcafebabe", tmp_path))
    assert fake.calls == 1  # surfaced at once — no backoff spent re-failing identically


# Synthetic, non-sensitive placeholders. Not a real job id, user or key.
_USER = "12345"
_JOB = "deadbeefcafebabedeadbeefcafebabe"
_KEY = "0000000000000000000000000000000000000000"
_UUID = "deadbeef-cafe-babe-dead-beefcafebabe"


@pytest.mark.parametrize("index", ["output", "jobStatus"])
@pytest.mark.parametrize("query", [f"?anonymousKey={_KEY}", ""])
def test_parse_cloud_link_legacy(index, query):
    assert cloud.parse_cloud_link(f"https://prover.certora.com/{index}/{_USER}/{_JOB}{query}") == _JOB


@pytest.mark.parametrize("suffix", ["", "/report"])
def test_parse_cloud_link_app(suffix):
    link = f"https://app.certora.com/orgs/acme/jobs/{_UUID.upper()}{suffix}"
    assert cloud.parse_cloud_link(link) == _JOB


@pytest.mark.parametrize("path", [
    f"weird/{_USER}/{_JOB}",
    f"orgs/acme/jobs/{_UUID}/other",
    "orgs/acme/jobs/not-a-uuid",
])
def test_parse_cloud_link_rejects_unknown_path(path):
    with pytest.raises(ValueError, match="Unexpected cloud link format"):
        cloud.parse_cloud_link(f"https://prover.certora.com/{path}")


class _FakeResponse:
    def __init__(self, data: dict):
        self.data = data

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    def raise_for_status(self) -> None:
        pass

    async def json(self) -> dict:
        return self.data


class _FakeSession:
    """Stand-in for ``aiohttp.ClientSession`` that returns one job state per GET."""

    states: list[dict] = []
    urls: list[str] = []
    created: list["_FakeSession"] = []

    def __init__(self, headers=None, middlewares=()):
        self.headers = headers or {}
        self.middlewares = middlewares
        self.closed = False
        type(self).created.append(self)

    async def close(self) -> None:
        self.closed = True

    def get(self, url, headers=None, timeout=None):
        type(self).urls.append(str(url))
        return _FakeResponse(type(self).states.pop(0))


@pytest.fixture
def fake_session(monkeypatch):
    monkeypatch.setattr(cloud.aiohttp, "ClientSession", _FakeSession)
    monkeypatch.setattr(cloud, "default_api_base_url", lambda: "https://data.example")
    monkeypatch.setattr(cloud, "_session", None)
    monkeypatch.setattr(cloud, "_session_loop", None)
    monkeypatch.setattr(cloud, "_oidc_token", None)
    monkeypatch.delenv(cloud.GITHUB_OIDC_ENV_VAR, raising=False)
    _FakeSession.urls = []
    _FakeSession.created = []
    return _FakeSession


def test_poll_job_sends_the_api_key_until_terminal(monkeypatch, fake_session):
    monkeypatch.setenv("CERTORAKEY", "secret-key")
    done = {"job_status": "SUCCEEDED", "start_time": "2026-01-01T00:00:00", "finish_time": "2026-01-01T00:01:00"}
    fake_session.states = [{"job_status": "RUNNING"}, done]
    seen: list[str] = []

    async def on_status(status: str) -> None:
        seen.append(status)

    result = asyncio.run(cloud.poll_job(_JOB, timeout=5, interval=0, on_status=on_status))

    assert result == done
    assert seen == ["RUNNING", "SUCCEEDED"]
    assert fake_session.urls == [f"https://data.example/v1/domain/jobs/{_JOB}"] * 2
    assert len(fake_session.created) == 1  # both polls of the job share one session
    assert asyncio.run(_authorization(fake_session.created[0], "https://data.example/x")) == "Bearer secret-key"
    assert "anonymousKey" not in fake_session.urls[0]


def test_poll_job_without_the_api_key_raises_before_any_request(monkeypatch, fake_session):
    monkeypatch.delenv("CERTORAKEY", raising=False)
    fake_session.states = [{"job_status": "SUCCEEDED"}]

    with pytest.raises(RuntimeError, match="CERTORAKEY"):
        asyncio.run(cloud.poll_job(_JOB, timeout=5, interval=0))

    assert fake_session.urls == []


def test_poll_jobs_in_one_loop_share_a_session_that_close_cloud_session_closes(monkeypatch, fake_session):
    monkeypatch.setenv("CERTORAKEY", "secret-key")
    fake_session.states = [{"job_status": "SUCCEEDED"}, {"job_status": "FAILED"}]

    async def run() -> None:
        await cloud.poll_job(_JOB, timeout=5, interval=0)
        await cloud.poll_job(_JOB, timeout=5, interval=0)
        assert len(fake_session.created) == 1
        await cloud.close_cloud_session()

    asyncio.run(run())

    assert fake_session.created[0].closed
    assert cloud._session is None


async def _authorization(session: _FakeSession, url: str) -> str | None:
    """Send a request for ``url`` through the session's middlewares; return the Authorization header it gets."""
    req = SimpleNamespace(url=URL(url), headers={})

    async def handler(_req):
        return None

    for middleware in session.middlewares:
        await middleware(req, handler)
    return req.headers.get("Authorization")


def _jwt(exp: float) -> str:
    payload = base64.urlsafe_b64encode(json.dumps({"exp": exp}).encode()).decode().rstrip("=")
    return f"h.{payload}.s"


def test_the_credential_goes_only_to_the_data_api_host(monkeypatch, fake_session):
    """aiohttp runs the middleware again on a redirect. A redirect to another host must not get the credential."""
    monkeypatch.setenv("CERTORAKEY", "secret-key")

    async def run() -> tuple[str | None, str | None]:
        session = cloud.cloud_session()
        return (
            await _authorization(session, "https://data.example/v1/domain/jobs/x/f/outputs"),
            await _authorization(session, "https://storage.example/outputs.tar.gz"),
        )

    assert asyncio.run(run()) == ("Bearer secret-key", None)


def test_github_oidc_sends_a_cached_token_and_refreshes_it_before_expiry(monkeypatch, fake_session):
    monkeypatch.setenv(cloud.GITHUB_OIDC_ENV_VAR, "1")
    monkeypatch.delenv("CERTORAKEY", raising=False)
    monkeypatch.setenv("ACTIONS_ID_TOKEN_REQUEST_URL", "https://token.example/?api-version=2.0")
    monkeypatch.setenv("ACTIONS_ID_TOKEN_REQUEST_TOKEN", "request-secret")
    first, second = _jwt(time.time() + 300), _jwt(time.time() + 600)
    fake_session.states = [{"value": first}, {"value": second}]

    async def run() -> list[str | None]:
        session = cloud.cloud_session()
        seen = [await _authorization(session, "https://data.example/x")]
        seen.append(await _authorization(session, "https://data.example/x"))  # cached
        monkeypatch.setattr(cloud, "_oidc_exp", time.time() + 30)  # less than 60 s left
        seen.append(await _authorization(session, "https://data.example/x"))
        return seen

    assert asyncio.run(run()) == [f"Bearer {first}", f"Bearer {first}", f"Bearer {second}"]
    assert fake_session.urls == [
        "https://token.example/?api-version=2.0&audience=https%3A%2F%2Fdata.example%2Fci%2Fgithub"
    ] * 2


def test_github_oidc_outside_github_actions_raises_before_any_request(monkeypatch, fake_session):
    monkeypatch.setenv(cloud.GITHUB_OIDC_ENV_VAR, "1")
    monkeypatch.setenv("CERTORAKEY", "secret-key")
    monkeypatch.delenv("ACTIONS_ID_TOKEN_REQUEST_URL", raising=False)
    fake_session.states = [{"job_status": "SUCCEEDED"}]

    with pytest.raises(RuntimeError, match="id-token: write"):
        asyncio.run(cloud.poll_job(_JOB, timeout=5, interval=0))

    assert fake_session.urls == []
