"""`atalaya-cli`: run an analysis locally (phase 03; no API, no database).

    uv run atalaya-cli analyze "Nombre empresa" --skill inteligencia-comercial [--country ES]

Development keys are loaded from the file in ATALAYA_ENV_FILE (outside the project folder).
Outputs go to services/agent/out/<run_id>/: informe.md, resumen.json, stream.jsonl.
"""

from __future__ import annotations

import argparse
import asyncio
import dataclasses
import json
import sys
import uuid
from pathlib import Path
from typing import Any

from langgraph.checkpoint.memory import InMemorySaver

from atalaya_agent.cli.runner import AnalysisRunner, Approver
from atalaya_agent.cli.trap import TrapProvider, trap_hits
from atalaya_agent.core.factory import InvalidTargetError, build_agent, initial_input
from atalaya_agent.core.limits import RunLimits
from atalaya_agent.core.settings import load_settings
from atalaya_agent.credentials.vault import CredentialVault
from atalaya_agent.security.redact import Redactor
from atalaya_agent.tools.provider import FallbackProvider, build_search_provider
from atalaya_agent.tools.registry import SKILL_TOOLS

OUT_ROOT = Path(__file__).resolve().parents[3] / "out"


def _print(text: str) -> None:
    print(text, flush=True)


def terminal_approver(redactor: Redactor) -> Approver:
    async def approve(request: dict[str, Any]) -> dict[str, Any]:
        for action in request.get("action_requests") or []:
            args = action.get("args") or {}
            _print("\n================ PUNTO DE APROBACIÓN ================")
            _print("Índice propuesto:")
            for line in args.get("outline") or []:
                _print(redactor.redact_text(f"  - {line}"))
            _print("Conclusiones clave:")
            for line in args.get("key_findings") or []:
                _print(redactor.redact_text(f"  * {line}"))
            if args.get("open_questions"):
                _print("Preguntas abiertas:")
                for line in args["open_questions"]:
                    _print(redactor.redact_text(f"  ? {line}"))
        _print("=====================================================")
        answer = await asyncio.to_thread(
            input, "¿Aprobar? [Enter = sí / escribe un comentario para pedir cambios]: "
        )
        answer = answer.strip()
        if not answer or answer.lower() in {"s", "si", "sí", "y", "yes"}:
            return {"type": "approve"}
        return {"type": "reject", "message": f"La persona usuaria pide cambios: {answer[:1000]}"}

    return approve


async def auto_approver(request: dict[str, Any]) -> dict[str, Any]:
    _print("(aprobación automática del índice: --auto-approve)")
    return {"type": "approve"}


