"""Redaction (SEC-03, docs/02 §5.3): vault values and known key patterns never survive, even
partially or nested inside payloads."""

import pytest

from atalaya_agent.security.redact import REDACTED, Redactor, truncate

# Fake credentials are assembled at runtime so secret scanners (gitleaks, SEC-02) never see a
# key-shaped literal in the repository.
VAULT_SECRET = "".join(["kimi-7Hq2", "LmZx9VbN4c", "R8TtYu1PwE", "5sKdF3gJ"])


def make() -> Redactor:
    return Redactor(secrets=[VAULT_SECRET, "short"])


def test_exact_vault_value() -> None:
    out = make().redact_text(f"key={VAULT_SECRET} end")
    assert VAULT_SECRET not in out
    assert REDACTED in out


@pytest.mark.parametrize(
    "fragment",
    [
        VAULT_SECRET[:14],  # prefix shown by a provider error
        VAULT_SECRET[-14:],  # suffix ("...gJ")
        VAULT_SECRET[6:26],  # middle chunk
    ],
)
def test_long_fragments_of_vault_values(fragment: str) -> None:
    out = make().redact_text(f"Invalid API key: {fragment}***")
    assert fragment not in out
    assert REDACTED in out


def test_short_fragments_are_left_alone() -> None:
    # 11 characters is below the fragment threshold: avoids redacting ordinary words.
    text = f"prefix {VAULT_SECRET[:11]} suffix"
    assert make().redact_text(text) == text


def test_short_vault_values_only_match_exactly() -> None:
    assert make().redact_text("a short story") == f"a {REDACTED} story"


@pytest.mark.parametrize(
    "secret",
    [
        "sk-ant-api03-abcdefghijklmnopqrstuvwxyz012345",
        "sk-proj-abcdefghijklmnopqrstuvwxyz012345",
        "sk-abcdefghijklmnopqrstuvwxyz012345",
        "tvly-dev-abcdefghijklmnop123456",
        "fc-abcdefghijklmnopqrstuvwxyz0123",
        "ak-" + "abcd1234efgh5678ij",
        "lsv2_pt_abcdefghijklmnopqrstuvwxyz0123_abcdef",
        "sb_" + "secret_" + "abcdefghijklmnopqrstuv",
        "sb_publishable_abcdefghijklmnopqrstuv",
        "AIzaSyAbcdefghijklmnopqrstuvwxyz0123456",
        "ghp_abcdefghijklmnopqrstuvwxyz0123456789",
        ".".join(
            ["eyJhbGciOiJFUzI1NiJ9", "eyJzdWIiOiIxMjM0NTY3ODkwIn0", "c2lnbmF0dXJlc2lnbmF0dXJl"]
        ),
    ],
    # Short ids: the .pytest_cache node ids must not contain key-shaped strings (SEC-08 scan).
    ids=lambda s: s[:5],
)
def test_known_key_patterns(secret: str) -> None:
    out = Redactor().redact_text(f"leaked: {secret} !")
    assert secret not in out
    assert out.startswith("leaked: ")


@pytest.mark.parametrize(
    "line",
    [
        "Authorization: Bearer abc.def-ghi_jkl",
        "authorization=Basic dXNlcjpwYXNz",
        "x-api-key: 000000000000000",
        "cf-aig-authorization: Bearer gatewaytoken123",
        'api_key="xxxxxxxxxxxxxxxxxxxx"',  # low entropy on purpose (gitleaks)
        "password = hunter2hunter2",
    ],
)
def test_credential_assignments(line: str) -> None:
    out = Redactor().redact_text(line)
    assert REDACTED in out
    value = line.split()[-1].strip('"').split("=")[-1]
    assert value not in out


def test_nested_payloads_and_sensitive_keys() -> None:
    payload = {
        "args": {"query": "acme", "headers": {"Authorization": "Bearer xyz", "X-Trace": "ok"}},
        "results": [f"error {VAULT_SECRET}", ("tuple", VAULT_SECRET[:20])],
        "api_key": "anything",
        "count": 3,
        "ok": True,
        "none": None,
    }
    out = make().redact(payload)
    flat = repr(out)
    assert VAULT_SECRET[:14] not in flat
    assert "xyz" not in flat
    assert out["args"]["headers"]["X-Trace"] == "ok"
    assert out["api_key"] == REDACTED
    assert out["count"] == 3
    assert out["ok"] is True
    assert out["none"] is None
    assert isinstance(out["results"][1], tuple)


def test_redact_does_not_mutate_input() -> None:
    payload = {"msg": VAULT_SECRET}
    make().redact(payload)
    assert payload["msg"] == VAULT_SECRET


def test_ordinary_text_is_untouched() -> None:
    text = "Acme S.A. facturó 12,5 M€ en 2025 (fuente [S3]); token de sesión no aplica."
    assert make().redact_text(text) == text


def test_truncate() -> None:
    assert truncate("abc", 10) == "abc"
    out = truncate("x" * 100, 20)
    assert len(out) <= 20
    assert out.endswith("[…truncado]")
