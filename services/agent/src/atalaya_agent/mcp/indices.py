"""Signed delivery of the MCP servers' indices (docs/02 §7, SEC-33, SEC-60).

The `indices` workflow builds each server's SQLite files, gzips them under content-addressed
names (`<server>/<sha256>.<file>.gz`) and publishes `<server>/index.json`: the manifest and its
Ed25519 signature in one envelope, so replacing it is atomic (objects first, envelope last).
The container downloads them at startup, without any key, in a worker thread:

- the manifest must carry a valid signature for the key pinned in config.INDEX_PUBLIC_KEY, name
  this server and only its known files, and not be older than the one already installed;
- every file must decompress to exactly its declared size and SHA-256;
- nothing replaces the installed index until every file has passed (then `os.replace`, which
  the servers pick up on their next call: they open the SQLite per call).

    python -m atalaya_agent.mcp.indices keygen --private-out <file>     # once, by the owner
    python -m atalaya_agent.mcp.indices publish --server sanciones --src datos --out salida
    python -m atalaya_agent.mcp.indices fetch --server placsp --out anterior --allow-missing
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import gzip
import hashlib
import json
import logging
import os
import zlib
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Literal

import httpx
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from atalaya_agent.mcp.config import SERVERS

log = logging.getLogger("atalaya.mcp.indices")

MANIFEST = "manifest.json"  # build manifest, and the installed copy in the data folder
ENVELOPE = "index.json"  # published: {"manifest": b64, "signature": b64}
MAX_INDEX_BYTES = 1536 * 2**20  # per file, decompressed
_MAX_MANIFEST_BYTES = 64 * 2**10
_CLOCK_SKEW = timedelta(hours=1)
_CHUNK = 1 << 16


class IndexIntegrityError(RuntimeError):
    """A published index failed a signature, hash, size or freshness check."""


class IndexFile(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    object: str = Field(pattern=r"^[a-z]+/[0-9a-f]{64}\.[a-z_]+\.sqlite\.gz$")
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    bytes: int = Field(gt=0, le=MAX_INDEX_BYTES)
    gz_bytes: int = Field(gt=0, le=MAX_INDEX_BYTES)


class IndexManifest(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal[1] = Field(alias="schema")
    server: str
    built_at: datetime
    files: dict[str, IndexFile]


# ---------------------------------------------------------------- keys


def encode_private_key(key: Ed25519PrivateKey) -> str:
    from cryptography.hazmat.primitives.serialization import NoEncryption, PrivateFormat

    raw = key.private_bytes(Encoding.Raw, PrivateFormat.Raw, NoEncryption())
    return base64.b64encode(raw).decode("ascii")


def load_private_key(text: str) -> Ed25519PrivateKey:
    return Ed25519PrivateKey.from_private_bytes(base64.b64decode(text.strip(), validate=True))


def encode_public_key(key: Ed25519PrivateKey) -> str:
    raw = key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
    return base64.b64encode(raw).decode("ascii")


# ---------------------------------------------------------------- publish (CI)


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        while chunk := fh.read(1 << 20):
            digest.update(chunk)
    return digest.hexdigest()


def publish(
    server: str, src: Path, out: Path, key: Ed25519PrivateKey, *, now: datetime | None = None
) -> dict[str, object]:
    """Turns a server's build folder (its files + build manifest.json) into bucket objects."""
    spec = SERVERS[server]
    built = json.loads((src / MANIFEST).read_text(encoding="utf-8"))
    names = sorted(built["files"])
    if names != sorted(spec.index_files):
        raise ValueError(f"Build of {server!r} has file set {names}, expected {spec.index_files}")
    folder = out / server
    folder.mkdir(parents=True, exist_ok=True)
    files: dict[str, object] = {}
    for name in names:
        path = src / name
        digest = _sha256(path)
        if digest != built["files"][name]["sha256"]:
            raise ValueError(f"{name}: does not match its build manifest")
        obj = f"{server}/{digest}.{name}.gz"
        # mtime=0: the same build gives the same object bytes.
        with (
            path.open("rb") as fh,
            (out / obj).open("wb") as dst,
            gzip.GzipFile(fileobj=dst, mode="wb", compresslevel=9, mtime=0) as gz,
        ):
            while chunk := fh.read(1 << 20):
                gz.write(chunk)
        files[name] = {
            "object": obj,
            "sha256": digest,
            "bytes": path.stat().st_size,
            "gz_bytes": (out / obj).stat().st_size,
        }
    manifest = {
        "schema": 1,
        "server": server,
        "built_at": (now or datetime.now(UTC)).isoformat(timespec="seconds"),
        "files": files,
    }
    IndexManifest.model_validate(manifest)
    raw = json.dumps(manifest, indent=2).encode("utf-8")
    envelope = {
        "manifest": base64.b64encode(raw).decode("ascii"),
        "signature": base64.b64encode(key.sign(raw)).decode("ascii"),
    }
    (folder / ENVELOPE).write_text(json.dumps(envelope), encoding="utf-8")
    return manifest


