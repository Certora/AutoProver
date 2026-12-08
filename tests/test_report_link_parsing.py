"""Link parsing for the report download in analyzer/analysis.py and the env mapping in
summarization_detector/sources.py: legacy `/output` links and app `/orgs/<org>/jobs/<uuid>` links."""
import os
import urllib.request

import pytest

from analyzer.analysis import _report_request
from summarization_detector.sources import _aiss_env_for

UUID = "0f62e8b0-47ff-4cc8-899c-52ad3630fcad"
HEX = "0f62e8b047ff4cc8899c52ad3630fcad"
KEY = "k" * 69


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    # setenv first so monkeypatch restores the original value, also after _aiss_env_for sets it.
    for name in ("CERTORAKEY", "CERTORA_API_KEY", "AISS_ENV"):
        monkeypatch.setenv(name, "")
        monkeypatch.delenv(name)


def test_legacy_link_keeps_anonymous_key() -> None:
    req = _report_request(f"https://vaas-dev.certora.com/output/22224/{HEX}?anonymousKey=abc")
    assert req.full_url == f"https://vaas-dev.certora.com/v1/domain/jobs/{HEX}/f/outputs?anonymousKey=abc"
    assert not req.has_header("Authorization")


@pytest.mark.parametrize(("link", "aiss_env", "api"), [
    (f"https://app.certora.com/orgs/acme/jobs/{UUID}/report", None, "https://data-api.certora.com"),
    (f"https://app.certora.com/orgs/acme/jobs/{UUID}", None, "https://data-api.certora.com"),
    (f"https://dev-app.certora.com/orgs/acme/jobs/{UUID}/report", None, "https://data-api-dev.certora.com"),
    (f"https://dev-app.certora.com/orgs/acme/jobs/{UUID}/report", "stg", "https://data-api-stg.certora.com"),
    (f"https://dev-app.certora.com/orgs/acme/jobs/{UUID}/report", "prod", "https://data-api-dev.certora.com"),
])
def test_app_link_uses_data_api_with_bearer(
    monkeypatch: pytest.MonkeyPatch, link: str, aiss_env: str | None, api: str
) -> None:
    monkeypatch.setenv("CERTORAKEY", KEY)
    if aiss_env:
        monkeypatch.setenv("AISS_ENV", aiss_env)
    req = _report_request(link)
    assert req.full_url == f"{api}/v1/domain/jobs/{HEX}/f/outputs"
    assert req.get_header("Authorization") == f"Bearer {KEY}"


def test_app_link_accepts_certora_api_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CERTORA_API_KEY", KEY)
    req = _report_request(f"https://app.certora.com/orgs/acme/jobs/{UUID}/report")
    assert req.get_header("Authorization") == f"Bearer {KEY}"


def test_app_link_without_key_fails() -> None:
    with pytest.raises(ValueError, match="CERTORAKEY"):
        _report_request(f"https://app.certora.com/orgs/acme/jobs/{UUID}/report")


def test_s3_redirect_drops_authorization(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CERTORAKEY", KEY)
    req = _report_request(f"https://app.certora.com/orgs/acme/jobs/{UUID}/report")
    s3 = "https://bucket.s3.amazonaws.com/outputs.tar.gz?X-Amz-Signature=x"
    redirected = urllib.request.HTTPRedirectHandler().redirect_request(
        req, None, 302, "Found", {}, s3)  # type: ignore[arg-type]
    assert redirected is not None
    assert redirected.full_url == s3
    assert not redirected.has_header("Authorization")


@pytest.mark.parametrize("link", [
    f"https://app.certora.com/orgs/acme/jobs/{UUID}/extra",
    "https://app.certora.com/orgs/acme/jobs/not-a-uuid/report",
    f"https://example.certora.com/orgs/acme/jobs/{UUID}/report",
    "https://prover.certora.com/progress/22224",
])
def test_unknown_links_are_rejected(monkeypatch: pytest.MonkeyPatch, link: str) -> None:
    monkeypatch.setenv("CERTORAKEY", KEY)
    with pytest.raises(ValueError):
        _report_request(link)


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
