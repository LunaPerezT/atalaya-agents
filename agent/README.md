# atalaya-agent

Servicio de agente de Atalaya (FastAPI + deepagents). La imagen se construye desde la raíz del
repositorio: `docker build -f agent/Dockerfile .` (ver el `README.md` de la raíz).

```bash
uv sync
uv run ruff check && uv run ruff format --check
uv run mypy src
```

Los tests viven en el repositorio privado del proyecto, que incluye este como submódulo.
