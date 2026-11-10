"""Internal token of the Worker (docs/02 §4; SEC-18, SEC-27). Every bad token is a 401."""

from __future__ import annotations

import base64
import json
import time
import uuid
from typing import Any

import jwt
import pytest
from pydantic import SecretStr

from atalaya_agent.api.auth import (
    INTERNAL_AUDIENCE,
    INTERNAL_ISSUER,
    InvalidInternalTokenError,
    verify_internal_token,
)

SECRET = "-".join(["fake", "internal", "secret"] * 4)  # >= 32 bytes, not a real key
RUN_ID = str(uuid.uuid4())
USER_ID = str(uuid.uuid4())


def claims(**overrides: Any) -> dict[str, Any]:
    now = int(time.time())
    base = {
        "iss": INTERNAL_ISSUER,
        "aud": INTERNAL_AUDIENCE,
        "iat": now,
        "exp": now + 60,
        "run_id": RUN_ID,
        "user_id": USER_ID,
        "mode": "owner",
    }
    base.update(overrides)
    return {k: v for k, v in base.items() if v is not None}


def mint(payload: dict[str, Any] | None = None, *, key: str = SECRET, alg: str = "HS256") -> str:
    return jwt.encode(payload if payload is not None else claims(), key, algorithm=alg)


def verify(token: str | None, run_id: str = RUN_ID) -> Any:
    return verify_internal_token(token, secret=SecretStr(SECRET), run_id=run_id)


def test_valid_token_returns_claims() -> None:
    got = verify(mint())
    assert str(got.run_id) == RUN_ID
    assert str(got.user_id) == USER_ID
    assert got.mode == "owner"


@pytest.mark.parametrize("token", [None, "", "not-a-jwt", "a.b.c"])
def test_missing_or_garbage_token(token: str | None) -> None:
    with pytest.raises(InvalidInternalTokenError):
        verify(token)


def test_expired_token() -> None:
    now = int(time.time())
    with pytest.raises(InvalidInternalTokenError):
        verify(mint(claims(iat=now - 120, exp=now - 60)))


def test_other_audience() -> None:
    with pytest.raises(InvalidInternalTokenError):
        verify(mint(claims(aud="authenticated")))


def test_other_issuer() -> None:
    with pytest.raises(InvalidInternalTokenError):
        verify(mint(claims(iss="someone-else")))


def test_other_run_id() -> None:
    with pytest.raises(InvalidInternalTokenError):
        verify(mint(claims(run_id=str(uuid.uuid4()))))


def test_wrong_key() -> None:
    with pytest.raises(InvalidInternalTokenError):
        verify(mint(key="another-secret-0123456789abcdefghijklmnopq"))


@pytest.mark.parametrize("missing", ["exp", "iat", "aud", "iss", "run_id", "user_id", "mode"])
def test_required_claims(missing: str) -> None:
    with pytest.raises(InvalidInternalTokenError):
        verify(mint(claims(**{missing: None})))


def test_long_lived_token_is_rejected() -> None:
    now = int(time.time())
    with pytest.raises(InvalidInternalTokenError):
        verify(mint(claims(iat=now, exp=now + 3600)))


def test_token_from_the_future_is_rejected() -> None:
    now = int(time.time())
    with pytest.raises(InvalidInternalTokenError):
        verify(mint(claims(iat=now + 300, exp=now + 360)))


def test_invalid_mode() -> None:
    with pytest.raises(InvalidInternalTokenError):
        verify(mint(claims(mode="admin")))


def _b64(data: dict[str, Any]) -> str:
    raw = json.dumps(data, separators=(",", ":")).encode()
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def test_alg_none_is_rejected() -> None:
    token = f"{_b64({'alg': 'none', 'typ': 'JWT'})}.{_b64(claims())}."
    with pytest.raises(InvalidInternalTokenError):
        verify(token)


def test_other_algorithm_is_rejected() -> None:
    # HS512 with the right secret: only HS256 is on the allow list.
    with pytest.raises(InvalidInternalTokenError):
        verify(mint(alg="HS512"))


def test_error_message_reveals_nothing() -> None:
    with pytest.raises(InvalidInternalTokenError) as info:
        verify(mint(claims(aud="authenticated")))
    assert str(info.value) == "Invalid internal token"


def test_short_secret_is_refused() -> None:
    with pytest.raises(ValueError, match="secret"):
        verify_internal_token(mint(), secret=SecretStr("short"), run_id=RUN_ID)
