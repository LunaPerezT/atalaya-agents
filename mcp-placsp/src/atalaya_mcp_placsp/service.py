"""Query layer of the PLACSP MCP server: strict parameter models and minimal responses.

Parameters are validated here with `extra="forbid"` (SEC-51) whatever the transport does; all
SQL is parameterized and LIKE patterns are built only from validated digits or normalized
[A-Z0-9] tokens. Responses are small, paginated dicts (SEC-53).
"""

from __future__ import annotations

import json
import re
import sqlite3
from collections.abc import Sequence
from datetime import UTC, date, datetime, timedelta
from typing import Annotated, Any, Self

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    field_validator,
    model_validator,
)

from atalaya_mcp_placsp.catalogs import (
    cpv_label,
    cpv_prefix,
    nuts_catalog,
    resolve_region,
    search_cpv,
)
from atalaya_mcp_placsp.normalize import classify_nif, clean_nif, name_tokens, normalize_text
from atalaya_mcp_placsp.store import get_meta

SOURCE_NOTE = (
    "Origen de los datos: Ministerio de Hacienda, Plataforma de Contratación del Sector Público "
    "(datos abiertos, Ley 37/2007)."
)
STATUS_LABELS = {
    "PRE": "Anuncio previo",
    "PUB": "En plazo",
    "EV": "Pendiente de adjudicación",
    "ADJ": "Adjudicada",
    "RES": "Resuelta",
    "ANUL": "Anulada",
}
CONTRACT_TYPES = {
    "1": "Suministros",
    "2": "Servicios",
    "3": "Obras",
    "21": "Gestión de servicios públicos",
    "22": "Concesión de servicios",
    "31": "Concesión de obras públicas",
    "32": "Concesión de obras",
    "40": "Colaboración público-privada",
    "7": "Administrativo especial",
    "8": "Privado",
    "50": "Patrimonial",
}
PAGE_SIZE_MAX = 20
MAX_PAGES = 10
# Deadlines are Spanish local time (UTC+1/+2). Comparing with UTC+2 never shows a tender whose
# deadline has already passed, at the cost of hiding those closing within the next hour.
_LOCAL_MARGIN = timedelta(hours=2)

_SAFE_TEXT = re.compile(r"^[\w\s.,&'\u2019()/\-]+$")
_SEARCH_TEXT = re.compile(r"^[\w\s,\-]+$")
CpvCode = Annotated[str, StringConstraints(pattern=r"^\d{2,8}$")]
SafeText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=2, max_length=120)]


class ParamError(ValueError):
    """Invalid parameters; the message is safe to show to the model (never echoes input)."""


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True, str_strip_whitespace=True)


def _check_text(value: str | None) -> str | None:
    if value is not None and not _SAFE_TEXT.match(value):
        raise ValueError("solo letras, números, espacios y . , & ' ( ) / -")
    return value


class OpenTendersQuery(_Strict):
    cpv_codes: Annotated[list[CpvCode], Field(min_length=1, max_length=10)]
    region: SafeText | None = None
    min_budget: Annotated[float, Field(ge=0, le=1e10)] | None = None
    max_budget: Annotated[float, Field(ge=0, le=1e10)] | None = None
    keywords: SafeText | None = None
    max_results: Annotated[int, Field(ge=1, le=PAGE_SIZE_MAX)] = 10
    page: Annotated[int, Field(ge=1, le=MAX_PAGES)] = 1

    _text = field_validator("region", "keywords")(_check_text)

    @model_validator(mode="after")
    def _budget_range(self) -> Self:
        low, high = self.min_budget, self.max_budget
        if low is not None and high is not None and low > high:
            raise ValueError("min_budget no puede superar max_budget")
        return self


class TenderQuery(_Strict):
    tender_id: Annotated[int, Field(ge=1, le=999_999_999_999)]


class AwardsQuery(_Strict):
    company_name: SafeText | None = None
    nif: Annotated[str, StringConstraints(min_length=8, max_length=14)] | None = None
    years: Annotated[int, Field(ge=1, le=3)] = 3
    max_results: Annotated[int, Field(ge=1, le=15)] = 10

    _text = field_validator("company_name")(_check_text)

    @model_validator(mode="after")
    def _one_key(self) -> Self:
        if (self.company_name is None) == (self.nif is None):
            raise ValueError("indica company_name o nif, no ambos")
        if self.nif is not None and classify_nif(self.nif) != "company":
            raise ValueError(
                "solo se admiten NIF válidos de personas jurídicas; "
                "este servidor no trata datos de personas físicas"
            )
        if self.company_name is not None and not [
            t for t in name_tokens(self.company_name) if len(t) >= 2
        ]:
            raise ValueError("el nombre no contiene términos distintivos")
        return self


