"""Stream normalizer (docs/02 §5.4): recorded real run, scripted live run and unit cases.
Every event type of the schema must show up in at least one of these tests."""

from __future__ import annotations

import json
import typing
import uuid
from collections import Counter
from collections.abc import Iterable
from pathlib import Path
from typing import Any, cast

import pytest  # noqa: F401
from langchain_core.runnables import RunnableConfig
from langgraph.types import Command

from atalaya_agent.core.factory import initial_input
from atalaya_agent.events import normalizer as n
from atalaya_agent.events.schema import AtalayaEvent
from atalaya_agent.events.sink import EventSink
from atalaya_agent.security.redact import Redactor
from atalaya_agent.subagents.specs import SUBAGENT_NAMES
from tests.test_agent import SKILL, build, happy_path_models

FIXTURES = Path(__file__).parent / "fixtures" / "streams"
RUN_ID = str(uuid.uuid4())
SCHEMA_TYPES = {
    typing.get_args(m.model_fields["type"].annotation)[0]
    for m in typing.get_args(AtalayaEvent.model_fields["root"].annotation)
}
SEEN_TYPES: set[str] = set()


def normalizer(**kwargs: Any) -> n.StreamNormalizer:
    return n.StreamNormalizer(
        run_id=RUN_ID, report_id=str(uuid.uuid4()), hitl_timeout_s=1800, **kwargs
    )


def drain(drafts: Iterable[n.Draft], sink: EventSink | None = None) -> list[dict[str, Any]]:
    sink = sink or EventSink(RUN_ID, Redactor(), coalesce_s=10)
    sink.emit_all(list(drafts))
    sink.flush_deltas()
    assert sink.dropped == 0, "an event failed schema validation"
    SEEN_TYPES.update(e["type"] for e in sink.log)
    return sink.log


def replay(path: Path) -> tuple[n.StreamNormalizer, list[n.Draft], list[dict[str, Any]]]:
    norm = normalizer()
    drafts: list[n.Draft] = []
    records = [json.loads(line) for line in path.read_text("utf-8").splitlines()]
    for rec in records:
        drafts += norm.feed(rec["ns"], rec["mode"], rec["data"])
    return norm, drafts, records


# --------------------------------------------------------------------------- recorded run
def test_recorded_real_run_produces_valid_events() -> None:
    norm, drafts, _records = replay(FIXTURES / "indra-real.jsonl")
    events = drain(drafts)
    types = Counter(e["type"] for e in events)

    for expected in (
        "plan.updated",
        "agent.spawned",
        "agent.status",
        "progress.note",
        "llm.reasoning.delta",
        "llm.text.delta",
        "llm.message.completed",
        "usage.updated",
        "tool.called",
        "tool.result",
        "file.written",
        "source.registered",
        "hitl.requested",
        "report.ready",
    ):
        assert types[expected] > 0, expected
    # seq is strictly increasing with no gaps
    assert [e["seq"] for e in events] == list(range(1, len(events) + 1))
    # no skill file shows up as written by the agent
    assert all(
        not e["payload"]["path"].startswith("/skills/")
        for e in events
        if e["type"] == "file.written"
    )
    assert norm.pending_interrupt is not None
    assert norm.report is not None


def test_recorded_run_attributes_chunks_to_the_right_subagent() -> None:
    norm, drafts, records = replay(FIXTURES / "indra-real.jsonl")
    spawned = [d for d in drafts if d.type == "agent.spawned"]
    assert {d.payload["name"] for d in spawned} <= set(SUBAGENT_NAMES)
    assert len(spawned) == 4
    # Every messages chunk of a subagent namespace belongs to the agent with that name.
    names = {agent.id: agent.name for agent in norm._by_ns.values()}
    for ns_key, agent in norm._by_ns.items():
        expected = {
            rec["data"][1].get("lc_agent_name")
            for rec in records
            if rec["mode"] == "messages" and rec["ns"] and rec["ns"][0] == ns_key
        }
        assert expected == {names[agent.id]}
    # Each subagent finishes with agent.status completed
    statuses = {
        d.payload["agent_id"]: d.payload["status"] for d in drafts if d.type == "agent.status"
    }
    assert set(statuses) == {d.payload["agent_id"] for d in spawned}
    assert set(statuses.values()) == {"completed"}


