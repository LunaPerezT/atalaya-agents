"""Guard middleware (SEC-36): a subagent that read hostile content may try to pass
instructions to the coordinator, so every `task` result reaches the coordinator wrapped as
untrusted data."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence
from typing import Any

from langchain.agents.middleware import AgentMiddleware
from langchain.agents.middleware.types import ModelRequest, ModelResponse, ToolCallRequest
from langchain_core.messages import AIMessage, AnyMessage, ToolMessage
from langgraph.types import Command

from atalaya_agent.security.untrusted import wrap_untrusted

INTERRUPTED_TOOL = "La ejecución se detuvo antes de recibir este resultado. Repite la llamada."


def repair_tool_pairs(messages: Sequence[AnyMessage]) -> list[AnyMessage]:
    """Each tool call followed by its result, as providers require. A subagent resumed after a
    stop can hold a call that never finished, and that request would be rejected with a 400."""
    results = {m.tool_call_id: m for m in messages if isinstance(m, ToolMessage)}
    repaired: list[AnyMessage] = []
    for message in messages:
        if isinstance(message, ToolMessage):
            continue  # placed right after its call below
        repaired.append(message)
        if isinstance(message, AIMessage):
            repaired += [
                results.get(call["id"] or "")
                or ToolMessage(
                    content=INTERRUPTED_TOOL,
                    name=call["name"],
                    tool_call_id=call["id"] or "",
                    status="error",
                )
                for call in message.tool_calls
            ]
    return repaired


class ToolPairsMiddleware(AgentMiddleware[Any, Any, Any]):
    name = "AtalayaToolPairs"

    def wrap_model_call(
        self, request: ModelRequest, handler: Callable[[ModelRequest], ModelResponse]
    ) -> ModelResponse:
        return handler(request.override(messages=repair_tool_pairs(request.messages)))

    async def awrap_model_call(
        self, request: ModelRequest, handler: Callable[[ModelRequest], Awaitable[ModelResponse]]
    ) -> ModelResponse:
        return await handler(request.override(messages=repair_tool_pairs(request.messages)))


def _wrap_message(message: Any) -> Any:
    if isinstance(message, ToolMessage) and isinstance(message.content, str):
        return message.model_copy(
            update={"content": wrap_untrusted(message.content, source="subagent")}
        )
    return message


def _wrap_result(result: ToolMessage | Command[Any]) -> ToolMessage | Command[Any]:
    if isinstance(result, ToolMessage):
        wrapped: ToolMessage = _wrap_message(result)
        return wrapped
    update = result.update
    if isinstance(update, dict) and isinstance(update.get("messages"), list):
        new_update = {**update, "messages": [_wrap_message(m) for m in update["messages"]]}
        return Command(
            graph=result.graph, update=new_update, resume=result.resume, goto=result.goto
        )
    return result


class UntrustedSubagentOutputMiddleware(AgentMiddleware[Any, Any, Any]):
    name = "AtalayaUntrustedSubagentOutput"

    def wrap_tool_call(
        self,
        request: ToolCallRequest,
        handler: Callable[[ToolCallRequest], ToolMessage | Command[Any]],
    ) -> ToolMessage | Command[Any]:
        result = handler(request)
        return _wrap_result(result) if request.tool_call["name"] == "task" else result

    async def awrap_tool_call(
        self,
        request: ToolCallRequest,
        handler: Callable[[ToolCallRequest], Awaitable[ToolMessage | Command[Any]]],
    ) -> ToolMessage | Command[Any]:
        result = await handler(request)
        return _wrap_result(result) if request.tool_call["name"] == "task" else result