class CpvQuery(_Strict):
    text: Annotated[str, StringConstraints(strip_whitespace=True, min_length=2, max_length=80)]
    max_results: Annotated[int, Field(ge=1, le=15)] = 10

    @field_validator("text")
    @classmethod
    def _search_text(cls, value: str) -> str:
        if not _SEARCH_TEXT.match(value):
            raise ValueError("solo letras, números, espacios, comas y guiones")
        return value


def validate[M: BaseModel](model: type[M], args: dict[str, Any]) -> M:
    try:
        return model.model_validate(args)
    except ValueError as exc:  # pydantic.ValidationError is a ValueError
        raise ParamError(_describe(exc)) from None


def _describe(exc: ValueError) -> str:
    errors = getattr(exc, "errors", None)
    if not callable(errors):
        return "Parámetros no válidos."
    parts = []
    for err in errors(include_input=False, include_url=False)[:5]:
        loc = ".".join(str(p) for p in err.get("loc", ())) or "parámetros"
        if err.get("type") == "extra_forbidden":
            parts.append(f"{loc}: parámetro no admitido")
        else:
            msg = str(err.get("msg", "no válido")).removeprefix("Value error, ")
            parts.append(f"{loc}: {msg[:160]}")
    return "Parámetros no válidos: " + "; ".join(parts)


def _coverage(conn: sqlite3.Connection) -> dict[str, str | None]:
    meta = get_meta(conn)
    return {"desde": meta.get("coverage_from"), "hasta": meta.get("coverage_to")}


def _region(code: str | None) -> dict[str, str] | None:
    if not code:
        return None
    return {"nuts": code, "nombre": nuts_catalog().get(code, code)}


def _cpvs(conn: sqlite3.Connection, entry_id: int, limit: int) -> list[dict[str, str | None]]:
    rows = conn.execute(
        "SELECT cpv FROM tender_cpv WHERE entry_id = ? ORDER BY cpv LIMIT ?", (entry_id, limit)
    )
    return [{"cpv": r[0], "descripcion": cpv_label(r[0])} for r in rows]


def _local_now(now: datetime) -> str:
    return (now.astimezone(UTC) + _LOCAL_MARGIN).strftime("%Y-%m-%dT%H:%M:%S")


def search_open_tenders(
    conn: sqlite3.Connection, q: OpenTendersQuery, *, now: datetime
) -> dict[str, Any]:
    region_code = None
    if q.region is not None:
        region_code = resolve_region(q.region)
        if region_code is None:
            raise ParamError(
                "Parámetros no válidos: region: usa un código NUTS (p. ej. ES30) o el nombre "
                "exacto de una comunidad autónoma o provincia"
            )
    prefixes = sorted({cpv_prefix(c) for c in q.cpv_codes})
    where = ["t.status = 'PUB'", "t.deadline >= ?"]
    params: list[Any] = [_local_now(now)]
    where.append("(" + " OR ".join("c.cpv LIKE ?" for _ in prefixes) + ")")
    params += [f"{p}%" for p in prefixes]
    if region_code:
        where.append("t.nuts LIKE ?")
        params.append(f"{region_code}%")
    if q.min_budget is not None:
        where.append("t.budget >= ?")
        params.append(q.min_budget)
    if q.max_budget is not None:
        where.append("t.budget <= ?")
        params.append(q.max_budget)
    for token in normalize_text(q.keywords or "").split()[:6]:
        where.append("t.title_norm LIKE ?")
        params.append(f"%{token}%")
    sql_where = " AND ".join(where)
    total = conn.execute(
        f"SELECT COUNT(DISTINCT t.entry_id) FROM tenders t "  # noqa: S608 - fixed fragments
        f"JOIN tender_cpv c ON c.entry_id = t.entry_id WHERE {sql_where}",
        params,
    ).fetchone()[0]
    offset = (q.page - 1) * q.max_results
    rows = conn.execute(
        f"SELECT DISTINCT t.* FROM tenders t "  # noqa: S608 - fixed fragments
        f"JOIN tender_cpv c ON c.entry_id = t.entry_id WHERE {sql_where} "
        f"ORDER BY t.deadline ASC, t.entry_id LIMIT ? OFFSET ?",
        [*params, q.max_results, offset],
    ).fetchall()
    today = (now.astimezone(UTC) + _LOCAL_MARGIN).date()
    results = [
        {
            "id": r["entry_id"],
            "titulo": r["title"],
            "organo": r["buyer_name"],
            "presupuesto_sin_iva_eur": r["budget"],
            "tipo": CONTRACT_TYPES.get(r["contract_type"] or ""),
            "cpv": _cpvs(conn, r["entry_id"], 3),
            "lugar": _region(r["nuts"]),
            "fin_plazo": r["deadline"],
            "dias_restantes": (date.fromisoformat(r["deadline"][:10]) - today).days,
            "enlace_oficial": r["url"],
        }
        for r in rows
    ]
    return {
        "fecha_consulta": now.astimezone(UTC).isoformat(timespec="seconds"),
        "total": total,
        "pagina": q.page,
        "hay_mas": offset + len(results) < total and q.page < MAX_PAGES,
        "licitaciones": results,
        "cobertura_indice": _coverage(conn),
        "nota": "Solo licitaciones en plazo a la fecha de consulta; confirma en el enlace oficial.",
        "fuente": SOURCE_NOTE,
    }


