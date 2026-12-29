from dataclasses import dataclass
from typing import NotRequired, Callable, Awaitable, override, Protocol, Iterable, Sequence
from typing_extensions import TypedDict
from pydantic import BaseModel, Field


from langgraph.graph import MessagesState
from langgraph.types import Command

from langchain_core.tools import BaseTool
from langchain_core.messages import AIMessage, AnyMessage, ToolMessage

from .edit_store import EditStore, MungeEditor, vfs_digest
from .vfs_diff import summarize_changes
from composer.spec.source.conf_maps import (
    CompilerSettings, MapViolations, extend_compiler_maps, map_violation_message,
)
from .compile_check import check_edits_compile, BuildFailed, EditsNotCompiled
from .erc7201 import ComputeErc7201Slot, ComputeKeccakString
from .tool_names import (
    CODE_EDITOR, COMMIT_EDIT, CONFIG_EDIT, ERC7201_SLOT, GIVE_UP, KECCAK_STRING,
    REQUEST_REVIEW, SUBMIT_EDIT,
)

from graphcore.graph import Builder, FlowInput
from graphcore.tools.vfs import VFSState, VFSAccessor, VFSInput
from graphcore.tools.schemas import (
    WithAsyncDependencies, WithImplementation, WithInjectedState, WithInjectedId,
)
from composer.spec.context import WorkflowContext, CVLGeneration, CacheKey, EditorAgent, EditorJudge
from composer.spec.system_model import SolidityIdentifier
from composer.spec.service_host import ServiceHost
from composer.spec.graph_builder import run_to_completion, bind_standard
from composer.spec.util import uniq_thread_id
from composer.tools.thinking import RoughDraftState, get_rough_draft_tools

class MungerStateExtra(VFSState):
    drafted: bool
    memory: str | None
    orig_vfs: dict[str, str]
    compile_conf: dict
    # The author's problem statement, piped through to the reviewer so it can
    # judge whether the edits stay on script.
    request: str
    # Hash of the VFS the reviewer approved. submit_edit only fires when this
    # matches the current VFS hash, so any edit after approval silently voids it —
    # the editor can't get a review and then sneak in further changes.
    reviewed_digest: str | None

class CommonMungeDescription(
    BaseModel
):
    """A holistic description of your changes"""
    executive_summary: str = Field(description="An executive summary of your changes, fully covering each part of the diff with the existing source code")

    how_to_apply: str | None = Field(description="What changes might need to be made by the upstream verification author to make effective use of your changes")

    why_sound: str = Field(description="A precise, reasoned argument why your changes are *either* sound, OR an acceptable over-approximation")

class AddedFile(BaseModel):
    """A file this edit created, destined for the compilation's file set."""
    path: str = Field(description="Project-relative path of the created file")
    contract: SolidityIdentifier | None = Field(
        default=None,
        description="The Solidity identifier the file contributes to the scene, when it does "
        "not match the file stem; leave null otherwise",
    )
    compiler_settings: CompilerSettings | None = Field(
        default=None,
        description="Explicit per-file compiler settings for this file. Required exactly when "
        "the prover configuration carries the corresponding per-file compiler map (and no "
        "existing entry matches the file); rejected when it does not.",
    )


class MungeDescription(
    CommonMungeDescription
):
    """A holistic description of your changes & any extra entry points you added"""
    added_files: list[AddedFile] = Field(description="A manifest of files you added that should be added to the compilation steps. Empty if no files were added")

class MungeRefusal(BaseModel):
    """
    A structured description of why you are refusing to make the requested edits
    """
    explanation: str = Field(description="A concise description of why you are refusing to make the edit or why such an edit is not possible.")

class MungerAgentInput(MungerStateExtra, VFSInput):
    ...

class MungerAgentState(MungerStateExtra, MessagesState):
    result: NotRequired[MungeDescription | MungeRefusal]

@dataclass
class MungeToolDeps:
    graph_runner: Callable[[MungerAgentInput, str], Awaitable[MungerAgentState]]
    edit_store: EditStore
    accessor: VFSAccessor[VFSState]

class MungeStateDeps(TypedDict):
    config: dict
    vfs: dict[str, str]

