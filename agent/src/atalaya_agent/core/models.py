"""Chat model factory.

- guest mode: direct call to the provider with the key held in the run's vault.
- owner mode: Cloudflare AI Gateway (BYOK); the gateway token comes from the vault and the
  provider key never enters the container. The gateway injects the stored key only when the
  request carries NO Authorization header (a placeholder is forwarded and rejected: probed in
  staging, fase 06), so the header is removed, not filled.

Kimi K3.1 always thinks and requires the full assistant turn (reasoning included) to be sent
back on tool-call round trips. langchain-openai drops `reasoning_content`, so the default
transport is Moonshot's Anthropic-compatible endpoint, where reasoning travels as standard
thinking blocks that langchain-anthropic preserves.

Gemini has the same need: its thought signatures must come back with each tool call, and
langchain-openai drops them too, so it uses its native client instead of the OpenAI route.

`build_provider_model` serves the models picked per run from the admin catalog (ADR-010);
`build_chat_model` keeps the environment's defaults for the CLI and the evaluations.
"""

from __future__ import annotations

import re
from functools import cached_property
from typing import Any, Literal

import anthropic
import openai
from langchain.agents.middleware import ModelRetryMiddleware
from langchain.chat_models import init_chat_model
from langchain_anthropic import ChatAnthropic
from langchain_core.language_models import BaseChatModel
from langchain_core.rate_limiters import BaseRateLimiter, InMemoryRateLimiter
from langchain_google_genai import ChatGoogleGenerativeAI
from langchain_openai import ChatOpenAI
from pydantic import PrivateAttr, SecretStr

from atalaya_agent.core.providers import PROVIDERS, ModelRef, gateway_root, vault_key
from atalaya_agent.core.settings import LlmTransport, Settings
from atalaya_agent.credentials.vault import CredentialVault

ModelRole = Literal["coordinator", "worker"]
CredentialMode = Literal["owner", "guest"]


def make_rate_limiter(settings: Settings) -> BaseRateLimiter | None:
    """One limiter per run, shared by the coordinator and worker models: the provider's RPM
    quota applies to the whole account, not per model."""
    if settings.llm_rpm is None:
        return None
    return InMemoryRateLimiter(
        requests_per_second=settings.llm_rpm / 60, check_every_n_seconds=0.1, max_bucket_size=1
    )


_RETRYABLE_STATUS = frozenset({408, 409, 429, 500, 502, 503, 504, 529})


# Moonshot: "... rate limit, current: 13448, limit: 50". When a single request is already over
# the limit, waiting never helps.
_OVER_LIMIT = re.compile(r"current:\s*(\d+),\s*limit:\s*(\d+)")
# Groq: "... (TPM): Limit 8000, Used 0, Requested 12000."
_GROQ_OVER_LIMIT = re.compile(r"Limit\s+(\d+),.*?Requested\s+(\d+)")


def request_exceeds_quota(exc: BaseException) -> bool:
    text = str(exc)
    if match := _OVER_LIMIT.search(text):
        return int(match.group(1)) > int(match.group(2))
    if match := _GROQ_OVER_LIMIT.search(text):
        return int(match.group(2)) > int(match.group(1))
    return False


def llm_status(exc: BaseException) -> int | None:
    """HTTP status of a provider error. Gemini's SDK calls it `code`, and langchain-google-genai
    hides it in the error it wraps."""
    for error in (exc, exc.__cause__):
        for name in ("status_code", "code"):
            status = getattr(error, name, None)
            if isinstance(status, int):
                return status
    return None


def is_retryable_llm_error(exc: BaseException) -> bool:
    """Provider overload or rate limit (any SDK): worth waiting for. Auth and validation
    errors, and requests larger than the quota itself, are not retried."""
    status = llm_status(exc)
    if status is not None:
        return status in _RETRYABLE_STATUS and not request_exceeds_quota(exc)
    # Plain APIError: the provider cut the response after the stream opened (seen on Groq).
    return type(exc).__name__ in {
        "APIError",
        "APIConnectionError",
        "APITimeoutError",
        "ConnectError",
        "ReadTimeout",
        "TimeoutException",
    }


def make_retry_middleware() -> ModelRetryMiddleware:
    """Long waits on 429: the SDKs only back off a few seconds, while per-minute quotas
    (3 RPM on Moonshot's lowest tier) need up to a minute. 20+40+60+60 s at most."""
    return ModelRetryMiddleware(
        max_retries=4,
        retry_on=is_retryable_llm_error,
        on_failure="error",
        initial_delay=20.0,
        backoff_factor=2.0,
        max_delay=60.0,
    )


