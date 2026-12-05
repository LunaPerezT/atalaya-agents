"""Stream recorder: every chunk of a run as one redacted JSON line. Input for the event
normalizer fixtures and tests of phase 04.

Line format: {"t": seconds since start, "ns": [namespace...], "mode": stream mode, "data": ...}
"""

from __future__ import annotations

import dataclasses
import json
import time
from pathlib import Path
from types import TracebackType
from typing import IO, Any, Self

from langchain_core.messages import BaseMessage
from pydantic import BaseModel

from atalaya_agent.security.redact import Redactor


def to_jsonable(obj: Any, _depth: int = 0) -> Any:
    if _depth > 40:
        return "[max depth]"
    if obj is None or isinstance(obj, (bool, int, float, str)):
        return obj
    if isinstance(obj, BaseMessage):
        return to_jsonable(obj.model_dump(exclude_none=True), _depth + 1)
    if isinstance(obj, BaseModel):
        return to_jsonable(obj.model_dump(mode="json"), _depth + 1)
    if dataclasses.is_dataclass(obj) and not isinstance(obj, type):
        return {
            f.name: to_jsonable(getattr(obj, f.name), _depth + 1)
            for f in dataclasses.fields(obj)
            if f.repr
        }
    if isinstance(obj, dict):
        return {str(k): to_jsonable(v, _depth + 1) for k, v in obj.items()}
    if isinstance(obj, (list, tuple, set, frozenset)):
        return [to_jsonable(v, _depth + 1) for v in obj]
    if hasattr(obj, "_asdict"):
        return to_jsonable(obj._asdict(), _depth + 1)
    return f"<{type(obj).__name__}>"


class StreamRecorder:
    def __init__(self, path: Path, redactor: Redactor) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        self._redactor = redactor
        self._file: IO[str] = path.open("w", encoding="utf-8", newline="\n")
        self._t0 = time.monotonic()
        self.lines = 0

    def write(self, namespace: tuple[str, ...], mode: str, data: Any) -> None:
        record = {
            "t": round(time.monotonic() - self._t0, 3),
            "ns": list(namespace),
            "mode": mode,
            "data": self._redactor.redact(to_jsonable(data)),
        }
        self._file.write(json.dumps(record, ensure_ascii=False) + "\n")
        self.lines += 1

    def close(self) -> None:
        if not self._file.closed:
            self._file.close()

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.close()
