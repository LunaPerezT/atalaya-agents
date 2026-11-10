import pytest

from atalaya_agent import __version__
from atalaya_agent.hello import hello


def test_hello_default() -> None:
    assert hello() == "Hola, Atalaya"


def test_hello_strips_name() -> None:
    assert hello("  Mundo ") == "Hola, Mundo"


def test_hello_rejects_empty() -> None:
    with pytest.raises(ValueError, match="empty"):
        hello("   ")


def test_version_is_defined() -> None:
    assert __version__
