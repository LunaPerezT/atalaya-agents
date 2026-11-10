import pytest

from atalaya_mcp_placsp.normalize import (
    classify_nif,
    looks_like_person_id,
    normalize_name,
    normalize_text,
)


@pytest.mark.parametrize(
    "nif",
    [
        "A58818501",  # well-known public example CIF format (control digit)
        "B86230026",
        "Q3200109A",  # public body, control letter
        "P4004700C",
        "es-b86230026",
    ],
)
def test_company_nifs(nif: str) -> None:
    assert classify_nif(nif) == "company"


@pytest.mark.parametrize("nif", ["12345678Z", "X1234567L", "Y0000000Z"])
def test_person_nifs(nif: str) -> None:
    assert classify_nif(nif) == "person"
    assert looks_like_person_id(nif)


@pytest.mark.parametrize("nif", ["B86230027", "12345678A", "ZZZ", "", "A5881850", "' OR 1=1"])
def test_invalid_nifs_are_other(nif: str) -> None:
    assert classify_nif(nif) == "other"


def test_wrong_letter_dni_still_looks_personal() -> None:
    assert looks_like_person_id("12345678A")


def test_normalize_name_drops_legal_forms_and_accents() -> None:
    assert normalize_name("Construcciones Ñandú, S.A.U.") == "CONSTRUCCIONES NANDU"
    assert normalize_name("Brezo Analítica Sociedad Limitada") == "BREZO ANALITICA"
    assert normalize_text("  a—b  ") == "A B"


def test_entity_markers() -> None:
    from atalaya_mcp_placsp.normalize import has_entity_marker

    assert has_entity_marker("UTE Brezo - Quejigo")
    assert has_entity_marker("Algo Ficticio LLC")
    assert has_entity_marker("Tekia Ficticia, S.A.")
    assert not has_entity_marker("Persona Ficticia Pérez")