def committed_edit_message(
    d: CommonMungeDescription, application_key: str, diff: str, *, notes: str = ""
) -> str:
    """What the author is told about an edit the editor finished: its account, the key that
    applies it, and the diff."""
    return f"""
The editor finished responding to your request.

**Executive Summary**:
{d.executive_summary}

**Soundness Argument**:
{d.why_sound}

**Integration notes**:
{"(None provided)" if not d.how_to_apply else d.how_to_apply}
{notes}
You can apply this edit to your working source by calling `{COMMIT_EDIT}({application_key})`

-----

The diff of the edit is as follows:

{diff}
"""


class EditMungeTool(WithAsyncDependencies[str, MungeToolDeps], WithInjectedId, WithInjectedState[MungeStateDeps]):
    """
    Call this tool to request for a dedicated agent to make small,
    targeted changes to the source code under verification. You should invoke this
    tool only after exhausting other plausible strategies.

    You are *not* responsible for telling the agent what edits to make.
    Rather you must describe the problem you are hoping to solve by edits made
    by the agent.

    Good request: "The inline assembly access in `readStoreData()` is crashing the prover. Can you rewrite it to use standard Solidity?"
    Good request: "The iterative computation of sqrt inlined in `computePriceCurve()` needs to be summarized to avoid a timeout, can you refactor it into
    a standalone function"
    Good request: "The contract keeps its state in a struct at a hand-derived constant storage slot, which the prover's storage analysis cannot resolve. Can you move it to standard, annotated ERC-7201 namespaced storage?"
    Bad request: "Add the following line to the beginning of `transferAdmin()`: `require(msg.sender == address(this))`"
    Bad request: "Delete the body of `compoundInterest()`, it's too difficult for the prover."
    """
    request: str = Field(description="A short, concise, natural language request for an edit; it must include the problem" \
    "you're trying to solve, and the intended 'shape' of the solution.")

    @override
    async def run(self) -> str:
        with self.tool_deps() as deps:
            agent_input = MungerAgentInput(
                input=[self.request],
                request=self.request,
                orig_vfs=self.state["vfs"].copy(),
                drafted=False,
                memory=None,
                compile_conf=self.state["config"],
                vfs=self.state["vfs"].copy(),
                reviewed_digest=None,
            )
            res = await deps.graph_runner(
                agent_input, self.tool_call_id
            )
            assert "result" in res
            d = res["result"]
            if isinstance(d, MungeRefusal):
                return f"The editor refused your request with the following reason:\n\n{d.explanation}"
            
            application_key = await deps.edit_store.commit(
                res["vfs"],
                executive_summary=d.executive_summary,
                why_sound=d.why_sound,
                attribution=MungeEditor(),
            )
            diff = summarize_changes(
                res, deps.accessor, self.state["vfs"]
            )
            def _added_line(af: AddedFile) -> str:
                explicit = (
                    af.compiler_settings.model_dump(exclude_none=True)
                    if af.compiler_settings is not None else {}
                )
                return f"`{af.path}`" + (
                    f" (contract `{af.contract}`)" if af.contract is not None else ""
                ) + (
                    f" (explicit compiler settings: {explicit})" if explicit else ""
                )

            added_note = (
                "\n**New files**: " + ", ".join(_added_line(af) for af in d.added_files)
                + f" — after applying this edit, register them with `{CONFIG_EDIT}`, passing "
                "the same contract name and explicit compiler settings (when given), or the "
                "prover will never compile them.\n"
                if d.added_files else ""
            )
            return committed_edit_message(d, application_key, diff, notes=added_note)

class EditToolsHost(
    Protocol
):
    @property
    def write_tools(self) -> Iterable[BaseTool]: ...

    @property
    def read_tools(self) -> Iterable[BaseTool]: ...

    @property
    def mat(self) -> VFSAccessor[VFSState]: ...

EDITOR_KEY = CacheKey[CVLGeneration, EditorAgent]("editor")
JUDGE_KEY = CacheKey[EditorAgent, EditorJudge]("judge")


# ---------------------------------------------------------------------------
# Feedback judge
# ---------------------------------------------------------------------------

class MungeFeedback(BaseModel):
    """The reviewer's verdict on the proposed edits."""
    good: bool = Field(description="Whether the edits are acceptable as-is, or need more work.")
    feedback: str = Field(description="Actionable feedback if work is needed; may be empty when the edits are good.")


