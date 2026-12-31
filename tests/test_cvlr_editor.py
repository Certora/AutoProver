"""The code editor: the one agent allowed to change the program under verification.

What is worth pinning is what the editor may write, the two gates that make delegating an edit
better than doing it inline — the approval a later edit voids, and the check that the edit actually
reached the compiler — and that what comes back to the author is committed, not applied.

No LLM and no network. One test runs cargo, on a workspace with no dependencies.
"""

import asyncio
import json
import shutil
from dataclasses import replace
from pathlib import Path, PurePosixPath
from types import SimpleNamespace

import pytest
from langchain_core.messages import AIMessage
from langgraph.store.memory import InMemoryStore
from langgraph.types import Command

from graphcore.tools.vfs import VFSState, vfs_tools

from composer.cargo.depinfo import dep_info_beside
from composer.cargo.session import (
    BuiltLibrary,
    CargoSession,
    CompileFailed,
    Compiled,
    Warmed,
    built_libraries,
)
from composer.sandbox.config import SandboxConfig
from composer.spec.cvlr.conf import TunableConf
from composer.spec.cvlr.deliverable import source_digest
from composer.spec.cvlr.editor import (
    Accepted,
    CodeEditor,
    DoesNotCompile,
    EditorDeps,
    NotActivated,
    NotCompiled,
    SubmitDeps,
    CheckEdits,
    SubmitEdits,
    editable_paths,
    gate_edits,
)
from composer.spec.cvlr.harness import HarnessModule
from composer.spec.cvlr.tree import ProjectSource, SharedTree
from composer.spec.source.munge.edit_store import EditStore, MungeEditor, vfs_digest
from composer.spec.source.munge.munge_agent import (
    CommonMungeDescription,
    MungeRefusal,
    submission_with_company,
)

_RESERVE = "programs/p/src/reserve.rs"
_MARKER = "programs/p/src/certora/specs/vault.rs"
_SOURCE_DIRS = ProjectSource(
    roots=(PurePosixPath("programs/p/src"),), manifests=(PurePosixPath("programs/p/Cargo.toml"),)
)
_SOURCE = """\
pub fn redeem_fees(reserve: &mut Reserve) -> Result<u64> {
    let amount = reserve.calculate_fees()?;
    Ok(amount)
}
"""
_GATED = _SOURCE.replace(
    "pub fn redeem_fees", '#[cfg_attr(feature = "unit_vault", cvlr::early_panic)]\npub fn redeem_fees'
)
_UNIT = HarnessModule("vault")
_SUMMARY = CommonMungeDescription(executive_summary="s", how_to_apply=None, why_sound="w")


def _project(tmp_path: Path) -> Path:
    root = tmp_path / "work"
    (root / "programs" / "p" / "src").mkdir(parents=True)
    (root / _RESERVE).write_text(_SOURCE)
    return root


def _mat(root: Path):
    return vfs_tools({"immutable": True, "fs_layer": str(root)}, VFSState)[1]


class _Session:
    """Answers ``check`` with a fixed verdict and records what the tree held when it was asked.

    A check without the unit's feature is answered with ``without_the_unit``."""

    def __init__(self, workdir: Path, verdict) -> None:
        self.workdir = workdir
        self.verdict = verdict
        self.without_the_unit: Compiled | CompileFailed = Compiled()
        self.saw: str | None = None

    async def check(self, *, manifest_dir, features):
        self.saw = (self.workdir / _RESERVE).read_text()
        verdict = self.verdict if _UNIT.feature in features else self.without_the_unit
        return SimpleNamespace(verdict=verdict, duration_ms=1)


async def _target(project: Path, verdict=None):
    """A target whose tree is a materialized copy of ``project``, beside it."""
    from composer.spec.cvlr.verify import HarnessTarget

    tree = SharedTree(pristine=project, root=project.parent / "build", source=_SOURCE_DIRS)
    await tree.materialize()
    root = tree.root
    return HarnessTarget(
        session=_Session(root, verdict or Compiled()),  # type: ignore[arg-type]
        package="p",
        package_root=root / "programs" / "p",
        tuning=SimpleNamespace(write=lambda _summaries: None, ensure_composite=lambda: None),  # type: ignore[arg-type]
        unit=_UNIT,
        tree=tree,
        build_sem=asyncio.Semaphore(1),
    )


