"""Static MCP configuration (docs/02 §7, SEC-50, SEC-52).

The only MCP servers the agent ever talks to are listed here, in code: never from a request,
the database or the environment. Each one is our own package, launched over stdio from the
agent's venv (SEC-54). `PINNED` holds the SHA-256 of every tool's public definition; a change
in a description or schema stops the toolbox at startup until someone reviews it and updates
the pin in a PR (`python -m atalaya_agent.mcp.pinning` prints the current values).
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType


@dataclass(frozen=True)
class McpServerSpec:
    name: str
    module: str
    data_env: str
    # Files of its published index (atalaya_agent.mcp.indices), in the server's data folder.
    index_files: tuple[str, ...]
    # Hosts whose links in this server's answers may become citable sources.
    official_hosts: tuple[str, ...]


SERVERS: Mapping[str, McpServerSpec] = MappingProxyType(
    {
        "placsp": McpServerSpec(
            name="placsp",
            module="atalaya_mcp_placsp",
            data_env="ATALAYA_PLACSP_DATA",
            index_files=("abiertas.sqlite", "adjudicaciones.sqlite"),
            official_hosts=("contrataciondelestado.es", "contrataciondelsectorpublico.gob.es"),
        ),
        "sanciones": McpServerSpec(
            name="sanciones",
            module="atalaya_mcp_sanciones",
            data_env="ATALAYA_SANCIONES_DATA",
            index_files=("sanciones.sqlite",),
            official_hosts=(
                "eur-lex.europa.eu",
                "webgate.ec.europa.eu",
                "main.un.org",
                "scsanctions.un.org",
                "sanctionssearch.ofac.treas.gov",
                "sanctionslistservice.ofac.treas.gov",
                "search-uk-sanctions-list.service.gov.uk",
                "sanctionslist.fcdo.gov.uk",
            ),
        ),
    }
)

# Where the signed indices are published (public R2 bucket, written only by the `indices`
# workflow) and the Ed25519 public key that signs their manifests (SEC-33). Both live here, in
# code: the container's egress allow-list carries the same host (apps/gateway plan.ts). With
# either set to None the toolbox runs with whatever index is already on disk.
INDEX_BASE_URL: str | None = "https://pub-52fb6f80a7b549c4b41417828f607316.r2.dev"
INDEX_PUBLIC_KEY: str | None = "4hCaQ5gd2ddqz57r4yq8jR6pkSNK5HXmcPChHFqfb4c="  # raw 32 bytes, b64

# server -> tool -> sha256 of {name, description, inputSchema, annotations} (see pinning.py)
_SHA = {
    "search_open_tenders": "1d222bf8dffced23680026464cb8c669bb51097d21765ed26fc4786b352ebc92",
    "get_tender": "528229a8cd716b416f85411578d9357fc07666ee2ad2943ec3907e3c6eec26f0",
    "search_awards": "08bf1717e4ff83e8e135571d1c132420bfc3ed2fa8046f868e3badf6e3c8e4f6",
    "cpv_lookup": "2eec42403ba188a7d05ac7c0cdafc0a04cfc4a3c195cecb468b24fe33612e9db",
    "screen_sanctions": "35338a5b8b6cd4d7911b57d6f960d2fa8955fb1f8c129e616499256c59c61e0b",
}
PINNED: Mapping[str, Mapping[str, str]] = MappingProxyType(
    {
        "placsp": MappingProxyType(
            {
                k: _SHA[k]
                for k in ("search_open_tenders", "get_tender", "search_awards", "cpv_lookup")
            }
        ),
        "sanciones": MappingProxyType({"screen_sanctions": _SHA["screen_sanctions"]}),
    }
)
