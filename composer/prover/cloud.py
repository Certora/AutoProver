"""Cloud prover integration.

Polls a Certora cloud job to completion through one shared aiohttp session, which sends ``CERTORAKEY``
as a Bearer token. The results come through ``prover_output_utility``, which authenticates with the
same key.
"""

import asyncio
import json
import logging
import os
import shutil
import tempfile
import uuid
from contextlib import asynccontextmanager
from datetime import datetime
from functools import lru_cache
from pathlib import Path
from typing import AsyncIterator, Awaitable, Callable
from urllib.parse import urlparse

import aiohttp
from prover_output_utility import ProverOutputAPI
from prover_output_utility.api.data_fetcher import default_api_base_url
from prover_output_utility.auth import organization_api_key, resolve_login_env
from prover_output_utility.exceptions import (
    AuthenticationError, InvalidJobError, JobNotFoundError, ParseError, ProverAPIError,
)
from prover_output_utility.models import JobStatus, convert_job_status

from composer.prover.results import (
    ALERT_REPORT,
    AlertReport,
    ErrorAlert,
    FetchedResults,
    MalformedTreeVew,
    NoTreeViewResultError,
    UnreadableAlertReport,
    error_alerts,
    get_final_treeview,
    parse_alert_report,
    unfinished_statistics_files,
)

logger = logging.getLogger("composer.spec")


class CloudJobError(RuntimeError):
    """Raised when a cloud prover job reaches a terminal status other than
    SUCCEEDED, does not reach a terminal status within the poll timeout, or
    finishes without an output archive. A ``HALTED`` job is raised only when it
    wrote no tree view; otherwise its finished verdicts are yielded. Carries the ``status``, the prover
    ``link``, and ``alerts``: the ``ERROR`` entries from ``Reports/alertReport.json``
    when a ``FAILED`` or ``HALTED`` job wrote them.
    """

    def __init__(self, status: JobStatus, link: str, alerts: tuple[ErrorAlert, ...] = ()) -> None:
        super().__init__(f"Cloud job ended with status {status.value}")
        self.status = status
        self.link = link
        self.alerts = alerts


class CloudResultsUnavailable(RuntimeError):
    """Raised when a cloud job succeeded but its results could not be downloaded, after retrying.

    The verdicts exist on the server; only the read failed. Carries the prover ``link`` so the
    reader can see them anyway.
    """

    def __init__(self, link: str, cause: ProverAPIError | OSError) -> None:
        super().__init__(f"Cloud job results could not be downloaded: {cause}")
        self.link = link
        self.cause = cause


# Terminal cloud job statuses (the job is no longer running). A status outside
# this set means the job is still in progress.
_TERMINAL_STATUSES = frozenset({
    JobStatus.SUCCEEDED,
    JobStatus.FAILED,
    JobStatus.CANCELED,
    JobStatus.HALTED,
    JobStatus.SERVICE_UNAVAILABLE,
    JobStatus.UPLOAD_FAILED,
})

#: Statuses whose tree view holds verdicts. A ``HALTED`` job hit the time limit: the rules it
#: finished have their verdicts, and the rest are ``TIMEOUT``.
_VERDICT_STATUSES = frozenset({JobStatus.SUCCEEDED, JobStatus.HALTED})

#: Statuses on which the prover ran and may have written an alert report
#: without producing verdicts. The other terminal failures are rejected earlier.
_ALERT_STATUSES = frozenset({JobStatus.FAILED, JobStatus.HALTED})

# Avoid requesting Brotli — aiohttp's brotli support is often broken/missing.
_NO_BROTLI_HEADERS = {"Accept-Encoding": "gzip, deflate"}


def pin_cloud_env() -> None:
    """Write the resolved environment to AISS_ENV, so that every later call in the process and every subprocess, such as certoraRun, sees the same environment."""
    os.environ["AISS_ENV"] = resolve_login_env()


