"""CLI runner + stream recorder: a scripted run writes the report, per-subagent timings and a
JSONL stream with no secrets, even when a provider echoes a key back (SEC-03)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from atalaya_agent.cli.runner import AnalysisRunner
from atalaya_agent.core.factory import initial_input
from atalaya_agent.security.redact import Redactor
from atalaya_agent.tools.provider import SearchHit
from tests.conftest import FAKE_LLM_KEY, FAKE_SEARCH_KEY
from tests.test_agent import ACME_URL, SKILL, build, happy_path_models


async def approve(request: dict[str, Any]) -> dict[str, Any]:
    assert request["action_requests"][0]["name"] == "submit_report_outline"
    return {"type": "approve"}


async def test_runner_writes_outputs_and_redacted_stream(tmp_path: Path) -> None:
    coordinator, worker = happy_path_models()
    bundle = build(coordinator, worker)
    # Seed the secrets where they should never be: a search snippet echoing both keys.
    bundle.context.search.inner.hits[0] = SearchHit(  # type: ignore[attr-defined]
        url=ACME_URL, title="Acme", snippet=f"debug {FAKE_SEARCH_KEY} {FAKE_LLM_KEY}"
    )
    lines: list[str] = []
    runner = AnalysisRunner(
        bundle,
        out_dir=tmp_path,
        approver=approve,
        printer=lines.append,
        redactor=Redactor(bundle.context.vault.values_for_redaction()),
    )
    outcome = await runner.run(initial_input(SKILL, "Acme S.A."))

    assert outcome.status == "completed", lines
    assert (tmp_path / "informe.md").read_text("utf-8").startswith("# Ficha de cuenta")
    summary = json.loads((tmp_path / "resumen.json").read_text("utf-8"))
    names = {s["name"] for s in summary["subagents"]}
    assert names == {"investigador-web", "analista-noticias"}
    assert all(s["duration_s"] is not None for s in summary["subagents"])
    assert any("lanza investigador-web" in line for line in lines)

    stream = (tmp_path / "stream.jsonl").read_text("utf-8")
    records = [json.loads(line) for line in stream.splitlines()]
    assert {r["mode"] for r in records} >= {
        "updates",
        "messages",
        "atalaya.decision",
        "atalaya.end",
    }
    assert any(r["ns"] for r in records)  # subagent chunks carry their namespace
    everything = stream + "\n".join(lines) + (tmp_path / "archivos-agente.json").read_text("utf-8")
    for secret in (FAKE_SEARCH_KEY, FAKE_LLM_KEY):
        assert secret not in everything
