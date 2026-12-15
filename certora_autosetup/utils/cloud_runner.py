#!/usr/bin/env python3
"""
Cloud Job Manager - Simplified cloud prover execution.

Executes prover jobs on the cloud using `certoraRun <conf_file.conf>` with
caching support.
"""

import asyncio
import json
import os
import signal
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, cast

from prover_output_utility import ProverOutputAPI, cloud_server_for_env # type: ignore[import-untyped]
from prover_output_utility.models import JobStatus as ProverJobStatus # type: ignore[import-untyped]

from certora_autosetup.cache.cache_fs import cache_path, get_fs
from .constants import DIR_CERTORA_INTERNAL, DIR_JOB_RESULT_CACHE
from .enhanced_config_manager import ConfigManager, ProverJobSpec
from .early_stop import (
    EarlyStop,
    EarlyStopChecker,
    FirstViolationCheck,
    PreprocessingCheck,
)
from .job_utils import extract_job_url_from_text, extract_job_urls_from_text
from .prover_runner import (
    EarlyTerminationCallback,
    ProverRunner,
    ResultTransformer,
)
from .runner_types import (
    JobHandle,
    JobStatus,
    ProverResult,
    RunnerType,
    SubmissionResult,
)
from .logger import log_with_contract


def extract_job_url(output: str) -> Optional[str]:
    """Extract job URL from certoraRun output."""
    return extract_job_url_from_text(output)


def _conf_has_split_rules(job_spec: ProverJobSpec) -> bool:
    """True when the conf enables per-rule job splitting — its ``split_rules`` key is non-empty.
    Splitting, not the mere presence of a group link, is what makes a run a job group."""
    try:
        data = json.loads(Path(job_spec.config_file.path).read_text())
    except (OSError, ValueError):
        return False
    return bool(data.get("split_rules"))


#: How many times a submission is tried in all when the server fails it transiently.
SUBMISSION_ATTEMPTS = 3
#: Seconds before the first resubmission; each later one waits that much longer again.
SUBMISSION_RETRY_DELAY_S = 10

#: Server responses that create no job and that a resubmission can clear: a unique-key race
#: between concurrent submissions (two jobs registering the same contract record at once), and a
#: gateway that did not reach the server.
_TRANSIENT_SUBMISSION_MARKERS = (
    "UniqueViolationError",
    "Error Status:: 502",
    "Error Status:: 503",
    "Error Status:: 504",
)


def _is_transient_submission_error(output: str) -> bool:
    """True when certoraRun's output reports a server failure a resubmission can clear."""
    return any(marker in output for marker in _TRANSIENT_SUBMISSION_MARKERS)


def _has_flag(args: Sequence[str], flag: str) -> bool:
    """True when ``args`` sets ``flag``, either as ``flag value`` or as ``flag=value``."""
    return any(arg == flag or arg.startswith(f"{flag}=") for arg in args)


def _waits_for_results(cmd: Sequence[str]) -> bool:
    """True when ``cmd`` keeps certoraRun alive until the job ends: ``--wait_for_results`` is
    absent or set to anything but ``none``."""
    for i, arg in enumerate(cmd):
        if arg == "--wait_for_results" and i + 1 < len(cmd):
            return cmd[i + 1] != "none"
        if arg.startswith("--wait_for_results="):
            return arg.removeprefix("--wait_for_results=") != "none"
    return True


def _extra_args_server(extra_args: list[str]) -> str | None:
    """Return the value of ``--server`` in ``extra_args`` (``--server X`` or ``--server=X``), or None."""
    for i, arg in enumerate(extra_args):
        if arg == "--server" and i + 1 < len(extra_args):
            return extra_args[i + 1]
        if arg.startswith("--server="):
            return arg.removeprefix("--server=")
    return None


