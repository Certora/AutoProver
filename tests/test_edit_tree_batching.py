"""`commit_edit` and `revert_to_edit` each replace the author's whole working tree, so two of them in
one turn are refused: LangGraph rejects two writes of `vfs` in one step, and an edit made from the
same tree as another would undo it."""

from typing import Any

from langchain_core.messages import AIMessage, HumanMessage

from composer.spec.source.munge.edit_tools import batched_tree_replacements


def _turn(*names: str) -> dict[str, Any]:
    calls = [{"name": n, "args": {}, "id": f"call_{i}"} for i, n in enumerate(names)]
    return {
        "messages": [HumanMessage("go"), AIMessage(content="", tool_calls=calls)],
        "version_history": [],
    }


def test_two_commits_in_one_turn_are_refused() -> None:
    refusal = batched_tree_replacements(_turn("commit_edit", "commit_edit"))  # type: ignore[arg-type]
    assert refusal is not None
    assert "2 times" in refusal and "Call one per turn" in refusal


def test_a_commit_and_a_revert_in_one_turn_are_refused() -> None:
    assert batched_tree_replacements(_turn("revert_to_edit", "commit_edit")) is not None  # type: ignore[arg-type]


def test_one_commit_beside_other_tools_is_allowed() -> None:
    assert batched_tree_replacements(_turn("commit_edit", "memory", "get_harness")) is None  # type: ignore[arg-type]


def test_no_turn_is_allowed() -> None:
    assert batched_tree_replacements({"messages": [], "version_history": []}) is None  # type: ignore[arg-type]
