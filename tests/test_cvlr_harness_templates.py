"""The harness templates the scaffold copies into a program (``composer/spec/cvlr/harness_files``).

A template becomes a module of the program's own crate, so it is compiled in whatever edition that
crate declares. Each template is compiled here on its own, with none of the crates it imports, under
edition 2021 and under edition 2024. The crates that are missing give the same errors under both, so
any error only one edition reports is the template depending on its edition.
"""

import json
import subprocess
from pathlib import Path

import pytest

HARNESS_FILES = Path(__file__).resolve().parents[1] / "composer" / "spec" / "cvlr" / "harness_files"
TEMPLATES = sorted(HARNESS_FILES.glob("*.template.rs"))


def _errors(template: Path, edition: str, out_dir: Path) -> set[str]:
    result = subprocess.run(
        [
            "rustc", f"--edition={edition}", "--crate-type=lib", "--crate-name=harness",
            "--emit=metadata", "--error-format=json", "--out-dir", str(out_dir), str(template),
        ],
        capture_output=True, text=True, cwd=HARNESS_FILES,
    )
    diagnostics = (json.loads(line) for line in result.stderr.splitlines() if line.startswith("{"))
    errors = {d["rendered"] for d in diagnostics if d["level"] == "error" and d["spans"]}
    # A rustup proxy with no toolchain to run exits before rustc does, and reports no diagnostics.
    assert errors or result.returncode == 0, f"rustc did not run: {result.stderr}"
    return errors


def test_there_are_templates_to_check():
    assert len(TEMPLATES) >= 6


@pytest.mark.parametrize("template", TEMPLATES, ids=lambda t: t.name)
def test_a_template_compiles_the_same_in_edition_2021_and_2024(template, tmp_path):
    assert _errors(template, "2024", tmp_path) == _errors(template, "2021", tmp_path)
