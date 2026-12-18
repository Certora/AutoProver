"""The setup tools ask for ANTHROPIC_API_KEY only on runs that make LLM calls."""

import os
import subprocess
import sys
from pathlib import Path

import pytest

from certora_autosetup.utils.constants import ANTHROPIC_API_KEY_ENV, LLM_BACKEND_ENV
from certora_autosetup.utils.llm_util import require_anthropic_key

REPO_ROOT = Path(__file__).resolve().parent.parent

ENTRY_POINTS = [
    "certora_autosetup.autosetup.cli",
    "certora_autosetup.setup.setup_summaries",
    "certora_autosetup.fixconf",
]


def _run_main(module: str, args: list[str], cwd: Path) -> subprocess.CompletedProcess[str]:
    """Run ``module.main()`` with ``args`` in ``cwd``, with no API key and no LLM backend set."""
    env = {k: v for k, v in os.environ.items() if k not in (ANTHROPIC_API_KEY_ENV, LLM_BACKEND_ENV)}
    # The sources under test, not whatever copy of the package the interpreter has installed.
    env["PYTHONPATH"] = str(REPO_ROOT)
    code = f"import sys; sys.argv = ['prog', *sys.argv[1:]]; from {module} import main; main()"
    return subprocess.run(
        [sys.executable, "-c", code, *args],
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )


@pytest.mark.parametrize("module", ENTRY_POINTS)
def test_help_runs_without_api_key(module: str, tmp_path: Path) -> None:
    result = _run_main(module, ["--help"], tmp_path)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "usage:" in result.stdout
    assert f"{ANTHROPIC_API_KEY_ENV} is not set" not in result.stdout + result.stderr


def test_setup_summaries_without_llm_does_not_ask_for_the_key(tmp_path: Path) -> None:
    # No Solidity sources or build artifacts here, so the run fails, but past the key check.
    result = _run_main("certora_autosetup.setup.setup_summaries", ["--main-contract", "C"], tmp_path)
    assert f"{ANTHROPIC_API_KEY_ENV} is not set" not in result.stdout + result.stderr


def test_setup_summaries_with_llm_asks_for_the_key(tmp_path: Path) -> None:
    result = _run_main(
        "certora_autosetup.setup.setup_summaries", ["--main-contract", "C", "--enable-llm"], tmp_path
    )
    assert result.returncode == 1
    assert f"{ANTHROPIC_API_KEY_ENV} is not set" in result.stderr


def test_require_anthropic_key_exits_without_key(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv(ANTHROPIC_API_KEY_ENV, raising=False)
    monkeypatch.delenv(LLM_BACKEND_ENV, raising=False)
    with pytest.raises(SystemExit) as exc:
        require_anthropic_key()
    assert exc.value.code == 1


def test_require_anthropic_key_reads_cwd_dotenv(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv(ANTHROPIC_API_KEY_ENV, raising=False)
    monkeypatch.delenv(LLM_BACKEND_ENV, raising=False)
    (tmp_path / ".env").write_text(f"{ANTHROPIC_API_KEY_ENV}=from-dotenv\n")
    # Registered so monkeypatch removes the variable the .env load sets.
    monkeypatch.setenv(ANTHROPIC_API_KEY_ENV, "")
    monkeypatch.delenv(ANTHROPIC_API_KEY_ENV)
    require_anthropic_key()
    assert os.environ[ANTHROPIC_API_KEY_ENV] == "from-dotenv"


def test_require_anthropic_key_passes_for_other_backends(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv(ANTHROPIC_API_KEY_ENV, raising=False)
    monkeypatch.setenv(LLM_BACKEND_ENV, "local")
    require_anthropic_key()
