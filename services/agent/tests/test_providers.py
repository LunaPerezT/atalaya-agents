"""Firecrawl client and the Tavily -> Firecrawl fallback (docs/02 §3.4, SEC-05)."""

from __future__ import annotations

import json
from datetime import date
from typing import Any

import httpx
import pytest

from atalaya_agent.core.settings import Settings
from atalaya_agent.credentials.vault import CredentialVault
from atalaya_agent.tools.provider import (
    MIN_USEFUL_PAGE_CHARS,
    FallbackProvider,
    FirecrawlProvider,
    PageContent,
    QuotaGuard,
    SearchHit,
    SearchProviderError,
    SearchQuotaError,
    SearchUnavailableError,
    TavilyProvider,
    build_search_provider,
)
from tests.conftest import FakeProvider

# Assembled at runtime so secret scanners never see a key-shaped literal (SEC-02).
FAKE_FIRECRAWL_KEY = "fc-" + "f" * 32


def firecrawl(handler: Any) -> FirecrawlProvider:
    vault = CredentialVault(run_id="r")
    vault.put("search_fallback", FAKE_FIRECRAWL_KEY)
    return FirecrawlProvider(
        vault,
        client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        today=lambda: date(2026, 10, 31),
    )


# --------------------------------------------------------------------------- Firecrawl


async def test_firecrawl_search_request_and_parsing() -> None:
    seen: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["auth"] = request.headers["authorization"]
        seen["body"] = json.loads(request.content)
        return httpx.Response(
            200,
            json={
                "success": True,
                "data": {
                    "news": [
                        {
                            "url": "https://n.example/a",
                            "title": "A",
                            "snippet": "s",
                            "date": "2026-10-01",
                        },
                        {"title": "sin url"},
                    ]
                },
            },
        )

    hits = await firecrawl(handler).search(
        query="acme", max_results=4, topic="news", start_date="2025-10-31"
    )
    assert seen["url"] == "https://api.firecrawl.dev/v2/search"
    assert seen["auth"] == f"Bearer {FAKE_FIRECRAWL_KEY}"
    assert seen["body"]["sources"] == ["news"]
    assert seen["body"]["limit"] == 4
    assert seen["body"]["tbs"] == "cdr:1,cd_min:10/31/2025,cd_max:10/31/2026"
    assert "scrapeOptions" not in seen["body"]  # snippets only: cheaper
    assert hits == [
        SearchHit(url="https://n.example/a", title="A", snippet="s", published_date="2026-10-01")
    ]


async def test_firecrawl_scrape_request_and_parsing() -> None:
    seen: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["body"] = json.loads(request.content)
        return httpx.Response(
            200,
            json={"success": True, "data": {"markdown": "# Acme", "metadata": {"statusCode": 200}}},
        )

    page = await firecrawl(handler).extract("https://acme.example/")
    assert seen["url"] == "https://api.firecrawl.dev/v2/scrape"
    assert seen["body"]["formats"] == ["markdown"]
    assert seen["body"]["onlyMainContent"] is True
    assert page == PageContent(url="https://acme.example/", text="# Acme")


@pytest.mark.parametrize("status", [401, 402, 429, 500])
async def test_firecrawl_errors_are_generic(status: int) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status, json={"error": f"bad key {FAKE_FIRECRAWL_KEY}"})

    with pytest.raises(SearchProviderError) as exc:
        await firecrawl(handler).extract("https://acme.example/")
    assert f"HTTP {status}" in str(exc.value)
    assert FAKE_FIRECRAWL_KEY not in str(exc.value)


async def test_firecrawl_unsuccessful_scrape() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"success": False, "error": "blocked"})

    with pytest.raises(SearchProviderError, match="extraer"):
        await firecrawl(handler).extract("https://acme.example/")


# --------------------------------------------------------------------------- fallback


class Failing(FakeProvider):
    async def search(self, **kwargs: Any) -> list[SearchHit]:  # type: ignore[override]
        self.search_calls.append(kwargs)
        raise SearchProviderError("límite del plan de búsqueda alcanzado (HTTP 432)")

    async def extract(self, url: str, query: str | None = None) -> PageContent:
        self.extract_calls.append(url)
        raise SearchProviderError("no se pudo extraer el contenido de la página")


async def test_primary_success_does_not_touch_fallback() -> None:
    primary = FakeProvider(hits=[SearchHit(url="https://a.example/", title="A", snippet="s")])
    primary.page_text = "x" * (MIN_USEFUL_PAGE_CHARS + 1)
    backup = FakeProvider()
    provider = FallbackProvider(primary, backup)
    assert (
        len(await provider.search(query="q", max_results=3, topic="general", start_date=None)) == 1
    )
    await provider.extract("https://a.example/")
    assert backup.search_calls == [] and backup.extract_calls == []


async def test_falls_back_when_primary_fails() -> None:
    backup = FakeProvider(hits=[SearchHit(url="https://b.example/", title="B", snippet="s")])
    provider = FallbackProvider(Failing(), backup)
    hits = await provider.search(query="q", max_results=3, topic="general", start_date=None)
    assert [h.url for h in hits] == ["https://b.example/"]
    page = await provider.extract("https://b.example/")
    assert page.text == backup.page_text
    assert provider.fallbacks == {"search": 1, "extract": 1}


