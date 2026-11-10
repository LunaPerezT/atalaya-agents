"""Verification of the Worker's internal token (docs/02 §4; SEC-18, SEC-27).

`X-Internal-Token` is an HS256 JWT signed by the Worker with a shared secret, valid for 60 s,
with `aud=atalaya-agent`, `iss=atalaya-gateway` and the run it is meant for. The container has
no public ingress; the token is defence in depth. Every failure is the same opaque error.
"""

from __future__ import annotations

import time
from typing import Literal
from uuid import UUID

import jwt
from pydantic import BaseModel, ConfigDict, SecretStr, ValidationError

INTERNAL_AUDIENCE = "atalaya-agent"
INTERNAL_ISSUER = "atalaya-gateway"
ALGORITHMS = ["HS256"]
MAX_LIFETIME_S = 60
LEEWAY_S = 5
MIN_SECRET_BYTES = 32
_REQUIRED = ["exp", "iat", "aud", "iss", "run_id", "user_id", "mode"]


class InvalidInternalTokenError(Exception):
    def __init__(self) -> None:
        super().__init__("Invalid internal token")


class InternalClaims(BaseModel):
    model_config = ConfigDict(extra="ignore", frozen=True)

    run_id: UUID
    user_id: UUID
    mode: Literal["owner", "guest"]
    iat: int
    exp: int


def verify_internal_token(
    token: str | None, *, secret: SecretStr, run_id: str | UUID, now: float | None = None
) -> InternalClaims:
    key = secret.get_secret_value()
    if len(key.encode()) < MIN_SECRET_BYTES:
        raise ValueError("Internal token secret is too short")
    if not token:
        raise InvalidInternalTokenError
    now = time.time() if now is None else now
    try:
        raw = jwt.decode(
            token,
            key,
            algorithms=ALGORITHMS,
            audience=INTERNAL_AUDIENCE,
            issuer=INTERNAL_ISSUER,
            leeway=LEEWAY_S,
            options={"require": _REQUIRED, "verify_iat": True},
        )
        claims = InternalClaims.model_validate(raw)
    except (jwt.PyJWTError, ValidationError):
        raise InvalidInternalTokenError from None
    if claims.exp - claims.iat > MAX_LIFETIME_S or claims.iat > now + LEEWAY_S:
        raise InvalidInternalTokenError
    if str(claims.run_id) != str(run_id):
        raise InvalidInternalTokenError
    return claims
