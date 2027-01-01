"""A prioritized run's focus on the CVLR backend: the author must pursue the one batch it gets."""

from pathlib import Path
from types import SimpleNamespace

import pytest
from langchain_core.messages import AIMessage

from composer.authoring.tools import FocusPolicy
from composer.pipeline.ptypes import GaveUp
from composer.pipeline.run_mode import RunMode
from composer.spec.cvlr import pipeline as cvlr_pipeline
from composer.spec.cvlr.author import GIVE_UP_TOOL, exit_tools
from composer.spec.cvlr.baseline import ProjectSources
from composer.spec.cvlr.pipeline import CvlrFormalizer
from composer.spec.cvlr.verify import VERIFY_TOOL, gate_tools
from composer.spec.types import PropertyFormulation, PropertyTitle

from tests.test_cvlr_knowledge import _author_task_prompt, _flat

PROPS = [
    PropertyFormulation(title="solvency", sort="invariant", description="assets cover shares"),
    PropertyFormulation(title="shares_sane", sort="invariant", description="no share inflation"),
]


class _NoTuning:
    def __init__(self, *, envs_dir, **_kw):
        self._envs_dir = envs_dir

    def write(self, _summaries):
        pass

    def ensure_composite(self):
        pass

    def composite_path(self):
        return self._envs_dir / "summaries.txt"


async def _focus_for(run_mode: RunMode, monkeypatch, tmp_path: Path) -> FocusPolicy | None:
    """Drive ``CvlrFormalizer.formalize`` with the author stubbed, and return the focus it bound."""
    seen: dict = {}

    async def fake_author(_ctx, **kwargs):
        seen.update(kwargs)
        return GaveUp(reason="stub")

    monkeypatch.setattr(cvlr_pipeline, "batch_cvlr_generation", fake_author)
    monkeypatch.setattr(cvlr_pipeline, "TuningFiles", _NoTuning)
    deps = SimpleNamespace(
        preflight=SimpleNamespace(
            package_dir=Path("programs/vault"),
            scaffold=SimpleNamespace(dialect=None),
            package="vault",
            artifact_stem="vault",
        ),
        prover_opts=None,
        evidence_of=lambda _file: None,
        versions="cvlr 0.6.1",
        reference=None,
        editing=None,
    )
    build = SimpleNamespace(
        warm_failure=None,
        session=SimpleNamespace(workdir=tmp_path),
        tree=None,
        build_sem=None,
        submission_dir=tmp_path,
    )
    formalizer = CvlrFormalizer(object, "prover", deps, build, ProjectSources({}, {}))  # type: ignore[arg-type]
    run = SimpleNamespace(run_mode=run_mode, env=None)
    ctx = SimpleNamespace(abstract=lambda _ty: None)
    feat = SimpleNamespace(slug="vault_core")
    await formalizer.formalize("vault", feat, PROPS, ctx, run, None)  # type: ignore[arg-type]
    return seen["focus"]


@pytest.mark.asyncio
async def test_a_prioritized_run_protects_every_property_of_its_batch(monkeypatch, tmp_path):
    focus = await _focus_for(RunMode.PRIORITIZED, monkeypatch, tmp_path)
    assert focus is not None
    assert focus.protected == (PropertyTitle("solvency"), PropertyTitle("shares_sane"))


@pytest.mark.asyncio
async def test_a_comprehensive_run_binds_no_focus(monkeypatch, tmp_path):
    assert await _focus_for(RunMode.COMPREHENSIVE, monkeypatch, tmp_path) is None


def test_the_give_up_gate_counts_the_tool_that_submits_to_the_prover():
    # The gate counts calls by name.
    names = {t.name for t in gate_tools(SimpleNamespace(target=SimpleNamespace(tuning=None)), None)}  # type: ignore[arg-type]
    assert VERIFY_TOOL in names


async def _exits(focus: FocusPolicy | None, prover_runs: int) -> tuple[str, str]:
    """What the author's skip and give-up tools answer after ``prover_runs`` submissions."""
    tools = {t.name: t for t in exit_tools([PropertyTitle("solvency")], focus)}
    state = {
        "messages": [
            AIMessage(content="", tool_calls=[{"name": VERIFY_TOOL, "args": {}, "id": f"c{i}"}])
            for i in range(prover_runs)
        ],
        "skipped": [], "failed": None, "budget_curtailed": False,
    }

    async def call(name: str, args: dict) -> str:
        return str(await tools[name].ainvoke({
            "type": "tool_call", "id": "t", "name": name, "args": {**args, "state": state},
        }))

    give_up = {"reason": "r"} if focus is None else {
        "reason": "r", "sort": "exhausted", "attempts": ["a rule per field"],
    }
    return (
        await call("record_skip", {"property_title": "solvency", "reason": "r"}),
        await call(GIVE_UP_TOOL, give_up),
    )


@pytest.mark.asyncio
async def test_a_focused_author_gets_the_gated_exits():
    focus = FocusPolicy(protected=(PropertyTitle("solvency"),))
    skip, give_up = await _exits(focus, 0)
    assert "Recorded skip" not in skip
    assert "Rejected" in give_up
    _, give_up = await _exits(focus, focus.min_give_up_attempts)
    assert "Accepted" in give_up


@pytest.mark.asyncio
async def test_an_unfocused_author_gets_the_ordinary_exits():
    skip, give_up = await _exits(None, 0)
    assert "Recorded skip" in skip
    assert "Accepted" in give_up


def test_a_focused_author_is_told_its_properties_cannot_be_skipped():
    text = _flat(_author_task_prompt(focused=True))
    assert "`record_skip` will refuse them" in text
    assert "sort='environment'" in text
    assert "use `record_skip(property_title, reason)`" not in text


def test_an_unfocused_author_keeps_the_skip_instructions():
    text = _flat(_author_task_prompt(focused=False))
    assert "use `record_skip(property_title, reason)`" in text
    assert "will refuse them" not in text
