"""LangGraph stream chunks -> Atalaya events v1 (docs/02 §5.4, ADR-004).

Input: the (namespace, mode, data) tuples of `astream(stream_mode=["updates", "messages",
"custom"], subgraphs=True)`, live or replayed from a JSONL recording. Every chunk is first
turned into plain JSON (`to_jsonable`), so live runs and fixtures go through the same code.

Output: `Draft` events (type, agent, payload) without envelope; the sink numbers, redacts,
clips, validates and publishes them. `progress.note` sentences come from fixed dictionaries,
never from another model call. Run lifecycle events (run.*, hitl.resolved, heartbeat) are
built by the module-level helpers at the end.
"""

from __future__ import annotations

import hashlib
import re
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, Literal
from urllib.parse import urlsplit

from atalaya_agent.core.tracking import TASK_STARTED
from atalaya_agent.events.recorder import to_jsonable
from atalaya_agent.security.redact import truncate

Visibility = Literal["employee", "xray"]

VISIBILITY: Mapping[str, Visibility] = {
    "run.started": "employee",
    "run.preparing": "employee",
    "plan.updated": "employee",
    "agent.spawned": "employee",
    "agent.status": "employee",
    "progress.note": "employee",
    "llm.reasoning.delta": "xray",
    "llm.text.delta": "xray",
    "llm.message.completed": "xray",
    "tool.called": "xray",
    "tool.result": "xray",
    "file.written": "xray",
    "source.registered": "employee",
    "hitl.requested": "employee",
    "hitl.resolved": "employee",
    "usage.updated": "xray",
    "report.ready": "employee",
    "run.completed": "employee",
    "run.failed": "employee",
    "run.resumed": "employee",
    "run.cancelled": "employee",
    "run.expired": "employee",
    "heartbeat": "xray",
}
DELTA_TYPES = frozenset({"llm.reasoning.delta", "llm.text.delta"})
TERMINAL_TYPES = frozenset({"run.completed", "run.failed", "run.cancelled", "run.expired"})

BUILTIN_TOOLS = frozenset(
    {"ls", "read_file", "write_file", "edit_file", "glob", "grep", "write_todos", "task"}
)
COORDINATOR_ID = "coordinator"
COORDINATOR_NAME = "coordinador"
SKILLS_PREFIX = "/skills/"
COORDINATOR_REF: Mapping[str, Any] = {
    "id": COORDINATOR_ID,
    "name": COORDINATOR_NAME,
    "path": [COORDINATOR_ID],
}

# Business sentences for the employee view (docs/02 §5.4).
AGENT_LABELS: Mapping[str, str] = {
    "investigador-web": "Investigación web",
    "analista-financiero": "Análisis financiero",
    "analista-noticias": "Noticias",
    "especialista-sector": "Sector",
    "verificador": "Verificación",
}
SPAWN_NOTES: Mapping[str, str] = {
    "investigador-web": "Identificando la empresa, su web oficial y su actividad",
    "analista-financiero": "Revisando cuentas, resultados y cifras clave",
    "analista-noticias": "Revisando noticias de los últimos 12 meses",
    "especialista-sector": "Analizando el sector y la competencia",
    "verificador": "Comprobando las afirmaciones clave contra sus fuentes",
}
TOOL_NOTES: Mapping[str, str] = {
    "write_todos": "Planificando el análisis",
    "web_search": "buscando información pública",
    "fetch_page": "leyendo una fuente",
    "submit_report_outline": "Índice y conclusiones listos para tu revisión",
    "save_report": "Redactando y validando el informe final",
}

_UPDATE_KEYS = frozenset({"messages", "sources", "files", "todos", "report"})
_ID_CHARS = re.compile(r"[^A-Za-z0-9_.:-]")
_HEADING = re.compile(r"^##\s+(.+?)\s*$", re.MULTILINE)
_TITLE = re.compile(r"^#\s+(.+?)\s*$", re.MULTILINE)