class GatewayChatAnthropic(ChatAnthropic):
    """ChatAnthropic for AI Gateway BYOK: never sends Authorization (nor x-api-key).

    langchain-anthropic only accepts string headers, so the SDK's explicit `Omit` is set on the
    client parameters; the SDK then drops the header and accepts the missing credential. The
    gateway token lives in a private attribute (not in `default_headers`), so it never shows in
    the model's repr, serialisation or traces. tests/test_models.py checks the wire headers.
    """

    _gateway_token: SecretStr = PrivateAttr(default=SecretStr(""))

    @classmethod
    def for_gateway(cls, token: SecretStr, **kwargs: Any) -> GatewayChatAnthropic:
        model = cls(**kwargs)
        model._gateway_token = token
        return model

    @cached_property
    def _client_params(self) -> dict[str, Any]:
        params = dict(super()._client_params)
        params["default_headers"] = {
            **params["default_headers"],
            "Authorization": anthropic.Omit(),
            "cf-aig-authorization": f"Bearer {self._gateway_token.get_secret_value()}",
        }
        return params


def gateway_http_clients(
    token: SecretStr, *, transport: Any = None
) -> tuple[openai.DefaultHttpxClient, openai.DefaultAsyncHttpxClient]:
    """HTTP clients for the OpenAI transport through AI Gateway BYOK. langchain-openai only takes
    string headers, so `Authorization` is removed on the way out; the gateway token stays in this
    closure, out of the model's repr, serialisation and traces."""

    def set_headers(request: Any) -> None:
        request.headers.pop("Authorization", None)
        request.headers["cf-aig-authorization"] = f"Bearer {token.get_secret_value()}"

    async def set_headers_async(request: Any) -> None:
        set_headers(request)

    extra = {"transport": transport} if transport is not None else {}
    return (
        openai.DefaultHttpxClient(event_hooks={"request": [set_headers]}, **extra),
        openai.DefaultAsyncHttpxClient(event_hooks={"request": [set_headers_async]}, **extra),
    )


def gateway_chat_google(token: SecretStr, **kwargs: Any) -> ChatGoogleGenerativeAI:
    """Gemini for AI Gateway BYOK: never sends x-goog-api-key, so the gateway injects the stored
    key. The SDK requires a key and takes no header removal, so the client's headers are edited
    here; `additional_headers` would show the token in the model's repr and traces.
    tests/test_providers_llm.py checks the wire headers."""
    model = ChatGoogleGenerativeAI(api_key=SecretStr("unused"), **kwargs)
    if model.client is None:
        raise TypeError("ChatGoogleGenerativeAI built no client")
    headers = model.client._api_client._http_options.headers
    if headers is None:
        raise TypeError("Gemini client has no headers")
    del headers["x-goog-api-key"]
    headers["cf-aig-authorization"] = f"Bearer {token.get_secret_value()}"
    return model


def model_name_for(role: ModelRole, settings: Settings) -> str:
    return settings.coordinator_model if role == "coordinator" else settings.worker_model


def build_summary_model(
    settings: Settings,
    vault: CredentialVault,
    *,
    rate_limiter: BaseRateLimiter | None = None,
) -> GatewayChatAnthropic:
    """Cheap model that compacts context. Owner mode only: it goes through AI Gateway like the
    agents, so its provider key also stays out of the container. Another route means another
    provider account, which the agents' rate limiter does not describe."""
    if not settings.summary_model:
        raise ValueError("ATALAYA_SUMMARY_MODEL is not set")
    route = settings.summary_base_url or settings.ai_gateway_base_url
    if not route:
        raise ValueError("Summary model requires an AI Gateway route")
    common: dict[str, Any] = {}
    if rate_limiter is not None and route == settings.ai_gateway_base_url:
        common["rate_limiter"] = rate_limiter
    return GatewayChatAnthropic.for_gateway(
        vault.get("ai_gateway"),
        model=settings.summary_model,
        anthropic_api_url=route,
        anthropic_api_key=SecretStr("unused"),
        max_tokens=settings.summary_max_tokens,
        timeout=settings.llm_timeout_s,
        max_retries=settings.llm_max_retries,
        **common,
    )