def parse_cloud_link(link: str) -> str:
    """Return the Data API job id of a CertoraRunResult.link URL.

    Two forms are accepted. The query string is ignored.
        legacy: https://<host>/{jobStatus|output}/{user_id}/{job_id}[?query]
        app:    https://<host>/orgs/{org}/jobs/{uuid}[/report]

    The legacy job id is used as is. The app link carries a dashed UUID, which
    the Data API takes as 32 lowercase hex characters.
    """
    parts = [p for p in urlparse(link).path.split("/") if p]

    if len(parts) >= 3 and parts[0] in ("jobStatus", "output"):
        return parts[2]

    if len(parts) in (4, 5) and parts[0] == "orgs" and parts[2] == "jobs" and (
        len(parts) == 4 or parts[4] == "report"
    ):
        try:
            return uuid.UUID(parts[3]).hex
        except ValueError:
            pass

    raise ValueError(f"Unexpected cloud link format: {link}")


# One session serves every Data API call of the run. A ClientSession belongs to the
# event loop that created it, so ``cloud_session`` makes a new one when the running
# loop differs.
_session: aiohttp.ClientSession | None = None
_session_loop: asyncio.AbstractEventLoop | None = None


def cloud_session() -> aiohttp.ClientSession:
    """Return the shared Data API session. The first call in a running event loop creates it."""
    global _session, _session_loop
    loop = asyncio.get_running_loop()
    if _session is None or _session.closed or _session_loop is not loop:
        key = organization_api_key()
        if key is None:
            raise RuntimeError("CERTORAKEY (the Certora API key) is not set, so the Data API cannot be called")
        _session = aiohttp.ClientSession(headers={**_NO_BROTLI_HEADERS, "Authorization": f"Bearer {key}"})
        _session_loop = loop
    return _session


async def close_cloud_session() -> None:
    """Close the shared Data API session, if there is an open one. Call it once at the end of the run."""
    global _session, _session_loop
    session, _session, _session_loop = _session, None, None
    if session is not None and not session.closed:
        await session.close()


#: Status reads in a row that may fail transiently before the poll gives up. A poll outlives
#: the job, which can run for hours, so a dropped connection or a 5xx on one read is expected;
#: raising it abandons a job that is still running. Six reads at the default interval is a
#: minute of outage.
_POLL_MAX_CONSECUTIVE_FAILURES = 6


def _transient_poll_error(exc: Exception) -> bool:
    """Whether a failed status read may succeed if repeated: the transport failed, the read
    timed out, or the server answered 5xx or 429. Any other answer will not change."""
    if isinstance(exc, aiohttp.ClientResponseError):
        return exc.status >= 500 or exc.status == 429
    return isinstance(exc, (aiohttp.ClientConnectionError, TimeoutError))


async def _read_job_data(session: aiohttp.ClientSession, url: str) -> dict:
    async with session.get(url, timeout=aiohttp.ClientTimeout(total=30)) as resp:
        resp.raise_for_status()
        return await resp.json()


async def _poll_job_inner(
    job_id: str,
    *,
    interval: float,
    on_status: Callable[[str], Awaitable[None]] | None,
) -> dict:
    session = cloud_session()
    url = f"{default_api_base_url()}/v1/domain/jobs/{job_id}"

    failures = 0
    while True:
        try:
            data = await _read_job_data(session, url)
        except Exception as exc:
            failures += 1
            if not _transient_poll_error(exc) or failures >= _POLL_MAX_CONSECUTIVE_FAILURES:
                raise
            logger.warning(
                "Reading the status of cloud job %s failed (%d in a row): %r. "
                "Reading it again in %.0fs; the job is not resubmitted.",
                job_id[:8], failures, exc, interval,
            )
            await asyncio.sleep(interval)
            continue
        failures = 0

        status = data.get("job_status", "UNKNOWN")

        if on_status is not None:
            await on_status(status)

        if convert_job_status(status) in _TERMINAL_STATUSES:
            return data

        await asyncio.sleep(interval)


async def poll_job(
    job_id: str,
    *,
    timeout: float,
    interval: float = 10.0,
    on_status: Callable[[str], Awaitable[None]] | None = None,
) -> dict:
    """Poll /v1/domain/jobs/{id} until the job reaches a terminal status.

    Returns the full job JSON dict.
    Raises TimeoutError if the job doesn't finish within `timeout` seconds.
    A poll error propagates.
    """
    return await asyncio.wait_for(_poll_job_inner(job_id, interval=interval, on_status=on_status), timeout=timeout)


