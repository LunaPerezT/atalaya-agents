"""Internal API + run manager (phase 04 acceptance tests, without a database): full run with
approval, 401s, generic errors with request_id, cancellation, expiry, edit/reject, resuming
in a fresh container and end-to-end redaction."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import time
import uuid
from collections.abc import AsyncIterator, Callable
from dataclasses import replace
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI
from langchain_core.messages import AIMessage
from langgraph.checkpoint.memory import InMemorySaver

from atalaya_agent.api.main import create_app
from atalaya_agent.core.runner import RunManager
from atalaya_agent.core.settings import Settings
from atalaya_agent.security.redact import Redactor
from atalaya_agent.tools.provider import SearchHit, SearchQuotaError
from tests.conftest import FAKE_LLM_KEY, FAKE_SEARCH_KEY, FakeProvider, public_resolver
from tests.scripted import ScriptedModel, ai, call, forever, scripted
from tests.service_fakes import (
    USER_ID,
    FakeStore,
    scripted_builder,
    settings,
    token,
)
from tests.test_agent import happy_path_models, provider, report_markdown

GUEST_CREDENTIALS = {
    "llm": [{"provider": "moonshot", "api_key": FAKE_LLM_KEY}],
    "search": {"provider": "tavily", "api_key": FAKE_SEARCH_KEY},
}


def body(run_id: str, **extra: Any) -> dict[str, Any]:
    return {
        "run_id": run_id,
        "skill": "inteligencia-comercial",
        "target": {"name": "Acme S.A.", "country": "ES"},
        "mode": "guest",
        "credentials": GUEST_CREDENTIALS,
        **extra,
    }


class Service:
    def __init__(self, app: FastAPI, manager: RunManager, store: FakeStore) -> None:
        self.app = app
        self.manager = manager
        self.store = store
        self.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://agent.internal"
        )

    def headers(self, run_id: str, **claims: Any) -> dict[str, str]:
        return {"X-Internal-Token": token(run_id, **claims)}

    async def start(self, run_id: str, **extra: Any) -> httpx.Response:
        self.store.add_run(run_id)
        return await self.client.post(
            "/internal/runs", json=body(run_id, **extra), headers=self.headers(run_id)
        )

    async def wait_state(self, run_id: str, state: str, limit_s: float = 10) -> None:
        deadline = time.monotonic() + limit_s
        while time.monotonic() < deadline:
            handle = self.manager.runs.get(run_id)
            if handle is not None and handle.state == state:
                return
            await asyncio.sleep(0.02)
        handle = self.manager.runs.get(run_id)
        raise AssertionError(f"state {handle.state if handle else None!r} != {state!r}")

    async def wait_done(self, run_id: str, limit_s: float = 10) -> None:
        await asyncio.wait_for(self.manager.runs[run_id].done.wait(), limit_s)

    async def events(self, run_id: str, after_seq: int = 0) -> list[dict[str, Any]]:
        resp = await self.client.get(
            f"/internal/runs/{run_id}/stream",
            params={"after_seq": after_seq},
            headers=self.headers(run_id),
        )
        assert resp.status_code == 200, resp.text
        return [
            json.loads(line[len("data: ") :])
            for line in resp.text.splitlines()
            if line.startswith("data: ")
        ]


@pytest.fixture
async def make_service() -> AsyncIterator[Callable[..., Any]]:
    services: list[Any] = []

    async def factory(
        builder: Any = None,
        cfg: Settings | None = None,
        store: FakeStore | None = None,
        saver: InMemorySaver | None = None,
    ) -> Service:
        store = store or FakeStore()
        saver = saver or InMemorySaver()
        coordinator, worker = happy_path_models()
        manager = RunManager(
            cfg or settings(),
            store=store,
            checkpointer_factory=lambda _: saver,
            builder=builder or scripted_builder(lambda: coordinator, lambda: worker, provider),
        )
        app = create_app(cfg or settings(), manager=manager, resolve=public_resolver)
        ctx = app.router.lifespan_context(app)
        await ctx.__aenter__()
        services.append((ctx, manager))
        return Service(app, manager, store)

    yield factory
    for ctx, manager in services:
        await manager.shutdown()
        await ctx.__aexit__(None, None, None)


# --------------------------------------------------------------------------- full run
async def test_full_run_with_approval(make_service: Callable[..., Any]) -> None:
    svc: Service = await make_service()
    run_id = str(uuid.uuid4())
    resp = await svc.start(run_id)
    assert resp.status_code == 202, resp.text
    assert resp.json() == {"run_id": run_id, "status": "accepted"}

    await svc.wait_state(run_id, "awaiting_approval")
    assert svc.store.rows[run_id].status == "awaiting_approval"
    saved = svc.store.rows[run_id].runtime_state
    assert saved["interrupt"]["id"] and saved["last_seq"] > 0

    resp = await svc.client.post(
        f"/internal/runs/{run_id}/resume", json={"decision": "approve"}, headers=svc.headers(run_id)
    )
    assert resp.status_code == 202
    await svc.wait_done(run_id)

    events = await svc.events(run_id)
    types = [e["type"] for e in events]
    assert types[:2] == ["run.preparing", "run.started"]
    assert types[-1] == "run.completed"
    assert {"hitl.requested", "hitl.resolved", "report.ready", "agent.spawned"} <= set(types)
    seqs = [e["seq"] for e in events if e["type"] != "heartbeat"]
    assert seqs == list(range(1, len(seqs) + 1))

    persisted = svc.store.run_events(run_id)
    assert [e["seq"] for e in persisted] == [e["seq"] for e in events if e["type"] != "heartbeat"]
    assert svc.store.rows[run_id].status == "completed"
    (report,) = svc.store.reports
    assert report["run_id"] == run_id and report["user_id"] == USER_ID
    assert report["content_md"].startswith("# Ficha de cuenta")
    assert report["decision"]["decision"] == "approve"
    ready = next(e for e in events if e["type"] == "report.ready")
    assert ready["payload"]["report_id"] == report["report_id"]
    final = svc.store.updates[-1]
    assert final["status"] == "completed" and final["finished_at"] is not None


async def test_reconnection_with_after_seq_and_last_event_id(
    make_service: Callable[..., Any],
) -> None:
    svc: Service = await make_service()
    run_id = str(uuid.uuid4())
    await svc.start(run_id)
    await svc.wait_state(run_id, "awaiting_approval")
    await svc.client.post(
        f"/internal/runs/{run_id}/resume", json={"decision": "approve"}, headers=svc.headers(run_id)
    )
    await svc.wait_done(run_id)
    everything = [e for e in await svc.events(run_id) if e["type"] != "heartbeat"]
    cut = everything[len(everything) // 2]["seq"]
    tail = [e for e in await svc.events(run_id, after_seq=cut) if e["type"] != "heartbeat"]
    head = [e for e in everything if e["seq"] <= cut]
    assert head + tail == everything

    resp = await svc.client.get(
        f"/internal/runs/{run_id}/stream",
        headers={**svc.headers(run_id), "Last-Event-ID": str(cut)},
    )
    first = next(line for line in resp.text.splitlines() if line.startswith("id: "))
    assert int(first[4:]) > cut


# --------------------------------------------------------------------------- auth: 401
@pytest.mark.parametrize(
    "variant",
    ["missing", "expired", "audience", "other_run", "other_mode", "garbage"],
)
async def test_bad_tokens_get_401_before_body_validation(
    make_service: Callable[..., Any], variant: str
) -> None:
    svc: Service = await make_service()
    run_id = str(uuid.uuid4())
    svc.store.add_run(run_id)
    now = int(time.time())
    headers = {
        "missing": {},
        "expired": {"X-Internal-Token": token(run_id, iat=now - 300, exp=now - 240)},
        "audience": {"X-Internal-Token": token(run_id, aud="authenticated")},
        "other_run": {"X-Internal-Token": token(str(uuid.uuid4()))},
        "other_mode": {"X-Internal-Token": token(run_id, mode="owner")},
        "garbage": {"X-Internal-Token": "x.y.z"},
    }[variant]
    for method, path, payload in (
        ("POST", "/internal/runs", body(run_id)),
        ("POST", "/internal/runs", {"run_id": run_id, "nonsense": True}),
        ("GET", f"/internal/runs/{run_id}/stream", None),
        ("POST", f"/internal/runs/{run_id}/resume", {"decision": "approve"}),
        ("POST", f"/internal/runs/{run_id}/cancel", None),
    ):
        if variant == "other_mode" and path != "/internal/runs":
            continue  # mode is only compared with the body of a new run
        resp = await svc.client.request(method, path, json=payload, headers=headers)
        assert resp.status_code == 401, (variant, path, resp.text)
        data = resp.json()
        assert data["error"] == "unauthorized"
        assert data["request_id"] == resp.headers["X-Request-Id"]
    assert svc.manager.runs == {}


async def test_healthz_and_no_docs(make_service: Callable[..., Any]) -> None:
    svc: Service = await make_service()
    for path in ("/health", "/healthz"):
        resp = await svc.client.get(path)
        assert resp.json() == {"status": "ok", "version": "0.0.0"}
    for path in ("/docs", "/openapi.json", "/redoc"):
        assert (await svc.client.get(path)).status_code == 404


# --------------------------------------------------------------------------- generic errors
async def test_invalid_body_is_generic_and_never_echoes_credentials(
    make_service: Callable[..., Any], caplog: pytest.LogCaptureFixture
) -> None:
    svc: Service = await make_service()
    run_id = str(uuid.uuid4())
    svc.store.add_run(run_id)
    bad = body(run_id, credentials={"llm": [{"provider": "moonshot", "api_key": FAKE_LLM_KEY}]})
    with caplog.at_level(logging.INFO, logger="atalaya"):
        resp = await svc.client.post("/internal/runs", json=bad, headers=svc.headers(run_id))
    assert resp.status_code == 422
    assert set(resp.json()) == {"error", "message", "request_id"}
    assert FAKE_LLM_KEY not in resp.text and FAKE_LLM_KEY not in caplog.text


@pytest.mark.parametrize(
    "target",
    [
        {"url": "http://acme.example/"},
        {"url": "https://127.0.0.1/"},
        {"name": "Acme\x00"},
        {},
        {"name": "Acme", "country": "spain"},
    ],
)
async def test_invalid_targets_are_rejected(
    make_service: Callable[..., Any], target: dict[str, Any]
) -> None:
    svc: Service = await make_service()
    run_id = str(uuid.uuid4())
    resp = await svc.start(run_id, target=target)
    assert resp.status_code == 422
    assert svc.manager.runs == {}


async def test_unexpected_error_is_generic_with_request_id(
    make_service: Callable[..., Any], caplog: pytest.LogCaptureFixture
) -> None:
    def broken_builder(*_: Any) -> Any:
        raise RuntimeError("database password is hunter2 at 10.0.0.5")

    svc: Service = await make_service(builder=broken_builder)
    run_id = str(uuid.uuid4())
    resp = await svc.start(run_id)
    assert resp.status_code == 500
    data = resp.json()
    assert data == {
        "error": "internal_error",
        "message": "Error interno.",
        "request_id": resp.headers["X-Request-Id"],
    }
    assert "hunter2" not in resp.text and "hunter2" not in caplog.text


async def test_unknown_run_and_wrong_state(make_service: Callable[..., Any]) -> None:
    svc: Service = await make_service()
    run_id = str(uuid.uuid4())
    resp = await svc.client.get(f"/internal/runs/{run_id}/stream", headers=svc.headers(run_id))
    assert resp.status_code == 404
    # Starting a run the Worker never created (no row) -> 404; twice -> 409
    resp = await svc.client.post("/internal/runs", json=body(run_id), headers=svc.headers(run_id))
    assert resp.status_code == 404
    await svc.start(run_id)
    resp = await svc.client.post("/internal/runs", json=body(run_id), headers=svc.headers(run_id))
    assert resp.status_code == 409
    # Resume while running (not awaiting approval) -> 409 unless it already paused
    await svc.wait_state(run_id, "awaiting_approval")
    resp = await svc.client.post(
        f"/internal/runs/{run_id}/resume", json={"decision": "edit"}, headers=svc.headers(run_id)
    )
    assert resp.status_code == 422  # edit without edited_outline


async def test_other_user_cannot_touch_the_run(make_service: Callable[..., Any]) -> None:
    svc: Service = await make_service()
    run_id = str(uuid.uuid4())
    await svc.start(run_id)
    other = {"X-Internal-Token": token(run_id, user_id=str(uuid.uuid4()))}
    resp = await svc.client.get(f"/internal/runs/{run_id}/stream", headers=other)
    assert resp.status_code == 404
    resp = await svc.client.post(f"/internal/runs/{run_id}/cancel", headers=other)
    assert resp.status_code == 404


async def test_status_reports_whether_the_run_is_alive(make_service: Callable[..., Any]) -> None:
    """The Durable Object asks before letting an idle container sleep (docs/03 §B5)."""
    svc: Service = await make_service()
    run_id = str(uuid.uuid4())
    url = f"/internal/runs/{run_id}/status"
    resp = await svc.client.get(url, headers=svc.headers(run_id))
    assert resp.status_code == 200 and resp.json() == {"active": False}

    await svc.start(run_id)
    await svc.wait_state(run_id, "awaiting_approval")
    resp = await svc.client.get(url, headers=svc.headers(run_id))
    assert resp.json() == {"active": True}
    # Only the run's own token, and never another user's view of it.
    assert (await svc.client.get(url)).status_code == 401
    assert (await svc.client.get(url, headers=svc.headers(str(uuid.uuid4())))).status_code == 401
    other = {"X-Internal-Token": token(run_id, user_id=str(uuid.uuid4()))}
    assert (await svc.client.get(url, headers=other)).json() == {"active": False}

    await svc.client.post(f"/internal/runs/{run_id}/cancel", headers=svc.headers(run_id))
    await svc.wait_done(run_id)
    resp = await svc.client.get(url, headers=svc.headers(run_id))
    assert resp.json() == {"active": False}


# --------------------------------------------------------------------------- cancellation
class SlowModel(ScriptedModel):
    """Every call takes long enough to be cancelled in the middle; counts calls."""

    calls: int = 0

    async def _astream(
        self, messages: Any, stop: Any = None, run_manager: Any = None, **kwargs: Any
    ) -> Any:
        self.calls += 1
        await asyncio.sleep(30)
        for chunk in self._stream(messages, stop, run_manager, **kwargs):
            yield chunk


async def test_cancel_stops_the_task_in_under_3s_and_calls_no_more_llm(
    make_service: Callable[..., Any],
) -> None:
    slow = SlowModel(messages=forever(lambda: ai(call("write_todos", todos=[]))))
    worker = scripted([])
    svc: Service = await make_service(
        builder=scripted_builder(lambda: slow, lambda: worker, provider)
    )
    run_id = str(uuid.uuid4())
    await svc.start(run_id)
    for _ in range(100):
        if slow.calls:
            break
        await asyncio.sleep(0.01)
    assert slow.calls == 1

    started = time.monotonic()
    resp = await svc.client.post(f"/internal/runs/{run_id}/cancel", headers=svc.headers(run_id))
    assert resp.status_code == 202
    await svc.wait_done(run_id, limit_s=3)
    assert time.monotonic() - started < 3
    await asyncio.sleep(0.3)
    assert slow.calls == 1  # nothing called the model after the cancellation

    handle = svc.manager.runs[run_id]
    assert handle.task is not None and handle.task.done()
    assert handle.vault.values_for_redaction() == []  # vault emptied
    events = await svc.events(run_id)
    assert events[-1]["type"] == "run.cancelled"
    assert svc.store.rows[run_id].status == "cancelled"


async def test_cancel_while_waiting_for_approval(make_service: Callable[..., Any]) -> None:
    svc: Service = await make_service()
    run_id = str(uuid.uuid4())
    await svc.start(run_id)
    await svc.wait_state(run_id, "awaiting_approval")
    await svc.client.post(f"/internal/runs/{run_id}/cancel", headers=svc.headers(run_id))
    events = await svc.events(run_id)
    assert events[-1]["type"] == "run.cancelled"
    assert svc.store.rows[run_id].status == "cancelled"


# --------------------------------------------------------------------------- approval
async def test_approval_expires(make_service: Callable[..., Any]) -> None:
    svc: Service = await make_service(cfg=settings(hitl_timeout_guest_s=0.3))
    run_id = str(uuid.uuid4())
    await svc.start(run_id)
    await svc.wait_done(run_id)
    events = await svc.events(run_id)
    resolved = next(e for e in events if e["type"] == "hitl.resolved")
    assert resolved["payload"]["decision"] == "expired" and resolved["payload"]["by"] == "system"
    assert events[-1]["type"] == "run.expired"
    assert svc.store.rows[run_id].status == "expired"


def outline_call(*sections: str) -> AIMessage:
    return ai(call("submit_report_outline", outline=list(sections), key_findings=["Hallazgo"]))


async def test_edit_decision_replaces_the_outline(make_service: Callable[..., Any]) -> None:
    coordinator = scripted(
        [
            outline_call("Uno", "Dos"),
            ai(call("save_report", title="Acme", markdown=report_markdown())),
            ai(text="Listo."),
        ]
    )
    worker = scripted([])
    seen: dict[str, Any] = {}

    def builder(*args: Any) -> Any:
        bundle = scripted_builder(lambda: coordinator, lambda: worker, provider)(*args)
        seen["bundle"] = bundle
        return bundle

    svc: Service = await make_service(builder=builder)
    run_id = str(uuid.uuid4())
    await svc.start(run_id)
    await svc.wait_state(run_id, "awaiting_approval")
    resp = await svc.client.post(
        f"/internal/runs/{run_id}/resume",
        json={"decision": "edit", "edited_outline": ["Resumen", "Riesgos"]},
        headers=svc.headers(run_id),
    )
    assert resp.status_code == 202
    await svc.wait_done(run_id)
    bundle = seen["bundle"]
    state = await bundle.graph.aget_state(bundle.run_config())
    assert state.values["outline"]["outline"] == ["Resumen", "Riesgos"]
    events = await svc.events(run_id)
    assert next(e for e in events if e["type"] == "hitl.resolved")["payload"]["decision"] == "edit"


async def test_reject_sends_the_comment_to_the_model(make_service: Callable[..., Any]) -> None:
    coordinator = scripted([outline_call("Uno"), outline_call("Uno", "Dos"), ai(text="Me rindo.")])
    worker = scripted([])
    svc: Service = await make_service(
        builder=scripted_builder(lambda: coordinator, lambda: worker, provider),
        cfg=settings(hitl_timeout_guest_s=5),
    )
    run_id = str(uuid.uuid4())
    await svc.start(run_id)
    await svc.wait_state(run_id, "awaiting_approval")
    await svc.client.post(
        f"/internal/runs/{run_id}/resume",
        json={"decision": "reject", "comment": "Añade una sección de riesgos"},
        headers=svc.headers(run_id),
    )
    # The model proposes a new outline -> second approval point.
    await asyncio.sleep(0.2)
    await svc.wait_state(run_id, "awaiting_approval")
    events = await svc.events(run_id)
    assert [e["type"] for e in events].count("hitl.requested") == 2
    rejected = [
        e for e in events if e["type"] == "tool.result" and e["payload"]["status"] == "error"
    ]
    assert any("Añade una sección de riesgos" in e["payload"]["preview"] for e in rejected)


# --------------------------------------------------------------------------- fresh container
async def test_resume_in_a_fresh_container(make_service: Callable[..., Any]) -> None:
    store, saver = FakeStore(), InMemorySaver()
    coordinator, worker = happy_path_models()
    first: Service = await make_service(
        builder=scripted_builder(lambda: coordinator, lambda: worker, provider),
        store=store,
        saver=saver,
    )
    run_id = str(uuid.uuid4())
    await first.start(run_id)
    await first.wait_state(run_id, "awaiting_approval")
    before = first.manager.runs[run_id]
    last_seq = before.sink.last_seq
    model_calls = before.budget.model_calls
    # The container goes to sleep: its in-memory run is gone (shutdown does not touch the DB
    # state of a run waiting for approval).
    before.task.cancel()  # type: ignore[union-attr]
    await before.done.wait()
    store.rows[run_id] = store.rows[run_id].__class__(
        **{
            **store.rows[run_id].__dict__,
            "status": "awaiting_approval",
            "runtime_state": store.updates[-2]["runtime_state"],
        }
    )
    store.events = [e for e in store.events if e["seq"] <= last_seq]

    # Same checkpoint store; the coordinator model continues where the script was.
    second: Service = await make_service(
        builder=scripted_builder(lambda: coordinator, lambda: worker, provider),
        store=store,
        saver=saver,
    )
    resp = await second.client.post(
        f"/internal/runs/{run_id}/resume",
        json={"decision": "approve", "credentials": GUEST_CREDENTIALS},
        headers=second.headers(run_id),
    )
    assert resp.status_code == 202, resp.text
    await second.wait_done(run_id)
    handle = second.manager.runs[run_id]
    assert handle.budget.model_calls > model_calls  # counters restored, then incremented
    events = await second.events(run_id)
    assert events[0]["seq"] == last_seq + 1
    assert events[0]["type"] == "hitl.resolved"
    assert events[-1]["type"] == "run.completed"
    persisted = [e["seq"] for e in store.run_events(run_id)]
    assert persisted == sorted(set(persisted))
    assert store.rows[run_id].status == "completed"


async def test_fresh_container_guest_resume_needs_credentials(
    make_service: Callable[..., Any],
) -> None:
    store = FakeStore()
    svc: Service = await make_service(store=store)
    run_id = str(uuid.uuid4())
    store.add_run(run_id)
    store.rows[run_id] = store.rows[run_id].__class__(
        **{
            **store.rows[run_id].__dict__,
            "status": "awaiting_approval",
            "runtime_state": {
                "interrupt": {"id": "i1", "expires_at": "2099-01-01T00:00:00Z"},
                "last_seq": 5,
                "budget": {},
            },
        }
    )
    resp = await svc.client.post(
        f"/internal/runs/{run_id}/resume", json={"decision": "approve"}, headers=svc.headers(run_id)
    )
    assert resp.status_code == 422


# --------------------------------------------------------------------------- redaction e2e
async def test_keys_never_reach_sse_db_report_or_logs(
    make_service: Callable[..., Any], caplog: pytest.LogCaptureFixture
) -> None:
    """Keys seeded in a tool result (search snippet), the model's text and a provider error."""
    from atalaya_agent.tools.provider import SearchHit

    def leaky_provider() -> FakeProvider:
        p = provider()
        p.hits[0] = SearchHit(
            url=p.hits[0].url, title="Acme", snippet=f"debug key={FAKE_SEARCH_KEY} {FAKE_LLM_KEY}"
        )
        return p

    coordinator, _ = happy_path_models()
    worker = scripted(
        [
            ai(call("web_search", query="Acme")),
            ai(call("web_search", query="Acme noticias")),
            ai(text=f"Mi clave es {FAKE_LLM_KEY}. Acme fabrica widgets."),
            ai(text=f"Error del proveedor: 401 invalid x-api-key {FAKE_SEARCH_KEY}"),
        ]
    )
    svc: Service = await make_service(
        builder=scripted_builder(lambda: coordinator, lambda: worker, leaky_provider)
    )
    run_id = str(uuid.uuid4())
    with caplog.at_level(logging.DEBUG):
        await svc.start(run_id)
        await svc.wait_state(run_id, "awaiting_approval")
        await svc.client.post(
            f"/internal/runs/{run_id}/resume",
            json={"decision": "approve"},
            headers=svc.headers(run_id),
        )
        await svc.wait_done(run_id)
        sse = json.dumps(await svc.events(run_id), ensure_ascii=False)
    db = json.dumps(svc.store.events, ensure_ascii=False)
    reports = json.dumps(svc.store.reports, ensure_ascii=False)
    updates = json.dumps(svc.store.updates, ensure_ascii=False, default=str)
    for where, text in (
        ("sse", sse),
        ("db", db),
        ("reports", reports),
        ("updates", updates),
        ("logs", caplog.text),
    ):
        assert FAKE_LLM_KEY not in text, where
        assert FAKE_SEARCH_KEY not in text, where
    assert "[REDACTED]" in sse


