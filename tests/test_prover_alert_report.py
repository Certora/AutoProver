"""Reading a job's alert report, locally and from the cloud."""

import asyncio
import json
from pathlib import Path

from prover_output_utility.exceptions import JobNotFoundError

import composer.prover.cloud as cloud
from composer.prover.results import ALERT_REPORT, AlertReport, UnreadableAlertReport, read_alert_report


def _write(root: Path, alerts: object) -> Path:
    (root / ALERT_REPORT).parent.mkdir(parents=True, exist_ok=True)
    (root / ALERT_REPORT).write_text(json.dumps(alerts))
    return root


def test_messages_are_kept_in_order_with_repeats(tmp_path):
    root = _write(tmp_path, [
        {"type": "Summarization", "severity": "WARNING", "message": "b"},
        {"type": "Other", "severity": "INFO", "message": "a"},
        {"type": "Summarization", "severity": "WARNING", "message": "b"},
    ])
    assert read_alert_report(root) == AlertReport(("b", "a", "b"))


def test_an_alert_without_a_message_is_skipped(tmp_path):
    root = _write(tmp_path, [{"type": "Other"}, "not an alert", {"message": 3}, {"message": "kept"}])
    assert read_alert_report(root) == AlertReport(("kept",))


def test_no_report_means_no_alerts(tmp_path):
    assert read_alert_report(tmp_path) == AlertReport()


def test_a_report_that_is_not_a_json_list_is_not_an_empty_one(tmp_path):
    (tmp_path / ALERT_REPORT).parent.mkdir(parents=True)
    (tmp_path / ALERT_REPORT).write_text("not json")
    assert isinstance(read_alert_report(tmp_path), UnreadableAlertReport)
    (tmp_path / ALERT_REPORT).write_text(json.dumps({"message": "not a list"}))
    assert isinstance(read_alert_report(tmp_path), UnreadableAlertReport)


_JOB = cloud.CloudJob("https://prover.certora.com", "1", "deadbeefcafebabe", "key")


class _AlertAPI:
    def __init__(self, outcome: str | Exception):
        self.outcome = outcome

    def fetch_output_file(self, job_id: str, rel_path: str) -> str:
        if isinstance(self.outcome, Exception):
            raise self.outcome
        return self.outcome


def _fetch_alerts(outcome: str | Exception, monkeypatch) -> AlertReport | UnreadableAlertReport:
    monkeypatch.setattr(cloud, "results_api", lambda _: _AlertAPI(outcome))
    return asyncio.run(cloud._fetch_alert_report(_JOB))


def test_a_job_with_no_alert_report_has_no_alerts(monkeypatch):
    assert _fetch_alerts(JobNotFoundError("404"), monkeypatch) == AlertReport()


def test_a_failed_alert_report_fetch_is_not_reported_as_no_alerts(monkeypatch):
    out = _fetch_alerts(ConnectionResetError("reset"), monkeypatch)

    assert isinstance(out, UnreadableAlertReport)


def test_a_fetched_alert_report_is_parsed(monkeypatch):
    assert _fetch_alerts(json.dumps([{"message": "m"}]), monkeypatch) == AlertReport(("m",))


def test_a_fetched_report_that_is_not_a_json_list_is_not_an_empty_one(monkeypatch):
    assert isinstance(_fetch_alerts("not json", monkeypatch), UnreadableAlertReport)


def test_a_job_is_read_from_its_own_environment(monkeypatch):
    """Reading a dev job from production's data API got a 404, which reads as a job with no
    alerts: the Squads benchmark's sort warnings looked absent that way."""
    asked: list[str] = []

    def api(prover_url: str) -> _AlertAPI:
        asked.append(prover_url)
        return _AlertAPI("[]")

    monkeypatch.setattr(cloud, "results_api", api)
    dev = cloud.parse_cloud_link("https://vaas-dev.certora.com/output/37632/154184fc?anonymousKey=k")
    asyncio.run(cloud._fetch_alert_report(dev))
    assert asked == ["https://vaas-dev.certora.com"]


def test_each_prover_host_has_its_own_data_api(monkeypatch):
    monkeypatch.setattr(cloud, "_results_api", lambda api_base_url: api_base_url)
    assert cloud.results_api("https://vaas-dev.certora.com/output/1/j?anonymousKey=k") == (
        "https://data-api-dev.certora.com"
    )
    assert cloud.results_api("https://vaas-stg.certora.com") == "https://data-api-stg.certora.com"
    assert cloud.results_api("https://prover.certora.com/output/1/j?anonymousKey=k") == (
        "https://data-api.certora.com"
    )
