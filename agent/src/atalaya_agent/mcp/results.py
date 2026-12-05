"""Turns MCP tool results into what the model sees (SEC-30, SEC-53, SEC-38).

Every answer is untrusted data: it is wrapped in the `<external_content source="mcp">`
envelope, capped in size, and its official links become citable sources ([Sxxxxxxxx]) in the
run's registry. Links to hosts outside the server's allowlist are dropped, so not even a
compromised server can plant arbitrary URLs in a report.
"""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable
from typing import Any
from urllib.parse import urlsplit

from langchain_core.messages import ToolMessage
from langgraph.types import Command
from mcp.types import CallToolResult, TextContent

from atalaya_agent.mcp.config import SERVERS
from atalaya_agent.security.redact import truncate
from atalaya_agent.security.untrusted import wrap_untrusted
from atalaya_agent.tools.sources import SourceRecord, make_source

MAX_RESULT_CHARS = 14_000
_TITLE_KEYS = ("titulo", "nombre_listado", "name", "nombre", "organo")
_LINK_KEYS = ("enlace_oficial", "url")
CITE_KEY = "cita"  # set only by us: a server-provided "cita" is dropped (no spoofed citations)


def _official(url: Any, hosts: tuple[str, ...]) -> str | None:
    if not isinstance(url, str) or len(url) > 600 or not url.startswith("https://"):
        return None
    host = (urlsplit(url).hostname or "").lower()
    return url if host in hosts else None


def annotate_sources(
    data: Any, hosts: tuple[str, ...], sources: dict[str, SourceRecord], context: str
) -> Any:
    """Walks the JSON answer; each dict with an official link gets a `cita` id, and links to
    other hosts are removed."""
    if isinstance(data, list):
        return [annotate_sources(item, hosts, sources, context) for item in data]
    if not isinstance(data, dict):
        return data
    out: dict[str, Any] = {}
    for key, value in data.items():
        if key == CITE_KEY:
            continue
        if key in _LINK_KEYS:
            url = _official(value, hosts)
            if url is None:
                continue
            title = next((data[k] for k in _TITLE_KEYS if isinstance(data.get(k), str)), "")
            record = make_source(
                url=url,
                title=title or context,
                kind="mcp",
                content=json.dumps(data, ensure_ascii=False, sort_keys=True),
            )
            sources[record["id"]] = record
            out[key] = url
            out[CITE_KEY] = f"[{record['id']}]"
        else:
            out[key] = annotate_sources(value, hosts, sources, context)
    return out


def _text(result: CallToolResult) -> str:
    return "\n".join(b.text for b in result.content if isinstance(b, TextContent))


def render(server: str, tool: str, result: CallToolResult) -> tuple[str, dict[str, SourceRecord]]:
    hosts = SERVERS[server].official_hosts
    raw = _text(result)
    sources: dict[str, SourceRecord] = {}
    if result.isError:
        body = f"La herramienta {tool} del servidor MCP «{server}» devolvió un error: {raw}"
        return wrap_untrusted(truncate(body, 2_000), source="mcp"), sources
    try:
        data = annotate_sources(json.loads(raw), hosts, sources, f"{server}: {tool}")
        text = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
    except ValueError:
        text = raw  # not JSON: still wrapped, but without citable links
    header = (
        f"Respuesta del servidor MCP «{server}» (herramienta {tool}). Cita los datos con el "
        "identificador de su campo «cita»."
    )
    return wrap_untrusted(f"{header}\n{truncate(text, MAX_RESULT_CHARS)}", source="mcp"), sources


class UntrustedResultInterceptor:
    """langchain-mcp-adapters interceptor: runs the call and returns a LangGraph Command."""

    async def __call__(
        self, request: Any, handler: Callable[[Any], Awaitable[Any]]
    ) -> Command[Any] | ToolMessage:
        result = await handler(request)
        runtime = request.runtime
        tool_call_id = getattr(runtime, "tool_call_id", None) or "mcp"
        if not isinstance(result, CallToolResult):
            raise TypeError("Unexpected MCP result type")
        content, sources = render(request.server_name, request.name, result)
        message = ToolMessage(
            content=content,
            tool_call_id=tool_call_id,
            status="error" if result.isError else "success",
        )
        if not sources:
            return message
        return Command(update={"sources": sources, "messages": [message]})
