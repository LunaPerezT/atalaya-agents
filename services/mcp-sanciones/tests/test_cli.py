from __future__ import annotations

from pathlib import Path

import httpx
import pytest

from atalaya_mcp_sanciones.cli import download
from atalaya_mcp_sanciones.sources import SOURCES

BLOB = "https://unsolprodfiles.blob.core.windows.net/publiclegacyxmlfiles/EN/list.xml?sig=x"


def _client(location: str) -> httpx.Client:
    def handler(request: httpx.Request) -> httpx.Response:
        if str(request.url) == SOURCES["un"].url:
            return httpx.Response(302, headers={"location": location})
        if str(request.url) == location:
            return httpx.Response(200, content=b"<CONSOLIDATED_LIST/>")
        return httpx.Response(404)

    return httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=False)


def test_un_follows_one_redirect_to_its_blob_host(tmp_path: Path) -> None:
    dest = tmp_path / "un.xml"
    with _client(BLOB) as http:
        download(http, "un", dest)
    assert dest.read_bytes() == b"<CONSOLIDATED_LIST/>"


@pytest.mark.parametrize(
    "location",
    [
        "https://evil.example/list.xml",
        "http://unsolprodfiles.blob.core.windows.net/list.xml",
        "https://unsolprodfiles.blob.core.windows.net.evil.example/list.xml",
    ],
)
def test_other_redirects_are_refused(tmp_path: Path, location: str) -> None:
    with _client(location) as http, pytest.raises(ValueError, match="Unexpected redirect"):
        download(http, "un", tmp_path / "un.xml")


def test_sources_without_redirect_hosts_still_refuse_redirects(tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(302, headers={"location": BLOB})

    with (
        httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=False) as http,
        pytest.raises(httpx.HTTPStatusError),
    ):
        download(http, "uk", tmp_path / "uk.xml")
