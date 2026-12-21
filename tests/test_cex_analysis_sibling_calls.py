"""A counterexample analysis must answer every tool call of the turn that ran the prover.

The analysis request is the author's history plus the prover's result. When the author called
another tool in the same turn (``memory`` beside ``submit_buffer`` is common), that call has no
result in the history yet, and the API rejected the whole request with a 400: "`tool_use` ids were
found without `tool_result` blocks immediately after". Every analysis in a run that did this was
lost.
"""

import pytest
from langchain_anthropic.chat_models import _format_messages
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, ToolMessage

from composer.prover.analysis import analyze_cex_raw
from composer.prover.ptypes import Counterexample, RulePath, RuleResult, UserAssertion

PROVER_CALL = "toolu_prover"
MEMORY_CALL = "toolu_memory"


class _Capture:
    """Stands in for the model: keeps the request and answers it."""

    def __init__(self) -> None:
        self.request: list[BaseMessage] = []

    async def ainvoke(self, messages: list[BaseMessage], *args, **kwargs) -> AIMessage:
        self.request = messages
        return AIMessage(content="explained")


def _violated() -> RuleResult:
    return RuleResult(
        path=RulePath(rule="rule_x"),
        counterexample=Counterexample(trace="<cex/>", origin=UserAssertion()),
        status="VIOLATED",
    )


def _turn(*call_ids: str) -> AIMessage:
    return AIMessage(content="", tool_calls=[
        {"name": "submit_buffer" if i == PROVER_CALL else "memory", "args": {}, "id": i,
         "type": "tool_call"}
        for i in call_ids
    ])


def _results(request: list[BaseMessage]) -> dict[str, str]:
    return {m.tool_call_id: m.text for m in request if isinstance(m, ToolMessage)}


def _answered_by_next_user_turn(request: list[BaseMessage]) -> list[str]:
    """The tool calls the API would see answered, in order: the tool results in the user turn that
    follows the last assistant turn, after the client merges consecutive messages."""
    _, formatted = _format_messages(request)
    last_assistant = max(i for i, f in enumerate(formatted) if f["role"] == "assistant")
    reply = formatted[last_assistant + 1]
    assert reply["role"] == "user"
    return [b["tool_use_id"] for b in reply["content"] if b.get("type") == "tool_result"]


@pytest.mark.asyncio
@pytest.mark.parametrize("calls", [(MEMORY_CALL, PROVER_CALL), (PROVER_CALL, MEMORY_CALL)])
async def test_a_call_made_beside_the_prover_is_answered_too(calls: tuple[str, str]) -> None:
    llm = _Capture()
    history = [HumanMessage("write rules"), _turn(*calls)]

    assert await analyze_cex_raw(llm, history, _violated(), PROVER_CALL) == "explained"  # type: ignore[arg-type]

    assert _answered_by_next_user_turn(llm.request) == list(calls)
    results = _results(llm.request)
    assert "<cex/>" in results[PROVER_CALL]
    assert "not part of this request" in results[MEMORY_CALL]
    assert "<cex/>" not in results[MEMORY_CALL]


@pytest.mark.asyncio
async def test_a_prover_call_alone_gets_only_its_own_result() -> None:
    llm = _Capture()
    history = [HumanMessage("write rules"), _turn(PROVER_CALL)]

    await analyze_cex_raw(llm, history, _violated(), PROVER_CALL)  # type: ignore[arg-type]

    assert _answered_by_next_user_turn(llm.request) == [PROVER_CALL]


@pytest.mark.asyncio
async def test_a_sibling_already_answered_is_not_answered_twice() -> None:
    llm = _Capture()
    history = [
        HumanMessage("write rules"),
        _turn(MEMORY_CALL, PROVER_CALL),
        ToolMessage(tool_call_id=MEMORY_CALL, content="saved"),
    ]

    await analyze_cex_raw(llm, history, _violated(), PROVER_CALL)  # type: ignore[arg-type]

    assert _answered_by_next_user_turn(llm.request) == [MEMORY_CALL, PROVER_CALL]
    assert _results(llm.request)[MEMORY_CALL] == "saved"


@pytest.mark.asyncio
async def test_a_sibling_whose_arguments_did_not_parse_is_answered_too() -> None:
    """LangChain keeps such a call in ``invalid_tool_calls``, and its ``tool_use`` block stays in
    the message content the client sends."""
    llm = _Capture()
    turn = AIMessage(
        content=[
            {"type": "tool_use", "id": MEMORY_CALL, "name": "memory", "input": {}},
            {"type": "tool_use", "id": PROVER_CALL, "name": "submit_buffer", "input": {}},
        ],
        tool_calls=[{"name": "submit_buffer", "args": {}, "id": PROVER_CALL, "type": "tool_call"}],
        invalid_tool_calls=[{
            "name": "memory", "args": "{", "id": MEMORY_CALL, "error": "bad JSON",
            "type": "invalid_tool_call",
        }],
    )

    await analyze_cex_raw(llm, [HumanMessage("write rules"), turn], _violated(), PROVER_CALL)  # type: ignore[arg-type]

    assert set(_answered_by_next_user_turn(llm.request)) == {MEMORY_CALL, PROVER_CALL}


@pytest.mark.asyncio
@pytest.mark.parametrize("history", [
    [HumanMessage("write rules")],
    [HumanMessage("write rules"), _turn(MEMORY_CALL)],
    [HumanMessage("write rules"), _turn(PROVER_CALL), ToolMessage(tool_call_id=PROVER_CALL, content="done")],
], ids=["no assistant turn", "another call", "already answered"])
async def test_a_history_that_does_not_await_the_prover_call_is_refused(
    history: list[BaseMessage],
) -> None:
    """Without this the model would be asked to explain a counterexample it was not sent."""
    llm = _Capture()

    with pytest.raises(ValueError, match=PROVER_CALL):
        await analyze_cex_raw(llm, history, _violated(), PROVER_CALL)  # type: ignore[arg-type]

    assert llm.request == []
