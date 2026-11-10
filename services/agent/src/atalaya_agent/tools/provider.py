"""Search and extraction providers. The agent never fetches URLs itself.

- Tavily (primary) and Firecrawl (fallback), each with its own httpx client.
- FallbackProvider tries Tavily first and Firecrawl when Tavily fails or returns an almost
  empty page (typical of JavaScript-heavy sites).
- QuotaGuard stops a run whose search plan ran out before it found anything.

API keys are read from the run's vault at call time; they never appear in arguments, logs or
error messages. Error messages for the model are generic on purpose (SEC-05).
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from typing import TYPE_CHECKING, Any, Literal, Protocol

import httpx

from atalaya_agent.credentials.vault import CredentialVault, Provider

if TYPE_CHECKING:
    from atalaya_agent.core.settings import Settings

SearchTopic = Literal["general", "news"]
MAX_RESPONSE_BYTES = 2_000_000
# Below this, an extracted page is probably a JavaScript shell or a cookie wall.
MIN_USEFUL_PAGE_CHARS = 300
# With a query, Tavily returns only the most relevant chunks of the page (max 5).
EXTRACT_CHUNKS = 5
# The plan or the credits ran out: repeating the call within this run cannot work.
QUOTA_STATUSES = frozenset({402, 432, 433})


@dataclass(frozen=True)
class SearchHit:
    url: str
    title: str
    snippet: str
    published_date: str | None = None


@dataclass(frozen=True)
class PageContent:
    url: str
    text: str


class SearchProviderError(RuntimeError):
    """Failure safe to show to the model (no provider body, no credentials)."""


class SearchQuotaError(SearchProviderError):
    """The provider's plan or credits ran out."""


class SearchUnavailableError(RuntimeError):
    """The run cannot search at all. Not a SearchProviderError: tools must let it through so it
    ends the run, instead of telling the model about it."""


class SearchProvider(Protocol):
    async def search(
        self,
        *,
        query: str,
        max_results: int,
        topic: SearchTopic,
        start_date: str | None,
        include_domains: Sequence[str] | None = None,
    ) -> list[SearchHit]: ...

    async def extract(self, url: str, query: str | None = None) -> PageContent: ...


_COMMON_MESSAGES = {
    400: "petición rechazada por el proveedor",
    401: "credencial de búsqueda no válida",
    402: "créditos del proveedor agotados",
    422: "parámetros no válidos",
    429: "límite de peticiones del proveedor alcanzado",
}


class _JsonApi:
    """POST JSON with a vault-held bearer key; maps every failure to SearchProviderError."""

    def __init__(
        self,
        vault: CredentialVault,
        key: Provider,
        base_url: str,
        client: httpx.AsyncClient | None,
        messages: Mapping[int, str],
    ) -> None:
        self._vault = vault
        self._key = key
        self._base_url = base_url.rstrip("/")
        self._client = client or httpx.AsyncClient(timeout=httpx.Timeout(40.0, connect=10.0))
        self._messages = {**_COMMON_MESSAGES, **messages}

    async def aclose(self) -> None:
        await self._client.aclose()

    async def _post(self, path: str, body: dict[str, Any]) -> dict[str, Any]:
        key = self._vault.get(self._key).get_secret_value()
        try:
            resp = await self._client.post(
                f"{self._base_url}{path}",
                json=body,
                headers={"Authorization": f"Bearer {key}"},
            )
        except httpx.TimeoutException:
            raise SearchProviderError("el proveedor de búsqueda no respondió a tiempo") from None
        except httpx.HTTPError:
            raise SearchProviderError("no se pudo contactar con el proveedor de búsqueda") from None
        if resp.status_code != 200:
            reason = self._messages.get(resp.status_code, "error del proveedor")
            error = SearchQuotaError if resp.status_code in QUOTA_STATUSES else SearchProviderError
            raise error(f"{reason} (HTTP {resp.status_code})")
        if len(resp.content) > MAX_RESPONSE_BYTES:
            raise SearchProviderError("respuesta del proveedor demasiado grande")
        try:
            data = resp.json()
        except ValueError:
            raise SearchProviderError("respuesta del proveedor no válida") from None
        if not isinstance(data, dict):
            raise SearchProviderError("respuesta del proveedor no válida")
        return data


