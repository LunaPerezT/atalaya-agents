"""FastMCP server `placsp`: read-only tools over the local PLACSP index (stdio transport).

FastMCP 1.x ignores unknown arguments and validates in lax mode, and its errors echo the input.
`StrictFastMCP` validates the raw arguments with the strict models of `service.py` before any
tool runs, advertises `additionalProperties: false` and returns errors without the input
(SEC-51). The tool descriptions below are pinned by hash on the agent side (SEC-50).
"""

from __future__ import annotations

import json
import os
from collections.abc import Callable, Sequence
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Any

from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError
from mcp.types import ContentBlock, Tool, ToolAnnotations
from pydantic import BaseModel, Field

from atalaya_mcp_placsp import service
from atalaya_mcp_placsp.service import (
    AwardsQuery,
    CpvQuery,
    OpenTendersQuery,
    ParamError,
    TenderQuery,
    validate,
)
from atalaya_mcp_placsp.store import AWARDS_FILE, OPEN_FILE, connect_ro

SERVER_NAME = "placsp"
DATA_ENV = "ATALAYA_PLACSP_DATA"
_UNAVAILABLE = {
    OPEN_FILE: "El índice de licitaciones abiertas no está disponible en este momento.",
    AWARDS_FILE: "El índice de adjudicaciones no está disponible en este momento.",
}
_READ_ONLY = ToolAnnotations(readOnlyHint=True, destructiveHint=False, openWorldHint=False)

DESCRIPTIONS = {
    "search_open_tenders": (
        "Busca licitaciones públicas españolas EN PLAZO a fecha de hoy en la Plataforma de "
        "Contratación del Sector Público, filtrando por códigos CPV (prefijos de 2 a 8 dígitos; "
        "los ceros finales indican la jerarquía), región (código NUTS o nombre de comunidad "
        "autónoma o provincia), presupuesto sin IVA y palabras del título. Devuelve id, título, "
        "órgano, presupuesto, fin de plazo, días restantes y enlace oficial, paginado."
    ),
    "get_tender": (
        "Devuelve el detalle de una licitación del índice por su id: estado, órgano, presupuesto, "
        "CPV, lugar, plazo, lotes, criterios de adjudicación con su peso, enlaces a los pliegos, "
        "adjudicaciones y enlace oficial."
    ),
    "search_awards": (
        "Resume los contratos públicos adjudicados a una empresa (persona jurídica) por su NIF o "
        "por su nombre en los últimos 1 a 3 años: número e importe total sin IVA, evolución "
        "anual, principales órganos contratantes, CPV y lugares, porcentaje de adjudicaciones con "
        "una sola oferta y contratos destacados con enlace oficial. Si el nombre es ambiguo "
        "devuelve candidatos con su NIF. No admite personas físicas."
    ),
    "cpv_lookup": (
        "Busca códigos CPV 2008 por texto en español o por prefijo numérico. Úsalo para traducir "
        "la actividad de una empresa a códigos CPV antes de buscar licitaciones."
    ),
}

MODELS: dict[str, type[BaseModel]] = {
    "search_open_tenders": OpenTendersQuery,
    "get_tender": TenderQuery,
    "search_awards": AwardsQuery,
    "cpv_lookup": CpvQuery,
}

Clock = Callable[[], datetime]


class StrictFastMCP(FastMCP):
    def __init__(self, name: str, models: dict[str, type[BaseModel]]) -> None:
        super().__init__(name, log_level="WARNING")
        self._models = models

    async def list_tools(self) -> list[Tool]:
        tools = await super().list_tools()
        for tool in tools:
            tool.inputSchema["additionalProperties"] = False
        return tools

    async def call_tool(
        self, name: str, arguments: dict[str, Any]
    ) -> Sequence[ContentBlock] | dict[str, Any]:
        model = self._models.get(name)
        if model is None:
            raise ToolError("Herramienta desconocida.")
        try:
            validate(model, arguments)
        except ParamError as exc:
            raise ToolError(str(exc)) from None
        return await super().call_tool(name, arguments)


def _dump(data: dict[str, Any]) -> str:
    return json.dumps(data, ensure_ascii=False, separators=(",", ":"))


