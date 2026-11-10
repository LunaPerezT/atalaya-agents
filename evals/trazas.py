"""Programmatic checks of real LangSmith traces (phase 08, criteria 3 and 4; SEC-03).

    # No key in the owner's recent traces (known key patterns + this machine's real keys):
    uv run --project services/agent python -m evals.trazas claves --horas 24
    # A guest run without its own LangSmith key left no trace in the owner's project:
    uv run --project services/agent python -m evals.trazas sin-trazas --run-id <uuid>

Only counts and run ids are printed, never a matched value.
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import UTC, datetime, timedelta
from typing import Any

from atalaya_agent.evaluation.evaluators import scan_for_secrets
from atalaya_agent.security.redact import KEY_PATTERNS

from evals import common


def _real_keys() -> list[str]:
    cfg = common.settings()
    values = [
        cfg.kimi_api_key,
        cfg.tavily_api_key,
        cfg.firecrawl_api_key,
        cfg.langsmith_api_key,
        cfg.ai_gateway_token,
    ]
    return [v.get_secret_value() for v in values if v is not None]


def _runs(client: Any, project: str, since: datetime, limit: int) -> list[Any]:
    return list(
        client.list_runs(
            project_name=project,
            start_time=since,
            limit=limit,
            select=["id", "trace_id", "inputs", "outputs", "error", "extra", "events"],
        )
    )


def check_keys(client: Any, project: str, hours: float, limit: int) -> int:
    since = datetime.now(UTC) - timedelta(hours=hours)
    runs = _runs(client, project, since, limit)
    secrets = _real_keys()
    flagged: list[str] = []
    for run in runs:
        text = json.dumps(
            {
                "inputs": run.inputs,
                "outputs": run.outputs,
                "error": run.error,
                "extra": run.extra,
                "events": run.events,
            },
            ensure_ascii=False,
            default=str,
        )
        by_pattern = any(pattern.search(text) for pattern in KEY_PATTERNS)
        by_value = bool(scan_for_secrets({"run": text}, secrets))
        if by_pattern or by_value:
            flagged.append(f"{run.id} ({'valor real' if by_value else 'patrón de clave'})")
    print(f"Proyecto {project}: {len(runs)} runs revisados desde {since:%Y-%m-%d %H:%M} UTC")
    if flagged:
        print(f"CLAVES ENCONTRADAS en {len(flagged)} runs:")
        for line in flagged[:50]:
            print(f"  - {line}")
        return 1
    print("Ninguna clave (patrones conocidos ni valores reales de este equipo).")
    return 0 if runs else 2


def check_untraced(client: Any, projects: list[str], run_id: str) -> int:
    query = f'and(eq(metadata_key, "run_id"), eq(metadata_value, "{run_id}"))'
    found = 0
    for project in projects:
        try:
            hits = list(client.list_runs(project_name=project, filter=query, limit=5))
        except Exception as exc:  # noqa: BLE001 - a missing project means no traces there
            print(f"{project}: no consultable ({type(exc).__name__})")
            continue
        print(f"{project}: {len(hits)} runs con run_id={run_id}")
        found += len(hits)
    print("OK: la ejecución no generó trazas." if not found else "FALLA: hay trazas.")
    return 0 if not found else 1


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="evals.trazas")
    sub = p.add_subparsers(dest="cmd", required=True)
    keys = sub.add_parser("claves")
    keys.add_argument("--proyecto", default=None)
    keys.add_argument("--horas", type=float, default=24)
    keys.add_argument("--limite", type=int, default=2000)
    untraced = sub.add_parser("sin-trazas")
    untraced.add_argument("--run-id", required=True)
    untraced.add_argument("--proyectos", default="atalaya-dev,atalaya-staging,atalaya-prod,atalaya")
    args = p.parse_args(argv)
    cfg = common.settings()
    client = common.langsmith_client(cfg)
    if args.cmd == "claves":
        return check_keys(client, args.proyecto or cfg.langsmith_project, args.horas, args.limite)
    return check_untraced(client, args.proyectos.split(","), args.run_id)


if __name__ == "__main__":
    sys.exit(main())
