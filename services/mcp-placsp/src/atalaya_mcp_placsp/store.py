"""SQLite index of PLACSP tenders and awards.

Written only by the offline builder and the startup refresh; the MCP server opens it read-only.
Every query is parameterized (SEC-51).
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterable
from datetime import UTC, datetime
from pathlib import Path

from atalaya_mcp_placsp.codice import Deleted, Tender
from atalaya_mcp_placsp.normalize import normalize_name, normalize_text

SCHEMA_VERSION = "1"

_SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS tenders (
    entry_id      INTEGER PRIMARY KEY,
    updated       TEXT NOT NULL,
    status        TEXT NOT NULL,
    title         TEXT NOT NULL,
    title_norm    TEXT NOT NULL,
    folder_id     TEXT,
    buyer_name    TEXT,
    buyer_nif     TEXT,
    contract_type TEXT,
    procedure     TEXT,
    nuts          TEXT,
    budget        REAL,
    deadline      TEXT,
    url           TEXT NOT NULL,
    detail        TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS tenders_open ON tenders (status, deadline);
CREATE TABLE IF NOT EXISTS tender_cpv (
    entry_id INTEGER NOT NULL,
    cpv      TEXT NOT NULL,
    PRIMARY KEY (cpv, entry_id)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS awards (
    entry_id    INTEGER NOT NULL,
    lot         TEXT,
    winner_nif  TEXT,
    winner_name TEXT,
    winner_norm TEXT,
    winner_kind TEXT NOT NULL,
    amount      REAL,
    award_date  TEXT,
    received    INTEGER,
    sme         INTEGER
);
CREATE INDEX IF NOT EXISTS awards_nif ON awards (winner_nif);
CREATE INDEX IF NOT EXISTS awards_norm ON awards (winner_norm);
CREATE INDEX IF NOT EXISTS awards_entry ON awards (entry_id);
CREATE TABLE IF NOT EXISTS deleted (entry_id INTEGER PRIMARY KEY, deleted_at TEXT NOT NULL);
"""