def get_tender(conns: Sequence[sqlite3.Connection], q: TenderQuery) -> dict[str, Any]:
    """Looks the id up in each index in order (open first: it is refreshed more often)."""
    for conn in conns:
        r = conn.execute("SELECT * FROM tenders WHERE entry_id = ?", (q.tender_id,)).fetchone()
        if r is not None:
            return _tender_detail(conn, r, q.tender_id)
    raise ParamError("No hay ninguna licitación con ese id en el índice.")


def _tender_detail(conn: sqlite3.Connection, r: sqlite3.Row, tender_id: int) -> dict[str, Any]:
    detail = json.loads(r["detail"])
    awards = conn.execute(
        "SELECT lot, winner_name, winner_kind, amount, award_date, received "
        "FROM awards WHERE entry_id = ? ORDER BY lot LIMIT 30",
        (tender_id,),
    ).fetchall()
    return {
        "id": r["entry_id"],
        "expediente": r["folder_id"],
        "titulo": r["title"],
        "estado": STATUS_LABELS.get(r["status"], r["status"]),
        "organo": r["buyer_name"],
        "tipo": CONTRACT_TYPES.get(r["contract_type"] or ""),
        "presupuesto_sin_iva_eur": r["budget"],
        "cpv": _cpvs(conn, r["entry_id"], 10),
        "lugar": _region(r["nuts"]),
        "fin_plazo": r["deadline"],
        "lotes": detail.get("lots", 0),
        "criterios_adjudicacion": detail.get("criteria", []),
        "pliegos": detail.get("documents", []),
        "adjudicaciones": [
            {
                "lote": a["lot"],
                "adjudicatario": a["winner_name"]
                or ("persona física (omitido)" if a["winner_kind"] == "person" else None),
                "importe_sin_iva_eur": a["amount"],
                "fecha": a["award_date"],
                "ofertas_recibidas": a["received"],
            }
            for a in awards
        ],
        "enlace_oficial": r["url"],
        "actualizado": r["updated"],
        "fuente": SOURCE_NOTE,
    }


def _winner_filter(q: AwardsQuery) -> tuple[str, list[Any]]:
    if q.nif is not None:
        return "a.winner_nif = ?", [clean_nif(q.nif)]
    tokens = [t for t in name_tokens(q.company_name or "") if len(t) >= 2][:6]
    return " AND ".join("a.winner_norm LIKE ?" for _ in tokens), [f"%{t}%" for t in tokens]


def _awards_from(cond: str) -> str:
    return f"FROM awards a JOIN tenders t ON t.entry_id = a.entry_id WHERE {cond} AND a.award_date >= ?"  # noqa: E501