def test_recorded_run_report_has_sections_and_sources() -> None:
    _, drafts, _ = replay(FIXTURES / "indra-real.jsonl")
    (ready,) = [d for d in drafts if d.type == "report.ready"]
    titles = [s["title"] for s in ready.payload["sections"]]
    assert "Resumen ejecutivo" in titles[0]
    assert ready.payload["sources"] and all(
        s["url"].startswith("https://") for s in ready.payload["sources"]
    )


def test_usage_accumulates_per_agent() -> None:
    _norm, drafts, _ = replay(FIXTURES / "indra-real.jsonl")
    last = [d for d in drafts if d.type == "usage.updated"][-1].payload
    assert last["tokens_in"] == sum(v["tokens_in"] for v in last["by_agent"].values())
    assert last["tokens_in"] > 1_000_000  # the recorded run used ~1.9 M input tokens
    assert "coordinator" in last["by_agent"]


# --------------------------------------------------------------------------- live scripted run
async def scripted_run() -> tuple[n.StreamNormalizer, list[n.Draft]]:
    coordinator, worker = happy_path_models()
    bundle = build(coordinator, worker)
    norm = normalizer()
    drafts: list[n.Draft] = []

    async def stream(payload: Any) -> None:
        async for chunk in bundle.graph.astream(
            payload,
            config=cast(RunnableConfig, bundle.run_config()),
            context=bundle.context,
            stream_mode=["updates", "messages", "custom"],
            subgraphs=True,
        ):
            ns, mode, data = cast(tuple[tuple[str, ...], str, Any], chunk)
            drafts.extend(norm.feed(ns, mode, data))

    await stream(initial_input(SKILL, "Acme S.A."))
    assert norm.pending_interrupt is not None
    await stream(Command(resume={"decisions": [{"type": "approve"}]}))
    return norm, drafts


async def test_live_run_uses_the_tracking_event_for_subagents() -> None:
    _norm, drafts = await scripted_run()
    spawned = {d.payload["name"]: d.payload for d in drafts if d.type == "agent.spawned"}
    assert spawned["investigador-web"]["task_summary"] == "Identifica Acme"
    assert spawned["analista-noticias"]["task_summary"] == "Noticias de Acme"
    # The subagent's own tool calls carry its path in the orchestration tree.
    searches = [d for d in drafts if d.type == "tool.called" and d.payload["tool"] == "web_search"]
    assert {tuple(d.agent["path"]) for d in searches if d.agent} == {
        ("coordinator", spawned["investigador-web"]["agent_id"]),
        ("coordinator", spawned["analista-noticias"]["agent_id"]),
    }
    events = drain(drafts)
    kinds = {
        e["payload"]["tool"]: e["payload"]["kind"] for e in events if e["type"] == "tool.called"
    }
    assert kinds["task"] == "builtin"
    assert kinds["web_search"] == "custom"
    hitl = next(e for e in events if e["type"] == "hitl.requested")
    assert [o["title"] for o in hitl["payload"]["outline"]] == ["Resumen", "Cifras"]
    assert hitl["payload"]["open_questions"] == ["¿Es la Acme de Valencia?"]
    report = next(e for e in events if e["type"] == "report.ready")
    assert report["payload"]["sources"][0]["source_id"] == "S1"
    notes = [e["payload"]["text"] for e in events if e["type"] == "progress.note"]
    assert "Revisando noticias de los últimos 12 meses" in notes
    assert any(t.startswith("Noticias: buscando") for t in notes)


async def test_rejected_save_report_is_an_error_free_tool_result() -> None:
    _, drafts = await scripted_run()
    results = [
        d
        for d in drafts
        if d.type == "tool.result" and d.payload["summary"].startswith("save_report:")
    ]
    assert len(results) == 2
    assert "rechazado" in results[0].payload["preview"]


# --------------------------------------------------------------------------- unit cases
def chunk(content: Any, msg_id: str = "lc_run--abc", **extra: Any) -> list[Any]:
    return [
        {"type": "AIMessageChunk", "id": msg_id, "content": content, **extra},
        {"lc_agent_name": "coordinador"},
    ]


def test_thinking_and_text_blocks_become_deltas() -> None:
    norm = normalizer()
    drafts = norm.feed(
        (),
        "messages",
        chunk([{"type": "thinking", "thinking": "Pienso"}, {"type": "text", "text": "Hola"}]),
    )
    assert [(d.type, d.payload["text"]) for d in drafts] == [
        ("llm.reasoning.delta", "Pienso"),
        ("llm.text.delta", "Hola"),
    ]
    assert drafts[0].payload["message_id"] == "lc_run--abc"


