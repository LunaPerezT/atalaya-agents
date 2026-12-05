"""Background runs (docs/02 §6; SEC-03, SEC-37, SEC-39).

One `asyncio.Task` per run: it streams the graph through the normalizer into the sink, waits
for the human approval (with expiry), resumes, stores the report and always ends with exactly
one terminal event. Whatever happens, `finally` empties the vault, closes the provider
clients, flushes and persists the events and records the final status.

A run waiting for approval saves its runtime state (budget counters, last seq, pending
interrupt) in `runs.runtime_state`; if the approval reaches a fresh container, the run is
rebuilt from that row and the Postgres checkpoint.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from typing import Any, Literal, cast

from deepagents.backends.utils import file_data_to_string
from langchain_core.runnables import RunnableConfig
from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.types import Command

from atalaya_agent.api.models import GuestCredentials, LimitsIn, ResumeRequest, RetryRequest
from atalaya_agent.core.factory import (
    AgentBundle,
    InvalidTargetError,
    NaturalPersonTargetError,
    build_agent,
    initial_input,
)
from atalaya_agent.core.limits import LimitExceededError, RunBudget, RunLimits
from atalaya_agent.core.models import CredentialMode, llm_status
from atalaya_agent.core.providers import ModelRef, vault_key
from atalaya_agent.core.settings import Settings
from atalaya_agent.core.tracing import RunTracing, build_tracing, trace_metadata
from atalaya_agent.credentials.vault import CredentialVault, MissingCredentialError
from atalaya_agent.db import RunRow, RunStore
from atalaya_agent.events import normalizer as ev
from atalaya_agent.events.sink import EventSink
from atalaya_agent.mcp.toolbox import McpToolbox
from atalaya_agent.security.redact import Redactor, truncate
from atalaya_agent.tools.provider import SearchUnavailableError
from atalaya_agent.tools.registry import missing_mcp

log = logging.getLogger("atalaya.runner")

STREAM_MODES: list[Any] = ["updates", "messages", "custom"]
CANCEL_GRACE_S = 3.0
TERMINAL_STATUSES = frozenset({"completed", "failed", "cancelled", "expired"})
REJECT_MESSAGE = "La persona usuaria pide cambios en el índice: {comment}"
REJECT_DEFAULT = "La persona usuaria rechaza el índice propuesto; propón otro."


class RunError(Exception):
    """Base of the errors the API maps to a status code (no internal detail)."""


class RunNotFoundError(RunError):
    pass


class RunConflictError(RunError):
    pass


class RunCapacityError(RunError):
    pass


class RunConfigError(RunError):
    pass


class RunTargetError(RunError):
    """Invalid target; `code` is a stable reason the gateway can show (no input echoed)."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


class RunUnavailableError(RunError):
    """The skill needs an MCP server that is not available in this container."""


class _ExpiredError(Exception):
    pass


@dataclass(frozen=True)
class RunSpec:
    run_id: str
    user_id: str
    skill: str
    target: Mapping[str, Any]
    mode: CredentialMode
    limit_overrides: Mapping[str, int]
    coordinator_model: str
    worker_model: str
    hitl_timeout_s: float
    max_cost_usd: float | None = None
    max_seconds: float | None = None
    coordinator_ref: ModelRef | None = None
    worker_ref: ModelRef | None = None

    @property
    def limits(self) -> RunLimits:
        base = RunLimits.owner() if self.mode == "owner" else RunLimits.guest()
        base = replace(
            base,
            max_cost_usd=self.max_cost_usd,
            max_seconds=self.max_seconds or base.max_seconds,
        )
        overrides = {
            k: min(v, getattr(base, k)) for k, v in self.limit_overrides.items() if hasattr(base, k)
        }
        return replace(base, **overrides)


@dataclass(frozen=True)
class Decision:
    kind: Literal["approve", "edit", "reject"]
    edited_outline: tuple[str, ...] | None = None
    comment: str | None = None

    @classmethod
    def from_request(cls, req: ResumeRequest) -> Decision:
        return cls(
            req.decision, tuple(req.edited_outline) if req.edited_outline else None, req.comment
        )


# (spec, vault, checkpointer, budget) -> bundle. Tests and demo mode inject their own.
AgentBuilder = Callable[
    [RunSpec, CredentialVault, BaseCheckpointSaver[Any], RunBudget | None], AgentBundle
]
CheckpointerFactory = Callable[[str], BaseCheckpointSaver[Any]]