def safe_id(raw: str, prefix: str = "x") -> str:
    """Schema Id: [A-Za-z0-9_.:-]{1,100}. Provider ids are kept when they already fit."""
    cleaned = _ID_CHARS.sub("_", raw or "")[:100]
    if cleaned and len(raw) <= 100:
        return cleaned
    return f"{prefix}_{hashlib.sha256((raw or '').encode()).hexdigest()[:16]}"


def utc_iso(moment: datetime) -> str:
    return moment.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


@dataclass(frozen=True)
class Draft:
    type: str
    payload: dict[str, Any]
    agent: dict[str, Any] | None = None

    @property
    def visibility(self) -> Visibility:
        return VISIBILITY[self.type]


@dataclass
class _Agent:
    id: str
    name: str
    path: list[str]
    call_id: str | None = None

    def ref(self) -> dict[str, Any]:
        return {"id": self.id, "name": self.name, "path": list(self.path)}


@dataclass
class _Pending:
    call_id: str
    subagent: str
    description: str


@dataclass
class _Usage:
    tokens_in: int = 0
    tokens_out: int = 0
    cost: float = 0.0

    def as_payload(self) -> dict[str, Any]:
        return {
            "tokens_in": self.tokens_in,
            "tokens_out": self.tokens_out,
            "cost_usd_estimate": round(self.cost, 6),
        }


@dataclass(frozen=True)
class ModelPrices:
    """USD per million tokens. Unknown prices stay at 0 (estimate, not billing)."""

    input_per_mtok: float = 0.0
    output_per_mtok: float = 0.0

    def cost(self, tokens_in: int, tokens_out: int) -> float:
        return (tokens_in * self.input_per_mtok + tokens_out * self.output_per_mtok) / 1e6


@dataclass(frozen=True)
class PendingInterrupt:
    interrupt_id: str
    args: dict[str, Any]
    expires_at: datetime


def _text_of(content: Any) -> str:
    if isinstance(content, str):
        return content
    parts: list[str] = []
    for block in content or []:
        if isinstance(block, str):
            parts.append(block)
        elif isinstance(block, dict) and block.get("type") == "text":
            parts.append(str(block.get("text", "")))
    return "".join(parts)


def _first_line(text: str, limit: int = 200) -> str:
    for line in text.splitlines():
        line = line.strip()
        if line:
            return truncate(line, limit)
    return ""


def report_sections(markdown: str) -> list[dict[str, Any]]:
    """Split the final report on its `## ` headings (the "Fuentes" list included)."""
    matches = list(_HEADING.finditer(markdown))
    sections: list[dict[str, Any]] = []
    for i, match in enumerate(matches[:50]):
        end = matches[i + 1].start() if i + 1 < len(matches) else len(markdown)
        sections.append(
            {
                "id": f"s{i + 1}",
                "title": truncate(match.group(1), 200),
                "markdown": truncate(markdown[match.start() : end].strip(), 50_000),
            }
        )
    return sections


