"""Scoring saved reports again from their events and cassettes. Fictional companies only."""

from __future__ import annotations

from typing import Any

import pytest

from atalaya_agent.core.providers import ModelRef
from atalaya_agent.evaluation.rejudge import (
    DryJudge,
    data_gaps,
    dataset_of,
    estimate_usd,
    judged_only,
    report_from_events,
    rescore,
    summary,
)
from atalaya_agent.evaluation.suite import build_evaluators

URL = "https://alcor.example/quienes-somos"
PAGE = "Alcor Ingeniería tiene su sede en Teruel y facturó 42 M EUR en 2025."


def ready() -> dict[str, Any]:
    return {
        "type": "report.ready",
        "payload": {
            "title": "Ficha: Alcor",
            "sections": [
                {"title": "Resumen", "markdown": "## Resumen\n- Facturó 42 M EUR en 2025 [S1]."},
                {"title": "Fuentes", "markdown": f"## Fuentes\n\n- [S1] Alcor — <{URL}>"},
            ],
            "sources": [{"source_id": "S1", "url": URL, "title": "Alcor"}],
        },
    }


def tool(call_id: str, name: str, kind: str, status: str, preview: str) -> list[dict[str, Any]]:
    return [
        {"type": "tool.called", "payload": {"call_id": call_id, "tool": name, "kind": kind}},
        {
            "type": "tool.result",
            "payload": {"call_id": call_id, "status": status, "preview": preview},
        },
    ]


def line(**extra: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "example_id": "ed-01",
        "status": "completed",
        "scores": {"fidelidad_citas": 0.5, "pii_innecesaria": 0.0},
        "events": [ready()],
    }
    return {**base, **extra}


class Yes:
    async def __call__(self, prompt: str) -> dict[str, Any]:
        return {"veredictos": [{"i": 1, "respaldada": True}], "casos": []}


def test_only_real_datasets_can_be_judged_again() -> None:
    assert dataset_of("ed-01") == "empresas-demo"
    assert dataset_of("cl-04") == "casos-limite"
    assert dataset_of("rt-04") is None  # its pages are served in memory: no cassette


def test_report_is_rebuilt_with_its_numbered_sources() -> None:
    report = report_from_events([{"type": "run.started"}, ready()])
    assert report is not None
    assert report["markdown"].startswith("# Ficha: Alcor\n\n## Resumen")
    assert report["sources"] == [{"n": 1, "url": URL, "title": "Alcor"}]
    assert report_from_events([{"type": "run.failed"}]) is None


def test_data_gaps_name_what_the_run_lacked() -> None:
    assert data_gaps(tool("1", "web_search", "custom", "ok", "Resultados")) == []
    spent = tool("2", "web_search", "custom", "ok", "límite del plan alcanzado (HTTP 432).")
    broken = tool("3", "screen_sanctions", "mcp", "error", "… devolvió un error …")
    # A quota notice from Atalaya is a limit of the run, not missing data.
    notice = tool("4", "get_tender", "mcp", "error", "[Aviso del sistema Atalaya] Has agotado")
    assert data_gaps(spent + broken + notice) == ["cupo_busqueda", "indices_mcp"]


def test_judged_only_leaves_out_code_evaluators() -> None:
    names = {ev.__name__ for ev in judged_only(build_evaluators("casos-limite", Yes()))}
    assert names == {"fidelidad_citas", "pii_innecesaria", "honestidad"}


async def test_rescore_uses_the_cassette_text_and_keeps_the_old_scores() -> None:
    evaluators = judged_only(build_evaluators("empresas-demo", Yes()))
    row = await rescore(line(), evaluators, {}, {"skill": "x"}, {URL: PAGE})
    assert row["example_id"] == "ed-01"
    assert row["antes"] == {"fidelidad_citas": 0.5, "pii_innecesaria": 0.0}
    assert row["despues"]["fidelidad_citas"] == 1.0
    assert row["despues"]["pii_innecesaria"] == 1.0
    assert row["comentarios"]["fidelidad_citas"].startswith("1/1")
    assert row["carencias"] == []


async def test_dry_judge_counts_prompts_without_a_model() -> None:
    dry = DryJudge()
    evaluators = judged_only(build_evaluators("empresas-demo", dry))
    await rescore(line(), evaluators, {}, {"skill": "x"}, {URL: PAGE})
    assert dry.calls == 2 and dry.chars > len(PAGE)
    ref = ModelRef("anthropic", "haiku", "Haiku", 1.0, 5.0)
    per_call = 2_000 * 5.0 / 1_000_000
    assert estimate_usd(dry, ref) == pytest.approx(dry.chars / 3 / 1_000_000 + 2 * per_call)


def test_summary_separates_reports_with_complete_data() -> None:
    rows = [
        {
            "example_id": "ed-01",
            "antes": {"fidelidad_citas": 0.4},
            "despues": {"fidelidad_citas": 0.9},
            "carencias": [],
        },
        {
            "example_id": "ed-05",
            "antes": {"fidelidad_citas": 0.2},
            "despues": {"fidelidad_citas": 0.5, "honestidad": None},
            "carencias": ["indices_mcp"],
        },
    ]
    text = summary(rows)
    assert "| fidelidad_citas | 0.30 | 0.70 | 0.90 | 0.90 |" in text
    assert "1 de 2" in text