def _editor_state(**over):
    base = {
        "request": "rule_x has no verdict; the trace stops on the `?` in redeem_fees",
        "vfs": {},
        "orig_vfs": {},
        "reviewed_digest": None,
        "memory": None,
        "draft": "// draft\n",
        "summaries": [],
        "messages": [],
    }
    return {**base, **over}


def _author_state(**over):
    """A `CvlrGenerationState`-shaped dict, filled with the keys the tools declare."""
    base = {
        "curr_spec": "// draft\n",
        "skipped": [],
        "validations": {},
        "required_validations": [],
        "property_rules": [],
        "rule_subjects": [],
        "summaries": [],
        "vfs": {},
        "version_history": [],
        "prover_settings": TunableConf(),
        "expected_failures": {},
        "failed": None,
        "budget_curtailed": False,
        "messages": [],
    }
    return {**base, **over}


async def _run(tool_cls, deps, state, **fields):
    token = tool_cls._dep_ctx.set(deps)
    try:
        return await tool_cls(state=state, tool_call_id="tc", **fields).run()
    finally:
        tool_cls._dep_ctx.reset(token)


# ---------------------------------------------------------------------------------------------
# what the editor may write


def test_the_editor_writes_the_programs_own_source_and_manifests(tmp_path: Path):
    excluded = editable_paths(_project(tmp_path), _SOURCE_DIRS, Path("programs/p"))
    assert not excluded(PurePosixPath(_RESERVE))
    assert not excluded(PurePosixPath("programs/p/src/certora/mocks/invokes.rs"))
    assert not excluded(PurePosixPath("programs/p/Cargo.toml"))


def test_the_editor_never_writes_a_dependency_or_the_authors_files(tmp_path: Path):
    """A dependency's behaviour changes for every crate in the graph. The harness modules and the
    tuning files are the author's, and the tree writes them from the author's state."""
    excluded = editable_paths(_project(tmp_path), _SOURCE_DIRS, Path("programs/p"))
    for path in (
        "vendor/anchor-lang-0.31.1/src/error.rs",
        "programs/p/src/certora/specs/vault.rs",
        "programs/p/src/certora/envs/cvlr_summaries.txt",
        "programs/p/build.rs",
        "Cargo.toml",
        "../outside.rs",
    ):
        assert excluded(PurePosixPath(path)), path


def test_a_symlink_into_the_authors_files_is_not_writable(tmp_path: Path):
    project = _project(tmp_path)
    (project / "programs/p/src/certora/specs").mkdir(parents=True)
    (project / "programs/p/src/alias").symlink_to(project / "programs/p/src/certora/specs")
    excluded = editable_paths(project, _SOURCE_DIRS, Path("programs/p"))
    assert excluded(PurePosixPath("programs/p/src/alias/vault.rs"))


def test_the_package_directory_must_be_project_relative(tmp_path: Path):
    """The filter is asked about project-relative paths. An absolute package directory would never
    match one, and the harness and tuning directories would become writable."""
    project = _project(tmp_path)
    with pytest.raises(ValueError):
        editable_paths(project, _SOURCE_DIRS, project / "programs/p")


# ---------------------------------------------------------------------------------------------
# the approval gate


@pytest.mark.asyncio
async def test_a_released_permit_does_not_stage(tmp_path: Path):
    """A submission releases its permit at upload. A sibling may be building by then."""
    target = await _target(_project(tmp_path))
    async with target.build_slot() as permit:
        permit.release()
        with pytest.raises(RuntimeError):
            await permit.stage("// draft\n", (), {})


