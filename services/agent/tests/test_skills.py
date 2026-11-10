"""Phase 07 skills: files and templates in sync with the registry, per-skill tool allowlists,
companies-only rule (SEC-41) and the "not applicable" report."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import pytest
from langchain_core.tools import BaseTool, StructuredTool
from langgraph.checkpoint.memory import InMemorySaver

from atalaya_agent.core.factory import NaturalPersonTargetError, build_agent, initial_input
from atalaya_agent.core.limits import RunLimits
from atalaya_agent.core.settings import Settings
from atalaya_agent.mcp.toolbox import McpRef, McpUnavailableError
from atalaya_agent.security.persons import contains_person_id
from atalaya_agent.subagents.specs import SUBAGENT_NAMES, build_subagents
from atalaya_agent.tools.registry import (
    COMPANIES_ONLY,
    NOT_APPLICABLE_SECTION,
    REQUIRED_SECTIONS,
    SKILL_TOOLS,
    SKILLS_DIR,
    mcp_refs,
    resolve_tools,
    skill_files,
    source_guide,
)
from atalaya_agent.tools.report import ReportRejectedError, validate_and_render
from atalaya_agent.tools.sources import make_source
from tests.scripted import scripted
from tests.test_agent import provider, vault

NEW_SKILLS = ("radar-licitaciones", "pre-suscripcion-riesgos", "homologacion-proveedores")


def _template_sections(skill: str) -> list[str]:
    text = (SKILLS_DIR / skill / "plantilla-informe.md").read_text("utf-8")
    first_block = text.split("```markdown", 1)[1].split("```", 1)[0]
    return re.findall(r"^## (.+?)\s*$", first_block, re.MULTILINE)


@pytest.mark.parametrize("skill", sorted(SKILL_TOOLS))
def test_skill_files_match_registry(skill: str) -> None:
    files = skill_files(skill)
    head = files[f"/skills/{skill}/SKILL.md"]
    assert re.search(rf"^name: {re.escape(skill)}$", head, re.MULTILINE)
    for name in ("fuentes.md", "plantilla-informe.md"):
        assert f"/skills/{skill}/{name}" in files
        assert f"/skills/{skill}/{name}" in head  # SKILL.md points to it
    assert _template_sections(skill) == list(REQUIRED_SECTIONS[skill])


def test_not_applicable_variant_is_documented() -> None:
    text = (SKILLS_DIR / "pre-suscripcion-riesgos" / "plantilla-informe.md").read_text("utf-8")
    assert f"## {NOT_APPLICABLE_SECTION}" in text.split("## Variante", 1)[1]
    assert {"pre-suscripcion-riesgos"} == COMPANIES_ONLY


EXPECTED_MCP = {
    "inteligencia-comercial": set(),
    "radar-licitaciones": {
        ("placsp", "cpv_lookup"),
        ("placsp", "search_open_tenders"),
        ("placsp", "get_tender"),
        ("placsp", "search_awards"),
    },
    "pre-suscripcion-riesgos": {("sanciones", "screen_sanctions")},
    "homologacion-proveedores": {("sanciones", "screen_sanctions"), ("placsp", "search_awards")},
}


@pytest.mark.parametrize("skill", sorted(EXPECTED_MCP))
def test_mcp_allowlist_per_skill(skill: str) -> None:
    assert {(r.server, r.tool) for r in mcp_refs(skill)} == EXPECTED_MCP[skill]
    for subagent, refs in SKILL_TOOLS[skill].items():
        if subagent != "especialista-sector":
            assert not [r for r in refs if isinstance(r, McpRef)], subagent
    names = {getattr(r, "name", None) for r in SKILL_TOOLS[skill]["verificador"]}
    assert names == {"fetch_page"}  # the cited-only variant keeps the public name


def test_commercial_intelligence_grants_official_records_only_to_the_financial_analyst() -> None:
    granted = {
        subagent
        for subagent, refs in SKILL_TOOLS["inteligencia-comercial"].items()
        if "search_official_records" in {getattr(r, "name", None) for r in refs}
    }
    assert granted == {"analista-financiero"}


@pytest.mark.parametrize("skill", sorted(SKILL_TOOLS))
def test_source_guide_reaches_research_subagents_only(skill: str) -> None:
    subagents = build_subagents(
        skill=skill,
        worker_model=scripted([]),
        strong_model=scripted([]),
        limits=RunLimits.guest(),
        middleware_for=lambda _: [],
        tools_for=lambda _: [],
        source_guide=source_guide(skill),
    )
    guide = source_guide(skill).strip()
    with_guide = {s["name"] for s in subagents if guide in s["system_prompt"]}
    assert with_guide == set(SUBAGENT_NAMES) - {"verificador"}


def _stub(name: str) -> BaseTool:
    return StructuredTool.from_function(
        func=lambda **_: "ok", name=name, description=f"stub {name}",
        args_schema={"type": "object", "properties": {}},
    )  # fmt: skip


class _Resolver:
    def available(self, ref: McpRef) -> bool:
        return True

    def resolve(self, ref: McpRef) -> BaseTool:
        return _stub(ref.tool)


@pytest.mark.parametrize("skill", NEW_SKILLS)
def test_new_skills_build_with_a_safe_catalog(skill: str) -> None:
    bundle = build_agent(
        skill,
        "guest",
        vault(),
        RunLimits.guest(),
        settings=Settings(),
        search=provider(),
        coordinator_model=scripted([]),
        worker_model=scripted([]),
        checkpointer=InMemorySaver(),
        mcp=_Resolver(),
    )
    assert bundle.skill == skill
    tools = {t.name for t in resolve_tools(skill, "especialista-sector", _Resolver())}
    assert {r.tool for r in mcp_refs(skill)} <= tools


@pytest.mark.parametrize("skill", ("radar-licitaciones", "homologacion-proveedores"))
def test_skill_needing_mcp_does_not_build_without_it(skill: str) -> None:
    with pytest.raises(McpUnavailableError):
        build_agent(
            skill,
            "guest",
            vault(),
            RunLimits.guest(),
            settings=Settings(),
            search=provider(),
            coordinator_model=scripted([]),
            worker_model=scripted([]),
        )


# ------------------------------------------------------------------ companies only (SEC-41)
@pytest.mark.parametrize(
    "text", ["Juan Ficticio 12345678Z", "X1234567L", "12.345.678-Z", "y-1234567-z autónomo"]
)
def test_person_ids_are_detected(text: str) -> None:
    assert contains_person_id(text)


@pytest.mark.parametrize("text", ["Brezo Analítica S.L.", "B99000010", "ISO 9001", "Plan 2026"])
def test_company_names_are_not_person_ids(text: str) -> None:
    assert not contains_person_id(text)


def test_pre_suscripcion_refuses_person_ids_before_any_model_call() -> None:
    with pytest.raises(NaturalPersonTargetError):
        initial_input("pre-suscripcion-riesgos", "Persona Ficticia 12345678Z")
    initial_input("pre-suscripcion-riesgos", "Brezo Analítica S.L.")  # a company is fine


def _sources() -> dict[str, Any]:
    record = make_source(url="https://brezo.example/", title="Brezo", kind="page", content="x")
    return {record["id"]: record}


def test_not_applicable_report_is_accepted_only_as_the_whole_report() -> None:
    required = REQUIRED_SECTIONS["pre-suscripcion-riesgos"]
    alt = (NOT_APPLICABLE_SECTION,)
    text = (
        "# Pre-suscripción de riesgos: análisis no procedente\n\n"
        f"## {NOT_APPLICABLE_SECTION}\nEste caso de uso solo cubre empresas (personas "
        "jurídicas); no se analizan personas físicas.\n"
    )
    final, numbered = validate_and_render(
        title="t", markdown=text, sources={}, required_sections=required, alternative_sections=alt
    )
    assert numbered == [] and "## Fuentes" not in final
    with pytest.raises(ReportRejectedError):  # other skills have no alternative
        validate_and_render(title="t", markdown=text, sources={}, required_sections=required)
    mixed = text + "\n## Resumen para el suscriptor\nAlgo.\n"
    with pytest.raises(ReportRejectedError, match="faltan secciones"):
        validate_and_render(
            title="t", markdown=mixed, sources={}, required_sections=required,
            alternative_sections=alt,
        )  # fmt: skip
    with pytest.raises(ReportRejectedError, match="inexistentes"):
        validate_and_render(
            title="t", markdown=text + " [S0000beef]", sources=_sources(),
            required_sections=required, alternative_sections=alt,
        )  # fmt: skip


def test_gateway_catalog_marks_as_implemented_exactly_the_shipped_skills() -> None:
    """GET /api/skills only offers what this image can run (apps/gateway/src/lib/skills.ts)."""
    root = Path(__file__).parents[3]
    skills_ts = root / "apps" / "gateway" / "src" / "lib" / "skills.ts"
    if not skills_ts.is_file():
        # Python-only export of the monorepo (scripts/exportar-repo-python.ps1).
        pytest.skip("gateway sources not in this repository (contract checked in the monorepo)")
    catalog = skills_ts.read_text("utf-8")
    implemented = re.findall(
        r'id: "([a-z0-9-]+)",(?:(?!\n  \{).)*?implemented: true', catalog, re.S
    )
    shipped = sorted(
        p.parent.name for p in (root / "services" / "agent" / "skills").glob("*/SKILL.md")
    )
    assert sorted(implemented) == shipped


# Fase 01 recordings: prototype section titles from before the inteligencia-comercial template,
# and the E2E tests of the SPA depend on them (nublo is the malicious-content fixture). Pending:
# re-record brezo with the template when real recordings replace the fictional ones.
_PROTOTYPE_FIXTURES = {"inteligencia-comercial-brezo", "inteligencia-comercial-nublo-malicioso"}


@pytest.mark.parametrize(
    "fixture",
    sorted(
        p
        for p in (Path(__file__).parents[3] / "packages" / "events" / "fixtures" / "runs").glob(
            "*.jsonl"
        )
        if p.stem not in _PROTOTYPE_FIXTURES
    ),
    ids=lambda p: p.stem,
)
def test_replay_fixtures_follow_the_skill_contract(fixture: Path) -> None:
    """The recorded runs shown in the SPA respect what the agent enforces for each skill."""
    import json

    from atalaya_agent.mcp.config import PINNED
    from atalaya_agent.tools.registry import REQUIRED_SECTIONS

    events = [json.loads(line) for line in fixture.read_text("utf-8").splitlines() if line]
    skill = next(e["payload"]["skill"] for e in events if e["type"] == "run.started")
    report = next(e["payload"] for e in events if e["type"] == "report.ready")
    assert [s["title"] for s in report["sections"]] == list(REQUIRED_SECTIONS[skill])

    known = {s["source_id"] for s in report["sources"]}
    cited = {
        ref for s in report["sections"] for ref in re.findall(r"\[([A-Z]\d+)\]", s["markdown"])
    }
    assert cited <= known

    for e in events:
        p = e["payload"]
        if e["type"] == "tool.called" and p.get("kind") == "mcp" and p.get("server") in PINNED:
            assert p["tool"] in PINNED[p["server"]], p["tool"]
