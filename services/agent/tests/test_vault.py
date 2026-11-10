"""Credential vault (SEC-03): secrets live only in memory, never leak via repr, pickling or
serialization, and are wiped on clear()."""

import copy
import json
import pickle

import pytest
from pydantic import SecretStr

from atalaya_agent.credentials.vault import CredentialVault, MissingCredentialError

# Built at runtime so secret scanners (gitleaks, SEC-02) never see a key-shaped literal.
SECRET = "-".join(["sk", "test", "0123456789abcdefghijklmnop"])


def make_vault() -> CredentialVault:
    vault = CredentialVault(run_id="run-1")
    vault.put("llm", SECRET)
    vault.put("search", SecretStr("tvly-test-abcdefghijklmnop"))
    return vault


def test_get_returns_secretstr() -> None:
    value = make_vault().get("llm")
    assert isinstance(value, SecretStr)
    assert value.get_secret_value() == SECRET


def test_missing_credential_error_does_not_echo_values() -> None:
    vault = make_vault()
    with pytest.raises(MissingCredentialError) as exc:
        vault.get("ai_gateway")
    assert "ai_gateway" in str(exc.value)
    assert SECRET not in str(exc.value)


def test_has() -> None:
    vault = make_vault()
    assert vault.has("llm")
    assert not vault.has("langsmith")


def test_rejects_empty_and_unknown_provider() -> None:
    vault = CredentialVault(run_id="run-1")
    with pytest.raises(ValueError, match="empty"):
        vault.put("llm", "   ")
    with pytest.raises(ValueError, match="provider"):
        vault.put("smtp", "x" * 20)  # type: ignore[arg-type]


def test_repr_and_str_hide_values() -> None:
    vault = make_vault()
    for text in (repr(vault), str(vault)):
        assert SECRET not in text
        assert "llm" in text


def test_values_for_redaction() -> None:
    assert sorted(make_vault().values_for_redaction()) == sorted(
        [SECRET, "tvly-test-abcdefghijklmnop"]
    )


def test_clear_wipes_everything() -> None:
    vault = make_vault()
    vault.clear()
    assert vault.values_for_redaction() == []
    assert not vault.has("llm")
    with pytest.raises(MissingCredentialError):
        vault.get("llm")


def test_context_manager_clears_on_exit() -> None:
    with make_vault() as vault:
        assert vault.has("llm")
    assert not vault.has("llm")


def test_cannot_be_pickled() -> None:
    with pytest.raises(TypeError, match="serial"):
        pickle.dumps(make_vault())


def test_cannot_be_json_serialized() -> None:
    with pytest.raises(TypeError):
        json.dumps(make_vault())


def test_copy_shares_the_same_instance() -> None:
    # deepcopy must not clone secrets into a second object that escapes clear().
    vault = make_vault()
    assert copy.copy(vault) is vault
    assert copy.deepcopy(vault) is vault