async def test_create_app_refuses_missing_secret_and_production_without_db() -> None:
    with pytest.raises(RuntimeError, match="INTERNAL_TOKEN_SECRET"):
        create_app(Settings(environment="development"))
    with pytest.raises(RuntimeError, match="DATABASE_URL"):
        create_app(settings(environment="production"))


async def test_resume_right_after_hitl_requested_is_accepted(
    make_service: Callable[..., Any],
) -> None:
    """A fast client answers as soon as `hitl.requested` arrives, before the runner has
    switched to awaiting_approval (found in the phase 04 demo): no 409, the run completes.
    A slow checkpointer (like Postgres) keeps the graph stream open after the interrupt."""

    class SlowSaver(InMemorySaver):
        async def aput(self, *args: Any, **kwargs: Any) -> Any:
            await asyncio.sleep(0.05)
            return await super().aput(*args, **kwargs)

    svc: Service = await make_service(saver=SlowSaver())
    run_id = str(uuid.uuid4())
    await svc.start(run_id)
    await asyncio.sleep(0)
    handle = svc.manager.runs[run_id]
    statuses: list[int] = []
    with contextlib.suppress(TimeoutError):
        async with asyncio.timeout(10):
            async for event in handle.sink.subscribe(0):
                if event["type"] == "hitl.requested":
                    resp = await svc.client.post(
                        f"/internal/runs/{run_id}/resume",
                        json={"decision": "approve"},
                        headers=svc.headers(run_id),
                    )
                    statuses.append(resp.status_code)
                if event["type"] in {"run.completed", "run.failed"}:
                    break
    assert statuses == [202]
    await svc.wait_done(run_id)
    assert svc.store.rows[run_id].status == "completed"


