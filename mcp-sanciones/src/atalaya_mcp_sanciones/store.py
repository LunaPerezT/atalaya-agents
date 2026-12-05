"""SQLite index of sanctioned entities with a token table for candidate retrieval."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterable
from pathlib import Path

from atalaya_mcp_sanciones.normalize import clean_identifier, normalize, tokens
from atalaya_mcp_sanciones.sources import Listing

INDEX_FILE = "sanciones.sqlite"

_SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS entities (
    id          INTEGER PRIMARY KEY,
    source      TEXT NOT NULL,
    ref         TEXT NOT NULL,
    name        TEXT NOT NULL,
    programmes  TEXT NOT NULL,
    listed_on   TEXT,
    countries   TEXT NOT NULL,
    url         TEXT NOT NULL,
    UNIQUE (source, ref)
);
CREATE TABLE IF NOT EXISTS names (
    id        INTEGER PRIMARY KEY,
    entity_id INTEGER NOT NULL,
    name      TEXT NOT NULL,
    norm      TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS name_tokens (
    token   TEXT NOT NULL,
    name_id INTEGER NOT NULL,
    PRIMARY KEY (token, name_id)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS identifiers (
    value     TEXT NOT NULL,
    entity_id INTEGER NOT NULL,
    PRIMARY KEY (value, entity_id)
) WITHOUT ROWID;
"""


def connect_rw(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(path)
    conn.executescript(_SCHEMA)
    return conn


def connect_ro(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def load(conn: sqlite3.Connection, source: str, listings: Iterable[Listing], generated: str) -> int:
    """Replaces every entity of `source` with `listings`."""
    conn.execute(
        "DELETE FROM name_tokens WHERE name_id IN (SELECT n.id FROM names n "
        "JOIN entities e ON e.id = n.entity_id WHERE e.source = ?)",
        (source,),
    )
    conn.execute(
        "DELETE FROM names WHERE entity_id IN (SELECT id FROM entities WHERE source = ?)",
        (source,),
    )
    conn.execute(
        "DELETE FROM identifiers WHERE entity_id IN (SELECT id FROM entities WHERE source = ?)",
        (source,),
    )
    conn.execute("DELETE FROM entities WHERE source = ?", (source,))
    count = 0
    for item in listings:
        cur = conn.execute(
            "INSERT OR IGNORE INTO entities "
            "(source, ref, name, programmes, listed_on, countries, url) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                item.source, item.ref, item.name, json.dumps(item.programmes, ensure_ascii=False),
                item.listed_on, json.dumps(item.countries, ensure_ascii=False), item.url,
            ),
        )  # fmt: skip
        if not cur.rowcount:
            continue
        entity_id = cur.lastrowid
        count += 1
        for name in (item.name, *item.aliases):
            norm = normalize(name)
            if not norm:
                continue
            name_id = conn.execute(
                "INSERT INTO names (entity_id, name, norm) VALUES (?, ?, ?)",
                (entity_id, name, norm),
            ).lastrowid
            conn.executemany(
                "INSERT OR IGNORE INTO name_tokens VALUES (?, ?)",
                [(t, name_id) for t in set(tokens(name))],
            )
        conn.executemany(
            "INSERT OR IGNORE INTO identifiers VALUES (?, ?)",
            [(v, entity_id) for i in item.identifiers if len(v := clean_identifier(i)) >= 5],
        )
    conn.executemany(
        "INSERT OR REPLACE INTO meta VALUES (?, ?)",
        [(f"{source}.generated", generated), (f"{source}.entities", str(count))],
    )
    conn.commit()
    return count


def get_meta(conn: sqlite3.Connection) -> dict[str, str]:
    return {k: v for k, v in conn.execute("SELECT key, value FROM meta")}
