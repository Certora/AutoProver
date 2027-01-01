"""Entry point for the CVLR rule author (Solana) — console (no TUI) mode."""

import asyncio

import composer.bind as _

from composer.diagnostics.timing import RunSummary
from composer.pipeline.run_mode import NON_FORMALIZING_MODES
from composer.rustapp.frontend import GenericRustConsoleHandler
from composer.spec.cvlr.entry import _entry_point, published_harnesses


async def _main() -> int:
    summary = RunSummary()
    async with _entry_point(summary) as run:
        result = await run(GenericRustConsoleHandler(set()).make_handler)
        print(f"\n{'=' * 60}")
        print(summary.format())
        print(f"\n  Run mode:      {result.run_mode.value}")
        print(f"  Components:    {result.n_components}")
        print(f"  Properties:    {result.n_properties}")
        if result.n_deprioritized:
            print(f"  Deprioritized: {result.n_deprioritized} (not examined)")
        if result.run_mode not in NON_FORMALIZING_MODES:
            print(f"  Delivered:     {result.n_delivered}")
        for harness in published_harnesses(result):
            print(f"    - {harness.path}")
            if harness.prover_link is not None:
                print(f"      {harness.prover_link}")
        if result.failures:
            print(f"  Failures:      {len(result.failures)}")
            for f in result.failures:
                print(f"    - {f}")
        print(f"{'=' * 60}")
        if result.all_failed:
            print(f"  {result.failure_headline}")
            return 1
        return 0


def main() -> int:
    return asyncio.run(_main())
