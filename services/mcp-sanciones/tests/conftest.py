from pathlib import Path

import pytest

from atalaya_mcp_sanciones.cli import build

FIXTURES = Path(__file__).parent / "fixtures"


@pytest.fixture
def data_dir(tmp_path: Path) -> Path:
    files = {s: FIXTURES / f"{s}.xml" for s in ("eu", "un", "ofac", "uk")}
    build(tmp_path / "datos", files)
    return tmp_path / "datos"