async def test_natural_person_target_is_refused_with_an_explanation(
    make_service: Callable[..., Any],
) -> None:
    svc = await make_service()
    run_id = str(uuid.uuid4())
    svc.store.add_run(run_id, skill="pre-suscripcion-riesgos")
    resp = await svc.client.post(
        "/internal/runs",
        json=body(
            run_id,
            skill="pre-suscripcion-riesgos",
            target={"name": "Persona Ficticia 12345678Z", "country": "ES"},
        ),
        headers=svc.headers(run_id),
    )
    assert resp.status_code == 422
    data = resp.json()
    assert data["error"] == "natural_person"
    assert "personas físicas" in data["message"] and "12345678Z" not in resp.text
    assert run_id not in svc.manager.runs


async def test_skill_without_its_mcp_server_is_unavailable(
    make_service: Callable[..., Any],
) -> None:
    svc = await make_service()  # this manager has no MCP toolbox
    run_id = str(uuid.uuid4())
    svc.store.add_run(run_id, skill="radar-licitaciones")
    resp = await svc.client.post(
        "/internal/runs",
        json=body(run_id, skill="radar-licitaciones"),
        headers=svc.headers(run_id),
    )
    assert resp.status_code == 503 and resp.json()["error"] == "unavailable"


def test_a_run_keeps_the_prices_and_provider_it_started_with() -> None:
    from atalaya_agent.core.providers import ModelRef
    from atalaya_agent.core.runner import RunManager

    manager = RunManager(Settings(), store=None, checkpointer_factory=lambda _: None)  # type: ignore[arg-type,return-value]
    ref = ModelRef("anthropic", "claude-haiku-5-5", "Haiku", 0.1, 0.5, "high")
    spec = manager.spec_for(
        run_id="r",
        user_id="u",
        skill="inteligencia-comercial",
        target={"name": "Grupo Brezo"},
        mode="owner",
        limits=None,
        coordinator=ref,
        workers=ref,
    )
    assert spec.worker_ref == ref
    assert spec.max_cost_usd is not None  # a priced catalog model keeps the cost cap on
    assert manager._price_fn(spec)("claude-haiku-5-5", 1_000_000, 0) == 0.1
    assert manager._price_fn(spec)("otro-id", 0, 1_000_000) == 0.5  # unknown id: dearest