@pytest.mark.asyncio
async def test_a_released_permit_does_not_build(tmp_path: Path):
    """What staging returned keeps no build alive past the permit."""
    from composer.spec.cvlr.verify import StagedUnit

    target = await _target(_project(tmp_path))
    async with target.build_slot() as permit:
        staged = StagedUnit(permit, target)
        permit.release()
        with pytest.raises(RuntimeError):
            await staged.check()


@pytest.mark.asyncio
async def test_submitting_without_an_approval_is_refused(tmp_path: Path):
    root = _project(tmp_path)
    answer = await _run(
        SubmitEdits,
        SubmitDeps(await _target(root), _mat(root)),
        _editor_state(vfs={_RESERVE: _GATED}),
        summary=_SUMMARY,
    )
    assert isinstance(answer, str) and "not been approved" in answer


@pytest.mark.asyncio
async def test_an_approval_is_void_the_moment_the_edits_change(tmp_path: Path):
    """EVM's discipline and the reason for it: an approved diff and a submitted one must be the same
    diff, or the review is of something nobody shipped."""
    root = _project(tmp_path)
    approved = {_RESERVE: _GATED}
    answer = await _run(
        SubmitEdits,
        SubmitDeps(await _target(root), _mat(root)),
        _editor_state(vfs={_RESERVE: _GATED + "\n"}, reviewed_digest=vfs_digest(approved)),
        summary=_SUMMARY,
    )
    assert isinstance(answer, str) and "voids" in answer


@pytest.mark.asyncio
async def test_an_approved_edit_that_changes_nothing_is_refused(tmp_path: Path):
    root = _project(tmp_path)
    unchanged = {_RESERVE: _SOURCE}
    answer = await _run(
        SubmitEdits,
        SubmitDeps(await _target(root), _mat(root)),
        _editor_state(vfs=unchanged, reviewed_digest=vfs_digest(unchanged)),
        summary=_SUMMARY,
    )
    assert isinstance(answer, str) and "changed nothing" in answer


@pytest.mark.asyncio
async def test_an_approved_compiling_edit_is_accepted_after_building_with_it(tmp_path: Path):
    root = _project(tmp_path)
    target = await _target(root)
    _dep_info(target, ["programs/p/src/lib.rs", _RESERVE, _MARKER])
    edits = {_RESERVE: _GATED}
    answer = await _run(
        SubmitEdits,
        SubmitDeps(target, _mat(root)),
        _editor_state(vfs=edits, reviewed_digest=vfs_digest(edits)),
        summary=_SUMMARY,
    )
    assert isinstance(answer, Command)
    assert answer.update["result"] == _SUMMARY
    # The overlay was in the tree when the build ran: the gate compiled the edit, not the project.
    assert target.session.saw == _GATED  # type: ignore[attr-defined]


@pytest.mark.asyncio
async def test_a_submission_batched_with_an_edit_is_refused(tmp_path: Path):
    """The calls of one turn run together: an `edit_file` beside the submission would land after it
    checked, and be committed unreviewed and uncompiled."""
    root = _project(tmp_path)
    edits = {_RESERVE: _GATED}
    turn = AIMessage(
        content="",
        tool_calls=[
            {"name": "edit_file", "args": {}, "id": "a"},
            {"name": "submit_edit", "args": {}, "id": "b"},
        ],
    )
    answer = await _run(
        SubmitEdits,
        SubmitDeps(await _target(root), _mat(root)),
        _editor_state(vfs=edits, reviewed_digest=vfs_digest(edits), messages=[turn]),
        summary=_SUMMARY,
    )
    assert isinstance(answer, str) and "`edit_file`" in answer


