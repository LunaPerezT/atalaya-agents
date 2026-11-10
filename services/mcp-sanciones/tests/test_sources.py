from pathlib import Path

from atalaya_mcp_sanciones.sources import PARSERS, Listing

FIXTURES = Path(__file__).parent / "fixtures"


def _parse(source: str) -> list[Listing]:
    with (FIXTURES / f"{source}.xml").open("rb") as fh:
        return list(PARSERS[source](fh))


def test_only_entities_are_kept() -> None:
    names = {s: [x.name for x in _parse(s)] for s in PARSERS}
    assert names == {
        "eu": ["Quejigo Trading Limited Liability Company"],
        "un": ["ALCORNOQUE SHIPPING COMPANY"],
        "ofac": ["ENCINA PETROLEUM HOLDINGS, LTD."],
        "uk": ["QUEJIGO TRADING LLC"],
    }
    blob = repr([_parse(s) for s in PARSERS])
    for personal in ("Persona", "PERSONA", "FICTICIA", "INVENTADA", "ROBLE", "SHIP ALCORNOQUE"):
        assert personal not in blob


def test_fields() -> None:
    (eu,) = _parse("eu")
    assert eu.ref == "EU.9001.01" and eu.programmes == ("RUS",)
    assert eu.listed_on == "2022-03-15" and eu.countries == ("RUSSIAN FEDERATION",)
    assert eu.identifiers == ("1027700000001",)
    assert eu.url.startswith("https://eur-lex.europa.eu/")
    (ofac,) = _parse("ofac")
    assert ofac.url.endswith("Details.aspx?id=900001")
    assert ofac.aliases == ("ENCINA OIL",) and ofac.programmes == ("IRAN", "SDGT")
    (uk,) = _parse("uk")
    assert uk.listed_on == "2023-06-29" and uk.aliases == ("Kvehigo Treiding",)
    (un,) = _parse("un")
    assert un.aliases == ("Alcornoque Maritime",) and un.programmes == ("DPRK",)
