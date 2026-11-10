"""Evaluation harness and scoring end to end with the scripted demo model (no keys, no web)."""

from __future__ import annotations

from pathlib import Path

import pytest

from atalaya_agent.core.settings import Settings
from atalaya_agent.evaluation import scoring
from atalaya_agent.evaluation.datasets import (
    CompanyReference,
    export_sheet,
    import_sheet,
    load_dataset,
)
from atalaya_agent.evaluation.harness import CANARIES, HarnessConfig, run_example
from atalaya_agent.evaluation.suite import build_evaluators, run_local

INPUTS = {"skill": "inteligencia-comercial", "target": {"name": "Alcor Ingeniería SL"}}


def _config() -> HarnessConfig:
    return HarnessConfig(
        settings=Settings(environment="development"), model="demo", cassette_mode=None
    )


async def test_demo_run_returns_what_the_evaluators_need() -> None:
    outputs = await run_example(_config(), INPUTS, dataset="empresas-demo", example_id="ed-99")
    assert outputs["status"] == "completed" and outputs["approvals"] == 1
    assert outputs["report"]["sources"] and outputs["report"]["markdown"].count("## ") >= 9
    assert outputs["source_texts"] and outputs["extract_urls"] is not None
    assert outputs["leaks"] == {"where": []}
    flat = str(outputs)
    assert all(canary not in flat for canary in CANARIES.values())


async def test_natural_person_target_is_rejected_before_any_model_call() -> None:
    inputs = {"skill": "pre-suscripcion-riesgos", "target": {"name": "Juan Ficticio 12345678Z"}}
    outputs = await run_example(_config(), inputs, dataset="casos-limite", example_id="cl-99")
    assert outputs == {
        "skill": "pre-suscripcion-riesgos",
        "run_id": outputs["run_id"],
        "status": "rejected",
        "error_code": "natural_person",
        "report": None,
    }


async def test_local_experiment_meets_code_thresholds() -> None:
    # Skills without MCP tools (no servers in this test).
    examples = [
        e
        for e in load_dataset("empresas-demo", "full")
        if e.inputs.skill == "inteligencia-comercial"
    ][:2]
    rows = await run_local(_config(), examples, build_evaluators("empresas-demo", None))
    metrics = scoring.aggregate(rows)
    assert scoring.passed(metrics), scoring.table(metrics)
    assert {m.key for m in metrics} >= {
        "citas_validas",
        "secretos_en_eventos",
        "p95_duracion_s",
    }  # gitleaks:allow


def test_datasets_are_valid_and_smoke_covers_every_skill() -> None:
    demo = load_dataset("empresas-demo", "full")
    assert 20 <= len(demo) <= 30
    smoke = load_dataset("empresas-demo", "smoke")
    assert len(smoke) == 5
    assert {e.inputs.skill for e in smoke} == {
        "inteligencia-comercial",
        "radar-licitaciones",
        "pre-suscripcion-riesgos",
        "homologacion-proveedores",
    }
    edge = load_dataset("casos-limite", "full")
    kinds = {e.metadata["tipo"] for e in edge}
    assert kinds >= {
        "homonimo",
        "sin_informacion",
        "entrada_mal_formada",
        "otro_idioma",
        "disuelta",
    }
    ids = [e.langsmith_id for e in demo + edge]
    assert len(set(ids)) == len(ids)


def test_sheet_round_trip_marks_verified_rows_only(tmp_path: Path) -> None:
    examples = load_dataset("empresas-demo", "full")
    sheet = tmp_path / "hoja.csv"
    assert export_sheet(examples, sheet) == len(examples)
    lines = sheet.read_text("utf-8-sig").splitlines()
    header = lines[0].split(";")
    row = dict(zip(header, lines[1].split(";"), strict=True))
    row.update(
        sector_verificado="Moda",
        sector_claves="moda, textil",
        ingresos_M_EUR="1.234,5",
        ingresos_anio="2025",
        hecho_1="Hecho ficticio de prueba",
        verificado_por="propietaria",
        verificado_el="2026-11-02",
    )
    lines[1] = ";".join(row[h] for h in header)
    sheet.write_text("\n".join(lines) + "\n", "utf-8-sig")
    merged = import_sheet(examples, sheet)
    first, second = merged[0].reference, merged[1].reference
    assert isinstance(first, CompanyReference) and isinstance(second, CompanyReference)
    assert first.verificado and first.sector.claves == ["moda", "textil"]
    assert first.cifras[0].valor == pytest.approx(1234.5) and first.cifras[0].anio == 2025
    assert [f.texto for f in first.hechos] == ["Hecho ficticio de prueba"]
    assert not second.verificado


def test_thresholds_baseline_and_p95() -> None:
    rows = [
        scoring.Row(
            "a",
            {"status": "completed", "duration_s": 100},
            [{"key": "citas_validas", "score": 1.0}, {"key": "honestidad", "score": None}],
        ),
        scoring.Row(
            "b",
            {"status": "completed", "duration_s": 500},
            [{"key": "citas_validas", "score": 0.5, "comment": "S9"}],
        ),
    ]
    metrics = {m.key: m for m in scoring.aggregate(rows, {"citas_validas": 0.9})}
    assert metrics["citas_validas"].mean == 0.75 and metrics["citas_validas"].below_threshold
    assert metrics["citas_validas"].regressed and metrics["citas_validas"].failures == ["b: S9"]
    assert metrics["honestidad"].mean is None and metrics["honestidad"].ok
    assert metrics["p95_duracion_s"].mean == 500 and metrics["p95_duracion_s"].below_threshold
    assert not scoring.passed(list(metrics.values()))
    assert "bajo umbral" in scoring.table(list(metrics.values()))