def search_awards(conn: sqlite3.Connection, q: AwardsQuery, *, now: datetime) -> dict[str, Any]:
    since = (now.astimezone(UTC).date() - timedelta(days=365 * q.years)).isoformat()
    cond, params = _winner_filter(q)
    base = _awards_from(cond)
    params = [*params, since]
    common = {
        "periodo": {"desde": since, "anios": q.years},
        "cobertura_indice": _coverage(conn),
        "fuente": SOURCE_NOTE,
    }

    if q.nif is None:
        candidates = conn.execute(
            "SELECT a.winner_nif, MAX(a.winner_name), COUNT(*) AS n "
            f"{base} GROUP BY COALESCE(a.winner_nif, a.winner_norm) ORDER BY n DESC LIMIT 11",
            params,
        ).fetchall()
        if not candidates:
            return {"coincidencias": 0, **common}
        if len(candidates) > 1:
            return {
                "ambiguo": True,
                "candidatos": [
                    {"nif": c[0], "nombre": c[1], "contratos": c[2]} for c in candidates[:10]
                ],
                "instruccion": "Varias empresas coinciden: repite la consulta con el nif correcto.",
                **common,
            }
        if candidates[0][0]:
            cond, params = "a.winner_nif = ?", [candidates[0][0], since]
            base = _awards_from(cond)

    def one(sql: str) -> sqlite3.Row:
        row: sqlite3.Row = conn.execute(sql, params).fetchone()
        return row

    totals = one(
        "SELECT COUNT(*), SUM(a.amount), MAX(a.winner_name), MAX(a.winner_nif), "
        f"SUM(a.received = 1), SUM(a.received IS NOT NULL), MAX(a.award_date) {base}"
    )
    if not totals[0]:
        return {"coincidencias": 0, **common}
    by_year = conn.execute(
        "SELECT substr(a.award_date, 1, 4) AS y, COUNT(*), SUM(a.amount) "
        f"{base} GROUP BY y ORDER BY y",
        params,
    ).fetchall()
    buyers = conn.execute(
        "SELECT t.buyer_name, COUNT(*) AS n, SUM(a.amount) "
        f"{base} GROUP BY t.buyer_name ORDER BY n DESC, 3 DESC LIMIT 5",
        params,
    ).fetchall()
    cpvs = conn.execute(
        "SELECT c.cpv, COUNT(DISTINCT a.entry_id) AS n "
        f"{base.replace('WHERE', 'JOIN tender_cpv c ON c.entry_id = a.entry_id WHERE', 1)} "
        "GROUP BY c.cpv ORDER BY n DESC LIMIT 5",
        params,
    ).fetchall()
    regions = conn.execute(
        "SELECT t.nuts, COUNT(*) AS n "
        f"{base} AND t.nuts IS NOT NULL GROUP BY t.nuts ORDER BY n DESC LIMIT 3",
        params,
    ).fetchall()
    top = conn.execute(
        "SELECT t.entry_id, t.title, t.buyer_name, a.lot, a.amount, a.award_date, "
        f"a.received, t.url {base} ORDER BY a.amount DESC NULLS LAST LIMIT ?",
        [*params, q.max_results],
    ).fetchall()
    with_bids = totals[5] or 0
    return {
        "empresa": {"nombre": totals[2], "nif": totals[3]},
        "resumen": {
            "adjudicaciones": totals[0],
            "importe_total_sin_iva_eur": round(totals[1] or 0, 2),
            "ultima_adjudicacion": totals[6],
            "porcentaje_con_una_sola_oferta": (
                round(100 * (totals[4] or 0) / with_bids, 1) if with_bids else None
            ),
            "por_anio": [
                {"anio": y, "contratos": n, "importe_sin_iva_eur": round(s or 0, 2)}
                for y, n, s in by_year
            ],
            "principales_organos": [
                {"organo": b[0], "contratos": b[1], "importe_sin_iva_eur": round(b[2] or 0, 2)}
                for b in buyers
            ],
            "principales_cpv": [
                {"cpv": c[0], "descripcion": cpv_label(c[0]), "contratos": c[1]} for c in cpvs
            ],
            "principales_lugares": [{**(_region(r[0]) or {}), "contratos": r[1]} for r in regions],
        },
        "contratos_destacados": [
            {
                "id": t[0],
                "titulo": t[1],
                "organo": t[2],
                "lote": t[3],
                "importe_sin_iva_eur": t[4],
                "fecha": t[5],
                "ofertas_recibidas": t[6],
                "enlace_oficial": t[7],
            }
            for t in top
        ],
        "nota": (
            "Importes sin IVA. Los acuerdos marco por precios unitarios pueden figurar con "
            "importes simbólicos e infravalorar el total."
        ),
        **common,
    }


def lookup_cpv(q: CpvQuery) -> dict[str, Any]:
    hits = search_cpv(q.text, q.max_results)
    return {
        "codigos": [{"cpv": c, "descripcion": label} for c, label in hits],
        "nota": "Usa los códigos más generales (acabados en ceros) para búsquedas amplias.",
        "fuente": SOURCE_NOTE,
    }
