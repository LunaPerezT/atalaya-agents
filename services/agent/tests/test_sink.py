"""Event sink (docs/02 §5.3, §5.5): numbering, delta coalescing, reconnection with after_seq,
heartbeats, persistence batches and redaction before anything leaves the agent."""

from __future__ import annotations

import asyncio
import json
import logging
import uuid
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any

import pytest

from atalaya_agent.events import normalizer as n
from atalaya_agent.events.sink import EventSink
from atalaya_agent.security.redact import Redactor
from tests.conftest import FAKE_LLM_KEY, FAKE_SEARCH_KEY

RUN_ID = str(uuid.uuid4())
AGENT = {"id": "coordinator", "name": "coordinador", "path": ["coordinator"]}


@dataclass
class FakeStore:
    batches: list[list[dict[str, Any]]] = field(default_factory=list)
    fail: int = 0

    async def insert_events(self, run_id: str, events: Sequence[dict[str, Any]]) -> None:
        assert run_id == RUN_ID
        if self.fail:
            self.fail -= 1
            raise ConnectionError("db down")
        self.batches.append(list(events))

    @property
    def events(self) -> list[dict[str, Any]]:
        return [e for batch in self.batches for e in batch]


class Clock:
    def __init__(self) -> None:
        self.t = 0.0

    def __call__(self) -> float:
        return self.t


def delta(text: str, msg: str = "m1", kind: str = "llm.text.delta") -> n.Draft:
    return n.Draft(kind, {"message_id": msg, "text": text}, AGENT)


def note(text: str) -> n.Draft:
    return n.Draft("progress.note", {"text": text}, AGENT)


def sink(**kwargs: Any) -> EventSink:
    return EventSink(RUN_ID, kwargs.pop("redactor", Redactor()), **kwargs)


def test_seq_starts_after_start_seq_and_has_no_gaps() -> None:
    s = sink(start_seq=41)
    s.emit_all([note("a"), note("b"), n.heartbeat(), note("c")])
    # The heartbeat reuses the last seq: it never advances the counter.
    assert [e["seq"] for e in s.log] == [42, 43, 43, 44]
    assert s.last_seq == 44
    assert all(e["run_id"] == RUN_ID and e["v"] == 1 for e in s.log)
    assert s.log[0]["ts"].endswith("Z")


def test_deltas_are_coalesced_before_numbering() -> None:
    clock = Clock()
    s = sink(clock=clock, coalesce_s=0.4)
    for piece in "Hola, mundo":
        s.emit(delta(piece))
    assert s.log == []  # still inside the window
    clock.t = 0.5
    s.flush_deltas(older_than=0.4)
    assert [(e["type"], e["payload"]["text"]) for e in s.log] == [("llm.text.delta", "Hola, mundo")]


def test_other_events_flush_pending_deltas_first() -> None:
    s = sink(coalesce_s=10)
    s.emit(delta("Pien", kind="llm.reasoning.delta"))
    s.emit(delta("so", kind="llm.reasoning.delta"))
    s.emit(delta("Texto", msg="m2"))
    s.emit(note("nota"))
    assert [e["type"] for e in s.log] == ["llm.reasoning.delta", "llm.text.delta", "progress.note"]
    assert s.log[0]["payload"]["text"] == "Pienso"


def test_long_deltas_are_split_not_truncated() -> None:
    s = sink(coalesce_s=10, max_delta_chars=100)
    text = "x" * 250
    for i in range(0, 250, 10):
        s.emit(delta(text[i : i + 10]))
    s.flush_deltas()
    assert "".join(e["payload"]["text"] for e in s.log) == text
    assert all(len(e["payload"]["text"]) <= 100 for e in s.log)


async def test_reconnection_with_after_seq_has_no_gaps_or_duplicates() -> None:
    s = sink(coalesce_s=0.01)
    s.start()
    received: list[int] = []

    async def producer() -> None:
        for i in range(200):
            s.emit(note(f"n{i}") if i % 3 else delta(f"t{i}", msg=f"m{i % 5}"))
            if i % 10 == 0:
                s.emit(n.heartbeat())
            await asyncio.sleep(0)
        s.emit(n.run_cancelled())
        await s.close()

    async def first_connection() -> None:
        async for event in s.subscribe(0):
            if event["type"] != "heartbeat":
                received.append(event["seq"])
            if len(received) == 60:
                return  # the browser drops the connection mid-run

    task = asyncio.create_task(producer())
    await first_connection()
    await asyncio.sleep(0.02)
    async for event in s.subscribe(after_seq=received[-1]):
        if event["type"] != "heartbeat":
            received.append(event["seq"])
    await task

    # Every non-heartbeat event exactly once, in order (heartbeats only repeat the last seq).
    assert received == sorted(received)
    assert sorted(set(received)) == [e["seq"] for e in s.log if e["type"] != "heartbeat"]
    assert s.log[-1]["type"] == "run.cancelled"


async def test_subscription_ends_when_sink_closes() -> None:
    s = sink()
    s.emit(note("a"))
    await s.close()
    got = [e async for e in s.subscribe(0)]
    assert [e["type"] for e in got] == ["progress.note"]
    s.emit(note("after close"))
    assert len(s.log) == 1


async def test_events_are_persisted_in_batches_without_heartbeats() -> None:
    store = FakeStore()
    clock = Clock()
    s = sink(store=store, clock=clock, batch_size=50, batch_interval_s=0.25)
    for i in range(120):
        s.emit(note(f"n{i}"))
    s.emit(n.heartbeat())
    await s.persist()
    await s.close()
    assert [e["seq"] for e in store.events] == list(range(1, 121))
    assert all(e["type"] != "heartbeat" for e in store.events)


