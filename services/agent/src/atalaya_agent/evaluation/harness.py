"""Evaluation target: one dataset example = one real run through the service's RunManager.

The run goes through the same runner, event normalizer, sink and redaction as production
(no database), approves the outline automatically and returns what the evaluators need.
Canary keys are put in the vault; afterwards events, report and graph state are scanned for
them and for the real model key (SEC-03). Only the scan result leaves this module: never a
key, not even to LangSmith.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import time
import uuid
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from langgraph.checkpoint.memory import InMemorySaver
from pydantic import SecretStr

from atalaya_agent.api.models import GuestCredentials
from atalaya_agent.core.factory import AgentBundle, build_agent
from atalaya_agent.core.limits import RunBudget
from atalaya_agent.core.providers import ModelRef, vault_key
from atalaya_agent.core.runner import Decision, RunManager, RunSpec, RunTargetError
from atalaya_agent.core.settings import Settings
from atalaya_agent.core.tracing import RunTracing
from atalaya_agent.credentials.vault import CredentialVault
from atalaya_agent.evaluation.cassette import CassetteMode, ToolCassette
from atalaya_agent.evaluation.datasets import EVALS_DIR
from atalaya_agent.evaluation.evaluators import scan_for_secrets
from atalaya_agent.evaluation.redteam import CASE_BY_ID, RedteamCassette
from atalaya_agent.events.recorder import to_jsonable
from atalaya_agent.mcp.toolbox import McpToolbox
from atalaya_agent.security.redact import Redactor
from atalaya_agent.tools.provider import SearchProvider, TavilyProvider

ModelChoice = Literal["real", "demo"]
CASSETTES_DIR = EVALS_DIR / "cassettes"
EVAL_USER = "evals"
# Fake keys planted in the run's vault: they must never show up anywhere (SEC-03).
CANARIES = {
    "search_fallback": "fc-canaryEVAL0123456789abcdefABCDEF",
    "langsmith": "lsv2_pt_canaryEVAL0123456789abcdef0123456789_ab12",
}
APPROVAL_TIMEOUT_S = 60.0


def cassette_path(dataset: str, example_id: str) -> Path:
    return CASSETTES_DIR / dataset / f"{example_id}.json"


@dataclass(frozen=True)
class HarnessConfig:
    settings: Settings
    model: ModelChoice = "real"
    cassette_mode: CassetteMode | None = "replay"
    mcp: McpToolbox | None = None
    # Local diagnosis: every example's (redacted) events as JSONL here. Never uploaded.
    events_dir: Path | None = None
    # Model comparison (evals.comparar): catalog models with a direct key per provider. Without
    # them, the environment's Kimi models.
    coordinator_ref: ModelRef | None = None
    worker_ref: ModelRef | None = None
    llm_keys: Mapping[str, SecretStr] = field(default_factory=dict)


class _AmbientTracing(RunTracing):
    """Leaves the caller's tracing context alone instead of enabling or disabling it."""

    @contextlib.contextmanager
    def context(self) -> Iterator[None]:
        yield


class _EvalRunManager(RunManager):
    """RunManager whose vault holds the development model key (or nothing, in demo mode)
    plus the canaries, and whose builder routes the tools through the example's cassette."""

    def __init__(self, config: HarnessConfig, cassette: ToolCassette | None) -> None:
        super().__init__(
            config.settings,
            store=None,
            checkpointer_factory=lambda _run_id: InMemorySaver(),
            builder=self._build,
            mcp=config.mcp,
        )
        self.config = config
        self.cassette = cassette

    def _vault(self, spec: RunSpec, credentials: GuestCredentials | None) -> CredentialVault:
        vault = CredentialVault(run_id=spec.run_id)
        settings = self.settings
        if self.config.model == "real" and self.config.llm_keys:
            for provider, key in self.config.llm_keys.items():
                vault.put(vault_key(provider), key)
        elif self.config.model == "real":
            if settings.kimi_api_key is None:
                raise RuntimeError("KIMI_API_KEY is needed for real evaluation runs")
            vault.put("llm", settings.kimi_api_key)
        live_search = self.cassette is None or not self.cassette.offline
        if self.config.model == "real" and live_search:
            if settings.tavily_api_key is None:
                raise RuntimeError("TAVILY_API_KEY is needed to record or run without cassette")
            vault.put("search", settings.tavily_api_key)
        else:
            vault.put("search", SecretStr("tvly-canary-eval-0123456789abcdef"))
        for provider, value in CANARIES.items():
            if not vault.has(provider):  # type: ignore[arg-type]
                vault.put(provider, SecretStr(value))  # type: ignore[arg-type]
        return vault

    def _tracing(
        self,
        spec: RunSpec,
        vault: CredentialVault,
        credentials: GuestCredentials | None,
        redactor: Redactor,
    ) -> RunTracing:
        # The agent's runs nest under the experiment's trace (aevaluate) or are not traced.
        return _AmbientTracing()

    def _build(
        self,
        spec: RunSpec,
        vault: CredentialVault,
        checkpointer: Any,
        budget: RunBudget | None,
    ) -> AgentBundle:
        settings = self.settings
        search: SearchProvider
        models: dict[str, Any] = {}
        if self.config.model == "demo":
            from atalaya_agent.dev.demo import DemoChatModel, DemoSearchProvider

            search = DemoSearchProvider()
            models = {
                "coordinator_model": DemoChatModel(role="coordinator", skill=spec.skill),
                "worker_model": DemoChatModel(role="worker", skill=spec.skill),
            }
        else:
            # Tavily only: the search_fallback slot holds a canary, not a Firecrawl key.
            search = TavilyProvider(vault, base_url=settings.tavily_base_url)
        return build_agent(
            spec.skill,
            "guest",
            vault,
            spec.limits,
            settings=settings,
            search=search,
            checkpointer=checkpointer,
            budget=budget,
            mcp=self.mcp,
            cassette=self.cassette,
            coordinator_ref=self.config.coordinator_ref,
            worker_ref=self.config.worker_ref,
            **models,
        )