async def test_falls_back_when_primary_returns_an_almost_empty_page() -> None:
    primary = FakeProvider(page_text="Enable JavaScript")
    backup = FakeProvider(page_text="# Acme\n" + "contenido real " * 50)
    page = await FallbackProvider(primary, backup).extract("https://spa.example/")
    assert page.text.startswith("# Acme")


async def test_keeps_primary_short_page_if_fallback_fails() -> None:
    primary = FakeProvider(page_text="Página breve pero válida")
    page = await FallbackProvider(primary, Failing()).extract("https://a.example/")
    assert page.text == "Página breve pero válida"


async def test_both_failing_raises() -> None:
    with pytest.raises(SearchProviderError):
        await FallbackProvider(Failing(), Failing()).extract("https://a.example/")


def test_build_search_provider_uses_fallback_only_with_its_key() -> None:
    vault = CredentialVault(run_id="r")
    vault.put("search", "tvly-" + "a" * 24)
    assert not isinstance(build_search_provider(Settings(), vault), FallbackProvider)
    vault.put("search_fallback", FAKE_FIRECRAWL_KEY)
    assert isinstance(build_search_provider(Settings(), vault), FallbackProvider)


# --------------------------------------------------------------------------- quota


def tavily(status: int) -> TavilyProvider:
    vault = CredentialVault(run_id="r")
    vault.put("search", "tvly-" + "t" * 32)
    transport = httpx.MockTransport(lambda _: httpx.Response(status, json={}))
    return TavilyProvider(vault, client=httpx.AsyncClient(transport=transport))


SEARCH: dict[str, Any] = {"query": "q", "max_results": 3, "topic": "general", "start_date": None}


class OutOfQuota(FakeProvider):
    """Serves its first `serves` calls, then answers like a plan that ran out."""

    serves = 0

    def _spend(self) -> None:
        if self.serves <= 0:
            raise SearchQuotaError("límite del plan de búsqueda alcanzado (HTTP 432)")
        self.serves -= 1

    async def search(self, **kwargs: Any) -> list[SearchHit]:  # type: ignore[override]
        self._spend()
        return [SearchHit(url="https://a.example/", title="A", snippet="s")]

    async def extract(self, url: str, query: str | None = None) -> PageContent:
        self._spend()
        return PageContent(url=url, text="texto")


@pytest.mark.parametrize("status", [402, 432, 433])
async def test_a_spent_plan_is_a_quota_error(status: int) -> None:
    with pytest.raises(SearchQuotaError, match=f"HTTP {status}"):
        await tavily(status).search(**SEARCH)


@pytest.mark.parametrize("status", [401, 429, 500])
async def test_other_failures_are_not_quota_errors(status: int) -> None:
    with pytest.raises(SearchProviderError) as exc:
        await tavily(status).search(**SEARCH)
    assert not isinstance(exc.value, SearchQuotaError)


async def test_guard_stops_a_run_that_never_got_a_result() -> None:
    guard = QuotaGuard(OutOfQuota())
    with pytest.raises(SearchUnavailableError):
        await guard.search(**SEARCH)
    assert guard.exhausted
    with pytest.raises(SearchUnavailableError):
        await guard.extract("https://a.example/")


async def test_guard_lets_a_run_with_results_go_on() -> None:
    inner = OutOfQuota()
    inner.serves = 1
    guard = QuotaGuard(inner)
    assert await guard.search(**SEARCH)
    with pytest.raises(SearchQuotaError):
        await guard.search(**SEARCH)
    assert guard.exhausted


async def test_guard_ignores_other_failures_and_empty_results() -> None:
    guard = QuotaGuard(Failing())
    with pytest.raises(SearchProviderError) as exc:
        await guard.search(**SEARCH)
    assert not isinstance(exc.value, SearchUnavailableError) and not guard.exhausted


async def test_an_empty_answer_does_not_count_as_a_result() -> None:
    class EmptyThenSpent(OutOfQuota):
        answered = False

        async def search(self, **kwargs: Any) -> list[SearchHit]:  # type: ignore[override]
            if not self.answered:
                self.answered = True
                return []
            return await super().search(**kwargs)

    guard = QuotaGuard(EmptyThenSpent())
    assert await guard.search(**SEARCH) == []
    with pytest.raises(SearchUnavailableError):
        await guard.search(**SEARCH)


async def test_guard_does_not_stop_while_the_fallback_serves() -> None:
    backup = FakeProvider(hits=[SearchHit(url="https://a.example/", title="A", snippet="s")])
    guard = QuotaGuard(FallbackProvider(OutOfQuota(), backup))
    assert await guard.search(**SEARCH)
    assert not guard.exhausted


async def test_guard_stops_when_the_fallback_is_spent_too() -> None:
    guard = QuotaGuard(FallbackProvider(OutOfQuota(), OutOfQuota()))
    with pytest.raises(SearchUnavailableError):
        await guard.search(**SEARCH)


async def test_guard_closes_its_provider() -> None:
    closed: list[bool] = []

    class Closable(FakeProvider):
        async def aclose(self) -> None:
            closed.append(True)

    await QuotaGuard(Closable()).aclose()
    assert closed == [True]
