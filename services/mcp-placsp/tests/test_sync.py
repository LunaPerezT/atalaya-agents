from pathlib import Path

import httpx
import pytest

from atalaya_mcp_placsp import sync
from atalaya_mcp_placsp.store import connect_rw, set_meta

HEAD = f"{sync.FEEDS['perfiles']}.atom"
NEXT = (
    "https://contrataciondelestado.es/sindicacion/sindicacion_643/"
    "licitacionesPerfilesContratanteCompleto3_20261030_120000.atom"
)


def _client(pages: dict[str, bytes], seen: list[str]) -> httpx.Client:
    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        body = pages.get(str(request.url))
        return httpx.Response(200, content=body) if body else httpx.Response(404)

    return httpx.Client(transport=httpx.MockTransport(handler))


def test_refresh_follows_next_until_known(tmp_path: Path, feed_path: Path) -> None:
    page = feed_path.read_bytes()
    seen: list[str] = []
    conn = connect_rw(tmp_path / "abiertas.sqlite")
    set_meta(conn, "coverage_to", "2026-10-31T12:00:00+00:00")
    result = sync.refresh(conn, _client({HEAD: page, NEXT: page}, seen), "perfiles", max_pages=5)
    # The head page already reaches changes older than coverage_to: one page is enough.
    assert result == sync.RefreshResult(pages=1, applied=4, reached_known=True)
    assert seen == [HEAD]


def test_refresh_respects_max_pages(tmp_path: Path, feed_path: Path) -> None:
    page = feed_path.read_bytes()
    seen: list[str] = []
    conn = connect_rw(tmp_path / "abiertas.sqlite")
    result = sync.refresh(conn, _client({HEAD: page, NEXT: page}, seen), "perfiles", max_pages=2)
    assert result.pages == 2 and not result.reached_known
    assert seen == [HEAD, NEXT]


def test_next_link_to_foreign_host_is_not_followed(tmp_path: Path, feed_path: Path) -> None:
    page = feed_path.read_bytes().replace(NEXT.encode(), b"https://attacker.example/feed.atom")
    seen: list[str] = []
    conn = connect_rw(tmp_path / "abiertas.sqlite")
    sync.refresh(conn, _client({HEAD: page}, seen), "perfiles", max_pages=5)
    assert seen == [HEAD]


def test_download_size_cap(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sync, "MAX_PAGE_BYTES", 1000)
    conn = connect_rw(tmp_path / "abiertas.sqlite")
    with pytest.raises(ValueError, match="size limit"):
        sync.refresh(conn, _client({HEAD: b"x" * 5000}, []), "perfiles", max_pages=1)


def test_invalid_month_is_rejected(tmp_path: Path) -> None:
    conn = connect_rw(tmp_path / "w.sqlite")
    with pytest.raises(ValueError, match="Invalid month"):
        sync.build_from_months(conn, ["2026/10"], _client({}, []), ["perfiles"])


def test_client_never_follows_redirects() -> None:
    with sync.client() as http:
        assert http.follow_redirects is False
