"""Model factory: Kimi through the Anthropic-compatible endpoint, keys from the vault, one
rate limiter shared by every model of the run."""

from __future__ import annotations

import httpx2
from langchain_anthropic import ChatAnthropic

from atalaya_agent.core.models import build_chat_model, make_rate_limiter
from atalaya_agent.core.settings import Settings
from atalaya_agent.credentials.vault import CredentialVault
from tests.conftest import FAKE_LLM_KEY


def vault() -> CredentialVault:
    v = CredentialVault(run_id="r")
    v.put("llm", FAKE_LLM_KEY)
    return v


def test_guest_mode_uses_anthropic_endpoint_and_vault_key() -> None:
    settings = Settings()
    model = build_chat_model("coordinator", settings=settings, vault=vault(), mode="guest")
    assert isinstance(model, ChatAnthropic)
    assert model.model == "kimi-k3.1-pro"
    assert model.anthropic_api_url == "https://api.moonshot.ai/anthropic"
    assert model.anthropic_api_key.get_secret_value() == FAKE_LLM_KEY
    assert FAKE_LLM_KEY not in repr(model)


def test_rate_limiter_is_shared_and_optional() -> None:
    assert make_rate_limiter(Settings()) is None
    settings = Settings(llm_rpm=3)  # type: ignore[call-arg]
    limiter = make_rate_limiter(settings)
    v = vault()
    a = build_chat_model(
        "coordinator", settings=settings, vault=v, mode="guest", rate_limiter=limiter
    )
    b = build_chat_model("worker", settings=settings, vault=v, mode="guest", rate_limiter=limiter)
    assert a.rate_limiter is limiter and b.rate_limiter is limiter


class _StatusError(Exception):
    def __init__(self, status: int) -> None:
        super().__init__(f"HTTP {status}")
        self.status_code = status


def test_retry_classifier() -> None:
    from atalaya_agent.core.models import is_retryable_llm_error

    assert is_retryable_llm_error(_StatusError(429))
    assert is_retryable_llm_error(_StatusError(529))
    assert not is_retryable_llm_error(_StatusError(401))
    assert not is_retryable_llm_error(_StatusError(400))
    assert not is_retryable_llm_error(ValueError("x"))


def test_request_larger_than_quota_is_not_retried() -> None:
    from atalaya_agent.core.models import is_retryable_llm_error

    class _QuotaError(_StatusError):
        def __str__(self) -> str:
            return "429 request reached project TPM rate limit, current: 13448, limit: 50"

    class _BusyError(_StatusError):
        def __str__(self) -> str:
            return "429 request reached organization max RPM: 3, current: 3, limit: 3"

    assert not is_retryable_llm_error(_QuotaError(429))
    assert is_retryable_llm_error(_BusyError(429))


# ---------------------------------------------------------------- headers on the wire
GATEWAY = "https://gateway.ai.cloudflare.com/v1/acct/atalaya-staging/custom-moonshot/anthropic"
FAKE_GATEWAY_TOKEN = "cf-aig-fake-token-0123456789abcdef"


def sent_headers(model: ChatAnthropic) -> tuple[dict[str, str], str]:
    """Invokes the model against a mock transport; returns the request headers and URL."""
    seen: dict[str, str] = {}
    url: list[str] = []

    def handler(req: httpx2.Request) -> httpx2.Response:
        seen.update({k.lower(): v for k, v in req.headers.items()})
        url.append(str(req.url))
        return httpx2.Response(
            200,
            json={
                "id": "m",
                "type": "message",
                "role": "assistant",
                "model": "kimi-k3.1-pro",
                "content": [{"type": "text", "text": "ok"}],
                "stop_reason": "end_turn",
                "usage": {"input_tokens": 1, "output_tokens": 1},
            },
        )

    client = model._client
    client._client = httpx2.Client(
        transport=httpx2.MockTransport(handler), base_url=client._client.base_url
    )
    model.invoke("hola")
    return seen, url[0]


def test_owner_mode_sends_only_the_gateway_token_so_byok_applies() -> None:
    # AI Gateway injects the stored provider key only when no Authorization header is sent; a
    # placeholder is forwarded to Kimi and rejected (probed in staging, fase 06).
    settings = Settings(ai_gateway_base_url=GATEWAY)  # type: ignore[call-arg]
    v = CredentialVault(run_id="r")
    v.put("ai_gateway", FAKE_GATEWAY_TOKEN)
    model = build_chat_model("coordinator", settings=settings, vault=v, mode="owner")
    assert isinstance(model, ChatAnthropic)
    headers, url = sent_headers(model)
    assert url == f"{GATEWAY}/v1/messages"
    assert headers["cf-aig-authorization"] == f"Bearer {FAKE_GATEWAY_TOKEN}"
    assert "authorization" not in headers
    assert "x-api-key" not in headers
    assert FAKE_GATEWAY_TOKEN not in repr(model)


def test_guest_mode_sends_the_guest_key_and_no_gateway_token() -> None:
    model = build_chat_model("worker", settings=Settings(), vault=vault(), mode="guest")
    assert isinstance(model, ChatAnthropic)
    headers, url = sent_headers(model)
    assert url == "https://api.moonshot.ai/anthropic/v1/messages"
    assert headers["authorization"] == f"Bearer {FAKE_LLM_KEY}"
    assert "cf-aig-authorization" not in headers