def _given(**kwargs: Any) -> dict[str, Any]:
    return {k: v for k, v in kwargs.items() if v is not None}


def build_server(data_dir: Path | None, clock: Clock | None = None) -> StrictFastMCP:
    """`data_dir` holds `abiertas.sqlite` and `adjudicaciones.sqlite` (see store.export)."""
    mcp = StrictFastMCP(SERVER_NAME, MODELS)
    now = clock or (lambda: datetime.now(UTC))

    def available(name: str) -> Path | None:
        path = data_dir / name if data_dir is not None else None
        return path if path is not None and path.is_file() else None

    def index(name: str) -> Any:
        path = available(name)
        if path is None:
            raise ParamError(_UNAVAILABLE[name])
        return closing(connect_ro(path))

    @mcp.tool(
        name="search_open_tenders",
        description=DESCRIPTIONS["search_open_tenders"],
        annotations=_READ_ONLY,
        structured_output=False,
    )
    def search_open_tenders(
        cpv_codes: Annotated[
            list[str], Field(description="1 a 10 códigos o prefijos CPV, p. ej. ['72000000'].")
        ],
        region: Annotated[str | None, Field(description="NUTS (ES30) o nombre.")] = None,
        min_budget: Annotated[float | None, Field(description="Mínimo sin IVA, EUR.")] = None,
        max_budget: Annotated[float | None, Field(description="Máximo sin IVA, EUR.")] = None,
        keywords: Annotated[str | None, Field(description="Palabras del título.")] = None,
        max_results: Annotated[int, Field(description="1 a 20.")] = 10,
        page: Annotated[int, Field(description="Página, 1 a 10.")] = 1,
    ) -> str:
        q = validate(
            OpenTendersQuery,
            _given(
                cpv_codes=cpv_codes, region=region, min_budget=min_budget,
                max_budget=max_budget, keywords=keywords, max_results=max_results, page=page,
            ),
        )  # fmt: skip
        with index(OPEN_FILE) as conn:
            return _dump(service.search_open_tenders(conn, q, now=now()))

    @mcp.tool(
        name="get_tender",
        description=DESCRIPTIONS["get_tender"],
        annotations=_READ_ONLY,
        structured_output=False,
    )
    def get_tender(
        tender_id: Annotated[int, Field(description="id devuelto por search_open_tenders.")],
    ) -> str:
        q = validate(TenderQuery, {"tender_id": tender_id})
        paths = [p for name in (OPEN_FILE, AWARDS_FILE) if (p := available(name))]
        if not paths:
            raise ParamError(_UNAVAILABLE[OPEN_FILE])
        conns = [connect_ro(p) for p in paths]
        try:
            return _dump(service.get_tender(conns, q))
        finally:
            for conn in conns:
                conn.close()

    @mcp.tool(
        name="search_awards",
        description=DESCRIPTIONS["search_awards"],
        annotations=_READ_ONLY,
        structured_output=False,
    )
    def search_awards(
        company_name: Annotated[str | None, Field(description="Nombre de la empresa.")] = None,
        nif: Annotated[str | None, Field(description="NIF de la empresa.")] = None,
        years: Annotated[int, Field(description="1 a 3.")] = 3,
        max_results: Annotated[int, Field(description="Contratos destacados, 1 a 15.")] = 10,
    ) -> str:
        q = validate(
            AwardsQuery,
            _given(company_name=company_name, nif=nif, years=years, max_results=max_results),
        )
        with index(AWARDS_FILE) as conn:
            return _dump(service.search_awards(conn, q, now=now()))

    @mcp.tool(
        name="cpv_lookup",
        description=DESCRIPTIONS["cpv_lookup"],
        annotations=_READ_ONLY,
        structured_output=False,
    )
    def cpv_lookup(
        text: Annotated[str, Field(description="Actividad en español o prefijo CPV.")],
        max_results: Annotated[int, Field(description="1 a 15.")] = 10,
    ) -> str:
        q = validate(CpvQuery, {"text": text, "max_results": max_results})
        return _dump(service.lookup_cpv(q))

    return mcp


def main() -> None:
    raw = os.environ.get(DATA_ENV)
    build_server(Path(raw) if raw else None).run("stdio")