def test_two_submissions_in_one_turn_are_refused():
    """Both would write the editor's result, and LangGraph fails a step that writes it twice."""
    calls = [{"name": "submit_edit", "args": {}, "id": i} for i in ("a", "b")]
    turn = AIMessage(content="", tool_calls=calls)
    refusal = submission_with_company(_editor_state(messages=[turn]))  # type: ignore[arg-type]
    assert refusal is not None and "2 times" in refusal
    alone = AIMessage(content="", tool_calls=calls[:1])
    assert submission_with_company(_editor_state(messages=[alone])) is None  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_an_edit_that_breaks_the_build_without_the_unit_is_refused(tmp_path: Path):
    """A `not(feature)` half that lost a derive the program uses compiles with the feature on."""
    root = _project(tmp_path)
    target = await _target(root)
    _dep_info(target, ["programs/p/src/lib.rs", _RESERVE])
    target.session.without_the_unit = CompileFailed(diagnostics="error[E0599]", exit_code=101)
    edits = {_RESERVE: _GATED}
    answer = await _run(
        SubmitEdits,
        SubmitDeps(target, _mat(root)),
        _editor_state(vfs=edits, reviewed_digest=vfs_digest(edits)),
        summary=_SUMMARY,
    )
    assert isinstance(answer, str) and "error[E0599]" in answer and _UNIT.feature in answer


@pytest.mark.asyncio
async def test_an_edit_to_the_authors_files_is_refused_at_submission(tmp_path: Path):
    root = _project(tmp_path)
    edits = {"programs/p/src/certora/envs/cvlr_summaries.txt": "x\n"}
    answer = await _run(
        SubmitEdits,
        SubmitDeps(await _target(root), _mat(root)),
        _editor_state(vfs=edits, reviewed_digest=vfs_digest(edits)),
        summary=_SUMMARY,
    )
    assert isinstance(answer, str) and "outside what an edit" in answer


@pytest.mark.asyncio
async def test_the_editor_can_compile_before_any_review(tmp_path: Path):
    root = _project(tmp_path)
    target = await _target(root, CompileFailed(diagnostics="error[E0277]", exit_code=101))
    token = CheckEdits._dep_ctx.set(SubmitDeps(target, _mat(root)))
    try:
        state = _editor_state(vfs={_RESERVE: _GATED})
        answer = await CheckEdits(state=state).run()  # type: ignore[call-arg]
    finally:
        CheckEdits._dep_ctx.reset(token)
    assert "error[E0277]" in answer


@pytest.mark.asyncio
async def test_an_edit_that_does_not_compile_is_sent_back_with_the_diagnostics(tmp_path: Path):
    root = _project(tmp_path)
    edits = {_RESERVE: _GATED}
    answer = await _run(
        SubmitEdits,
        SubmitDeps(
            await _target(root, CompileFailed(diagnostics="error[E0425]", exit_code=101)), _mat(root)
        ),
        _editor_state(vfs=edits, reviewed_digest=vfs_digest(edits)),
        summary=_SUMMARY,
    )
    assert isinstance(answer, str) and "error[E0425]" in answer


# ---------------------------------------------------------------------------------------------
# did the edit reach the compiler


def _dep_info(
    target,
    listed: list[str],
    *,
    crate: str = "p",
    package_root: str = "programs/p",
    features: frozenset[str] = frozenset({"certora", _UNIT.feature}),
    hash: str = "abc123",
) -> BuiltLibrary:
    """Write the dep-info a build of ``crate`` leaves, and have the target's build report it."""
    root = target.session.workdir
    out = root / "target" / "debug" / "deps"
    out.mkdir(parents=True, exist_ok=True)
    for listed_path in listed:
        path = root / listed_path
        path.parent.mkdir(parents=True, exist_ok=True)
        if not path.exists():
            path.write_text("")
    dep_file = out / f"{crate}-{hash}.d"
    dep_file.write_text(
        f"{dep_file}: {' '.join(listed)}\n\n" + "".join(f"{n}:\n" for n in listed)
    )
    library = BuiltLibrary(
        root / package_root, crate, features, (out / f"lib{crate}-{hash}.rmeta",)
    )
    target.session.verdict = Compiled((library,))
    return library