class MungeFeedbackState(RoughDraftState, VFSState, MessagesState):
    result: NotRequired[MungeFeedback]


class MungeFeedbackInput(FlowInput, RoughDraftState, VFSState):
    pass


# (current vfs, review parts, calling tool_call_id) -> verdict
MungeFeedbackThunk = Callable[[dict[str, str], list[str | dict], str], Awaitable[MungeFeedback]]

type FeedbackBuilder = Builder[MungeFeedbackState, None, MungeFeedbackInput]


def _solidity_review_prompts(b: FeedbackBuilder) -> FeedbackBuilder:
    return b.with_sys_prompt_template(
        "munge_feedback_system.j2"
    ).with_initial_prompt_template(
        "munge_feedback_prompt.j2"
    )


def munge_feedback_judge(
    ctx: WorkflowContext[EditorAgent],
    env: ServiceHost,
    edit_tools: "EditToolsHost",
    *,
    prompts: Callable[[FeedbackBuilder], FeedbackBuilder] = _solidity_review_prompts,
) -> MungeFeedbackThunk:
    """Build the editor's feedback judge. Its read-only VFS tools inspect the
    *editor's* current VFS: the caller seeds that VFS into the judge's own state
    at invocation time (see ``the_tool``), so the judge reviews the edited source
    rather than the on-disk baseline.

    ``prompts`` sets the system and initial prompts, which are what one chain's
    review differs from another's in."""
    feedback_ctx = ctx.child(JUDGE_KEY)

    rough_draft_tools = get_rough_draft_tools(MungeFeedbackState)

    def wrote_rough_draft(s: MungeFeedbackState, _: MungeFeedback) -> str | None:
        if not s["drafted"]:
            return "Completion REJECTED: never wrote a rough draft for review"
        return None

    workflow = bind_standard(
        env.builder_heavy(), MungeFeedbackState, validator=wrote_rough_draft
    ).with_input(
        MungeFeedbackInput
    ).inject(
        prompts
    ).with_tools(
        [*rough_draft_tools, feedback_ctx.get_memory_tool(), *edit_tools.read_tools]
    ).compile_async()

    async def the_tool(
        vfs: dict[str, str],
        review: list[str | dict],
        within_tool: str,
    ) -> MungeFeedback:
        res = await run_to_completion(
            workflow,
            MungeFeedbackInput(input=review, vfs=vfs, memory=None, drafted=False),
            thread_id=uniq_thread_id("munge-feedback"),
            recursion_limit=ctx.recursion_limit,
            description="Editor feedback judge",
            within_tool=within_tool,
        )
        assert "result" in res
        return res["result"]

    return the_tool


# ---------------------------------------------------------------------------
# Completion tools
# ---------------------------------------------------------------------------

class GiveUpTool(WithInjectedId, WithImplementation[Command]):
    """
    Abandon the edit request. Use this only when the requested change is
    impossible, cannot be made soundly, or is outside what your instructions
    allow you to make — explain why in the caller's terms.
    """
    explanation: str = Field(description="Why the requested edit cannot or should not be made.")

    @override
    def run(self) -> Command:
        return Command(update={
            "result": MungeRefusal(explanation=self.explanation),
            "messages": [ToolMessage(tool_call_id=self.tool_call_id, content="Acknowledged.")],
        })


class ReviewStateSlice(VFSState):
    orig_vfs: dict[str, str]
    request: str


@dataclass
class ReviewDeps:
    accessor: VFSAccessor[VFSState]
    feedback: MungeFeedbackThunk
    #: What the reviewer must know about this editor's commission that neither the request nor
    #: the diff says, placed just before the diff.
    briefing: Sequence[str] = ()