def connect_rw(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(path)
    conn.executescript(_SCHEMA)
    conn.execute("INSERT OR IGNORE INTO meta VALUES ('schema', ?)", (SCHEMA_VERSION,))
    return conn


def connect_ro(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def _detail(t: Tender) -> str:
    return json.dumps(
        {
            "criteria": [{"description": d, "weight": w} for d, w in t.criteria],
            "documents": [{"name": n, "url": u} for n, u in t.documents],
            "lots": t.lots,
        },
        ensure_ascii=False,
    )


def _iso(dt: datetime) -> str:
    return dt.astimezone(UTC).isoformat(timespec="seconds")


def stamp_of(item: Tender | Deleted) -> str:
    return _iso(item.when if isinstance(item, Deleted) else item.updated)


def upsert(conn: sqlite3.Connection, item: Tender | Deleted) -> bool:
    """Applies one feed item if it is newer than what the index holds. Returns True if applied."""
    stamp = stamp_of(item)
    gone = conn.execute(
        "SELECT deleted_at FROM deleted WHERE entry_id = ?", (item.entry_id,)
    ).fetchone()
    if gone is not None and gone[0] >= stamp:
        return False  # files are not read in order: an older version must not resurrect it
    row = conn.execute(
        "SELECT updated FROM tenders WHERE entry_id = ?", (item.entry_id,)
    ).fetchone()
    if row is not None and row[0] >= stamp:
        return False
    conn.execute("DELETE FROM tender_cpv WHERE entry_id = ?", (item.entry_id,))
    conn.execute("DELETE FROM awards WHERE entry_id = ?", (item.entry_id,))
    if isinstance(item, Deleted):
        conn.execute("DELETE FROM tenders WHERE entry_id = ?", (item.entry_id,))
        conn.execute("INSERT OR REPLACE INTO deleted VALUES (?, ?)", (item.entry_id, stamp))
        return True
    t = item
    conn.execute(
        "INSERT OR REPLACE INTO tenders VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            t.entry_id, stamp, t.status, t.title, normalize_text(t.title), t.folder_id,
            t.buyer_name, t.buyer_nif, t.contract_type, t.procedure, t.nuts, t.budget,
            t.deadline, t.url, _detail(t),
        ),
    )  # fmt: skip
    conn.executemany(
        "INSERT OR IGNORE INTO tender_cpv VALUES (?, ?)", [(t.entry_id, c) for c in t.cpvs]
    )
    conn.executemany(
        "INSERT INTO awards VALUES (?,?,?,?,?,?,?,?,?,?)",
        [
            (
                t.entry_id, a.lot, a.winner_nif, a.winner_name,
                normalize_name(a.winner_name) if a.winner_name else None, a.winner_kind,
                a.amount, a.award_date, a.received, None if a.sme is None else int(a.sme),
            )
            for a in t.awards
        ],
    )  # fmt: skip
    return True


def apply_items(conn: sqlite3.Connection, items: Iterable[Tender | Deleted]) -> int:
    applied = 0
    newest: str | None = None
    oldest: str | None = None
    for item in items:
        if upsert(conn, item):
            applied += 1
        stamp = stamp_of(item)
        newest = stamp if newest is None or stamp > newest else newest
        oldest = stamp if oldest is None or stamp < oldest else oldest
    if newest is not None and oldest is not None:
        _widen_coverage(conn, oldest, newest)
    conn.commit()
    return applied


def _widen_coverage(conn: sqlite3.Connection, oldest: str, newest: str) -> None:
    meta = get_meta(conn)
    start = min(meta.get("coverage_from", oldest), oldest)
    end = max(meta.get("coverage_to", newest), newest)
    conn.executemany(
        "INSERT OR REPLACE INTO meta VALUES (?, ?)",
        [("coverage_from", start), ("coverage_to", end)],
    )


def get_meta(conn: sqlite3.Connection) -> dict[str, str]:
    return {k: v for k, v in conn.execute("SELECT key, value FROM meta")}


def set_meta(conn: sqlite3.Connection, key: str, value: str) -> None:
    conn.execute("INSERT OR REPLACE INTO meta VALUES (?, ?)", (key, value))
    conn.commit()


OPEN_FILE = "abiertas.sqlite"
AWARDS_FILE = "adjudicaciones.sqlite"
_TENDER_COLS = (
    "entry_id, updated, status, title, title_norm, folder_id, buyer_name, buyer_nif, "
    "contract_type, procedure, nuts, budget, deadline, url, detail"
)
# Awarded folders keep no detail nor normalized title: get_tender serves those from the open
# index, and the awards index must stay small enough to download at container start.
_AWARD_TENDER_COLS = _TENDER_COLS.replace("title_norm", "''").replace("detail", "'{}'")


def export(conn: sqlite3.Connection, dest: Path, *, kind: str, since: str) -> None:
    """Writes `abiertas` (open folders with a deadline from `since`) or `adjudicaciones`
    (folders awarded from `since`) as a standalone index with the same schema."""
    dest.unlink(missing_ok=True)
    connect_rw(dest).close()
    conn.execute("ATTACH DATABASE ? AS out", (str(dest),))
    try:
        if kind == "abiertas":
            conn.execute(
                f"INSERT INTO out.tenders SELECT {_TENDER_COLS} FROM tenders "  # noqa: S608
                "WHERE status IN ('PUB', 'PRE') AND (deadline IS NULL OR deadline >= ?)",
                (since,),
            )
        elif kind == "adjudicaciones":
            conn.execute(
                f"INSERT INTO out.tenders SELECT {_AWARD_TENDER_COLS} FROM tenders "  # noqa: S608
                "WHERE entry_id IN (SELECT entry_id FROM awards WHERE award_date >= ?)",
                (since,),
            )
        else:
            raise ValueError(f"Unknown export kind {kind!r}")
        conn.execute(
            "INSERT INTO out.tender_cpv SELECT c.entry_id, c.cpv FROM tender_cpv c "
            "WHERE c.entry_id IN (SELECT entry_id FROM out.tenders)"
        )
        conn.execute(
            "INSERT INTO out.awards SELECT * FROM awards "
            "WHERE entry_id IN (SELECT entry_id FROM out.tenders)"
        )
        conn.execute("INSERT OR REPLACE INTO out.meta SELECT * FROM meta WHERE key <> 'schema'")
        conn.execute("INSERT OR REPLACE INTO out.meta VALUES ('kind', ?)", (kind,))
        conn.commit()
    finally:
        conn.execute("DETACH DATABASE out")
    out = sqlite3.connect(dest)
    out.execute("VACUUM")
    out.close()


def merge(conn: sqlite3.Connection, source: Path) -> None:
    """Adds the folders of a previous export that the working index does not hold yet."""
    conn.execute("ATTACH DATABASE ? AS src", (str(source),))
    try:
        conn.execute(
            "CREATE TEMP TABLE new_ids AS SELECT entry_id FROM src.tenders "
            "WHERE entry_id NOT IN (SELECT entry_id FROM main.tenders)"
        )
        conn.execute(
            f"INSERT INTO main.tenders SELECT {_TENDER_COLS} FROM src.tenders "  # noqa: S608
            "WHERE entry_id IN (SELECT entry_id FROM new_ids)"
        )
        for table in ("tender_cpv", "awards"):
            conn.execute(
                f"INSERT INTO main.{table} SELECT * FROM src.{table} "  # noqa: S608
                "WHERE entry_id IN (SELECT entry_id FROM new_ids)"
            )
        conn.execute("DROP TABLE new_ids")
        meta = dict(conn.execute("SELECT key, value FROM src.meta").fetchall())
        if "coverage_from" in meta and "coverage_to" in meta:
            _widen_coverage(conn, meta["coverage_from"], meta["coverage_to"])
        conn.commit()
    finally:
        conn.execute("DETACH DATABASE src")
