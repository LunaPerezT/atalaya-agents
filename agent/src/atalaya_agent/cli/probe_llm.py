"""Development probe: checks that the configured LLM key works and that a tool-call round
trip (call -> tool result -> final answer) succeeds on each transport.

    uv run python -m atalaya_agent.cli.probe_llm [--grande]

`--grande` pads the prompt to roughly the size of the coordinator's first request (~14k
tokens) and only tries the default transport: checks per-minute token quotas (TPM).

`--pasarela google/gemini-3.1-flash-lite` does the round trip through AI Gateway BYOK instead,
with ATALAYA_AI_GATEWAY_BASE_URL and ATALAYA_AI_GATEWAY_TOKEN, as an owner run would.

Never prints credentials: every line goes through the vault-based scrubber.
"""

from __future__ import annotations

import argparse
import sys
import time
from typing import Any

import httpx
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, ToolMessage
from langchain_core.tools import tool

from atalaya_agent.core.models import build_chat_model, build_provider_model
from atalaya_agent.core.providers import ModelRef
from atalaya_agent.core.settings import (
    LlmTransport,
    env_file_path,
    env_file_variable_names,
    load_settings,
)
from atalaya_agent.credentials.vault import CredentialVault


@tool
def lookup_capital(country: str) -> str:
    """Return the capital city of a country."""
    return {"spain": "Madrid", "france": "Paris"}.get(country.strip().lower(), "unknown")


def _scrub(text: str, vault: CredentialVault) -> str:
    for value in vault.values_for_redaction():
        text = text.replace(value, "[REDACTED]")
    return text[:600]


def _describe(msg: AIMessage) -> str:
    kinds: list[str] = []
    if isinstance(msg.content, list):
        kinds = sorted({str(b.get("type")) for b in msg.content if isinstance(b, dict)})
    has_reasoning = "thinking" in kinds or "reasoning_content" in msg.additional_kwargs
    usage: dict[str, Any] = dict(msg.usage_metadata or {})
    return (
        f"blocks={kinds or ['text']} reasoning={has_reasoning} "
        f"tool_calls={[c['name'] for c in msg.tool_calls]} "
        f"tokens_in={usage.get('input_tokens')} tokens_out={usage.get('output_tokens')}"
    )


PADDING = "Texto de relleno para medir el límite de tokens por minuto de la cuenta. " * 450


def _round_trip(model: Any, padding: str = "") -> None:
    model = model.bind_tools([lookup_capital])
    history: list[BaseMessage] = [
        HumanMessage(
            padding + "Use the lookup_capital tool to find the capital of Spain, then answer."
        )
    ]
    t0 = time.monotonic()
    first = model.invoke(history)
    if not isinstance(first, AIMessage):
        raise TypeError("unexpected response type")
    print(f"  turn 1 ({time.monotonic() - t0:.1f}s): {_describe(first)}")
    if not first.tool_calls:
        print("  RESULT: no tool call on turn 1")
        return
    history.append(first)
    for call in first.tool_calls:
        history.append(
            ToolMessage(content=lookup_capital.invoke(call["args"]), tool_call_id=call["id"])
        )
    t1 = time.monotonic()
    second = model.invoke(history)
    if not isinstance(second, AIMessage):
        raise TypeError("unexpected response type")
    print(f"  turn 2 ({time.monotonic() - t1:.1f}s): {_describe(second)}")
    answer = second.text if isinstance(second.text, str) else str(second.text)
    print(f"  RESULT: ok, answer mentions Madrid={('Madrid' in answer)}")


def _probe_gateway(model_id: str, settings: Any) -> int:
    if not settings.ai_gateway_base_url or settings.ai_gateway_token is None:
        print("ATALAYA_AI_GATEWAY_BASE_URL or ATALAYA_AI_GATEWAY_TOKEN is not set.")
        return 2
    provider, _, name = model_id.partition("/")
    with CredentialVault(run_id="probe") as vault:
        vault.put("ai_gateway", settings.ai_gateway_token)
        print(f"[pasarela · {model_id}]")
        try:
            _round_trip(
                build_provider_model(
                    ModelRef(provider, name), settings=settings, vault=vault, mode="owner"
                )
            )
        except Exception as exc:  # noqa: BLE001 - probe reports any provider failure
            print(f"  RESULT: error {type(exc).__name__}: {_scrub(str(exc), vault)}")
            return 1
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="probe_llm")
    parser.add_argument("--grande", action="store_true", help="Petición de ~14k tokens (TPM)")
    parser.add_argument("--pasarela", metavar="PROVEEDOR/MODELO", help="Prueba por AI Gateway")
    args = parser.parse_args(argv)
    settings = load_settings()
    if args.pasarela:
        return _probe_gateway(args.pasarela, settings)
    if settings.kimi_api_key is None:
        print("KIMI_API_KEY is not set.")
        env_file = env_file_path()
        if env_file is None:
            print("  ATALAYA_ENV_FILE is not set (ejecutar.ps1 only sets it if agent.env exists).")
        else:
            # Names only, never values.
            print(f"  ATALAYA_ENV_FILE = {env_file}")
            print(f"  variable names found: {env_file_variable_names(env_file)}")
        return 2
    with CredentialVault(run_id="probe") as vault:
        vault.put("llm", settings.kimi_api_key)
        try:
            resp = httpx.get(
                f"{settings.kimi_openai_base_url}/models",
                headers={"Authorization": f"Bearer {vault.get('llm').get_secret_value()}"},
                timeout=20,
            )
            ids = sorted(m.get("id", "") for m in resp.json().get("data", []))
            print(f"models endpoint: HTTP {resp.status_code}; ids: {ids}")
        except (httpx.HTTPError, ValueError) as exc:
            print(f"models endpoint failed: {type(exc).__name__}: {_scrub(str(exc), vault)}")
        print(f"coordinator={settings.coordinator_model} worker={settings.worker_model}")
        transports: tuple[LlmTransport, ...] = (
            (settings.llm_transport,) if args.grande else ("anthropic", "openai")
        )
        for transport in transports:
            print(f"[{transport}{' · grande' if args.grande else ''}]")
            try:
                model = build_chat_model(
                    "coordinator", settings=settings, vault=vault, mode="guest", transport=transport
                )
                _round_trip(model, PADDING if args.grande else "")
            except Exception as exc:  # noqa: BLE001 - probe reports any provider failure
                print(f"  RESULT: error {type(exc).__name__}: {_scrub(str(exc), vault)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
