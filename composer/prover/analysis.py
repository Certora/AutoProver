from langchain_core.messages import ToolMessage, HumanMessage, AIMessage, BaseMessage, AnyMessage
from langchain_core.runnables import Runnable
from langchain_core.language_models.base import LanguageModelInput

from graphcore.utils import ainvoke

from composer.prover.ptypes import RuleResult
from composer.templates.loader import load_jinja_template


#: What asks for the analysis, given ``rule_name``.
CEX_INSTRUCTIONS = "cex_instructions.j2"


async def analyze_cex_raw(
        llm: Runnable[LanguageModelInput, BaseMessage],
        m: list[AnyMessage],
        rule: RuleResult,
        tool_call_id: str,
        *,
        instructions: str = CEX_INSTRUCTIONS,
) -> str | None:
    if rule.counterexample is None:
        return None

    unanswered = _unanswered_calls(m)
    if tool_call_id not in unanswered:
        raise ValueError(
            f"tool call {tool_call_id} is not an unanswered call of the last assistant turn "
            f"(unanswered: {', '.join(unanswered) or 'none'})"
        )
    new_messages = m.copy()

    prover_result = f"""
The Certora Prover found a violation for the rule {rule.name}, with the following counter example:
{rule.cex_dump}
"""
    # The API rejects a request in which any tool call of the last turn has no result. A call the
    # author made beside the prover's (a ``memory`` write, say) is still unanswered in the history
    # this request is built from, so its result can only say so.
    new_messages.extend(
        ToolMessage(
            tool_call_id=call_id,
            content=(
                prover_result
                if call_id == tool_call_id
                else "(This call's result is not part of this request.)"
            ),
        )
        for call_id in unanswered
    )
    new_messages.append(
        HumanMessage(
            content=load_jinja_template(instructions, rule_name=rule.name)
        )
    )

    res = await ainvoke(llm, new_messages)
    if not isinstance(res, AIMessage):
        return None
    return res.text


def _unanswered_calls(m: list[AnyMessage]) -> list[str]:
    """The ids of the last assistant turn's tool calls that no later message answers.

    A call whose arguments did not parse is one of them: the request still carries it.
    """
    for i in range(len(m) - 1, -1, -1):
        turn = m[i]
        if isinstance(turn, AIMessage):
            answered = {r.tool_call_id for r in m[i + 1:] if isinstance(r, ToolMessage)}
            ids = dict.fromkeys(c["id"] for c in (*turn.tool_calls, *turn.invalid_tool_calls))
            return [i for i in ids if i is not None and i not in answered]
    return []
