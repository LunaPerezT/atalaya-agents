"""Fakes for the service tests: an in-memory RunStore, token minting and scripted builders."""

from __future__ import annotations

import time
import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field, replace
from typing import Any

import jwt
from langgraph.checkpoint.base import BaseCheckpointSaver
from pydantic import SecretStr

from atalaya_agent.api.auth import INTERNAL_AUDIENCE, INTERNAL_ISSUER
from atalaya_agent.core.factory import AgentBundle, build_agent
from atalaya_agent.core.limits import RunBudget
from atalaya_agent.core.runner import AgentBuilder, RunSpec
from atalaya_agent.core.settings import Settings
from atalaya_agent.credentials.vault import CredentialVault
from atalaya_agent.db import UPDATABLE, RunRow
from tests.conftest import FakeProvider
from tests.scripted import ScriptedModel

SECRET = "service-test-secret-0123456789abcdefghijklmnop"
USER_ID = str(uuid.uuid4())


def settings(**overrides: Any) -> Settings:
    base: dict[str, Any] = {
        "environment": "development",
        "internal_token_secret": SecretStr(SECRET),
        "heartbeat_s": 0.05,
    }
    base.update(overrides)
    return Settings(**base)


def token(run_id: str, *, mode: str = "guest", user_id: str = USER_ID, **claims: Any) -> str:
    now = int(time.time())
    payload = {
        "iss": INTERNAL_ISSUER,
        "aud": INTERNAL_AUDIENCE,
        "iat": now,
        "exp": now + 60,
        "run_id": run_id,
        "user_id": user_id,
        "mode": mode,
        **claims,
    }
    return jwt.encode(payload, SECRET, algorithm="HS256")


@dataclass
class FakeStore:
    rows: dict[str, RunRow] = field(default_factory=dict)
    events: list[dict[str, Any]] = field(default_factory=list)
    reports: list[dict[str, Any]] = field(default_factory=list)
    files: list[tuple[str, int, str, str]] = field(default_factory=list)
    updates: list[dict[str, Any]] = field(default_factory=list)

    def add_run(
        self,
        run_id: str,
        *,
        mode: str = "guest",
        skill: str = "inteligencia-comercial",
        user_id: str = USER_ID,
    ) -> None:
        self.rows[run_id] = RunRow(
            id=run_id,
            user_id=user_id,
            mode=mode,
            skill=skill,
            target={"name": "Acme S.A."},
            status="queued",
            runtime_state={},
            model_config={},
        )

    async def insert_events(self, run_id: str, events: Sequence[dict[str, Any]]) -> None:
        seqs = {e["seq"] for e in self.events if e["run_id"] == run_id}
        self.events += [e for e in events if e["seq"] not in seqs]

    async def insert_files(
        self, run_id: str, attempt: int, files: Sequence[tuple[str, str]]
    ) -> None:
        self.files += [(run_id, attempt, path, content) for path, content in files]

    async def get_run(self, run_id: str) -> RunRow | None:
        return self.rows.get(run_id)

    async def update_run(self, run_id: str, **fields: Any) -> None:
        assert set(fields) <= UPDATABLE
        self.updates.append({"run_id": run_id, **fields})
        row = self.rows[run_id]
        known = {k: v for k, v in fields.items() if k in {"status", "runtime_state"}}
        self.rows[run_id] = replace(row, **known)

    async def insert_report(self, **report: Any) -> None:
        self.reports.append(report)

    def run_events(self, run_id: str) -> list[dict[str, Any]]:
        return sorted((e for e in self.events if e["run_id"] == run_id), key=lambda e: e["seq"])


def scripted_builder(
    coordinator: Callable[[], ScriptedModel],
    worker: Callable[[], ScriptedModel],
    provider: Callable[[], FakeProvider],
) -> AgentBuilder:
    def build(
        spec: RunSpec,
        vault: CredentialVault,
        checkpointer: BaseCheckpointSaver[Any],
        budget: RunBudget | None,
    ) -> AgentBundle:
        return build_agent(
            spec.skill,
            "guest",
            vault,
            spec.limits,
            settings=Settings(),
            search=provider(),
            coordinator_model=coordinator(),
            worker_model=worker(),
            checkpointer=checkpointer,
            budget=budget,
        )

    return build