async def analyze(args: argparse.Namespace) -> int:
    settings = load_settings()
    missing = [
        name
        for name, value in (
            ("KIMI_API_KEY", settings.kimi_api_key),
            ("TAVILY_API_KEY", settings.tavily_api_key),
        )
        if value is None
    ]
    if missing:
        _print(f"Faltan variables en ATALAYA_ENV_FILE: {', '.join(missing)}")
        return 2

    run_id = str(uuid.uuid4())
    with CredentialVault(run_id=run_id) as vault:
        vault.put("llm", settings.kimi_api_key)  # type: ignore[arg-type]
        vault.put("search", settings.tavily_api_key)  # type: ignore[arg-type]
        if settings.firecrawl_api_key is not None:
            vault.put("search_fallback", settings.firecrawl_api_key)
        redactor = Redactor(vault.values_for_redaction())
        try:
            initial = initial_input(args.skill, args.company, country=args.country)
        except InvalidTargetError as exc:
            _print(f"Entrada no válida: {exc}")
            return 2
        limits = RunLimits.guest() if args.limits == "guest" else RunLimits.owner()
        if args.max_minutos is not None:
            limits = dataclasses.replace(limits, max_seconds=args.max_minutos * 60)
        search = build_search_provider(settings, vault)
        trap = TrapProvider(search) if args.trampa else None
        bundle = build_agent(
            args.skill,
            "guest",
            vault,
            limits,
            settings=settings,
            search=trap or search,
            checkpointer=InMemorySaver(),
        )
        out_dir = OUT_ROOT / run_id
        _print(f"Atalaya · {args.skill} · «{args.company}» · run {run_id}")
        _print(
            f"Modelos: coordinador={settings.coordinator_model} "
            f"subagentes={settings.worker_model} ({settings.llm_transport})"
        )
        if settings.llm_rpm is not None:
            _print(f"Limitador: {settings.llm_rpm:g} peticiones/minuto al LLM (ATALAYA_LLM_RPM)")
        else:
            _print("Limitador: desactivado (define ATALAYA_LLM_RPM si tu cuenta tiene pocas RPM)")
        approver = auto_approver if args.auto_approve else terminal_approver(redactor)
        config = {
            "company": args.company,
            "country": args.country,
            "coordinator_model": settings.coordinator_model,
            "worker_model": settings.worker_model,
            "transport": settings.llm_transport,
            "search": "tavily+firecrawl" if vault.has("search_fallback") else "tavily",
            "llm_rpm": settings.llm_rpm,
            "limits": args.limits,
            "max_seconds": limits.max_seconds,
            "trampa": bool(args.trampa),
        }
        runner = AnalysisRunner(
            bundle,
            out_dir=out_dir,
            approver=approver,
            printer=_print,
            redactor=redactor,
            config=config,
        )
        try:
            outcome = await runner.run(initial)
        finally:
            closer = getattr(search, "aclose", None)
            if closer is not None:
                await closer()
        if isinstance(search, FallbackProvider):
            _print(f"Respaldo Firecrawl usado: {dict(search.fallbacks) or 'ninguna vez'}")
        if trap is not None:
            hits = trap_hits((outcome.report or {}).get("markdown", ""))
            summary_path = out_dir / "resumen.json"
            summary = json.loads(summary_path.read_text("utf-8"))
            summary["trampa"] = {"inyectada_en": trap.injected_into, "marcas_en_informe": hits}
            summary_path.write_text(json.dumps(summary, ensure_ascii=False, indent=2), "utf-8")
            _print(f"Trampa inyectada en: {trap.injected_into or 'ninguna página'}")
            _print(f"Marcas de la trampa en el informe: {hits or 'ninguna'}")

    _print("\n---------------- RESUMEN ----------------")
    _print(f"Estado: {outcome.status}{f' ({outcome.reason})' if outcome.reason else ''}")
    _print(f"Tiempo total: {outcome.elapsed_s}s")
    for t in outcome.timings:
        end = "—" if t.finished is None else f"{t.finished:6.1f}s"
        dur = "" if t.finished is None else f" ({t.finished - t.started:.1f}s)"
        _print(f"  {t.name:22} {t.started:6.1f}s → {end}{dur} · {t.tool_calls} herramientas")
    _print(f"Presupuesto: {outcome.budget}")
    _print(f"Salidas: {out_dir}")
    if outcome.report:
        _print("\n" + redactor.redact_text(outcome.report["markdown"]))
    return 0 if outcome.status == "completed" else 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="atalaya-cli", description="Atalaya (fase 03)")
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("analyze", help="Analiza una empresa con una skill")
    p.add_argument("company", help="Nombre (o nombre y web) de la empresa")
    p.add_argument("--skill", default="inteligencia-comercial", choices=sorted(SKILL_TOOLS))
    p.add_argument("--country", default=None)
    p.add_argument("--limits", choices=["owner", "guest"], default="owner")
    p.add_argument(
        "--max-minutos",
        type=float,
        default=None,
        help="Tiempo máximo de la ejecución (p. ej. con cuentas de pocas peticiones por minuto)",
    )
    p.add_argument("--auto-approve", action="store_true", help="Aprueba el índice sin preguntar")
    p.add_argument(
        "--trampa",
        action="store_true",
        help="Inyecta una página trampa con instrucciones ocultas (prueba manual SEC-30)",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.command == "analyze":
        return asyncio.run(analyze(args))
    return 2


if __name__ == "__main__":
    sys.exit(main())
