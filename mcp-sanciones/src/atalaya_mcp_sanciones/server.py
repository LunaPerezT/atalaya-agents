"""FastMCP server `sanciones` (stdio): screening of companies against public sanctions lists.

Same hardening as `atalaya_mcp_placsp.server.StrictFastMCP` (FastMCP 1.x ignores unknown keys,
validates laxly and echoes input in errors): raw arguments are validated strictly first, the
schema is closed and errors never repeat the input (SEC-51). The description is pinned by hash
on the agent side (SEC-50).
"""

from __future__ import annotations

import json
import os
from collections.abc import Sequence
from contextlib import closing
from pathlib import Path
from typing import Annotated, Any

from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError
from mcp.types import ContentBlock, Tool, ToolAnnotations
from pydantic import Field

from atalaya_mcp_sanciones import service
from atalaya_mcp_sanciones.service import ParamError, validate
from atalaya_mcp_sanciones.store import INDEX_FILE, connect_ro

SERVER_NAME = "sanciones"
DATA_ENV = "ATALAYA_SANCIONES_DATA"

DESCRIPTIONS = {
    "screen_sanctions": (
        "Criba el nombre de una empresa (y, opcionalmente, un identificador registral) contra las "
        "listas públicas de sanciones de la UE, el Consejo de Seguridad de la ONU, la OFAC de "
        "EE. UU. y el Reino Unido. Solo entidades, nunca personas físicas. Devuelve posibles "
        "coincidencias con puntuación de similitud, lista, referencia, programas, fecha de "
        "inclusión, países y enlace oficial, además de las versiones de las listas cribadas. Una "
        "coincidencia no acredita que sea la misma empresa: requiere verificación humana."
    ),
}


class StrictFastMCP(FastMCP):
    async def list_tools(self) -> list[Tool]:
        tools = await super().list_tools()
        for tool in tools:
            tool.inputSchema["additionalProperties"] = False
        return tools

    async def call_tool(
        self, name: str, arguments: dict[str, Any]
    ) -> Sequence[ContentBlock] | dict[str, Any]:
        if name not in DESCRIPTIONS:
            raise ToolError("Herramienta desconocida.")
        try:
            validate(arguments)
        except ParamError as exc:
            raise ToolError(str(exc)) from None
        return await super().call_tool(name, arguments)


def build_server(data_dir: Path | None) -> StrictFastMCP:
    mcp = StrictFastMCP(SERVER_NAME, log_level="WARNING")

    @mcp.tool(
        name="screen_sanctions",
        description=DESCRIPTIONS["screen_sanctions"],
        annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, openWorldHint=False),
        structured_output=False,
    )
    def screen_sanctions(
        name: Annotated[str, Field(description="Razón social o nombre comercial de la empresa.")],
        identifier: Annotated[
            str | None, Field(description="NIF u otro número registral, si se conoce.")
        ] = None,
        max_results: Annotated[int, Field(description="1 a 10.")] = 5,
    ) -> str:
        args = {"name": name, "max_results": max_results}
        if identifier is not None:
            args["identifier"] = identifier
        q = validate(args)
        path = data_dir / INDEX_FILE if data_dir is not None else None
        if path is None or not path.is_file():
            raise ParamError("El índice de sanciones no está disponible en este momento.")
        with closing(connect_ro(path)) as conn:
            result = service.screen(conn, q)
        return json.dumps(result, ensure_ascii=False, separators=(",", ":"))

    return mcp


def main() -> None:
    raw = os.environ.get(DATA_ENV)
    build_server(Path(raw) if raw else None).run("stdio")
