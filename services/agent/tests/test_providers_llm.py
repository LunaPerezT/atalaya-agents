"""Several LLM providers per run: routes, keys, wire headers and the model snapshot."""

from __future__ import annotations

import json

import httpx
import httpx2
import openai
import pytest
from google.genai import errors as genai_errors
from google.genai.types import HttpOptions
from langchain_anthropic import ChatAnthropic
from langchain_core.load import dumps
from langchain_google_genai import ChatGoogleGenerativeAI
from langchain_google_genai.chat_models import GoogleRateLimitError
from langchain_openai import ChatOpenAI
from pydantic import SecretStr, ValidationError

from atalaya_agent.api.models import GuestCredentials, ModelChoice
from atalaya_agent.core.models import (
    build_provider_model,
    gateway_http_clients,
    is_retryable_llm_error,
)
from atalaya_agent.core.providers import ModelRef, gateway_root, vault_key
from atalaya_agent.core.runner import classify_error, error_detail
from atalaya_agent.core.settings import Settings
from atalaya_agent.credentials.vault import CredentialVault
from atalaya_agent.security.redact import Redactor

GATEWAY = "https://gateway.ai.cloudflare.com/v1/acc/atalaya-staging"
TOKEN = "gateway-token-0123456789"
KEY = "sk-guest-provider-key-0123456789"


def owner_vault() -> CredentialVault:
    v = CredentialVault(run_id="r")
    v.put("ai_gateway", SecretStr(TOKEN))
    return v


def guest_vault(provider: str) -> CredentialVault:
    v = CredentialVault(run_id="r")
    v.put(vault_key(provider), SecretStr(KEY))  # type: ignore[arg-type]
    return v


def owner_settings() -> Settings:
    return Settings(ai_gateway_base_url=f"{GATEWAY}/custom-moonshot/anthropic")  # type: ignore[call-arg]


def test_gateway_root_accepts_the_old_single_route_value() -> None:
    assert gateway_root(f"{GATEWAY}/custom-moonshot/anthropic") == GATEWAY
    assert gateway_root(f"{GATEWAY}/") == GATEWAY


@pytest.mark.parametrize(
    ("provider", "url"),
    [
        ("moonshot", "https://api.moonshot.ai/anthropic"),
        ("anthropic", "https://api.anthropic.com"),
        ("deepseek", "https://api.deepseek.com/anthropic"),
    ],
)
def test_guest_anthropic_transport_goes_direct_with_its_own_key(provider: str, url: str) -> None:
    model = build_provider_model(
        ModelRef(provider, "m"), settings=Settings(), vault=guest_vault(provider), mode="guest"
    )
    assert isinstance(model, ChatAnthropic)
    assert model.anthropic_api_url == url
    assert model.anthropic_api_key.get_secret_value() == KEY
    assert KEY not in repr(model)


@pytest.mark.parametrize(
    ("provider", "url"),
    [("groq", "https://api.groq.com/openai/v1"), ("openai", "https://api.openai.com/v1")],
)
def test_guest_openai_transport_goes_direct_and_reports_usage(provider: str, url: str) -> None:
    model = build_provider_model(
        ModelRef(provider, "openai/gpt-oss-120b"),
        settings=Settings(),
        vault=guest_vault(provider),
        mode="guest",
    )
    assert isinstance(model, ChatOpenAI)
    assert model.openai_api_base == url
    assert model.stream_usage is True  # without it the token and cost limits see nothing
    assert KEY not in repr(model)


@pytest.mark.parametrize(
    ("provider", "path"),
    [
        ("moonshot", "custom-moonshot/anthropic"),
        ("anthropic", "anthropic"),
        ("deepseek", "custom-deepseek/anthropic"),
    ],
)
def test_owner_anthropic_transport_uses_its_gateway_route(provider: str, path: str) -> None:
    model = build_provider_model(
        ModelRef(provider, "m"), settings=owner_settings(), vault=owner_vault(), mode="owner"
    )
    assert isinstance(model, ChatAnthropic)
    assert model.anthropic_api_url == f"{GATEWAY}/{path}"
    assert TOKEN not in repr(model)


