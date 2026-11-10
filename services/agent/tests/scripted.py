"""Scripted chat model for agent tests: replays AIMessages and records every tool catalog the
agent binds (that is exactly what the model would see)."""

from __future__ import annotations

import itertools
import json
from collections.abc import Callable, Iterator, Sequence
from typing import Any

from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage, AIMessageChunk, BaseMessage
from langchain_core.outputs import ChatGenerationChunk
from langchain_core.tools import BaseTool
from langchain_core.utils.function_calling import convert_to_openai_tool
from pydantic import Field

_ids = itertools.count(1)


def call(name: str, **args: Any) -> dict[str, Any]:
    return {"name": name, "args": args, "id": f"call_{next(_ids)}", "type": "tool_call"}


def ai(*calls: dict[str, Any], text: str = "") -> AIMessage:
    return AIMessage(content=text, tool_calls=list(calls), id=f"msg_{next(_ids)}")


class ScriptedModel(GenericFakeChatModel):
    bound: list[list[dict[str, Any]]] = Field(default_factory=list)

    def bind_tools(self, tools: Sequence[Any], **kwargs: Any) -> ScriptedModel:  # type: ignore[override]
        schemas = [
            convert_to_openai_tool(t) if isinstance(t, BaseTool) or callable(t) else t
            for t in tools
        ]
        self.bound.append(schemas)
        return self

    def _stream(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: Any = None,
        **kwargs: Any,
    ) -> Iterator[ChatGenerationChunk]:
        # The stock fake splits text only and yields nothing for tool-call-only messages,
        # which breaks stream_mode="messages". Emit the whole scripted message as one chunk.
        message = next(self.messages)
        chunk = AIMessageChunk(
            content=message.content,
            id=message.id,
            tool_call_chunks=[
                {"name": tc["name"], "args": json.dumps(tc["args"]), "id": tc["id"], "index": i}
                for i, tc in enumerate(getattr(message, "tool_calls", []) or [])
            ],
        )
        yield ChatGenerationChunk(message=chunk)

    def bound_names(self) -> list[set[str]]:
        return [{s["function"]["name"] for s in schemas} for schemas in self.bound]


def scripted(messages: Sequence[AIMessage] | Iterator[AIMessage]) -> ScriptedModel:
    return ScriptedModel(messages=iter(messages))


def forever(factory: Callable[[], AIMessage]) -> Iterator[AIMessage]:
    while True:
        yield factory()
