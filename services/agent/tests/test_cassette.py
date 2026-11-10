"""Tool cassettes (phase 08): record once, replay offline, never leak keys into the file."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from langgraph.types import Command
from mcp.types import CallToolResult, TextContent

from atalaya_agent.evaluation.cassette import (
    MISS_MESSAGE,
    CassetteInterceptor,
    CassetteSearchProvider,
    ToolCassette,
    replay_resolve,
    similarity,
)
from atalaya_agent.mcp.toolbox import McpRef, McpToolbox
from atalaya_agent.security.urls import validate_public_url
from atalaya_agent.tools.provider import SearchHit, SearchProviderError
from tests.conftest import FakeProvider
from tests.mcp_fixtures import build_data_dirs

HIT = SearchHit(url="https://acme.example/quienes", title="Acme", snippet="Acme fabrica widgets")


def _search_args(query: str = "Acme facturación 2025") -> dict[str, Any]:
    return {"query": query, "max_results": 5, "topic": "general", "start_date": None}


async def test_record_then_replay_offline(tmp_path: Path) -> None:
    path = tmp_path / "c.json"
    inner = FakeProvider(hits=[HIT], page_text="# Acme\nIngresos de 10 M EUR en 2025.")
    recorder = ToolCassette(path, "record", meta={"example": "ed-01"})
    live = CassetteSearchProvider(recorder, inner)
    assert await live.search(**_search_args()) == [HIT]
    page = await live.extract("https://acme.example/quienes", "ingresos")
    recorder.save()
    assert recorder.summary()["recorded"] == 2

    replay = ToolCassette(path, "replay")
    offline = CassetteSearchProvider(replay, None)
    assert await offline.search(**_search_args("  ACME   facturación 2025 ")) == [HIT]
    assert await offline.extract("https://acme.example/quienes", "ingresos") == page
    assert replay.stats["hit"] == 2
    assert replay.source_texts["https://acme.example/quienes"].startswith("# Acme")
    assert replay.meta["example"] == "ed-01"


async def test_replay_closest_match_and_miss(tmp_path: Path) -> None:
    path = tmp_path / "c.json"
    recorder = ToolCassette(path, "record")
    live = CassetteSearchProvider(recorder, FakeProvider(hits=[HIT]))
    await live.search(**_search_args("Acme facturación 2025 cuentas anuales"))
    await live.extract("https://acme.example/quienes", "sede")
    recorder.save()

    offline = CassetteSearchProvider(ToolCassette(path, "replay"))
    # Similar query: closest recorded search. Same page, another query: the recorded page.
    assert await offline.search(**_search_args("Acme cuentas anuales 2025")) == [HIT]
    assert (await offline.extract("https://acme.example/quienes", "empleados")).text
    with pytest.raises(SearchProviderError, match="sin respuesta grabada"):
        await offline.search(**_search_args("Globex noticias"))
    with pytest.raises(SearchProviderError, match="sin respuesta grabada"):
        await offline.extract("https://otra.example/", None)
    assert offline.cassette.stats == {"fuzzy": 2, "miss": 2}
    assert offline.cassette.extract_urls[-1] == "https://otra.example/"


async def test_provider_errors_are_recorded_and_replayed(tmp_path: Path) -> None:
    class Failing(FakeProvider):
        async def search(self, **kwargs: Any) -> list[SearchHit]:
            raise SearchProviderError("límite de peticiones del proveedor alcanzado (HTTP 429)")

    path = tmp_path / "c.json"
    recorder = ToolCassette(path, "record")
    with pytest.raises(SearchProviderError):
        await CassetteSearchProvider(recorder, Failing()).search(**_search_args())
    recorder.save()
    with pytest.raises(SearchProviderError, match="HTTP 429"):
        await CassetteSearchProvider(ToolCassette(path, "replay")).search(**_search_args())


async def test_complete_mode_adds_only_misses(tmp_path: Path) -> None:
    path = tmp_path / "c.json"
    first = ToolCassette(path, "record")
    await CassetteSearchProvider(first, FakeProvider(hits=[HIT])).search(**_search_args())
    first.save()
    inner = FakeProvider(hits=[HIT])
    complete = ToolCassette(path, "complete")
    provider = CassetteSearchProvider(complete, inner)
    await provider.search(**_search_args())
    await provider.extract("https://acme.example/nuevo", None)
    complete.save()
    assert len(inner.search_calls) == 0 and inner.extract_calls == ["https://acme.example/nuevo"]
    assert len(json.loads(path.read_text("utf-8"))["entries"]) == 2


async def test_cassette_file_never_holds_keys(tmp_path: Path) -> None:
    path = tmp_path / "c.json"
    leaky = SearchHit(
        url="https://acme.example/", title="t", snippet="clave tvly-dev-0123456789abcdefXYZ"
    )
    recorder = ToolCassette(path, "record")
    await CassetteSearchProvider(recorder, FakeProvider(hits=[leaky])).search(**_search_args())
    recorder.save()
    text = path.read_text("utf-8")
    assert "tvly-dev-0123456789" not in text and "[REDACTED]" in text


def test_similarity() -> None:
    assert similarity("Acme cuentas 2025", "acme CUENTAS 2025") == 1.0
    assert similarity("Acme", "Globex") == 0.0
    assert similarity("", "x") == 0.0


async def test_replay_resolver_keeps_static_url_checks() -> None:
    assert await validate_public_url("https://acme.example/x", resolve=replay_resolve)
    with pytest.raises(ValueError, match="Only https"):
        await validate_public_url("http://acme.example/x", resolve=replay_resolve)
    with pytest.raises(ValueError, match="non-public"):
        await validate_public_url("https://169.254.169.254/latest", resolve=replay_resolve)


async def test_mcp_interceptor_records_and_replays(tmp_path: Path) -> None:
    path = tmp_path / "c.json"
    recorder = ToolCassette(path, "record")
    (tmp_path / "data").mkdir()
    async with McpToolbox(build_data_dirs(tmp_path / "data")) as toolbox:
        tool = toolbox.resolve(McpRef("placsp", "get_tender"))
        runtime = SimpleNamespace(tool_call_id="call-1", context=SimpleNamespace(cassette=recorder))
        live, _ = await tool.coroutine(runtime=runtime, tender_id=1001)  # type: ignore[misc]
    recorder.save()
    assert isinstance(live, Command)

    replay = ToolCassette(path, "replay")

    async def no_session(_request: Any) -> Any:
        raise AssertionError("replay must not reach the MCP server")

    request = SimpleNamespace(
        server_name="placsp",
        name="get_tender",
        args={"tender_id": 1001},
        runtime=SimpleNamespace(context=SimpleNamespace(cassette=replay)),
    )
    result = await CassetteInterceptor()(request, no_session)
    assert isinstance(result, CallToolResult) and not result.isError
    assert "mcp:placsp.get_tender" in replay.source_texts

    request.args = {"tender_id": 9999}
    missing = await CassetteInterceptor()(request, no_session)
    assert missing.isError
    assert isinstance(missing.content[0], TextContent) and missing.content[0].text == MISS_MESSAGE


async def test_mcp_interceptor_is_a_pass_through_without_cassette() -> None:
    expected = CallToolResult(content=[TextContent(type="text", text="{}")])

    async def handler(_request: Any) -> CallToolResult:
        return expected

    request = SimpleNamespace(runtime=SimpleNamespace(tool_call_id="x"))
    assert await CassetteInterceptor()(request, handler) is expected


def test_every_passage_read_from_a_source_is_kept(tmp_path: Path) -> None:
    cassette = ToolCassette(tmp_path / "c.json", "record")
    url = "https://acme.example/memoria.pdf"
    for text in ("Ingresos de 40 M EUR.", "Plantilla de 200 personas.", "Ingresos de 40 M EUR."):
        cassette._remember({"op": "extract", "request": {"url": url}, "response": {"text": text}})
    kept = cassette.source_texts[url]
    assert "40 M EUR" in kept and "200 personas" in kept
    assert kept.count("40 M EUR") == 1