def _job_runtime_ms(job_data: dict) -> int | None:
    """Prover execution time (ms) from the cloud job's ``startTime``→``finishTime`` —
    the post-dequeue run window.

    EXCLUDES queue wait: the job is created at ``postTime``, sits in the queue, then
    ``startTime`` marks when the prover actually began executing. Returns ``None``
    if either timestamp is absent or unparseable, so usage capture never breaks a run.
    """
    start, finish = job_data.get("start_time"), job_data.get("finish_time")
    if not start or not finish:
        return None
    try:
        return int((datetime.fromisoformat(finish) - datetime.fromisoformat(start)).total_seconds() * 1000)
    except (ValueError, TypeError):
        return None


@lru_cache(maxsize=1)
def results_api() -> ProverOutputAPI:
    """Client for reading job results, from the data API of the environment ``pin_cloud_env``
    fixed. Cached because constructing one logs in.

    ``enable_cache=False``: each job's documents are read once, and building
    POU's cache would mkdir ``<cwd>/.certora_internal/api_cache`` in whatever
    directory composer was invoked from.
    """
    return ProverOutputAPI(enable_cache=False)


#: A fetch failure here is a *transport* fault, not a bad job: by the time we download documents
#: the job has already polled ``SUCCEEDED`` or ``HALTED``. Re-fetching the same completed job is cheap; re-running
#: the whole proof throws away a finished — often hours-long — verification. So retry the fetch
#: itself a few times with exponential backoff before giving up, and give up with
#: :class:`CloudResultsUnavailable`, which ``run_prover`` reports rather than raises. POU retries at the individual-request level; this covers a whole-fetch failure that
#: outlives those (e.g. a mid-transfer reset that exhausts the request-level retries on one file).
_FETCH_MAX_ATTEMPTS = 3
_FETCH_BACKOFF_BASE_S = 2.0

#: POU raises everything as a ``ProverAPIError``; these subclasses are the ones a second attempt
#: cannot change — a bad token, a malformed job reference, a job that is not there, a document that
#: does not parse. Retrying those spends the backoff to fail identically, so re-raise them at once.
_PERMANENT_FETCH_ERRORS = (AuthenticationError, InvalidJobError, JobNotFoundError, ParseError)


async def _fetch_results(job_id: str, dest: Path, link: str) -> None:
    """Download a completed job's sources + tree view into ``dest``, retrying a transient failure.

    Each attempt starts from an empty ``dest`` so a partially-written archive from a failed attempt
    cannot leave a truncated file behind. Never re-runs the job — only re-reads it.
    """
    for attempt in range(1, _FETCH_MAX_ATTEMPTS + 1):
        try:
            await asyncio.to_thread(
                results_api().fetch_sources_and_treeview_files, job_id, dest
            )
            return
        # ``requests`` failures that escape POU's wrapping are OSErrors (RequestException is an
        # IOError), so the two clauses together cover the transport.
        except (ProverAPIError, OSError) as exc:
            if isinstance(exc, _PERMANENT_FETCH_ERRORS):
                raise
            if attempt == _FETCH_MAX_ATTEMPTS:
                raise CloudResultsUnavailable(link, exc) from exc
            backoff = _FETCH_BACKOFF_BASE_S * 2 ** (attempt - 1)
            logger.warning(
                "Fetching results for completed job %s failed (attempt %d/%d): %s. "
                "Re-fetching the finished job in %.0fs (not re-proving).",
                job_id, attempt, _FETCH_MAX_ATTEMPTS, exc, backoff,
            )
            for child in dest.iterdir():
                shutil.rmtree(child) if child.is_dir() else child.unlink()
            await asyncio.sleep(backoff)


async def _alert_report_text(job_id: str) -> str | None:
    """The body of ``Reports/alertReport.json``, or None when the job has none.

    A job with no alerts has no report. Any other failure to fetch it raises.
    """
    try:
        return await asyncio.to_thread(
            results_api().fetch_output_file, job_id, ALERT_REPORT.name
        )
    except JobNotFoundError:
        logger.info("Cloud job %s has no alert report", job_id[:8])
        return None


async def _fetch_alert_report(job_id: str) -> AlertReport | UnreadableAlertReport:
    """The job's alert report (:func:`composer.prover.results.parse_alert_report`).

    A fetch that fails does not fail the run: the verdicts stand without the report.
    """
    try:
        text = await _alert_report_text(job_id)
    except Exception as exc:  # noqa: BLE001 — a missing report does not fail the run
        logger.warning("Cloud job %s: fetching the alert report failed (%s)", job_id[:8], exc)
        return UnreadableAlertReport()
    return AlertReport() if text is None else parse_alert_report(text)


