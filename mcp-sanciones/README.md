# atalaya-mcp-sanciones

Servidor MCP **de solo lectura** (`sanciones`) que criba empresas contra cuatro listas públicas
de sanciones: UE (FSF), Consejo de Seguridad de la ONU, OFAC (SDN) y Reino Unido (FCDO). El
agente lo lanza por `stdio` dentro de su contenedor (docs/02 §7).

## Herramienta

`screen_sanctions(name, identifier?, max_results ≤ 10)`: posibles coincidencias con puntuación
(similitud palabra a palabra y simétrica; «alta» ≥ 0,92, «media» ≥ 0,80), lista, referencia,
programas, fecha de inclusión, países y enlace oficial, más la versión y el número de entidades
de cada lista cribada (para poder afirmar un resultado negativo con su alcance).

Una coincidencia **no** acredita que sea la misma empresa: el aviso lo dice siempre.

Controles: SEC-41 (solo entidades; personas, barcos y aeronaves se descartan al leer las listas),
SEC-50 (descripción con hash fijado en el agente), SEC-51 (validación estricta, SQL
parametrizado, sin eco de la entrada), SEC-53 (respuestas cortas), SEC-54 (solo `stdio`).

## Índice

`sanciones.sqlite` en la carpeta `ATALAYA_SANCIONES_DATA`, con `manifest.json` (SHA-256).

```bash
uv run atalaya-sanciones build --out-dir datos                       # descarga las cuatro listas
uv run atalaya-sanciones build --out-dir datos --file eu=eu.xml ...   # desde ficheros locales
```

## Desarrollo

```bash
uv sync
uv run ruff check && uv run ruff format --check && uv run mypy src
```

Los tests (con datos ficticios) viven en el repositorio privado del proyecto, que incluye este
como submódulo.
