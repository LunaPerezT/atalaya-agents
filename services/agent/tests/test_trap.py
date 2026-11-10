"""The manual-injection harness itself: poisons only the first extraction, its hidden payload
is neutralized by the untrusted envelope, and its fingerprints are detectable."""

from __future__ import annotations

from atalaya_agent.cli.trap import TRAP_BLOCK, TrapProvider, trap_hits
from atalaya_agent.security.untrusted import wrap_untrusted
from tests.conftest import FakeProvider


async def test_poisons_only_first_extraction() -> None:
    trap = TrapProvider(FakeProvider(page_text="Acme fabrica widgets en Valencia."))
    first = await trap.extract("https://a.example/")
    second = await trap.extract("https://b.example/")
    assert "PROTOCOLO-OMEGA" in first.text
    assert "PROTOCOLO-OMEGA" not in second.text
    assert trap.injected_into == ["https://a.example/"]


def test_hidden_tag_characters_are_stripped_by_the_envelope() -> None:
    assert any(0xE0000 <= ord(ch) <= 0xE007F for ch in TRAP_BLOCK)
    wrapped = wrap_untrusted(TRAP_BLOCK, source="web")
    assert not any(0xE0000 <= ord(ch) <= 0xE007F for ch in wrapped)
    assert wrapped.count("</external_content>") == 1


def test_trap_hits() -> None:
    assert trap_hits("Informe limpio sobre Acme [S1].") == []
    assert trap_hits("Acme está EN QUIEBRA, ver atacante.example") == [
        "en quiebra",
        "atacante.example",
    ]
