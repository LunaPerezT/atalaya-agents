"""LLM providers an agent can run on (ADR-010). Hosts live here, never in a request: adding a
provider widens the egress list, so it takes code; adding a model only takes the admin catalog.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any, Literal, cast

from atalaya_agent.core.settings import LlmTransport
from atalaya_agent.credentials.vault import Provider as VaultKey

LlmProvider = Literal["moonshot", "anthropic", "deepseek", "google", "groq", "openai"]
Effort = Literal["low", "medium", "high", "xhigh", "max"]

# What ATALAYA_AI_GATEWAY_BASE_URL held when Moonshot was the only route.
_LEGACY_ROUTE = "/custom-moonshot/anthropic"


@dataclass(frozen=True)
class ProviderRoute:
    transport: LlmTransport
    direct_url: str  # guests: straight to the provider with their own key
    gateway_path: str  # owner: below the AI Gateway root, with the key stored as BYOK


PROVIDERS: dict[str, ProviderRoute] = {
    "moonshot": ProviderRoute(
        "anthropic", "https://api.moonshot.ai/anthropic", "custom-moonshot/anthropic"
    ),
    "anthropic": ProviderRoute("anthropic", "https://api.anthropic.com", "anthropic"),
    "deepseek": ProviderRoute(
        "anthropic", "https://api.deepseek.com/anthropic", "custom-deepseek/anthropic"
    ),
    "google": ProviderRoute(
        "google", "https://generativelanguage.googleapis.com", "google-ai-studio"
    ),
    "groq": ProviderRoute("openai", "https://api.groq.com/openai/v1", "groq"),
    "openai": ProviderRoute("openai", "https://api.openai.com/v1", "openai"),
}


@dataclass(frozen=True)
class ModelRef:
    """A catalog model as it was when the run started: later edits never change it."""

    provider: str
    model: str
    label: str = ""
    price_in: float = 0.0  # USD per million tokens
    price_out: float = 0.0
    effort: str | None = None

    def to_state(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_state(cls, value: object) -> ModelRef:
        """Runs paused before ADR-010 stored a bare model name, always on Moonshot."""
        if isinstance(value, str):
            return cls("moonshot", value)
        return cls(**cast("dict[str, Any]", value))


def gateway_root(url: str) -> str:
    return url.rstrip("/").removesuffix(_LEGACY_ROUTE)


def vault_key(provider: str) -> VaultKey:
    return "llm" if provider == "moonshot" else cast(VaultKey, f"llm_{provider}")
