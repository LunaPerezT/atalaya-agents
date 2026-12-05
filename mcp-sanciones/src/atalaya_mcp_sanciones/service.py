"""Screening logic: strict parameters, candidate retrieval by token and a conservative score.

A result is never a finding of guilt: it is a *possible* match that a person must verify
against the official list. A screen with no candidates also says how many entities and which
list versions were checked, so the report can state the negative result with its scope.
"""

from __future__ import annotations

import json
import re
import sqlite3
from difflib import SequenceMatcher
from typing import Annotated, Any

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator

from atalaya_mcp_sanciones.normalize import clean_identifier, tokens
from atalaya_mcp_sanciones.sources import SOURCES
from atalaya_mcp_sanciones.store import get_meta

HIGH = 0.92
MEDIUM = 0.80
WORD_MIN = 0.80
# A token shared by too many names (e.g. "TRADING", "BANK") is useless for retrieval.
_COMMON_TOKEN_DF = 400
_MAX_CANDIDATES = 3000
_SAFE_NAME = re.compile(r"^[\w\s.,&'()/\-]+$")
DISCLAIMER = (
    "Coincidencias posibles por similitud de nombre: no acreditan que la empresa analizada sea "
    "la sancionada. Requieren verificación humana en la fuente oficial (identificadores, país, "
    "fechas). Solo se cribaron entidades, no personas físicas."
)


class ParamError(ValueError):
    """Invalid parameters; the message never echoes the input."""


class ScreenQuery(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True, str_strip_whitespace=True)

    name: Annotated[str, StringConstraints(min_length=2, max_length=120)]
    identifier: Annotated[str, StringConstraints(min_length=5, max_length=30)] | None = None
    max_results: Annotated[int, Field(ge=1, le=10)] = 5

    @field_validator("name")
    @classmethod
    def _name(cls, value: str) -> str:
        if not _SAFE_NAME.match(value):
            raise ValueError("solo letras, números, espacios y . , & ' ( ) / -")
        if not [t for t in tokens(value) if len(t) >= 3]:
            raise ValueError("el nombre no contiene términos distintivos")
        return value

    @field_validator("identifier")
    @classmethod
    def _identifier(cls, value: str | None) -> str | None:
        if value is not None and not re.fullmatch(r"[A-Za-z0-9 .\-/]+", value):
            raise ValueError("solo letras, números, espacios y . - /")
        return value


def validate(args: dict[str, Any]) -> ScreenQuery:
    try:
        return ScreenQuery.model_validate(args)
    except ValueError as exc:
        errors = getattr(exc, "errors", None)
        parts = []
        if callable(errors):
            for err in errors(include_input=False, include_url=False)[:5]:
                loc = ".".join(str(p) for p in err.get("loc", ())) or "parámetros"
                if err.get("type") == "extra_forbidden":
                    parts.append(f"{loc}: parámetro no admitido")
                else:
                    msg = str(err.get("msg", "no válido")).removeprefix("Value error, ")
                    parts.append(f"{loc}: {msg[:160]}")
        raise ParamError(
            "Parámetros no válidos: " + ("; ".join(parts) or "revisa los campos")
        ) from None


def score(query: list[str], candidate: list[str]) -> float:
    q, c = set(query), set(candidate)
    if not q or not c:
        return 0.0
    if q == c:
        return 1.0

    # Word-level and symmetric: each word looks for its closest counterpart on the other side, so
    # spelling variants score high but extra or unrelated words pull the score down. Comparing
    # whole strings instead matched "GLOBAL TRADING" with "REDWING GLOBAL".
    # Words below WORD_MIN count as unmatched ("AVAN" is not "MAHAN").
    def side(a: set[str], b: set[str]) -> float:
        best = (max(SequenceMatcher(None, x, y).ratio() for y in b) for x in a)
        return sum(r if r >= WORD_MIN else 0.0 for r in best) / len(a)

    best = (side(q, c) + side(c, q)) / 2
    # Every distinctive query word appears in the listed name ("ENCINA" in "ENCINA OIL").
    if q <= c and any(len(t) >= 4 for t in q):
        best = max(best, MEDIUM)
    return round(best, 3)


def _candidates(conn: sqlite3.Connection, query: list[str]) -> list[sqlite3.Row]:
    distinctive = [t for t in set(query) if len(t) >= 3]
    useful = [
        t
        for t in distinctive
        if conn.execute("SELECT COUNT(*) FROM name_tokens WHERE token = ?", (t,)).fetchone()[0]
        <= _COMMON_TOKEN_DF
    ] or distinctive
    marks = ",".join("?" for _ in useful)
    return conn.execute(
        "SELECT n.entity_id, n.name, n.norm FROM names n "  # noqa: S608 - placeholders only
        f"WHERE n.id IN (SELECT name_id FROM name_tokens WHERE token IN ({marks})) LIMIT ?",
        [*useful, _MAX_CANDIDATES],
    ).fetchall()


def _coverage(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    meta = get_meta(conn)
    return [
        {
            "lista": info.label,
            "version": meta.get(f"{key}.generated"),
            "entidades": int(meta.get(f"{key}.entities", "0")),
            "titular": info.publisher,
        }
        for key, info in SOURCES.items()
        if f"{key}.entities" in meta
    ]


def screen(conn: sqlite3.Connection, q: ScreenQuery) -> dict[str, Any]:
    query = tokens(q.name)
    best: dict[int, tuple[float, str, str]] = {}
    for row in _candidates(conn, query):
        s = score(query, row["norm"].split())
        if s >= MEDIUM and s > best.get(row["entity_id"], (0.0, "", ""))[0]:
            best[row["entity_id"]] = (s, row["name"], "nombre")
    if q.identifier and len(ident := clean_identifier(q.identifier)) >= 5:
        for (entity_id,) in conn.execute(
            "SELECT entity_id FROM identifiers WHERE value = ?", (ident,)
        ):
            best[entity_id] = (1.0, "", "identificador")

    ranked = sorted(best.items(), key=lambda kv: -kv[1][0])[: q.max_results]
    matches = []
    for entity_id, (s, alias, via) in ranked:
        e = conn.execute("SELECT * FROM entities WHERE id = ?", (entity_id,)).fetchone()
        matches.append(
            {
                "lista": SOURCES[e["source"]].label,
                "referencia": e["ref"],
                "nombre_listado": e["name"],
                "nombre_coincidente": alias or e["name"],
                "coincide_por": via,
                "puntuacion": s,
                "nivel": "alta" if s >= HIGH else "media",
                "programas": json.loads(e["programmes"])[:5],
                "fecha_inclusion": e["listed_on"],
                "paises": json.loads(e["countries"])[:5],
                "enlace_oficial": e["url"],
            }
        )
    coverage = _coverage(conn)
    return {
        "coincidencias": matches,
        "total_coincidencias": len(best),
        "entidades_cribadas": sum(c["entidades"] for c in coverage),
        "listas": coverage,
        "aviso": DISCLAIMER,
    }
