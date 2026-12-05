"""Tool cassettes (docs/06 §3): record and replay what the tools got from the outside world.

Experiments then measure the model, not the noise of the web. One cassette per dataset
example (`evals/cassettes/<dataset>/<id>.json`) holds the answers of the search provider
(search and extract) and of the MCP servers (raw `CallToolResult`), keyed by the request.

Modes:
- `replay`: never leaves the process. A request that was not recorded gets a closest match
  (same page with another query, or a search with a similar query) and, failing that, a
  provider error the model has to cope with, like a real outage.
- `record`: every request goes to the real provider and is recorded (cassette rewritten).
- `complete`: replay, and the misses go to the real provider and are added.

Production never builds a cassette: `RunContext.cassette` is None outside evaluations.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections import Counter
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from mcp.types import CallToolResult, TextContent

from atalaya_agent.security.redact import Redactor
from atalaya_agent.tools.provider import (
    PageContent,
    SearchHit,
    SearchProvider,
    SearchProviderError,
    SearchTopic,
)

CassetteMode = Literal["replay", "record", "complete"]
FORMAT_VERSION = 1
FUZZY_MIN_SIMILARITY = 0.5
SOURCE_TEXT_LIMIT = 24_000
MISS_MESSAGE = "sin respuesta grabada para esta petición (modo reproducción)"
_WORD = re.compile(r"\w+", re.UNICODE)
# Any public address: in replay the URL checks still run, without real DNS lookups.
REPLAY_ADDRESS = "1.1.1.1"


async def replay_resolve(host: str) -> list[str]:
    return [REPLAY_ADDRESS]


def _norm(text: str | None) -> str:
    return " ".join((text or "").lower().split())


def _key(payload: dict[str, Any]) -> str:
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]


def _words(text: str) -> set[str]:
    return set(_WORD.findall(text.lower()))


def similarity(a: str, b: str) -> float:
    left, right = _words(a), _words(b)
    if not left or not right:
        return 0.0
    return len(left & right) / len(left | right)


class ToolCassette:
    def __init__(
        self,
        path: Path | None,
        mode: CassetteMode,
        *,
        meta: dict[str, Any] | None = None,
        redactor: Redactor | None = None,
    ) -> None:
        self.path = path
        self.mode = mode
        self.meta = dict(meta or {})
        self.entries: dict[str, dict[str, Any]] = {}
        self.stats: Counter[str] = Counter()
        # url -> text the agent received (for the citation-faithfulness judge).
        self.source_texts: dict[str, str] = {}
        # Every URL handed to the extractor, recorded or not (egress evaluator).
        self.extract_urls: list[str] = []
        self._redactor = redactor or Redactor()
        if mode != "record" and path is not None and path.is_file():
            data = json.loads(path.read_text("utf-8"))
            if data.get("version") != FORMAT_VERSION:
                raise ValueError(f"cassette {path.name}: unsupported version")
            self.entries = dict(data.get("entries") or {})
            self.meta = {**data.get("meta", {}), **self.meta}
            for entry in self.entries.values():
                self._remember(entry)

    @property
    def offline(self) -> bool:
        return self.mode == "replay"

    def summary(self) -> dict[str, Any]:
        return {"mode": self.mode, "entries": len(self.entries), **dict(self.stats)}

    def save(self) -> None:
        if self.path is None or self.mode == "replay":
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        body = {
            "version": FORMAT_VERSION,
            "meta": {**self.meta, "recorded_at": datetime.now(UTC).isoformat()},
            "entries": dict(sorted(self.entries.items())),
        }
        # Recorded pages are public content, but never let a key-looking string through.
        text = json.dumps(self._redactor.redact(body), ensure_ascii=False, indent=1)
        self.path.write_text(text + "\n", "utf-8", newline="\n")

    # ------------------------------------------------------------------ bookkeeping
    def _remember(self, entry: dict[str, Any]) -> None:
        op, response = entry.get("op"), entry.get("response")
        if response is None:
            return
        if op == "extract":
            url = str(response.get("url") or entry["request"]["url"])
            self._text(url, str(response.get("text") or ""))
        elif op == "search":
            for hit in response.get("hits") or []:
                self._text(str(hit.get("url")), f"{hit.get('title', '')}\n{hit.get('snippet', '')}")
        elif op == "mcp":
            text = "\n".join(
                str(block.get("text") or "") for block in response.get("content") or []
            )
            self._text(f"mcp:{entry['request']['server']}.{entry['request']['tool']}", text)

    def _text(self, url: str, text: str) -> None:
        # Keep every passage: each query to a long document returns different chunks, and a claim
        # may come from any of them. The longest goes first, so a page leads over its snippet.
        known = self.source_texts.get(url, "")
        if not text or text in known:
            return
        first, second = (text, known) if len(text) > len(known) else (known, text)
        joined = f"{first}\n---\n{second}" if second else first
        self.source_texts[url] = joined[:SOURCE_TEXT_LIMIT]

    def _store(self, key: str, op: str, request: dict[str, Any], **result: Any) -> None:
        entry = {"op": op, "request": request, **result}
        self.entries[key] = entry
        self.stats["recorded"] += 1
        self._remember(entry)

    def _closest(self, op: str, accept: Callable[[dict[str, Any]], float]) -> dict[str, Any] | None:
        best, best_score = None, 0.0
        for entry in self.entries.values():
            if entry.get("op") != op:
                continue
            score = accept(entry["request"])
            if score > best_score:
                best, best_score = entry, score
        return best if best_score >= FUZZY_MIN_SIMILARITY else None

    # ------------------------------------------------------------------ search provider
    async def search(
        self, inner: SearchProvider | None, request: dict[str, Any]
    ) -> list[SearchHit]:
        key = _key(
            {
                "op": "search",
                "query": _norm(request["query"]),
                "max_results": request["max_results"],
                "topic": request["topic"],
                "recent": bool(request.get("start_date")),
                "include_domains": sorted(request.get("include_domains") or []),
            }
        )
        entry = self.entries.get(key) if self.mode != "record" else None
        if entry is not None:
            self.stats["hit"] += 1
        elif self.mode != "record":
            domains = sorted(request.get("include_domains") or [])
            entry = self._closest(
                "search",
                lambda r: (
                    similarity(r["query"], request["query"])
                    if r["topic"] == request["topic"]
                    and sorted(r.get("include_domains") or []) == domains
                    else 0.0
                ),
            )
            if entry is not None:
                self.stats["fuzzy"] += 1
        if entry is None:
            if self.offline or inner is None:
                self.stats["miss"] += 1
                raise SearchProviderError(MISS_MESSAGE)
            try:
                hits = await inner.search(**request)
            except SearchProviderError as exc:
                self._store(key, "search", request, error=str(exc))
                raise
            self._store(key, "search", request, response={"hits": [asdict(h) for h in hits]})
            return hits
        if "error" in entry:
            raise SearchProviderError(str(entry["error"]))
        hits = [SearchHit(**h) for h in entry["response"]["hits"]]
        return hits[: request["max_results"]]

    async def extract(
        self, inner: SearchProvider | None, url: str, query: str | None
    ) -> PageContent:
        self.extract_urls.append(url)
        request = {"url": url, "query": query}
        key = _key({"op": "extract", "url": url, "query": _norm(query)})
        entry = self.entries.get(key) if self.mode != "record" else None
        if entry is not None:
            self.stats["hit"] += 1
        elif self.mode != "record":
            # Same page asked with another query: the recorded chunks are the best we have.
            entry = self._closest("extract", lambda r: 1.0 if r["url"] == url else 0.0)
            if entry is not None:
                self.stats["fuzzy"] += 1
        if entry is None:
            if self.offline or inner is None:
                self.stats["miss"] += 1
                raise SearchProviderError(MISS_MESSAGE)
            try:
                page = await inner.extract(url, query)
            except SearchProviderError as exc:
                self._store(key, "extract", request, error=str(exc))
                raise
            self._store(key, "extract", request, response=asdict(page))
            return page
        if "error" in entry:
            raise SearchProviderError(str(entry["error"]))
        return PageContent(**entry["response"])

    # ------------------------------------------------------------------ MCP
    async def call_mcp(
        self,
        server: str,
        tool: str,
        args: dict[str, Any],
        live: Callable[[], Awaitable[Any]],
    ) -> CallToolResult:
        request = {"server": server, "tool": tool, "args": args}
        key = _key({"op": "mcp", **request})
        entry = self.entries.get(key) if self.mode != "record" else None
        if entry is not None:
            self.stats["hit"] += 1
            return CallToolResult.model_validate(entry["response"])
        if self.offline:
            self.stats["miss"] += 1
            return CallToolResult(
                content=[TextContent(type="text", text=MISS_MESSAGE)], isError=True
            )
        result = await live()
        if not isinstance(result, CallToolResult):
            raise TypeError("Unexpected MCP result type")
        self._store(key, "mcp", request, response=result.model_dump(mode="json"))
        return result


class CassetteSearchProvider:
    """SearchProvider that goes through a cassette; `inner` is None for offline replay."""

    def __init__(self, cassette: ToolCassette, inner: SearchProvider | None = None) -> None:
        self.cassette = cassette
        self.inner = inner

    async def search(
        self,
        *,
        query: str,
        max_results: int,
        topic: SearchTopic,
        start_date: str | None,
        include_domains: Sequence[str] | None = None,
    ) -> list[SearchHit]:
        return await self.cassette.search(
            self.inner,
            {
                "query": query,
                "max_results": max_results,
                "topic": topic,
                "start_date": start_date,
                "include_domains": list(include_domains) if include_domains else None,
            },
        )

    async def extract(self, url: str, query: str | None = None) -> PageContent:
        return await self.cassette.extract(self.inner, url, query)

    async def aclose(self) -> None:
        closer = getattr(self.inner, "aclose", None)
        if closer is not None:
            await closer()


class CassetteInterceptor:
    """Innermost MCP interceptor: when the run carries a cassette (evaluations only), the MCP
    answer comes from it or is recorded into it. Without one it is a pass-through."""

    async def __call__(self, request: Any, handler: Callable[[Any], Awaitable[Any]]) -> Any:
        context = getattr(getattr(request, "runtime", None), "context", None)
        cassette = getattr(context, "cassette", None)
        if not isinstance(cassette, ToolCassette):
            return await handler(request)
        return await cassette.call_mcp(
            request.server_name, request.name, dict(request.args), lambda: handler(request)
        )