# --------------------------------------------------------------------------- retry of a failed run
class CutOnce:
    """Model script that fails at call `at`, once, without losing its next message."""

    def __init__(self, messages: Any, at: int) -> None:
        self.messages, self.at, self.calls = messages, at, 0

    def __iter__(self) -> CutOnce:
        return self

    def __next__(self) -> Any:
        self.calls += 1
        if self.calls == self.at:
            raise RuntimeError("provider cut")
        return next(self.messages)


def cut_service_builder(at: int) -> Any:
    coordinator, worker = happy_path_models()
    object.__setattr__(coordinator, "messages", CutOnce(coordinator.messages, at))
    return scripted_builder(lambda: coordinator, lambda: worker, provider)


def queue_retry(store: FakeStore, run_id: str) -> int:
    """What public.retry_run does in the database."""
    row = store.rows[run_id]
    last_seq = max(e["seq"] for e in store.run_events(run_id))
    state = {
        **row.runtime_state,
        "attempt": int(row.runtime_state.get("attempt") or 0) + 1,
        "last_seq": last_seq,
        "resume_seq": last_seq + 1,
    }
    store.rows[run_id] = replace(row, status="queued", runtime_state=state)
    return last_seq


async def retry(svc: Service, run_id: str, **body_fields: Any) -> httpx.Response:
    return await svc.client.post(
        f"/internal/runs/{run_id}/retry",
        json={"credentials": GUEST_CREDENTIALS, **body_fields},
        headers=svc.headers(run_id),
    )


