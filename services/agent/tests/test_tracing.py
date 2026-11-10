"""LangSmith tracing per run (phase 08, docs/06 §2; SEC-03, SEC-06).

No test reaches LangSmith: the client's upload methods are replaced on the class, so both our
explicit tracer and any tracer LangChain would add from the environment are captured.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest
from langgraph.checkpoint.memory import InMemorySaver
from langsmith import Client
from pydantic import SecretStr

from atalaya_agent.api.models import GuestCredentials
from atalaya_agent.core.factory import AgentBundle, build_agent
from atalaya_agent.core.limits import RunBudget
from atalaya_agent.core.runner import Decision, RunManager, RunSpec
from atalaya_agent.core.tracing import anonymizer_for, hash_user, skill_version
from atalaya_agent.credentials.vault import CredentialVault
from atalaya_agent.dev.demo import DemoChatModel, DemoSearchProvider
from atalaya_agent.security.redact import Redactor
from tests.service_fakes import settings

OWNER_LS_KEY = "lsv2_pt_ownerTEST0123456789abcdef0123456789_aa11"  # gitleaks:allow (fake)
GUEST_LS_KEY = "lsv2_pt_guestTEST0123456789abcdef0123456789_bb22"  # gitleaks:allow (fake)
GUEST_LLM_KEY = "sk-guestTESTllm0123456789abcdefghij"  # gitleaks:allow (fake)
GUEST_SEARCH_KEY = "tvly-guest-test-0123456789abcdef"  # gitleaks:allow (fake)
ENV_LS_KEY = "lsv2_pt_envTEST0123456789abcdef0123456789_cc33"  # gitleaks:allow (fake)
RUN_URL = "https://smith.example/o/x/projects/p/y/r/z"


class Captured:
    def __init__(self) -> None:
        self.clients: list[dict[str, Any]] = []
        self.runs: list[dict[str, Any]] = []


@pytest.fixture
def captured(monkeypatch: pytest.MonkeyPatch) -> Captured:
    cap = Captured()
    # The environment asks for tracing: only our explicit decision may count.
    monkeypatch.setenv("LANGSMITH_TRACING", "true")
    monkeypatch.setenv("LANGSMITH_API_KEY", ENV_LS_KEY)
    monkeypatch.setenv("LANGSMITH_ENDPOINT", "https://langsmith.invalid")
    original_init = Client.__init__

    def init(self: Client, *args: Any, **kwargs: Any) -> None:
        cap.clients.append({k: v for k, v in kwargs.items() if k != "anonymizer"})
        kwargs["auto_batch_tracing"] = False
        original_init(self, *args, **kwargs)

    def create_run(
        self: Client, name: str, inputs: dict[str, Any], run_type: str, **kw: Any
    ) -> None:
        cap.runs.append({"name": name, "inputs": inputs, "run_type": run_type, **kw})

    monkeypatch.setattr(Client, "__init__", init)
    monkeypatch.setattr(Client, "create_run", create_run)
    monkeypatch.setattr(Client, "update_run", lambda self, *a, **k: None)
    monkeypatch.setattr(Client, "flush", lambda self: None)
    monkeypatch.setattr(Client, "get_run_url", lambda self, **k: RUN_URL)
    return cap


def _builder(
    spec: RunSpec, vault: CredentialVault, saver: Any, budget: RunBudget | None
) -> AgentBundle:
    return build_agent(
        spec.skill,
        "guest",
        vault,
        spec.limits,
        settings=settings(),
        search=DemoSearchProvider(),
        coordinator_model=DemoChatModel(role="coordinator", skill=spec.skill),
        worker_model=DemoChatModel(role="worker", skill=spec.skill),
        checkpointer=saver,
        budget=budget,
    )


class _Manager(RunManager):
    """Owner runs get a fixed development vault (no AI Gateway in tests)."""

    def _vault(self, spec: RunSpec, credentials: GuestCredentials | None) -> CredentialVault:
        if spec.mode == "guest":
            return super()._vault(spec, credentials)
        vault = CredentialVault(run_id=spec.run_id)
        vault.put("llm", SecretStr("sk-ownerTESTllm0123456789abcdefghij"))
        vault.put("search", SecretStr("tvly-owner-test-0123456789abcdef"))
        return vault


async def _run(
    manager: RunManager, mode: str, creds: GuestCredentials | None
) -> list[dict[str, Any]]:
    spec = manager.spec_for(
        run_id="00000000-0000-4000-8000-0000000000c1",
        user_id="user-secret-id",
        skill="inteligencia-comercial",
        target={"name": "Alcor Ingeniería SL"},
        mode=mode,  # type: ignore[arg-type]
        limits=None,
        coordinator=None,
        workers=None,
    )
    handle = await manager.start(spec, creds)
    async for event in handle.sink.subscribe():
        if event["type"] == "hitl.requested":
            await manager.resume(spec.run_id, spec.user_id, Decision("approve"), creds)
    await asyncio.wait_for(handle.done.wait(), 30)
    return handle.sink.log


def _guest_creds(langsmith: bool) -> GuestCredentials:
    body: dict[str, Any] = {
        "llm": [{"provider": "moonshot", "api_key": GUEST_LLM_KEY}],
        "search": {"provider": "tavily", "api_key": GUEST_SEARCH_KEY},
    }
    if langsmith:
        body["langsmith"] = {"api_key": GUEST_LS_KEY, "project": "mi-proyecto"}
    return GuestCredentials.model_validate(body)


def _manager(**overrides: Any) -> RunManager:
    return _Manager(
        settings(**overrides),
        store=None,
        checkpointer_factory=lambda _: InMemorySaver(),
        builder=_builder,
    )


async def test_guest_without_langsmith_key_is_never_traced(captured: Captured) -> None:
    events = await _run(_manager(), "guest", _guest_creds(langsmith=False))
    assert events[-1]["type"] == "run.completed"
    assert captured.runs == [] and captured.clients == []
    assert "langsmith_url" not in events[-1]["payload"]


async def test_owner_run_is_traced_with_metadata_and_link(captured: Captured) -> None:
    manager = _manager(
        langsmith_api_key=SecretStr(OWNER_LS_KEY), langsmith_project="atalaya-staging"
    )
    events = await _run(manager, "owner", None)
    assert [c["api_key"] for c in captured.clients] == [OWNER_LS_KEY]
    roots = [r for r in captured.runs if r.get("parent_run_id") is None]
    assert roots and roots[0]["name"] == "atalaya:inteligencia-comercial"
    assert {r["session_name"] for r in captured.runs} == {"atalaya-staging"}
    metadata = roots[0]["extra"]["metadata"]
    assert metadata["user_hash"] == hash_user("user-secret-id")
    assert metadata["skill_version"] == skill_version("inteligencia-comercial")
    assert metadata["target"] == "Alcor Ingeniería SL" and metadata["mode"] == "owner"
    dumped = json.dumps(captured.runs, default=str)
    assert "user-secret-id" not in dumped
    assert all(k not in dumped for k in (OWNER_LS_KEY, "sk-ownerTESTllm", "tvly-owner-test"))
    assert events[-1]["payload"]["langsmith_url"] == RUN_URL


async def test_guest_with_own_key_traces_to_their_project_without_target(
    captured: Captured,
) -> None:
    await _run(_manager(langsmith_api_key=SecretStr(OWNER_LS_KEY)), "guest", _guest_creds(True))
    # The owner's key is configured but a guest run never uses it (SEC-06).
    assert [c["api_key"] for c in captured.clients] == [GUEST_LS_KEY]
    assert {r["session_name"] for r in captured.runs} == {"mi-proyecto"}
    root = next(r for r in captured.runs if r.get("parent_run_id") is None)
    assert "target" not in root["extra"]["metadata"]
    dumped = json.dumps(captured.runs, default=str)
    assert all(k not in dumped for k in (GUEST_LS_KEY, GUEST_LLM_KEY, GUEST_SEARCH_KEY))


def test_anonymizer_removes_vault_values_and_known_keys() -> None:
    redactor = Redactor([GUEST_LLM_KEY])
    clean = anonymizer_for(redactor)(
        {
            "messages": [{"content": f"error 401 para {GUEST_LLM_KEY[:20]}…"}],
            "meta": {"note": f"clave {OWNER_LS_KEY}", "gh": "ghp_" + "a" * 36},
        }
    )
    dumped = json.dumps(clean)
    assert GUEST_LLM_KEY[:20] not in dumped and OWNER_LS_KEY not in dumped
    assert "ghp_" + "a" * 36 not in dumped
