import sqlite3
from pathlib import Path
from typing import Any

import pytest

from atalaya_mcp_sanciones.service import ParamError, score, screen, validate
from atalaya_mcp_sanciones.store import INDEX_FILE, connect_ro


@pytest.fixture
def conn(data_dir: Path) -> sqlite3.Connection:
    return connect_ro(data_dir / INDEX_FILE)


def _screen(conn: sqlite3.Connection, **args: Any) -> dict[str, Any]:
    return screen(conn, validate(args))


def test_exact_match_after_legal_forms(conn: sqlite3.Connection) -> None:
    out = _screen(conn, name="Quejigo Trading, S.L.")
    lists = {m["lista"] for m in out["coincidencias"]}
    assert lists == {
        "Lista consolidada de sanciones financieras de la UE",
        "Lista de sanciones del Reino Unido",
    }
    assert all(m["nivel"] == "alta" for m in out["coincidencias"])
    assert out["entidades_cribadas"] == 4
    assert len(out["listas"]) == 4 and "verificación humana" in out["aviso"]


def test_containment_is_medium(conn: sqlite3.Connection) -> None:
    (match,) = _screen(conn, name="Encina")["coincidencias"]
    assert match["nivel"] == "media"
    assert match["nombre_listado"] == "ENCINA PETROLEUM HOLDINGS, LTD."


def test_identifier_match(conn: sqlite3.Connection) -> None:
    out = _screen(conn, name="Nombre Distinto", identifier="B-99000044")
    assert out["coincidencias"][0]["coincide_por"] == "identificador"


def test_no_match_reports_scope(conn: sqlite3.Connection) -> None:
    out = _screen(conn, name="Brezo Analítica")
    assert out["coincidencias"] == [] and out["entidades_cribadas"] == 4


def test_individuals_are_never_matched(conn: sqlite3.Connection) -> None:
    assert _screen(conn, name="Persona Ficticia Sancionada")["coincidencias"] == []


def test_score() -> None:
    assert score(["QUEJIGO", "TRADING"], ["QUEJIGO", "TRADING"]) == 1.0
    assert score(["QUEJIGA", "TRADING"], ["QUEJIGO", "TRADING"]) >= 0.92
    assert score(["BREZO"], ["QUEJIGO", "TRADING"]) < 0.8


@pytest.mark.parametrize(
    "args",
    [
        {},
        {"name": "a"},
        {"name": "LLC"},
        {"name": "x' OR 1=1 --"},
        {"name": "<img src=x onerror=alert(1)>"},
        {"name": "Quejigo", "max_results": 100},
        {"name": "Quejigo", "max_results": "5"},
        {"name": "Quejigo", "identifier": "123; DROP TABLE entities"},
        {"name": "Quejigo", "include_individuals": True},
        {"name": "q" * 121},
        {"name": ["Quejigo"]},
    ],
)
def test_malicious_params_are_rejected(args: dict[str, Any]) -> None:
    with pytest.raises(ParamError) as info:
        validate(args)
    for needle in ("OR 1=1", "onerror", "DROP TABLE", "qqqq"):
        assert needle not in str(info.value)


def test_similar_but_different_words_do_not_count() -> None:
    assert score(["MAHAN", "AIR"], ["AVAN", "AIR"]) < 0.8
    assert score(["GLOBAL", "TRADING"], ["REDWING", "GLOBAL"]) < 0.8