def test_openai_reasoning_content_and_plain_string() -> None:
    norm = normalizer()
    drafts = norm.feed(
        (), "messages", chunk("texto", additional_kwargs={"reasoning_content": "razono"})
    )
    assert {d.type for d in drafts} == {"llm.reasoning.delta", "llm.text.delta"}


def test_tool_messages_in_messages_mode_are_ignored() -> None:
    norm = normalizer()
    assert norm.feed((), "messages", [{"type": "tool", "content": "x"}, {}]) == []


def test_mcp_tools_are_marked_with_their_server() -> None:
    norm = normalizer(mcp_servers={"buscar_licitaciones": "placsp"})
    drafts = norm.feed(
        (),
        "updates",
        {
            "model": {
                "messages": [
                    {
                        "type": "ai",
                        "id": "m1",
                        "content": "",
                        "tool_calls": [{"name": "buscar_licitaciones", "args": {}, "id": "c1"}],
                    }
                ]
            }
        },
    )
    called = next(d for d in drafts if d.type == "tool.called")
    assert called.payload["kind"] == "mcp"
    assert called.payload["server"] == "placsp"
    drain(drafts)


def test_unsafe_ids_are_made_schema_safe() -> None:
    assert n.safe_id("toolu_01AbC") == "toolu_01AbC"
    assert n.safe_id("a b/c") == "a_b_c"
    long = n.safe_id("x" * 300, "m")
    assert long.startswith("m_") and len(long) <= 100


def test_source_with_non_http_url_is_skipped() -> None:
    norm = normalizer()
    drafts = norm.feed(
        (),
        "updates",
        {"tools": {"sources": {"S1": {"url": "javascript:alert(1)", "title": "x"}}}},
    )
    assert not [d for d in drafts if d.type == "source.registered"]


def test_unchanged_files_are_not_reemitted() -> None:
    norm = normalizer()
    update = {"tools": {"files": {"/notas/a.md": {"content": "hola"}}}}
    first = norm.feed((), "updates", update)
    again = norm.feed((), "updates", update)
    assert [d.type for d in first] == ["file.written"]
    assert again == []


def test_task_that_fails_before_running_reports_failed_agent() -> None:
    norm = normalizer()
    norm.feed(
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
                                "name": "task",
                                "id": "c9",
                                "args": {"subagent_type": "verificador", "description": "Verifica"},
                            }
                        ],
                    }
                ]
            }
        },
    )
    drafts = norm.feed(
        (),
        "updates",
        {
            "tools": {
                "messages": [
                    {"type": "tool", "tool_call_id": "c9", "status": "error", "content": "boom"}
                ]
            }
        },
    )
    status = next(d for d in drafts if d.type == "agent.status")
    assert status.payload["status"] == "failed"
    assert any(d.type == "agent.spawned" for d in drafts)
    drain(drafts)


def test_lifecycle_events_are_valid() -> None:
    drafts = [
        n.run_preparing("container", "Preparando un entorno aislado"),
        n.run_started(
            skill=SKILL,
            target={"name": "Acme", "url": None, "country": "ES"},
            mode="owner",
            coordinator="kimi-k3.1-pro",
            workers="kimi-k3.1-pro",
        ),
        n.hitl_resolved("i1", "approve"),
        n.hitl_resolved("i1", "expired"),
        n.run_completed(1234, {"tokens_in": 1, "tokens_out": 2, "cost_usd_estimate": 0.0}, None),
        n.run_failed("limit_exceeded"),
        n.run_failed("Something with internal detail"),
        n.run_resumed(1, from_checkpoint=True),
        n.run_cancelled(),
        n.run_expired(),
        n.heartbeat(),
    ]
    events = drain(drafts)
    expired = events[3]["payload"]
    assert expired == {"interrupt_id": "i1", "decision": "expired", "by": "system"}
    unknown = events[6]["payload"]
    assert unknown["code"] == "internal_error"
    assert "internal detail" not in unknown["message"]


async def test_every_schema_event_type_is_covered() -> None:
    """Self-contained: recorded run + scripted live run + lifecycle helpers."""
    SEEN_TYPES.clear()
    test_recorded_real_run_produces_valid_events()
    await test_live_run_uses_the_tracking_event_for_subagents()
    test_lifecycle_events_are_valid()
    missing = SCHEMA_TYPES - SEEN_TYPES
    assert not missing, f"event types without a normalizer test: {sorted(missing)}"
