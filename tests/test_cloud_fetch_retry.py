"""Unit tests for cloud_results' fetch retry: re-fetch a *completed* job, never re-prove."""

import asyncio
from pathlib import Path

import pytest

import composer.prover.cloud as cloud
from prover_output_utility.exceptions import JobNotFoundError

_LINK = "https://prover.certora.com/output/1/deadbeefcafebabe"
_FETCHED = cloud.CloudJob("https://prover.certora.com", "1", "deadbeefcafebabe", "key")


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
    monkeypatch.setattr(cloud, "results_api", lambda _: fake)
    asyncio.run(cloud._fetch_results(_FETCHED, dest, _LINK))


def test_succeeds_after_transient_failures(tmp_path, monkeypatch):
    fake = _FakeAPI(fail_times=2, files=["a.json", "b.json"])
    _fetch(fake, tmp_path, monkeypatch)
    assert fake.calls == 3  # 2 transient failures, then success — the finished job is only re-read
    # each failed attempt's partial write was cleared before the next; only the good set remains
    assert {p.name for p in tmp_path.iterdir()} == {"a.json", "b.json"}


def test_gives_up_after_max_attempts(tmp_path, monkeypatch):
    fake = _FakeAPI(fail_times=99, files=["a.json"])
    with pytest.raises(cloud.CloudResultsUnavailable) as raised:
        _fetch(fake, tmp_path, monkeypatch)
    assert fake.calls == cloud._FETCH_MAX_ATTEMPTS  # capped — it never loops forever
    # reported with the job's link, so the verdicts can still be read on the server
    assert raised.value.link == _LINK
    assert isinstance(raised.value.cause, ConnectionResetError)


class _PermanentFailAPI:
    """A POU client whose fetch always raises a permanent error — retrying cannot change it."""

    def __init__(self):
        self.calls = 0

    def fetch_sources_and_treeview_files(self, job_id: str, dest: Path) -> None:
        self.calls += 1
        raise JobNotFoundError("no such job")


def test_permanent_error_is_not_retried(tmp_path, monkeypatch):
    fake = _PermanentFailAPI()
    monkeypatch.setattr(cloud, "results_api", lambda _: fake)
    with pytest.raises(JobNotFoundError):
        asyncio.run(cloud._fetch_results(_FETCHED, tmp_path, _LINK))
    assert fake.calls == 1  # surfaced at once — no backoff spent re-failing identically


# Synthetic, non-sensitive placeholders — not a real job id or anonymous key.
_USER = "12345"
_JOB = "deadbeefcafebabedeadbeefcafebabe"
_KEY = "0000000000000000000000000000000000000000"


@pytest.mark.parametrize("index", ["output", "jobStatus"])
def test_parse_cloud_link_accepts_both_indices(index):
    job = cloud.parse_cloud_link(
        f"https://prover.certora.com/{index}/{_USER}/{_JOB}?anonymousKey={_KEY}"
    )
    assert job.base_url == "https://prover.certora.com"
    assert job.user_id == _USER
    assert job.job_id == _JOB
    assert job.anonymous_key == _KEY
    assert job.job_data_url == f"https://prover.certora.com/v1/domain/jobs/{_JOB}?anonymousKey={_KEY}"


def test_parse_cloud_link_rejects_unknown_index():
    with pytest.raises(ValueError, match="Unexpected cloud link format"):
        cloud.parse_cloud_link(f"https://prover.certora.com/weird/{_USER}/{_JOB}?anonymousKey={_KEY}")
