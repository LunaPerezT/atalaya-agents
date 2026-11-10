# Atalaya · agentes y servidores MCP (Python)

Parte Python de [Atalaya](https://github.com/LunaPerezT/atalaya-deep-agents): el servicio de agentes
profundos con **deepagents / LangChain / LangGraph** y los dos servidores **MCP** propios.

> **Repositorio exportado.** La fuente de verdad es el monorepo `atalaya-deep-agents`. Este
> repositorio lo genera `scripts/exportar-repo-python.ps1` del monorepo; en `ORIGEN.md` están el
> commit y la fecha de la exportación. Los cambios se hacen en el monorepo y se vuelve a exportar.
> Si algún día el desarrollo del agente pasa a vivir aquí, se decide con un ADR y se deja de exportar.

## Contenido

| Carpeta | Qué es |
|---|---|
| `services/agent/` | FastAPI + deepagents: coordinador, subagentes, skills por caso de uso, herramientas, bóveda de credenciales en memoria, eventos SSE, checkpoints de LangGraph en Postgres. Imagen Docker para Cloud Run |
| `services/mcp-placsp/` | Servidor MCP de la Plataforma de Contratación del Sector Público (licitaciones y adjudicaciones), solo lectura, por stdio |
| `services/mcp-sanciones/` | Servidor MCP de listas públicas de sanciones (UE, ONU, OFAC, Reino Unido), solo lectura, por stdio |
| `evals/` | Datasets, evaluadores, red team y comparación de modelos (LangSmith) |
| `packages/events/schema/` y `fixtures/` | Esquema JSON del protocolo de eventos y fixtures. Los modelos Pydantic de `events/schema.py` se generan desde aquí (el generador TS vive en el monorepo) |
| `scripts/` | Despliegue en Cloud Run (`preparar-gcp-produccion.ps1`, `desplegar-cloud-run.ps1`, `cloudbuild-agent.yaml`) y scripts puente de Claude Desktop |
| `docs/` | Copia de `02-backend-agente`, `05-seguridad`, `06-evaluaciones-observabilidad` y las ADR |

Fuera de este repositorio, en el monorepo: el Worker gateway (Hono), la SPA (React), las migraciones
de Supabase y el despliegue completo.

## Stack

Python 3.12 · `uv` · deepagents 0.7 · LangChain 1.4 · LangGraph 1.2 (checkpointer Postgres) ·
`langchain-mcp-adapters` · FastAPI · Pydantic v2. Modelos por catálogo (ADR-010), con **Google Gemini
(Gemini API de pago)** como proveedor principal (ADR-013).

## Uso

```bash
cd services/agent
uv sync
uv run pytest                 # sin claves: modelos simulados y casetes
uv run ruff check && uv run ruff format --check && uv run mypy src
uv run uvicorn --factory atalaya_agent.api.main:create_app --port 8080   # ATALAYA_DEMO_MODE=true para probar sin claves
```

Servidores MCP: `cd services/mcp-placsp && uv sync && uv run pytest`, y lo mismo en `mcp-sanciones`.

Evaluaciones, desde la raíz: `uv run --project services/agent python -m evals.run --dataset
empresas-demo --subset smoke --modelo demo --local`.

Imagen: `docker build -f services/agent/Dockerfile services`.

## Seguridad

Las reglas son las del monorepo (`docs/05-seguridad.md`). Las principales:
- ningún secreto en el repositorio;
- el modelo nunca ve credenciales;
- todo contenido externo es dato, no instrucción;
- sin ejecución de código en el agente.

Dos tests de contrato con el gateway (`test_gateway_egress_allows_exactly_the_index_host` y
`test_gateway_catalog_marks_as_implemented_exactly_the_shipped_skills`) se saltan aquí: necesitan el
código TypeScript del Worker y se comprueban en el monorepo.