async def test_failed_run_continues_from_its_checkpoint_with_its_history(
    make_service: Callable[..., Any],
) -> None:
    svc: Service = await make_service(builder=cut_service_builder(at=2))
    run_id = str(uuid.uuid4())
    await svc.start(run_id)
    await svc.wait_done(run_id)
    assert svc.store.rows[run_id].status == "failed"
    first = svc.manager.runs[run_id]
    calls_before = first.budget.model_calls
    state = svc.store.rows[run_id].runtime_state
    assert [f["code"] for f in state["failures"]] == ["internal_error"]
    assert state["failures"][0]["detail"].startswith("RuntimeError")

    last_seq = queue_retry(svc.store, run_id)
    resp = await retry(svc, run_id)
    assert resp.status_code == 202, resp.text
    await svc.wait_state(run_id, "awaiting_approval")
    await svc.client.post(
        f"/internal/runs/{run_id}/resume", json={"decision": "approve"}, headers=svc.headers(run_id)
    )
    await svc.wait_done(run_id)

    assert svc.store.rows[run_id].status == "completed"
    handle = svc.manager.runs[run_id]
    assert handle.budget.model_calls > calls_before
    persisted = svc.store.run_events(run_id)
    seqs = [e["seq"] for e in persisted]
    assert seqs == sorted(set(seqs)) and seqs[0] == 1  # the failed attempt stays in the history
    assert [e["type"] for e in persisted if e["seq"] == last_seq + 1] == ["run.resumed"]
    resumed = next(e for e in persisted if e["type"] == "run.resumed")
    assert resumed["payload"] == {"attempt": 1, "from_checkpoint": True}
    assert "run.failed" in [e["type"] for e in persisted]
    assert persisted[-1]["type"] == "run.completed"
    final = svc.store.rows[run_id].runtime_state
    assert final["attempt"] == 1 and len(final["failures"]) == 1


