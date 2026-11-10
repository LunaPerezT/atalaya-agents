import json
import os
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.shared.memory import create_connected_server_and_client_session
from mcp.types import TextContent

from atalaya_mcp_placsp.codice import Deleted, Tender, iter_feed
from atalaya_mcp_placsp.server import DATA_ENV, DESCRIPTIONS, build_server
from atalaya_mcp_placsp.store import AWARDS_FILE, OPEN_FILE, apply_items, connect_rw, export

NOW = datetime(2026, 11, 2, 9, 0, tzinfo=UTC)


@pytest.fixture
def index_path(tmp_path: Path, feed_path: Path) -> Path:
    conn = connect_rw(tmp_path / "work.sqlite")
    with feed_path.open("rb") as fh:
        apply_items(conn, (i for i in iter_feed(fh) if isinstance(i, Tender | Deleted)))
    data = tmp_path / "datos"
    data.mkdir()
    export(conn, data / OPEN_FILE, kind="abiertas", since="2026-11-01")
    export(conn, data / AWARDS_FILE, kind="adjudicaciones", since="2023-11-01")
    conn.close()
    return data


async def _call(index_path: Path | None, tool: str, args: dict[str, Any]) -> tuple[bool, str]:
    server = build_server(index_path, clock=lambda: NOW)
    async with create_connected_server_and_client_session(server._mcp_server) as client:
        result = await client.call_tool(tool, args)
    block = result.content[0]
    assert isinstance(block, TextContent)
    return result.isError, block.text


async def test_tools_listed_read_only_and_closed_schema(index_path: Path) -> None:
    server = build_server(index_path)
    async with create_connected_server_and_client_session(server._mcp_server) as client:
        tools = (await client.list_tools()).tools
    assert {t.name for t in tools} == set(DESCRIPTIONS)
    for tool in tools:
        assert tool.description == DESCRIPTIONS[tool.name]
        assert tool.inputSchema["additionalProperties"] is False
        assert tool.annotations is not None and tool.annotations.readOnlyHint is True


async def test_search_open_tenders_over_mcp(index_path: Path) -> None:
    is_error, text = await _call(index_path, "search_open_tenders", {"cpv_codes": ["72000000"]})
    assert not is_error
    assert [t["id"] for t in json.loads(text)["licitaciones"]] == [1001]


@pytest.mark.parametrize(
    ("tool", "args"),
    [
        ("search_open_tenders", {"cpv_codes": ["72"], "sql": "DROP TABLE tenders"}),
        ("search_open_tenders", {"cpv_codes": '["72\' OR 1=1 --"]'}),
        ("search_open_tenders", {"cpv_codes": ["72"], "max_results": "999"}),
        ("get_tender", {"tender_id": "1 OR 1=1"}),
        ("search_awards", {"nif": "12345678Z"}),
        ("search_awards", {"company_name": "x" * 500}),
        ("cpv_lookup", {"text": "../../etc/passwd"}),
        ("unknown_tool", {}),
    ],
)
async def test_malicious_calls_are_rejected_without_echo(
    index_path: Path, tool: str, args: dict[str, Any]
) -> None:
    is_error, text = await _call(index_path, tool, args)
    assert is_error
    for needle in ("DROP TABLE", "OR 1=1", "12345678Z", "xxxxxxxxxx", "passwd"):
        assert needle not in text


async def test_get_tender_reads_both_indexes(index_path: Path) -> None:
    for tender_id in (1001, 1003):
        is_error, text = await _call(index_path, "get_tender", {"tender_id": tender_id})
        assert not is_error and json.loads(text)["id"] == tender_id
    is_error, text = await _call(index_path, "search_awards", {"nif": "B99000010"})
    assert not is_error and json.loads(text)["resumen"]["adjudicaciones"] == 1


async def test_missing_index_is_a_clean_error() -> None:
    is_error, text = await _call(None, "get_tender", {"tender_id": 1})
    assert is_error and "no está disponible" in text


async def test_stdio_transport(index_path: Path) -> None:
    params = StdioServerParameters(
        command=sys.executable,
        args=["-m", "atalaya_mcp_placsp"],
        env={**os.environ, DATA_ENV: str(index_path)},
    )
    async with stdio_client(params) as (read, write), ClientSession(read, write) as session:
        await session.initialize()
        result = await session.call_tool("cpv_lookup", {"text": "72000000"})
    block = result.content[0]
    assert isinstance(block, TextContent)
    assert json.loads(block.text)["codigos"][0]["cpv"] == "72000000"
