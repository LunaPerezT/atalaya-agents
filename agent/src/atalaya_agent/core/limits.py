"""Hard per-run limits (SEC-37; docs/02 §3.5).

One RunBudget per run, shared by the coordinator and every subagent through the runtime
context. On the first breach the agent gets a single "wrap up with what you have" notice and
a few extra model calls to close; a breach after that aborts the run with LimitExceeded
(reported as `run.failed` / `limit_exceeded`). LangGraph's `recursion_limit` stays as the
last backstop.
"""

from __future__ import annotations

import threading
import time
from collections import Counter
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any, Literal

from langchain.agents.middleware import AgentMiddleware
from langchain.agents.middleware.types import ToolCallRequest
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langgraph.runtime import Runtime
from langgraph.types import Command

AGENT_QUOTA_NOTICE = (
    "[Aviso del sistema Atalaya] Has agotado tu cupo de {cap} llamadas a {tool}. No vuelvas a "
    "usarla: guarda tus notas y responde ya al coordinador con lo que tengas."
)
# Agents that close the run: they keep the time the research subagents leave behind.
CLOSING_AGENTS = frozenset({"coordinador", "verificador"})

# Keeps checking sources while the run closes: a report without verification is worth less.
VERIFIER = "verificador"

WORKER_TIME_REASON = "tiempo de investigación agotado"
LIMIT_NOTICE = (
    "[Aviso del sistema Atalaya] Se ha alcanzado un límite de esta ejecución ({reason}). "
    "No inicies más búsquedas ni delegaciones: cierra con lo que tengas."
)


class LimitExceededError(RuntimeError):
    """The run must stop. `reason` is a short machine-readable code."""

    def __init__(self, reason: str) -> None:
        super().__init__(f"Run aborted: limit exceeded ({reason})")
        self.reason = reason


# MCP tools (phase 07): local and free, but each answer adds context, so they are capped too.
_MCP_RUN_CAPS = {
    "search_open_tenders": 8,
    "get_tender": 8,
    "search_awards": 6,
    "cpv_lookup": 6,
    "screen_sanctions": 6,
}
_MCP_AGENT_CAPS = {
    "search_open_tenders": 5,
    "get_tender": 5,
    "search_awards": 3,
    "cpv_lookup": 4,
    "screen_sanctions": 4,
}
_OFFICIAL_RUN_CAP = {"search_official_records": 10}
_OFFICIAL_AGENT_CAP = {"search_official_records": 5}


@dataclass(frozen=True)
class RunLimits:
    recursion_limit: int
    max_model_calls: int
    max_tool_calls: Mapping[str, int]
    max_total_tokens: int
    max_seconds: float
    # Per-agent quotas: agent name -> tool -> cap ("*" = any subagent without its own entry).
    agent_tool_calls: Mapping[str, Mapping[str, int]] = MappingProxyType({})
    # Model calls allowed after the first breach, for the whole run: the coordinator still has
    # to run the verifier, ask for approval and save the report.
    grace_model_calls: int = 12
    # Refused tool calls tolerated before aborting (only a looping agent gets here).
    grace_tool_refusals: int = 30
    # Estimated USD per run (prices from settings); None or unknown prices = no cap.
    max_cost_usd: float | None = None
    # Research subagents get their own "wrap up" (and lose their tools) at this share of
    # max_seconds, so the coordinator keeps the rest to verify, ask for approval and save.
    # Without it a slow model (3 RPM) left the coordinator waiting until the hard timeout.
    worker_time_share: float = 0.5

    def quota(self, agent: str, tool: str) -> int | None:
        own = self.agent_tool_calls.get(agent)
        if own is not None:
            return own.get(tool)
        if agent == "coordinador":
            return None
        return self.agent_tool_calls.get("*", {}).get(tool)

    @classmethod
    def owner(cls) -> RunLimits:
        return cls(
            recursion_limit=250,
            max_model_calls=200,
            grace_model_calls=20,
            max_tool_calls=MappingProxyType(
                {
                    "task": 12,
                    "web_search": 60,
                    "fetch_page": 50,
                    **_OFFICIAL_RUN_CAP,
                    **_MCP_RUN_CAPS,
                }
            ),
            max_total_tokens=3_000_000,
            max_seconds=1200,
            agent_tool_calls=MappingProxyType(
                {
                    "*": MappingProxyType(
                        {"web_search": 8, "fetch_page": 5, **_OFFICIAL_AGENT_CAP, **_MCP_AGENT_CAPS}
                    ),
                    "verificador": MappingProxyType({"fetch_page": 20}),
                }
            ),
        )

    @classmethod
    def guest(cls) -> RunLimits:
        return cls(
            recursion_limit=100,
            max_model_calls=80,
            max_tool_calls=MappingProxyType(
                {
                    "task": 6,
                    "web_search": 25,
                    "fetch_page": 20,
                    **_OFFICIAL_RUN_CAP,
                    **_MCP_RUN_CAPS,
                }
            ),
            max_total_tokens=800_000,
            max_seconds=480,
            agent_tool_calls=MappingProxyType(
                {
                    "*": MappingProxyType(
                        {"web_search": 5, "fetch_page": 3, **_OFFICIAL_AGENT_CAP, **_MCP_AGENT_CAPS}
                    ),
                    "verificador": MappingProxyType({"fetch_page": 5}),
                }
            ),
        )