class CloudProverRunner(ProverRunner):
    """
    Cloud job manager for prover execution.

    Simplified implementation that executes certoraRun for cloud submissions.
    """

    # Timeout for job completion including job queue time - 150 minutes
    JOB_TIMEOUT_SECONDS = 7200 + 1800

    # Early-stop defaults (see early_stop.py).
    #
    # Preprocessing watchdog budget: time spent in RUNNING without the prover producing a
    # treeview. Healthy jobs produce one within minutes; a preprocessing stall never does.
    # Budget <= 0 disables the watchdog. Env-overridable via AUTOSETUP_PREPROCESSING_BUDGET_SECONDS.
    PREPROCESSING_BUDGET_SECONDS = 1800
    # How often a checker re-probes a running job (treeview / partial checks).
    PREPROCESSING_PROBE_SECONDS = 90
    VIOLATION_PROBE_SECONDS = 30

    # Time limit for a certoraRun that does not wait for results: it only compiles and uploads.
    # A stuck solc or typechecker would otherwise hold a submission slot forever. A certoraRun
    # that waits for results runs as long as the job, so it has no limit.
    SUBMISSION_TIMEOUT_SECONDS = 30 * 60

    # How many certoraRun submission subprocesses may run at once. Each one compiles the
    # project locally before it uploads, so an unbounded fan-out (many confs submitted
    # together) can exhaust the host's memory. Only the submission is bounded: once it has
    # returned a job URL, the wait is an in-process poll and stays unbounded.
    # Env-overridable via AUTOSETUP_MAX_CONCURRENT_SUBMISSIONS.
    MAX_CONCURRENT_SUBMISSIONS = 8

    def __init__(
        self,
        project_root: Path,
        config_manager: ConfigManager,
        certora_run_path: str = "certoraRun",
        cloud_server: str | None = None,
        disable_cache: bool = False,
        cancel_jobs_on_cleanup: bool = True,
        stop_on_first_violation: bool = False,
        max_concurrent_submissions: int | None = None,
    ):
        """
        Initialize cloud job manager.

        Args:
            project_root: Root directory of the project
            config_manager: Configuration manager for dependency tracking
            certora_run_path: Path to certoraRun executable
            cloud_server: certoraRun --server value. When None (default), it is
                resolved by POU's cloud_server_for_env() (AISS_ENV, else
                GITHUB_ENVIRONMENT, else prod). Autosetup does not hardcode a server.
            disable_cache: If True, disable caching (useful for tests)
            cancel_jobs_on_cleanup: If True, actually cancel jobs on Certora's servers during cleanup (default: True)
            stop_on_first_violation: If True, cancel a still-running job as soon as any rule is
                VIOLATED (one violation is enough to revise results) instead of waiting for every
                rule to finish. Off by default.
            max_concurrent_submissions: How many certoraRun submission subprocesses may run
                at once. When None (default), read from AUTOSETUP_MAX_CONCURRENT_SUBMISSIONS,
                else MAX_CONCURRENT_SUBMISSIONS.
        """
        super().__init__(project_root, config_manager, use_local_api=False)
        self.component = "CloudRunner"
        self.certora_run_path = certora_run_path
        # Resolve the certoraRun --server: an explicit arg wins; otherwise POU's
        # cloud_server_for_env() decides (AISS_ENV, else GITHUB_ENVIRONMENT, else
        # prod), the same environment the Data API calls use. (CloudProverRunner
        # is only used on the cloud path — the local path uses LocalProverRunner
        # with no server.)
        self.cloud_server = cloud_server if cloud_server is not None else cloud_server_for_env()
        self.disable_cache = disable_cache
        self.cancel_jobs_on_cleanup = cancel_jobs_on_cleanup
        self.job_wait_timeout = self.JOB_TIMEOUT_SECONDS

        # Early-stop configuration (see _build_early_stop_checkers / early_stop.py). Only the
        # preprocessing budget is env-overridable; the probe cadences are fixed constants.
        self.stop_on_first_violation = stop_on_first_violation
        self.preprocessing_budget = int(os.environ.get(
            "AUTOSETUP_PREPROCESSING_BUDGET_SECONDS", self.PREPROCESSING_BUDGET_SECONDS))
        self.preprocessing_probe_interval = self.PREPROCESSING_PROBE_SECONDS
        self.violation_probe_interval = self.VIOLATION_PROBE_SECONDS

        self.max_concurrent_submissions = (
            max_concurrent_submissions
            if max_concurrent_submissions is not None
            else int(os.environ.get(
                "AUTOSETUP_MAX_CONCURRENT_SUBMISSIONS", self.MAX_CONCURRENT_SUBMISSIONS))
        )
        if self.max_concurrent_submissions < 1:
            raise ValueError(
                f"max_concurrent_submissions must be at least 1, got {self.max_concurrent_submissions}")
        # Created on first use, and again if a later call runs on a different event loop: an
        # asyncio.Semaphore that has been waited on belongs to the loop it was waited on in.
        self._submission_semaphore: Optional[asyncio.Semaphore] = None
        self._submission_semaphore_loop: Optional[asyncio.AbstractEventLoop] = None

        # Progress tracking counters (read from spinner thread, written under asyncio lock)
        self._active_jobs = 0
        self._total_completed = 0

    @property
    def active_jobs_count(self) -> int:
        """Number of jobs currently being processed."""
        return self._active_jobs

    @property
    def completed_jobs_count(self) -> int:
        """Number of jobs completed so far."""
        return self._total_completed

    async def get_runner_type(self) -> RunnerType:
        """Get the type of this runner."""
        return RunnerType.CLOUD

    async def _check_with_prover_impl(self, job_spec: ProverJobSpec) -> ProverResult:
        """
        Execute prover on cloud with caching support.

        Args:
            job_spec: Complete job specification

        Returns:
            ProverResult with job status and results
        """
        # Use existing cache key functionality from config_manager
        cache_key = self._get_cache_key(job_spec)

        log_with_contract(
            self.component,
            "info",
            job_spec.contract_name,
            f"Cloud prover request for {job_spec.phase} (cache_key: {cache_key[:16]}...)",
        )

        # Step 1: Check result cache for completed results (fast path)
        if not self.disable_cache:
            cached_result = await self._check_cache(cache_key, job_spec)
            if cached_result:
                self.log(
                    f"Using cached completed result for {job_spec.contract_name}:{job_spec.phase}"
                )
                return cached_result

        # Step 2: Check job URL cache for submitted/running jobs (resume path)
        job_url = None
        if not self.disable_cache:
            submitted_job_handle = await self._check_submission_cache(cache_key)
            if submitted_job_handle:
                job_url = submitted_job_handle.job_id
                self.log(
                    f"Resuming job for {job_spec.contract_name}:{job_spec.phase} - {job_url}"
                )

        # Step 3: If no cached job, submit new job
        submission_result = None
        if not job_url:
            log_with_contract(
                self.component,
                "debug",
                job_spec.contract_name,
                f"Submitting new cloud job for {job_spec.phase}",
            )
            submission_result = await self._submit_new_job(job_spec, cache_key)
            if not submission_result.success:
                # Submission failed - create failed result with full output for filtering check
                return self._create_failed_result_with_output(
                    job_spec,
                    cache_key,
                    "Failed to submit job",
                    submission_result.output,
                    submission_result.return_code,
                )
            else:
                # Success case - get job URL from submission result
                job_url = submission_result.job_url
                assert job_url is not None, (
                    "job_url should not be None when submission is successful"
                )

        # Step 4: Wait for job completion and parse results using ProverOutputAPI
        result = await self._wait_and_parse_job_results(
            job_url, job_spec, cache_key, submission_result
        )

        # Step 5: Cache completed results and clean up submission cache
        if result.success and not self.disable_cache:
            await self._cache_result(cache_key, result)
            await self._remove_submission_cache(cache_key)

        return result

    async def submit_job(
        self, job_spec: ProverJobSpec, pre_execute_callback=None
    ) -> SubmissionResult:
        """Submit job to cloud (or return cached job URL). Fast operation - does not wait."""
        # Check cache BEFORE pre-execute callback (e.g. typechecker fix) to avoid
        # expensive compilation steps when results are already cached.
        # This is safe because the typechecker fix overwrites the config on disk,
        # so on subsequent runs the config is already fixed and the cache key matches.
        cache_key = self._get_cache_key(job_spec)
        if not self.disable_cache:
            cached_result = await self._check_cache(cache_key, job_spec)
            if cached_result:
                self.log(
                    f"Using cached completed result for {job_spec.contract_name}:{job_spec.phase}"
                )
                return SubmissionResult(
                    job_url=cached_result.job_handle.job_id,
                    output="Cached result",
                    return_code=0,
                )
            submitted_job_handle = await self._check_submission_cache(cache_key)
            if submitted_job_handle:
                job_url = submitted_job_handle.job_id
                self.log(
                    f"Resuming job for {job_spec.contract_name}:{job_spec.phase} - {job_url}"
                )
                return SubmissionResult(
                    job_url=job_url,
                    output="Resumed job",
                    return_code=0,
                )

        # Cache miss — apply pre-execute callback (e.g. typechecker fix) before submission
        if pre_execute_callback:
            try:
                pre_execute_callback(job_spec)
            except Exception as e:
                self.log(f"[{job_spec.contract_name}] Pre-execute callback failed: {e}")
                return SubmissionResult(
                    job_url=None,
                    output="",
                    return_code=-1,
                    error_message=f"Pre-execute callback failed: {e}",
                )
            # Recompute cache key — callback may have modified the config file
            cache_key = self._get_cache_key(job_spec)

        log_with_contract(
            self.component,
            "info",
            job_spec.contract_name,
            f"Cloud job submission for {job_spec.phase} (cache_key: {cache_key[:16]}...)",
        )

        # Submit new job
        log_with_contract(
            self.component,
            "debug",
            job_spec.contract_name,
            f"Submitting new cloud job for {job_spec.phase}",
        )
        submission_result = await self._submit_new_job(job_spec, cache_key)
        return submission_result

    async def wait_for_completion(
        self, job_url: str, job_spec: ProverJobSpec, completion_callback=None
    ) -> ProverResult:
        """Wait for job completion and parse results. Blocking operation."""
        cache_key = self._get_cache_key(job_spec)

        # Check if we already have cached results
        if not self.disable_cache:
            cached_result = await self._check_cache(cache_key, job_spec)
            if cached_result:
                self.log(
                    f"Using cached completed result for {job_spec.contract_name}:{job_spec.phase}"
                )

                if completion_callback:
                    completion_callback(cached_result)

                return cached_result

        # Wait for job completion and parse results
        result = await self._wait_and_parse_job_results(job_url, job_spec, cache_key)

        # Cache completed results and clean up submission cache
        if result.success and not self.disable_cache:
            await self._cache_result(cache_key, result)
            await self._remove_submission_cache(cache_key)

        if completion_callback:
            completion_callback(result)

        return result

    async def submit_jobs(
        self, job_specs: List[ProverJobSpec], pre_execute_callback=None
    ) -> List[SubmissionResult]:
        """Submit multiple jobs and return job URLs. Fast operation - does not wait."""
        tasks = [
            self.submit_job(job_spec, pre_execute_callback=pre_execute_callback)
            for job_spec in job_specs
        ]
        results_raw = await asyncio.gather(*tasks, return_exceptions=True)
        # Convert exceptions to SubmissionResults
        processed_results: List[SubmissionResult] = []
        for i, raw_result in enumerate(results_raw):
            if isinstance(raw_result, Exception):
                processed_results.append(SubmissionResult(
                    job_url=None,
                    output=str(raw_result),
                    return_code=-1,
                    error_message=f"Submission failed: {raw_result}"
                ))
            else:
                # raw_result is guaranteed to be SubmissionResult here
                processed_results.append(cast(SubmissionResult, raw_result))
        return processed_results



    async def _create_cancelled_result(
        self, job_spec: ProverJobSpec, job_url: str
    ) -> ProverResult:
        """Helper method to create ProverResult for cancelled jobs."""
        return ProverResult.create_cancelled_result(
            job_spec, job_url, await self.get_runner_type()
        )

    async def _wait_for_tasks_with_early_termination(
        self,
        tasks: List[asyncio.Task],
        job_specs: List[ProverJobSpec],
        early_termination_callback: "EarlyTerminationCallback",
    ) -> List[ProverResult]:
        """Wait for tasks with early termination support."""
        # Create mapping from task to job_spec
        task_to_job_spec = {tasks[i]: job_specs[i] for i in range(len(tasks))}

        completed_results = []
        pending_tasks = set(tasks)

        self.log(f"Starting parallel execution for {len(tasks)} jobs with early termination")

        # Main loop: wait for tasks to complete one by one
        while pending_tasks:
            # Wait for at least one task to complete
            done, pending_tasks = await asyncio.wait(
                pending_tasks, return_when=asyncio.FIRST_COMPLETED
            )

            # Process all completed tasks to collect their results
            newly_completed_results = []
            for task in done:
                try:
                    result = await task
                    completed_results.append(result)
                    newly_completed_results.append(result)
                except Exception as e:
                    self.log(f"Failed to process a prover result: {e}")
                    # Create a failed result for the exception
                    job_spec = task_to_job_spec.get(task)
                    if job_spec:
                        failed_result = self._create_failed_result_for_spec(
                            job_spec, str(e)
                        )
                        completed_results.append(failed_result)
                        newly_completed_results.append(failed_result)

            # Check for early termination
            early_termination_triggered = False
            for result in newly_completed_results:
                if early_termination_callback.should_terminate(
                    result, completed_results
                ):
                    early_termination_triggered = True
                    break

            if early_termination_triggered:
                self.log(
                    f"Early termination triggered. Cancelling {len(pending_tasks)} remaining jobs."
                )

                # Cancel all remaining tasks and create cancelled results
                for pending_task in list(pending_tasks):
                    pending_task.cancel()
                    pending_job_spec = task_to_job_spec[pending_task]

                    # Create cancelled result
                    cancelled_result = await self._create_cancelled_result(
                        pending_job_spec, job_url=""
                    )
                    completed_results.append(cancelled_result)

                # Early termination - return immediately
                return completed_results

        return completed_results

    async def _submit_and_wait_single_job(
        self,
        job_spec: ProverJobSpec,
        completion_callback=None,
        pre_execute_callback=None,
        result_transformer: Optional["ResultTransformer"] = None,
    ) -> ProverResult:
        """Submit and wait for a single job to complete."""
        # Submit the job
        submission_result = await self.submit_job(job_spec, pre_execute_callback=pre_execute_callback)

        # Handle submission exceptions
        if isinstance(submission_result, BaseException):
            self.log(
                f"✗ Exception during submission for {job_spec.contract_name} for {job_spec.phase}: {str(submission_result)}"
            )
            return self._create_failed_result_for_spec(
                job_spec, str(submission_result)
            )

        # Handle submission failures
        if not submission_result.success:
            self.log(
                f"✗ Submission marked as failed for {job_spec.contract_name} for {job_spec.phase}"
            )
            return self._create_failed_result_for_spec_with_output(
                job_spec, submission_result
            )

        # Successfully submitted - wait for completion
        job_url = submission_result.job_url
        assert job_url is not None, (
            "job_url should not be None when submission is successful"
        )
        self.log(
            f"✓ Successfully submitted {job_spec.contract_name} for {job_spec.phase} - job_url: {job_url}"
        )

        # Wait for the job to complete
        result = await self.wait_for_completion(job_url, job_spec, completion_callback)

        # Apply result transformer if provided
        if result_transformer:
            result = self._add_transformed_result(result, result_transformer)

        return result

    async def submit_and_wait_for_jobs_with_transformer(
        self,
        job_specs: List[ProverJobSpec],
        completion_callback=None,
        pre_execute_callback=None,
        early_termination_callback: Optional["EarlyTerminationCallback"] = None,
        result_transformer: Optional["ResultTransformer"] = None,
        use_queue: bool = False,
    ) -> List[ProverResult]:
        """Submit multiple jobs and wait for all to complete. Complete parallel execution.

        If use_queue is True, uses a queue-based approach that allows the completion_callback
        to add new jobs dynamically. The completion_callback will receive (result, job_queue)
        and can call job_queue.put_nowait(new_job_spec) to add jobs.
        """
        if not job_specs:
            return []

        # Use queue-based processing when use_queue is True
        if use_queue:
            return await self._process_jobs_with_queue(
                job_specs,
                completion_callback,
                pre_execute_callback,
                result_transformer,
            )

        self.log(f"🚀 Submitting and processing {len(job_specs)} verification jobs...")

        async def _tracked_submit(spec: ProverJobSpec) -> ProverResult:
            self._active_jobs += 1
            try:
                return await self._submit_and_wait_single_job(
                    spec, completion_callback, pre_execute_callback, result_transformer
                )
            finally:
                self._active_jobs -= 1
                self._total_completed += 1

        # Create tasks for all jobs
        tasks = [asyncio.create_task(_tracked_submit(job_spec)) for job_spec in job_specs]

        # Wait for all jobs with optional early termination
        if early_termination_callback is None:
            # Simple case: wait for all
            results = await asyncio.gather(*tasks)
        else:
            # Complex case: wait with early termination support
            results = await self._wait_for_tasks_with_early_termination(
                tasks, job_specs, early_termination_callback
            )

        # Log completion results
        completed_count = sum(
            1
            for result in results
            if not isinstance(result, Exception)
            and result.success
        )
        self.log(
            f"✅ Completed {completed_count}/{len(job_specs)} jobs successfully"
        )

        return results

    async def _process_jobs_with_queue(
        self,
        initial_job_specs: List[ProverJobSpec],
        completion_callback,
        pre_execute_callback,
        result_transformer: Optional["ResultTransformer"],
    ) -> List[ProverResult]:
        """Process jobs using a queue, allowing dynamic addition of new jobs.

        Uses worker tasks that process jobs from the queue. The completion_callback
        receives (result, job_queue) and can add new jobs via job_queue.put_nowait().
        """
        job_queue: asyncio.Queue[ProverJobSpec] = asyncio.Queue()
        results: List[ProverResult] = []
        results_lock = asyncio.Lock()

        # Add initial jobs to queue
        for job_spec in initial_job_specs:
            await job_queue.put(job_spec)

        initial_count = len(initial_job_specs)
        self.log(f"🚀 Starting queue-based processing with {initial_count} initial jobs...")

        async def worker():
            while True:
                job_spec = await job_queue.get()
                self._active_jobs += 1
                try:
                    result = await self._submit_and_wait_single_job(
                        job_spec,
                        lambda r: completion_callback(r, job_queue) if completion_callback else None,
                        pre_execute_callback,
                        result_transformer,
                    )
                    async with results_lock:
                        results.append(result)
                except Exception as e:
                    self.log(f"Worker error: {e}", "ERROR")
                finally:
                    self._active_jobs -= 1
                    self._total_completed += 1
                    job_queue.task_done()

        # Start worker tasks - one per initial job for full parallelism
        num_workers = len(initial_job_specs) or 1
        workers = [asyncio.create_task(worker()) for _ in range(num_workers)]

        # Wait for all jobs to be processed (join waits for all task_done() calls)
        await job_queue.join()

        # Cancel workers (they're blocked waiting on the empty queue)
        for w in workers:
            w.cancel()

        # Log completion
        completed_count = sum(1 for r in results if r.success)
        total_count = len(results)
        generated_count = total_count - initial_count
        self.log(
            f"✅ Completed {completed_count}/{total_count} jobs successfully "
            f"({initial_count} initial + {generated_count} generated)"
        )

        return results

    async def submit_and_wait_for_jobs(
        self,
        job_specs: List[ProverJobSpec],
        completion_callback=None,
        pre_execute_callback=None,
        early_termination_callback: Optional[EarlyTerminationCallback] = None,
        use_queue: bool = False,
    ) -> List[ProverResult]:
        """
        Submit multiple jobs and wait for all to complete (backward compatibility).

        This method now just calls submit_and_wait_for_jobs_with_transformer
        since ProverResult now includes transformation support.
        """
        return await self.submit_and_wait_for_jobs_with_transformer(
            job_specs=job_specs,
            completion_callback=completion_callback,
            pre_execute_callback=pre_execute_callback,
            early_termination_callback=early_termination_callback,
            result_transformer=None,
            use_queue=use_queue,
        )

    def _add_transformed_result(
        self,
        prover_result: ProverResult,
        result_transformer: Optional[ResultTransformer] = None,
    ) -> ProverResult:
        """Helper method to enrich ProverResult with optional transformation."""
        if result_transformer and not isinstance(prover_result, Exception):
            try:
                prover_result.transformed_result = result_transformer(prover_result)
            except Exception as e:
                self.log(
                    f"Failed to transform result for {prover_result.job_spec.contract_name}: {e}"
                )
                # Continue without transformation
        return prover_result

    def _create_failed_result_for_spec(
        self, job_spec: ProverJobSpec, error_msg: str
    ) -> ProverResult:
        """Create a failed ProverResult for a job spec."""
        import time

        from .runner_types import JobStatus, RunnerType

        job_handle = JobHandle(
            job_id="failed",
            config_file=str(job_spec.config_file.path),
            config_content_hash="failed",
            phase=job_spec.phase,
            submitted_at=time.time(),
            runner_type=RunnerType.CLOUD,
            status=JobStatus.FAILED,
        )

        return ProverResult(
            job_handle=job_handle,
            success=False,
            report_path=None,
            output_data={},
            job_spec=job_spec,
            error_message=error_msg,
            transformed_result=None,
        )

    def _create_failed_result_for_spec_with_output(
        self, job_spec: ProverJobSpec, submission_result: SubmissionResult
    ) -> ProverResult:
        """Create a failed ProverResult for a job spec with full output data."""
        import time

        from .runner_types import JobStatus, RunnerType

        job_handle = JobHandle(
            job_id="failed",
            config_file=str(job_spec.config_file.path),
            config_content_hash="failed",
            phase=job_spec.phase,
            submitted_at=time.time(),
            runner_type=RunnerType.CLOUD,
            status=JobStatus.FAILED,
        )

        return ProverResult(
            job_handle=job_handle,
            success=False,
            report_path=None,
            output_data={
                "output": submission_result.output,
                "return_code": submission_result.return_code,
            },
            job_spec=job_spec,
            error_message=submission_result.error_message or "No job URL returned",
            transformed_result=None,
        )

    def _get_submission_semaphore(self) -> asyncio.Semaphore:
        """The semaphore that bounds concurrent certoraRun submissions on the running loop."""
        loop = asyncio.get_running_loop()
        if self._submission_semaphore is None or self._submission_semaphore_loop is not loop:
            self._submission_semaphore = asyncio.Semaphore(self.max_concurrent_submissions)
            self._submission_semaphore_loop = loop
        return self._submission_semaphore

    async def _run_certora_once(self, cmd: list[str]) -> tuple[str, int]:
        """Run one certoraRun submission; its combined output and return code.

        At most ``max_concurrent_submissions`` of these subprocesses run at once. The slot is
        held only while the subprocess lives, so a retry's back-off does not hold one."""
        async with self._get_submission_semaphore():
            self.log(f"Executing: {' '.join(cmd)}")
            process = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
                cwd=self.project_root,
                # certoraRun starts solc and a JVM typechecker. Its own process group lets one
                # signal reach all of them.
                process_group=0,
            )
            timeout = None if _waits_for_results(cmd) else self.SUBMISSION_TIMEOUT_SECONDS
            try:
                stdout, _ = await asyncio.wait_for(process.communicate(), timeout)
            except asyncio.TimeoutError:
                await self._kill_process_group(process)
                return (
                    f"ERROR: certoraRun did not finish compiling and uploading within {timeout} seconds",
                    -1,
                )
            except asyncio.CancelledError:
                # Kill and reap the whole tree before the slot is released, so a cancelled
                # submission leaves no compile running.
                await self._kill_process_group(process)
                raise
        return (stdout.decode("utf-8") if stdout else ""), (process.returncode if process.returncode is not None else -1)

    @staticmethod
    async def _kill_process_group(process: asyncio.subprocess.Process) -> None:
        """Kill ``process`` and every process in its group, then reap it."""
        if process.returncode is None:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        await process.wait()

    async def _run_certora_with_retry(
        self, cmd: list[str], contract_name: str
    ) -> tuple[str, int]:
        """Run a certoraRun submission, resubmitting after a transient server error
        (``_is_transient_submission_error``) up to ``SUBMISSION_ATTEMPTS`` times in all."""
        output, return_code = await self._run_certora_once(cmd)
        for attempt in range(2, SUBMISSION_ATTEMPTS + 1):
            if extract_job_url(output) or not _is_transient_submission_error(output):
                break
            delay = SUBMISSION_RETRY_DELAY_S * (attempt - 1)
            log_with_contract(
                self.component,
                "info",
                contract_name,
                f"Transient server error on submission; retrying in {delay}s "
                f"(attempt {attempt}/{SUBMISSION_ATTEMPTS})",
            )
            await asyncio.sleep(delay)
            output, return_code = await self._run_certora_once(cmd)
        return output, return_code

    def _build_submission_command(self, job_spec: ProverJobSpec) -> list[str]:
        """The certoraRun command line that submits ``job_spec`` to the cloud.

        certoraRun is told not to wait for the job's results (``--wait_for_results none``), so it
        exits once the job is uploaded and its URL printed; ``_wait_and_parse_job_results`` then
        tracks the job by polling the job API, and no certoraRun process stays alive while the
        job runs. A caller that sets ``--wait_for_results`` in ``extra_args`` keeps its value."""
        extra_args = job_spec.extra_args or []
        # Build certoraRun command for cloud execution with server and version flags
        cmd = [self.certora_run_path, str(job_spec.config_file.path)]
        extra_server = _extra_args_server(extra_args)
        if extra_server is None:
            cmd += ["--server", self.cloud_server]
        elif extra_server != (env_server := cloud_server_for_env()):
            self.log(
                f"--server {extra_server} in extra_args differs from the environment server {env_server}. "
                f"The job status and the results use the environment server.",
                "ERROR",
            )

        # Append extra_args if present
        cmd.extend(extra_args)

        # Append msg if present
        if job_spec.msg:
            cmd.extend(["--msg", job_spec.msg])

        # Submit without waiting for results, unless the caller chose otherwise
        if not _has_flag(extra_args, "--wait_for_results"):
            cmd += ["--wait_for_results", "none"]
        return cmd

    async def _submit_new_job(
        self, job_spec: ProverJobSpec, cache_key: str
    ) -> SubmissionResult:
        """Execute cloud certoraRun command."""
        # Create job handle for result tracking
        job_handle = JobHandle(
            job_id="",  # Will be updated with job URL after execution
            config_file=str(job_spec.config_file.path),
            config_content_hash=cache_key,
            phase=job_spec.phase,
            submitted_at=time.time(),
            runner_type=RunnerType.CLOUD,
            status=JobStatus.SUBMITTED,
        )

        start_time = time.time()

        try:
            cmd = self._build_submission_command(job_spec)
            output, return_code = await self._run_certora_with_retry(cmd, job_spec.contract_name)
            duration = time.time() - start_time

            # Check for symlink creation error which is not a real failure
            # This can appear in either stdout or stderr
            has_symlink_error = (
                "Failed to create the '.certora_internal/latest' symlink" in output
                and "[Errno 17] File exists" in output
            )

            # For cloud jobs, always try to extract job URL regardless of return code
            job_url = extract_job_url(output)
            # A --split_rules conf makes certoraRun submit one job per rule and print each URL;
            # job_url is then just one of them. Capture the whole set so the wait and read-back
            # cover every sibling. Only split runs are multi-job, so key off the conf's split_rules
            # (a job can also belong to an unrelated execution-level group, which is not this).
            job_urls = (
                extract_job_urls_from_text(output)
                if _conf_has_split_rules(job_spec)
                else None
            )

            if return_code == 0 or has_symlink_error or job_url:
                if has_symlink_error:
                    self.log(
                        f"Symlink race condition detected but handled gracefully for {job_spec.contract_name}"
                    )
                if job_url:
                    job_handle.job_id = job_url
                    job_handle.status = JobStatus.SUBMITTED

                    # Cache the submitted job for resume functionality
                    if not self.disable_cache:
                        await self._cache_submitted_job(cache_key, job_handle)

                    log_with_contract(
                        self.component,
                        "info",
                        job_spec.contract_name,
                        f"Cloud job submitted successfully in {duration:.1f}s - {job_url}",
                    )

                    if job_urls and len(job_urls) > 1:
                        log_with_contract(
                            self.component,
                            "info",
                            job_spec.contract_name,
                            f"Run split into {len(job_urls)} per-rule jobs "
                            f"(representative {job_url})",
                        )

                    return SubmissionResult(
                        job_url=job_url,
                        output=output,
                        return_code=return_code,
                        job_urls=job_urls,
                    )
                else:
                    self.log(
                        f"❌ No job URL found in certoraRun output for {job_spec.contract_name}:{job_spec.phase}"
                    )
                    return SubmissionResult(
                        job_url=None,
                        output=output,
                        return_code=return_code,
                        error_message="No job URL found in certoraRun output",
                    )
            else:
                # Failure - log error and return failure info for filtering check
                error_msg = self._extract_error_message(output, return_code)
                self.log(
                    f"Cloud job submission failed after {duration:.1f}s: {error_msg}"
                )
                # Log output for debugging CI issues (truncated to avoid log spam)
                output_preview = output[:1000] + "..." if len(output) > 1000 else output
                self.log(f"certoraRun output: {output}")

                return SubmissionResult(
                    job_url=None,
                    output=output,
                    return_code=return_code,
                    error_message=error_msg,
                )

        except Exception as e:
            duration = time.time() - start_time
            error_msg = f"Cloud job submission failed: {str(e)}"
            self.log(error_msg)
            return SubmissionResult(
                job_url=None,
                output=str(e),
                return_code=-1,
                error_message=error_msg,
            )

    async def _wait_and_parse_job_results(
        self,
        job_url: str,
        job_spec: ProverJobSpec,
        cache_key: str,
        submission_result: Optional[SubmissionResult] = None,
    ) -> ProverResult:
        """Wait for job completion and parse results using ProverOutputAPI."""
        start_time = time.time()

        # Create job handle for tracking
        job_handle = JobHandle(
            job_id=job_url,
            config_file=str(job_spec.config_file.path),
            config_content_hash=cache_key,
            phase=job_spec.phase,
            submitted_at=start_time,
            runner_type=RunnerType.CLOUD,
            status=JobStatus.RUNNING,
        )

        # A --split_rules run is several per-rule jobs; job_url is only one of them. Wait for every
        # one and hand the whole list to the caller through output_data for its own read-back. The
        # single-job parse/early-stop path below runs only for an ordinary (single-job) run.
        job_urls = submission_result.job_urls if submission_result else None
        if job_urls:
            return await self._wait_and_record_split(
                job_urls, job_url, job_handle, job_spec, submission_result, start_time
            )

        try:
            # Initialize ProverOutputAPI
            prover_api = ProverOutputAPI(use_local=False)

            log_with_contract(
                self.component,
                "info",
                job_spec.contract_name,
                f"Waiting for job completion: {job_url}",
            )

            # Wait for job completion with configurable timeout
            job_wait_timeout = self.job_wait_timeout
            success, early_stop = await self._wait_for_job_completion_with_api(
                prover_api, job_url, job_wait_timeout
            )

            duration = time.time() - start_time

            # Fresh run (cache hits short-circuit before this method) — record the prover's
            # server-reported runtime and read its start/finish timestamps from the same
            # JobInfo. Best-effort; the exception path below has nothing to record anyway.
            prover_start_time = None
            prover_finish_time = None
            try:
                job_info = prover_api.get_job_info(job_url)
                self._record_prover_runtime_seconds(job_info.runtime)
                prover_start_time = getattr(job_info, "start_time", None)
                prover_finish_time = getattr(job_info, "finish_time", None)
            except Exception as e:
                self.log(f"Could not record prover runtime for usage ledger: {e}", "DEBUG")

            if early_stop is not None:
                # A checker ended the wait before the job reached a terminal status (and the
                # loop cancelled it if the checker asked). Not a failure — record it plainly.
                job_handle.status = JobStatus.EARLY_STOPPED
                msg = (
                    f"Job stopped early ({early_stop.reason}): {early_stop.message}; "
                    f"job {'cancelled' if early_stop.cancel else 'left running'} after {duration:.1f}s"
                )
                log_with_contract(self.component, "info", job_spec.contract_name, msg)

                # Collect whatever rule results the job produced the standard way (empty for a
                # preprocessing stall; the violation and any finished rules for a first violation).
                rule_results = self.parse_rule_results_from_job(job_url)

                # Drop the cached submission so a deliberate future run submits fresh instead
                # of re-attaching to this job.
                if early_stop.drop_submission_cache and not self.disable_cache:
                    await self._remove_submission_cache(cache_key)

                return ProverResult(
                    job_handle=job_handle,
                    success=False,
                    report_path=None,
                    output_data={
                        "job_url": job_url,
                        "output": submission_result.output if submission_result else "",
                        "return_code": submission_result.return_code
                        if submission_result
                        else 0,
                        "rule_count": len(rule_results),
                        "prover_start_time": prover_start_time,
                        "prover_finish_time": prover_finish_time,
                    },
                    job_spec=job_spec,
                    stopped_early=True,
                    early_stop_reason=early_stop.reason,
                    rule_results=rule_results,
                    duration=duration,
                    transformed_result=None,
                )

            if success:
                # Job completed successfully, parse results
                job_handle.status = JobStatus.COMPLETED

                log_with_contract(
                    self.component,
                    "info",
                    job_spec.contract_name,
                    f"Job completed successfully in {duration:.1f}s, parsing results...",
                )

                # Parse rule results using the inherited method
                rule_results = self.parse_rule_results_from_job(job_url)

                # Extract unresolved calls using the existing method (same as LocalRunner)
                unresolved_calls = self.extract_unresolved_calls(job_url)

                # Fetch parsed alerts using ProverOutputAPI
                alerts = []
                try:
                    alerts = prover_api.get_alerts(job_url)
                except Exception as e:
                    self.log(
                        f"Failed to fetch alerts for {job_url}: {e}", "WARNING"
                    )
                    # Continue without alerts - not a critical failure

                # Extract unresolved calls for setup completeness checking
                unresolved_calls = []
                try:
                    unresolved_calls = self.extract_unresolved_calls(job_url)
                except Exception as e:
                    self.log(
                        f"Failed to extract unresolved calls for {job_url}: {e}", "WARNING"
                    )
                    # Continue without unresolved calls - not a critical failure

                return ProverResult(
                    job_handle=job_handle,
                    success=True,
                    report_path=None,  # Could be extracted from ProverAPI if needed
                    output_data={
                        "job_url": job_url,
                        "rule_count": len(rule_results),
                        "output": submission_result.output if submission_result else "",
                        "return_code": submission_result.return_code
                        if submission_result
                        else 0,
                        "unresolved_calls": unresolved_calls,
                        "prover_start_time": prover_start_time,
                        "prover_finish_time": prover_finish_time,
                    },
                    job_spec=job_spec,
                    rule_results=rule_results,
                    alerts=alerts,
                    duration=duration,
                    transformed_result=None,
                )
            else:
                # Job failed or timed out
                job_handle.status = JobStatus.FAILED
                error_msg = f"Job failed or timed out after {duration:.1f}s"

                log_with_contract(
                    self.component,
                    "error",
                    job_spec.contract_name,
                    error_msg,
                )

                return ProverResult(
                    job_handle=job_handle,
                    success=False,
                    report_path=None,
                    output_data={
                        "job_url": job_url,
                        "output": submission_result.output if submission_result else "",
                        "return_code": submission_result.return_code
                        if submission_result
                        else 0,  # If we have a job URL, submission was successful
                    },
                    job_spec=job_spec,
                    error_message=error_msg,
                    duration=duration,
                    transformed_result=None,
                )

        except Exception as e:
            duration = time.time() - start_time
            error_msg = f"Error waiting for job completion: {str(e)}"
            job_handle.status = JobStatus.FAILED

            log_with_contract(
                self.component,
                "error",
                job_spec.contract_name,
                error_msg,
            )

            return ProverResult(
                job_handle=job_handle,
                success=False,
                report_path=None,
                output_data={"job_url": job_url},
                job_spec=job_spec,
                error_message=error_msg,
                duration=duration,
                transformed_result=None,
            )

    def _build_early_stop_checkers(
        self, prover_api: ProverOutputAPI, job_url: str
    ) -> List[EarlyStopChecker]:
        """Build the ordered list of early-stop conditions to consult while a job runs.

        Order is precedence when two conditions somehow fire on the same tick; in practice they
        are disjoint in time (the preprocessing check fires only while there are no rules yet,
        the violation check only once rules exist). An empty list means the wait polls to the
        job's terminal status with no early stop.
        """
        checkers: List[EarlyStopChecker] = []
        if self.preprocessing_budget > 0:
            checkers.append(PreprocessingCheck(
                prover_api,
                job_url,
                budget_seconds=self.preprocessing_budget,
                probe_interval_seconds=self.preprocessing_probe_interval,
                log=self.log,
            ))
        if self.stop_on_first_violation:
            checkers.append(FirstViolationCheck(
                prover_api,
                job_url,
                probe_interval_seconds=self.violation_probe_interval,
                log=self.log,
            ))
        return checkers

    async def _run_early_stop_checkers(
        self, checkers: List[EarlyStopChecker], job_info: Any
    ) -> Optional[EarlyStop]:
        """Consult each checker for the current poll tick; the first to return a decision wins.

        Each checker's ``observe`` runs in the poll executor with a bounded timeout so a hung
        probe cannot stall the wait loop — a timed-out or raising checker is treated as "no
        decision this tick" and retried next tick.
        """
        for checker in checkers:
            try:
                decision = await asyncio.wait_for(
                    asyncio.get_event_loop().run_in_executor(None, checker.observe, job_info),
                    timeout=60,
                )
            except asyncio.TimeoutError:
                decision = None  # probe hung; try again next tick
            except Exception as e:
                self.log(f"Early-stop checker {type(checker).__name__} raised: {e}", "WARNING")
                decision = None
            if decision is not None:
                return decision
        return None

    async def _wait_and_record_split(
        self,
        job_urls: List[str],
        job_url: Optional[str],
        job_handle: JobHandle,
        job_spec: ProverJobSpec,
        submission_result: Optional[SubmissionResult],
        start_time: float,
    ) -> ProverResult:
        """Wait for every job of a --split_rules run to finish, and return a result carrying the
        full URL list in ``output_data`` for the caller's own read-back.

        Each per-rule job checks only a subset of the rules, so this does not parse rules here — it
        establishes that all jobs are done and records their URLs (the caller reads each back)."""
        prover_api = ProverOutputAPI(use_local=False)
        log_with_contract(
            self.component,
            "info",
            job_spec.contract_name,
            f"Waiting for {len(job_urls)} per-rule split jobs to finish",
        )
        all_succeeded = await self._wait_for_urls_completion(
            prover_api, job_urls, self.job_wait_timeout
        )
        duration = time.time() - start_time

        # Best-effort: record the split's total prover runtime for the usage ledger.
        try:
            runtime = self._urls_runtime_seconds(prover_api, job_urls)
            if runtime is not None:
                self._record_prover_runtime_seconds(runtime)
        except Exception as e:  # noqa: BLE001 - usage accounting must not fail the run
            self.log(f"Could not record split-run runtime: {e}", "DEBUG")

        job_handle.status = JobStatus.COMPLETED if all_succeeded else JobStatus.FAILED
        output_data = {
            "job_url": job_url,
            "job_urls": job_urls,
            "output": submission_result.output if submission_result else "",
            "return_code": submission_result.return_code if submission_result else 0,
        }
        if all_succeeded:
            log_with_contract(
                self.component,
                "info",
                job_spec.contract_name,
                f"All {len(job_urls)} split jobs completed in {duration:.1f}s",
            )
            return ProverResult(
                job_handle=job_handle,
                success=True,
                report_path=None,
                output_data=output_data,
                job_spec=job_spec,
            )
        # A job failing, timing out or stopping early does not lose the others: the caller reads
        # back whatever each job produced. success=False only flags that not all ran cleanly.
        self.log("Not every split job completed successfully", "WARNING")
        return ProverResult(
            job_handle=job_handle,
            success=False,
            report_path=None,
            output_data=output_data,
            job_spec=job_spec,
            error_message="not every --split_rules job completed successfully",
        )

    async def _wait_for_urls_completion(
        self, prover_api: ProverOutputAPI, job_urls: List[str], timeout_seconds: int
    ) -> bool:
        """Wait for all of a split run's jobs by running the single-job wait on each concurrently —
        same completion test, auth-retry and early-stop as an ordinary run. Returns True when every
        job finished successfully, False if any failed, timed out or stopped early."""
        import asyncio

        results = await asyncio.gather(
            *(
                self._wait_for_job_completion_with_api(prover_api, url, timeout_seconds)
                for url in job_urls
            )
        )
        return all(success for success, _early_stop in results)

    def _urls_runtime_seconds(
        self, prover_api: ProverOutputAPI, job_urls: List[str]
    ) -> Optional[float]:
        """Sum of the split jobs' prover runtimes in seconds, or None when none is available."""
        runtimes: List[float] = []
        for url in job_urls:
            try:
                job_info = prover_api.get_job_info(url)
            except Exception:  # noqa: BLE001 - best-effort accounting
                continue
            value = getattr(job_info, "runtime", None)
            if isinstance(value, (int, float)):
                runtimes.append(float(value))
        return sum(runtimes) if runtimes else None

    async def _wait_for_job_completion_with_api(
        self, prover_api: ProverOutputAPI, job_url: str, timeout_seconds: int
    ) -> tuple[bool, Optional[EarlyStop]]:
        """Wait for job completion using ProverOutputAPI.

        Returns:
            Tuple of ``(success, early_stop)``. ``early_stop`` is None on a normal
            completion/failure/timeout; when an early-stop checker fired it holds that
            checker's decision (and ``success`` is False). The caller reads prover
            start/finish timestamps from the job info it fetches separately.
        """
        import asyncio

        start_time = time.time()
        poll_interval = 10  # Poll every 10 seconds for faster completion detection
        # Authentication errors in a row before the wait stops polling; any status read resets it.
        max_consecutive_auth_errors = 3
        auth_retry_interval = 5
        consecutive_auth_errors = 0

        # Conditions that can end the wait before the job reaches a terminal status
        # (preprocessing stall, first violation, ...). Empty ⇒ no early stop.
        early_stop_checkers = self._build_early_stop_checkers(prover_api, job_url)

        while time.time() - start_time < timeout_seconds:
            try:
                # Check job status using ProverOutputAPI with timeout
                elapsed = time.time() - start_time

                call_start = time.time()
                try:
                    # Wrap the API call with a timeout to prevent infinite hanging
                    job_info = await asyncio.wait_for(
                        asyncio.get_event_loop().run_in_executor(
                            None, prover_api.get_job_info, job_url
                        ),
                        timeout=60,  # 60 second timeout for each API call
                    )
                    call_duration = time.time() - call_start
                except asyncio.TimeoutError:
                    call_duration = time.time() - call_start
                    self.log(
                        f"❌ [{elapsed:.1f}s] get_job_info timed out after {call_duration:.1f}s"
                    )
                    continue  # Skip this iteration and try again

                consecutive_auth_errors = 0
                if job_info and hasattr(job_info, "status"):
                    self.log(f"📊 Job status for {job_url}: {job_info.status}", "DEBUG")
                    # Log additional job info if available
                    prover_start = getattr(job_info, "start_time", None)
                    prover_finish = getattr(job_info, "finish_time", None)
                    if prover_start is not None:
                        self.log(f"   Start time: {prover_start}", "DEBUG")
                    if prover_finish is not None:
                        self.log(f"   Finish time: {prover_finish}", "DEBUG")
                    if job_info.status in [ProverJobStatus.SUCCEEDED, ProverJobStatus.HALTED]:
                        # Note: HALTED jobs are treated as successful in PreAudit because they often contain
                        # partial results for some rules that can still be analyzed
                        self.log(f"Job completed successfully: {job_url}")
                        return True, None
                    elif job_info.status in [ProverJobStatus.FAILED, ProverJobStatus.CANCELED, ProverJobStatus.SERVICE_UNAVAILABLE, ProverJobStatus.UPLOAD_FAILED]:
                        self.log(f"Job failed with status {job_info.status}: {job_url}")
                        return False, None
                    # Check if job has completed but with an unrecognized status
                    elif hasattr(job_info, "is_completed") and job_info.is_completed:
                        self.log(
                            f"❌ Job completed with unrecognized status '{job_info.status}' - "
                            f"treating as failed: {job_url}",
                            "WARNING"
                        )
                        return False, None

                    # Status is non-terminal ('RUNNING', 'QUEUED', ...). Consult the early-stop
                    # checkers; if one fires, cancel the job (when it asked) and end the wait.
                    early_stop = await self._run_early_stop_checkers(early_stop_checkers, job_info)
                    if early_stop is not None:
                        self.log(
                            f"⏱ Early stop ({early_stop.reason}) for {job_url}: {early_stop.message}",
                            "INFO",
                        )
                        if early_stop.cancel:
                            if not await self._cancel_cloud_job(job_url):
                                self.log(f"Could not cancel {job_url}; abandoning it anyway", "WARNING")
                        return False, early_stop
                else:
                    self.log(f"No job info returned for {job_url}")

                # Wait before next poll
                await asyncio.sleep(poll_interval)

            except Exception as e:
                self.log(f"Error checking job status for {job_url}: {e}", "WARNING")
                # If there are persistent authentication issues, assume job completed
                if "authentication" in str(e).lower() or "keyring" in str(e).lower():
                    consecutive_auth_errors += 1
                    if consecutive_auth_errors >= max_consecutive_auth_errors:
                        self.log(
                            f"Authentication issue detected, assuming job completed: {job_url}"
                        )
                        return True, None
                    await asyncio.sleep(auth_retry_interval)
                    continue
                await asyncio.sleep(poll_interval)

        # Timeout reached
        self.log(f"Job completion timeout after {timeout_seconds}s", "WARNING")
        return False, None

    def _create_failed_result(
        self, job_spec: ProverJobSpec, cache_key: str, error_msg: str
    ) -> ProverResult:
        """Create a failed ProverResult."""
        job_handle = JobHandle(
            job_id="failed",
            config_file=str(job_spec.config_file.path),
            config_content_hash=cache_key,
            phase=job_spec.phase,
            submitted_at=time.time(),
            runner_type=RunnerType.CLOUD,
            status=JobStatus.FAILED,
        )

        return ProverResult(
            job_handle=job_handle,
            success=False,
            report_path=None,
            output_data={},
            job_spec=job_spec,
            error_message=error_msg,
            transformed_result=None,
        )

    def _create_failed_result_with_output(
        self,
        job_spec: ProverJobSpec,
        cache_key: str,
        error_msg: str,
        output: str,
        return_code: int,
    ) -> ProverResult:
        """Create a failed ProverResult with full output for filtering check."""
        job_handle = JobHandle(
            job_id="failed",
            config_file=str(job_spec.config_file.path),
            config_content_hash=cache_key,
            phase=job_spec.phase,
            submitted_at=time.time(),
            runner_type=RunnerType.CLOUD,
            status=JobStatus.FAILED,
        )

        return ProverResult(
            job_handle=job_handle,
            success=False,
            report_path=None,
            output_data={
                "output": output,
                "return_code": return_code,
            },
            job_spec=job_spec,
            error_message=error_msg,
            transformed_result=None,
        )

    def _extract_error_message(self, output: str, return_code: int) -> str:
        """Extract meaningful error message from failed execution.

        Uses a tiered match so genuine errors win over warnings whose text
        happens to contain "error" (e.g. "WARNING: Could not find storage
        layout for IErrors ...").
        """
        if not output:
            return f"Cloud prover failed with return code {return_code}"

        # Tier A — explicit error prefixes.
        tier_a_prefixes = ("ERROR:", "CRITICAL:", "Error:")
        # Tier B — known-fatal phrases that always indicate a real failure.
        tier_b_phrases = (
            "does not contain a Certora key",
            "Stack too deep",
            "CompilerError",
            "Encountered an exception",
            "Traceback",
        )
        # Tier C — substring match like the old heuristic, but skip diagnostic-only lines.
        tier_c_substrings = ("error", "failed", "exception")
        tier_c_skip_prefixes = ("WARNING:", "INFO:")

        tier_a: list[str] = []
        tier_b: list[str] = []
        tier_c: list[str] = []
        for raw in output.split("\n"):
            line = raw.strip()
            if not line:
                continue
            if line.startswith(tier_a_prefixes):
                tier_a.append(line)
                continue
            if any(phrase in line for phrase in tier_b_phrases):
                tier_b.append(line)
                continue
            if line.startswith(tier_c_skip_prefixes):
                continue
            lowered = line.lower()
            if any(needle in lowered for needle in tier_c_substrings):
                tier_c.append(line)

        for tier in (tier_a, tier_b, tier_c):
            if tier:
                return "; ".join(tier[:3])

        # Fallback to generic error with return code
        return f"Cloud prover failed with return code {return_code}"

    async def cleanup_completed_jobs(self) -> None:
        """Clean up tracking data for completed jobs."""
        # Simplified implementation - no persistent job tracking
        self.log("Cloud runner cleanup completed")
        pass

    async def cleanup_all_running_jobs(self) -> int:
        """
        Clean up all running/submitted jobs tracked in submission cache.

        Behavior controlled by self.cancel_jobs_on_cleanup:
        - If True: Cancel jobs on Certora's servers and remove submission cache for cancelled jobs
        - If False: Do nothing (jobs continue running, local tracking preserved)

        Returns:
            Number of jobs successfully cancelled (0 if cancel_jobs_on_cleanup is False)
        """
        # Find all submission cache files on the cache filesystem (S3 prefix in SaaS,
        # local in CLI) — matches where _cache_submitted_job persists them.
        fs = get_fs()
        submission_cache_pattern = f"{cache_path(DIR_CERTORA_INTERNAL, DIR_JOB_RESULT_CACHE)}/*_submission.json"
        cache_files = [str(p) for p in fs.glob(submission_cache_pattern)]

        if not cache_files:
            self.log("No running jobs found in submission cache", "DEBUG")
            return 0

        self.log(f"Found {len(cache_files)} submitted/running jobs in cache")

        cancelled_count = 0

        for cache_file_path in cache_files:
            try:
                # Read cache data
                with fs.open(cache_file_path, "r") as f:
                    cached_data = json.load(f)

                job_handle = JobHandle.from_dict(cached_data["job_handle"])
                job_url = job_handle.job_id

                self.log(f"Processing job: {job_url}")

                # Cancel the job if configured to do so
                if self.cancel_jobs_on_cleanup:
                    success = await self._cancel_cloud_job(job_url)
                    if success:
                        cancelled_count += 1
                        # Remove submission cache only if cancellation succeeded
                        fs.rm(cache_file_path)
                        self.log(f"✓ Cancelled job and removed cache: {job_url}")
                    else:
                        self.log(f"✗ Failed to cancel job: {job_url}", "WARNING")
                        self.log(f"Removing remaining cache file {cache_file_path} to avoid stale tracking", "DEBUG")
                        fs.rm(cache_file_path)

            except Exception as e:
                self.log(
                    f"Error processing cache file {cache_file_path}: {e}", "WARNING"
                )

        if self.cancel_jobs_on_cleanup:
            self.log(
                f"Cleanup complete: cancelled {cancelled_count}/{len(cache_files)} jobs"
            )
        else:
            self.log(
                "Cleanup complete: no jobs cancelled (cancel_jobs_on_cleanup=False)"
            )

        return cancelled_count

    async def _cancel_cloud_job(self, job_url: str) -> bool:
        """
        Cancel a cloud job using Certora's API.

        Args:
            job_url: The job URL to cancel

        Returns:
            True if cancellation succeeded, False otherwise
        """
        try:
            # Initialize ProverOutputAPI - call synchronously since we're already in async
            prover_api = ProverOutputAPI(use_local=False)

            # Try to cancel using the API - call directly without executor
            if hasattr(prover_api, "cancel_job"):
                # Call synchronously - the method itself is likely synchronous
                result = prover_api.cancel_job(job_url)
                # it looks like this very simple transformation to bool happens to be correct by accident:
                # when cancelling fails, the result we get is an empty list,
                # when it succeeds, it is a list with one element of the form [{'id': '<the id>', 'accepted': False}]
                # why False? Who knows. If this endpoint ever starts returning something more sane, this will break
                return bool(result)
            else:
                self.log("ProverOutputAPI does not have cancel_job method", "WARNING")
                return False

        except Exception as e:
            self.log(f"Exception while cancelling job {job_url}: {e}", "WARNING")
            return False
