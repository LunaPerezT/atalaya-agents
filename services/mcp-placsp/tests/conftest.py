from pathlib import Path

import pytest

FIXTURES = Path(__file__).parent / "fixtures"


@pytest.fixture
def feed_path() -> Path:
    return FIXTURES / "feed_ficticio.atom"
