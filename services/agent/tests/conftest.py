"""Shared fakes: no test ever calls a real provider."""

from __future__ import annotations

import asyncio
import sys
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any

import pytest
from langchain.tools import ToolRuntime

from atalaya_agent.core.context import RunContext
from atalaya_agent.core.limits import RunBudget, RunLimits
from atalaya_agent.credentials.vault import CredentialVault
from atalaya_agent.tools.provider import PageContent, SearchHit, SearchTopic

FAKE_LLM_KEY = "sk-fake-llm-0123456789abcdefghijklmn"
FAKE_SEARCH_KEY = "tvly-fake-search-0123456789abcdef"
PUBLIC_IP = "93.184.215.14"


@pytest.fixture(autouse=True)
def _no_index_downloads(monkeypatch: pytest.MonkeyPatch) -> None:
    """The bucket URL is real (mcp/config.py): no service started by a test downloads from it."""
    monkeypatch.setenv("ATALAYA_INDEX_UPDATES", "false")


@dataclass
class FakeProvider:
    hits: list[SearchHit] = field(default_factory=list)
    page_text: str = "# Acme\nAcme fabrica widgets."
    search_calls: list[dict[str, Any]] = field(default_factory=list)
    extract_calls: list[str] = field(default_factory=list)
    extract_queries: list[str | None] = field(default_factory=list)

    async def search(
        self,
        *,
        query: str,
        max_results: int,
        topic: SearchTopic,
        start_date: str | None,
        include_domains: Sequence[str] | None = None,
    ) -> list[SearchHit]:
        self.search_calls.append(
            {
                "query": query,
                "max_results": max_results,
                "topic": topic,
                "start_date": start_date,
                "include_domains": include_domains,
            }
        )
        return self.hits

    async def extract(self, url: str, query: str | None = None) -> PageContent:
        self.extract_calls.append(url)
        self.extract_queries.append(query)
        return PageContent(url=url, text=self.page_text)


async def public_resolver(host: str) -> list[str]:
    return [PUBLIC_IP]


def make_context(provider: FakeProvider | None = None, **kwargs: Any) -> RunContext:
    vault = CredentialVault(run_id="run-test")
    vault.put("llm", FAKE_LLM_KEY)
    vault.put("search", FAKE_SEARCH_KEY)
    return RunContext(
        run_id="run-test",
        vault=vault,
        search=provider or FakeProvider(),
        budget=kwargs.pop("budget", RunBudget(RunLimits.owner())),
        resolve=kwargs.pop("resolve", public_resolver),
    )


def make_runtime(ctx: RunContext, state: dict[str, Any] | None = None) -> ToolRuntime[Any, Any]:
    return ToolRuntime(
        state=state or {"messages": []},
        context=ctx,
        config={},
        stream_writer=lambda _chunk: None,
        tool_call_id="call-1",
        store=None,
    )


@pytest.fixture
def provider() -> FakeProvider:
    return FakeProvider()


if sys.platform == "win32":
    # Defined only on Windows: pytest-asyncio requires a non-empty mapping from this hook, and
    # Linux (CI, the container) must keep the default loop.
    def pytest_asyncio_loop_factories(config: Any, item: Any) -> dict[str, Any]:
        """psycopg's async mode cannot use Windows' default ProactorEventLoop."""
        return {"selector": asyncio.SelectorEventLoop}