class RequestReviewTool(
    WithAsyncDependencies[Command, ReviewDeps],
    WithInjectedId,
    WithInjectedState[ReviewStateSlice],
):
    """
    Ask the reviewer to evaluate your current edits. The reviewer inspects the
    edited source and the diff and either approves it or hands back feedback to
    address. You must earn an approving review before you can submit — and the
    approval is tied to the exact edits you have now, so any further change voids
    it and you must request review again.
    """
    summary: CommonMungeDescription = Field(description="A holistic description of the changes you want reviewed.")

    def _review(self, diff: str, briefing: Sequence[str]) -> list[str | dict]:
        parts: list[str | dict] = [
            f"The author's original request to the editor:\n\n{self.state['request']}",
            "The editor proposes the following changes to the source under verification.",
            f"Executive summary:\n{self.summary.executive_summary}",
            f"Soundness argument:\n{self.summary.why_sound}",
        ]
        if self.summary.how_to_apply:
            parts.append(f"Integration notes:\n{self.summary.how_to_apply}")
        parts.extend(briefing)
        parts.append("The diff of the edit:")
        parts.append(diff)
        return parts

    @override
    async def run(self) -> Command:
        with self.tool_deps() as deps:
            current: VFSState = {"vfs": self.state["vfs"]}
            diff = summarize_changes(current, deps.accessor, self.state["orig_vfs"])
            verdict = await deps.feedback(
                self.state["vfs"], self._review(diff, deps.briefing), self.tool_call_id
            )
            if verdict.good:
                # Stamp the hash of exactly what was approved; submit_edit checks it
                # against the live VFS, so a later edit invalidates the approval.
                digest = vfs_digest(self.state["vfs"])
                body = f"The reviewer approved these edits. You may now {SUBMIT_EDIT} (do not change anything first)."
            else:
                digest = None
                body = f"The reviewer has feedback you must address:\n\n{verdict.feedback}"
            return Command(update={
                "reviewed_digest": digest,
                "messages": [ToolMessage(tool_call_id=self.tool_call_id, content=body)],
            })


class ApprovalSlice(VFSState):
    reviewed_digest: str | None


def unapproved(state: ApprovalSlice) -> str | None:
    """Why the edits in ``state`` may not be submitted yet, or None when an approving review covers
    exactly them. Every submit tool asks this first."""
    if state["reviewed_digest"] != vfs_digest(state["vfs"]):
        return (
            f"These edits have not been approved as they stand. Call {REQUEST_REVIEW} "
            "on your current edits first — any change since your last review voids "
            "the approval."
        )
    return None


class SubmitTurn(ApprovalSlice):
    messages: list[AnyMessage]


def submission_with_company(state: SubmitTurn) -> str | None:
    """Why a submission may not run, or None when it is the only call of its turn.

    The calls of one turn run concurrently against the state the turn started from. An edit
    batched with the submission would land in the overlay after the submission checked, and be
    committed unreviewed and uncompiled; a give-up beside it would contradict it. Two submissions
    would both write the result, which LangGraph refuses, so neither runs.
    """
    messages = state["messages"]
    if not messages or not isinstance(last := messages[-1], AIMessage):
        return None
    if len(last.tool_calls) < 2:
        return None
    others = sorted({call["name"] for call in last.tool_calls} - {SUBMIT_EDIT})
    if not others:
        return (
            f"Not submitted: this turn called `{SUBMIT_EDIT}` {len(last.tool_calls)} times. Call it "
            f"once, in a turn of its own, with one account covering all of your changes."
        )
    named = ", ".join(f"`{name}`" for name in others)
    return (
        f"Not submitted: `{SUBMIT_EDIT}` was called in the same turn as {named}. The calls of one "
        f"turn all start from the same state, so the submission would not cover what they change. "
        f"Call `{SUBMIT_EDIT}` in a turn of its own."
    )


def accept_edits(tool_call_id: str, summary: CommonMungeDescription) -> Command:
    """The submit tool's success: the editor's account becomes its result."""
    return Command(update={
        "result": summary,
        "messages": [ToolMessage(tool_call_id=tool_call_id, content="Edits accepted.")],
    })


class SubmitStateSlice(SubmitTurn):
    compile_conf: dict


@dataclass
class SubmitDeps:
    accessor: VFSAccessor[VFSState]


