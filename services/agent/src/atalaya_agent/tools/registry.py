"""Tool catalog and per-skill allowlist (docs/02 §3.3-3.4).

Skills only come from the repository; this module is the single place that grants tools to
agents. Nothing here executes code or has side effects outside the run.
"""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from types import MappingProxyType
from typing import Protocol

from langchain_core.tools import BaseTool

from atalaya_agent.mcp.toolbox import McpRef, McpUnavailableError
from atalaya_agent.tools.extract import fetch_cited_page, fetch_page
from atalaya_agent.tools.official import search_official_records
from atalaya_agent.tools.search import web_search

SKILLS_DIR = Path(__file__).resolve().parents[3] / "skills"

_RESEARCH: tuple[BaseTool, ...] = (web_search, fetch_page)
_VERIFY: tuple[BaseTool, ...] = (fetch_cited_page,)

_TENDERS = (
    McpRef("placsp", "cpv_lookup"),
    McpRef("placsp", "search_open_tenders"),
    McpRef("placsp", "get_tender"),
    McpRef("placsp", "search_awards"),
)
_AWARDS = McpRef("placsp", "search_awards")
_SANCTIONS = McpRef("sanciones", "screen_sanctions")

# Own tools are granted as objects; MCP tools as references to the static servers of
# mcp/config.py, resolved per process by the toolbox once their definitions are verified.
ToolRef = BaseTool | McpRef

# skill -> subagent -> tools
SKILL_TOOLS: Mapping[str, Mapping[str, tuple[ToolRef, ...]]] = MappingProxyType(
    {
        "inteligencia-comercial": MappingProxyType(
            {
                "investigador-web": _RESEARCH,
                "analista-financiero": (*_RESEARCH, search_official_records),
                "analista-noticias": _RESEARCH,
                "especialista-sector": _RESEARCH,
                "verificador": _VERIFY,
            }
        ),
        "radar-licitaciones": MappingProxyType(
            {
                "investigador-web": _RESEARCH,
                "analista-financiero": _RESEARCH,
                "analista-noticias": _RESEARCH,
                "especialista-sector": (*_RESEARCH, *_TENDERS),
                "verificador": _VERIFY,
            }
        ),
        "pre-suscripcion-riesgos": MappingProxyType(
            {
                "investigador-web": _RESEARCH,
                "analista-financiero": (*_RESEARCH, search_official_records),
                "analista-noticias": _RESEARCH,
                "especialista-sector": (*_RESEARCH, search_official_records, _SANCTIONS),
                "verificador": _VERIFY,
            }
        ),
        "homologacion-proveedores": MappingProxyType(
            {
                "investigador-web": _RESEARCH,
                "analista-financiero": (*_RESEARCH, search_official_records),
                "analista-noticias": _RESEARCH,
                "especialista-sector": (
                    *_RESEARCH,
                    search_official_records,
                    _SANCTIONS,
                    _AWARDS,
                ),
                "verificador": _VERIFY,
            }
        ),
    }
)

# Mandatory level-2 headings of each skill's report template, in order.
REQUIRED_SECTIONS: Mapping[str, tuple[str, ...]] = MappingProxyType(
    {
        "inteligencia-comercial": (
            "Resumen ejecutivo",
            "Identidad y modelo de negocio",
            "Cifras clave",
            "Noticias y hitos recientes",
            "Prioridades estratégicas probables",
            "Riesgos y señales de alerta",
            "Ganchos de conversación",
            "Preguntas sugeridas para la reunión",
            "Confianza y lagunas",
        ),
        "radar-licitaciones": (
            "Resumen ejecutivo",
            "Perfil de la empresa y capacidades",
            "Historial en contratación pública",
            "Licitaciones abiertas con encaje",
            "Análisis ir / no ir",
            "Esquema de memoria técnica para la mejor oportunidad",
            "Próximos pasos y plazos",
            "Confianza y lagunas",
        ),
        "pre-suscripcion-riesgos": (
            "Resumen para el suscriptor",
            "Identidad y actividad",
            "Ubicaciones y exposición",
            "Salud financiera",
            "Sanciones, litigios y siniestros públicos",
            "Riesgos específicos del sector",
            "Preguntas al corredor",
            "Confianza y lagunas",
        ),
        "homologacion-proveedores": (
            "Resumen y recomendación preliminar",
            "Identidad y datos registrales",
            "Solvencia económica",
            "Sanciones y listas restrictivas",
            "Historial en contratación pública",
            "Reputación y litigios",
            "ESG y cumplimiento",
            "Banderas rojas",
            "Confianza y lagunas",
        ),
    }
)

# Skills that only analyze legal persons: a target with a DNI/NIE is refused before any model
# call, and the model may close with this single-section report instead of the template
# (pre-suscripción: the EU AI Act treats insurance assessment of natural persons as high risk).
COMPANIES_ONLY: frozenset[str] = frozenset({"pre-suscripcion-riesgos"})
NOT_APPLICABLE_SECTION = "Análisis no procedente"


class UnknownSkillError(ValueError):
    pass


def check_skill(skill: str) -> str:
    if skill not in SKILL_TOOLS:
        raise UnknownSkillError(f"Unknown skill: {skill!r}")
    return skill


class McpResolver(Protocol):
    def available(self, ref: McpRef) -> bool: ...
    def resolve(self, ref: McpRef) -> BaseTool: ...


def tools_for_subagent(skill: str, subagent: str) -> tuple[ToolRef, ...]:
    return SKILL_TOOLS[check_skill(skill)].get(subagent, ())


def mcp_refs(skill: str) -> set[McpRef]:
    return {
        ref
        for refs in SKILL_TOOLS[check_skill(skill)].values()
        for ref in refs
        if isinstance(ref, McpRef)
    }


def missing_mcp(skill: str, mcp: McpResolver | None) -> list[McpRef]:
    """MCP tools the skill needs that this process cannot offer (fail closed: no run)."""
    return sorted(
        (r for r in mcp_refs(skill) if mcp is None or not mcp.available(r)),
        key=lambda r: (r.server, r.tool),
    )


def resolve_tools(skill: str, subagent: str, mcp: McpResolver | None) -> list[BaseTool]:
    tools: list[BaseTool] = []
    for ref in tools_for_subagent(skill, subagent):
        if isinstance(ref, McpRef):
            if mcp is None:
                raise McpUnavailableError(f"{ref.server}.{ref.tool}")
            tools.append(mcp.resolve(ref))
        else:
            tools.append(ref)
    return tools


def source_guide(skill: str) -> str:
    """The skill's source guidance, for the prompts of the research subagents."""
    return (SKILLS_DIR / check_skill(skill) / "fuentes.md").read_text("utf-8")


def skill_files(skill: str) -> dict[str, str]:
    """Virtual path -> text of every file of the skill, for the StateBackend."""
    root = SKILLS_DIR / check_skill(skill)
    files: dict[str, str] = {}
    for path in sorted(root.rglob("*.md")):
        rel = path.relative_to(SKILLS_DIR).as_posix()
        files[f"/skills/{rel}"] = path.read_text("utf-8")
    if f"/skills/{skill}/SKILL.md" not in files:
        raise UnknownSkillError(f"Skill {skill!r} has no SKILL.md")
    return files
