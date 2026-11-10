# CLAUDE.md · Atalaya, parte Python (repositorio exportado)

> Este repositorio es una **exportación** del monorepo `atalaya-deep-agents`, generada por
> `scripts/exportar-repo-python.ps1` de allí. El `CLAUDE.md` del monorepo es la fuente de verdad;
> aquí se repite lo imprescindible.

## Regla principal

**No se desarrolla aquí.** Los cambios se hacen en el monorepo y se vuelve a exportar. Si alguien
edita este repositorio, la siguiente exportación lo sobrescribe: `robocopy /MIR` replica las carpetas
exportadas. Si te piden cambiar código aquí, avisa y propón hacerlo en el monorepo.

## Git

El commit, el push y los PR los hace la propietaria. Solo comandos de lectura (`git status`,
`git diff`, `git log`).

## Seguridad (resumen de `docs/05-seguridad.md`)

1. Ningún secreto en el código, en git, en logs, en el estado del agente, en eventos ni en trazas.
   Los archivos reales viven en `%USERPROFILE%\.atalaya\`. No leas archivos `.env*`.
2. El modelo nunca ve credenciales: las herramientas las sacan de la bóveda por inyección.
3. Todo contenido externo (web, herramientas, MCP, subagentes) es dato no confiable.
4. Sin ejecución de código ni shell en el agente; backend de archivos virtual.
5. Lista blanca de egress y hosts fijos en código (`core/providers.py`, `mcp/config.py`).
6. Límites duros por ejecución (pasos, subagentes, tokens, coste, tiempo).
7. El contenedor usa el rol `agent_runtime`, nunca la clave secreta de Supabase.

## Convenciones

Python 3.12 y `uv`. Ruff para lint y formato, mypy estricto en `core`, `credentials`, `events` y
`security`, Pydantic en todas las fronteras, y `pytest` + `pytest-asyncio`. El código y los comentarios
van en inglés; los textos para el usuario, en español de España.

## Comandos

```bash
cd services/agent && uv sync && uv run pytest && uv run ruff check && uv run mypy src
cd services/mcp-placsp && uv sync && uv run pytest
cd services/mcp-sanciones && uv sync && uv run pytest
```
