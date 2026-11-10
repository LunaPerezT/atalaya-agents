"""Run-scoped runtime context (LangGraph `context_schema`).

This is how tools get credentials and services without the model seeing them (SEC-03): the
context is injected into `ToolRuntime.context`, is never part of the tool schema and is not
written to checkpoints.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from atalaya_agent.core.limits import RunBudget
from atalaya_agent.credentials.vault import CredentialVault
from atalaya_agent.security.urls import Resolver, default_resolve
from atalaya_agent.tools.provider import SearchProvider

if TYPE_CHECKING:
    from atalaya_agent.evaluation.cassette import ToolCassette


@dataclass(frozen=True)
class RunContext:
    run_id: str
    vault: CredentialVault = field(repr=False)
    search: SearchProvider = field(repr=False)
    budget: RunBudget
    resolve: Resolver = field(default=default_resolve, repr=False)
    # Evaluations only (phase 08): recorded tool answers. Always None in the service.
    cassette: ToolCassette | None = field(default=None, repr=False)