class SubmitEditTool(
    WithAsyncDependencies[Command | str, SubmitDeps],
    WithInjectedId,
    WithInjectedState[SubmitStateSlice],
):
    """
    Submit your finished edits. Accepted only if an approving request_review is
    still current for these exact edits AND they compile with every added/edited
    file reached by the build. On failure you get the reason back and should keep
    working; this tool does not end your turn on failure.
    """
    summary: MungeDescription = Field(description="A holistic description of your completed changes.")

    @override
    async def run(self) -> Command | str:
        if (batched := submission_with_company(self.state)) is not None:
            return batched
        if (lapsed := unapproved(self.state)) is not None:
            return lapsed
        with self.tool_deps() as deps:
            current: VFSState = {"vfs": self.state["vfs"]}

            # The added files must join the build's file set for coverage to pass,
            # and any per-file compiler maps must match them or certoraRun rejects
            # the conf outright.
            conf = dict(self.state["compile_conf"])
            conf_files = list(conf.get("files", []))
            added_entries = [
                f"{af.path}:{af.contract}" if af.contract is not None else af.path
                for af in self.summary.added_files
            ]
            added_paths = [af.path for af in self.summary.added_files]
            for f in added_entries:
                if f not in conf_files:
                    conf_files.append(f)
            conf["files"] = conf_files
            extended = extend_compiler_maps(
                conf,
                [
                    (entry, af.compiler_settings)
                    for entry, af in zip(added_entries, self.summary.added_files)
                ],
            )
            if isinstance(extended, MapViolations):
                return (
                    "Your added files cannot join the prover configuration as declared; "
                    "fix the compiler_settings on your added_files entries and resubmit.\n\n"
                    f"{map_violation_message(extended)}"
                )

            check = await check_edits_compile(
                current, deps.accessor, extended.config, added_paths
            )
            if isinstance(check, BuildFailed):
                settings_note = (
                    "\n\nPer-file compiler-map entries were added for your new files: "
                    f"{extended.written}. If the failure is a compiler-version or "
                    "language-feature mismatch, either adapt the code to those settings or "
                    "declare explicit compiler_settings on the added_files entry."
                    if extended.written else ""
                )
                return (
                    "Your edits do not build; fix them before submitting.\n\n"
                    f"{check.reason}{settings_note}"
                )
            if isinstance(check, EditsNotCompiled):
                return (
                    "The build succeeded but these edited files were never parsed by "
                    "the compiler, so your changes don't reach the verification. Wire "
                    f"them in (or list them in added_files): {sorted(check.files)}"
                )

            return accept_edits(self.tool_call_id, self.summary)


def editor_tool(
    ctx: WorkflowContext[CVLGeneration],
    edit_store: EditStore,
    edit_tools: EditToolsHost,
    env: ServiceHost
) -> BaseTool:
    editor_ctx = ctx.child(EDITOR_KEY)

    feedback = munge_feedback_judge(editor_ctx, env, edit_tools)
    request_review = RequestReviewTool.bind(ReviewDeps(
        accessor=edit_tools.mat,
        feedback=feedback,
    )).as_tool(REQUEST_REVIEW)
    submit = SubmitEditTool.bind(SubmitDeps(
        accessor=edit_tools.mat,
    )).as_tool(SUBMIT_EDIT)
    give_up = GiveUpTool.as_tool(GIVE_UP)

    b = (
        env
        .builder_heavy()
        .with_input(MungerAgentInput)
        .with_state(MungerAgentState)
        .with_output_key("result")
        .with_sys_prompt_template("munge_editor_system.j2")
        .with_initial_prompt("Respond to the following edit request:")
        .with_tools(edit_tools.write_tools)
        .with_tools([
            editor_ctx.get_memory_tool(), request_review, submit, give_up,
            ComputeErc7201Slot.as_tool(ERC7201_SLOT),
            ComputeKeccakString.as_tool(KECCAK_STRING),
        ])
        .compile_async()
    )

    async def runner(inp: MungerAgentInput, tid: str) -> MungerAgentState:
        return await run_to_completion(
            graph=b,
            context=None,
            description="Code Editor Agent",
            input=inp,
            recursion_limit=ctx.recursion_limit,
            within_tool=tid,
            thread_id=uniq_thread_id("code-editor")
        )
    
    return EditMungeTool.bind(MungeToolDeps(
        accessor=edit_tools.mat,
        edit_store=edit_store,
        graph_runner=runner
    )).as_tool(CODE_EDITOR)

__all__ = [
    "editor_tool"
]