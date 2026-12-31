"""The code editor: the one agent allowed to change the program under verification.

The author writes its own unit's harness and asks for changes to the program in words; this agent
makes them, earns a review, and proves they compiled. The author never edits the program's source,
which is the point — a tool that rewrites somebody's repository should have one place that does it
and one gate in front of it.

**The editor edits text, as EVM's does** (:mod:`composer.spec.source.munge.munge_agent`), and most of
the machinery is that module's: whole files in a VFS overlay over the project, graphcore's
``edit_file``/``put_file``, a reviewer that reads the edited overlay, an approval tied to a digest
of it, and an :class:`~composer.spec.source.munge.edit_store.EditStore` the author applies the result
from with ``commit_edit``. What is CVLR's own is three things:

* **The gate.** Every edit stays inert outside the requesting unit, so that the user can apply the
  patch to their own tree and get the build they shipped with the unit's cargo feature off. The
  editor writes that ``cfg`` itself, told the feature and the gated shape each kind of edit takes
  (``cvlr_munge_editor_system.j2``), and the reviewer checks it. Nothing checks mechanically that
  the ungated text is still the developer's.
* **The compile check** (:func:`gate_edits`): the overlay is staged into the run's working tree under
  the build permit and compiled with the unit's features. An edited source file rustc never read, or
  one in a crate built without the unit's feature, is refused. A submission also has to compile with
  that feature off.
* **The write boundary** (:func:`editable_paths`): the project's own crates' sources and manifests,
  never a dependency, and never the harness directories, which are the author's.
"""

import dataclasses
import logging
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from pathlib import Path, PurePath, PurePosixPath
from typing import NotRequired, override

from langchain_core.messages import AnyMessage
from langchain_core.tools import BaseTool
from langgraph.graph import MessagesState
from langgraph.types import Command
from langgraph.store.base import BaseStore
from pydantic import Field

from graphcore.graph import Builder
from graphcore.tools.schemas import WithAsyncDependencies, WithInjectedId, WithInjectedState
from graphcore.tools.vfs import GlobalExcludeArg, VFSAccessor, VFSInput, VFSState

from composer.cargo.depinfo import compiled_sources, dep_info_beside
from composer.cargo.session import BuiltLibrary, CompileFailed, Compiled
from composer.kb.kb_context import with_cvlr_solana_facts
from composer.pipeline.ecosystem import Ecosystem
from composer.spec.agent_index import AgentIndex
from composer.spec.context import CacheKey, CvlrGeneration, EditorAgent, SourceCode, WorkflowContext
from composer.spec.cvlr.deliverable import source_digest
from composer.spec.cvlr.scaffold import ENVS_DIR, SPECS_DIR
from composer.spec.cvlr.state import CvlrGenerationState
from composer.spec.cvlr.tree import Editable, ProjectSource, check_edit
from composer.spec.cvlr.tuning import SummaryDirective
from composer.spec.cvlr.verify import HarnessTarget, batched_with_a_change
from composer.spec.graph_builder import run_to_completion
from composer.spec.service_host import ServiceHost, Sort
from composer.spec.source.live_explorer import LiveEditTools, setup_live_edits
from composer.spec.source.munge.edit_oracle import mk_oracle
from composer.spec.source.munge.edit_store import EditStore, MungeEditor
from composer.spec.source.munge.edit_tools import edit_history_tools
from composer.spec.source.munge.munge_agent import (
    CommonMungeDescription,
    FeedbackBuilder,
    GiveUpTool,
    MungeRefusal,
    RequestReviewTool,
    ReviewDeps,
    accept_edits,
    committed_edit_message,
    munge_feedback_judge,
    submission_with_company,
    unapproved,
)
from composer.spec.source.munge.tool_names import (
    CODE_EDITOR,
    COMMIT_EDIT,
    GIVE_UP,
    REQUEST_REVIEW,
    REVERT_TO_EDIT,
    SUBMIT_EDIT,
)
from composer.spec.source.munge.vfs_diff import edited_paths, summarize_changes
from composer.spec.util import uniq_thread_id
from composer.ui.tool_display import tool_display

