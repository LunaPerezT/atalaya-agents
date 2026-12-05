"""Per-run source registry (docs/02 §3.4, SEC-38).

Sources live in the graph state (key `sources`) so they survive checkpoints and flow back
from parallel subagents; the reducer merges dictionaries. IDs derive from the canonical URL,
so two subagents that find the same page get the same ID without coordinating.
"""

from __future__ import annotations

import hashlib
import re
from datetime import UTC, datetime
from typing import Literal, NotRequired, TypedDict

SourceKind = Literal["search", "page", "mcp"]
CITATION = re.compile(r"\[(S[0-9a-f]{8})\]")
TITLE_LIMIT = 140
_MD_IMAGE = re.compile(r"!\[[^\]]*\]\([^)]*\)")
_MD_LINK = re.compile(r"\[([^\]]*)\]\([^)]*\)")
_MD_NOISE = re.compile(r"[#*_`>|<\[\]]+")
_HEADING_LINE = re.compile(r"^\s{0,3}#{1,3}\s+(.+)$", re.MULTILINE)
_CONTACT = re.compile(r"(\+?\d[\d .-]{7,}\d|\S+@\S+)")


class SourceRecord(TypedDict):
    id: str
    url: str
    title: str
    kind: SourceKind
    retrieved_at: str
    sha256: str
    published_date: NotRequired[str | None]


def clean_title(raw: str) -> str:
    """Plain, short title: no Markdown images or links (SEC-21), no phone numbers or e-mail
    addresses (SEC-41), at most TITLE_LIMIT characters."""
    text = _MD_IMAGE.sub(" ", raw)
    text = _MD_LINK.sub(lambda m: m.group(1), text)
    text = _CONTACT.sub(" ", text)
    text = " ".join(_MD_NOISE.sub(" ", text).split())
    if len(text) > TITLE_LIMIT:
        text = text[: TITLE_LIMIT - 1].rsplit(" ", 1)[0] + "…"
    return text


def title_from_markdown(text: str) -> str:
    """First heading of an extracted page, else its first line with real words."""
    heading = _HEADING_LINE.search(text[:20_000])
    if heading and clean_title(heading.group(1)):
        return clean_title(heading.group(1))
    for line in text.splitlines()[:40]:
        cleaned = clean_title(line)
        if len(cleaned) >= 8:
            return cleaned
    return ""


def source_id_for(url: str) -> str:
    return "S" + hashlib.sha256(url.encode("utf-8")).hexdigest()[:8]


def make_source(
    *,
    url: str,
    title: str,
    kind: SourceKind,
    content: str,
    published_date: str | None = None,
) -> SourceRecord:
    return SourceRecord(
        id=source_id_for(url),
        url=url,
        title=clean_title(title),
        kind=kind,
        retrieved_at=datetime.now(UTC).isoformat(),
        sha256=hashlib.sha256(content.encode("utf-8")).hexdigest(),
        published_date=published_date,
    )


def merge_sources(
    left: dict[str, SourceRecord] | None, right: dict[str, SourceRecord] | None
) -> dict[str, SourceRecord]:
    """State reducer. A fetched page upgrades an earlier search hit for the same URL."""
    merged = dict(left or {})
    for sid, record in (right or {}).items():
        current = merged.get(sid)
        if current is not None and current["kind"] == "page" and record["kind"] == "search":
            continue
        if current is not None and current["title"] and not record["title"]:
            record = {**record, "title": current["title"]}
        merged[sid] = record
    return merged


def cited_ids(markdown: str) -> list[str]:
    """Citation IDs in order of first appearance."""
    seen: dict[str, None] = {}
    for match in CITATION.finditer(markdown):
        seen.setdefault(match.group(1), None)
    return list(seen)
