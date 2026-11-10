"""Settings loading from ATALAYA_ENV_FILE (Windows-saved files included)."""

from pathlib import Path

import pytest

from atalaya_agent.core.settings import Settings, env_file_variable_names, load_settings


def test_env_file_with_bom_and_export(tmp_path: Path) -> None:
    env = tmp_path / "agent.env"
    env.write_bytes(b'\xef\xbb\xbfKIMI_API_KEY=x123\nexport TAVILY_API_KEY="y"\n# comment\n')
    settings = load_settings(env)
    assert settings.kimi_api_key is not None
    assert settings.tavily_api_key is not None
    assert env_file_variable_names(env) == ["KIMI_API_KEY", "TAVILY_API_KEY"]


def test_missing_env_file_is_reported(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError, match="missing file"):
        load_settings(tmp_path / "nope.env")


def test_secrets_are_secretstr(tmp_path: Path) -> None:
    env = tmp_path / "agent.env"
    env.write_text("KIMI_API_KEY=abcdef\n", "utf-8")
    assert "abcdef" not in repr(load_settings(env))


def test_development_switches_are_refused_in_production() -> None:
    with pytest.raises(ValueError, match="development-only"):
        Settings(environment="production", demo_mode=True)
    with pytest.raises(ValueError, match="development-only"):
        Settings(environment="production", database_assume_role=True)
    assert Settings(environment="development", demo_mode=True).demo_mode


def test_values_pasted_with_a_trailing_newline_are_trimmed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Hosting panels keep the newline that Windows' Set-Clipboard appends (Render, phase 05):
    `sslmode=verify-full\r\n` broke libpq and a token secret with `\r\n` would not match the
    Worker's."""
    monkeypatch.setenv(
        "ATALAYA_DATABASE_URL", "postgresql://u:p@db.example:5432/postgres?sslmode=verify-full\r\n"
    )
    monkeypatch.setenv("ATALAYA_INTERNAL_TOKEN_SECRET", "  " + "s" * 48 + "\r\n")
    monkeypatch.setenv("TAVILY_API_KEY", "tvly-fake\n")
    monkeypatch.setenv("ATALAYA_AI_GATEWAY_BASE_URL", " https://gateway.example/x \r\n")
    settings = Settings()
    assert settings.database_url is not None
    assert settings.database_url.get_secret_value().endswith("sslmode=verify-full")
    assert settings.internal_token_secret is not None
    assert settings.internal_token_secret.get_secret_value() == "s" * 48
    assert settings.tavily_api_key is not None
    assert settings.tavily_api_key.get_secret_value() == "tvly-fake"
    assert settings.ai_gateway_base_url == "https://gateway.example/x"


def test_blank_optional_values_count_as_unset(monkeypatch: pytest.MonkeyPatch) -> None:
    """A secret left empty in the panel (e.g. owner keys not configured yet) means "not set"."""
    monkeypatch.setenv("ATALAYA_AI_GATEWAY_BASE_URL", "")
    monkeypatch.setenv("ATALAYA_AI_GATEWAY_TOKEN", "  \r\n")
    monkeypatch.setenv("TAVILY_API_KEY", "")
    settings = Settings()
    assert settings.ai_gateway_base_url is None
    assert settings.ai_gateway_token is None
    assert settings.tavily_api_key is None


def test_invalid_values_name_the_variable_but_never_echo_the_value(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from atalaya_agent.core.settings import SettingsError

    monkeypatch.delenv("ATALAYA_ENV_FILE", raising=False)
    monkeypatch.setenv("ATALAYA_LLM_MAX_TOKENS", "4.000")
    monkeypatch.setenv("ATALAYA_LLM_PRICES", '{"kimi-k3": [-1, 2]}')
    monkeypatch.setenv("KIMI_API_KEY", "sk-" + "s" * 30)
    with pytest.raises(SettingsError) as info:
        load_settings()
    message = str(info.value)
    assert "llm_max_tokens" in message and "llm_prices" in message
    assert "4.000" not in message and "sk-" not in message
    assert "\n" not in message


def test_prices_per_model_with_fallbacks() -> None:
    s = Settings(
        environment="development",
        llm_prices={"kimi-k3": (0.6, 2.5), "kimi-k2.6": (0.3, 1.2)},
    )
    assert s.price_for("kimi-k2.6") == (0.3, 1.2)
    # Unknown id from the provider: the dearest listed model, never 0.
    assert s.price_for("kimi-k3-0901") == (0.6, 2.5)
    single = Settings(
        environment="development", llm_price_in_usd_per_mtok=1, llm_price_out_usd_per_mtok=3
    )
    assert single.price_for("any") == (1, 3)
    assert Settings(environment="development").price_for("any") == (0, 0)