def build_provider_model(
    ref: ModelRef,
    *,
    settings: Settings,
    vault: CredentialVault,
    mode: CredentialMode,
    rate_limiter: BaseRateLimiter | None = None,
) -> BaseChatModel:
    route = PROVIDERS[ref.provider]
    owner = mode == "owner"
    if owner and not settings.ai_gateway_base_url:
        raise ValueError("Owner mode requires ATALAYA_AI_GATEWAY_BASE_URL")
    url = (
        f"{gateway_root(settings.ai_gateway_base_url or '')}/{route.gateway_path}"
        if owner
        else route.direct_url
    )
    common: dict[str, Any] = {
        "timeout": settings.llm_timeout_s,
        "max_retries": settings.llm_max_retries,
    }
    if rate_limiter is not None:
        common["rate_limiter"] = rate_limiter
    # The SDKs require some api_key at construction; the gateway clients never send it.
    key = SecretStr("unused") if owner else vault.get(vault_key(ref.provider))

    if route.transport == "anthropic":
        if ref.effort:
            common["effort"] = ref.effort
        if ref.provider == "anthropic":
            # Claude omits the reasoning text by default and the X-ray view would stay empty.
            common["thinking"] = {"type": "adaptive", "display": "summarized"}
        common |= {
            "model": ref.model,
            "anthropic_api_url": url,
            "anthropic_api_key": key,
            "max_tokens": settings.llm_max_tokens,
        }
        if owner:
            return GatewayChatAnthropic.for_gateway(vault.get("ai_gateway"), **common)
        return ChatAnthropic(**common)

    if route.transport == "google":
        if ref.effort:
            common["thinking_level"] = ref.effort
        common |= {
            "model": ref.model,
            "max_output_tokens": settings.llm_max_tokens,
            "include_thoughts": True,  # the X-ray view would stay empty otherwise
            "max_retries": max(1, settings.llm_max_retries),  # 0 means the SDK's default
        }
        if owner:
            return gateway_chat_google(vault.get("ai_gateway"), base_url=url, **common)
        return ChatGoogleGenerativeAI(api_key=key, **common)

    if ref.effort:
        common["reasoning_effort"] = ref.effort
    if owner:
        sync_client, async_client = gateway_http_clients(vault.get("ai_gateway"))
        common |= {"http_client": sync_client, "http_async_client": async_client}
    common |= {
        "model": ref.model,
        "base_url": url,
        "api_key": key,
        "max_completion_tokens": settings.llm_max_tokens,
        "use_responses_api": False,
        # Off by default on a custom base URL: without usage the limits would see no tokens.
        "stream_usage": True,
    }
    return ChatOpenAI(**common)


def build_chat_model(
    role: ModelRole,
    *,
    settings: Settings,
    vault: CredentialVault,
    mode: CredentialMode,
    transport: LlmTransport | None = None,
    rate_limiter: BaseRateLimiter | None = None,
) -> BaseChatModel:
    transport = transport or settings.llm_transport
    name = model_name_for(role, settings)
    common: dict[str, Any] = {
        "timeout": settings.llm_timeout_s,
        "max_retries": settings.llm_max_retries,
    }
    if rate_limiter is not None:
        common["rate_limiter"] = rate_limiter

    if mode == "owner":
        if not settings.ai_gateway_base_url:
            raise ValueError("Owner mode requires ATALAYA_AI_GATEWAY_BASE_URL")
        if transport != "anthropic":
            raise ValueError("Owner mode through AI Gateway BYOK needs the anthropic transport")
        # The SDK requires some api_key at construction; GatewayChatAnthropic never sends it.
        return GatewayChatAnthropic.for_gateway(
            vault.get("ai_gateway"),
            model=name,
            anthropic_api_url=settings.ai_gateway_base_url,
            anthropic_api_key=SecretStr("unused"),
            max_tokens=settings.llm_max_tokens,
            **common,
        )

    api_key = vault.get("llm").get_secret_value()
    if transport == "anthropic":
        model = init_chat_model(
            f"anthropic:{name}",
            base_url=settings.kimi_anthropic_base_url,
            api_key=api_key,
            max_tokens=settings.llm_max_tokens,
            **common,
        )
    else:
        # OpenAI-compatible route (kept for providers that need it). Kimi fixes its sampling
        # parameters, so none are sent.
        model = init_chat_model(
            f"openai:{name}",
            base_url=settings.kimi_openai_base_url,
            api_key=api_key,
            max_completion_tokens=settings.llm_max_tokens,
            use_responses_api=False,
            **common,
        )
    if not isinstance(model, BaseChatModel):
        raise TypeError("init_chat_model did not return a chat model")
    return model