@pytest.mark.asyncio
async def test_an_edited_file_the_build_never_read_is_reported(tmp_path: Path):
    """The Solana `EditsNotCompiled`. An edit in a file no enabled feature reaches changes nothing
    and reports nothing, and the report would still claim a source edit."""
    target = await _target(_project(tmp_path))
    _dep_info(target, ["programs/p/src/lib.rs", _MARKER])
    outcome = await gate_edits(
        target, draft="//\n", summaries=(), overlay={_RESERVE: _GATED}, edited=[_RESERVE]
    )
    assert outcome == NotCompiled((_RESERVE,))


@pytest.mark.asyncio
async def test_only_rust_files_are_held_to_dep_info(tmp_path: Path):
    """A manifest is never in dep-info, so holding it to that would refuse every such edit."""
    target = await _target(_project(tmp_path))
    _dep_info(target, ["programs/p/src/lib.rs", _RESERVE, _MARKER])
    outcome = await gate_edits(
        target,
        draft="//\n",
        summaries=(),
        overlay={_RESERVE: _GATED},
        edited=[_RESERVE, "programs/p/Cargo.toml"],
    )
    assert outcome == Accepted()


@pytest.mark.asyncio
async def test_a_failed_build_is_reported_before_dep_info_is_read(tmp_path: Path):
    outcome = await gate_edits(
        await _target(_project(tmp_path), CompileFailed(diagnostics="boom", exit_code=101)),
        draft="//\n",
        summaries=(),
        overlay={},
        edited=[],
    )
    assert outcome == DoesNotCompile("boom")


@pytest.mark.asyncio
async def test_only_the_dep_info_of_this_build_counts(tmp_path: Path):
    """Feature variants of one crate share a `target/`, and a manifest edit that changes a variant's
    hash leaves its old `.d` behind. What another build read is no evidence about this one."""
    target = await _target(_project(tmp_path))
    _dep_info(target, ["programs/p/src/lib.rs", _RESERVE, _MARKER], hash="old")
    _dep_info(target, ["programs/p/src/lib.rs", _MARKER], hash="new")
    outcome = await gate_edits(
        target, draft="//\n", summaries=(), overlay={_RESERVE: _GATED}, edited=[_RESERVE]
    )
    assert outcome == NotCompiled((_RESERVE,))


@pytest.mark.asyncio
async def test_dep_info_is_found_by_the_library_name_not_the_package_name(tmp_path: Path):
    """`[lib] name` need not be the package's name, and rustc names dep-info after the library."""
    target = await _target(_project(tmp_path))
    _dep_info(target, ["programs/p/src/lib.rs", _RESERVE, _MARKER], crate="vault_core")
    outcome = await gate_edits(
        target, draft="//\n", summaries=(), overlay={_RESERVE: _GATED}, edited=[_RESERVE]
    )
    assert outcome == Accepted()


def test_the_dep_info_sits_beside_the_metadata_wherever_cargo_put_it():
    """Newer cargo writes a crate's outputs under `build/<pkg>/<hash>/out/`, not `deps/`; a crate
    outside a workspace has its own `target/`. Cargo reports where, and nothing is searched for."""
    out = Path("/w/programs/p/target/debug/build/my-pkg/6c97/out")
    outputs = (Path("/w/target/debug/deps/libother-1.rmeta"), out / "libmy_pkg-6c97.rmeta")
    assert dep_info_beside(outputs, "my_pkg") == out / "my_pkg-6c97.d"
    assert dep_info_beside(outputs, "my") is None


def _artifact(kind: str, name: str, output: str) -> str:
    return json.dumps(
        {
            "reason": "compiler-artifact",
            "manifest_path": "/w/p/Cargo.toml",
            "target": {"kind": [kind], "name": name},
            "features": ["certora"],
            "filenames": [output],
            "fresh": True,
        }
    )


