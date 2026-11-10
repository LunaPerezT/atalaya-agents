"""Pinning of MCP tool definitions against "rug pull" (SEC-50).

Run `uv run python -m atalaya_agent.mcp.pinning` to print the fingerprints of the installed
servers when a description change is intended; paste them into config.PINNED in the same PR.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
from collections.abc import Iterable, Mapping
from typing import Any


class McpPinError(RuntimeError):
    """An MCP server exposes tools that do not match the pinned definitions."""


def fingerprint(tool: Any) -> str:
    """SHA-256 over the parts of a tool the model sees or that change its behavior."""
    annotations = tool.annotations.model_dump(exclude_none=True) if tool.annotations else None
    payload = {
        "name": tool.name,
        "description": tool.description,
        "inputSchema": tool.inputSchema,
        "annotations": annotations,
    }
    canonical = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def verify(server: str, tools: Iterable[Any], pinned: Mapping[str, str]) -> None:
    by_name = {t.name: t for t in tools}
    if set(by_name) != set(pinned):
        raise McpPinError(
            f"MCP server {server!r} exposes {sorted(by_name)}, expected {sorted(pinned)}"
        )
    changed = sorted(n for n, t in by_name.items() if fingerprint(t) != pinned[n])
    if changed:
        raise McpPinError(f"MCP server {server!r}: tool definitions changed: {changed}")


async def _current() -> dict[str, dict[str, str]]:
    from atalaya_agent.mcp.toolbox import list_server_tools

    return {
        name: {t.name: fingerprint(t) for t in tools}
        for name, tools in (await list_server_tools()).items()
    }


if __name__ == "__main__":
    print(json.dumps(asyncio.run(_current()), indent=4))  # noqa: T201