ModelVerdict = Literal["ok", "notice"]
# (model name, input tokens, output tokens) -> estimated USD.
PriceFn = Callable[[str, int, int], float]
ToolVerdict = Literal["ok", "agent_quota", "run_limit"]


@dataclass
class RunBudget:
    limits: RunLimits
    clock: Callable[[], float] = time.monotonic
    price: PriceFn | None = None
    started_at: float = field(init=False)
    model_calls: int = field(default=0, init=False)
    total_tokens: int = field(default=0, init=False)
    cost_usd: float = field(default=0.0, init=False)
    _auxiliary_in: int = field(default=0, init=False)
    _auxiliary_out: int = field(default=0, init=False)
    _auxiliary_cost: float = field(default=0.0, init=False)
    # Research subagents already told to close (worker_time_share).
    agents_closing: set[str] = field(default_factory=set, init=False)
    tool_calls: Counter[str] = field(default_factory=Counter, init=False)
    agent_tool_calls: Counter[str] = field(default_factory=Counter, init=False)
    tool_refusals: int = field(default=0, init=False)
    notice_sent: bool = field(default=False, init=False)
    model_calls_after_notice: int = field(default=0, init=False)
    # Time waiting for the human approval does not count against max_seconds.
    paused_s: float = field(default=0.0, init=False)
    _paused_at: float | None = field(default=None, init=False, repr=False)
    _lock: threading.Lock = field(default_factory=threading.Lock, init=False, repr=False)

    def __post_init__(self) -> None:
        self.started_at = self.clock()

    def elapsed(self) -> float:
        """Active seconds of the run (pauses excluded)."""
        now = self._paused_at if self._paused_at is not None else self.clock()
        return now - self.started_at - self.paused_s

    def pause(self) -> None:
        with self._lock:
            if self._paused_at is None:
                self._paused_at = self.clock()

    def resume(self) -> None:
        with self._lock:
            if self._paused_at is not None:
                self.paused_s += self.clock() - self._paused_at
                self._paused_at = None

    def snapshot(self) -> dict[str, Any]:
        """Counters only (no secrets), persisted with the run so that a fresh container can
        resume it after the approval point (runs.runtime_state)."""
        with self._lock:
            return {
                "elapsed_s": round(self.elapsed(), 3),
                "model_calls": self.model_calls,
                "total_tokens": self.total_tokens,
                "cost_usd": round(self.cost_usd, 6),
                "agents_closing": sorted(self.agents_closing),
                "tool_calls": dict(self.tool_calls),
                "agent_tool_calls": dict(self.agent_tool_calls),
                "tool_refusals": self.tool_refusals,
                "notice_sent": self.notice_sent,
                "model_calls_after_notice": self.model_calls_after_notice,
            }

    @classmethod
    def restore(
        cls,
        limits: RunLimits,
        data: Mapping[str, Any],
        clock: Callable[[], float] = time.monotonic,
        price: PriceFn | None = None,
    ) -> RunBudget:
        budget = cls(limits, clock, price)
        budget.started_at = clock() - max(0.0, float(data.get("elapsed_s", 0.0)))
        budget.model_calls = int(data.get("model_calls", 0))
        budget.total_tokens = int(data.get("total_tokens", 0))
        budget.cost_usd = float(data.get("cost_usd", 0.0))
        budget.agents_closing = {str(a) for a in data.get("agents_closing") or ()}
        budget.tool_calls = Counter(
            {str(k): int(v) for k, v in (data.get("tool_calls") or {}).items()}
        )
        budget.agent_tool_calls = Counter(
            {str(k): int(v) for k, v in (data.get("agent_tool_calls") or {}).items()}
        )
        budget.tool_refusals = int(data.get("tool_refusals", 0))
        budget.notice_sent = bool(data.get("notice_sent", False))
        budget.model_calls_after_notice = int(data.get("model_calls_after_notice", 0))
        return budget

    def _breach(self) -> str | None:
        if self.elapsed() > self.limits.max_seconds:
            return "time"
        if self.total_tokens > self.limits.max_total_tokens:
            return "tokens"
        if self.model_calls >= self.limits.max_model_calls:
            return "model_calls"
        cap = self.limits.max_cost_usd
        if cap is not None and self.cost_usd >= cap:
            return "cost"
        return None

    def _worker_out_of_time(self, agent: str) -> bool:
        return (
            agent not in CLOSING_AGENTS
            and self.elapsed() > self.limits.max_seconds * self.limits.worker_time_share
        )

    def before_model_call(self, agent: str = "coordinador") -> tuple[ModelVerdict, str | None]:
        """Count a model call. Returns ("notice", reason) once when a limit is first hit (and
        once per research subagent when its share of the time is over); raises
        LimitExceededError when the grace period is used up."""
        with self._lock:
            if self.notice_sent:
                self.model_calls_after_notice += 1
                if self.model_calls_after_notice > self.limits.grace_model_calls:
                    raise LimitExceededError(self._breach() or "grace_exhausted")
                if self.elapsed() > self.limits.max_seconds * 1.25:
                    raise LimitExceededError("time")
                cap = self.limits.max_cost_usd
                if cap is not None and self.cost_usd > cap * 1.25:
                    raise LimitExceededError("cost")
            self.model_calls += 1
            reason = self._breach()
            if reason and not self.notice_sent:
                self.notice_sent = True
                return "notice", reason
            if self._worker_out_of_time(agent) and agent not in self.agents_closing:
                self.agents_closing.add(agent)
                return "notice", WORKER_TIME_REASON
            return "ok", None

    def add_tokens(self, tokens: int) -> None:
        with self._lock:
            self.total_tokens += max(0, tokens)

    def add_usage(self, model: str, tokens_in: int, tokens_out: int, total: int) -> None:
        """Tokens of one model answer and, with prices, its estimated cost."""
        with self._lock:
            self.total_tokens += max(0, total)
            if self.price is not None:
                self.cost_usd += self.price(model, max(0, tokens_in), max(0, tokens_out))

    def add_auxiliary(self, model: str, tokens_in: int, tokens_out: int, total: int) -> None:
        """A model call outside the agent loop: same budget, but the event stream never shows
        it, so the runner adds it to the reported usage with `take_auxiliary`."""
        cost = self.price(model, max(0, tokens_in), max(0, tokens_out)) if self.price else 0.0
        with self._lock:
            self.total_tokens += max(0, total)
            self.cost_usd += cost
            self._auxiliary_in += max(0, tokens_in)
            self._auxiliary_out += max(0, tokens_out)
            self._auxiliary_cost += cost

    def take_auxiliary(self) -> tuple[int, int, float]:
        with self._lock:
            taken = (self._auxiliary_in, self._auxiliary_out, self._auxiliary_cost)
            self._auxiliary_in = self._auxiliary_out = 0
            self._auxiliary_cost = 0.0
            return taken

    def check_tool(self, name: str, agent: str = "coordinador") -> ToolVerdict:
        """Count a tool call against the agent's quota and the run's cap. A refusal only tells
        that agent to wrap up; a run aborts only if refusals keep piling up (a loop)."""
        with self._lock:
            key = f"{agent}:{name}"
            quota = self.limits.quota(agent, name)
            cap = self.limits.max_tool_calls.get(name)
            if quota is not None and self.agent_tool_calls[key] >= quota:
                verdict: ToolVerdict = "agent_quota"
            elif self._worker_out_of_time(agent):
                self.agents_closing.add(agent)
                verdict = "run_limit"
            elif cap is not None and (
                self.tool_calls[name] >= cap or (self.notice_sent and agent != VERIFIER)
            ):
                self.notice_sent = True
                verdict = "run_limit"
            else:
                self.tool_calls[name] += 1
                self.agent_tool_calls[key] += 1
                return "ok"
            self.tool_refusals += 1
            if self.tool_refusals > self.limits.grace_tool_refusals:
                raise LimitExceededError(f"{name}_calls")
            return verdict


