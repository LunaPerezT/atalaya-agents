"""`atalaya-sanciones build`: download the four lists and write sanciones.sqlite + manifest.json.

atalaya-sanciones build --out-dir datos
atalaya-sanciones build --out-dir datos --file eu=eu.xml --file un=un.xml   # offline
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import tempfile
import time
from datetime import UTC, datetime
from pathlib import Path

import httpx

from atalaya_mcp_sanciones.sources import PARSERS, SOURCES
from atalaya_mcp_sanciones.store import INDEX_FILE, connect_rw, get_meta, load

MAX_BYTES = 200 * 2**20
USER_AGENT = "Atalaya-demo/0.1 (cribado de sanciones; datos publicos)"
_GENERATED = {
    "eu": re.compile(rb'generationDate="([^"]+)"'),
    "un": re.compile(rb'dateGenerated="([^"]+)"'),
    "ofac": re.compile(rb"<Publish_Date>([^<]+)</Publish_Date>"),
    "uk": re.compile(rb"<DateGenerated>([^<]+)</DateGenerated>"),
}


def generated_at(source: str, path: Path) -> str:
    with path.open("rb") as fh:
        head = fh.read(8192)
    m = _GENERATED[source].search(head)
    return m.group(1).decode("ascii", "replace")[:40] if m else "desconocida"


def _resolve(http: httpx.Client, source: str) -> str:
    """Follows at most one redirect, and only to a host the source declares."""
    info = SOURCES[source]
    if not info.redirect_hosts:
        return info.url
    with http.stream("GET", info.url) as resp:
        if not resp.is_redirect:
            return info.url
        target = resp.url.join(resp.headers.get("location", ""))
    if target.scheme != "https" or target.host not in info.redirect_hosts:
        raise ValueError(f"Unexpected redirect for source {source!r}")
    return str(target)


def download(http: httpx.Client, source: str, dest: Path) -> None:
    with http.stream("GET", _resolve(http, source)) as resp, dest.open("wb") as fh:
        resp.raise_for_status()
        size = 0
        for chunk in resp.iter_bytes(1 << 16):
            size += len(chunk)
            if size > MAX_BYTES:
                raise ValueError("Download exceeds the size limit")
            fh.write(chunk)


def build(out_dir: Path, files: dict[str, Path]) -> dict[str, object]:
    out_dir.mkdir(parents=True, exist_ok=True)
    target = out_dir / INDEX_FILE
    work = target.with_suffix(".tmp")
    work.unlink(missing_ok=True)
    conn = connect_rw(work)
    with (
        tempfile.TemporaryDirectory() as tmp,
        httpx.Client(
            timeout=180, follow_redirects=False, headers={"User-Agent": USER_AGENT}
        ) as http,
    ):
        for source in SOURCES:
            path = files.get(source)
            if path is None:
                path = Path(tmp) / f"{source}.xml"
                download(http, source, path)
            with path.open("rb") as fh:
                load(conn, source, PARSERS[source](fh), generated_at(source, path))
    conn.execute(
        "INSERT OR REPLACE INTO meta VALUES ('built_at', ?)",
        (datetime.now(UTC).isoformat(timespec="seconds"),),
    )
    conn.commit()
    meta = get_meta(conn)
    conn.execute("VACUUM")
    conn.close()
    work.replace(target)
    digest = hashlib.sha256(target.read_bytes()).hexdigest()
    manifest: dict[str, object] = {
        "schema": 1,
        "files": {INDEX_FILE: {"sha256": digest, "bytes": target.stat().st_size}},
        "meta": meta,
    }
    (out_dir / "manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    return manifest


def main() -> None:
    parser = argparse.ArgumentParser(prog="atalaya-sanciones")
    sub = parser.add_subparsers(required=True)
    b = sub.add_parser("build")
    b.add_argument("--out-dir", type=Path, required=True)
    b.add_argument("--file", action="append", default=[], help="source=path (offline input)")
    args = parser.parse_args()
    files = {}
    for item in args.file:
        source, _, path = item.partition("=")
        if source not in SOURCES:
            parser.error(f"unknown source {source!r}")
        files[source] = Path(path)
    started = time.monotonic()
    manifest = build(args.out_dir, files)
    print(json.dumps(manifest, indent=2))
    print(f"built in {time.monotonic() - started:.0f} s")
