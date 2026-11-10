"""search_official_records: domain allowlist enforced in code (SEC-31), untrusted results."""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest
from pydantic import ValidationError

from atalaya_agent.tools.official import OFFICIAL, allowed, search_official_records
from atalaya_agent.tools.provider import FirecrawlProvider, SearchHit
from tests.conftest import FakeProvider, make_context, make_runtime
from tests.test_tools import invoke, tavily, tool_text


def _hits(*urls: str) -> list[SearchHit]:
    return [
        SearchHit(url=u, title=f"T {i}", snippet="Resolución ficticia") for i, u in enumerate(urls)
    ]


async def test_only_official_domains_reach_the_model() -> None:
    provider = FakeProvider(
        hits=_hits(
            "https://www.cnmc.es/expedientes/s-999-26",
            "https://cnmc.es.evil.example/fake",
            "https://evil.example/?q=cnmc.es",
            "http://www.cnmc.es/insecure",
            "https://www.boe.es/diario/x",
        )
    )
    result = await invoke(
        search_official_records,
        make_runtime(make_context(provider)),
        company="Brezo Analítica, S.L.",
        kind="competencia",
    )
    text = tool_text(result)
    assert "www.cnmc.es/expedientes" in text
    for bad in ("evil.example", "http://www.cnmc.es", "boe.es"):
        assert bad not in text
    call = provider.search_calls[0]
    assert call["include_domains"] == ("cnmc.es",)
    assert call["query"].startswith('"Brezo Analítica, S.L."')
    sources = result.update["sources"]  # type: ignore[union-attr]
    assert len(sources) == 1


async def test_no_results_says_absence_is_not_proof() -> None:
    result = await invoke(
        search_official_records,
        make_runtime(make_context(FakeProvider(hits=_hits("https://evil.example/")))),
        company="Brezo",
        kind="concursal",
    )
    assert "no prueba" in tool_text(result)


@pytest.mark.parametrize(
    "args",
    [
        {"company": "Brezo", "kind": "twitter"},
        {"company": "x", "kind": "boe"},
        {"company": "Brezo", "kind": "boe", "recency_days": 1},
    ],
)
async def test_schema_rejects_bad_arguments(args: dict[str, Any]) -> None:
    provider = FakeProvider(hits=_hits("https://www.boe.es/x"))
    with pytest.raises(ValidationError):
        await invoke(search_official_records, make_runtime(make_context(provider)), **args)
    assert not provider.search_calls


async def test_model_cannot_widen_the_allowlist() -> None:
    provider = FakeProvider(hits=_hits("https://www.boe.es/x", "https://evil.example/"))
    result = await invoke(
        search_official_records,
        make_runtime(make_context(provider)),
        company="Brezo",
        kind="boe",
        domains=["evil.example"],
    )
    assert provider.search_calls[0]["include_domains"] == ("boe.es",)
    assert "evil.example" not in tool_text(result)


async def test_quotes_in_company_are_refused() -> None:
    provider = FakeProvider()
    result = await invoke(
        search_official_records,
        make_runtime(make_context(provider)),
        company='Brezo" OR site:evil.example "',
        kind="boe",
    )
    assert "no válido" in tool_text(result) and not provider.search_calls


def test_allowed() -> None:
    assert allowed("https://sede.aepd.es/x", ("aepd.es",))
    assert not allowed("https://aepd.es.attacker.net/x", ("aepd.es",))
    assert not allowed("https://notaepd.es/x", ("aepd.es",))
    assert set(OFFICIAL) == {
        "competencia",
        "mercado_valores",
        "proteccion_datos",
        "concursal",
        "boe",
    }


async def test_tavily_sends_include_domains() -> None:
    seen: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["body"] = json.loads(request.content)
        return httpx.Response(200, json={"results": []})

    await tavily(handler).search(
        query="q", max_results=3, topic="general", start_date=None, include_domains=("boe.es",)
    )
    assert seen["body"]["include_domains"] == ["boe.es"]


async def test_firecrawl_restricts_with_site_operators() -> None:
    from atalaya_agent.credentials.vault import CredentialVault

    seen: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["body"] = json.loads(request.content)
        return httpx.Response(200, json={"success": True, "data": {"web": []}})

    vault = CredentialVault(run_id="r")
    vault.put("search_fallback", "fc-test-not-a-real-key-000")
    fc = FirecrawlProvider(vault, client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    await fc.search(
        query="q", max_results=3, topic="general", start_date=None,
        include_domains=("publicidadconcursal.es", "boe.es"),
    )  # fmt: skip
    assert seen["body"]["query"] == "q (site:publicidadconcursal.es OR site:boe.es)"
