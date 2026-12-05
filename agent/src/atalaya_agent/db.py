"""Postgres access with the `agent_runtime` role (docs/04 §6; SEC-32, SEC-35).

Every statement runs inside a transaction that first sets `app.run_id` (and `search_path`
for the checkpointer) with `set_config(..., true)`: transaction-local, so it also works
through Supabase's pooler in transaction mode and never leaks to another run on a reused
connection. RLS only lets the role touch the run in `app.run_id`.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Protocol

from langgraph.checkpoint.postgres import _ainternal
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from langgraph.checkpoint.serde.base import SerializerProtocol
from psycopg import AsyncConnection, AsyncCursor, sql
from psycopg.rows import DictRow, dict_row
from psycopg.types.json import Jsonb
from psycopg_pool import AsyncConnectionPool
from pydantic import SecretStr

_SCOPE = (
    "select set_config('app.run_id', %s, true), "
    "set_config('search_path', 'langgraph, pg_catalog', true)"
)
RUN_COLUMNS = (
    "id",
    "user_id",
    "mode",
    "skill",
    "target",
    "status",
    "runtime_state",
    "model_config",
)
UPDATABLE = frozenset(
    {
        "status",
        "tokens_in",
        "tokens_out",
        "cost_usd_estimate",
        "langsmith_url",
        "error_code",
        "started_at",
        "finished_at",
        "runtime_state",
    }
)
_JSON_COLUMNS = frozenset({"runtime_state"})


RUNTIME_ROLE = "agent_runtime"


class WrongDatabaseRoleError(RuntimeError):
    pass


def make_pool(
    dsn: SecretStr, *, max_size: int = 4, assume_role: bool = False
) -> AsyncConnectionPool[Any]:
    """Not opened yet: call `await pool.open()`. No prepared statements (pooler friendly).

    `assume_role` (development only, settings validator): the DSN is local Supabase's
    superuser and every connection does `SET ROLE agent_runtime`, so RLS and grants are
    exactly those of production."""

    async def configure(conn: AsyncConnection[Any]) -> None:
        await conn.execute(sql.SQL("set role {}").format(sql.Identifier(RUNTIME_ROLE)))

    return AsyncConnectionPool(
        dsn.get_secret_value(),
        min_size=1,
        max_size=max_size,
        open=False,
        kwargs={"autocommit": True, "prepare_threshold": None, "row_factory": dict_row},
        configure=configure if assume_role else None,
        name="agent-runtime",
    )


@asynccontextmanager
async def run_scope(conn: AsyncConnection[Any], run_id: str) -> AsyncIterator[AsyncConnection[Any]]:
    async with conn.transaction():
        await conn.execute(_SCOPE, (run_id,))
        yield conn


class RunScopedPostgresSaver(AsyncPostgresSaver):
    """AsyncPostgresSaver confined to one run: each cursor opens a transaction with the run
    scope set. The tables already exist (migration), so `setup()` is never called."""

    def __init__(
        self,
        conn: _ainternal.Conn,
        run_id: str,
        *,
        serde: SerializerProtocol | None = None,
    ) -> None:
        super().__init__(conn, serde=serde)
        self.run_id = run_id

    @asynccontextmanager
    async def _cursor(self, *, pipeline: bool = False) -> AsyncIterator[AsyncCursor[DictRow]]:
        async with (
            self.lock,
            _ainternal.get_connection(self.conn) as conn,
            conn.transaction(),
            conn.cursor(binary=True, row_factory=dict_row) as cur,
        ):
            await cur.execute(_SCOPE, (self.run_id,))
            yield cur

    async def setup(self) -> None:  # pragma: no cover - guard
        raise RuntimeError("agent_runtime has no DDL rights; tables come from migrations")


@dataclass(frozen=True)
class RunRow:
    id: str
    user_id: str
    mode: str
    skill: str
    target: dict[str, Any]
    status: str
    runtime_state: dict[str, Any]
    model_config: dict[str, Any]


class RunStore(Protocol):
    async def insert_events(self, run_id: str, events: Sequence[dict[str, Any]]) -> None: ...
    async def insert_files(
        self, run_id: str, attempt: int, files: Sequence[tuple[str, str]]
    ) -> None: ...
    async def get_run(self, run_id: str) -> RunRow | None: ...
    async def update_run(self, run_id: str, **fields: Any) -> None: ...
    async def insert_report(
        self,
        *,
        run_id: str,
        user_id: str,
        report_id: str,
        title: str,
        content_md: str,
        sources: list[dict[str, Any]],
        confidence: dict[str, Any],
        decision: dict[str, Any] | None,
    ) -> None: ...


class PostgresRunStore:
    def __init__(self, pool: AsyncConnectionPool[Any]) -> None:
        self.pool = pool

    async def check_role(self) -> None:
        """Fail closed at startup if the service is not running as agent_runtime (SEC-32)."""
        async with self.pool.connection() as conn:
            cur = await conn.execute("select current_user as role")
            row = await cur.fetchone()
        if row is None or row["role"] != RUNTIME_ROLE:
            raise WrongDatabaseRoleError("The agent must connect as agent_runtime")

    async def insert_events(self, run_id: str, events: Sequence[dict[str, Any]]) -> None:
        rows = [
            (
                run_id,
                e["seq"],
                datetime.fromisoformat(e["ts"].replace("Z", "+00:00")),
                e["type"],
                # Lifecycle events without an agent: JSON null (the column is NOT NULL).
                Jsonb(e.get("agent")),
                e["visibility"],
                Jsonb(e["payload"]),
            )
            for e in events
        ]
        async with (
            self.pool.connection() as conn,
            run_scope(conn, run_id),
            conn.cursor() as cur,
        ):
            await cur.executemany(
                "insert into public.run_events "
                "(run_id, seq, ts, type, agent, visibility, payload) "
                # No ON CONFLICT: agent_runtime cannot read run_events (it needs no
                # arbiter), and a batch is atomic, so a retried batch never half-exists.
                "values (%s, %s, %s, %s, %s, %s, %s)",
                rows,
            )

    async def insert_files(
        self, run_id: str, attempt: int, files: Sequence[tuple[str, str]]
    ) -> None:
        rows = [
            (run_id, attempt, path, content, len(content.encode("utf-8")))
            for path, content in files
        ]
        async with (
            self.pool.connection() as conn,
            run_scope(conn, run_id),
            conn.cursor() as cur,
        ):
            await cur.executemany(
                "insert into public.run_files (run_id, attempt, path, content, size_bytes) "
                "values (%s, %s, %s, %s, %s)",
                rows,
            )

    async def get_run(self, run_id: str) -> RunRow | None:
        query = sql.SQL("select {} from public.runs where id = %s").format(
            sql.SQL(", ").join(map(sql.Identifier, RUN_COLUMNS))
        )
        async with self.pool.connection() as conn, run_scope(conn, run_id):
            cur = await conn.execute(query, (run_id,))
            row = await cur.fetchone()
        if row is None:
            return None
        data: Mapping[str, Any] = row
        values: dict[str, Any] = {
            k: (str(data[k]) if k in {"id", "user_id"} else data[k]) for k in RUN_COLUMNS
        }
        return RunRow(**values)

    async def update_run(self, run_id: str, **fields: Any) -> None:
        unknown = set(fields) - UPDATABLE
        if unknown:
            raise ValueError(f"Columns not updatable by the runtime: {sorted(unknown)}")
        if not fields:
            return
        assignments = sql.SQL(", ").join(
            sql.SQL("{} = %s").format(sql.Identifier(name)) for name in fields
        )
        values = [Jsonb(v) if k in _JSON_COLUMNS else v for k, v in fields.items()]
        async with self.pool.connection() as conn, run_scope(conn, run_id):
            await conn.execute(
                sql.SQL("update public.runs set {} where id = %s").format(assignments),
                (*values, run_id),
            )

    async def insert_report(
        self,
        *,
        run_id: str,
        user_id: str,
        report_id: str,
        title: str,
        content_md: str,
        sources: list[dict[str, Any]],
        confidence: dict[str, Any],
        decision: dict[str, Any] | None,
    ) -> None:
        async with self.pool.connection() as conn, run_scope(conn, run_id):
            await conn.execute(
                "insert into public.reports "
                "(id, run_id, user_id, title, content_md, sources, confidence, decision) "
                "values (%s, %s, %s, %s, %s, %s, %s, %s)",
                (
                    report_id,
                    run_id,
                    user_id,
                    title,
                    content_md,
                    Jsonb(sources),
                    Jsonb(confidence),
                    Jsonb(decision) if decision is not None else None,
                ),
            )