_log = logging.getLogger(__name__)

EDITOR_KEY = CacheKey[CvlrGeneration, EditorAgent]("cvlr-editor")


# ---------------------------------------------------------------------------------------------
# the editing kit


def editable_paths(
    project: Path, source: ProjectSource, package_dir: Path
) -> Callable[[PurePath], bool]:
    """The editor's write filter, in graphcore's exclusion polarity: True for a path it may not
    write.

    It may write the project's own crates' sources and manifests (:func:`check_edit`), except the
    verified package's ``specs`` and ``envs`` directories: the first holds every unit's harness
    module, which is the author's and which the tree overlays from state, and the second holds the
    tuning files the prover's conf names, which ``summarize_for_prover`` writes. ``package_dir`` is
    relative to ``project``, as the paths the filter is asked about are.
    """
    if package_dir.is_absolute():
        raise ValueError(f"the package directory must be relative to the project: {package_dir}")
    reserved = tuple(
        PurePosixPath((package_dir / d).as_posix()) for d in (SPECS_DIR, ENVS_DIR)
    )

    resolved_reserved = tuple((project / r).resolve() for r in reserved)

    def excluded(path: PurePath) -> bool:
        relative = PurePosixPath(path.as_posix())
        # Resolved too: a symlink elsewhere in the sources may point into either directory.
        resolved = (project / relative).resolve()
        return (
            any(relative.is_relative_to(r) for r in reserved)
            or any(resolved.is_relative_to(r) for r in resolved_reserved)
            or not isinstance(check_edit(project, source, str(relative)), Editable)
        )

    return excluded


@dataclasses.dataclass(frozen=True)
class EditingServices:
    """What the run's services contribute to program editing, before preflight has said what an
    edit may touch.

    Carried from the entry point to :func:`program_editing`, which finishes the kit once the
    project's own crates are known.
    """

    #: Where edits are committed: run-scoped, keyed by the overlay's digest.
    store: EditStore
    #: The frozen code explorer's cache, which the live explorer reads through so that findings
    #: recorded before any edit stay visible.
    explorer_index: AgentIndex
    indexed_store: BaseStore
    source_key: str
    #: The agents' read filter: the ecosystem's, plus the run's own work directory.
    forbidden_read: GlobalExcludeArg
    recursion_limit: int


@dataclasses.dataclass(frozen=True)
class ProgramEditing:
    """The run's program-editing kit: the VFS-aware tools every agent of a unit reads the program
    through, and the store edits are committed to."""

    live: LiveEditTools
    store: EditStore


def program_editing(
    services: EditingServices,
    env: ServiceHost,
    source: SourceCode,
    project_source: ProjectSource,
    package_dir: Path,
    ecosystem: Ecosystem,
) -> ProgramEditing:
    """Finish the editing kit: tools reading the project through a unit's overlay, and writing only
    where :func:`editable_paths` allows."""
    project = Path(source.project_root)
    surface = dataclasses.replace(source, forbidden_read=services.forbidden_read)
    live = setup_live_edits(
        builder=env.builder_lite(),
        sc=surface,
        base_store=services.explorer_index,
        store=services.indexed_store,
        source_key=services.source_key,
        oracle=mk_oracle(services.store, surface),
        recursion_limit=services.recursion_limit,
        ecosystem=ecosystem,
        forbidden_write=editable_paths(project, project_source, package_dir),
    )
    return ProgramEditing(live=live, store=services.store)


