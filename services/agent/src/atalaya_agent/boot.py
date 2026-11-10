"""Container entrypoint (ADR-007): trust Cloudflare's egress CA, then exec uvicorn.

With `interceptHttps`, Cloudflare re-signs every outbound HTTPS connection with an ephemeral CA
that only exists at runtime (`/etc/cloudflare/certs/...`). The image is read-only and runs as a
non-root user, so the system store cannot be updated: a combined bundle (certifi + that CA) is
written to /tmp and exported as SSL_CERT_FILE / REQUESTS_CA_BUNDLE, which httpx, httpx2 (Anthropic
and OpenAI SDKs) and requests honour.
"""

from __future__ import annotations

import os
import sys
import time
from pathlib import Path

import certifi

BUNDLE = Path("/tmp/atalaya-ca-bundle.pem")  # noqa: S108 - tmpfs in the container, fixed name
UVICORN = [
    "uvicorn",
    "--factory",
    "atalaya_agent.api.main:create_app",
    "--host",
    "0.0.0.0",  # noqa: S104 - only reachable through the Durable Object
    "--port",
    "8080",
    "--no-server-header",
    # An open SSE stream would hold the shutdown until the host kills the process, and the run
    # would stay marked as running with nothing to report that it stopped.
    "--timeout-graceful-shutdown",
    "5",
]


def build_ca_bundle(ca: Path, out: Path, *, wait_s: float = 10.0) -> Path:
    """Waits for the runtime CA (created at startup) and writes certifi + CA to `out`."""
    deadline = time.monotonic() + wait_s
    while not ca.is_file():
        if time.monotonic() >= deadline:
            raise FileNotFoundError("egress CA not found")
        time.sleep(0.1)
    data = Path(certifi.where()).read_bytes().rstrip(b"\n") + b"\n" + ca.read_bytes()
    out.write_bytes(data)
    out.chmod(0o444)
    return out


def main() -> None:
    ca = os.environ.get("ATALAYA_EGRESS_CA")
    if ca:
        try:
            bundle = build_ca_bundle(Path(ca), BUNDLE)
        except (FileNotFoundError, OSError) as exc:
            # Fail fast: without the CA every HTTPS call would fail later in a confusing way.
            sys.stderr.write(f"boot: {type(exc).__name__}: egress CA unavailable\n")
            sys.exit(1)
        os.environ["SSL_CERT_FILE"] = str(bundle)
        os.environ["REQUESTS_CA_BUNDLE"] = str(bundle)
    os.execvp(UVICORN[0], UVICORN)  # noqa: S606 - fixed argv, no shell


if __name__ == "__main__":
    main()
