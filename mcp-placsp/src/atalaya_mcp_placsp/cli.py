"""`atalaya-placsp`: build or refresh the index offline.

    atalaya-placsp build --out-dir datos --months 202510 202509 ...
    atalaya-placsp build --out-dir datos --base datos-anterior --months 202511
    atalaya-placsp build --out-dir datos --zip local.zip --atom page.atom
    atalaya-placsp build --out-dir hoy --base ayer --feed-pages 20     # daily (indices workflow)
    atalaya-placsp refresh --index datos/abiertas.sqlite --max-pages 3

`build` writes abiertas.sqlite, adjudicaciones.sqlite and manifest.json (SHA-256 of each).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import tempfile
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

from atalaya_mcp_placsp import sync
from atalaya_mcp_placsp.store import (
    AWARDS_FILE,
    OPEN_FILE,
    connect_rw,
    export,
    get_meta,
    merge,
    set_meta,
)


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        while chunk := fh.read(1 << 20):
            digest.update(chunk)
    return digest.hexdigest()


def write_manifest(out_dir: Path) -> dict[str, object]:
    files = {}
    for name in (OPEN_FILE, AWARDS_FILE):
        path = out_dir / name
        files[name] = {"sha256": _sha256(path), "bytes": path.stat().st_size}
    manifest: dict[str, object] = {"schema": 1, "files": files}
    (out_dir / "manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    return manifest


def _build(args: argparse.Namespace) -> None:
    started = time.monotonic()
    args.out_dir.mkdir(parents=True, exist_ok=True)
    work = Path(tempfile.mkdtemp()) / "trabajo.sqlite"
    conn = connect_rw(work)
    for name in (OPEN_FILE, AWARDS_FILE):
        if args.base and (args.base / name).is_file():
            merge(conn, args.base / name)
    applied = 0
    for path in args.zip or []:
        applied += sync.load_zip(conn, path)
    for path in args.atom or []:
        applied += sync.load_atom(conn, path)
    if args.months:
        with sync.client() as http:
            applied += sync.build_from_months(conn, args.months, http, args.feeds)
    if args.feed_pages:
        with sync.client(timeout=60) as http:
            for feed in args.feeds:
                result = sync.refresh(conn, http, feed, max_pages=args.feed_pages)
                print(f"{feed}: {result}")
                applied += result.applied
    today = datetime.now(UTC).date()
    set_meta(conn, "built_at", datetime.now(UTC).isoformat(timespec="seconds"))
    export(conn, args.out_dir / OPEN_FILE, kind="abiertas", since=today.isoformat())
    awards_since = (today - timedelta(days=365 * args.awards_years)).isoformat()
    export(conn, args.out_dir / AWARDS_FILE, kind="adjudicaciones", since=awards_since)
    conn.close()
    work.unlink()
    manifest = write_manifest(args.out_dir)
    print(f"{applied} changes applied in {time.monotonic() - started:.0f} s")
    print(json.dumps(manifest, indent=2))


def _refresh(args: argparse.Namespace) -> None:
    conn = connect_rw(args.index)
    with sync.client(timeout=60) as http:
        for feed in args.feeds:
            result = sync.refresh(conn, http, feed, max_pages=args.max_pages)
            print(f"{feed}: {result}")
    print(get_meta(conn))
    conn.close()


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    parser = argparse.ArgumentParser(prog="atalaya-placsp")
    sub = parser.add_subparsers(required=True)

    build = sub.add_parser("build", help="Build (or extend) an index from ZIP/Atom files.")
    build.add_argument("--out-dir", type=Path, required=True)
    build.add_argument("--base", type=Path, help="Folder with a previous build to extend.")
    build.add_argument("--zip", type=Path, nargs="*")
    build.add_argument("--atom", type=Path, nargs="*")
    build.add_argument("--months", nargs="*", help="YYYYMM months to download.")
    build.add_argument("--feeds", nargs="*", default=list(sync.FEEDS), choices=list(sync.FEEDS))
    build.add_argument("--awards-years", type=int, default=3, choices=[1, 2, 3])
    build.add_argument(
        "--feed-pages",
        type=int,
        default=0,
        choices=range(51),
        metavar="0-50",
        help="Then apply up to N pages of the live feeds (stops at known changes).",
    )
    build.set_defaults(func=_build)

    refresh = sub.add_parser("refresh", help="Apply the latest pages of the live feeds.")
    refresh.add_argument("--index", type=Path, required=True)
    refresh.add_argument("--max-pages", type=int, default=3)
    refresh.add_argument("--feeds", nargs="*", default=list(sync.FEEDS), choices=list(sync.FEEDS))
    refresh.set_defaults(func=_refresh)

    args = parser.parse_args()
    args.func(args)
