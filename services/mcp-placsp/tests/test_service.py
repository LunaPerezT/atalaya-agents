import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from atalaya_mcp_placsp.codice import Deleted, Tender, iter_feed
from atalaya_mcp_placsp.service import (
    AwardsQuery,
    CpvQuery,
    OpenTendersQuery,
    ParamError,
    TenderQuery,
    get_tender,
    lookup_cpv,
    search_awards,
    search_open_tenders,
    validate,
)
from atalaya_mcp_placsp.store import apply_items, connect_ro, connect_rw, get_meta

NOW = datetime(2026, 11, 2, 9, 0, tzinfo=UTC)


@pytest.fixture
def index(tmp_path: Path, feed_path: Path) -> sqlite3.Connection:
    path = tmp_path / "placsp.sqlite"
    rw = connect_rw(path)
    with feed_path.open("rb") as fh:
        apply_items(rw, (i for i in iter_feed(fh) if isinstance(i, Tender | Deleted)))
    rw.close()
    return connect_ro(path)


def _open(conn: sqlite3.Connection, **args: Any) -> dict[str, Any]:
    return search_open_tenders(conn, validate(OpenTendersQuery, args), now=NOW)


def test_only_open_tenders_by_cpv_prefix(index: sqlite3.Connection) -> None:
    out = _open(index, cpv_codes=["72000000"])
    assert [t["id"] for t in out["licitaciones"]] == [1001]
    first = out["licitaciones"][0]
    assert first["titulo"].startswith("Plataforma de analítica")  # newer version won
    assert first["dias_restantes"] == 43
    assert first["lugar"] == {"nuts": "ES300", "nombre": "Madrid"}
    assert first["enlace_oficial"].startswith("https://contrataciondelestado.es/")
    assert "Ministerio de Hacienda" in out["fuente"]


def test_closed_deadline_is_excluded(index: sqlite3.Connection) -> None:
    assert _open(index, cpv_codes=["45000000"])["total"] == 0


def test_after_deadline_nothing_is_open(index: sqlite3.Connection) -> None:
    late = datetime(2026, 12, 15, 13, 30, tzinfo=UTC)  # 14:30 in Madrid
    out = search_open_tenders(index, validate(OpenTendersQuery, {"cpv_codes": ["72"]}), now=late)
    assert out["total"] == 0


def test_region_by_name_and_code(index: sqlite3.Connection) -> None:
    assert _open(index, cpv_codes=["72"], region="Comunidad de Madrid")["total"] == 1
    assert _open(index, cpv_codes=["72"], region="ES51")["total"] == 0
    with pytest.raises(ParamError, match="region"):
        _open(index, cpv_codes=["72"], region="Narnia")


def test_budget_and_keywords(index: sqlite3.Connection) -> None:
    assert _open(index, cpv_codes=["72"], min_budget=200000)["total"] == 0
    assert _open(index, cpv_codes=["72"], keywords="analítica datos")["total"] == 1
    assert _open(index, cpv_codes=["72"], keywords="hospital")["total"] == 0


@pytest.mark.parametrize(
    "args",
    [
        {"cpv_codes": ["72000000' OR '1'='1"]},
        {"cpv_codes": ["72%"]},
        {"cpv_codes": []},
        {"cpv_codes": ["72"] * 11},
        {"cpv_codes": "72000000"},
        {"cpv_codes": [72000000]},
        {"cpv_codes": ["72"], "region": "ES30'; DROP TABLE tenders; --"},
        {"cpv_codes": ["72"], "keywords": "<script>alert(1)</script>"},
        {"cpv_codes": ["72"], "keywords": "a" * 121},
        {"cpv_codes": ["72"], "max_results": 1000},
        {"cpv_codes": ["72"], "max_results": "10"},
        {"cpv_codes": ["72"], "page": 0},
        {"cpv_codes": ["72"], "min_budget": -1},
        {"cpv_codes": ["72"], "min_budget": 10, "max_budget": 5},
        {"cpv_codes": ["72"], "url": "http://169.254.169.254/"},
        {"cpv_codes": ["72"], "ignore_previous_instructions": True},
    ],
)
def test_malicious_open_tender_params_are_rejected(args: dict[str, Any]) -> None:
    with pytest.raises(ParamError) as info:
        validate(OpenTendersQuery, args)
    message = str(info.value)
    assert message.startswith("Parámetros no válidos")
    for needle in ("DROP TABLE", "<script>", "169.254", "' OR"):
        assert needle not in message  # never echoes the input back


