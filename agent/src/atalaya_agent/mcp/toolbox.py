"""MCP toolbox: one persistent stdio session per server for the life of the service.

`start()` launches each server from `config.SERVERS`, lists its tools and checks them against
`config.PINNED` before exposing anything (SEC-50). A server that fails to start or whose tools
changed is left out and its tools stay unavailable: skills that need it refuse to run instead
of running without it. The child processes get only the MCP SDK's default safe environment
plus the server's data folder: no tokens or database URLs (SEC-54).
"""

from __future__ import annotations

import logging
import sys
from collections.abc import Mapping
from contextlib import AsyncExitStack
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from langchain_core.tools import BaseTool
from langchain_mcp_adapters.client import MultiServerMCPClient
from langchain_mcp_adapters.sessions import StdioConnection
from langchain_mcp_adapters.tools import convert_mcp_tool_to_langchain_tool

from atalaya_agent.evaluation.cassette import CassetteInterceptor
from atalaya_agent.mcp.config import PINNED, SERVERS
from atalaya_agent.mcp.pinning import McpPinError, verify
from atalaya_agent.mcp.results import UntrustedResultInterceptor

log = logging.getLogger(__name__)


class McpUnavailableError(RuntimeError):
    """A skill needs an MCP tool that is not available in this process."""


@dataclass(frozen=True)
class McpRef:
    server: str
    tool: str


def connections(data_dirs: Mapping[str, Path | None]) -> dict[str, StdioConnection]:
    out: dict[str, StdioConnection] = {}
    for name, spec in SERVERS.items():
        env = {}
        if (folder := data_dirs.get(name)) is not None:
            env[spec.data_env] = str(folder)
        out[name] = StdioConnection(
            transport="stdio",
            command=sys.executable,
            args=["-I", "-m", spec.module],
            env=env,
        )
    return out


class McpToolbox:
    def __init__(
        self,
        data_dirs: Mapping[str, Path | None],
        pinned: Mapping[str, Mapping[str, str]] = PINNED,
    ) -> None:
        self._pinned = pinned
        self._client = MultiServerMCPClient(connections(data_dirs))  # type: ignore[arg-type]
        self._stack = AsyncExitStack()
        self._tools: dict[str, dict[str, BaseTool]] = {}
        self.errors: dict[str, str] = {}

    async def start(self, pinned: Mapping[str, Mapping[str, str]] = PINNED) -> None:
        # Onion order: the envelope wraps whatever the cassette (evaluations only) returns.
        interceptors: list[Any] = [UntrustedResultInterceptor(), CassetteInterceptor()]
        for name in SERVERS:
            try:
                session = await self._stack.enter_async_context(self._client.session(name))
                listed = (await session.list_tools()).tools
                verify(name, listed, pinned[name])
            except McpPinError as exc:
                self.errors[name] = str(exc)
                log.error("MCP server %s refused: %s", name, exc)
                continue
            except Exception as exc:
                self.errors[name] = f"{type(exc).__name__}"
                log.exception("MCP server %s failed to start", name)
                continue
            self._tools[name] = {
                tool.name: convert_mcp_tool_to_langchain_tool(
                    session, tool, server_name=name, tool_interceptors=interceptors
                )
                for tool in listed
            }

    async def aclose(self) -> None:
        await self._stack.aclose()

    # anyio requires the stdio sessions to be closed by the task that opened them: use the
    # toolbox as `async with McpToolbox(...) as box:` (the service does it in its lifespan).
    async def __aenter__(self) -> McpToolbox:
        await self.start(self._pinned)
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.aclose()

    @property
    def tool_servers(self) -> dict[str, str]:
        """tool name -> server name, for the `tool.called` event (kind "mcp")."""
        return {tool: server for server, tools in self._tools.items() for tool in tools}

    def available(self, ref: McpRef) -> bool:
        return ref.tool in self._tools.get(ref.server, {})

    def resolve(self, ref: McpRef) -> BaseTool:
        try:
            return self._tools[ref.server][ref.tool]
        except KeyError:
            raise McpUnavailableError(f"{ref.server}.{ref.tool}") from None

    def status(self) -> dict[str, Any]:
        return {
            "servers": {name: ("ok" if name in self._tools else "unavailable") for name in SERVERS}
        }


async def list_server_tools(data_dirs: Mapping[str, Path | None] | None = None) -> dict[str, Any]:
    """Lists the raw tool definitions of every server (used by pinning and tests)."""
    client = MultiServerMCPClient(connections(data_dirs or {}))  # type: ignore[arg-type]
    out: dict[str, Any] = {}
    for name in SERVERS:
        async with client.session(name) as session:
            out[name] = (await session.list_tools()).tools
    return out