@dataclass
class RunHandle:
    spec: RunSpec
    vault: CredentialVault
    sink: EventSink
    normalizer: ev.StreamNormalizer
    bundle: AgentBundle
    report_id: str
    started: float
    state: str = "running"
    resumed: bool = False
    task: asyncio.Task[None] | None = None
    decisions: asyncio.Queue[Decision] = field(default_factory=lambda: asyncio.Queue(maxsize=1))
    decision_record: dict[str, Any] | None = None
    done: asyncio.Event = field(default_factory=asyncio.Event)
    tracing: RunTracing = field(default_factory=RunTracing)
    # Retries of a failed run (public.retry_run): history kept in runs.runtime_state.
    attempt: int = 0
    resume_seq: int = 0
    failures: list[dict[str, Any]] = field(default_factory=list)

    @property
    def budget(self) -> RunBudget:
        return self.bundle.context.budget

    def config(self) -> RunnableConfig:
        return cast(RunnableConfig, self.bundle.run_config())


MAX_NOTE_CHARS = 190_000


def classify_error(exc: BaseException) -> str:
    """run.failed code for an unexpected exception (never its text)."""
    if isinstance(exc, MissingCredentialError):
        return "credentials_invalid"
    if isinstance(exc, SearchUnavailableError):
        return "search_unavailable"
    status = llm_status(exc) or getattr(getattr(exc, "response", None), "status_code", None)
    if status in (401, 403):
        return "credentials_invalid"
    if isinstance(status, int) or type(exc).__name__ in {
        "APIError",  # the provider failed after the stream opened: there is no status
        "APIConnectionError",
        "APITimeoutError",
        "ConnectError",
        "ReadTimeout",
        "SearchProviderError",
    }:
        return "provider_error"
    return "internal_error"


def error_detail(exc: BaseException) -> str:
    """Provider's error type and code for the logs: never its message, which may quote content."""
    body = getattr(exc, "body", None)
    if not isinstance(body, dict):
        return "-"
    error = body.get("error")
    detail = error if isinstance(error, dict) else body
    return f"{detail.get('type')}/{detail.get('code')}"[:80]


def fresh_window(budget: Mapping[str, Any]) -> dict[str, Any]:
    """Budget for a retry: only the money stays. A retry repeats the unfinished subagents, so
    counting their calls twice left the run without delegations; the cost cap bounds the total."""
    return {"cost_usd": budget.get("cost_usd", 0.0)}


def utcnow() -> datetime:
    return datetime.now(UTC)


