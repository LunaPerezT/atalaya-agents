"""Signed index delivery for the MCP servers (SEC-33, SEC-60): the container only installs an
index whose manifest is signed with the pinned signer and whose files match their SHA-256."""

from __future__ import annotations

import base64
import gzip
import hashlib
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

from atalaya_agent.mcp import indices
from atalaya_agent.mcp.indices import IndexIntegrityError

BASE = "https://indices.example.r2.dev"
NOW = datetime(2026, 11, 2, 6, 0, tzinfo=UTC)


def _raw_public(signer: Ed25519PrivateKey) -> bytes:
    return signer.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)


@pytest.fixture
def signer() -> Ed25519PrivateKey:
    return Ed25519PrivateKey.generate()


def _build(src: Path, files: dict[str, bytes]) -> Path:
    """Mimics `atalaya-sanciones build`: the files plus their build manifest."""
    src.mkdir(parents=True, exist_ok=True)
    entries = {}
    for name, content in files.items():
        (src / name).write_bytes(content)
        entries[name] = {"sha256": hashlib.sha256(content).hexdigest(), "bytes": len(content)}
    (src / "manifest.json").write_text(json.dumps({"schema": 1, "files": entries}))
    return src


def _publish(
    tmp: Path, signer: Ed25519PrivateKey, *, content: bytes = b"SQLite v1", now: datetime = NOW
) -> Path:
    src = _build(tmp / f"src-{now:%Y%m%d%H%M}", {"sanciones.sqlite": content})
    out = tmp / "bucket"
    indices.publish("sanciones", src, out, signer, now=now)
    return out


def _published(bucket: Path, server: str = "sanciones") -> dict[str, Any]:
    envelope = json.loads((bucket / server / "index.json").read_text())
    return dict(json.loads(base64.b64decode(envelope["manifest"])))


def _transport(bucket: Path, seen: list[str] | None = None) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        if seen is not None:
            seen.append(request.url.path)
        path = bucket / request.url.path.lstrip("/")
        if not path.is_file():
            return httpx.Response(404)
        # A stream, as from the network (content= would arrive already read).
        return httpx.Response(200, stream=httpx.ByteStream(path.read_bytes()))

    return httpx.MockTransport(handler)


def _install(
    bucket: Path, data: Path, signer: Ed25519PrivateKey, *, server: str = "sanciones"
) -> str:
    with httpx.Client(transport=_transport(bucket)) as http:
        return indices.install(
            server, BASE, data, public_key=_raw_public(signer), http=http, now=NOW
        )


def test_signed_index_is_installed_and_then_reported_current(
    tmp_path: Path, signer: Ed25519PrivateKey
) -> None:
    bucket = _publish(tmp_path, signer)
    data = tmp_path / "data"
    assert _install(bucket, data, signer) == "installed"
    assert (data / "sanciones.sqlite").read_bytes() == b"SQLite v1"
    assert json.loads((data / "manifest.json").read_text())["server"] == "sanciones"
    assert _install(bucket, data, signer) == "current"


def test_published_objects_are_gzipped_and_content_addressed(
    tmp_path: Path, signer: Ed25519PrivateKey
) -> None:
    bucket = _publish(tmp_path, signer)
    entry = _published(bucket)["files"]["sanciones.sqlite"]
    assert entry["object"] == f"sanciones/{entry['sha256']}.sanciones.sqlite.gz"
    assert gzip.decompress((bucket / entry["object"]).read_bytes()) == b"SQLite v1"


def test_manifest_signed_with_another_key_is_rejected(
    tmp_path: Path, signer: Ed25519PrivateKey
) -> None:
    bucket = _publish(tmp_path, Ed25519PrivateKey.generate())
    with pytest.raises(IndexIntegrityError, match="signature"):
        _install(bucket, tmp_path / "data", signer)
    assert not (tmp_path / "data" / "sanciones.sqlite").exists()


