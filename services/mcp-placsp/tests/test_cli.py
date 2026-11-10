"""`atalaya-placsp build` as the daily `indices` workflow runs it: extend the previous
published build and apply the head of the live feed (docs/02 §7)."""

import json
import sqlite3
import sys
from collections.abc import Callable
from pathlib import Path

import httpx
import pytest

from atalaya_mcp_placsp import cli, sync
from atalaya_mcp_placsp.store import AWARDS_FILE, OPEN_FILE

HEAD = f"{sync.FEEDS['perfiles']}.atom"


def _run(monkeypatch: pytest.MonkeyPatch, *argv: str) -> None:
    monkeypatch.setattr(sys, "argv", ["atalaya-placsp", *argv])
    cli.main()


def _count(path: Path) -> int:
    with sqlite3.connect(path) as conn:
        return int(conn.execute("SELECT count(*) FROM tenders").fetchone()[0])


def test_build_with_feed_pages_applies_the_live_feed_on_top_of_a_base(
    tmp_path: Path, feed_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        if str(request.url) == HEAD:
            return httpx.Response(200, content=feed_path.read_bytes())
        return httpx.Response(404)

    factory: Callable[..., httpx.Client] = lambda **_: httpx.Client(  # noqa: E731
        transport=httpx.MockTransport(handler)
    )
    monkeypatch.setattr(sync, "client", factory)

    empty = tmp_path / "base"
    _run(monkeypatch, "build", "--out-dir", str(empty))
    assert _count(empty / OPEN_FILE) == 0

    out = tmp_path / "hoy"
    _run(
        monkeypatch,
        "build", "--out-dir", str(out), "--base", str(empty),
        "--feeds", "perfiles", "--feed-pages", "1",
    )  # fmt: skip
    assert seen == [HEAD]
    assert _count(out / OPEN_FILE) + _count(out / AWARDS_FILE) > 0
    manifest = json.loads((out / "manifest.json").read_text())
    assert sorted(manifest["files"]) == [OPEN_FILE, AWARDS_FILE]


def test_feed_pages_is_bounded(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    with pytest.raises(SystemExit):
        _run(monkeypatch, "build", "--out-dir", str(tmp_path), "--feed-pages", "500")