@dataclass
class StreamNormalizer:
    run_id: str
    report_id: str
    hitl_timeout_s: float
    prices: Mapping[str, ModelPrices] = field(default_factory=dict)
    mcp_servers: Mapping[str, str] = field(default_factory=dict)
    clock: Callable[[], float] = time.monotonic
    now: Callable[[], datetime] = lambda: datetime.now(UTC)

    coordinator: _Agent = field(
        default_factory=lambda: _Agent(COORDINATOR_ID, COORDINATOR_NAME, [COORDINATOR_ID])
    )
    pending_interrupt: PendingInterrupt | None = field(default=None, init=False)
    usage: _Usage = field(default_factory=_Usage, init=False)
    usage_by_agent: dict[str, _Usage] = field(default_factory=dict, init=False)
    report: dict[str, Any] | None = field(default=None, init=False)
    _by_ns: dict[str, _Agent] = field(default_factory=dict, init=False)
    _by_call: dict[str, _Agent] = field(default_factory=dict, init=False)
    _pending: list[_Pending] = field(default_factory=list, init=False)
    _tool_names: dict[str, str] = field(default_factory=dict, init=False)
    _tool_started: dict[str, float] = field(default_factory=dict, init=False)
    _msg_started: dict[str, float] = field(default_factory=dict, init=False)
    _completed_msgs: set[str] = field(default_factory=set, init=False)
    _seen_sources: set[str] = field(default_factory=set, init=False)
    _seen_files: dict[str, str] = field(default_factory=dict, init=False)
    _last_note: dict[str, str] = field(default_factory=dict, init=False)
    agent_seq: int = field(default=0, init=False)

    # ------------------------------------------------------------------ entry point
    def feed(self, namespace: Any, mode: str, data: Any) -> list[Draft]:
        ns = tuple(str(part) for part in (namespace or ()))
        plain = to_jsonable(data)
        if mode == "messages":
            return self._on_messages(ns, plain)
        if mode == "updates":
            return self._on_updates(ns, plain)
        if mode == "custom":
            return self._on_custom(plain)
        return []

    # ------------------------------------------------------------------ agents
    def _spawn(self, ns_key: str, pending: _Pending | None, name: str | None) -> list[Draft]:
        self.agent_seq += 1
        agent_name = pending.subagent if pending else (name or "subagente")
        agent = _Agent(
            id=f"a_{self.agent_seq}",
            name=truncate(agent_name, 100),
            path=[COORDINATOR_ID, f"a_{self.agent_seq}"],
            call_id=pending.call_id if pending else None,
        )
        self._by_ns[ns_key] = agent
        if pending:
            self._by_call[pending.call_id] = agent
        drafts = [
            Draft(
                "agent.spawned",
                {
                    "agent_id": agent.id,
                    "name": agent.name,
                    "task_summary": truncate(pending.description if pending else "", 1000),
                    "parent_id": COORDINATOR_ID,
                },
                agent.ref(),
            )
        ]
        note = SPAWN_NOTES.get(agent.name)
        if note:
            drafts += self._note(agent, note)
        return drafts

    def _take_pending(self, *, call_id: str | None = None, name: str | None = None) -> _Pending:
        for i, item in enumerate(self._pending):
            if call_id and item.call_id == call_id:
                return self._pending.pop(i)
            if not call_id and name and item.subagent == name:
                return self._pending.pop(i)
        if not call_id and self._pending:
            return self._pending.pop(0)
        raise LookupError

    def _agent_for(
        self, ns: tuple[str, ...], name: str | None = None
    ) -> tuple[_Agent, list[Draft]]:
        if not ns:
            return self.coordinator, []
        key = ns[0]
        agent = self._by_ns.get(key)
        if agent is not None:
            return agent, []
        # Recordings without the tracking event: match by subagent name, oldest first.
        try:
            pending: _Pending | None = self._take_pending(name=name)
        except LookupError:
            pending = None
        drafts = self._spawn(key, pending, name)
        return self._by_ns[key], drafts

    def _note(self, agent: _Agent, text: str) -> list[Draft]:
        if self._last_note.get(agent.id) == text:
            return []
        self._last_note[agent.id] = text
        return [Draft("progress.note", {"text": truncate(text, 300)}, agent.ref())]

    # ------------------------------------------------------------------ custom
    def _on_custom(self, data: Any) -> list[Draft]:
        if not isinstance(data, dict) or data.get("event") != TASK_STARTED:
            return []
        ns_key = str(data.get("namespace") or "").split("|")[0]
        call_id = str(data.get("tool_call_id") or "")
        if not ns_key or ns_key in self._by_ns:
            return []
        try:
            pending: _Pending | None = self._take_pending(call_id=call_id)
        except LookupError:
            pending = _Pending(call_id, str(data.get("subagent_type") or ""), "")
        return self._spawn(ns_key, pending, None)

    # ------------------------------------------------------------------ messages
    def _on_messages(self, ns: tuple[str, ...], data: Any) -> list[Draft]:
        if not isinstance(data, list) or len(data) != 2:
            return []
        chunk, metadata = data
        if not isinstance(chunk, dict) or chunk.get("type") != "AIMessageChunk":
            return []
        name = metadata.get("lc_agent_name") if isinstance(metadata, dict) else None
        agent, drafts = self._agent_for(ns, name if isinstance(name, str) else None)
        message_id = safe_id(str(chunk.get("id") or ""), "m")
        self._msg_started.setdefault(message_id, self.clock())

        reasoning: list[str] = []
        text: list[str] = []
        content = chunk.get("content")
        if isinstance(content, str):
            text.append(content)
        else:
            for block in content or []:
                if not isinstance(block, dict):
                    continue
                if block.get("type") in {"thinking", "reasoning"}:
                    reasoning.append(str(block.get("thinking") or block.get("reasoning") or ""))
                elif block.get("type") == "text":
                    text.append(str(block.get("text", "")))
        extra = (chunk.get("additional_kwargs") or {}).get("reasoning_content")
        if isinstance(extra, str):
            reasoning.append(extra)
        for kind, parts in (("llm.reasoning.delta", reasoning), ("llm.text.delta", text)):
            joined = "".join(parts)
            if joined:
                drafts.append(Draft(kind, {"message_id": message_id, "text": joined}, agent.ref()))
        return drafts

    # ------------------------------------------------------------------ updates
    def _on_updates(self, ns: tuple[str, ...], data: Any) -> list[Draft]:
        if not isinstance(data, dict):
            return []
        relevant = any(
            node == "__interrupt__"
            or (isinstance(update, dict) and _UPDATE_KEYS.intersection(update))
            for node, update in data.items()
        )
        if not relevant:
            # Middleware bookkeeping (before_agent, before_model...): nothing to show, and in
            # recordings it must not claim a pending subagent before its name is known.
            return []
        agent, drafts = self._agent_for(ns)
        for node, update in data.items():
            if node == "__interrupt__":
                drafts += self._on_interrupt(update)
                continue
            if not isinstance(update, dict):
                continue
            messages = update.get("messages")
            raw_sources = update.get("sources")
            sources: dict[str, Any] = raw_sources if isinstance(raw_sources, dict) else {}
            if isinstance(messages, list):
                for message in messages:
                    if not isinstance(message, dict):
                        continue
                    if message.get("type") == "ai" and node == "model":
                        drafts += self._on_ai_message(agent, message)
                    elif message.get("type") == "tool":
                        drafts += self._on_tool_message(agent, message, sources)
            if sources:
                drafts += self._on_sources(agent, sources)
            if isinstance(update.get("files"), dict):
                drafts += self._on_files(agent, update["files"])
            if not ns and isinstance(update.get("todos"), list):
                drafts.append(self._on_todos(update["todos"]))
            if not ns and isinstance(update.get("report"), dict):
                drafts += self._on_report(update["report"])
        return drafts

    def _on_ai_message(self, agent: _Agent, message: dict[str, Any]) -> list[Draft]:
        drafts: list[Draft] = []
        message_id = safe_id(str(message.get("id") or ""), "m")
        if message_id not in self._completed_msgs:
            self._completed_msgs.add(message_id)
            drafts += self._on_completed(agent, message_id, message)
        for call in message.get("tool_calls") or []:
            name = str(call.get("name") or "")
            call_id = safe_id(str(call.get("id") or ""), "c")
            args = call.get("args") if isinstance(call.get("args"), dict) else {}
            self._tool_names[call_id] = name
            self._tool_started[call_id] = self.clock()
            server = self.mcp_servers.get(name)
            kind = "mcp" if server else ("builtin" if name in BUILTIN_TOOLS else "custom")
            payload: dict[str, Any] = {"call_id": call_id, "tool": name, "kind": kind, "args": args}
            if server:
                payload["server"] = server
            drafts.append(Draft("tool.called", payload, agent.ref()))
            if name == "task" and agent is self.coordinator:
                self._pending.append(
                    _Pending(
                        call_id,
                        str(args.get("subagent_type", "")),
                        str(args.get("description", "")),
                    )
                )
            note = TOOL_NOTES.get(name)
            if note and agent is self.coordinator:
                drafts += self._note(agent, note[0].upper() + note[1:])
            elif note and name in {"web_search", "fetch_page"}:
                label = AGENT_LABELS.get(agent.name, agent.name)
                drafts += self._note(agent, f"{label}: {note}")
        return drafts

    def _on_completed(self, agent: _Agent, message_id: str, message: dict[str, Any]) -> list[Draft]:
        usage = message.get("usage_metadata") or {}
        tokens_in = int(usage.get("input_tokens") or 0)
        tokens_out = int(usage.get("output_tokens") or 0)
        reasoning = (usage.get("output_token_details") or {}).get("reasoning")
        model = str((message.get("response_metadata") or {}).get("model_name") or "")
        started = self._msg_started.pop(message_id, self.clock())
        payload: dict[str, Any] = {
            "message_id": message_id,
            "usage": {"input_tokens": tokens_in, "output_tokens": tokens_out},
            "model": truncate(model, 200),
            "latency_ms": max(0, int((self.clock() - started) * 1000)),
        }
        if isinstance(reasoning, int):
            payload["usage"]["reasoning_tokens"] = max(0, reasoning)
        cost = self.prices.get(model, ModelPrices()).cost(tokens_in, tokens_out)
        for bucket in (self.usage, self.usage_by_agent.setdefault(agent.id, _Usage())):
            bucket.tokens_in += tokens_in
            bucket.tokens_out += tokens_out
            bucket.cost += cost
        return [
            Draft("llm.message.completed", payload, agent.ref()),
            Draft("usage.updated", self.usage_payload(), agent.ref()),
        ]

    def usage_payload(self) -> dict[str, Any]:
        return {
            **self.usage.as_payload(),
            "by_agent": {k: v.as_payload() for k, v in self.usage_by_agent.items()},
        }

    def _on_tool_message(
        self, agent: _Agent, message: dict[str, Any], sources: Mapping[str, Any]
    ) -> list[Draft]:
        call_id = safe_id(str(message.get("tool_call_id") or ""), "c")
        tool = self._tool_names.get(call_id) or str(message.get("name") or "")
        content = _text_of(message.get("content"))
        failed = message.get("status") == "error"
        started = self._tool_started.pop(call_id, self.clock())
        payload: dict[str, Any] = {
            "call_id": call_id,
            "status": "error" if failed else "ok",
            "summary": truncate(f"{tool}: {_first_line(content) or 'sin contenido'}", 500),
            "preview": content,
            "size_bytes": len(content.encode("utf-8")),
            "duration_ms": max(0, int((self.clock() - started) * 1000)),
        }
        if sources and tool in {"web_search", "fetch_page"}:
            payload["source_ids"] = [safe_id(str(sid), "s") for sid in list(sources)[:100]]
        drafts = [Draft("tool.result", payload, agent.ref())]

        sub = self._by_call.get(call_id)
        if tool == "task" and sub is None:
            # Never saw the subagent run (e.g. it failed before its first chunk).
            try:
                pending: _Pending | None = self._take_pending(call_id=call_id)
            except LookupError:
                pending = None
            if pending is not None:
                drafts += self._spawn(f"task:{call_id}", pending, None)
                sub = self._by_call.get(call_id)
        if sub is not None:
            status = "failed" if failed else "completed"
            drafts.append(
                Draft(
                    "agent.status",
                    {"agent_id": sub.id, "status": status, "summary": truncate(content, 2000)},
                    sub.ref(),
                )
            )
            label = AGENT_LABELS.get(sub.name, sub.name)
            drafts += self._note(
                sub, f"{label}: {'terminado' if not failed else 'con incidencias'}"
            )
        return drafts

    def _on_sources(self, agent: _Agent, sources: Mapping[str, Any]) -> list[Draft]:
        drafts: list[Draft] = []
        for sid, record in sources.items():
            if sid in self._seen_sources or not isinstance(record, dict):
                continue
            url = str(record.get("url") or "")
            if not url.startswith(("https://", "http://")):
                continue
            self._seen_sources.add(sid)
            drafts.append(
                Draft(
                    "source.registered",
                    {
                        "source_id": safe_id(str(sid), "s"),
                        "url": url,
                        "title": truncate(str(record.get("title") or ""), 500),
                        "domain": (urlsplit(url).hostname or "")[:253],
                        "retrieved_at": self._timestamp(record.get("retrieved_at")),
                    },
                    agent.ref(),
                )
            )
        return drafts

    def _timestamp(self, raw: Any) -> str:
        try:
            moment = datetime.fromisoformat(str(raw))
        except ValueError:
            return utc_iso(self.now())
        return utc_iso(moment if moment.tzinfo else moment.replace(tzinfo=UTC))

    def _on_files(self, agent: _Agent, files: Mapping[str, Any]) -> list[Draft]:
        drafts: list[Draft] = []
        for path, data in files.items():
            if path.startswith(SKILLS_PREFIX) or not isinstance(data, dict):
                continue
            content = data.get("content")
            text = "\n".join(content) if isinstance(content, list) else str(content or "")
            digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
            if self._seen_files.get(path) == digest:
                continue
            self._seen_files[path] = digest
            drafts.append(
                Draft(
                    "file.written",
                    {
                        "path": truncate(path, 500),
                        "size_bytes": len(text.encode("utf-8")),
                        "preview": text,
                    },
                    agent.ref(),
                )
            )
        return drafts

    def _on_todos(self, todos: list[Any]) -> Draft:
        items = [
            {
                "id": f"t{i + 1}",
                "content": truncate(str(todo.get("content", "")), 500),
                "status": todo.get("status")
                if todo.get("status") in {"pending", "in_progress", "completed"}
                else "pending",
            }
            for i, todo in enumerate(todos[:100])
            if isinstance(todo, dict)
        ]
        return Draft("plan.updated", {"todos": items}, self.coordinator.ref())

    def _on_interrupt(self, update: Any) -> list[Draft]:
        drafts: list[Draft] = []
        for item in update if isinstance(update, list) else [update]:
            if not isinstance(item, dict):
                continue
            raw_value = item.get("value")
            value: dict[str, Any] = raw_value if isinstance(raw_value, dict) else {}
            for action in value.get("action_requests") or []:
                if action.get("name") != "submit_report_outline":
                    continue
                args = action.get("args") if isinstance(action.get("args"), dict) else {}
                interrupt_id = safe_id(str(item.get("id") or ""), "i")
                expires = self.now() + timedelta(seconds=self.hitl_timeout_s)
                self.pending_interrupt = PendingInterrupt(interrupt_id, dict(args), expires)
                outline = [
                    {"title": truncate(str(line), 200)} for line in args.get("outline") or []
                ][:30] or [{"title": "Índice"}]
                drafts.append(
                    Draft(
                        "hitl.requested",
                        {
                            "interrupt_id": interrupt_id,
                            "outline": outline,
                            "key_findings": [
                                truncate(str(x), 1000) for x in args.get("key_findings") or []
                            ][:30],
                            "open_questions": [
                                truncate(str(x), 1000) for x in args.get("open_questions") or []
                            ][:20],
                            "expires_at": utc_iso(expires),
                        },
                        self.coordinator.ref(),
                    )
                )
                drafts += self._note(self.coordinator, TOOL_NOTES["submit_report_outline"])
        return drafts

    def _on_report(self, report: Mapping[str, Any]) -> list[Draft]:
        markdown = str(report.get("markdown") or "")
        self.report = dict(report)
        sources = [
            {
                "source_id": f"S{source.get('n')}",
                "url": str(source.get("url")),
                "title": truncate(str(source.get("title") or source.get("url")), 500),
            }
            for source in (report.get("sources") or [])[:500]
            if isinstance(source, dict) and str(source.get("url", "")).startswith("http")
        ]
        title = str(report.get("title") or "") or (
            m.group(1) if (m := _TITLE.search(markdown)) else "Informe"
        )
        return [
            Draft(
                "report.ready",
                {
                    "report_id": self.report_id,
                    "title": truncate(title, 300),
                    "sections": report_sections(markdown),
                    "sources": sources,
                },
                self.coordinator.ref(),
            )
        ]