def test_tampered_manifest_is_rejected(tmp_path: Path, signer: Ed25519PrivateKey) -> None:
    bucket = _publish(tmp_path, signer)
    path = bucket / "sanciones" / "index.json"
    envelope = json.loads(path.read_text())
    raw = base64.b64decode(envelope["manifest"]).replace(b'"bytes": 9', b'"bytes": 10')
    assert b'"bytes": 10' in raw
    path.write_text(json.dumps({**envelope, "manifest": base64.b64encode(raw).decode()}))
    with pytest.raises(IndexIntegrityError, match="signature"):
        _install(bucket, tmp_path / "data", signer)


def test_replaced_object_fails_the_hash_and_installs_nothing(
    tmp_path: Path, signer: Ed25519PrivateKey
) -> None:
    bucket = _publish(tmp_path, signer)
    entry = _published(bucket)["files"]
    (bucket / entry["sanciones.sqlite"]["object"]).write_bytes(gzip.compress(b"SQLite vX"))
    data = tmp_path / "data"
    with pytest.raises(IndexIntegrityError, match="SHA-256"):
        _install(bucket, data, signer)
    assert sorted(p.name for p in data.iterdir()) == []


def test_oversized_object_is_cut_off(tmp_path: Path, signer: Ed25519PrivateKey) -> None:
    bucket = _publish(tmp_path, signer)
    entry = _published(bucket)["files"]
    (bucket / entry["sanciones.sqlite"]["object"]).write_bytes(gzip.compress(b"x" * 5000))
    with pytest.raises(IndexIntegrityError, match="size"):
        _install(bucket, tmp_path / "data", signer)


def test_older_signed_manifest_is_a_rollback(tmp_path: Path, signer: Ed25519PrivateKey) -> None:
    data = tmp_path / "data"
    assert _install(_publish(tmp_path, signer), data, signer) == "installed"
    old = _publish(tmp_path, signer, content=b"SQLite v0", now=NOW - timedelta(days=3))
    with pytest.raises(IndexIntegrityError, match="older"):
        _install(old, data, signer)
    assert (data / "sanciones.sqlite").read_bytes() == b"SQLite v1"


def test_manifest_for_another_server_or_unknown_file_is_rejected(
    tmp_path: Path, signer: Ed25519PrivateKey
) -> None:
    bucket = _publish(tmp_path, signer)
    (bucket / "placsp").mkdir()
    (bucket / "placsp" / "index.json").write_bytes(
        (bucket / "sanciones" / "index.json").read_bytes()
    )
    with pytest.raises(IndexIntegrityError, match="server"):
        _install(bucket, tmp_path / "data", signer, server="placsp")

    src = _build(tmp_path / "evil", {"../escape.sqlite": b"x"})
    with pytest.raises(ValueError, match="file"):
        indices.publish("sanciones", src, tmp_path / "b2", signer, now=NOW)


def test_malformed_envelope_is_rejected(tmp_path: Path, signer: Ed25519PrivateKey) -> None:
    bucket = _publish(tmp_path, signer)
    (bucket / "sanciones" / "index.json").write_text('{"manifest": 1}')
    with pytest.raises(IndexIntegrityError, match="envelope"):
        _install(bucket, tmp_path / "data", signer)


def test_redirects_are_not_followed(tmp_path: Path, signer: Ed25519PrivateKey) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(302, headers={"Location": "https://evil.example/index.json"})

    with indices.client() as real:
        assert real.follow_redirects is False
    with (
        httpx.Client(transport=httpx.MockTransport(handler)) as http,
        pytest.raises(IndexIntegrityError, match="HTTP 302"),
    ):
        indices.install(
            "sanciones", BASE, tmp_path / "data", public_key=_raw_public(signer), http=http, now=NOW
        )


def test_signing_key_round_trips_through_its_text_form(signer: Ed25519PrivateKey) -> None:
    text = indices.encode_private_key(signer)
    assert indices.load_private_key(text).public_key().public_bytes(
        Encoding.Raw, PublicFormat.Raw
    ) == _raw_public(signer)
    assert base64.b64decode(indices.encode_public_key(signer)) == _raw_public(signer)


