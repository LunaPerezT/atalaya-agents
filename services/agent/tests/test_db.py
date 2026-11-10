"""Against local Supabase (docs/04 §6): the agent_runtime role through the real pool, the
run-scoped checkpointer and a full run persisted in runs / run_events / reports.

Skipped unless ATALAYA_TEST_DATABASE_URL points to local Supabase's superuser, e.g.
postgresql://postgres:postgres@127.0.0.1:54322/postgres (public local default, no secret).
The service connects with `SET ROLE agent_runtime`, as in production's grants and RLS.
"""

from __future__ import annotations

import asyncio
import os
import uuid
from collections.abc import AsyncIterator
from typing import Any

import psycopg
import pytest
from psycopg.rows import dict_row
from pydantic import SecretStr

from atalaya_agent.core.runner import Decision, RunManager
from atalaya_agent.db import PostgresRunStore, RunScopedPostgresSaver, make_pool
from tests.conftest import FAKE_LLM_KEY, FAKE_SEARCH_KEY
from tests.service_fakes import scripted_builder, settings
from tests.test_agent import happy_path_models, provider

DSN = os.environ.get("ATALAYA_TEST_DATABASE_URL")
pytestmark = [
    pytest.mark.db,
    pytest.mark.skipif(not DSN, reason="ATALAYA_TEST_DATABASE_URL not set"),
]


async def admin(query: str, *params: Any) -> list[dict[str, Any]]:
    assert DSN
    async with await psycopg.AsyncConnection.connect(DSN, autocommit=True) as conn:
        cur = conn.cursor(row_factory=dict_row)
        await cur.execute(query, params)
        return await cur.fetchall() if cur.description else []


async def new_run(mode: str = "guest") -> tuple[str, str]:
    user_id, run_id = str(uuid.uuid4()), str(uuid.uuid4())
    await admin(
        "insert into auth.users (id, instance_id, aud, role, email, raw_app_meta_data, "
        "raw_user_meta_data, is_anonymous, created_at, updated_at) values "
        "(%s, '00000000-0000-0000-0000-000000000000', 'authenticated', 'authenticated', null, "
        "'{}', '{}', true, now(), now())",
        user_id,
    )
    await admin(
        "insert into public.runs (id, user_id, mode, skill, target) "
        "values (%s, %s, %s, 'inteligencia-comercial', '{\"name\": \"Acme S.A.\"}')",
        run_id,
        user_id,
        mode,
    )
    return run_id, user_id


@pytest.fixture
async def pool() -> AsyncIterator[Any]:
    assert DSN
    p = make_pool(SecretStr(DSN), assume_role=True)
    await p.open(wait=True, timeout=10)
    yield p
    await p.close()


async def test_pool_runs_as_agent_runtime(pool: Any) -> None:
    store = PostgresRunStore(pool)
    await store.check_role()
    run_id, _ = await new_run()
    other_id, _ = await new_run()
    row = await store.get_run(run_id)
    assert row is not None and row.status == "queued"
    # RLS: the scope of one run never sees another.
    async with pool.connection() as conn, conn.transaction():
        await conn.execute("select set_config('app.run_id', %s, true)", (run_id,))
        cur = await conn.execute("select id from public.runs")
        assert [str(r["id"]) for r in await cur.fetchall()] == [run_id]
    with pytest.raises(ValueError, match="not updatable"):
        await store.update_run(run_id, user_id=other_id)


async def test_full_run_is_persisted_with_the_runtime_role(pool: Any) -> None:
    run_id, user_id = await new_run()
    other_id, _ = await new_run()
    store = PostgresRunStore(pool)
    coordinator, worker = happy_path_models()
    manager = RunManager(
        settings(heartbeat_s=0.2),
        store=store,
        checkpointer_factory=lambda rid: RunScopedPostgresSaver(pool, rid),
        builder=scripted_builder(lambda: coordinator, lambda: worker, provider),
    )
    from atalaya_agent.api.models import GuestCredentials

    creds = GuestCredentials.model_validate(
        {
            "llm": [{"provider": "moonshot", "api_key": FAKE_LLM_KEY}],
            "search": {"provider": "tavily", "api_key": FAKE_SEARCH_KEY},
        }
    )
    spec = manager.spec_for(
        run_id=run_id,
        user_id=user_id,
        skill="inteligencia-comercial",
        target={"name": "Acme S.A."},
        mode="guest",
        limits=None,
        coordinator=None,
        workers=None,
    )
    handle = await manager.start(spec, creds)
    # The handle changes before the row does: wait for what the database says.
    for _ in range(500):
        (row,) = await admin("select status, runtime_state from public.runs where id = %s", run_id)
        if row["status"] == "awaiting_approval":
            break
        await asyncio.sleep(0.02)
    assert row["status"] == "awaiting_approval"
    assert row["runtime_state"]["interrupt"]["id"]

    await manager.resume(run_id, user_id, Decision("approve"), None)
    await asyncio.wait_for(handle.done.wait(), 20)
    await manager.shutdown()

    (run,) = await admin(
        "select status, started_at, finished_at, error_code from public.runs where id = %s", run_id
    )
    assert run["status"] == "completed" and run["finished_at"] is not None
    assert run["error_code"] is None
    events = await admin(
        "select seq, type, agent, payload from public.run_events where run_id = %s order by seq",
        run_id,
    )
    live = [e for e in handle.sink.log if e["type"] != "heartbeat"]
    assert [e["seq"] for e in events] == [e["seq"] for e in live]
    assert events[-1]["type"] == "run.completed"
    assert events[0]["agent"] is None  # run.preparing: JSON null
    (report,) = await admin(
        "select id, user_id, title, content_md, decision from public.reports where run_id = %s",
        run_id,
    )
    assert str(report["user_id"]) == user_id
    assert report["decision"]["decision"] == "approve"
    ready = next(e for e in events if e["type"] == "report.ready")
    assert ready["payload"]["report_id"] == str(report["id"])

    # The scripted run writes no notes: this checks that the runtime role can save them.
    await store.insert_files(run_id, 1, [("/notas/a.md", "nota completa")])
    notes = await admin("select path, content from public.run_files where run_id = %s", run_id)
    assert [(n["path"], n["content"]) for n in notes] == [("/notas/a.md", "nota completa")]

    checkpoints = await admin(
        "select distinct thread_id from langgraph.checkpoints where thread_id in (%s, %s)",
        run_id,
        other_id,
    )
    assert [c["thread_id"] for c in checkpoints] == [run_id]

    everything = (
        str(events)
        + str(report)
        + str(await admin("select * from langgraph.checkpoint_blobs where thread_id = %s", run_id))
    )
    assert FAKE_LLM_KEY not in everything and FAKE_SEARCH_KEY not in everything


async def test_checkpointer_cannot_read_another_run(pool: Any) -> None:
    run_a, _ = await new_run()
    run_b, _ = await new_run()
    await admin(
        "insert into langgraph.checkpoints (thread_id, checkpoint_id, checkpoint) "
        "values (%s, 'c1', '{}')",
        run_b,
    )
    saver = RunScopedPostgresSaver(pool, run_a)
    found = await saver.aget_tuple({"configurable": {"thread_id": run_b, "checkpoint_ns": ""}})
    assert found is None
