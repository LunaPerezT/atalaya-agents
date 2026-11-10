"""Event sink: the only way an event leaves the agent (docs/02 §5.3, §5.5; ADR-004).

For every draft from the normalizer, in this order:
1. Token deltas are coalesced per message (window `coalesce_s`) *before* numbering, so the
   live stream and `run_events` carry the same sequence and a reconnection with `after_seq`
   is exact: no gaps, no duplicates.
2. `seq` (strictly increasing), envelope, redaction of vault values and key patterns, clipping
   of every bounded field and validation with the generated Pydantic models. An event that
   still fails validation is dropped (counted, logged without content).
3. Publication to the in-memory log (SSE subscribers) and to the persistence batch, written
   every `batch_interval_s` or `batch_size` events with the `agent_runtime` role.

Heartbeats reuse the last `seq` instead of advancing it: they only keep the connection alive
(the SPA ignores them), are neither persisted nor replayed to late subscribers, and so the
persisted `last_seq` stays valid for a run resumed in another container.
"""

from __future__ import annotations

import asyncio
import bisect
import logging
import time
from collections.abc import AsyncIterator, Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Protocol

from pydantic import ValidationError

from atalaya_agent.events.normalizer import DELTA_TYPES, TERMINAL_TYPES, Draft, utc_iso
from atalaya_agent.events.schema import AtalayaEvent
from atalaya_agent.security.redact import Redactor, truncate

log = logging.getLogger("atalaya.sink")

# Bounded fields per event type (same limits as packages/events/schema).
FIELD_LIMITS: dict[str, dict[str, int]] = {
    "run.preparing": {"message": 500},
    "agent.spawned": {"name": 100, "task_summary": 1000},
    "agent.status": {"summary": 2000},
    "progress.note": {"text": 300},
    "llm.reasoning.delta": {"text": 8000},
    "llm.text.delta": {"text": 8000},
    "llm.message.completed": {"model": 200},
    "tool.called": {"tool": 100, "server": 100},
    "tool.result": {"summary": 500, "preview": 2000},
    "file.written": {"path": 500, "preview": 2000},
    "source.registered": {"title": 500},
    "report.ready": {"title": 300},
    "run.failed": {"message": 500},
}
ARG_STRING_LIMIT = 500
ARG_LIST_LIMIT = 20
ARG_DEPTH_LIMIT = 4


def clip_args(value: Any, depth: int = 0) -> Any:
    """Tool arguments are free-form: clip strings, lists and nesting for the X-ray view."""
    if isinstance(value, str):
        return truncate(value, ARG_STRING_LIMIT)
    if depth >= ARG_DEPTH_LIMIT:
        return "[…]"
    if isinstance(value, dict):
        return {str(k)[:100]: clip_args(v, depth + 1) for k, v in list(value.items())[:50]}
    if isinstance(value, list):
        return [clip_args(v, depth + 1) for v in value[:ARG_LIST_LIMIT]]
    return value


def clip_payload(event_type: str, payload: dict[str, Any]) -> dict[str, Any]:
    out = dict(payload)
    for key, limit in FIELD_LIMITS.get(event_type, {}).items():
        if isinstance(out.get(key), str):
            out[key] = truncate(out[key], limit)
    if event_type == "tool.called":
        out["args"] = clip_args(out.get("args") or {})
    if event_type == "report.ready":
        out["sections"] = [
            {**s, "title": truncate(s["title"], 200), "markdown": truncate(s["markdown"], 50_000)}
            for s in out.get("sections", [])[:50]
        ]
        out["sources"] = [
            {**s, "title": truncate(s["title"], 500)} for s in out.get("sources", [])[:500]
        ]
    if event_type == "hitl.requested":
        out["outline"] = [
            {k: truncate(v, 200 if k == "title" else 2000) for k, v in item.items()}
            for item in out.get("outline", [])[:30]
        ]
        out["key_findings"] = [truncate(x, 1000) for x in out.get("key_findings", [])[:30]]
        out["open_questions"] = [truncate(x, 1000) for x in out.get("open_questions", [])[:20]]
    if event_type == "plan.updated":
        out["todos"] = [
            {**t, "content": truncate(t["content"], 500)} for t in out.get("todos", [])[:100]
        ]
    return out


class EventStore(Protocol):
    async def insert_events(self, run_id: str, events: Sequence[dict[str, Any]]) -> None: ...


@dataclass
class _DeltaBuffer:
    draft: Draft
    started: float
    parts: list[str] = field(default_factory=list)
    size: int = 0


