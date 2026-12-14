"""CloudProverRunner submits without waiting for results, and bounds concurrent submissions."""

import asyncio
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from certora_autosetup.utils import cloud_runner as CR
from certora_autosetup.utils.cloud_runner import CloudProverRunner

JOB_URL = "https://prover.certora.com/output/22224/0f62e8b047ff4cc8899c52ad3630fcad"


def _runner(tmp_path: Path, **kwargs) -> CloudProverRunner:
    return CloudProverRunner(
        project_root=tmp_path,
        config_manager=MagicMock(),
        cloud_server="staging",
        disable_cache=True,
        **kwargs,
    )


def _spec(tmp_path: Path, name: str = "Token", extra_args: list[str] | None = None):
    return SimpleNamespace(
        config_file=SimpleNamespace(path=tmp_path / f"{name}.conf"),
        extra_args=extra_args,
        msg=None,
        contract_name=name,
        phase="verification",
    )


def _value_after(cmd: list[str], flag: str) -> list[str]:
    return [cmd[i + 1] for i, arg in enumerate(cmd) if arg == flag]


def test_submission_does_not_wait_for_results_outside_ci(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The runner is built first: without CI, the job API client's login reads the keyring,
    # and CI hosts have none.
    runner = _runner(tmp_path)
    monkeypatch.delenv("CI", raising=False)
    cmd = runner._build_submission_command(_spec(tmp_path))
    assert _value_after(cmd, "--wait_for_results") == ["none"]


@pytest.mark.parametrize("extra_args", [
    ["--wait_for_results", "all"],
    ["--wait_for_results=all"],
])
def test_a_callers_wait_for_results_is_kept(tmp_path: Path, extra_args: list[str]) -> None:
    cmd = _runner(tmp_path)._build_submission_command(_spec(tmp_path, extra_args=extra_args))
    assert "none" not in cmd
    assert sum(arg.startswith("--wait_for_results") for arg in cmd) == 1


def test_the_submission_limit_comes_from_the_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AUTOSETUP_MAX_CONCURRENT_SUBMISSIONS", "3")
    assert _runner(tmp_path).max_concurrent_submissions == 3
    assert _runner(tmp_path, max_concurrent_submissions=5).max_concurrent_submissions == 5


def test_the_default_submission_limit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("AUTOSETUP_MAX_CONCURRENT_SUBMISSIONS", raising=False)
    assert _runner(tmp_path).max_concurrent_submissions == CloudProverRunner.MAX_CONCURRENT_SUBMISSIONS


@pytest.mark.asyncio
async def test_at_most_the_limit_of_submissions_run_at_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    limit, jobs = 3, 12
    running = 0
    peak = 0

    class FakeProcess:
        returncode = 0

        async def communicate(self) -> tuple[bytes, None]:
            nonlocal running, peak
            running += 1
            peak = max(peak, running)
            # Yield a few times so every other submission gets the chance to start.
            for _ in range(5):
                await asyncio.sleep(0)
            running -= 1
            return f"Job submitted to server\n{JOB_URL}\n".encode(), None

    async def fake_exec(*_args, **_kwargs) -> FakeProcess:
        return FakeProcess()

    monkeypatch.setattr(CR.asyncio, "create_subprocess_exec", fake_exec)
    runner = _runner(tmp_path, max_concurrent_submissions=limit)
    results = await asyncio.gather(*(
        runner._submit_new_job(_spec(tmp_path, f"C{i}"), f"key{i}") for i in range(jobs)
    ))

    assert all(r.success and r.job_url == JOB_URL for r in results)
    assert peak == limit


def test_one_runner_submits_from_several_event_loops(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """One runner may serve several asyncio.run calls, each with its own event loop."""

    class FakeProcess:
        returncode = 0

        async def communicate(self) -> tuple[bytes, None]:
            await asyncio.sleep(0)
            return f"{JOB_URL}\n".encode(), None

    async def fake_exec(*_args, **_kwargs) -> FakeProcess:
        return FakeProcess()

    monkeypatch.setattr(CR.asyncio, "create_subprocess_exec", fake_exec)
    runner = _runner(tmp_path, max_concurrent_submissions=1)

    async def submit_three():
        return await asyncio.gather(*(
            runner._submit_new_job(_spec(tmp_path, f"C{i}"), f"key{i}") for i in range(3)
        ))

    for _ in range(2):
        assert all(r.success for r in asyncio.run(submit_three()))