def test_a_checks_libraries_come_from_cargos_artifact_messages():
    """A build script's message names the same package, and no source the program is built from."""
    stdout = "\n".join(
        [
            _artifact("custom-build", "build-script-build", "/t/build-script-build"),
            _artifact("cdylib", "my-p", "/t/libmy_p-1.rmeta"),
            json.dumps({"reason": "build-finished", "success": True}),
            "not json",
        ]
    )
    assert built_libraries(stdout) == (
        BuiltLibrary(Path("/w/p"), "my_p", frozenset({"certora"}), (Path("/t/libmy_p-1.rmeta"),)),
    )


_CRATE_SOURCE = "crates/m/src/lib.rs"


@pytest.mark.asyncio
async def test_an_edit_in_a_crate_the_build_does_not_use_is_reported(tmp_path: Path):
    target = await _target(_project(tmp_path))
    _dep_info(target, ["programs/p/src/lib.rs", _MARKER])
    outcome = await gate_edits(
        target, draft="//\n", summaries=(), overlay={}, edited=[_CRATE_SOURCE]
    )
    assert outcome == NotCompiled((_CRATE_SOURCE,))


@pytest.mark.asyncio
async def test_an_edit_in_a_local_crate_needs_the_units_feature_there(tmp_path: Path):
    """rustc reads the file whether or not the feature reaches the crate, so only what cargo says
    it built the crate with tells an edit that landed from one that was compiled out."""
    if shutil.which("cargo") is None:
        pytest.skip("cargo is not on PATH")
    project = _project(tmp_path)
    feature = _UNIT.feature
    (project / "crates/m/src").mkdir(parents=True)
    (project / "Cargo.toml").write_text(
        '[workspace]\nmembers = ["programs/p", "crates/m"]\nresolver = "2"\n'
    )
    manifest = (
        '[package]\nname = "p"\nversion = "0.1.0"\nedition = "2021"\n'
        '[features]\ncertora = []\n{feature} = [{forwarded}]\n'
        '[dependencies]\nm = {{ path = "../../crates/m" }}\n'
    )
    (project / "programs/p/Cargo.toml").write_text(manifest.format(feature=feature, forwarded=""))
    (project / "programs/p/src/lib.rs").write_text("")
    (project / "crates/m/Cargo.toml").write_text(
        f'[package]\nname = "m"\nversion = "0.1.0"\nedition = "2021"\n[features]\n{feature} = []\n'
    )
    (project / _CRATE_SOURCE).write_text(f'#[cfg(feature = "{feature}")]\npub fn gated() {{}}\n')
    target = await _target(project)
    session = CargoSession(target.session.workdir, SandboxConfig(provider="none"))
    assert isinstance(await session.warm(), Warmed)
    target = replace(target, session=session)

    async def gate():
        return await gate_edits(
            target, draft="//\n", summaries=(), overlay={}, edited=[_CRATE_SOURCE]
        )

    assert await gate() == NotActivated((_CRATE_SOURCE,))
    (target.package_root / "Cargo.toml").write_text(
        manifest.format(feature=feature, forwarded=f'"m/{feature}"')
    )
    assert await gate() == Accepted()


@pytest.mark.asyncio
async def test_an_edit_whose_build_left_no_dep_info_is_not_accepted(tmp_path: Path):
    """Unknown is not a pass: the edit may be in a file the build never read."""
    root = _project(tmp_path)
    edits = {_RESERVE: _GATED}
    answer = await _run(
        SubmitEdits,
        SubmitDeps(await _target(root), _mat(root)),
        _editor_state(vfs=edits, reviewed_digest=vfs_digest(edits)),
        summary=_SUMMARY,
    )
    assert isinstance(answer, str) and "cannot be accepted" in answer


# ---------------------------------------------------------------------------------------------
# what the author gets back


#: What the run copied from the project, before any edit.
_SOURCES = {_RESERVE: "fn reserve() {}\n"}


async def _editor_deps(root: Path, result, store: EditStore) -> EditorDeps:
    async def runner(inp, _tid):
        assert "unit_vault" in inp["input"][0]
        return {**inp, "vfs": {_RESERVE: _GATED}, "result": result}

    return EditorDeps(
        target=await _target(root), runner=runner, store=store, mat=_mat(root), sources=_SOURCES
    )


