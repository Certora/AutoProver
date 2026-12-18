"""The curated FixedPointMathLib summaries keep the revert of the functions they replace.

mulDiv, mulDivDown, mulDivUp and the wad functions of Solmate and Solady compute the product in
one 256-bit word and revert when it overflows. A summary that reverts only when the final result
overflows removes those reverts, so a rule about them can pass although the real code breaks it.

The test copies the ``fixedpointmathlib_summaries`` scenario and the curated summaries into
``tmp_path`` and runs one cloud Prover job. Each rule calls a function through its summary and
states the exact revert condition and result.
"""

import shutil
from pathlib import Path

import pytest

import certora_autosetup
from composer.prover.cloud import cloud_results
from composer.prover.core import BUILD_TIMEOUT_S, run_prover_inner
from composer.prover.results import read_and_format_run_result
from prover_output_utility import cloud_server_for_env

pytestmark = pytest.mark.expensive

SCENARIO = Path(__file__).parent.parent / "test_scenarios" / "fixedpointmathlib_summaries"
SUMMARIES = Path(certora_autosetup.__file__).parent / "certora" / "specs" / "summaries"

RULES = [
    "mulDivDownExact", "mulDivUpExact", "mulWadDownExact", "mulWadUpExact", "divWadDownExact",
    "divWadUpExact", "mulDivExact", "mulWadExact", "divWadExact",
]


@pytest.mark.asyncio
async def test_fixedpointmathlib_summaries_revert_on_product_overflow(tmp_path: Path) -> None:
    project = tmp_path / "project"
    shutil.copytree(SCENARIO, project)
    summaries = project / "certora" / "specs" / "summaries"
    summaries.mkdir()
    for name in ("FixedPointMathLib.spec", "Math.spec"):
        shutil.copy(SUMMARIES / name, summaries / name)

    async def swallow(_s: str) -> None:
        pass

    prover_res, _ = await run_prover_inner(
        folder=project,
        args=[
            "src/FixedPointMathHarness.sol",
            "--verify", "FixedPointMathHarness:certora/specs/RevertOnProductOverflow.spec",
            "--solc", "solc",
            "--rule_sanity", "basic",
            "--server", cloud_server_for_env(),
            "--prover_version", "master",
            "--wait_for_results", "none",
        ],
        app="evm",
        on_err=lambda _ret, _out, _err: None,
        on_stdout=swallow,
        timeout=BUILD_TIMEOUT_S,
    )
    assert not isinstance(prover_res, str) and prover_res is not None and prover_res["sort"] == "success"
    assert not prover_res["is_local_link"] and prover_res["link"] is not None

    async with cloud_results(prover_res["link"], poll_timeout=600) as fetched:
        res = read_and_format_run_result(fetched.root, "evm")
    assert not isinstance(res, str), "Parse failed"

    assert {rule: res[rule].status for rule in RULES} == {rule: "VERIFIED" for rule in RULES}