def open_envelope(body: bytes, server: str) -> tuple[bytes, bytes]:
    try:
        envelope = json.loads(body)
        return (
            base64.b64decode(envelope["manifest"], validate=True),
            envelope["signature"].encode("ascii"),
        )
    except (ValueError, KeyError, TypeError, AttributeError) as exc:
        raise IndexIntegrityError(f"{server}: malformed index envelope") from exc


# ---------------------------------------------------------------- install (container)


def verify_manifest(raw: bytes, signature: bytes, public_key: bytes, server: str) -> IndexManifest:
    try:
        Ed25519PublicKey.from_public_bytes(public_key).verify(
            base64.b64decode(signature.strip(), validate=True), raw
        )
    except (InvalidSignature, ValueError) as exc:
        raise IndexIntegrityError(f"{server}: invalid manifest signature") from exc
    try:
        manifest = IndexManifest.model_validate_json(raw)
    except ValidationError as exc:
        raise IndexIntegrityError(f"{server}: malformed manifest") from exc
    if manifest.server != server:
        raise IndexIntegrityError(f"{server}: manifest is for another server")
    if sorted(manifest.files) != sorted(SERVERS[server].index_files):
        raise IndexIntegrityError(f"{server}: unexpected file set in manifest")
    for name, entry in manifest.files.items():
        if entry.object != f"{server}/{entry.sha256}.{name}.gz":
            raise IndexIntegrityError(f"{server}: object name does not match {name}")
    return manifest


def installed(data_dir: Path) -> IndexManifest | None:
    try:
        return IndexManifest.model_validate_json((data_dir / MANIFEST).read_bytes())
    except (OSError, ValidationError):
        return None


def _get_small(http: httpx.Client, url: str) -> bytes:
    with http.stream("GET", url) as resp:
        if resp.status_code != 200:
            raise IndexIntegrityError(f"HTTP {resp.status_code} for {url.rsplit('/', 2)[-2:]}")
        body = bytearray()
        for chunk in resp.iter_bytes():
            body += chunk
            if len(body) > _MAX_MANIFEST_BYTES:
                raise IndexIntegrityError("manifest exceeds the size limit")
        return bytes(body)


def _download(http: httpx.Client, url: str, entry: IndexFile, dest: Path) -> None:
    """Streams, gunzips and hashes in one pass; never keeps more than the declared sizes."""
    inflater = zlib.decompressobj(wbits=31)
    digest = hashlib.sha256()
    received = written = 0
    with http.stream("GET", url) as resp:
        if resp.status_code != 200:
            raise IndexIntegrityError(f"HTTP {resp.status_code} for {entry.object}")
        with dest.open("wb") as fh:
            for chunk in resp.iter_raw(_CHUNK):
                received += len(chunk)
                if received > entry.gz_bytes:
                    raise IndexIntegrityError(f"{entry.object}: exceeds its declared size")
                # max_length bounds memory against a decompression bomb.
                data = inflater.decompress(chunk, entry.bytes - written + 1)
                written += len(data)
                if written > entry.bytes or inflater.unconsumed_tail:
                    raise IndexIntegrityError(f"{entry.object}: exceeds its declared size")
                digest.update(data)
                fh.write(data)
    if not inflater.eof or written != entry.bytes:
        raise IndexIntegrityError(f"{entry.object}: truncated or wrong size")
    if digest.hexdigest() != entry.sha256:
        raise IndexIntegrityError(f"{entry.object}: SHA-256 mismatch")


def install(
    server: str,
    base_url: str,
    data_dir: Path,
    *,
    public_key: bytes,
    http: httpx.Client,
    now: datetime | None = None,
) -> Literal["installed", "current"]:
    """Installs the published index of `server` into `data_dir` if it is newer."""
    body = _get_small(http, f"{base_url}/{server}/{ENVELOPE}")
    raw, signature = open_envelope(body, server)
    manifest = verify_manifest(raw, signature, public_key, server)
    if manifest.built_at > (now or datetime.now(UTC)).replace(microsecond=0) + _CLOCK_SKEW:
        raise IndexIntegrityError(f"{server}: manifest dated in the future")
    current = installed(data_dir)
    if current is not None:
        if manifest.built_at < current.built_at:
            raise IndexIntegrityError(f"{server}: published manifest is older than installed")
        if manifest.files == current.files:
            return "current"
    data_dir.mkdir(parents=True, exist_ok=True)
    parts: dict[str, Path] = {}
    try:
        for name, entry in manifest.files.items():
            parts[name] = data_dir / f".{name}.part"
            _download(http, f"{base_url}/{entry.object}", entry, parts[name])
        for name, part in parts.items():
            os.replace(part, data_dir / name)
        tmp = data_dir / f".{MANIFEST}.part"
        tmp.write_bytes(raw)
        os.replace(tmp, data_dir / MANIFEST)
    finally:
        for part in parts.values():
            part.unlink(missing_ok=True)
    return "installed"


