"""Building and refreshing the index from PLACSP's open data.

Only the fixed feeds below are ever fetched; `rel="next"` links are followed only when they
point to the official hosts (checked in `codice._official`). Downloads are size-capped.
"""

from __future__ import annotations

import logging
import sqlite3
import tempfile
import zipfile
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import IO

import httpx

from atalaya_mcp_placsp.codice import Deleted, Tender, iter_feed
from atalaya_mcp_placsp.store import apply_items, get_meta, stamp_of

log = logging.getLogger(__name__)

BASE = "https://contrataciondelsectorpublico.gob.es/sindicacion"
# Profiles hosted on PLACSP + regional platforms aggregated into it (both without minor
# contracts).
FEEDS = {
    "perfiles": f"{BASE}/sindicacion_643/licitacionesPerfilesContratanteCompleto3",
    "agregadas": f"{BASE}/sindicacion_1044/PlataformasAgregadasSinMenores",
}
MAX_PAGE_BYTES = 64 * 2**20
MAX_ZIP_BYTES = 1536 * 2**20
USER_AGENT = "Atalaya-demo/0.1 (+datos abiertos PLACSP; uso de reutilizacion Ley 37/2007)"


def _items(source: IO[bytes]) -> Iterator[Tender | Deleted]:
    for item in iter_feed(source):
        if not isinstance(item, str):
            yield item


def load_zip(conn: sqlite3.Connection, path: Path) -> int:
    applied = 0
    with zipfile.ZipFile(path) as archive:
        for info in archive.infolist():
            if not info.filename.endswith(".atom") or info.file_size > MAX_PAGE_BYTES:
                continue
            with archive.open(info) as fh:
                applied += apply_items(conn, _items(fh))
    return applied


def load_atom(conn: sqlite3.Connection, path: Path) -> int:
    with path.open("rb") as fh:
        return apply_items(conn, _items(fh))


def _download(client: httpx.Client, url: str, dest: IO[bytes], limit: int) -> None:
    with client.stream("GET", url) as resp:
        resp.raise_for_status()
        size = 0
        for chunk in resp.iter_bytes(1 << 16):
            size += len(chunk)
            if size > limit:
                raise ValueError("Download exceeds the size limit")
            dest.write(chunk)
    dest.flush()
    dest.seek(0)


def client(timeout: float = 120.0) -> httpx.Client:
    return httpx.Client(
        timeout=timeout,
        follow_redirects=False,
        headers={"User-Agent": USER_AGENT},
    )


def build_from_months(
    conn: sqlite3.Connection, months: Iterable[str], http: httpx.Client, feeds: Iterable[str]
) -> int:
    """Downloads `<feed>_<YYYYMM>.zip` one at a time into a temporary file and loads it."""
    applied = 0
    for month in months:
        if not (len(month) == 6 and month.isdigit()):
            raise ValueError(f"Invalid month {month!r}")
        for feed in feeds:
            url = f"{FEEDS[feed]}_{month}.zip"
            with tempfile.NamedTemporaryFile(suffix=".zip", delete=False) as tmp:
                tmp_path = Path(tmp.name)
                try:
                    _download(http, url, tmp, MAX_ZIP_BYTES)
                except BaseException:
                    tmp_path.unlink(missing_ok=True)
                    raise
            try:
                n = load_zip(conn, tmp_path)
            finally:
                tmp_path.unlink(missing_ok=True)
            log.info("loaded %s: %d changes", url, n)
            applied += n
    return applied


@dataclass(frozen=True)
class RefreshResult:
    pages: int
    applied: int
    reached_known: bool


def refresh(
    conn: sqlite3.Connection, http: httpx.Client, feed: str, *, max_pages: int
) -> RefreshResult:
    """Reads the live feed from its head until it reaches changes the index already holds."""
    known = get_meta(conn).get("coverage_to", "")
    url: str | None = f"{FEEDS[feed]}.atom"
    pages = applied = 0
    while url and pages < max_pages:
        with tempfile.TemporaryFile() as tmp:
            _download(http, url, tmp, MAX_PAGE_BYTES)
            next_url: str | None = None
            batch: list[Tender | Deleted] = []
            for item in iter_feed(tmp):
                if isinstance(item, str):
                    next_url = item
                else:
                    batch.append(item)
        pages += 1
        applied += apply_items(conn, batch)
        oldest = min((stamp_of(i) for i in batch), default="")
        if known and oldest and oldest <= known:
            return RefreshResult(pages, applied, True)
        url = next_url
    return RefreshResult(pages, applied, False)