def _budget(runtime: Any) -> RunBudget:
    budget = getattr(getattr(runtime, "context", None), "budget", None)
    if not isinstance(budget, RunBudget):
        raise RuntimeError("RunContext with a RunBudget is required")
    return budget


class LimitsMiddleware(AgentMiddleware[Any, Any, Any]):
    """One instance per agent (for its quotas); the budget is per run, shared by all."""

    name = "AtalayaLimitsMiddleware"

    def __init__(self, agent: str = "coordinador") -> None:
        super().__init__()
        self.agent = agent

    def _before(self, runtime: Runtime[Any]) -> dict[str, Any] | None:
        verdict, reason = _budget(runtime).before_model_call(self.agent)
        if verdict == "notice":
            return {"messages": [HumanMessage(LIMIT_NOTICE.format(reason=reason))]}
        return None

    def _after(self, state: Any, runtime: Runtime[Any]) -> None:
        messages = state.get("messages") or []
        last = messages[-1] if messages else None
        if isinstance(last, AIMessage) and last.usage_metadata:
            usage = last.usage_metadata
            _budget(runtime).add_usage(
                str((last.response_metadata or {}).get("model_name") or ""),
                int(usage.get("input_tokens", 0)),
                int(usage.get("output_tokens", 0)),
                int(usage.get("total_tokens", 0)),
            )

    def before_model(self, state: Any, runtime: Runtime[Any]) -> dict[str, Any] | None:
        return self._before(runtime)

    async def abefore_model(self, state: Any, runtime: Runtime[Any]) -> dict[str, Any] | None:
        return self._before(runtime)

    def after_model(self, state: Any, runtime: Runtime[Any]) -> dict[str, Any] | None:
        self._after(state, runtime)
        return None

    async def aafter_model(self, state: Any, runtime: Runtime[Any]) -> dict[str, Any] | None:
        self._after(state, runtime)
        return None

    def _refusal(self, request: ToolCallRequest, verdict: ToolVerdict) -> ToolMessage:
        name = request.tool_call["name"]
        budget = _budget(request.runtime)
        limits = budget.limits
        cap = limits.max_tool_calls.get(name)
        # The run may be closing for another reason (tokens, cost): do not blame this tool.
        spent = cap is not None and budget.tool_calls[name] >= cap
        content = (
            AGENT_QUOTA_NOTICE.format(cap=limits.quota(self.agent, name), tool=name)
            if verdict == "agent_quota"
            else LIMIT_NOTICE.format(
                reason=WORKER_TIME_REASON
                if self.agent in budget.agents_closing
                else (f"llamadas a {name}" if spent else "presupuesto de la ejecución")
            )
        )
        return ToolMessage(
            content=content,
            tool_call_id=request.tool_call["id"],
            name=name,
            status="error",
        )

    def wrap_tool_call(
        self,
        request: ToolCallRequest,
        handler: Callable[[ToolCallRequest], ToolMessage | Command[Any]],
    ) -> ToolMessage | Command[Any]:
        verdict = _budget(request.runtime).check_tool(request.tool_call["name"], self.agent)
        if verdict != "ok":
            return self._refusal(request, verdict)
        return handler(request)

    async def awrap_tool_call(
        self,
        request: ToolCallRequest,
        handler: Callable[[ToolCallRequest], Awaitable[ToolMessage | Command[Any]]],
    ) -> ToolMessage | Command[Any]:
        verdict = _budget(request.runtime).check_tool(request.tool_call["name"], self.agent)
        if verdict != "ok":
            return self._refusal(request, verdict)
        return await handler(request)