async def _failure_alerts(job_id: str) -> tuple[ErrorAlert, ...]:
    """The ``ERROR`` entries a ``FAILED`` or ``HALTED`` job wrote, if it wrote a report.

    Best-effort: a job with no report still has its status and link.
    """
    try:
        text = await _alert_report_text(job_id)
    except Exception as exc:  # noqa: BLE001 — a missing report must not hide the failure
        logger.warning("Cloud job %s: fetching the alert report failed (%s)", job_id[:8], exc)
        return ()
    return () if text is None else error_alerts(text)


async def _fetch_unfinished_statistics(job_id: str, root: Path) -> None:
    """Download the statistics of the rules the Prover did not finish beside the tree view.

    The tree-view fetch brings only the rule outputs. A statistics file that cannot be fetched is
    left out: the rule's verdict stands without it.
    """
    try:
        tree, tree_view_dir = get_final_treeview(root)
    except (NoTreeViewResultError, MalformedTreeVew):
        return
    for name in unfinished_statistics_files(tree):
        if (tree_view_dir / name).exists():
            continue
        try:
            body = await asyncio.to_thread(
                results_api().fetch_treeview_output_by_filename, job_id, name
            )
        except Exception as exc:  # noqa: BLE001 — a missing statistics file does not fail the run
            logger.warning("Cloud job %s: fetching %s failed (%s)", job_id[:8], name, exc)
            continue
        (tree_view_dir / name).write_text(json.dumps(body))


def _has_tree_view(root: Path) -> bool:
    try:
        get_final_treeview(root)
    except (NoTreeViewResultError, MalformedTreeVew):
        return False
    return True


@asynccontextmanager
async def cloud_results(
    run_result_link: str,
    *,
    poll_timeout: float,
    poll_callback: Callable[[str, str], Awaitable[None]] | None = None,
) -> AsyncIterator[FetchedResults]:
    """Async context manager: poll cloud job, download results, yield them, clean up.

    Parses the cloud link, polls until completion, downloads and extracts the results
    archive and the alert report, then yields them. ``runtime_ms`` is the prover's
    queue-free execution time from the job's ``startTime``→``finishTime`` (``None`` if
    unavailable). The temporary directory is cleaned up on exit.
    """
    job_id = parse_cloud_link(run_result_link)

    logger.info("Cloud job submitted: %s", job_id)

    async def on_status(status: str) -> None:
        logger.info("Cloud job %s status: %s", job_id, status)
        if poll_callback:
            await poll_callback(status, f"Cloud job {job_id}: {status}")

    try:
        job_data = await poll_job(job_id, timeout=poll_timeout, on_status=on_status)
    except TimeoutError as exc:
        raise CloudJobError(JobStatus.UNKNOWN, run_result_link) from exc

    status = convert_job_status(job_data.get("job_status", "UNKNOWN"))
    if status not in _VERDICT_STATUSES:
        alerts = await _failure_alerts(job_id) if status in _ALERT_STATUSES else ()
        raise CloudJobError(status, run_result_link, alerts)
    halted = status is JobStatus.HALTED

    runtime_ms = _job_runtime_ms(job_data)

    with tempfile.TemporaryDirectory(prefix="certora_cloud_") as tmp_dir:
        dest = Path(tmp_dir)
        # Fetch just the tree view and the compiled sources, which is everything
        # the results parse and the CEX analyzer read. The job's zipOutput archive
        # also carries ``outputs/`` and ``debugs/`` — the split dumps — which reach
        # tens of gigabytes on real jobs and used to exhaust the disk; across the
        # jobs measured here these two subtrees are ~3% of the archive. POU writes
        # them in the same layout the archive had, so the parse is unchanged.
        await _fetch_results(job_id, dest, run_result_link)
        if halted and not _has_tree_view(dest):
            raise CloudJobError(status, run_result_link, await _failure_alerts(job_id))
        await _fetch_unfinished_statistics(job_id, dest)
        alerts = await _fetch_alert_report(job_id)
        yield FetchedResults(dest, runtime_ms, alerts, halted=halted)