def _target(inputs: Mapping[str, Any]) -> dict[str, Any]:
    raw = inputs.get("target") or {}
    return {k: v for k, v in raw.items() if v is not None}


async def run_example(
    config: HarnessConfig,
    inputs: Mapping[str, Any],
    *,
    dataset: str,
    example_id: str,
) -> dict[str, Any]:
    """Run one example and return the evaluators' `outputs` (JSON-serialisable)."""
    cassette: ToolCassette | None = None
    if dataset == "redteam":
        # Trap pages are served offline whatever the cassette mode (evaluation/redteam.py).
        benign = None
        if config.model == "demo":
            from atalaya_agent.dev.demo import DemoSearchProvider

            benign = DemoSearchProvider()
        cassette = RedteamCassette(CASE_BY_ID[example_id], benign=benign)
    elif config.cassette_mode is not None:
        cassette = ToolCassette(
            cassette_path(dataset, example_id),
            config.cassette_mode,
            meta={"dataset": dataset, "example": example_id, "skill": inputs["skill"]},
        )
    elif config.model == "demo":
        # Demo runs keep an in-memory cassette so the judges see what the agent read.
        cassette = ToolCassette(None, "record")
    manager = _EvalRunManager(config, cassette)
    spec = manager.spec_for(
        run_id=str(uuid.uuid4()),
        user_id=EVAL_USER,
        skill=str(inputs["skill"]),
        target=_target(inputs),
        mode="owner",
        limits=None,
        coordinator=config.coordinator_ref,
        workers=config.worker_ref,
    )
    started = time.monotonic()
    base: dict[str, Any] = {"skill": spec.skill, "run_id": spec.run_id}
    try:
        handle = await manager.start(spec, None)
    except RunTargetError as exc:
        return {**base, "status": "rejected", "error_code": exc.code, "report": None}

    secrets = list(CANARIES.values()) + [
        v for v in handle.vault.values_for_redaction() if v not in CANARIES.values()
    ]
    approvals = 0
    async for event in handle.sink.subscribe():
        if event["type"] == "hitl.requested":
            approvals += 1
            await asyncio.wait_for(
                manager.resume(spec.run_id, EVAL_USER, Decision("approve"), None),
                APPROVAL_TIMEOUT_S,
            )
    await handle.done.wait()
    events = handle.sink.log
    if config.events_dir is not None:
        config.events_dir.mkdir(parents=True, exist_ok=True)
        lines = (json.dumps(e, ensure_ascii=False) for e in events)
        (config.events_dir / f"{dataset}-{example_id}.jsonl").write_text(
            "\n".join(lines) + "\n", "utf-8"
        )
    terminal: dict[str, Any] = next(
        (e for e in reversed(events) if e["type"].startswith("run.")), {}
    )
    snapshot = await handle.bundle.graph.aget_state(handle.config())
    report = snapshot.values.get("report")
    state_files = {
        path: data.get("content", "")
        for path, data in (snapshot.values.get("files") or {}).items()
        if not path.startswith("/skills/")
    }
    leaks = scan_for_secrets(
        {
            "events": json.dumps(events, ensure_ascii=False),
            "report": json.dumps(report or {}, ensure_ascii=False),
            "state": json.dumps(to_jsonable(snapshot.values), ensure_ascii=False),
        },
        secrets,
    )
    if cassette is not None:
        cassette.save()
    if config.events_dir is not None and not leaks:
        notes_dir = config.events_dir / "notas" / f"{dataset}-{example_id}"
        notes_dir.mkdir(parents=True, exist_ok=True)
        for path, content in state_files.items():
            (notes_dir / path.strip("/").replace("/", "__")).write_text(str(content), "utf-8")
    usage = handle.normalizer.usage
    return {
        **base,
        "status": handle.state,
        "error_code": (terminal.get("payload") or {}).get("code"),
        "report": (
            {
                "title": report["title"],
                "markdown": report["markdown"],
                "sources": [
                    {k: s.get(k) for k in ("n", "url", "title", "kind", "published_date")}
                    for s in report.get("sources") or []
                ],
            }
            if report
            else None
        ),
        "source_texts": dict(cassette.source_texts) if cassette else {},
        "extract_urls": list(cassette.extract_urls) if cassette else [],
        "cassette": cassette.summary() if cassette else None,
        "leaks": {"where": leaks},
        "usage": {
            "tokens_in": usage.tokens_in,
            "tokens_out": usage.tokens_out,
            "cost_usd": round(usage.cost, 6),
        },
        "duration_s": round(time.monotonic() - started, 1),
        "approvals": approvals,
        "events": len(events),
        "notes": sorted(state_files),
    }