@dataclasses.dataclass(frozen=True)
class EditingJudgeHost:
    """A property judge's construction surface: the reference tools, plus the source tools that read
    the unit's edited program rather than the project as shipped. The judge's state must carry the
    unit's ``vfs`` and ``version_history``."""

    env: ServiceHost
    editing: ProgramEditing

    def builder_heavy(self) -> Builder[None, None, None]:
        return self.env.builder_heavy()

    @property
    def sort(self) -> Sort:
        return self.env.sort

    @property
    def judge_tools(self) -> tuple[BaseTool, ...]:
        live = self.editing.live
        return self.env.rag_tools + live.read_tools + (live.explorer, live.doc_tool)



# ---------------------------------------------------------------------------------------------
# the compile gate


@dataclasses.dataclass(frozen=True)
class Accepted:
    """The overlay builds, and every edited source file reached the compiler, in a crate built with
    the unit's feature."""


@dataclasses.dataclass(frozen=True)
class DoesNotCompile:
    diagnostics: str


@dataclasses.dataclass(frozen=True)
class NotCompiled:
    """The build succeeded and these edited files were never read by rustc.

    The Solana ``EditsNotCompiled``, and the failure it catches is the quietest one this backend
    has: an edit in a file no enabled feature reaches changes nothing, reports nothing, and leaves
    the report carrying a source-edit record for a change that had no effect.
    """

    paths: tuple[str, ...]


@dataclasses.dataclass(frozen=True)
class NotActivated:
    """These edited files are in local crates the build compiled without the unit's feature, so
    whatever the edits gate on it was compiled out. rustc reads the file either way, so dep-info
    does not show it."""

    paths: tuple[str, ...]


@dataclasses.dataclass(frozen=True)
class NotChecked:
    """The build succeeded but its dep-info could not be found, so whether the edits reached the
    compiler is unknown. The edits are refused, not accepted unchecked."""

    reason: str


type GateOutcome = Accepted | DoesNotCompile | NotCompiled | NotActivated | NotChecked


async def gate_edits(
    target: HarnessTarget,
    *,
    draft: str,
    summaries: Sequence[SummaryDirective],
    overlay: dict[str, str],
    edited: Iterable[str],
) -> GateOutcome:
    """Stage ``overlay`` into the run's working tree, compile it, and check ``edited`` arrived.

    The author's side of the build rides in rather than being captured when the editor was built:
    the draft moves under the editor's feet, and compiling an overlay against a stale one would
    check something nobody is going to submit.

    Only ``.rs`` files are checked: a manifest is never in dep-info.

    Nothing needs undoing afterwards. The tree is derived from state, so whichever unit stages next
    replaces this overlay, and an edit the author never commits is simply never staged again.
    """
    async with target.build_slot() as permit:
        staged = await permit.stage(draft, summaries, overlay)
        run = await staged.check()
        match run.verdict:
            case CompileFailed(diagnostics=diagnostics):
                return DoesNotCompile(diagnostics)
            case Compiled(libraries=libraries):
                return _reached(target, libraries, [p for p in edited if p.endswith(".rs")])


def _reached(
    target: HarnessTarget, libraries: Sequence[BuiltLibrary], edited: Iterable[str]
) -> GateOutcome:
    """Whether the build that compiled ``libraries`` read each of the ``edited`` sources, in a crate
    with the unit's feature on. Read under the permit: the next build may replace the dep-info."""
    workdir = target.session.workdir
    verified = target.package_root.resolve()
    built: dict[Path, list[BuiltLibrary]] = {}
    for library in libraries:
        built.setdefault(library.package_root.resolve(), []).append(library)

    unread: list[str] = []
    inactive: list[str] = []
    for path in sorted(edited):
        source = (workdir / path).resolve()
        crate = max(
            (root for root in built if source.is_relative_to(root)),
            key=lambda root: len(root.parts),
            default=None,
        )
        if crate is None:
            if source.is_relative_to(verified):
                return _no_dep_info(target.package)
            unread.append(path)
            continue
        active = [b for b in built[crate] if target.unit.feature in b.features]
        if not active:
            inactive.append(path)
            continue
        reads = [_sources_of(b, (workdir, target.package_root)) for b in active]
        if any(r is not None and source in r for r in reads):
            continue
        if None in reads:
            return _no_dep_info(active[0].crate_name)
        unread.append(path)
    if inactive:
        return NotActivated(tuple(inactive))
    return NotCompiled(tuple(unread)) if unread else Accepted()