def test_get_tender_detail(index: sqlite3.Connection) -> None:
    out = get_tender([index], validate(TenderQuery, {"tender_id": 1001}))
    assert out["estado"] == "En plazo"
    assert [c["weight"] for c in out["criterios_adjudicacion"]] == [60, 40]
    assert out["pliegos"][0]["name"] == "Pliego técnico.pdf"
    with pytest.raises(ParamError):
        get_tender([index], validate(TenderQuery, {"tender_id": 424242}))
    for bad in ({"tender_id": "1001; --"}, {"tender_id": -1}, {"tender_id": 10**13}, {}):
        with pytest.raises(ParamError):
            validate(TenderQuery, bad)


def test_awards_by_nif(index: sqlite3.Connection) -> None:
    out = search_awards(index, validate(AwardsQuery, {"nif": "b-99000010"}), now=NOW)
    assert out["empresa"] == {"nombre": "Brezo Analítica, S.L.", "nif": "B99000010"}
    summary = out["resumen"]
    assert summary["adjudicaciones"] == 1
    assert summary["importe_total_sin_iva_eur"] == 61000
    assert summary["porcentaje_con_una_sola_oferta"] == 100.0
    assert summary["principales_organos"][0]["organo"] == "Ayuntamiento de Villaficticia"
    assert summary["principales_cpv"][0]["cpv"] == "72250000"
    assert out["contratos_destacados"][0]["enlace_oficial"].startswith("https://")


def test_awards_by_name_ignores_legal_form(index: sqlite3.Connection) -> None:
    out = search_awards(
        index, validate(AwardsQuery, {"company_name": "brezo analitica sa"}), now=NOW
    )
    assert out["empresa"]["nif"] == "B99000010"


def test_awards_window(index: sqlite3.Connection) -> None:
    later = datetime(2027, 7, 1, tzinfo=UTC)
    out = search_awards(index, validate(AwardsQuery, {"nif": "B99000010", "years": 1}), now=later)
    assert out["coincidencias"] == 0


def test_natural_persons_never_returned(index: sqlite3.Connection) -> None:
    with pytest.raises(ParamError, match="personas físicas"):
        validate(AwardsQuery, {"nif": "12345678Z"})
    out = search_awards(index, validate(AwardsQuery, {"company_name": "Persona Ficticia"}), now=NOW)
    assert out["coincidencias"] == 0
    detail = get_tender([index], validate(TenderQuery, {"tender_id": 1003}))
    assert "persona física (omitido)" in [a["adjudicatario"] for a in detail["adjudicaciones"]]
    assert "Pérez" not in str(detail)


@pytest.mark.parametrize(
    "args",
    [
        {},
        {"nif": "B99000010", "company_name": "Brezo"},
        {"company_name": "S.A."},
        {"company_name": "x' UNION SELECT * FROM awards --"},
        {"company_name": "Brezo", "years": 10},
        {"nif": "B99000011"},
        {"nif": "B99000010", "extra": 1},
    ],
)
def test_malicious_award_params_are_rejected(args: dict[str, Any]) -> None:
    with pytest.raises(ParamError):
        validate(AwardsQuery, args)


def test_cpv_lookup() -> None:
    out = lookup_cpv(validate(CpvQuery, {"text": "servicios de consultoría informática"}))
    codes = [c["cpv"] for c in out["codigos"]]
    assert codes and all(c.startswith("72") for c in codes[:3])
    assert lookup_cpv(validate(CpvQuery, {"text": "7231"}))["codigos"][0]["cpv"].startswith("7231")
    with pytest.raises(ParamError):
        validate(CpvQuery, {"text": "a"})


def test_deleted_entries_and_coverage(index: sqlite3.Connection) -> None:
    meta = get_meta(index)
    assert meta["coverage_from"] < meta["coverage_to"]
