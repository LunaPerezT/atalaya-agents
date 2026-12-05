"""Links each `task` call of the coordinator to the subgraph namespace of the subagent it runs.

LangGraph streams subagent chunks under the namespace of the coordinator's tools task
("tools:<task id>"), which says nothing about which `task` call started it. Right before the
subagent runs, this middleware writes a custom stream event with the call id and that
namespace, so the event normalizer can attribute every chunk (agent.spawned, agent.path).
It sits after LimitsMiddleware: a refused `task` call never spawns anything.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

from langchain.agents.middleware import AgentMiddleware
from langchain.agents.middleware.types import ToolCallRequest
from langchain_core.messages import ToolMessage
from langgraph.types import Command

TASK_STARTED = "atalaya.task_started"


def _checkpoint_ns(request: ToolCallRequest) -> str:
    config = getattr(request.runtime, "config", None) or {}
    metadata = config.get("metadata") or {}
    configurable = config.get("configurable") or {}
    ns = metadata.get("langgraph_checkpoint_ns") or configurable.get("checkpoint_ns") or ""
    return str(ns)


class TaskTrackingMiddleware(AgentMiddleware[Any, Any, Any]):
    name = "AtalayaTaskTrackingMiddleware"

    def _announce(self, request: ToolCallRequest) -> None:
        call = request.tool_call
        if call["name"] != "task":
            return
        writer = getattr(request.runtime, "stream_writer", None)
        if writer is None:
            return
        args = call.get("args") or {}
        writer(
            {
                "event": TASK_STARTED,
                "tool_call_id": call["id"],
                "subagent_type": str(args.get("subagent_type", "")),
                "namespace": _checkpoint_ns(request),
            }
        )

    def wrap_tool_call(
        self,
        request: ToolCallRequest,
        handler: Callable[[ToolCallRequest], ToolMessage | Command[Any]],
    ) -> ToolMessage | Command[Any]:
        self._announce(request)
        return handler(request)

    async def awrap_tool_call(
        self,
        request: ToolCallRequest,
        handler: Callable[[ToolCallRequest], Awaitable[ToolMessage | Command[Any]]],
    ) -> ToolMessage | Command[Any]:
        self._announce(request)
        return await handler(request)
