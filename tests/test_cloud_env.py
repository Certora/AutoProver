"""One run uses one Certora environment: the certoraRun server and the Data API agree."""
import os
from unittest.mock import MagicMock

import pytest

from certora_autosetup.utils.cloud_runner import CloudProverRunner, _extra_args_server
from composer.prover.cloud import pin_cloud_env


def test_cloud_server_follows_aiss_env_before_github_environment(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    monkeypatch.setenv("AISS_ENV", "dev")
    monkeypatch.setenv("GITHUB_ENVIRONMENT", "staging")
    runner = CloudProverRunner(project_root=tmp_path, config_manager=MagicMock(), disable_cache=True)
    assert runner.cloud_server == "vaas-dev"


def test_pin_cloud_env_writes_the_resolved_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AISS_ENV", "")  # so monkeypatch restores it after pin_cloud_env sets it
    monkeypatch.delenv("AISS_ENV")
    monkeypatch.setenv("GITHUB_ENVIRONMENT", "development")
    pin_cloud_env()
    assert os.environ["AISS_ENV"] == "dev"


@pytest.mark.parametrize(("args", "server"), [
    (["--server", "vaas-stg"], "vaas-stg"),
    (["--server=vaas-stg"], "vaas-stg"),
    (["--msg", "x"], None),
])
def test_extra_args_server(args: list[str], server: str | None) -> None:
    assert _extra_args_server(args) == server