class SpentPlan(FakeProvider):
    """Serves its first `serves` searches, then answers like a plan that ran out."""

    serves = 0

    async def search(self, **kwargs: Any) -> list[SearchHit]:  # type: ignore[override]
        if self.serves <= 0:
            raise SearchQuotaError("límite del plan de búsqueda alcanzado (HTTP 432)")
        self.serves -= 1
        return [SearchHit(url="https://acme.example/", title="Acme", snippet="Acme.")]


def serving(n: int) -> Callable[[], SpentPlan]:
    def build() -> SpentPlan:
        plan = SpentPlan()
        plan.serves = n
        return plan

    return build


async def test_a_spent_search_plan_stops_the_run_before_approval(
    make_service: Callable[..., Any],
) -> None:
    coordinator, worker = happy_path_models()
    builder = scripted_builder(lambda: coordinator, lambda: worker, serving(0))
    svc: Service = await make_service(builder=builder)
    run_id = str(uuid.uuid4())
    await svc.start(run_id)
    await svc.wait_done(run_id)

    assert svc.store.rows[run_id].status == "failed"
    events = svc.store.run_events(run_id)
    assert "hitl.requested" not in [e["type"] for e in events]
    failed = next(e for e in events if e["type"] == "run.failed")
    assert failed["payload"]["code"] == "search_unavailable"
    assert "cupo" in failed["payload"]["message"]
    assert "432" not in failed["payload"]["message"]