def test_static_index_location_is_https_and_key_is_32_bytes() -> None:
    from atalaya_agent.mcp.config import INDEX_BASE_URL, INDEX_PUBLIC_KEY, SERVERS

    if INDEX_BASE_URL is not None:
        assert INDEX_BASE_URL.startswith("https://")
        assert not INDEX_BASE_URL.endswith("/")
    if INDEX_PUBLIC_KEY is not None:
        assert len(base64.b64decode(INDEX_PUBLIC_KEY)) == 32
    assert SERVERS["placsp"].index_files == ("abiertas.sqlite", "adjudicaciones.sqlite")
    assert SERVERS["sanciones"].index_files == ("sanciones.sqlite",)


async def test_update_all_isolates_failures_per_server(
    tmp_path: Path, signer: Ed25519PrivateKey
) -> None:
    bucket = _publish(tmp_path, signer)  # only sanciones is published
    dirs = {"placsp": tmp_path / "p", "sanciones": tmp_path / "s"}
    with httpx.Client(transport=_transport(bucket)) as http:
        results = await indices.update_all(
            dirs, base_url=BASE, public_key=_raw_public(signer), http=http
        )
    assert results == {"placsp": "error", "sanciones": "installed"}
    assert (tmp_path / "s" / "sanciones.sqlite").is_file()


async def test_service_starts_updates_only_with_location_key_and_folders(
    tmp_path: Path, signer: Ed25519PrivateKey, monkeypatch: pytest.MonkeyPatch
) -> None:
    from atalaya_agent.api import main
    from atalaya_agent.core.settings import Settings
    from atalaya_agent.mcp import config

    dirs: dict[str, Path | None] = {"placsp": None, "sanciones": tmp_path / "s"}
    cfg = Settings(index_updates=True)  # conftest turns them off for every other test
    monkeypatch.setattr(config, "INDEX_BASE_URL", None)
    assert main._start_index_updates(cfg, dirs) is None

    monkeypatch.setattr(config, "INDEX_BASE_URL", BASE)
    monkeypatch.setattr(config, "INDEX_PUBLIC_KEY", indices.encode_public_key(signer))
    assert main._start_index_updates(cfg.model_copy(update={"index_updates": False}), dirs) is None
    assert main._start_index_updates(cfg, {"placsp": None, "sanciones": None}) is None

    started: list[dict[str, object]] = []

    async def fake_keep_updated(data_dirs: object, **kwargs: object) -> None:
        started.append(kwargs)

    monkeypatch.setattr(main, "keep_updated", fake_keep_updated)
    task = main._start_index_updates(cfg, dirs)
    assert task is not None
    await task
    assert started == [{"base_url": BASE, "public_key": _raw_public(signer)}]


def test_gateway_egress_allows_exactly_the_index_host() -> None:
    """The bucket host is fixed twice, in the agent and in the Worker's allow-list: they agree."""
    import re
    from urllib.parse import urlsplit

    from atalaya_agent.mcp.config import INDEX_BASE_URL

    plan = Path(__file__).parents[3] / "apps" / "gateway" / "src" / "agent" / "plan.ts"
    if not plan.is_file():
        # Python-only export of the monorepo (scripts/exportar-repo-python.ps1): the contract
        # is checked where both sides live.
        pytest.skip("gateway sources not in this repository (contract checked in the monorepo)")
    m = re.search(r"INDEX_HOSTS: readonly string\[\] = \[([^\]]*)\]", plan.read_text("utf-8"))
    assert m is not None
    hosts = re.findall(r'"([^"]+)"', m.group(1))
    expected = [urlsplit(INDEX_BASE_URL).hostname] if INDEX_BASE_URL else []
    assert hosts == expected


def test_keygen_writes_the_private_key_once_and_prints_only_the_public_half(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import sys

    target = tmp_path / "clave" / "indices-signing.signer"
    monkeypatch.setattr(sys, "argv", ["indices", "keygen", "--private-out", str(target)])
    indices.main()
    printed = capsys.readouterr().out
    private = target.read_text().strip()
    public = indices.encode_public_key(indices.load_private_key(private))
    assert printed.strip() == f"INDEX_PUBLIC_KEY = {public!r}"
    assert private not in printed
    with pytest.raises(SystemExit, match="refusing"):
        indices.main()
