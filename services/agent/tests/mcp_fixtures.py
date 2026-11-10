"""Builds MCP data folders from the servers' own fictional fixtures (no real data)."""

from __future__ import annotations

from pathlib import Path

from atalaya_mcp_placsp.codice import Deleted, Tender, iter_feed
from atalaya_mcp_placsp.store import AWARDS_FILE, OPEN_FILE, apply_items, connect_rw, export
from atalaya_mcp_sanciones.cli import build as build_sanctions

SERVICES = Path(__file__).resolve().parents[2]


def build_data_dirs(root: Path) -> dict[str, Path | None]:
    placsp = root / "placsp"
    placsp.mkdir()
    work = connect_rw(root / "work.sqlite")
    feed = SERVICES / "mcp-placsp" / "tests" / "fixtures" / "feed_ficticio.atom"
    with feed.open("rb") as fh:
        apply_items(work, (i for i in iter_feed(fh) if isinstance(i, Tender | Deleted)))
    export(work, placsp / OPEN_FILE, kind="abiertas", since="2026-11-01")
    export(work, placsp / AWARDS_FILE, kind="adjudicaciones", since="2023-11-01")
    work.close()
    fixtures = SERVICES / "mcp-sanciones" / "tests" / "fixtures"
    sanctions = root / "sanciones"
    build_sanctions(sanctions, {s: fixtures / f"{s}.xml" for s in ("eu", "un", "ofac", "uk")})
    return {"placsp": placsp, "sanciones": sanctions}
