"""Secret redaction for everything that leaves the agent: events, logs, recorded streams and
error messages (SEC-03, SEC-05; docs/02 §5.3).

Two layers: the literal values held in the run's vault (also long fragments of them, because
provider errors often echo a prefix or suffix of the key) and known key patterns. Keep the
pattern list in sync with scripts/ejecutar.ps1.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from typing import Any

from pydantic import BaseModel

REDACTED = "[REDACTED]"
TRUNCATION_MARK = "[…truncado]"
MIN_FRAGMENT = 12

_PATTERNS = [
    re.compile(p)
    for p in (
        r"sk-ant-[A-Za-z0-9_\-]{10,}",
        r"sk-(?:proj-)?[A-Za-z0-9_\-]{20,}",
        r"gsk_[A-Za-z0-9]{20,}",
        r"tvly-[A-Za-z0-9_\-]{10,}",
        r"fc-[A-Za-z0-9]{20,}",
        r"ak-[A-Za-z0-9]{16,}",  # Moonshot/Kimi key id echoed in provider errors
        r"lsv2_[A-Za-z0-9_]{20,}",
        r"sb_(?:secret|publishable)_[A-Za-z0-9_\-]{10,}",
        r"AIza[0-9A-Za-z_\-]{30,}",
        r"gh[pousr]_[A-Za-z0-9]{30,}",
        r"eyJ[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}",
    )
]
# Public alias for scanners that only look for key shapes (evals/trazas.py).
KEY_PATTERNS: tuple[re.Pattern[str], ...] = tuple(_PATTERNS)
_ASSIGNMENT = re.compile(
    r"(?i)\b((?:cf-aig-)?authorization|x-api-key|api[_-]?key|auth|password|secret|token)"
    r"(\s*[:=]\s*)([\"']?)(?:(?:bearer|basic)\s+)?[^\s\"',;]+"
)
_SENSITIVE_KEYS = re.compile(
    r"(?i)^(?:(?:cf-aig-)?authorization|proxy-authorization|x-api-key|api[_-]?key|"
    r"password|secret|token|access_token|refresh_token|cookie|set-cookie)$"
)


def truncate(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return text[: max(0, limit - len(TRUNCATION_MARK))] + TRUNCATION_MARK


class Redactor:
    def __init__(self, secrets: Iterable[str] = ()) -> None:
        self._secrets: list[str] = []
        self.add_secrets(secrets)

    def add_secrets(self, secrets: Iterable[str]) -> None:
        for s in secrets:
            if s and s not in self._secrets:
                self._secrets.append(s)
        # Longest first so a full value wins over its fragments.
        self._secrets.sort(key=len, reverse=True)

    def _secret_spans(self, text: str) -> list[tuple[int, int]]:
        spans: list[tuple[int, int]] = []
        for secret in self._secrets:
            if len(secret) < MIN_FRAGMENT:
                start = text.find(secret)
                while start != -1:
                    spans.append((start, start + len(secret)))
                    start = text.find(secret, start + 1)
                continue
            for offset in range(len(secret) - MIN_FRAGMENT + 1):
                window = secret[offset : offset + MIN_FRAGMENT]
                pos = text.find(window)
                while pos != -1:
                    # Grow the match in both directions while it keeps following the secret.
                    left, s_left = pos, offset
                    while left > 0 and s_left > 0 and text[left - 1] == secret[s_left - 1]:
                        left, s_left = left - 1, s_left - 1
                    right = pos + MIN_FRAGMENT
                    s_right = offset + MIN_FRAGMENT
                    while (
                        right < len(text)
                        and s_right < len(secret)
                        and text[right] == secret[s_right]
                    ):
                        right, s_right = right + 1, s_right + 1
                    spans.append((left, right))
                    pos = text.find(window, pos + 1)
        return spans

    def redact_text(self, text: str) -> str:
        spans = sorted(self._secret_spans(text))
        if spans:
            merged: list[list[int]] = []
            for start, end in spans:
                if merged and start <= merged[-1][1]:
                    merged[-1][1] = max(merged[-1][1], end)
                else:
                    merged.append([start, end])
            pieces: list[str] = []
            cursor = 0
            for start, end in merged:
                pieces.append(text[cursor:start])
                pieces.append(REDACTED)
                cursor = end
            pieces.append(text[cursor:])
            text = "".join(pieces)
        for pattern in _PATTERNS:
            text = pattern.sub(REDACTED, text)
        return _ASSIGNMENT.sub(lambda m: f"{m.group(1)}{m.group(2)}{m.group(3)}{REDACTED}", text)

    def redact(self, value: Any) -> Any:
        """Return a redacted deep copy of str / Mapping / list / tuple / Pydantic payloads."""
        if isinstance(value, str):
            return self.redact_text(value)
        if isinstance(value, BaseModel):
            return self.redact(value.model_dump(mode="json"))
        if isinstance(value, Mapping):
            out: dict[Any, Any] = {}
            for key, item in value.items():
                if isinstance(key, str) and _SENSITIVE_KEYS.match(key) and item is not None:
                    out[key] = REDACTED
                else:
                    out[key] = self.redact(item)
            return out
        if isinstance(value, list):
            return [self.redact(v) for v in value]
        if isinstance(value, tuple):
            return tuple(self.redact(v) for v in value)
        return value