@pytest.mark.asyncio
async def test_a_finished_edit_is_committed_and_not_applied(tmp_path: Path):
    """As on EVM: the author reads the diff and applies the edit with `commit_edit`. An edit the
    author never commits is never in force."""
    root = _project(tmp_path)
    store = EditStore(InMemoryStore(), ("edits",))
    answer = await _run(
        CodeEditor, await _editor_deps(root, _SUMMARY, store), _author_state(), request="r"
    )
    assert isinstance(answer, str)
    key = vfs_digest({_RESERVE: _GATED})
    assert f"commit_edit({key})" in answer
    assert '+#[cfg_attr(feature = "unit_vault", cvlr::early_panic)]' in answer
    stored = await store.read(key)
    assert stored is not None and stored.vfs == {_RESERVE: _GATED}
    assert stored.why_sound == "w"


@pytest.mark.asyncio
async def test_an_edit_records_what_it_was_made_from(tmp_path: Path):
    """The deliverable of a replayed unit is refused by it. A file edited twice keeps the first
    record: the second edit was made to the first one's text, which may be from an earlier run."""
    root = _project(tmp_path)
    store = EditStore(InMemoryStore(), ("edits",))
    deps = await _editor_deps(root, _SUMMARY, store)

    async def recorded(state) -> dict[str, str | None]:
        await _run(CodeEditor, deps, state, request="r")
        stored = await store.read(vfs_digest({_RESERVE: _GATED}))
        assert stored is not None
        return stored.edited_from

    assert await recorded(_author_state()) == {_RESERVE: source_digest(_SOURCES, _RESERVE)}

    async def on_top_of(edited_from: dict[str, str | None]):
        earlier = {_RESERVE: "// edited in an earlier run\n"}
        key = await store.commit(
            earlier, executive_summary="s", why_sound="w", attribution=MungeEditor(),
            edited_from=edited_from,
        )
        return _author_state(vfs=earlier, version_history=[key])

    assert await recorded(await on_top_of({_RESERVE: "older"})) == {_RESERVE: "older"}
    assert await recorded(await on_top_of({})) == {}


@pytest.mark.asyncio
async def test_the_editor_and_its_reviewer_are_shown_the_harness(tmp_path: Path):
    """The harness lives in the author's state, not in the project the editor reads. A stand-in
    the request names is in it, and both must be able to see it exists."""
    seen = {}

    async def runner(inp, _tid):
        seen.update(inp)
        return {**inp, "result": MungeRefusal(explanation="x")}

    deps = EditorDeps(
        target=await _target(_project(tmp_path)),
        runner=runner,
        store=EditStore(InMemoryStore(), ("edits",)),
        mat=_mat(_project(tmp_path / "again")),
        sources=_SOURCES,
    )
    await _run(CodeEditor, deps, _author_state(curr_spec="pub fn stand_in() {}\n"), request="r")
    for text in (seen["request"], seen["input"][1]):
        assert text.startswith("r\n")
        assert "programs/p/src/certora/specs/vault.rs" in text
        assert "pub fn stand_in() {}" in text


@pytest.mark.asyncio
async def test_a_refusal_commits_nothing(tmp_path: Path):
    root = _project(tmp_path)
    store = EditStore(InMemoryStore(), ("edits",))
    answer = await _run(
        CodeEditor,
        await _editor_deps(root, MungeRefusal(explanation="needs a tenth kind"), store),
        _author_state(),
        request="r",
    )
    assert "needs a tenth kind" in answer
    assert await store.read(vfs_digest({_RESERVE: _GATED})) is None


@pytest.mark.asyncio
async def test_there_is_nothing_to_edit_against_before_a_draft(tmp_path: Path):
    root = _project(tmp_path)
    store = EditStore(InMemoryStore(), ("edits",))
    answer = await _run(
        CodeEditor, await _editor_deps(root, _SUMMARY, store), _author_state(curr_spec=None), request="r"
    )
    assert "No harness written yet" in answer

