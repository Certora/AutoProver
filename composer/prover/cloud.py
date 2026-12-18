"""Cloud prover integration.

Polls a Certora cloud job to completion through one shared aiohttp session, which sends a Bearer
credential to the Data API: a GitHub Actions OIDC token when ``CERTORA_GITHUB_OIDC=1``, otherwise
``CERTORAKEY``. The results come through ``prover_output_utility``, which reads the same variables.
"""

import asyncio
import base64
import json
import logging
import os
import shutil
import tempfile
import time
import uuid
from contextlib import asynccontextmanager
from datetime import datetime
from functools import lru_cache
from pathlib import Path
from typing import AsyncIterator, Awaitable, Callable
from urllib.parse import quote, urlparse

import aiohttp
from prover_output_utility import ProverOutputAPI
from prover_output_utility.api.data_fetcher import default_api_base_url
from prover_output_utility.auth import organization_api_key, resolve_login_env
from prover_output_utility.exceptions import (
    AuthenticationError, InvalidJobError, JobNotFoundError, ParseError, ProverAPIError,
)
from prover_output_utility.models import JobStatus, convert_job_status
from yarl import URL

from composer.prover.results import (
    ALERT_REPORT,
    AlertReport,
    FetchedResults,
    UnreadableAlertReport,
    parse_alert_report,
)

logger = logging.getLogger("composer.spec")


class CloudJobError(RuntimeError):
    """Raised when a cloud prover job reaches a terminal status other than
    SUCCEEDED, does not reach a terminal status within the poll timeout, or
    finishes without an output archive. Carries the ``status`` and prover
    ``link``.
    """

    def __init__(self, status: JobStatus, link: str) -> None:
        super().__init__(f"Cloud job ended with status {status.value}")
        self.status = status
        self.link = link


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

#: Set to ``1`` to send a GitHub Actions OIDC token instead of ``CERTORAKEY``. certora-cli and
#: prover_output_utility read the same variable.
GITHUB_OIDC_ENV_VAR = "CERTORA_GITHUB_OIDC"

# A cached GitHub OIDC token is replaced when fewer than this many seconds remain before it expires.
_OIDC_REFRESH_MARGIN_S = 60
_oidc_token: str | None = None
_oidc_exp = 0.0


def _jwt_exp(token: str) -> float:
    """Return the ``exp`` claim of a JWT. The signature is not checked."""
    payload = token.split(".")[1]
    return float(json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))["exp"])


async def _github_oidc_token(audience: str) -> str:
    """Return a GitHub Actions OIDC token for ``audience``. Reuse the cached token until 60 seconds before it expires."""
    global _oidc_token, _oidc_exp
    if _oidc_token is not None and _oidc_exp - time.time() >= _OIDC_REFRESH_MARGIN_S:
        return _oidc_token
    url = URL(f"{os.environ['ACTIONS_ID_TOKEN_REQUEST_URL']}&audience={quote(audience, safe='')}", encoded=True)
    headers = {"Authorization": f"bearer {os.environ['ACTIONS_ID_TOKEN_REQUEST_TOKEN']}"}
    async with cloud_session().get(url, headers=headers, timeout=aiohttp.ClientTimeout(total=30)) as resp:
        resp.raise_for_status()
        token: str = (await resp.json())["value"]
    _oidc_token, _oidc_exp = token, _jwt_exp(token)
    return token


def _credential_middleware() -> aiohttp.ClientMiddlewareType:
    """Return the middleware that adds the Bearer credential to each request for the Data API host.

    aiohttp runs a middleware again on every redirect. The host check keeps the credential off a redirect to
    another host. If the selected credential is not available, this function raises RuntimeError.
    """
    base = urlparse(default_api_base_url())
    api_host = base.hostname
    audience: str | None = None
    key: str | None = None
    if os.environ.get(GITHUB_OIDC_ENV_VAR) == "1":
        if not os.environ.get("ACTIONS_ID_TOKEN_REQUEST_URL") or not os.environ.get("ACTIONS_ID_TOKEN_REQUEST_TOKEN"):
            raise RuntimeError(
                f"{GITHUB_OIDC_ENV_VAR}=1 is set, but ACTIONS_ID_TOKEN_REQUEST_URL or ACTIONS_ID_TOKEN_REQUEST_TOKEN "
                "is not set. Run in GitHub Actions, and give the workflow `permissions: id-token: write`."
            )
        audience = f"{base.scheme}://{base.netloc}/ci/github"
    else:
        key = organization_api_key()
        if key is None:
            raise RuntimeError("CERTORAKEY (the Certora API key) is not set, so the Data API cannot be called")

    async def add_credential(
        req: aiohttp.ClientRequest, handler: aiohttp.ClientHandlerType
    ) -> aiohttp.ClientResponse:
        if req.url.host == api_host:
            credential = await _github_oidc_token(audience) if audience else key
            req.headers["Authorization"] = f"Bearer {credential}"
        return await handler(req)

    return add_credential


def cloud_session() -> aiohttp.ClientSession:
    """Return the shared Data API session. The first call in a running event loop creates it."""
    global _session, _session_loop
    loop = asyncio.get_running_loop()
    if _session is None or _session.closed or _session_loop is not loop:
        _session = aiohttp.ClientSession(headers=_NO_BROTLI_HEADERS, middlewares=(_credential_middleware(),))
        _session_loop = loop
    return _session


