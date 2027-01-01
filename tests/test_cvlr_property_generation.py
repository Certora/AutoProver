"""A property_generation run on the CVLR backend leaves the project alone: no scaffold, no build."""

import dataclasses
from types import SimpleNamespace
from typing import Any, cast

import pytest

from composer.pipeline.run_mode import RunMode
from composer.spec.context import MainTarget
from composer.spec.cvlr import pipeline as cvlr_pipeline
from composer.spec.cvlr.pipeline import CvlrBackend, CvlrPropertiesOnly
from composer.spec.types import SourceIdentifier


def _run(mode: RunMode) -> Any:
    return cast(Any, SimpleNamespace(run_mode=mode))


@pytest.mark.asyncio
async def test_preflight_neither_scaffolds_nor_builds_in_property_generation(monkeypatch):
    async def must_not_scaffold(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("property_generation scaffolded the workspace")

    def must_not_take_a_baseline(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("property_generation took a baseline of the project")

    monkeypatch.setattr(cvlr_pipeline, "prepare_workspace", must_not_scaffold)
    monkeypatch.setattr(cvlr_pipeline, "update_baseline", must_not_take_a_baseline)
    backend = cast(CvlrBackend, SimpleNamespace(package=None))
    assert await CvlrBackend.preflight(backend, _run(RunMode.PROPERTY_GENERATION)) is None


@pytest.mark.asyncio
async def test_the_prepared_system_only_locates_the_main_program(monkeypatch):
    main = MainTarget(SourceIdentifier("a"), "programs/a/src/lib.rs")
    monkeypatch.setattr(
        cvlr_pipeline, "SOLANA",
        dataclasses.replace(
            cvlr_pipeline.SOLANA, locate_main=lambda analyzed, target, root: target
        ),
    )
    run = cast(Any, SimpleNamespace(
        run_mode=RunMode.PROPERTY_GENERATION,
        source=SimpleNamespace(project_root="/nonexistent", main=main),
    ))
    prepared = await CvlrBackend.prepare_system(
        cast(CvlrBackend, None), cast(Any, object()), run, None
    )
    assert isinstance(prepared, CvlrPropertiesOnly)
    assert tuple(prepared.mains) == (main,)
    with pytest.raises(RuntimeError, match="property_generation run does not formalize"):
        await prepared.prepare_formalization(run)
