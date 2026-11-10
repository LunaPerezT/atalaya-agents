"""Service configuration (pydantic-settings).

Development secrets live outside the project folder; `ATALAYA_ENV_FILE` points to that file
(set by scripts/ejecutar.ps1). Secret fields use the provider's usual variable names; every
other setting uses the `ATALAYA_` prefix.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Literal, Self

from pydantic import (
    Field,
    SecretStr,
    ValidationError,
    ValidationInfo,
    field_validator,
    model_validator,
)
from pydantic_settings import BaseSettings, SettingsConfigDict

LlmTransport = Literal["anthropic", "openai", "google"]
Environment = Literal["development", "production"]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="ATALAYA_",
        # utf-8-sig: Notepad may save with a BOM, which would glue itself to the first name.
        env_file_encoding="utf-8-sig",
        extra="ignore",
        frozen=True,
        # A rejected value may be a key: errors name the field, never echo what it received.
        hide_input_in_errors=True,
    )

    # --- Service (phase 04). Fail-safe default: production.
    environment: Environment = "production"
    # Shared with the Worker to verify X-Internal-Token (HS256, >= 32 bytes).
    internal_token_secret: SecretStr | None = None
    # agent_runtime connection string (sslmode=verify-full in production). None = no
    # persistence, development only.
    database_url: SecretStr | None = None
    # Development only: connect with the local superuser and `SET ROLE agent_runtime`
    # (local Supabase, where the role is NOLOGIN).
    database_assume_role: bool = False
    # Development only: scripted model and fictitious search provider (no keys, no cost).
    demo_mode: bool = False
    max_concurrent_runs: int = Field(default=2, ge=1, le=20)
    heartbeat_s: float = Field(default=15.0, gt=0, le=60)
    hitl_timeout_owner_s: float = Field(default=1800.0, gt=0, le=7200)
    hitl_timeout_guest_s: float = Field(default=900.0, gt=0, le=7200)
    # USD per million tokens for the usage estimate (0 = unknown; billing is the provider's).
    llm_price_in_usd_per_mtok: float = Field(default=0.0, ge=0)
    llm_price_out_usd_per_mtok: float = Field(default=0.0, ge=0)
    # Per model, JSON: {"kimi-k3": [in, out], ...} (USD per million tokens). Wins over the pair
    # above; a model missing here falls back to it, or to the dearest listed model.
    llm_prices: dict[str, tuple[float, float]] = Field(default_factory=dict)
    # Owner runs: wrap up at this estimated cost and abort at 1.25x (needs prices). Guests pay
    # their own provider and keep only the token and time limits.
    max_cost_per_run_usd: float = Field(default=1.0, gt=0, le=50)
    # Owner runs: replaces the default of RunLimits.owner(). Guests keep theirs.
    max_seconds_per_run: float | None = Field(default=None, gt=0, le=3600)

    # --- Secrets (development keys; in production they come from the Worker per run)
    kimi_api_key: SecretStr | None = Field(default=None, validation_alias="KIMI_API_KEY")
    tavily_api_key: SecretStr | None = Field(default=None, validation_alias="TAVILY_API_KEY")
    firecrawl_api_key: SecretStr | None = Field(default=None, validation_alias="FIRECRAWL_API_KEY")

    # --- LLM (Kimi K3.1 through Moonshot's API)
    llm_transport: LlmTransport = "anthropic"
    kimi_anthropic_base_url: str = "https://api.moonshot.ai/anthropic"
    kimi_openai_base_url: str = "https://api.moonshot.ai/v1"
    coordinator_model: str = "kimi-k3.1-pro"
    # kimi-k3.1-pro-highspeed is not offered to every account tier: same model by default.
    worker_model: str = "kimi-k3.1-pro"
    llm_max_tokens: int = Field(default=16_000, ge=1_000, le=131_072)
    llm_timeout_s: float = Field(default=120.0, gt=0, le=600)
    # Short SDK retries; long waits on 429 come from ModelRetryMiddleware (core/models.py).
    llm_max_retries: int = Field(default=1, ge=0, le=10)
    # Requests per minute allowed by the provider account, shared by every model of the run
    # (Moonshot's lowest tier allows 3). None = no client-side throttling.
    llm_rpm: float | None = Field(default=None, gt=0, le=10_000)

    # --- Own MCP servers (phase 07): data folders with their signed indices
    mcp_enabled: bool = True
    placsp_data: Path | None = None  # ATALAYA_PLACSP_DATA
    sanciones_data: Path | None = None  # ATALAYA_SANCIONES_DATA
    # Download the signed indices (mcp/indices.py) into those folders at startup and every
    # 12 h. Only when config.INDEX_BASE_URL and INDEX_PUBLIC_KEY are set.
    index_updates: bool = True

    # --- Owner mode: Cloudflare AI Gateway (wired in phase 05)
    ai_gateway_base_url: str | None = None
    ai_gateway_token: SecretStr | None = None
    # Context compaction on a cheap model (owner runs only; guests stay on their own key).
    # Unset: deepagents' default, the agent's own model at about 170k tokens of context.
    summary_model: str | None = None
    # Anthropic-compatible AI Gateway route of that model; unset = the agents' route.
    summary_base_url: str | None = None
    summary_trigger_tokens: int = Field(default=30_000, ge=1_000, le=900_000)
    summary_keep_messages: int = Field(default=6, ge=2, le=50)
    summary_max_tokens: int = Field(default=2_000, ge=200, le=16_000)

    # --- LangSmith (phase 08, docs/06 §2). Owner runs only; guests bring their own key.
    langsmith_api_key: SecretStr | None = Field(default=None, validation_alias="LANGSMITH_API_KEY")
    langsmith_endpoint: str = "https://api.smith.langchain.com"
    # One project per environment: atalaya-dev, atalaya-staging, atalaya-prod.
    langsmith_project: str = "atalaya-dev"
    # Free text recorded in trace metadata (e.g. the git SHA of the image).
    app_version: str = "dev"

    # --- Search / extraction
    tavily_base_url: str = "https://api.tavily.com"
    # Optional fallback for search and extraction (used only if FIRECRAWL_API_KEY is set).
    firecrawl_base_url: str = "https://api.firecrawl.dev/v2"

    @field_validator("*", mode="before")
    @classmethod
    def _trim(cls, value: object, info: ValidationInfo) -> object:
        """Values pasted into hosting panels keep stray whitespace and the newline Windows'
        Set-Clipboard appends (phase 05, Render). A blank optional value means "not set"."""
        if not isinstance(value, str):
            return value
        value = value.strip()
        field = cls.model_fields.get(info.field_name or "")
        if value == "" and field is not None and field.default is None:
            return None
        return value

    @field_validator("llm_prices")
    @classmethod
    def _non_negative_prices(
        cls, value: dict[str, tuple[float, float]]
    ) -> dict[str, tuple[float, float]]:
        if any(p < 0 for pair in value.values() for p in pair):
            raise ValueError("prices must be >= 0")
        return value

    def price_for(self, model: str) -> tuple[float, float]:
        """USD per million tokens (input, output) for a model name; (0, 0) = unknown."""
        if model in self.llm_prices:
            return self.llm_prices[model]
        pair = (self.llm_price_in_usd_per_mtok, self.llm_price_out_usd_per_mtok)
        if any(pair) or not self.llm_prices:
            return pair
        # The provider may answer with a slightly different id: assume the dearest one.
        return max(self.llm_prices.values(), key=lambda p: p[0] + p[1])

    @model_validator(mode="after")
    def _development_only_switches(self) -> Self:
        if self.environment == "production" and (self.demo_mode or self.database_assume_role):
            raise ValueError("demo_mode and database_assume_role are development-only")
        return self

    @field_validator("summary_base_url")
    @classmethod
    def _summary_route_is_https(cls, value: str | None) -> str | None:
        if value is not None and not value.startswith("https://"):
            raise ValueError("must be an https URL")
        return value


def env_file_path() -> Path | None:
    raw = os.environ.get("ATALAYA_ENV_FILE")
    return Path(raw) if raw else None


def env_file_variable_names(env_file: Path) -> list[str]:
    """Variable names in the env file, never their values (for diagnostics)."""
    names: list[str] = []
    for line in env_file.read_text("utf-8-sig").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        name = line.split("=", 1)[0].strip().removeprefix("export ").strip()
        names.append(name)
    return names


def load_settings(env_file: Path | None = None) -> Settings:
    """Build settings from the environment plus, if present, the file in ATALAYA_ENV_FILE."""
    if env_file is None:
        env_file = env_file_path()
    if env_file is not None and not env_file.is_file():
        # The path is not secret (the file contents are): show it so a typo is easy to spot.
        raise FileNotFoundError(f"ATALAYA_ENV_FILE points to a missing file: {env_file}")
    try:
        return Settings(_env_file=env_file)
    except ValidationError as exc:
        # One line a hosting log shows whole: variable and reason, no values.
        problems = "; ".join(
            f"{'.'.join(str(p) for p in err['loc']) or 'settings'}: {err['msg']}"
            for err in exc.errors(include_input=False, include_url=False)
        )
        raise SettingsError(f"Invalid configuration (ATALAYA_* variables): {problems}") from None


class SettingsError(RuntimeError):
    """Configuration that cannot start the service; the message never contains values."""
