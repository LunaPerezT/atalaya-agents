import sqlite3
from dataclasses import replace
from datetime import datetime
from pathlib import Path

from atalaya_mcp_placsp.codice import Deleted, Tender, iter_feed
from atalaya_mcp_placsp.store import (
    AWARDS_FILE,
    OPEN_FILE,
    apply_items,
    connect_ro,
    connect_rw,
    export,
    get_meta,
    merge,
)


def _work(tmp_path: Path, feed_path: Path) -> sqlite3.Connection:
    conn = connect_rw(tmp_path / "work.sqlite")
    with feed_path.open("rb") as fh:
        apply_items(conn, (i for i in iter_feed(fh) if isinstance(i, Tender | Deleted)))
    return conn


def _ids(path: Path) -> list[int]:
    with connect_ro(path) as conn:
        return [r[0] for r in conn.execute("SELECT entry_id FROM tenders ORDER BY 1")]


def test_newer_version_wins_regardless_of_order(tmp_path: Path, feed_path: Path) -> None:
    conn = _work(tmp_path, feed_path)
    status = conn.execute("SELECT status FROM tenders WHERE entry_id = 1001").fetchone()[0]
    assert status == "PUB"


def test_tombstone_wins_over_older_versions_read_later(tmp_path: Path, feed_path: Path) -> None:
    conn = _work(tmp_path, feed_path)  # holds a tombstone for 1009 at 2026-11-01T18:00Z
    older = Tender(
        entry_id=1009, updated=datetime.fromisoformat("2026-10-01T00:00:00+00:00"),
        url="https://contrataciondelestado.es/x", folder_id=None, title="t", status="PUB",
        buyer_name=None, buyer_nif=None, contract_type=None, procedure=None, nuts=None,
        budget=None, deadline=None, cpvs=(),
    )  # fmt: skip
    assert apply_items(conn, [older]) == 0
    newer = replace(older, updated=datetime.fromisoformat("2026-11-02T00:00:00+00:00"))
    assert apply_items(conn, [newer]) == 1  # republished after the deletion


def test_export_split_and_merge(tmp_path: Path, feed_path: Path) -> None:
    conn = _work(tmp_path, feed_path)
    out = tmp_path / "datos"
    out.mkdir()
    export(conn, out / OPEN_FILE, kind="abiertas", since="2026-11-01")
    export(conn, out / AWARDS_FILE, kind="adjudicaciones", since="2023-11-01")
    assert _ids(out / OPEN_FILE) == [1001]  # 1002's deadline has passed
    assert _ids(out / AWARDS_FILE) == [1003]
    with connect_ro(out / AWARDS_FILE) as awards:
        detail, norm = awards.execute("SELECT detail, title_norm FROM tenders").fetchone()
        assert (detail, norm) == ("{}", "")
        assert get_meta(awards)["kind"] == "adjudicaciones"

    fresh = connect_rw(tmp_path / "fresh.sqlite")
    merge(fresh, out / OPEN_FILE)
    merge(fresh, out / AWARDS_FILE)
    ids = [r[0] for r in fresh.execute("SELECT entry_id FROM tenders ORDER BY 1")]
    assert ids == [1001, 1003]
    assert fresh.execute("SELECT COUNT(*) FROM awards").fetchone()[0] == 2
    assert "coverage_to" in get_meta(fresh)
