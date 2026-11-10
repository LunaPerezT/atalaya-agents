"""Shared setup of the evaluation commands: settings, LangSmith client and judge model.

Keys come from the environment (CI secrets) or from the file in ATALAYA_ENV_FILE (outside
the project folder, loaded by scripts/ejecutar.ps1). They are never printed.
"""

from __future__ import annotations

import sys
import uuid
from typing import Any

from atalaya_agent.core.models import build_chat_model, make_rate_limiter
from atalaya_agent.core.settings import Settings, load_settings
from atalaya_agent.credentials.vault import CredentialVault
from atalaya_agent.evaluation.judges import ModelJudge

if sys.platform == "win32":
    # Windows consoles default to a legacy code page; the tables use accents and symbols.
    sys.stdout.reconfigure(encoding="utf-8")  # type: ignore[union-attr]


def settings() -> Settings:
    return load_settings()


def langsmith_client(cfg: Settings) -> Any:
    from langsmith import Client
    from langsmith.anonymizer import create_secret_anonymizer

    if cfg.langsmith_api_key is None:
        raise SystemExit("Falta LANGSMITH_API_KEY (entorno o ATALAYA_ENV_FILE).")
    return Client(
        api_url=cfg.langsmith_endpoint,
        api_key=cfg.langsmith_api_key.get_secret_value(),
        anonymizer=create_secret_anonymizer(),
    )


def judge(cfg: Settings) -> ModelJudge:
    """The judge uses the worker model with the development key (same rate limiter)."""
    if cfg.kimi_api_key is None:
        raise SystemExit("Falta KIMI_API_KEY para los evaluadores LLM (o usa --sin-juez).")
    vault = CredentialVault(run_id=f"judge-{uuid.uuid4()}")
    vault.put("llm", cfg.kimi_api_key)
    model = build_chat_model(
        "worker", settings=cfg, vault=vault, mode="guest", rate_limiter=make_rate_limiter(cfg)
    )
    return ModelJudge(model)
