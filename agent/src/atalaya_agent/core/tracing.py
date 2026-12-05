"""LangSmith tracing per run (docs/06 §2; SEC-03, SEC-06).

- Owner runs trace to the owner's project of this environment (`atalaya-dev|staging|prod`)
  when the container has LANGSMITH_API_KEY.
- Guest runs trace only with the guest's own key, to the guest's project. Without it nothing
  is traced, even if LANGSMITH_TRACING is set in the environment: every run streams inside a
  `tracing_context` that either enables exactly one explicit tracer or disables tracing.
- Metadata: run id, skill and its version, mode, hashed user id, app and prompt versions,
  models. Never credentials, e-mails or (for guests) the target.
- Second barrier behind our own redaction: a client-side anonymizer that removes the run's
  vault values and known key patterns from inputs, outputs and metadata before upload.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import logging
import uuid
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any

from langchain_core.tracers.langchain import LangChainTracer
from langsmith import Client
from langsmith.anonymizer import create_anonymizer, create_secret_anonymizer
from langsmith.run_helpers import tracing_context

from atalaya_agent.core.prompts import PROMPT_VERSION
from atalaya_agent.security.redact import Redactor
from atalaya_agent.tools.registry import skill_files

log = logging.getLogger("atalaya.tracing")

ClientFactory = Callable[..., Any]


def hash_user(user_id: str) -> str:
    return hashlib.sha256(f"atalaya-user:{user_id}".encode()).hexdigest()[:16]


def skill_version(skill: str) -> str:
    digest = hashlib.sha256()
    for path, text in sorted(skill_files(skill).items()):
        digest.update(path.encode())
        digest.update(text.encode())
    return digest.hexdigest()[:12]


def trace_metadata(
    *,
    run_id: str,
    user_id: str,
    skill: str,
    mode: str,
    target: Mapping[str, Any],
    coordinator_model: str,
    worker_model: str,
    app_version: str,
) -> dict[str, str]:
    metadata = {
        "run_id": run_id,
        "skill": skill,
        "skill_version": skill_version(skill),
        "mode": mode,
        "user_hash": hash_user(user_id),
        "app_version": app_version,
        "prompt_version": PROMPT_VERSION,
        "coordinator_model": coordinator_model,
        "worker_model": worker_model,
    }
    if mode == "owner":
        # Guests: the target is theirs and goes only to their own project's inputs.
        metadata["target"] = str(target.get("name") or target.get("url") or "")[:120]
    return metadata


def anonymizer_for(redactor: Redactor) -> Callable[[Any], Any]:
    ours = create_anonymizer(lambda text, _path: redactor.redact_text(text), max_depth=24)
    known = create_secret_anonymizer()
    return lambda data: known(ours(data))


@dataclass
class RunTracing:
    """Tracing of one run. `tracer` is None when the run must not be traced."""

    tracer: LangChainTracer | None = None
    project: str | None = None
    client: Any = None
    root_run_id: str | None = None
    _url: str | None = field(default=None, repr=False)

    @property
    def enabled(self) -> bool:
        return self.tracer is not None

    @contextlib.contextmanager
    def context(self) -> Iterator[None]:
        if self.tracer is None:
            with tracing_context(enabled=False):
                yield
            return
        with tracing_context(enabled=True, client=self.client, project_name=self.project):
            yield

    def callbacks(self) -> list[Any]:
        return [self.tracer] if self.tracer is not None else []

    def next_root_id(self) -> str | None:
        """Root run id for the next graph segment; the first one is the run's trace link."""
        if self.tracer is None:
            return None
        root = str(uuid.uuid4())
        if self.root_run_id is None:
            self.root_run_id = root
        return root

    async def url(self) -> str | None:
        if self.tracer is None or self.root_run_id is None:
            return None
        if self._url is None:
            run = SimpleNamespace(id=uuid.UUID(self.root_run_id), session_id=None)
            try:
                self._url = await asyncio.to_thread(
                    self.client.get_run_url, run=run, project_name=self.project
                )
            except Exception as exc:  # noqa: BLE001 - a missing link never fails a run
                log.warning("LangSmith run URL unavailable: %s", type(exc).__name__)
        return self._url

    async def close(self) -> None:
        if self.tracer is None:
            return
        try:
            await asyncio.to_thread(self.tracer.wait_for_futures)
            await asyncio.to_thread(self.client.flush)
        except Exception as exc:  # noqa: BLE001
            log.warning("LangSmith flush failed: %s", type(exc).__name__)


def build_tracing(
    *,
    mode: str,
    api_key: str | None,
    project: str | None,
    endpoint: str,
    metadata: Mapping[str, str],
    tags: list[str],
    redactor: Redactor,
    client_factory: ClientFactory = Client,
) -> RunTracing:
    """`api_key` is the owner's key (owner mode) or the guest's own key; None = no tracing."""
    if not api_key or not project:
        return RunTracing()
    client = client_factory(api_url=endpoint, api_key=api_key, anonymizer=anonymizer_for(redactor))
    tracer = LangChainTracer(
        client=client, project_name=project, metadata=dict(metadata), tags=list(tags)
    )
    return RunTracing(tracer=tracer, project=project, client=client)