def client() -> httpx.Client:
    # No redirects: the bucket host is fixed in code and must answer itself (SEC-60).
    return httpx.Client(timeout=httpx.Timeout(30, read=120), follow_redirects=False, trust_env=True)


async def update_all(
    data_dirs: Mapping[str, Path | None],
    *,
    base_url: str,
    public_key: bytes,
    http: httpx.Client,
) -> dict[str, str]:
    """One pass over every server with a data folder; a failure leaves its index as it was."""
    results: dict[str, str] = {}
    for server in SERVERS:
        folder = data_dirs.get(server)
        if folder is None:
            continue
        try:
            results[server] = await asyncio.to_thread(
                install, server, base_url, folder, public_key=public_key, http=http
            )
        except (IndexIntegrityError, httpx.HTTPError, OSError) as exc:
            # Messages never carry response bodies: only names, sizes and status codes.
            log.error("index %s not updated: %s: %s", server, type(exc).__name__, exc)
            results[server] = "error"
        else:
            log.info("index %s %s", server, results[server])
    return results


async def keep_updated(
    data_dirs: Mapping[str, Path | None],
    *,
    base_url: str,
    public_key: bytes,
    interval_s: float = 12 * 3600,
) -> None:
    """Background task of the service: install at startup, then refresh periodically."""
    with client() as http:
        while True:
            await update_all(data_dirs, base_url=base_url, public_key=public_key, http=http)
            await asyncio.sleep(interval_s)


# ---------------------------------------------------------------- CLI


def _keygen(args: argparse.Namespace) -> None:
    key = Ed25519PrivateKey.generate()
    path: Path = args.private_out
    if path.exists():
        raise SystemExit(f"{path} already exists; refusing to overwrite a signing key")
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="ascii") as fh:
        fh.write(encode_private_key(key) + "\n")
    # Only the public half is printed: it goes into config.INDEX_PUBLIC_KEY.
    print(f"INDEX_PUBLIC_KEY = {encode_public_key(key)!r}")  # noqa: T201


def _fetch(args: argparse.Namespace) -> None:
    from atalaya_agent.mcp.config import INDEX_BASE_URL, INDEX_PUBLIC_KEY

    if INDEX_BASE_URL is None or INDEX_PUBLIC_KEY is None:
        raise SystemExit("INDEX_BASE_URL / INDEX_PUBLIC_KEY are not configured")

    try:
        with client() as http:
            result = install(
                args.server,
                INDEX_BASE_URL,
                args.out,
                public_key=base64.b64decode(INDEX_PUBLIC_KEY),
                http=http,
            )
        print(f"{args.server}: {result}")  # noqa: T201
    except IndexIntegrityError as exc:
        if args.allow_missing and "HTTP 404" in str(exc):
            print(f"{args.server}: nothing published yet")  # noqa: T201
            return
        raise SystemExit(f"{args.server}: {exc}") from exc


def _publish(args: argparse.Namespace) -> None:
    text = os.environ.get("ATALAYA_INDEX_SIGNING_KEY")
    if not text:
        raise SystemExit("ATALAYA_INDEX_SIGNING_KEY is not set")
    manifest = publish(args.server, args.src, args.out, load_private_key(text))
    print(json.dumps(manifest, indent=2))  # noqa: T201


def main() -> None:
    parser = argparse.ArgumentParser(prog="python -m atalaya_agent.mcp.indices")
    sub = parser.add_subparsers(required=True)
    keygen = sub.add_parser("keygen", help="Create the Ed25519 signing key (owner, once).")
    keygen.add_argument("--private-out", type=Path, required=True)
    keygen.set_defaults(func=_keygen)
    pub = sub.add_parser("publish", help="Sign a server build into bucket objects (CI).")
    pub.add_argument("--server", choices=sorted(SERVERS), required=True)
    pub.add_argument("--src", type=Path, required=True)
    pub.add_argument("--out", type=Path, required=True)
    pub.set_defaults(func=_publish)
    fetch = sub.add_parser("fetch", help="Verify and download the published index (CI base).")
    fetch.add_argument("--server", choices=sorted(SERVERS), required=True)
    fetch.add_argument("--out", type=Path, required=True)
    fetch.add_argument("--allow-missing", action="store_true")
    fetch.set_defaults(func=_fetch)
    args = parser.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
