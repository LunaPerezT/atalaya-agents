# atalaya-mcp-placsp

Servidor MCP **de solo lectura** (`placsp`) sobre los datos abiertos de la Plataforma de
Contratación del Sector Público. El agente lo lanza por `stdio` dentro de su contenedor
(docs/02 §7). Origen de los datos: Ministerio de Hacienda (reutilización según la Ley 37/2007).

## Herramientas

| Herramienta | Qué hace |
|---|---|
| `search_open_tenders(cpv_codes, region?, min_budget?, max_budget?, keywords?, max_results, page)` | Licitaciones en plazo a fecha de consulta, con enlace oficial |
| `get_tender(tender_id)` | Detalle: criterios con peso, pliegos, lotes, adjudicaciones |
| `search_awards(company_name \| nif, years ≤ 3, max_results)` | Historial de adjudicaciones de una empresa: agregados y contratos destacados |
| `cpv_lookup(text)` | Traduce una actividad a códigos CPV 2008 |

Controles: SEC-41 (sin personas físicas), SEC-50 (descripciones con hash fijado en el agente),
SEC-51 (validación estricta, SQL parametrizado, sin eco de la entrada), SEC-53 (respuestas
mínimas y paginadas), SEC-54 (solo `stdio`).

## Índice

Dos SQLite en la carpeta `ATALAYA_PLACSP_DATA`: `abiertas.sqlite` y `adjudicaciones.sqlite`, más
`manifest.json` con su SHA-256.

```bash
uv run atalaya-placsp build --out-dir datos --months 202610 202609     # descarga los ZIP mensuales
uv run atalaya-placsp build --out-dir datos2 --base datos --months 202611  # incremental
uv run atalaya-placsp refresh --index datos/abiertas.sqlite --max-pages 3  # feed vivo
```

`data/cpv.tsv` y `data/nuts_es.tsv` se generan a partir de las listas genericode oficiales con
una herramienta de desarrollo que no forma parte de este repositorio.

## Desarrollo

```bash
uv sync
uv run ruff check && uv run ruff format --check && uv run mypy src
```

Los tests (con datos ficticios) viven en el repositorio privado del proyecto, que incluye este
como submódulo.