class RunManager:
    def __init__(
        self,
        settings: Settings,
        *,
        store: RunStore | None,
        checkpointer_factory: CheckpointerFactory,
        builder: AgentBuilder | None = None,
        clock: Callable[[], float] = time.monotonic,
        mcp: McpToolbox | None = None,
    ) -> None:
        self.settings = settings
        self.mcp = mcp
        self.store = store
        self.checkpointer_factory = checkpointer_factory
        self.builder = builder or self._default_builder
        self.clock = clock
        self.runs: dict[str, RunHandle] = {}
        self.shutting_down = False

    # ------------------------------------------------------------------ building blocks
    def _default_builder(
        self,
        spec: RunSpec,
        vault: CredentialVault,
        checkpointer: BaseCheckpointSaver[Any],
        budget: RunBudget | None,
    ) -> AgentBundle:
        settings = self.settings
        if settings.demo_mode:
            from atalaya_agent.dev.demo import DemoChatModel, DemoSearchProvider

            return build_agent(
                spec.skill,
                "guest",
                vault,
                spec.limits,
                settings=settings,
                search=DemoSearchProvider(),
                coordinator_model=DemoChatModel(role="coordinator", skill=spec.skill),
                worker_model=DemoChatModel(role="worker", skill=spec.skill),
                checkpointer=checkpointer,
                budget=budget,
                mcp=self.mcp,
            )
        models = settings.model_copy(
            update={"coordinator_model": spec.coordinator_model, "worker_model": spec.worker_model}
        )
        # Owner runs go through AI Gateway; in development, without a gateway, they use the
        # owner's direct key from the environment.
        model_mode: CredentialMode = (
            "owner" if spec.mode == "owner" and settings.ai_gateway_base_url else "guest"
        )
        return build_agent(
            spec.skill,
            model_mode,
            vault,
            spec.limits,
            settings=models,
            coordinator_ref=spec.coordinator_ref,
            worker_ref=spec.worker_ref,
            checkpointer=checkpointer,
            budget=budget,
            mcp=self.mcp,
        )

    def _vault(self, spec: RunSpec, credentials: GuestCredentials | None) -> CredentialVault:
        vault = CredentialVault(run_id=spec.run_id)
        settings = self.settings
        if settings.demo_mode:
            return vault
        if spec.mode == "guest":
            if credentials is None:
                raise RunConfigError("guest credentials missing")
            for key in credentials.llm:
                vault.put(vault_key(key.provider), key.api_key)
            vault.put("search", credentials.search.api_key)
            if credentials.search_fallback is not None:
                vault.put("search_fallback", credentials.search_fallback.api_key)
            if credentials.langsmith is not None:
                vault.put("langsmith", credentials.langsmith.api_key)
            return vault
        if settings.ai_gateway_base_url and settings.ai_gateway_token is not None:
            vault.put("ai_gateway", settings.ai_gateway_token)
        elif settings.environment == "development" and settings.kimi_api_key is not None:
            vault.put("llm", settings.kimi_api_key)
        else:
            raise RunConfigError("owner LLM credentials are not configured")
        if settings.tavily_api_key is None:
            raise RunConfigError("owner search credentials are not configured")
        vault.put("search", settings.tavily_api_key)
        if settings.firecrawl_api_key is not None:
            vault.put("search_fallback", settings.firecrawl_api_key)
        return vault

    def _prices(self, spec: RunSpec) -> dict[str, ev.ModelPrices]:
        return {
            ref.model: ev.ModelPrices(ref.price_in, ref.price_out)
            for ref in (spec.coordinator_ref, spec.worker_ref)
            if ref is not None
        }

    def _price_fn(self, spec: RunSpec) -> Callable[[str, int, int], float]:
        prices = self._prices(spec)
        # The provider may answer with a slightly different id: assume the dearest of the run.
        dearest = max(prices.values(), key=lambda p: p.cost(1, 1), default=ev.ModelPrices())

        def price(model: str, tokens_in: int, tokens_out: int) -> float:
            return prices.get(model, dearest).cost(tokens_in, tokens_out)

        return price

    def _handle(
        self,
        spec: RunSpec,
        credentials: GuestCredentials | None,
        *,
        start_seq: int = 0,
        budget_state: Mapping[str, Any] | None = None,
    ) -> RunHandle:
        vault = self._vault(spec, credentials)
        price = self._price_fn(spec)
        try:
            budget = (
                RunBudget.restore(spec.limits, budget_state, clock=self.clock, price=price)
                if budget_state is not None
                else RunBudget(spec.limits, clock=self.clock, price=price)
            )
            bundle = self.builder(spec, vault, self.checkpointer_factory(spec.run_id), budget)
        except Exception:
            vault.clear()
            raise
        redactor = Redactor(vault.values_for_redaction())
        sink = EventSink(spec.run_id, redactor, store=self.store, start_seq=start_seq)
        tracing = self._tracing(spec, vault, credentials, redactor)
        normalizer = ev.StreamNormalizer(
            run_id=spec.run_id,
            report_id=str(uuid.uuid4()),
            hitl_timeout_s=spec.hitl_timeout_s,
            prices=self._prices(spec),
            mcp_servers=self.mcp.tool_servers if self.mcp is not None else {},
            clock=self.clock,
        )
        return RunHandle(
            spec=spec,
            vault=vault,
            sink=sink,
            normalizer=normalizer,
            bundle=bundle,
            report_id=normalizer.report_id,
            started=self.clock(),
            tracing=tracing,
        )

    def _tracing(
        self,
        spec: RunSpec,
        vault: CredentialVault,
        credentials: GuestCredentials | None,
        redactor: Redactor,
    ) -> RunTracing:
        """Owner: the owner's key and project of this environment. Guest: only their own key
        and project; otherwise no tracing at all (docs/06 §2, SEC-06)."""
        settings = self.settings
        if settings.demo_mode:
            return RunTracing()
        if spec.mode == "owner":
            key = settings.langsmith_api_key
            api_key = key.get_secret_value() if key is not None else None
            project: str | None = settings.langsmith_project
        else:
            api_key = vault.get("langsmith").get_secret_value() if vault.has("langsmith") else None
            own = credentials.langsmith if credentials is not None else None
            project = own.project if own is not None else None
        return build_tracing(
            mode=spec.mode,
            api_key=api_key,
            project=project,
            endpoint=settings.langsmith_endpoint,
            metadata=trace_metadata(
                run_id=spec.run_id,
                user_id=spec.user_id,
                skill=spec.skill,
                mode=spec.mode,
                target=spec.target,
                coordinator_model=spec.coordinator_model,
                worker_model=spec.worker_model,
                app_version=settings.app_version,
            ),
            tags=["atalaya", spec.skill, spec.mode],
            redactor=redactor,
        )

    def spec_for(
        self,
        *,
        run_id: str,
        user_id: str,
        skill: str,
        target: Mapping[str, Any],
        mode: CredentialMode,
        limits: LimitsIn | None,
        coordinator: ModelRef | None,
        workers: ModelRef | None,
    ) -> RunSpec:
        coordinator = self._priced_ref(coordinator, self.settings.coordinator_model)
        workers = self._priced_ref(workers, self.settings.worker_model)
        return RunSpec(
            run_id=run_id,
            user_id=user_id,
            skill=skill,
            target=dict(target),
            mode=mode,
            limit_overrides={
                k: v for k, v in (limits.model_dump() if limits else {}).items() if v is not None
            },
            coordinator_model=coordinator.model,
            worker_model=workers.model,
            coordinator_ref=coordinator,
            worker_ref=workers,
            hitl_timeout_s=(
                self.settings.hitl_timeout_owner_s
                if mode == "owner"
                else self.settings.hitl_timeout_guest_s
            ),
            # Only with known prices: a cap over a 0 USD estimate would never trigger.
            max_cost_usd=(
                self.settings.max_cost_per_run_usd
                if mode == "owner"
                and all(r.price_in or r.price_out for r in (coordinator, workers))
                else None
            ),
            max_seconds=self.settings.max_seconds_per_run if mode == "owner" else None,
        )

    def _priced_ref(self, ref: ModelRef | None, default: str) -> ModelRef:
        """Without a catalog entry: the environment's model on Moonshot, at its listed price."""
        ref = ref or ModelRef("moonshot", default)
        if ref.price_in or ref.price_out:
            return ref
        price_in, price_out = self.settings.price_for(ref.model)
        return replace(ref, price_in=price_in, price_out=price_out)

    # ------------------------------------------------------------------ public API
    def active(self) -> int:
        return sum(1 for h in self.runs.values() if not h.done.is_set())

    @staticmethod
    def _first_input(spec: RunSpec) -> Any:
        try:
            return initial_input(
                spec.skill,
                str(spec.target.get("name") or spec.target.get("url")),
                country=spec.target.get("country"),
                url=spec.target.get("url"),
            )
        except NaturalPersonTargetError:
            raise RunTargetError("natural_person") from None
        except InvalidTargetError:
            raise RunTargetError("invalid_target") from None

    async def start(self, spec: RunSpec, credentials: GuestCredentials | None) -> RunHandle:
        if spec.run_id in self.runs:
            raise RunConflictError("run already exists in this container")
        if self.active() >= self.settings.max_concurrent_runs:
            raise RunCapacityError("too many runs")
        if self.store is not None:
            row = await self.store.get_run(spec.run_id)
            if row is None:
                raise RunNotFoundError("run not found")
            if (
                row.user_id != spec.user_id
                or row.mode != spec.mode
                or row.skill != spec.skill
                or row.status not in {"queued", "preparing"}
            ):
                raise RunConflictError("run does not match or already started")
        payload = self._first_input(spec)
        if missing_mcp(spec.skill, self.mcp):
            raise RunUnavailableError("MCP tools unavailable for this skill")
        handle = self._handle(spec, credentials)
        self.runs[spec.run_id] = handle
        handle.sink.emit(ev.run_preparing("agent", "Preparando el agente y el caso de uso"))
        handle.sink.emit(
            ev.run_started(
                skill=spec.skill,
                target=spec.target,
                mode=spec.mode,
                coordinator=spec.coordinator_model,
                workers=spec.worker_model,
            )
        )
        handle.task = asyncio.create_task(self._execute(handle, payload), name=spec.run_id)
        return handle

    async def resume(
        self, run_id: str, user_id: str, decision: Decision, credentials: GuestCredentials | None
    ) -> None:
        handle = self.runs.get(run_id)
        if handle is not None:
            if handle.spec.user_id != user_id:
                raise RunNotFoundError("run not found")
            # Accepted as soon as the approval was announced (hitl.requested): a fast client
            # may answer before the graph stream has ended and the state switched.
            if (
                handle.done.is_set()
                or handle.normalizer.pending_interrupt is None
                or handle.decisions.full()
            ):
                raise RunConflictError("run is not waiting for approval")
            handle.decisions.put_nowait(decision)
            return
        handle = await self._rehydrate(run_id, user_id, credentials)
        handle.decisions.put_nowait(decision)
        handle.task = asyncio.create_task(self._execute(handle, None), name=run_id)

    async def retry(self, run_id: str, user_id: str, req: RetryRequest) -> None:
        """Continue a run that `public.retry_run` put back in the queue, from its last checkpoint.
        Its events, cost and counters carry on; only the time window starts again."""
        current = self.runs.get(run_id)
        if current is not None and not current.done.is_set():
            raise RunConflictError("run is still active here")
        if self.active() >= self.settings.max_concurrent_runs:
            raise RunCapacityError("too many runs")
        row = await self._load_row(run_id, user_id)
        state = row.runtime_state or {}
        attempt = int(state.get("attempt") or 0)
        if row.status != "queued" or attempt < 1:
            raise RunConflictError("run is not waiting for a retry")
        # A run that never started has no runtime state yet, only the snapshot of launch_run.
        snapshot_models = {"models": row.model_config or {}}
        spec = self.spec_for(
            run_id=row.id,
            user_id=row.user_id,
            skill=row.skill,
            target=row.target,
            mode=cast(CredentialMode, row.mode),
            limits=LimitsIn.model_validate(state.get("limits") or {}),
            coordinator=self._stored_ref(state, "coordinator")
            or self._stored_ref(snapshot_models, "coordinator"),
            workers=self._stored_ref(state, "workers")
            or self._stored_ref(snapshot_models, "workers"),
        )
        handle = self._handle(
            spec,
            req.credentials,
            start_seq=int(state.get("last_seq") or 0),
            budget_state=fresh_window(state.get("budget") or {}),
        )
        snapshot = await handle.bundle.graph.aget_state(handle.config())
        if snapshot.values and not snapshot.next:
            handle.vault.clear()
            raise RunConflictError("the graph has already ended")
        handle.attempt = attempt
        handle.resume_seq = int(state.get("resume_seq") or 0)
        handle.failures = list(state.get("failures") or [])
        handle.normalizer.agent_seq = int(state.get("agent_seq") or 0)
        usage = handle.normalizer.usage
        usage.tokens_in = int(state.get("tokens_in") or 0)
        usage.tokens_out = int(state.get("tokens_out") or 0)
        usage.cost = float(state.get("cost_usd") or 0.0)
        self.runs[run_id] = handle
        from_checkpoint = bool(snapshot.values)
        handle.sink.emit(ev.run_resumed(attempt, from_checkpoint=from_checkpoint))
        payload = None if from_checkpoint else self._first_input(spec)
        handle.task = asyncio.create_task(self._execute(handle, payload), name=run_id)

    async def cancel(self, run_id: str, user_id: str) -> None:
        handle = self.runs.get(run_id)
        if handle is None:
            await self._finalize_offline(run_id, user_id, "cancelled", ev.run_cancelled())
            return
        if handle.spec.user_id != user_id:
            raise RunNotFoundError("run not found")
        if handle.task is not None and not handle.task.done():
            handle.task.cancel()
            with contextlib.suppress(asyncio.CancelledError, TimeoutError):
                await asyncio.wait_for(asyncio.shield(handle.done.wait()), CANCEL_GRACE_S)

    async def shutdown(self) -> None:
        self.shutting_down = True
        for handle in self.runs.values():
            if handle.task is not None and not handle.task.done():
                handle.task.cancel()
        await asyncio.gather(
            *(h.task for h in self.runs.values() if h.task is not None), return_exceptions=True
        )

    # ------------------------------------------------------------------ rehydration
    async def _load_row(self, run_id: str, user_id: str) -> RunRow:
        if self.store is None:
            raise RunNotFoundError("run not found")
        row = await self.store.get_run(run_id)
        if row is None or row.user_id != user_id:
            raise RunNotFoundError("run not found")
        return row

    @staticmethod
    def _stored_ref(state: Mapping[str, Any], role: str) -> ModelRef | None:
        stored = (state.get("models") or {}).get(role)
        return ModelRef.from_state(stored) if stored else None

    async def _rehydrate(
        self, run_id: str, user_id: str, credentials: GuestCredentials | None
    ) -> RunHandle:
        row = await self._load_row(run_id, user_id)
        state = row.runtime_state or {}
        interrupt = state.get("interrupt") or {}
        if row.status != "awaiting_approval" or not interrupt.get("id"):
            raise RunConflictError("run is not waiting for approval")
        spec = self.spec_for(
            run_id=row.id,
            user_id=row.user_id,
            skill=row.skill,
            target=row.target,
            mode=cast(CredentialMode, row.mode),
            limits=LimitsIn.model_validate(state.get("limits") or {}),
            coordinator=self._stored_ref(state, "coordinator"),
            workers=self._stored_ref(state, "workers"),
        )
        handle = self._handle(
            spec,
            credentials,
            start_seq=int(state.get("last_seq") or 0),
            budget_state=state.get("budget") or {},
        )
        handle.normalizer.pending_interrupt = ev.PendingInterrupt(
            interrupt_id=str(interrupt["id"]),
            args=dict(interrupt.get("args") or {}),
            expires_at=datetime.fromisoformat(str(interrupt["expires_at"]).replace("Z", "+00:00")),
        )
        handle.normalizer.usage.tokens_in = int(state.get("tokens_in") or 0)
        handle.normalizer.usage.tokens_out = int(state.get("tokens_out") or 0)
        handle.state = "awaiting_approval"
        handle.resumed = True
        self.runs[run_id] = handle
        return handle

    async def _finalize_offline(
        self, run_id: str, user_id: str, status: str, draft: ev.Draft
    ) -> None:
        """Cancel a run that waits for approval in no container (e.g. it slept)."""
        row = await self._load_row(run_id, user_id)
        if row.status in TERMINAL_STATUSES:
            return
        sink = EventSink(
            run_id,
            Redactor(),
            store=self.store,
            start_seq=int(row.runtime_state.get("last_seq") or 0),
        )
        sink.emit(draft)
        await sink.close()
        await self._update(run_id, status=status, finished_at=utcnow())

    # ------------------------------------------------------------------ execution
    async def _execute(self, h: RunHandle, first: Any) -> None:
        status, code, detail = "failed", "internal_error", "-"
        heartbeat = asyncio.create_task(self._heartbeat(h))
        h.sink.start()
        try:
            if h.resumed:
                payload = await self._next_payload(h)
            else:
                started: dict[str, Any] = {} if h.attempt else {"started_at": utcnow()}
                await self._update(h.spec.run_id, status="running", **started)
                payload = first
            while await self._segment(h, payload):
                payload = await self._next_payload(h)
            status, code = await self._finish(h)
        except asyncio.CancelledError:
            # Swallowed on purpose: the task still has to report and clean up.
            current = asyncio.current_task()
            if current is not None:
                current.uncancel()
            if self.shutting_down:
                # The host stopped the service: nobody cancelled the run, and it can continue.
                code = "agent_restarted"
            else:
                status, code = "cancelled", ""
                h.sink.emit(ev.run_cancelled())
        except _ExpiredError:
            status, code = "expired", ""
            if h.normalizer.pending_interrupt is not None:
                h.sink.emit(
                    ev.hitl_resolved(h.normalizer.pending_interrupt.interrupt_id, "expired")
                )
            h.sink.emit(ev.run_expired())
        except LimitExceededError as exc:
            code = "limit_exceeded"
            log.warning("run stopped by limit %s", exc.reason, extra={"run_id": h.spec.run_id})
        except TimeoutError:
            code = "timeout"
        except Exception as exc:  # noqa: BLE001 - reported as a generic run.failed
            code = classify_error(exc)
            detail = f"{type(exc).__name__} {error_detail(exc)}"
            log.error(
                "run failed: %s (%s)",
                detail,
                code,
                extra={"run_id": h.spec.run_id},
            )
        finally:
            if status == "failed":
                h.sink.emit(ev.run_failed(code))
                h.failures.append(
                    {
                        "attempt": h.attempt,
                        "code": code,
                        "detail": detail,
                        "at": ev.utc_iso(utcnow()),
                        "last_seq": h.sink.last_seq,
                    }
                )
            await self._cleanup(h, heartbeat, status, code)

    @staticmethod
    def _absorb_auxiliary(h: RunHandle) -> None:
        """Model calls outside the event stream (context compaction) into the reported usage."""
        tokens_in, tokens_out, cost = h.budget.take_auxiliary()
        usage = h.normalizer.usage
        usage.tokens_in += tokens_in
        usage.tokens_out += tokens_out
        usage.cost += cost

    async def _cleanup(
        self, h: RunHandle, heartbeat: asyncio.Task[None], status: str, code: str
    ) -> None:
        heartbeat.cancel()
        h.state = status
        self._absorb_auxiliary(h)
        h.vault.clear()
        # Before closing: a failed run keeps the link to its trace too.
        trace_url = await h.tracing.url()
        if trace_url is not None and h.failures and status == "failed":
            h.failures[-1]["trace_url"] = trace_url
        await h.tracing.close()
        closer = getattr(h.bundle.context.search, "aclose", None)
        try:
            if closer is not None:
                await closer()
        except Exception as exc:  # noqa: BLE001
            log.warning("search client close failed: %s", type(exc).__name__)
        await h.sink.close()
        await self._save_files(h)
        # The secret copies used for redaction go away with the run.
        h.sink.redactor = Redactor()
        usage = h.normalizer.usage
        await self._update(
            h.spec.run_id,
            status=status,
            finished_at=utcnow(),
            error_code=code or None,
            tokens_in=usage.tokens_in,
            tokens_out=usage.tokens_out,
            cost_usd_estimate=round(usage.cost, 4),
            runtime_state=self._runtime_state(h, interrupt=False),
            **({"langsmith_url": trace_url} if trace_url is not None else {}),
        )
        h.done.set()

    async def _save_files(self, h: RunHandle) -> None:
        """Full notes of this attempt, also when it failed: checkpoints only last 7 days. Notes of
        a subagent that was still working are not in the graph state yet."""
        if self.store is None:
            return
        try:
            snapshot = await h.bundle.graph.aget_state(h.config())
            files = [
                (path, h.sink.redactor.redact_text(file_data_to_string(data))[:MAX_NOTE_CHARS])
                for path, data in (snapshot.values.get("files") or {}).items()
                if not path.startswith("/skills/")
            ]
            if files:
                await self.store.insert_files(h.spec.run_id, h.attempt, files)
        except Exception as exc:  # noqa: BLE001 - closing the run must go on
            log.error(
                "run_files insert failed: %s", type(exc).__name__, extra={"run_id": h.spec.run_id}
            )

    async def _heartbeat(self, h: RunHandle) -> None:
        while True:
            await asyncio.sleep(self.settings.heartbeat_s)
            h.sink.emit(ev.heartbeat())

    async def _segment(self, h: RunHandle, payload: Any) -> bool:
        """Stream until the graph ends or pauses. True when it paused for approval."""
        remaining = h.spec.limits.max_seconds * 1.25 - h.budget.elapsed()
        if remaining <= 0:
            raise TimeoutError
        config = h.config()
        root = h.tracing.next_root_id()
        if root is not None:
            config["callbacks"] = h.tracing.callbacks()
            config["run_id"] = uuid.UUID(root)
            config["run_name"] = f"atalaya:{h.spec.skill}"
        async with asyncio.timeout(remaining):
            with h.tracing.context():
                async for chunk in h.bundle.graph.astream(
                    payload,
                    config=config,
                    context=h.bundle.context,
                    stream_mode=STREAM_MODES,
                    subgraphs=True,
                ):
                    namespace, mode, data = cast(tuple[tuple[str, ...], str, Any], chunk)
                    h.sink.emit_all(h.normalizer.feed(namespace, mode, data))
        return h.normalizer.pending_interrupt is not None

    async def _next_payload(self, h: RunHandle) -> Command[Any]:
        interrupt = h.normalizer.pending_interrupt
        if interrupt is None:
            raise RuntimeError("no pending approval")
        h.budget.pause()
        h.state = "awaiting_approval"
        self._absorb_auxiliary(h)
        h.sink.flush_deltas()
        await h.sink.persist()
        if not h.resumed or h.decisions.empty():
            await self._update(
                h.spec.run_id,
                status="awaiting_approval",
                runtime_state=self._runtime_state(h, interrupt=True),
            )
        remaining = (interrupt.expires_at - utcnow()).total_seconds()
        if remaining <= 0:
            raise _ExpiredError
        try:
            decision = await asyncio.wait_for(h.decisions.get(), remaining)
        except TimeoutError:
            raise _ExpiredError from None
        h.budget.resume()
        h.state = "running"
        h.resumed = False
        h.normalizer.pending_interrupt = None
        h.sink.emit(ev.hitl_resolved(interrupt.interrupt_id, decision.kind))
        h.decision_record = {
            "decision": decision.kind,
            "comment": truncate(decision.comment, 1000) if decision.comment else None,
            "edited_outline": list(decision.edited_outline) if decision.edited_outline else None,
            "at": ev.utc_iso(utcnow()),
        }
        await self._update(h.spec.run_id, status="running")
        return Command(resume={"decisions": [self._langgraph_decision(decision, interrupt)]})

    @staticmethod
    def _langgraph_decision(decision: Decision, interrupt: ev.PendingInterrupt) -> dict[str, Any]:
        if decision.kind == "approve":
            return {"type": "approve"}
        if decision.kind == "edit":
            args = {**interrupt.args, "outline": list(decision.edited_outline or ())}
            return {
                "type": "edit",
                "edited_action": {"name": "submit_report_outline", "args": args},
            }
        message = (
            REJECT_MESSAGE.format(comment=decision.comment.strip())
            if decision.comment and decision.comment.strip()
            else REJECT_DEFAULT
        )
        return {"type": "reject", "message": message}

    async def _finish(self, h: RunHandle) -> tuple[str, str]:
        snapshot = await h.bundle.graph.aget_state(h.config())
        report = snapshot.values.get("report")
        if not report:
            spent = getattr(h.bundle.context.search, "exhausted", False)
            return "failed", "search_unavailable" if spent else "no_report"
        if self.store is not None:
            redactor = h.sink.redactor
            await self.store.insert_report(
                run_id=h.spec.run_id,
                user_id=h.spec.user_id,
                report_id=h.report_id,
                title=truncate(redactor.redact_text(str(report["title"])), 300),
                content_md=redactor.redact_text(str(report["markdown"]))[:190_000],
                sources=[
                    {
                        "id": f"S{s.get('n')}",
                        "url": s.get("url"),
                        "title": s.get("title"),
                        "retrieved_at": s.get("retrieved_at"),
                    }
                    for s in report.get("sources") or []
                ],
                confidence={},
                decision=h.decision_record,
            )
        self._absorb_auxiliary(h)
        duration_ms = int((self.clock() - h.started) * 1000)
        url = await h.tracing.url()
        if url is not None:
            await self._update(h.spec.run_id, langsmith_url=url)
        h.sink.emit(ev.run_completed(duration_ms, h.normalizer.usage.as_payload(), url))
        return "completed", ""

    # ------------------------------------------------------------------ persistence
    def _runtime_state(self, h: RunHandle, *, interrupt: bool) -> dict[str, Any]:
        state: dict[str, Any] = {
            "budget": h.budget.snapshot(),
            "last_seq": h.sink.last_seq,
            "models": {
                "coordinator": ModelRef.to_state(
                    h.spec.coordinator_ref or ModelRef("moonshot", h.spec.coordinator_model)
                ),
                "workers": ModelRef.to_state(
                    h.spec.worker_ref or ModelRef("moonshot", h.spec.worker_model)
                ),
            },
            "limits": dict(h.spec.limit_overrides),
            "tokens_in": h.normalizer.usage.tokens_in,
            "tokens_out": h.normalizer.usage.tokens_out,
            "cost_usd": h.normalizer.usage.cost,
            "agent_seq": h.normalizer.agent_seq,
            "attempt": h.attempt,
            "resume_seq": h.resume_seq,
            "failures": h.failures,
        }
        pending = h.normalizer.pending_interrupt
        if interrupt and pending is not None:
            state["interrupt"] = {
                "id": pending.interrupt_id,
                "expires_at": ev.utc_iso(pending.expires_at),
                # Outline proposed by the model (needed to rebuild an "edit" decision).
                "args": h.sink.redactor.redact(
                    {k: pending.args.get(k) for k in ("outline", "key_findings", "open_questions")}
                ),
            }
        return state

    async def _update(self, run_id: str, **fields: Any) -> None:
        if self.store is None:
            return
        try:
            await self.store.update_run(run_id, **fields)
        except Exception as exc:  # noqa: BLE001 - the stream must go on; logged without detail
            log.error("runs update failed: %s", type(exc).__name__, extra={"run_id": run_id})