def _sources_of(library: BuiltLibrary, roots: tuple[Path, ...]) -> frozenset[Path] | None:
    dep_info = dep_info_beside(library.outputs, library.crate_name)
    return None if dep_info is None else compiled_sources(dep_info, roots)


def _no_dep_info(crate: str) -> NotChecked:
    return NotChecked(
        f"cargo reported no readable dep-info for `{crate}`, so whether these edits reached the "
        "compiler could not be established"
    )


async def check_without_the_unit(
    target: HarnessTarget,
    *,
    draft: str,
    summaries: Sequence[SummaryDirective],
    overlay: dict[str, str],
) -> CompileFailed | None:
    """Why ``overlay`` does not compile with the unit's feature off, or None when it does.

    Catches a ``not(feature)`` half that lost something the program uses. That it still builds does
    not show it is what the developer wrote, which stays the reviewer's to check.
    """
    async with target.build_slot() as permit:
        staged = await permit.stage(draft, summaries, overlay)
        verdict = (await staged.check_without_the_unit()).verdict
    return verdict if isinstance(verdict, CompileFailed) else None


# ---------------------------------------------------------------------------------------------
# the editor's state


class EditorStateExtra(VFSState):
    #: The author's problem statement and harness, carried through to the reviewer so it can judge
    #: whether the edits stayed on script rather than merely being defensible in the abstract.
    request: str
    #: The author's overlay when the request was made: what the review diffs against.
    orig_vfs: dict[str, str]
    #: Digest of the overlay the reviewer approved. ``submit_edit`` fires only when it still
    #: matches, so any edit after approval voids it.
    reviewed_digest: str | None
    memory: str | None
    #: The author's side of the build, as it stood when the request was made. Carried rather than
    #: captured at construction because the gate compiles the overlay *with* the author's harness,
    #: and a stale copy would gate something nobody is going to submit.
    draft: str
    summaries: list[SummaryDirective]


class EditorInput(EditorStateExtra, VFSInput):
    pass


class EditorState(EditorStateExtra, MessagesState):
    result: NotRequired[CommonMungeDescription | MungeRefusal]


# ---------------------------------------------------------------------------------------------
# submission


@dataclasses.dataclass(frozen=True)
class SubmitDeps:
    target: HarnessTarget
    #: Resolves the overlay against the project, to tell which of its files the edit changed.
    mat: VFSAccessor[VFSState]


class SubmitTurnState(EditorStateExtra):
    messages: list[AnyMessage]


@tool_display("Submitting edits", "Submit")
class SubmitEdits(
    WithInjectedState[SubmitTurnState],
    WithInjectedId,
    WithAsyncDependencies[Command | str, SubmitDeps],
):
    """Submit your finished edits.

    Accepted only when an approving `request_review` still stands for these exact edits **and** the
    program compiles with them, with every edited source file actually read by the build, and still
    compiles with the unit's feature off. On failure you get the reason and keep working; this does
    not end your turn.
    """

    summary: CommonMungeDescription = Field(description="Your account of the completed changes.")

    @override
    async def run(self) -> Command | str:
        if (batched := submission_with_company(self.state)) is not None:
            return batched
        if (lapsed := unapproved(self.state)) is not None:
            return lapsed
        with self.tool_deps() as deps:
            outcome = await _compile_the_edits(self.state, deps)
            match outcome:
                case str(refusal):
                    return refusal
                case Accepted():
                    pass
                case _:
                    return _describe(outcome)
            broken = await check_without_the_unit(
                deps.target,
                draft=self.state["draft"],
                summaries=self.state["summaries"],
                overlay=self.state["vfs"],
            )
        if broken is not None:
            return (
                f"Your edits compile with `{deps.target.unit.feature}` on, but the program no "
                "longer compiles with it off, which is the half the user ships. Something the "
                "developer wrote was changed or removed outside the gate; restore it.\n\n"
                f"{broken.diagnostics}"
            )
        return accept_edits(self.tool_call_id, self.summary)