class EventSink:
    def __init__(
        self,
        run_id: str,
        redactor: Redactor,
        *,
        store: EventStore | None = None,
        start_seq: int = 0,
        coalesce_s: float = 0.4,
        max_delta_chars: int = 4000,
        batch_interval_s: float = 0.25,
        batch_size: int = 50,
        clock: Callable[[], float] = time.monotonic,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self.run_id = run_id
        self.redactor = redactor
        self.store = store
        self.coalesce_s = coalesce_s
        self.max_delta_chars = max_delta_chars
        self.batch_interval_s = batch_interval_s
        self.batch_size = batch_size
        self.clock = clock
        self.now = now
        self.log: list[dict[str, Any]] = []
        self._seqs: list[int] = []
        self._seq = start_seq
        self._buffers: dict[tuple[str, str, str], _DeltaBuffer] = {}
        self._batch: list[dict[str, Any]] = []
        self._last_persist = clock()
        self._changed = asyncio.Event()
        self._task: asyncio.Task[None] | None = None
        self.closed = False
        self.dropped = 0
        self.persist_failures = 0

    # ------------------------------------------------------------------ public API
    @property
    def last_seq(self) -> int:
        return self._seq

    @property
    def finished(self) -> bool:
        return any(e["type"] in TERMINAL_TYPES for e in self.log[-3:])

    def start(self) -> None:
        if self._task is None:
            self._task = asyncio.create_task(self._loop(), name=f"sink-{self.run_id}")

    def emit(self, draft: Draft) -> None:
        if self.closed:
            return
        if draft.type in DELTA_TYPES:
            self._buffer_delta(draft)
            return
        self.flush_deltas()
        self._publish(draft)

    def emit_all(self, drafts: Sequence[Draft]) -> None:
        for draft in drafts:
            self.emit(draft)

    def flush_deltas(self, *, older_than: float | None = None) -> None:
        now = self.clock()
        for key in list(self._buffers):
            buffer = self._buffers[key]
            if older_than is not None and now - buffer.started < older_than:
                continue
            del self._buffers[key]
            text = "".join(buffer.parts)
            self._publish(
                Draft(buffer.draft.type, {**buffer.draft.payload, "text": text}, buffer.draft.agent)
            )

    async def persist(self) -> None:
        if not self._batch or self.store is None:
            self._batch.clear()
            self._last_persist = self.clock()
            return
        batch, self._batch = self._batch, []
        try:
            await self.store.insert_events(self.run_id, batch)
        except Exception as exc:  # noqa: BLE001 - never crash the run because of the DB
            self.persist_failures += 1
            log.error(
                "run_events insert failed (%s); %d events re-queued",
                type(exc).__name__,
                len(batch),
                extra={"run_id": self.run_id},
            )
            if self.persist_failures <= 5:
                self._batch = batch + self._batch
        self._last_persist = self.clock()

    async def close(self) -> None:
        """Flush everything and end every subscription once it has been drained."""
        if self.closed:
            return
        self.flush_deltas()
        self.closed = True
        if self._task is not None:
            # Not cancelled: that would abort an insert in flight and lose its batch.
            await self._task
        await self.persist()
        self._notify()

    async def subscribe(self, after_seq: int = 0) -> AsyncIterator[dict[str, Any]]:
        """Every event with seq > after_seq, then live ones until the sink closes. Past
        heartbeats are skipped."""
        index = bisect.bisect_right(self._seqs, after_seq)
        joined_at = len(self.log)
        while True:
            while index < len(self.log):
                event = self.log[index]
                index += 1
                if event["type"] == "heartbeat" and index <= joined_at:
                    continue
                yield event
            if self.closed:
                return
            changed = self._changed
            await changed.wait()

    # ------------------------------------------------------------------ internals
    def _notify(self) -> None:
        self._changed.set()
        self._changed = asyncio.Event()

    def _buffer_delta(self, draft: Draft) -> None:
        agent_id = (draft.agent or {}).get("id", "")
        key = (draft.type, str(draft.payload.get("message_id")), str(agent_id))
        text = str(draft.payload.get("text") or "")
        buffer = self._buffers.get(key)
        if buffer is None:
            buffer = self._buffers[key] = _DeltaBuffer(draft, self.clock())
        buffer.parts.append(text)
        buffer.size += len(text)
        if buffer.size >= self.max_delta_chars:
            del self._buffers[key]
            whole = "".join(buffer.parts)
            for start in range(0, len(whole), self.max_delta_chars):
                piece = whole[start : start + self.max_delta_chars]
                self._publish(Draft(draft.type, {**draft.payload, "text": piece}, draft.agent))

    def _envelope(self, draft: Draft, seq: int) -> dict[str, Any] | None:
        payload = clip_payload(draft.type, self.redactor.redact(draft.payload))
        event: dict[str, Any] = {
            "v": 1,
            "run_id": self.run_id,
            "seq": seq,
            "ts": utc_iso(self.now()),
            "type": draft.type,
            "visibility": draft.visibility,
            "payload": payload,
        }
        if draft.agent is not None:
            event["agent"] = self.redactor.redact(draft.agent)
        try:
            AtalayaEvent.model_validate(event)
        except ValidationError as exc:
            self.dropped += 1
            fields = sorted({".".join(str(p) for p in e["loc"][1:3]) for e in exc.errors()})
            log.warning(
                "Dropped invalid %s event (fields: %s)",
                draft.type,
                ", ".join(fields[:5]),
                extra={"run_id": self.run_id},
            )
            return None
        return event

    def _publish(self, draft: Draft) -> None:
        heartbeat = draft.type == "heartbeat"
        event = self._envelope(draft, self._seq if heartbeat else self._seq + 1)
        if event is None:
            return
        if not heartbeat:
            self._seq += 1
        self.log.append(event)
        self._seqs.append(event["seq"])
        if event["type"] != "heartbeat":
            self._batch.append(event)
        self._notify()

    async def _loop(self) -> None:
        while not self.closed:
            await asyncio.sleep(0.05)
            self.flush_deltas(older_than=self.coalesce_s)
            due = self.clock() - self._last_persist >= self.batch_interval_s
            if self._batch and (due or len(self._batch) >= self.batch_size):
                await self.persist()
