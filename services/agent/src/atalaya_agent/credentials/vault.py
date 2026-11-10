"""Per-run, in-memory credential vault (SEC-03).

Tools receive the vault through the LangGraph runtime context, never through arguments the
model fills in. The vault refuses to be pickled or copied so that it cannot end up in a
checkpoint, a trace or an event by accident.
"""

from __future__ import annotations

from types import TracebackType
from typing import Any, Literal, NoReturn, Self, get_args

from pydantic import SecretStr

# llm = Moonshot, llm_* = the other LLM providers; search = Tavily (primary); search_fallback =
# Firecrawl.
Provider = Literal[
    "llm",
    "llm_anthropic",
    "llm_deepseek",
    "llm_google",
    "llm_groq",
    "llm_openai",
    "search",
    "search_fallback",
    "ai_gateway",
    "langsmith",
]
_PROVIDERS: frozenset[str] = frozenset(get_args(Provider))


class MissingCredentialError(LookupError):
    """Raised when a tool needs a credential that this run does not have."""

    def __init__(self, provider: str) -> None:
        super().__init__(f"No credential available for provider '{provider}' in this run")
        self.provider = provider


class CredentialVault:
    """Holds the secrets of a single run. Call clear() (or use it as a context manager)
    when the run ends."""

    __slots__ = ("_secrets", "run_id")

    def __init__(self, run_id: str) -> None:
        self.run_id = run_id
        self._secrets: dict[str, SecretStr] = {}

    def put(self, provider: Provider, value: str | SecretStr) -> None:
        if provider not in _PROVIDERS:
            raise ValueError(f"Unknown credential provider: {provider!r}")
        secret = value if isinstance(value, SecretStr) else SecretStr(value)
        if not secret.get_secret_value().strip():
            raise ValueError(f"Credential for '{provider}' is empty")
        self._secrets[provider] = secret

    def get(self, provider: Provider) -> SecretStr:
        try:
            return self._secrets[provider]
        except KeyError:
            raise MissingCredentialError(provider) from None

    def has(self, provider: Provider) -> bool:
        return provider in self._secrets

    def values_for_redaction(self) -> list[str]:
        """Plain values, only for the redactor (security/redact.py). Never log the result."""
        return [s.get_secret_value() for s in self._secrets.values()]

    def clear(self) -> None:
        self._secrets.clear()

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.clear()

    def __repr__(self) -> str:
        return f"CredentialVault(run_id={self.run_id!r}, providers={sorted(self._secrets)})"

    __str__ = __repr__

    # A copy would survive clear(): every copy is the same object.
    def __copy__(self) -> Self:
        return self

    def __deepcopy__(self, memo: dict[int, Any]) -> Self:
        return self

    def __reduce__(self) -> NoReturn:
        raise TypeError("CredentialVault must never be serialized")