@pytest.mark.parametrize(("provider", "path"), [("groq", "groq"), ("openai", "openai")])
def test_owner_openai_transport_uses_its_gateway_route(provider: str, path: str) -> None:
    model = build_provider_model(
        ModelRef(provider, "m"), settings=owner_settings(), vault=owner_vault(), mode="owner"
    )
    assert isinstance(model, ChatOpenAI)
    assert model.openai_api_base == f"{GATEWAY}/{path}"
    assert TOKEN not in repr(model)


def test_guest_gemini_goes_direct_with_its_own_key() -> None:
    model = build_provider_model(
        ModelRef("google", "gemini-x"),
        settings=Settings(),
        vault=guest_vault("google"),
        mode="guest",
    )
    assert isinstance(model, ChatGoogleGenerativeAI)
    assert model.client is not None
    assert model.client._api_client._http_options.headers["x-goog-api-key"] == KEY
    assert model.include_thoughts is True
    assert KEY not in repr(model)


def test_owner_gemini_sends_the_gateway_token_and_no_provider_key() -> None:
    model = build_provider_model(
        ModelRef("google", "gemini-x"), settings=owner_settings(), vault=owner_vault(), mode="owner"
    )
    assert isinstance(model, ChatGoogleGenerativeAI)
    assert model.client is not None
    request = model.client._api_client._build_request(
        "post", "models/gemini-x:generateContent", {}, HttpOptions()
    )
    assert request.url.startswith(f"{GATEWAY}/google-ai-studio/")
    assert "x-goog-api-key" not in request.headers
    assert request.headers["cf-aig-authorization"] == f"Bearer {TOKEN}"
    assert TOKEN not in repr(model)
    assert TOKEN not in dumps(model)


def test_effort_on_gemini_is_its_thinking_level() -> None:
    model = build_provider_model(
        ModelRef("google", "m", effort="low"),
        settings=Settings(),
        vault=guest_vault("google"),
        mode="guest",
    )
    assert isinstance(model, ChatGoogleGenerativeAI)
    assert model.thinking_level == "low"


def test_owner_without_gateway_is_refused() -> None:
    with pytest.raises(ValueError, match="AI_GATEWAY"):
        build_provider_model(
            ModelRef("groq", "m"), settings=Settings(), vault=owner_vault(), mode="owner"
        )


def test_guest_never_uses_another_providers_key() -> None:
    from atalaya_agent.credentials.vault import MissingCredentialError

    with pytest.raises(MissingCredentialError):
        build_provider_model(
            ModelRef("anthropic", "m"),
            settings=Settings(),
            vault=guest_vault("groq"),
            mode="guest",
        )


def test_effort_and_visible_reasoning_on_claude() -> None:
    model = build_provider_model(
        ModelRef("anthropic", "claude-haiku-5-5", effort="high"),
        settings=Settings(),
        vault=guest_vault("anthropic"),
        mode="guest",
    )
    assert isinstance(model, ChatAnthropic)
    assert model.reasoning_effort == "high"
    assert model.thinking == {"type": "adaptive", "display": "summarized"}


def test_effort_on_openai_transport() -> None:
    model = build_provider_model(
        ModelRef("groq", "m", effort="low"),
        settings=Settings(),
        vault=guest_vault("groq"),
        mode="guest",
    )
    assert isinstance(model, ChatOpenAI)
    assert model.reasoning_effort == "low"


def test_gateway_openai_client_sends_the_token_and_no_authorization() -> None:
    seen: list[httpx2.Headers] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen.append(request.headers)
        return httpx2.Response(200, json={})

    sync_client, _ = gateway_http_clients(SecretStr(TOKEN), transport=httpx2.MockTransport(handler))
    sync_client.post(
        "https://gateway.example/x", headers={"Authorization": "Bearer unused"}, content=b"{}"
    )
    assert "authorization" not in seen[0]
    assert seen[0]["cf-aig-authorization"] == f"Bearer {TOKEN}"


