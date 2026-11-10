"""Turn a recorded run (out/<run>/stream.jsonl, tens of MB) into a small test fixture.

    uv run python -m atalaya_agent.cli.compact_stream <in.jsonl> <out.jsonl>

- Token chunks of one message are merged into a single chunk (reasoning and text clipped);
  tool-argument deltas are dropped (the arguments are in the `model` updates).
- Long strings in updates (tool results, notes, report) are clipped.
- Everything goes through the redactor again, plus e-mail addresses and phone numbers (low
  value PII from public pages).
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path
from typing import Any

from atalaya_agent.security.redact import Redactor, truncate

MESSAGE_CLIP = 600
STRING_CLIP = 1500
REPORT_CLIP = 8000
_EMAIL = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")
# Phone numbers with space separators only: never ISO dates or figures such as 12.345.678.
_PHONE = re.compile(r"(?<![\w.])(?:\+\d{1,3}(?:\s\d{2,4}){3,4}|\d{3}\s\d{3}\s\d{3})(?![\w.])")
_KEEP_METADATA = ("lc_agent_name", "langgraph_node", "checkpoint_ns")


def _scrub(value: Any, redactor: Redactor, key: str = "") -> Any:
    if isinstance(value, str):
        text = _PHONE.sub("[teléfono]", _EMAIL.sub("[correo]", redactor.redact_text(value)))
        return truncate(text, REPORT_CLIP if key == "markdown" else STRING_CLIP)
    if isinstance(value, dict):
        return {k: _scrub(v, redactor, str(k)) for k, v in value.items()}
    if isinstance(value, list):
        return [_scrub(v, redactor, key) for v in value]
    return value


def _blocks(content: Any) -> tuple[str, str]:
    if isinstance(content, str):
        return "", content
    thinking, text = [], []
    for block in content or []:
        if block.get("type") == "thinking":
            thinking.append(block.get("thinking", ""))
        elif block.get("type") == "text":
            text.append(block.get("text", ""))
    return "".join(thinking), "".join(text)


def compact(lines: list[str]) -> list[dict[str, Any]]:
    redactor = Redactor()
    records = [json.loads(line) for line in lines if line.strip()]
    last: dict[tuple[str, str], int] = {}
    for i, rec in enumerate(records):
        if rec["mode"] == "messages" and rec["data"][0].get("type") == "AIMessageChunk":
            last[(":".join(rec["ns"]), rec["data"][0]["id"])] = i

    acc: dict[tuple[str, str], list[str]] = {}
    out: list[dict[str, Any]] = []
    for i, rec in enumerate(records):
        if rec["mode"] != "messages":
            out.append(_scrub(rec, redactor))
            continue
        chunk, metadata = rec["data"]
        if chunk.get("type") != "AIMessageChunk":
            continue
        key = (":".join(rec["ns"]), chunk["id"])
        thinking, text = _blocks(chunk.get("content"))
        parts = acc.setdefault(key, ["", ""])
        parts[0] += thinking
        parts[1] += text
        if last[key] != i:
            continue
        content = []
        if parts[0]:
            content.append({"type": "thinking", "thinking": truncate(parts[0], MESSAGE_CLIP)})
        if parts[1]:
            content.append({"type": "text", "text": truncate(parts[1], MESSAGE_CLIP)})
        merged = {
            "type": "AIMessageChunk",
            "id": chunk["id"],
            "content": content,
            "response_metadata": chunk.get("response_metadata", {}),
        }
        meta = {k: metadata[k] for k in _KEEP_METADATA if k in metadata}
        out.append(_scrub({**rec, "data": [merged, meta]}, redactor))
        del acc[key]
    return out


def main(argv: list[str] | None = None) -> int:
    args = argv if argv is not None else sys.argv[1:]
    if len(args) != 2:
        print(__doc__)
        return 2
    source, target = Path(args[0]), Path(args[1])
    records = compact(source.read_text("utf-8").splitlines())
    target.parent.mkdir(parents=True, exist_ok=True)
    with target.open("w", encoding="utf-8", newline="\n") as fh:
        for rec in records:
            fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
    print(f"{len(records)} records, {target.stat().st_size / 1e3:.0f} KB -> {target}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
