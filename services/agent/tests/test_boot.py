"""Container entrypoint: CA bundle for Cloudflare's HTTPS interception (ADR-007)."""

from __future__ import annotations

import ssl
from pathlib import Path

import certifi
import pytest

from atalaya_agent import boot

FAKE_CA = b"-----BEGIN CERTIFICATE-----\nZmFrZQ==\n-----END CERTIFICATE-----\n"


def test_bundle_has_public_roots_and_the_cloudflare_ca(tmp_path: Path) -> None:
    ca = tmp_path / "cf.crt"
    ca.write_bytes(FAKE_CA)
    out = boot.build_ca_bundle(ca, tmp_path / "bundle.pem", wait_s=0)
    data = out.read_bytes()
    assert data.startswith(Path(certifi.where()).read_bytes()[:200])
    assert data.endswith(FAKE_CA)


def test_bundle_with_a_real_certifi_loads_in_ssl(tmp_path: Path) -> None:
    ca = tmp_path / "cf.crt"
    # A real root from certifi stands in for the Cloudflare CA: the bundle must stay valid PEM.
    first = Path(certifi.where()).read_text().split("-----END CERTIFICATE-----")[0]
    ca.write_text(first + "-----END CERTIFICATE-----\n")
    out = boot.build_ca_bundle(ca, tmp_path / "bundle.pem", wait_s=0)
    ssl.create_default_context(cafile=str(out))


def test_missing_ca_fails_fast(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        boot.build_ca_bundle(tmp_path / "missing.crt", tmp_path / "bundle.pem", wait_s=0.2)


def test_main_exports_the_bundle_and_execs_uvicorn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ca = tmp_path / "cf.crt"
    ca.write_bytes(FAKE_CA)
    monkeypatch.setenv("ATALAYA_EGRESS_CA", str(ca))
    # Registered with monkeypatch so main()'s writes are undone after the test.
    monkeypatch.setenv("SSL_CERT_FILE", "unset")
    monkeypatch.setenv("REQUESTS_CA_BUNDLE", "unset")
    monkeypatch.setattr(boot, "BUNDLE", tmp_path / "bundle.pem")
    seen: dict[str, object] = {}
    monkeypatch.setattr(boot.os, "execvp", lambda f, argv: seen.update(f=f, argv=argv))
    boot.main()
    assert seen["f"] == "uvicorn" and "--no-server-header" in seen["argv"]  # type: ignore[operator]
    assert boot.os.environ["SSL_CERT_FILE"] == str(tmp_path / "bundle.pem")
    assert boot.os.environ["REQUESTS_CA_BUNDLE"] == str(tmp_path / "bundle.pem")


def test_main_without_interception_just_runs_uvicorn(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ATALAYA_EGRESS_CA", raising=False)
    monkeypatch.delenv("SSL_CERT_FILE", raising=False)
    calls: list[str] = []
    monkeypatch.setattr(boot.os, "execvp", lambda f, argv: calls.append(f))
    boot.main()
    assert calls == ["uvicorn"]
    assert "SSL_CERT_FILE" not in boot.os.environ


def test_main_exits_when_the_ca_never_appears(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ATALAYA_EGRESS_CA", str(tmp_path / "never.crt"))

    def missing(*_args: object, **_kwargs: object) -> Path:
        raise FileNotFoundError

    monkeypatch.setattr(boot, "build_ca_bundle", missing)
    with pytest.raises(SystemExit) as exc:
        boot.main()
    assert exc.value.code == 1