class TavilyProvider(_JsonApi):
    def __init__(
        self,
        vault: CredentialVault,
        *,
        base_url: str = "https://api.tavily.com",
        client: httpx.AsyncClient | None = None,
    ) -> None:
        super().__init__(
            vault,
            "search",
            base_url,
            client,
            {
                432: "límite del plan de búsqueda alcanzado",
                433: "límite de gasto del proveedor alcanzado",
            },
        )

    async def search(
        self,
        *,
        query: str,
        max_results: int,
        topic: SearchTopic,
        start_date: str | None,
        include_domains: Sequence[str] | None = None,
    ) -> list[SearchHit]:
        body: dict[str, Any] = {
            "query": query,
            "max_results": max_results,
            "topic": topic,
            "search_depth": "basic",  # 1 credit; auto_parameters would cost 2
            "include_answer": False,
            "include_raw_content": False,
            "include_images": False,
        }
        if start_date:
            body["start_date"] = start_date
        if include_domains:
            body["include_domains"] = list(include_domains)
        data = await self._post("/search", body)
        hits: list[SearchHit] = []
        for item in data.get("results") or []:
            if not isinstance(item, dict) or not isinstance(item.get("url"), str):
                continue
            hits.append(
                SearchHit(
                    url=item["url"],
                    title=str(item.get("title") or ""),
                    snippet=str(item.get("content") or ""),
                    published_date=item.get("published_date") or None,
                )
            )
        return hits

    async def extract(self, url: str, query: str | None = None) -> PageContent:
        body: dict[str, Any] = {
            "urls": [url],
            "extract_depth": "basic",
            "format": "markdown",
            "timeout": 20,
        }
        if query:
            # Relevant chunks only instead of the whole page: far fewer tokens per call.
            body["query"] = query
            body["chunks_per_source"] = EXTRACT_CHUNKS
        data = await self._post("/extract", body)
        for item in data.get("results") or []:
            if isinstance(item, dict) and isinstance(item.get("raw_content"), str):
                return PageContent(url=str(item.get("url") or url), text=item["raw_content"])
        raise SearchProviderError("no se pudo extraer el contenido de la página")


class FirecrawlProvider(_JsonApi):
    """Firecrawl API v2 (`/search`, `/scrape`)."""

    def __init__(
        self,
        vault: CredentialVault,
        *,
        base_url: str = "https://api.firecrawl.dev/v2",
        client: httpx.AsyncClient | None = None,
        today: Callable[[], date] = date.today,
    ) -> None:
        super().__init__(vault, "search_fallback", base_url, client, {})
        self._today = today

    def _tbs(self, start_date: str | None) -> str | None:
        if not start_date:
            return None
        start = date.fromisoformat(start_date)
        return f"cdr:1,cd_min:{start:%m/%d/%Y},cd_max:{self._today():%m/%d/%Y}"

    async def search(
        self,
        *,
        query: str,
        max_results: int,
        topic: SearchTopic,
        start_date: str | None,
        include_domains: Sequence[str] | None = None,
    ) -> list[SearchHit]:
        source = "news" if topic == "news" else "web"
        if include_domains:
            query = f"{query} ({' OR '.join(f'site:{d}' for d in include_domains)})"
        # Snippets only (no scrapeOptions): pages are fetched later with fetch_page if useful.
        body: dict[str, Any] = {"query": query, "limit": max_results, "sources": [source]}
        tbs = self._tbs(start_date)
        if tbs:
            body["tbs"] = tbs
        data = await self._post("/search", body)
        groups = data.get("data") if isinstance(data.get("data"), dict) else {}
        hits: list[SearchHit] = []
        for item in (groups or {}).get(source) or []:
            if not isinstance(item, dict) or not isinstance(item.get("url"), str):
                continue
            hits.append(
                SearchHit(
                    url=item["url"],
                    title=str(item.get("title") or ""),
                    snippet=str(item.get("description") or item.get("snippet") or ""),
                    published_date=item.get("date") or None,
                )
            )
        return hits

    async def extract(self, url: str, query: str | None = None) -> PageContent:
        # Firecrawl's scrape has no relevance filter: the caller truncates the page.
        data = await self._post(
            "/scrape",
            {
                "url": url,
                "formats": ["markdown"],
                "onlyMainContent": True,
                "blockAds": True,
                "timeout": 30_000,
            },
        )
        page = data.get("data") if data.get("success") else None
        if isinstance(page, dict) and isinstance(page.get("markdown"), str):
            return PageContent(url=url, text=page["markdown"])
        raise SearchProviderError("no se pudo extraer el contenido de la página")