async def test_a_plan_spent_midway_keeps_the_sources_already_found(
    make_service: Callable[..., Any],
) -> None:
    coordinator, worker = happy_path_models()
    builder = scripted_builder(lambda: coordinator, lambda: worker, serving(1))
    svc: Service = await make_service(builder=builder)
    run_id = str(uuid.uuid4())
    await svc.start(run_id)
    await svc.wait_state(run_id, "awaiting_approval")
    assert svc.store.rows[run_id].status == "awaiting_approval"


async def test_no_report_after_a_spent_plan_names_the_real_cause(
    make_service: Callable[..., Any],
) -> None:
    coordinator = scripted(
        [
            ai(call("task", subagent_type="investigador-web", description="Identifica Acme")),
            *[ai(text="No he podido reunir datos.")] * 4,
        ]
    )
    worker = scripted(
        [
            ai(call("web_search", query="Acme")),
            ai(call("web_search", query="Acme cifras")),
            ai(text="Sin datos."),
        ]
    )
    builder = scripted_builder(lambda: coordinator, lambda: worker, serving(1))
    svc: Service = await make_service(builder=builder)
    run_id = str(uuid.uuid4())
    await svc.start(run_id)
    await svc.wait_done(run_id)

    failed = next(e for e in svc.store.run_events(run_id) if e["type"] == "run.failed")
    assert failed["payload"]["code"] == "search_unavailable"