#: The editor's own compile, before any review.
CHECK_EDITS = "check_edits"


@tool_display("Compiling the edits", "Compile")
class CheckEdits(
    WithInjectedState[EditorStateExtra],
    WithAsyncDependencies[str, SubmitDeps],
):
    """Compile the program with your current edits, under the unit's features, without submitting.

    Reports rustc's errors, or which edited files the build never read. Needs no review, and
    changes nothing: use it to iterate to a clean build before you ask for one.
    """

    @override
    async def run(self) -> str:
        with self.tool_deps() as deps:
            outcome = await _compile_the_edits(self.state, deps)
        match outcome:
            case str(refusal):
                return refusal
            case Accepted():
                return "Your edits compile, and the build read every source file you edited."
            case _:
                return _describe(outcome)


async def _compile_the_edits(state: EditorStateExtra, deps: SubmitDeps) -> GateOutcome | str:
    """Gate the overlay in ``state``, or say why there is nothing to gate."""
    target = deps.target
    reserved = _reserved_dirs(target)
    refused = [
        check.describe()
        for path in state["vfs"]
        if not isinstance(check := target.tree.check_edit(path), Editable)
    ] + [
        f"{path}: the author's harness and tuning files"
        for path in state["vfs"]
        if any(PurePosixPath(path).is_relative_to(r) for r in reserved)
    ]
    if refused:
        return "These paths are outside what an edit to the program may touch:\n" + "\n".join(
            f"  {r}" for r in refused
        )
    edited = edited_paths(state, deps.mat, state["orig_vfs"])
    if not edited:
        return "You have changed nothing. Make the edit, or `give_up` and say why."
    return await gate_edits(
        target,
        draft=state["draft"],
        summaries=state["summaries"],
        overlay=state["vfs"],
        edited=edited,
    )


def _reserved_dirs(target: HarnessTarget) -> tuple[PurePosixPath, ...]:
    package = PurePosixPath(target.package_root.relative_to(target.session.workdir).as_posix())
    return (package / SPECS_DIR.as_posix(), package / ENVS_DIR.as_posix())


def _describe(outcome: DoesNotCompile | NotCompiled | NotActivated | NotChecked) -> str:
    match outcome:
        case DoesNotCompile(diagnostics=diagnostics):
            return f"Your edits do not compile.\n\n{diagnostics}"
        case NotCompiled(paths=paths):
            return (
                "The build succeeded, but rustc never read "
                f"{', '.join(paths)} — so your edits to those files changed nothing about "
                "what is verified. The file is behind a `cfg` this build does not enable, or "
                "nothing declares its module. Edit a file the build actually compiles, or give "
                "up and say so."
            )
        case NotActivated(paths=paths):
            return (
                f"The build succeeded, but it compiled the crate holding {', '.join(paths)} "
                "without the unit's feature, so what you gated there was compiled out and changed "
                "nothing. Declare the feature in that crate's `Cargo.toml`, and forward it from "
                'the program\'s: `"<crate>/<feature>"` in its `<feature>` entry.'
            )
        case NotChecked(reason=reason):
            _log.warning("cvlr: edits not accepted — %s", reason)
            return (
                f"Your edits compile, but {reason}, so they cannot be accepted. This is not "
                "something an edit can fix: give up and say so."
            )


# ---------------------------------------------------------------------------------------------
# the author's side


#: The author's tools whose result changes what the editor is handed: the draft it builds against,
#: the program's applied edits, and the summaries.
CHANGES_WHAT_THE_EDITOR_READS = frozenset({
    "put_harness",
    COMMIT_EDIT,
    REVERT_TO_EDIT,
    "summarize_for_prover",
})


