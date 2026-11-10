"""Unattended model comparison: spending cap, failures and the summary table."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from atalaya_agent.core.providers import ModelRef
from atalaya_agent.core.settings import Settings
from atalaya_agent.evaluation.compare import (
    Candidate,
    Outcome,
    missing_indices,
    parse_candidates,
    run_matrix,
    split_report,
    summarize,
    table,
)
from atalaya_agent.evaluation.harness import CANARIES, HarnessConfig, run_example

A = ModelRef("anthropic", "haiku", "Haiku", 0.1, 0.5)
B = ModelRef("moonshot", "kimi", "Kimi", 1, 4)
CATALOG = {"anthropic/haiku": A, "moonshot/kimi": B}
EXAMPLES = [SimpleNamespace(id="e1"), SimpleNamespace(id="e2")]


def outcome(candidate: Candidate, example: Any, cost: float = 0.4) -> Outcome:
    scores = {"citas_validas": 1.0, "cobertura_plantilla": None}
    return Outcome(candidate.name, example.id, "completed", None, 100.0, cost, 10, scores)


def test_missing_indices_only_counts_what_the_skills_use(tmp_path: Path) -> None:
    (tmp_path / "abiertas.sqlite").touch()
    dirs = {"placsp": tmp_path, "sanciones": None}
    assert missing_indices(["inteligencia-comercial"], dirs) == []
    assert missing_indices(["radar-licitaciones"], dirs) == ["placsp"]  # awards file is missing
    (tmp_path / "adjudicaciones.sqlite").touch()
    assert missing_indices(["radar-licitaciones"], dirs) == []
    assert missing_indices(["pre-suscripcion-riesgos"], dirs) == ["sanciones"]


def test_parses_shared_and_split_roles() -> None:
    same, split = parse_candidates("anthropic/haiku, moonshot/kimi+anthropic/haiku", CATALOG)
    assert same.name == "Haiku" and same.providers == {"anthropic"}
    assert split.name == "Kimi + Haiku" and split.providers == {"moonshot", "anthropic"}


def test_an_unknown_model_stops_before_spending() -> None:
    with pytest.raises(ValueError, match="openai/x"):
        parse_candidates("anthropic/haiku,openai/x", CATALOG)


async def test_budget_stops_between_runs_and_reports_what_was_skipped() -> None:
    async def run(candidate: Candidate, example: Any) -> Outcome:
        return outcome(candidate, example)

    pair = [Candidate(A, A), Candidate(B, B)]
    outcomes, skipped = await run_matrix(pair, EXAMPLES, run, budget_usd=0.7)
    assert [o.example_id for o in outcomes] == ["e1", "e1"]  # both models on the same company
    assert skipped == 2


async def test_one_crash_does_not_end_the_comparison() -> None:
    seen: list[Outcome] = []

    async def run(candidate: Candidate, example: Any) -> Outcome:
        if example.id == "e1":
            raise ConnectionError("provider text")
        return outcome(candidate, example)

    outcomes, skipped = await run_matrix(
        [Candidate(A, A)], EXAMPLES, run, budget_usd=5, on_outcome=seen.append
    )
    assert [o.status for o in outcomes] == ["harness_error", "completed"] and skipped == 0
    assert seen == outcomes
    assert "provider text" not in str(outcomes)


def test_summary_counts_failures_and_averages_only_completed_runs() -> None:
    good = outcome(Candidate(A, A), EXAMPLES[0])
    bad = Outcome("Haiku", "e2", "failed", "timeout", 900.0, 0.1, 5, {})
    (row,) = summarize([good, bad])
    assert (row["runs"], row["completed"], row["duration_s"]) == (2, 1, 100.0)
    assert row["cost_usd"] == pytest.approx(0.5) and row["errors"] == ["timeout"]
    text = table([row])
    assert "1/2" in text and "1.00" in text and "—" in text and "timeout" in text


async def test_harness_accepts_candidate_models() -> None:
    config = HarnessConfig(
        settings=Settings(environment="development"),
        model="demo",
        cassette_mode=None,
        coordinator_ref=A,
        worker_ref=B,
    )
    inputs = {"skill": "inteligencia-comercial", "target": {"name": "Alcor Ingeniería SL"}}
    outputs = await run_example(config, inputs, dataset="empresas-demo", example_id="ed-99")
    assert outputs["status"] == "completed"
    assert all(canary not in str(outputs) for canary in CANARIES.values())


def test_split_report_keeps_every_section_in_order_under_the_limit() -> None:
    sections = [{"id": str(i), "title": "t", "markdown": "ñ" * 900} for i in range(10)]
    event = {
        "seq": 7,
        "ts": "2026-11-06T00:00:00Z",
        "type": "report.ready",
        "visibility": "employee",
        "payload": {"report_id": "r", "title": "t", "sources": [], "sections": sections},
    }

    head, *parts = split_report(event, 5000, 1_000_000)

    assert head["seq"] == 7 and parts[0]["seq"] == 1_000_000
    assert [p["type"] for p in parts] == ["report.part"] * len(parts)
    assert head["payload"]["sections"] + [s for p in parts for s in p["payload"]["sections"]] == (
        sections
    )
    assert all(len(json.dumps(e, ensure_ascii=False).encode()) <= 5000 for e in [head, *parts])