# ---------------------------------------------------------------------- lifecycle events
def run_preparing(stage: Literal["container", "agent"], message: str) -> Draft:
    return Draft("run.preparing", {"stage": stage, "message": message})


def run_started(
    *, skill: str, target: Mapping[str, Any], mode: str, coordinator: str, workers: str
) -> Draft:
    return Draft(
        "run.started",
        {
            "skill": skill,
            "target": {k: v for k, v in target.items() if v is not None},
            "mode": mode,
            "models": {"coordinator": coordinator, "workers": workers},
        },
        dict(COORDINATOR_REF),
    )


def hitl_resolved(
    interrupt_id: str, decision: Literal["approve", "edit", "reject", "expired"]
) -> Draft:
    by = "system" if decision == "expired" else "user"
    return Draft(
        "hitl.resolved",
        {"interrupt_id": interrupt_id, "decision": decision, "by": by},
        dict(COORDINATOR_REF),
    )


def run_completed(duration_ms: int, totals: Mapping[str, Any], langsmith_url: str | None) -> Draft:
    payload: dict[str, Any] = {"duration_ms": max(0, duration_ms), "totals": dict(totals)}
    if langsmith_url:
        payload["langsmith_url"] = langsmith_url
    return Draft("run.completed", payload)


# User-facing messages for run.failed (never internal details).
FAILURE_MESSAGES: Mapping[str, str] = {
    "limit_exceeded": "El análisis se ha detenido al alcanzar un límite de esta ejecución.",
    "timeout": "El análisis ha superado el tiempo máximo permitido.",
    "provider_error": "El proveedor del modelo o de búsqueda no ha respondido correctamente.",
    "credentials_invalid": "Las claves proporcionadas no son válidas para el proveedor.",
    "no_report": "El agente terminó sin producir un informe válido.",
    "search_unavailable": (
        "El proveedor de búsqueda ha agotado su cupo y el análisis no puede continuar. "
        "Revisa el plan o los créditos de la clave de búsqueda."
    ),
    "internal_error": "Se ha producido un error interno. Inténtalo de nuevo más tarde.",
    "agent_restarted": "El servicio del agente se ha reiniciado durante el análisis.",
}


def run_failed(code: str) -> Draft:
    known = code if code in FAILURE_MESSAGES else "internal_error"
    return Draft("run.failed", {"code": known, "message": FAILURE_MESSAGES[known]})


def run_resumed(attempt: int, *, from_checkpoint: bool) -> Draft:
    return Draft("run.resumed", {"attempt": attempt, "from_checkpoint": from_checkpoint})


def run_cancelled() -> Draft:
    return Draft("run.cancelled", {})


def run_expired() -> Draft:
    return Draft("run.expired", {})


def heartbeat() -> Draft:
    return Draft("heartbeat", {})