class FallbackProvider:
    """Primary first; the fallback when the primary fails, finds nothing or returns an
    almost empty page. `fallbacks` counts how often the fallback was needed."""

    def __init__(self, primary: SearchProvider, fallback: SearchProvider) -> None:
        self.primary = primary
        self.fallback = fallback
        self.fallbacks: Counter[str] = Counter()

    async def search(
        self,
        *,
        query: str,
        max_results: int,
        topic: SearchTopic,
        start_date: str | None,
        include_domains: Sequence[str] | None = None,
    ) -> list[SearchHit]:
        args: dict[str, Any] = {
            "query": query,
            "max_results": max_results,
            "topic": topic,
            "start_date": start_date,
            "include_domains": include_domains,
        }
        try:
            hits = await self.primary.search(**args)
        except SearchProviderError:
            hits = []
        if hits:
            return hits
        self.fallbacks["search"] += 1
        return await self.fallback.search(**args)

    async def extract(self, url: str, query: str | None = None) -> PageContent:
        page: PageContent | None
        try:
            page = await self.primary.extract(url, query)
        except SearchProviderError:
            page = None
        if page is not None and len(page.text.strip()) >= MIN_USEFUL_PAGE_CHARS:
            return page
        self.fallbacks["extract"] += 1
        try:
            backup = await self.fallback.extract(url, query)
        except SearchProviderError:
            if page is not None:
                return page
            raise
        if page is not None and len(page.text) > len(backup.text):
            return page
        return backup

    async def aclose(self) -> None:
        for provider in (self.primary, self.fallback):
            closer = getattr(provider, "aclose", None)
            if closer is not None:
                await closer()


class QuotaGuard:
    """Ends the run when the quota is gone before any result arrived: without sources every
    subagent would burn its turns on errors and the report would be refused at the very end. With
    results already in, the failure stays a tool message and the agent closes with what it has."""

    def __init__(self, inner: SearchProvider) -> None:
        self.inner = inner
        self._served = False
        self.exhausted = False

    def _spent(self, exc: SearchQuotaError) -> SearchQuotaError:
        self.exhausted = True
        if self._served:
            return exc
        raise SearchUnavailableError(str(exc)) from None

    async def search(
        self,
        *,
        query: str,
        max_results: int,
        topic: SearchTopic,
        start_date: str | None,
        include_domains: Sequence[str] | None = None,
    ) -> list[SearchHit]:
        try:
            hits = await self.inner.search(
                query=query,
                max_results=max_results,
                topic=topic,
                start_date=start_date,
                include_domains=include_domains,
            )
        except SearchQuotaError as exc:
            raise self._spent(exc) from None
        self._served = self._served or bool(hits)
        return hits

    async def extract(self, url: str, query: str | None = None) -> PageContent:
        try:
            page = await self.inner.extract(url, query)
        except SearchQuotaError as exc:
            raise self._spent(exc) from None
        self._served = True
        return page

    async def aclose(self) -> None:
        closer = getattr(self.inner, "aclose", None)
        if closer is not None:
            await closer()


def build_search_provider(settings: Settings, vault: CredentialVault) -> SearchProvider:
    """Tavily, plus Firecrawl as fallback when the run has a key for it."""
    tavily = TavilyProvider(vault, base_url=settings.tavily_base_url)
    if not vault.has("search_fallback"):
        return tavily
    return FallbackProvider(tavily, FirecrawlProvider(vault, base_url=settings.firecrawl_base_url))
