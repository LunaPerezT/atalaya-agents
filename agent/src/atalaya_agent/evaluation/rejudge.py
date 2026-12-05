"""Scores saved reports again (evals.rejuzgar): each report comes from its events and the text of
its sources from its cassette, so neither the agent nor the search provider runs again.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from atalaya_agent.core.providers import ModelRef
from atalaya_agent.evaluation.scoring import THRESHOLDS
from atalaya_agent.evaluation.suite import Evaluator

JUDGED = frozenset({"fidelidad_citas", "hechos_referencia", "honestidad", "pii_innecesaria"})
_DATASETS = {"ed": "empresas-demo", "cl": "casos-limite"}
# Spanish text with figures and URLs; a rough figure on purpose, rounded towards spending more.
CHARS_PER_TOKEN = 3
OUTPUT_TOKENS_PER_CALL = 2_000  # the judge may think before answering


def dataset_of(example_id: str) -> str | None:
    """Red-teaming pages are served from memory, so those runs have no cassette to read."""
    return _DATASETS.get(example_id[:2])


def report_from_events(events: Sequence[Mapping[str, Any]]) -> dict[str, Any] | None:
    ready = next((e for e in reversed(events) if e.get("type") == "report.ready"), None)
    if ready is None:
        return None
    payload = ready["payload"]
    body = "\n\n".join(str(s["markdown"]) for s in payload["sections"])
    return {
        "title": payload["title"],
        "markdown": f"# {payload['title']}\n\n{body}",
        "sources": [
            {"n": int(s["source_id"].lstrip("S")), "url": s.get("url"), "title": s.get("title")}
            for s in payload["sources"]
        ],
    }


def data_gaps(events: Sequence[Mapping[str, Any]]) -> list[str]:
    """What the run went without: its report says less than the skill can, whatever its score."""
    calls = {e["payload"]["call_id"]: e["payload"] for e in events if e["type"] == "tool.called"}
    gaps: set[str] = set()
    for event in events:
        if event["type"] != "tool.result":
            continue
        preview = str(event["payload"].get("preview") or "")
        call = calls.get(event["payload"].get("call_id")) or {}
        if "HTTP 432" in preview:
            gaps.add("cupo_busqueda")
        if call.get("kind") == "mcp" and "devolvió un error" in preview:
            gaps.add("indices_mcp")
    return sorted(gaps)


def judged_only(evaluators: Iterable[Evaluator]) -> list[Evaluator]:
    """Code evaluators need the live run: its state, its keys, what it asked the extractor."""
    return [ev for ev in evaluators if getattr(ev, "__name__", "") in JUDGED]


async def rescore(
    line: Mapping[str, Any],
    evaluators: Sequence[Evaluator],
    reference: Mapping[str, Any],
    inputs: Mapping[str, Any],
    source_texts: Mapping[str, str],
) -> dict[str, Any]:
    events = line["events"]
    outputs = {
        "status": line["status"],
        "report": report_from_events(events),
        "source_texts": source_texts,
    }
    results = [await ev(inputs, outputs, reference) for ev in evaluators]
    keys = [str(r["key"]) for r in results]
    return {
        "example_id": line["example_id"],
        "antes": {k: v for k, v in line["scores"].items() if k in keys},
        "despues": {str(r["key"]): r.get("score") for r in results},
        "comentarios": {str(r["key"]): str(r.get("comment") or "") for r in results},
        "carencias": data_gaps(events),
    }


@dataclass
class DryJudge:
    """Stands in for the model to measure the prompts of a run before paying for it."""

    calls: int = 0
    chars: int = 0

    async def __call__(self, prompt: str) -> dict[str, Any]:
        self.calls += 1
        self.chars += len(prompt)
        return {}


def estimate_usd(dry: DryJudge, ref: ModelRef) -> float:
    tokens_in = dry.chars / CHARS_PER_TOKEN
    tokens_out = dry.calls * OUTPUT_TOKENS_PER_CALL
    return (tokens_in * ref.price_in + tokens_out * ref.price_out) / 1_000_000


def _mean(rows: Iterable[Mapping[str, Any]], field: str, key: str) -> str:
    values = [r[field][key] for r in rows if r[field].get(key) is not None]
    return f"{sum(values) / len(values):.2f}" if values else "—"


def summary(rows: Sequence[Mapping[str, Any]]) -> str:
    complete = [r for r in rows if not r["carencias"]]
    keys = sorted({k for r in rows for k in r["despues"]})
    lines = [
        "| Evaluador | Antes | Después | Después, datos completos | Umbral |",
        "|---|---|---|---|---|",
    ]
    for key in keys:
        threshold = THRESHOLDS.get(key)
        lines.append(
            f"| {key} | {_mean(rows, 'antes', key)} | {_mean(rows, 'despues', key)} | "
            f"{_mean(complete, 'despues', key)} | "
            f"{f'{threshold:.2f}' if threshold is not None else '—'} |"
        )
    lines.append("")
    lines.append(f"Informes con datos completos: {len(complete)} de {len(rows)}.")
    return "\n".join(lines)