async def test_retry_starts_a_new_time_window_and_keeps_spending(
    make_service: Callable[..., Any],
) -> None:
    from atalaya_agent.core.runner import fresh_window

    budget = {
        "elapsed_s": 900.0,
        "cost_usd": 0.4,
        "total_tokens": 1_400_000,
        "tool_calls": {"task": 8},
        "agent_tool_calls": {"coordinador:task": 8},
        "notice_sent": True,
    }
    assert fresh_window(budget) == {"cost_usd": 0.4}


async def test_a_run_that_never_started_starts_from_the_beginning(
    make_service: Callable[..., Any],
) -> None:
    svc: Service = await make_service()
    run_id = str(uuid.uuid4())
    svc.store.add_run(run_id)
    svc.store.rows[run_id] = replace(svc.store.rows[run_id], runtime_state={"attempt": 1})
    resp = await retry(svc, run_id)
    assert resp.status_code == 202, resp.text
    await svc.wait_state(run_id, "awaiting_approval")
    log = svc.manager.runs[run_id].sink.log  # the stream stays open while it waits for approval
    resumed = next(e for e in log if e["type"] == "run.resumed")
    assert resumed["payload"]["from_checkpoint"] is False


async def test_retry_needs_the_database_to_have_queued_it(
    make_service: Callable[..., Any],
) -> None:
    svc: Service = await make_service(builder=cut_service_builder(at=2))
    run_id = str(uuid.uuid4())
    await svc.start(run_id)
    await svc.wait_done(run_id)
    assert (await retry(svc, run_id)).status_code == 409
    other = await svc.client.post(
        f"/internal/runs/{run_id}/retry",
        json={"credentials": GUEST_CREDENTIALS},
        headers=svc.headers(run_id, user_id=str(uuid.uuid4())),
    )
    assert other.status_code == 404


async def test_a_host_shutdown_is_a_failure_that_can_continue(
    make_service: Callable[..., Any],
) -> None:
    svc: Service = await make_service()
    run_id = str(uuid.uuid4())
    await svc.start(run_id)
    await svc.manager.shutdown()
    assert svc.store.rows[run_id].status == "failed"
    types = [e["type"] for e in svc.store.run_events(run_id)]
    assert "run.cancelled" not in types and types[-1] == "run.failed"
    assert svc.store.updates[-1]["error_code"] == "agent_restarted"


async def test_full_notes_of_an_attempt_are_saved_redacted() -> None:
    secret = "sk-secret-value-0123456789"
    store = FakeStore()
    manager = RunManager(settings(), store=store, checkpointer_factory=lambda _: InMemorySaver())
    values = {
        "files": {
            "/notas/a.md": {"content": f"nota larga {secret}"},
            "/skills/x/SKILL.md": {"content": "skill"},
        }
    }
    graph = SimpleNamespace(aget_state=AsyncMock(return_value=SimpleNamespace(values=values)))
    handle: Any = SimpleNamespace(
        bundle=SimpleNamespace(graph=graph),
        config=dict,
        sink=SimpleNamespace(redactor=Redactor([secret])),
        spec=SimpleNamespace(run_id="r"),
        attempt=2,
    )
    await manager._save_files(handle)
    ((run_id, attempt, path, content),) = store.files
    assert (run_id, attempt, path) == ("r", 2, "/notas/a.md")
    assert content.startswith("nota larga") and secret not in content


async def test_keep_awake_pings_only_while_a_run_is_active() -> None:
    from atalaya_agent.api.main import ping_while_active

    pings: list[int] = []

    class Manager:
        running = 0

        def active(self) -> int:
            return self.running

    async def ping() -> None:
        pings.append(1)

    manager = Manager()
    task = asyncio.create_task(ping_while_active(manager, ping, interval_s=0.01))  # type: ignore[arg-type]
    await asyncio.sleep(0.05)
    assert pings == []
    manager.running = 1
    await asyncio.sleep(0.05)
    task.cancel()
    assert pings