async def close_cloud_session() -> None:
    """Close the shared Data API session, if there is an open one. Call it once at the end of the run."""
    global _session, _session_loop, _oidc_token
    session, _session, _session_loop, _oidc_token = _session, None, None, None
    if session is not None and not session.closed:
        await session.close()


async def _poll_job_inner(
    job_id: str,
    *,
    interval: float,
    on_status: Callable[[str], Awaitable[None]] | None,
) -> dict:
    session = cloud_session()
    url = f"{default_api_base_url()}/v1/domain/jobs/{job_id}"

    while True:
        async with session.get(url, timeout=aiohttp.ClientTimeout(total=30)) as resp:
            resp.raise_for_status()
            data = await resp.json()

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
def _results_api() -> ProverOutputAPI:
    """Client for reading job results. Cached because constructing one logs in.

    ``enable_cache=False``: each job's documents are read once, and building
    POU's cache would mkdir ``<cwd>/.certora_internal/api_cache`` in whatever
    directory composer was invoked from.
    """
    return ProverOutputAPI(enable_cache=False)


#: A fetch failure here is a *transport* fault, not a bad job: by the time we download documents
#: the job has already polled ``SUCCEEDED``. Re-fetching the same completed job is cheap; re-running
#: the whole proof (what the caller does if this context raises) throws away a finished — often
#: hours-long — verification. So retry the fetch itself a few times with exponential backoff before
#: giving up. POU retries at the individual-request level; this covers a whole-fetch failure that
#: outlives those (e.g. a mid-transfer reset that exhausts the request-level retries on one file).
_FETCH_MAX_ATTEMPTS = 3
_FETCH_BACKOFF_BASE_S = 2.0

#: POU raises everything as a ``ProverAPIError``; these subclasses are the ones a second attempt
#: cannot change — a bad token, a malformed job reference, a job that is not there, a document that
#: does not parse. Retrying those spends the backoff to fail identically, so re-raise them at once.
_PERMANENT_FETCH_ERRORS = (AuthenticationError, InvalidJobError, JobNotFoundError, ParseError)


async def _fetch_results(job_id: str, dest: Path) -> None:
    """Download a completed job's sources + tree view into ``dest``, retrying a transient failure.

    Each attempt starts from an empty ``dest`` so a partially-written archive from a failed attempt
    cannot leave a truncated file behind. Never re-runs the job — only re-reads it.
    """
    for attempt in range(1, _FETCH_MAX_ATTEMPTS + 1):
        try:
            await asyncio.to_thread(
                _results_api().fetch_sources_and_treeview_files, job_id, dest
            )
            return
        # ``requests`` failures that escape POU's wrapping are OSErrors (RequestException is an
        # IOError), so the two clauses together cover the transport.
        except (ProverAPIError, OSError) as exc:
            if isinstance(exc, _PERMANENT_FETCH_ERRORS) or attempt == _FETCH_MAX_ATTEMPTS:
                raise
            backoff = _FETCH_BACKOFF_BASE_S * 2 ** (attempt - 1)
            logger.warning(
                "Fetching results for completed job %s failed (attempt %d/%d): %s. "
                "Re-fetching the finished job in %.0fs (not re-proving).",
                job_id, attempt, _FETCH_MAX_ATTEMPTS, exc, backoff,
            )
            for child in dest.iterdir():
                shutil.rmtree(child) if child.is_dir() else child.unlink()
            await asyncio.sleep(backoff)


async def _fetch_alert_report(job_id: str) -> AlertReport | UnreadableAlertReport:
    """The job's alert report (:func:`composer.prover.results.parse_alert_report`).

    A job with no alerts has no report. A fetch that fails otherwise does not fail the run: the
    verdicts stand without the report.
    """
    try:
        text = await asyncio.to_thread(
            _results_api().fetch_output_file, job_id, ALERT_REPORT.name
        )
    except JobNotFoundError:
        logger.info("Cloud job %s has no alert report", job_id)
        return AlertReport()
    except Exception as exc:  # noqa: BLE001 — a missing report does not fail the run
        logger.warning("Cloud job %s: fetching the alert report failed (%s)", job_id, exc)
        return UnreadableAlertReport()
    return parse_alert_report(text)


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
    if status is not JobStatus.SUCCEEDED:
        raise CloudJobError(status, run_result_link)

    runtime_ms = _job_runtime_ms(job_data)

    with tempfile.TemporaryDirectory(prefix="certora_cloud_") as tmp_dir:
        dest = Path(tmp_dir)
        # Fetch just the tree view and the compiled sources, which is everything
        # the results parse and the CEX analyzer read. The job's zipOutput archive
        # also carries ``outputs/`` and ``debugs/`` — the split dumps — which reach
        # tens of gigabytes on real jobs and used to exhaust the disk; across the
        # jobs measured here these two subtrees are ~3% of the archive. POU writes
        # them in the same layout the archive had, so the parse is unchanged.
        await _fetch_results(job_id, dest)
        alerts = await _fetch_alert_report(job_id)
        yield FetchedResults(dest, runtime_ms, alerts)