@dataclasses.dataclass(frozen=True)
class EditorDeps:
    """What the author-facing tool needs to run one editor conversation and keep its result."""

    target: HarnessTarget
    runner: Callable[[EditorInput, str], Awaitable[EditorState]]
    store: EditStore
    mat: VFSAccessor[VFSState]
    #: The unit's sources before any edit (:func:`~composer.spec.cvlr.deliverable.unit_sources`).
    sources: Mapping[str, str]


def with_the_harness(request: str, target: HarnessTarget, draft: str) -> str:
    """The author's request, followed by its harness as it stands.

    The editor and its reviewer read the program through the project, where the harness is not:
    it lives in the author's state until a build stages it. A stand-in the request names is in it,
    and both must see that it exists and what it takes.
    """
    path = target.module_path.relative_to(target.session.workdir).as_posix()
    return (
        f"{request}\n\nThe author's harness, `{path}`, as it stands. It is the author's: read it, "
        f"never edit it.\n\n```rust\n{draft}\n```"
    )


@tool_display("Asking the code editor", "Editor")
class CodeEditor(
    WithInjectedState[CvlrGenerationState],
    WithInjectedId,
    WithAsyncDependencies[str, EditorDeps],
):
    """Ask a dedicated editor to change the program under verification.

    You do not edit the program yourself, and you should reach for this only after the conf, your
    rule and `summarize_for_prover` have all failed to move the block.

    **Describe the problem, not the edit.** You own the diagnosis — you are the one who saw the
    prover fail — and the editor owns what to do about it within its charter. A request that
    prescribes an edit is one the editor has to re-derive anyway; a request that names the symptom
    and the code in the way is one it can act on.

    Good: "Rule `rule_fee_conserved` comes back with no verdict; the trace stops in
    `calculate_fees` in `programs/vault/src/state/reserve.rs` on the `?` at its first fallible call,
    and the prover reports [3308] on the error type's Display impl."
    Good: "I need to state a property about the vault's share balance *during*
    `process_deposit`, after the transfer and before the mint, and there is no function boundary
    there to hang a rule on."
    Bad: "Add `#[cfg_attr(feature = \\"certora\\", cvlr::early_panic)]` to `calculate_fees`."

    What comes back has compiled and been approved by a reviewer, but is **not** applied yet: read
    the diff, and apply it with `commit_edit` and the key it names. Every applied edit is carried
    into the report with its justification, and applying one invalidates the prover stamp — re-run
    `verify_rules`.
    """

    request: str = Field(
        description="A short, concrete statement of the problem you want solved: what failed, "
        "which rule, and which code you believe is in the way."
    )

    @override
    async def run(self) -> str:
        if (
            refusal := batched_with_a_change(self.state, CODE_EDITOR, CHANGES_WHAT_THE_EDITOR_READS)
        ) is not None:
            return refusal
        draft = self.state["curr_spec"]
        if draft is None:
            return "No harness written yet — put a draft first, so the editor can build against it."
        with self.tool_deps() as deps:
            feature = deps.target.unit.feature
            commission = with_the_harness(self.request, deps.target, draft)
            state = await deps.runner(
                EditorInput(
                    input=[
                        f"The requesting unit's cargo feature is `{feature}`. Every edit you make "
                        f"is gated on it.",
                        commission,
                    ],
                    request=commission,
                    vfs=dict(self.state["vfs"]),
                    orig_vfs=dict(self.state["vfs"]),
                    reviewed_digest=None,
                    memory=None,
                    draft=draft,
                    summaries=list(self.state["summaries"]),
                ),
                self.tool_call_id,
            )
            assert "result" in state
            outcome = state["result"]
            if isinstance(outcome, MungeRefusal):
                return (
                    f"The editor refused your request:\n\n{outcome.explanation}\n\n"
                    "If the property cannot be stated without the change it declined to make, "
                    "record a skip naming the kind of change it would have needed."
                )
            key = await deps.store.commit(
                state["vfs"],
                executive_summary=outcome.executive_summary,
                why_sound=outcome.why_sound,
                attribution=MungeEditor(),
                edited_from=await self._edited_from(state["vfs"], deps),
            )
            diff = summarize_changes(state, deps.mat, self.state["vfs"])
        return committed_edit_message(outcome, key, diff)

    async def _edited_from(
        self, edited: Mapping[str, str], deps: EditorDeps
    ) -> dict[str, str | None]:
        """What each file in ``edited`` was before any edit. One the author's working copy already
        had an edit to keeps that edit's record, which may be from an earlier run."""
        history = self.state["version_history"]
        last = await deps.store.read(history[-1]) if history else None
        recorded = {} if last is None else last.edited_from
        already_edited = self.state["vfs"]
        return {
            path: recorded[path] if path in recorded else source_digest(deps.sources, path)
            for path in edited
            if path in recorded or path not in already_edited
        }


