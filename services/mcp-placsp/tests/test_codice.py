from pathlib import Path

from atalaya_mcp_placsp.codice import Deleted, Tender, iter_feed


def _items(path: Path) -> list[Tender | Deleted | str]:
    with path.open("rb") as fh:
        return list(iter_feed(fh))


def test_parses_entries_tombstones_and_next(feed_path: Path) -> None:
    items = _items(feed_path)
    assert items[0] == (
        "https://contrataciondelestado.es/sindicacion/sindicacion_643/"
        "licitacionesPerfilesContratanteCompleto3_20261030_120000.atom"
    )
    assert isinstance(items[1], Deleted) and items[1].entry_id == 1009
    tenders = [i for i in items if isinstance(i, Tender)]
    assert [t.entry_id for t in tenders] == [1001, 1002, 1003, 1001]


def test_open_tender_fields(feed_path: Path) -> None:
    t = next(i for i in _items(feed_path) if isinstance(i, Tender))
    assert t.status == "PUB"
    assert t.cpvs == ("72000000", "72316000", "72212000")
    assert t.nuts == "ES300"
    assert t.budget == 150000
    assert t.deadline == "2026-12-15T14:00:00"
    assert t.criteria[0] == ("Precio", 60)
    assert t.lots == 1
    assert [name for name, _ in t.documents] == ["Pliego técnico.pdf", "Pliego administrativo.pdf"]
    assert t.url.startswith("https://contrataciondelestado.es/wps/poc")


def test_natural_person_winner_is_anonymized(feed_path: Path) -> None:
    t = next(i for i in _items(feed_path) if isinstance(i, Tender) and i.entry_id == 1003)
    company, person = t.awards
    assert company.winner_nif == "B99000010" and company.winner_kind == "company"
    assert company.amount == 61000 and company.received == 1 and company.sme is True
    assert person.winner_kind == "person"
    assert person.winner_nif is None and person.winner_name is None


def test_rejects_dtd(tmp_path: Path) -> None:
    import pytest
    from defusedxml import DTDForbidden

    bomb = tmp_path / "bomb.atom"
    bomb.write_text(
        '<?xml version="1.0"?><!DOCTYPE f [<!ENTITY a "aaaa">]>'
        '<feed xmlns="http://www.w3.org/2005/Atom">&a;</feed>'
    )
    with pytest.raises(DTDForbidden):
        _items(bomb)


def test_foreign_links_are_dropped(tmp_path: Path, feed_path: Path) -> None:
    hostile = tmp_path / "hostile.atom"
    hostile.write_text(
        feed_path.read_text("utf-8")
        .replace("https://contrataciondelestado.es/wps/poc", "https://evil.example/wps/poc")
        .replace("_20261030_120000.atom", "x")
        .replace(
            'href="https://contrataciondelestado.es/sindicacion/sindicacion_643/'
            'licitacionesPerfilesContratanteCompleto3x"',
            'href="http://169.254.169.254/latest"',
        ),
        "utf-8",
    )
    items = _items(hostile)
    assert not any(isinstance(i, str) for i in items)
    assert not any(isinstance(i, Tender) for i in items)


def test_winner_without_nif_and_without_legal_form_is_dropped(
    tmp_path: Path, feed_path: Path
) -> None:
    text = feed_path.read_text("utf-8").replace(
        '<cac:PartyIdentification><cbc:ID schemeName="NIF">B99000010</cbc:ID>'
        "</cac:PartyIdentification>\n"
        "                    <cac:PartyName><cbc:Name>Brezo Analítica, S.L.</cbc:Name>",
        "<cac:PartyName><cbc:Name>Nombre Apellido Apellido</cbc:Name>",
    )
    path = tmp_path / "f.atom"
    path.write_text(text, "utf-8")
    t = next(i for i in _items(path) if isinstance(i, Tender) and i.entry_id == 1003)
    assert t.awards[0].winner_name is None and t.awards[0].winner_kind == "unknown"