class _QuotaError(Exception):
    status_code = 429


def test_groq_request_larger_than_the_quota_is_not_retried() -> None:
    over = _QuotaError("tokens per minute (TPM): Limit 8000, Used 0, Requested 12000.")
    under = _QuotaError("tokens per minute (TPM): Limit 8000, Used 7000, Requested 2000.")
    assert not is_retryable_llm_error(over)
    assert is_retryable_llm_error(under)


def _gemini_error(code: int) -> genai_errors.APIError:
    cls = genai_errors.ServerError if code >= 500 else genai_errors.ClientError
    return cls(code, {"error": {"code": code, "message": "private", "status": "X"}})


def _wrapped(cause: Exception) -> Exception:
    wrapped = GoogleRateLimitError("wrapped")
    wrapped.__cause__ = cause
    return wrapped


def test_gemini_overload_and_rate_limit_are_retried() -> None:
    assert is_retryable_llm_error(_gemini_error(503))
    assert is_retryable_llm_error(_wrapped(_gemini_error(429)))
    assert not is_retryable_llm_error(_gemini_error(400))


def test_gemini_errors_are_classified_by_their_status() -> None:
    assert classify_error(_gemini_error(403)) == "credentials_invalid"
    assert classify_error(_wrapped(_gemini_error(429))) == "provider_error"


def test_model_ref_survives_the_runtime_state() -> None:
    ref = ModelRef("groq", "openai/gpt-oss-120b", "GPT OSS", 0.15, 0.6, "high")
    assert ModelRef.from_state(json.loads(json.dumps(ref.to_state()))) == ref


def test_runtime_state_of_an_older_run_was_a_plain_name() -> None:
    assert ModelRef.from_state("kimi-k3") == ModelRef("moonshot", "kimi-k3")


def test_model_choice_rejects_an_unknown_provider() -> None:
    with pytest.raises(ValidationError):
        ModelChoice.model_validate({"provider": "evil", "model": "m"})


def test_guest_credentials_take_one_key_per_provider() -> None:
    base = {"search": {"provider": "tavily", "api_key": KEY}}
    one = {"provider": "groq", "api_key": KEY}
    assert len(GuestCredentials.model_validate({**base, "llm": [one]}).llm) == 1
    with pytest.raises(ValidationError):
        GuestCredentials.model_validate({**base, "llm": [one, one]})
    with pytest.raises(ValidationError):
        GuestCredentials.model_validate({**base, "llm": []})


def test_groq_keys_are_redacted() -> None:
    assert "gsk_" not in Redactor([]).redact_text("clave gsk_abcdefghijklmnopqrstuvwx rechazada")


def _stream_error(body: object) -> Exception:
    """What the OpenAI SDK raises when the provider fails after the stream opened: no status."""
    request = httpx.Request("POST", "https://api.groq.com/openai/v1/chat/completions")
    return openai.APIError("provider text with private content", request, body=body)


def test_an_error_inside_the_stream_is_a_provider_error() -> None:
    assert classify_error(_stream_error({"code": "tool_use_failed"})) == "provider_error"


def test_a_cut_inside_the_stream_is_retried() -> None:
    assert is_retryable_llm_error(_stream_error({"code": "tool_use_failed"}))


def test_error_detail_reads_a_nested_anthropic_body() -> None:
    body = {"type": "error", "error": {"type": "overloaded_error", "message": "private"}}
    assert error_detail(_stream_error(body)) == "overloaded_error/None"


def test_error_detail_names_the_provider_code_without_its_text() -> None:
    exc = _stream_error(
        {"type": "invalid_request_error", "code": "tool_use_failed", "message": "x"}
    )
    assert error_detail(exc) == "invalid_request_error/tool_use_failed"
    assert "private" not in error_detail(exc)
    assert error_detail(ValueError("private")) == "-"