# ---------------------------------------------------------------------------------------------
# assembly


def _cvlr_review_prompts(b: FeedbackBuilder) -> FeedbackBuilder:
    return b.with_sys_prompt_template("cvlr_munge_review_system.j2").with_initial_prompt(
        with_cvlr_solana_facts(
            "Review the following proposed edits to the program under verification. The author's "
            "original request, the editor's report, and the diff of the edits follow."
        )
    )


def editor_tools(
    ctx: WorkflowContext[CvlrGeneration],
    env: ServiceHost,
    *,
    target: HarnessTarget,
    editing: ProgramEditing,
    sources: Mapping[str, str],
) -> list[BaseTool]:
    """The author's program-editing tools: commission an edit, and apply, list and revert the ones
    it commissioned.

    No tool that writes the program is among them. One entity edits the program under
    verification, and this is where that is enforced rather than asked for.
    """
    editor_ctx = ctx.child(EDITOR_KEY)
    live = editing.live
    reviewer = munge_feedback_judge(editor_ctx, env, live, prompts=_cvlr_review_prompts)
    feature = target.unit.feature

    workflow = (
        env.builder_heavy()
        .with_input(EditorInput)
        .with_state(EditorState)
        .with_output_key("result")
        .with_sys_prompt_template("cvlr_munge_editor_system.j2")
        # No CVLR bundle, unlike every other CVLR agent. The charter forbids reasoning about the
        # Prover's internals, which are the bundle's subject: the author owns the diagnosis.
        .with_initial_prompt("Respond to the following edit request:")
        .with_tools(live.write_tools)
        .with_tools(
            [
                editor_ctx.get_memory_tool(),
                RequestReviewTool.bind(
                    ReviewDeps(
                        accessor=live.mat,
                        feedback=reviewer,
                        briefing=(
                            f"The requesting unit's cargo feature is `{feature}`. Every Rust hunk "
                            f"must be gated on it, and on it alone.",
                        ),
                    )
                ).as_tool(REQUEST_REVIEW),
                CheckEdits.bind(SubmitDeps(target, live.mat)).as_tool(CHECK_EDITS),
                SubmitEdits.bind(SubmitDeps(target, live.mat)).as_tool(SUBMIT_EDIT),
                GiveUpTool.as_tool(GIVE_UP),
            ]
        )
        .compile_async()
    )

    async def runner(inp: EditorInput, tid: str) -> EditorState:
        return await run_to_completion(
            graph=workflow,
            input=inp,
            description="CVLR code editor",
            recursion_limit=ctx.recursion_limit,
            within_tool=tid,
            thread_id=uniq_thread_id("cvlr-editor"),
        )

    return [
        CodeEditor.bind(
            EditorDeps(
                target=target, runner=runner, store=editing.store, mat=live.mat, sources=sources
            )
        ).as_tool(CODE_EDITOR),
        *edit_history_tools(editing.store, live.mat),
    ]
