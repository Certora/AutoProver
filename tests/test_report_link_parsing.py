"""Link parsing for the report download in analyzer/analysis.py and the env mapping in
summarization_detector/sources.py: legacy `/output` links and app `/orgs/<org>/jobs/<uuid>` links."""
import asyncio
import os

import pytest

import analyzer.analysis as analysis
from summarization_detector.sources import _aiss_env_for

UUID = "0f62e8b0-47ff-4cc8-899c-52ad3630fcad"
HEX = "0f62e8b047ff4cc8899c52ad3630fcad"
KEY = "k" * 69


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    # setenv first so monkeypatch restores the original value, also after _aiss_env_for sets it.
    for name in ("CERTORAKEY", "AISS_ENV"):
        monkeypatch.setenv(name, "")
        monkeypatch.delenv(name)


class _FakeContent:
    async def iter_chunked(self, size: int):
        yield b"one"
        yield b"two"


class _FakeResponse:
    content = _FakeContent()

    async def __aenter__(self) -> "_FakeResponse":
        return self

    async def __aexit__(self, *exc: object) -> bool:
        return False

    def raise_for_status(self) -> None:
        pass


class _FakeSession:
    def __init__(self) -> None:
        self.urls: list[str] = []

    def get(self, url: str, timeout: object = None) -> _FakeResponse:
        self.urls.append(url)
        return _FakeResponse()


@pytest.mark.parametrize("link", [
    f"https://vaas-dev.certora.com/output/22224/{HEX}?anonymousKey=abc",
    f"https://vaas-dev.certora.com/output/22224/{HEX}",
    f"https://app.certora.com/orgs/acme/jobs/{UUID}/report",
    f"https://app.certora.com/orgs/acme/jobs/{UUID}",
])
def test_download_uses_data_api_url_and_shared_session(
    monkeypatch: pytest.MonkeyPatch, link: str
) -> None:
    fake = _FakeSession()
    monkeypatch.setattr(analysis, "cloud_session", lambda: fake)
    monkeypatch.setattr(analysis, "default_api_base_url", lambda: "https://data.example")
    tarred: list[str] = []

    def fake_open(path: str, mode: str) -> None:
        raise RuntimeError("stop before extraction")

    monkeypatch.setattr(analysis.tarfile, "open", fake_open)

    async def run() -> None:
        async with analysis._download_and_extract_report(link):
            tarred.append("entered")

    with pytest.raises(RuntimeError, match="stop before extraction"):
        asyncio.run(run())
    assert fake.urls == [f"https://data.example/v1/domain/jobs/{HEX}/f/outputs"]
    assert not tarred


@pytest.mark.parametrize("link", [
    f"https://app.certora.com/orgs/acme/jobs/{UUID}/extra",
    "https://app.certora.com/orgs/acme/jobs/not-a-uuid/report",
    "https://prover.certora.com/progress/22224",
])
def test_unknown_links_are_rejected(link: str) -> None:
    async def run() -> None:
        async with analysis._download_and_extract_report(link):
            pass

    with pytest.raises(ValueError):
        asyncio.run(run())


@pytest.mark.parametrize(("link", "env"), [
    (f"https://dev-app.certora.com/orgs/acme/jobs/{UUID}/report", "dev"),
    (f"https://vaas-dev.certora.com/output/22224/{HEX}", "dev"),
    (f"https://vaas-stg.certora.com/output/22224/{HEX}", "stg"),
    (f"https://app.certora.com/orgs/acme/jobs/{UUID}/report", None),
])
def test_aiss_env_for(link: str, env: str | None) -> None:
    _aiss_env_for(link)
    assert os.environ.get("AISS_ENV") == env


def test_aiss_env_for_keeps_explicit_stg(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AISS_ENV", "stg")
    _aiss_env_for(f"https://dev-app.certora.com/orgs/acme/jobs/{UUID}/report")
    assert os.environ["AISS_ENV"] == "stg"


def test_fetch_job_metadata_sends_bearer(monkeypatch: pytest.MonkeyPatch) -> None:
    """With CERTORAKEY set, the metadata fetch sends it as Bearer, also in CI with AWS
    credentials present (no SigV4 fallback)."""
    import requests

    from certora_autosetup.utils.job_utils import fetch_job_metadata

    monkeypatch.setenv("CERTORAKEY", KEY)
    monkeypatch.setenv("CI", "true")
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "x")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "y")
    seen: dict[str, str] = {}

    def fake_request(self: requests.Session, method: str, url: str, **kwargs: object) -> requests.Response:
        seen["url"] = url
        seen["auth"] = str(self.headers.get("Authorization"))
        response = requests.Response()
        response.status_code = 200
        response._content = b'{"ok": true}'
        return response

    monkeypatch.setattr(requests.Session, "request", fake_request)
    assert fetch_job_metadata(HEX) == {"ok": True}
    assert seen == {"url": f"https://data-api.certora.com/v1/domain/job-metadata/{HEX}", "auth": f"Bearer {KEY}"}


def test_link_on_other_environment_logs_error(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    monkeypatch.setenv("AISS_ENV", "prod")
    with caplog.at_level("ERROR", logger="analyzer.analysis"):
        analysis._log_link_env_mismatch(f"https://vaas-dev.certora.com/output/1/{HEX}")
    assert "The link is on vaas-dev.certora.com, but AISS_ENV is prod. Set AISS_ENV=dev" in caplog.text


def test_dev_app_link_with_prod_logs_error(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    monkeypatch.setenv("AISS_ENV", "prod")
    with caplog.at_level("ERROR", logger="analyzer.analysis"):
        analysis._log_link_env_mismatch(f"https://dev-app.certora.com/orgs/o/jobs/{UUID}")
    assert "Set AISS_ENV=dev" in caplog.text


def test_link_on_same_or_unknown_host_logs_nothing(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    monkeypatch.setenv("AISS_ENV", "dev")
    with caplog.at_level("ERROR", logger="analyzer.analysis"):
        analysis._log_link_env_mismatch(f"https://vaas-dev.certora.com/output/1/{HEX}")
        analysis._log_link_env_mismatch(f"https://dev-app.certora.com/orgs/o/jobs/{UUID}")
        analysis._log_link_env_mismatch(f"https://example.com/output/1/{HEX}")
    assert caplog.text == ""
