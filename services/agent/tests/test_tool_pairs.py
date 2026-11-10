"""A stopped run can leave a tool call without its result: the provider rejects that history."""

from __future__ import annotations

from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

from atalaya_agent.core.guards import INTERRUPTED_TOOL, repair_tool_pairs


def call(call_id: str) -> dict[str, object]:
    return {"name": "fetch_page", "args": {}, "id": call_id, "type": "tool_call"}


def result(call_id: str) -> ToolMessage:
    return ToolMessage(content="ok", name="fetch_page", tool_call_id=call_id)


def test_a_complete_history_is_left_as_it_is() -> None:
    messages = [HumanMessage("a"), AIMessage("", tool_calls=[call("1")]), result("1")]
    assert repair_tool_pairs(messages) == messages


def test_a_call_without_result_gets_an_error_result_right_after_it() -> None:
    messages = [AIMessage("", tool_calls=[call("1"), call("2")]), result("1"), HumanMessage("b")]
    fixed = repair_tool_pairs(messages)
    assert [type(m).__name__ for m in fixed] == [
        "AIMessage",
        "ToolMessage",
        "ToolMessage",
        "HumanMessage",
    ]
    missing = fixed[2]
    assert isinstance(missing, ToolMessage)
    assert missing.tool_call_id == "2" and missing.status == "error"
    assert missing.content == INTERRUPTED_TOOL


def test_a_result_separated_from_its_call_moves_next_to_it() -> None:
    notice = HumanMessage("aviso")
    messages = [AIMessage("", tool_calls=[call("1")]), notice, result("1")]
    fixed = repair_tool_pairs(messages)
    assert [type(m).__name__ for m in fixed] == ["AIMessage", "ToolMessage", "HumanMessage"]


def test_a_result_without_its_call_is_dropped() -> None:
    messages = [HumanMessage("a"), result("gone")]
    assert repair_tool_pairs(messages) == [messages[0]]