async def test_background_loop_persists_and_flushes() -> None:
    store = FakeStore()
    s = sink(store=store, coalesce_s=0.05, batch_interval_s=0.05)
    s.start()
    s.emit(delta("hola"))
    await asyncio.sleep(0.3)
    assert [e["type"] for e in store.events] == ["llm.text.delta"]
    await s.close()


async def test_failed_batch_is_retried(caplog: pytest.LogCaptureFixture) -> None:
    store = FakeStore(fail=1)
    s = sink(store=store)
    s.emit(note("a"))
    await s.persist()
    assert store.events == []
    await s.persist()
    assert [e["payload"]["text"] for e in store.events] == ["a"]
    assert "db down" not in caplog.text  # only the exception type is logged


def test_invalid_event_is_dropped_and_logged_without_content(
    caplog: pytest.LogCaptureFixture,
) -> None:
    s = sink()
    with caplog.at_level(logging.WARNING):
        s.emit(
            n.Draft(
                "source.registered",
                {
                    "source_id": "S1",
                    "url": "javascript:alert('SECRET-PAYLOAD')",
                    "title": "x",
                    "domain": "x",
                    "retrieved_at": "2026-11-01T00:00:00Z",
                },
                AGENT,
            )
        )
    assert s.log == [] and s.dropped == 1 and s.last_seq == 0
    assert "SECRET-PAYLOAD" not in caplog.text


def test_bounded_fields_are_clipped_to_the_schema() -> None:
    s = sink()
    s.emit(
        n.Draft(
            "tool.result",
            {
                "call_id": "c1",
                "status": "ok",
                "summary": "s" * 900,
                "preview": "p" * 9000,
                "size_bytes": 9000,
                "duration_ms": 1,
            },
            AGENT,
        )
    )
    s.emit(
        n.Draft(
            "tool.called",
            {
                "call_id": "c2",
                "tool": "write_file",
                "kind": "builtin",
                "args": {"content": "c" * 5000, "items": list(range(100))},
            },
            AGENT,
        )
    )
    result, called = s.log
    assert len(result["payload"]["summary"]) <= 500
    assert len(result["payload"]["preview"]) <= 2000
    assert len(called["payload"]["args"]["content"]) <= 500
    assert len(called["payload"]["args"]["items"]) == 20


# --------------------------------------------------------------------------- redaction e2e
async def test_seeded_secrets_never_reach_sse_db_or_logs(caplog: pytest.LogCaptureFixture) -> None:
    """Keys seeded in a provider error, a tool result and the model text (docs/02 §5.3)."""
    store = FakeStore()
    redactor = Redactor([FAKE_LLM_KEY, FAKE_SEARCH_KEY])
    s = sink(store=store, redactor=redactor, coalesce_s=10)
    norm = n.StreamNormalizer(run_id=RUN_ID, report_id="r1", hitl_timeout_s=60)
    chunks: list[tuple[tuple[str, ...], str, Any]] = [
        # Model text echoing a key, split across chunks so no single chunk holds all of it.
        (
            (),
            "messages",
            [
                {
                    "type": "AIMessageChunk",
                    "id": "m1",
                    "content": f"La clave es {FAKE_LLM_KEY[:15]}",
                },
                {},
            ],
        ),
        (
            (),
            "messages",
            [
                {
                    "type": "AIMessageChunk",
                    "id": "m1",
                    "content": f"{FAKE_LLM_KEY[15:]} y tvly-otra-clave-falsa-fuera-de-la-boveda",
                },
                {},
            ],
        ),
        (
            (),
            "updates",
            {
                "model": {
                    "messages": [
                        {
                            "type": "ai",
                            "id": "m1",
                            "content": "",
                            "tool_calls": [
                                {
                                    "name": "web_search",
                                    "id": "c1",
                                    "args": {"query": f"Acme {FAKE_SEARCH_KEY}"},
                                }
                            ],
                        }
                    ]
                }
            },
        ),
        # Tool result carrying a provider error that repeats the key and an auth header.
        (
            (),
            "updates",
            {
                "tools": {
                    "messages": [
                        {
                            "type": "tool",
                            "tool_call_id": "c1",
                            "status": "error",
                            "content": f"401 Unauthorized: invalid api_key={FAKE_SEARCH_KEY} "
                            f"Authorization: Bearer {FAKE_LLM_KEY}",
                        }
                    ]
                }
            },
        ),
    ]
    with caplog.at_level(logging.DEBUG):
        for ns, mode, data in chunks:
            s.emit_all(norm.feed(ns, mode, data))
        s.emit(n.run_failed(f"provider_error {FAKE_LLM_KEY}"))
        await s.close()

    sse = json.dumps([e async for e in s.subscribe(0)], ensure_ascii=False)
    db = json.dumps(store.events, ensure_ascii=False)
    for haystack in (sse, db, caplog.text):
        assert FAKE_LLM_KEY not in haystack
        assert FAKE_SEARCH_KEY not in haystack
        assert FAKE_LLM_KEY[:15] not in haystack and FAKE_LLM_KEY[15:] not in haystack
        assert "tvly-otra-clave" not in haystack
    assert "[REDACTED]" in sse


async def test_close_during_a_write_loses_no_events() -> None:
    """close() used to cancel the loop mid-insert: that batch vanished from run_events."""

    class SlowStore(FakeStore):
        async def insert_events(self, run_id: str, events: Sequence[dict[str, Any]]) -> None:
            await asyncio.sleep(0.05)
            await super().insert_events(run_id, events)

    store = SlowStore()
    s = sink(store=store, batch_interval_s=0.0)
    s.start()
    s.emit(note("first"))
    await asyncio.sleep(0.07)  # the loop is now inside insert_events
    s.emit(note("second"))
    await s.close()
    assert [e["seq"] for e in store.events] == [e["seq"] for e in s.log]
