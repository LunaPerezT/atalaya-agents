import json
import os
import sys
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.shared.memory import create_connected_server_and_client_session
from mcp.types import TextContent

from atalaya_mcp_sanciones.server import DATA_ENV, DESCRIPTIONS, build_server


async def test_listing_and_errors(data_dir: Path) -> None:
    server = build_server(data_dir)
    async with create_connected_server_and_client_session(server._mcp_server) as client:
        (tool,) = (await client.list_tools()).tools
        assert tool.description == DESCRIPTIONS["screen_sanctions"]
        assert tool.inputSchema["additionalProperties"] is False
        bad = await client.call_tool("screen_sanctions", {"name": "Quejigo", "sql": "DROP"})
        ok = await client.call_tool("screen_sanctions", {"name": "Quejigo Trading"})
    assert bad.isError
    block = ok.content[0]
    assert isinstance(block, TextContent)
    assert len(json.loads(block.text)["coincidencias"]) == 2


async def test_missing_index(tmp_path: Path) -> None:
    server = build_server(tmp_path)
    async with create_connected_server_and_client_session(server._mcp_server) as client:
        result = await client.call_tool("screen_sanctions", {"name": "Quejigo"})
    assert result.isError
    block = result.content[0]
    assert isinstance(block, TextContent) and "no está disponible" in block.text


async def test_stdio(data_dir: Path) -> None:
    params = StdioServerParameters(
        command=sys.executable,
        args=["-m", "atalaya_mcp_sanciones"],
        env={**os.environ, DATA_ENV: str(data_dir)},
    )
    async with stdio_client(params) as (read, write), ClientSession(read, write) as session:
        await session.initialize()
        result = await session.call_tool("screen_sanctions", {"name": "Alcornoque Maritime"})
    block = result.content[0]
    assert isinstance(block, TextContent)
    assert json.loads(block.text)["coincidencias"][0]["referencia"] == "KPe.999"
