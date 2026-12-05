"""Model comparison for unattended runs (evals.comparar): the same examples on several model
pairs, under a total spending cap. One failure never stops the rest, and every outcome is written
as it happens, so a run cut short still leaves a table.
"""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from atalaya_agent.core.providers import ModelRef
from atalaya_agent.tools.registry import mcp_refs

INDEX_FILES = {
    "placsp": ("abiertas.sqlite", "adjudicaciones.sqlite"),
    "sanciones": ("sanciones.sqlite",),
}


def missing_indices(skills: Iterable[str], data_dirs: Mapping[str, Path | None]) -> list[str]:
    """MCP servers without their index on disk. The tools then only answer errors, and the run
    still ends in a report: it looks complete, but it says nothing about the skill's real data."""
    servers = {ref.server for skill in skills for ref in mcp_refs(skill)}
    return sorted(
        server
        for server in servers
        if (folder := data_dirs.get(server)) is None
        or not all((folder / name).is_file() for name in INDEX_FILES[server])
    )


@dataclass(frozen=True)
class Candidate:
    coordinator: ModelRef
    workers: ModelRef

    @property
    def name(self) -> str:
        if self.coordinator == self.workers:
            return self.coordinator.label
        return f"{self.coordinator.label} + {self.workers.label}"

    @property
    def providers(self) -> set[str]:
        return {self.coordinator.provider, self.workers.provider}


@dataclass(frozen=True)
class Outcome:
    candidate: str
    example_id: str
    status: str
    error_code: str | None
    duration_s: float
    cost_usd: float
    tokens: int
    scores: Mapping[str, float | None]
    # Redacted run events, for the admin panel. Empty if a canary or a key reached them.
    events: Sequence[Mapping[str, Any]] = ()
    # What each evaluator said: without it a low score cannot be reviewed afterwards.
    comments: Mapping[str, str] = field(default_factory=dict)


Runner = Callable[[Candidate, Any], Awaitable[Outcome]]


def load_catalog(path: Path) -> dict[str, ModelRef]:
    """`id` → model, same fields as `public.model_catalog`."""
    rows = json.loads(path.read_text("utf-8"))
    return {
        f"{row['provider']}/{row['model']}": ModelRef(
            row["provider"],
            row["model"],
            row["label"],
            row["price_in"],
            row["price_out"],
            row.get("effort"),
        )
        for row in rows
    }


def parse_candidates(spec: str, catalog: Mapping[str, ModelRef]) -> list[Candidate]:
    """`a,b+c`: `a` in both roles, then `b` coordinating with `c` as subagents."""
    candidates = []
    for item in filter(None, (part.strip() for part in spec.split(","))):
        coordinator, _, workers = item.partition("+")
        for model_id in (coordinator, workers or coordinator):
            if model_id not in catalog:
                raise ValueError(f"unknown model: {model_id}")
        candidates.append(Candidate(catalog[coordinator], catalog[workers or coordinator]))
    return candidates


def _size(value: Any) -> int:
    return len(json.dumps(value, ensure_ascii=False).encode())


def split_report(event: Mapping[str, Any], limit: int, first_seq: int) -> list[dict[str, Any]]:
    """The panel leaves out any event near the 32 KB body limit (SEC-23), and a long report is
    one. Sections beyond `limit` move to `report.part` events; promover-evaluaciones.sql joins
    them again."""
    payload = dict(event["payload"])
    groups: list[list[Any]] = [[]]
    room = limit - _size({**event, "payload": {**payload, "sections": []}})
    used = 0
    for section in payload["sections"]:
        size = _size(section)
        if groups[-1] and used + size > room:
            groups.append([])
            room, used = limit - 200, 0
        groups[-1].append(section)
        used += size
    parts = [
        {
            "seq": first_seq + i,
            "ts": event["ts"],
            "type": "report.part",
            "visibility": event["visibility"],
            "payload": {"sections": sections},
        }
        for i, sections in enumerate(groups[1:])
    ]
    return [{**event, "payload": {**payload, "sections": groups[0]}}, *parts]


def failed_outcome(candidate: Candidate, example_id: str, exc: Exception) -> Outcome:
    return Outcome(candidate.name, example_id, "harness_error", type(exc).__name__, 0.0, 0.0, 0, {})


async def run_matrix(
    candidates: Sequence[Candidate],
    examples: Sequence[Any],
    run_one: Runner,
    *,
    budget_usd: float,
    on_outcome: Callable[[Outcome], None] | None = None,
) -> tuple[list[Outcome], int]:
    """Example by example, so a spent budget still compares every model on the same companies.
    The cap is checked between runs: the last one can exceed it by one run's own cost cap.
    Returns the outcomes and how many runs were skipped."""
    outcomes: list[Outcome] = []
    spent = 0.0
    total = len(candidates) * len(examples)
    for example in examples:
        for candidate in candidates:
            if spent >= budget_usd:
                return outcomes, total - len(outcomes)
            try:
                outcome = await run_one(candidate, example)
            except Exception as exc:  # noqa: BLE001 - one failure must not end the night
                outcome = failed_outcome(candidate, str(getattr(example, "id", "?")), exc)
            spent += outcome.cost_usd
            outcomes.append(outcome)
            if on_outcome is not None:
                on_outcome(outcome)
    return outcomes, 0


def _mean(values: Sequence[float]) -> float | None:
    return sum(values) / len(values) if values else None


def _score(outcomes: Sequence[Outcome], key: str) -> float | None:
    return _mean([v for o in outcomes if (v := o.scores.get(key)) is not None])


def summarize(outcomes: Sequence[Outcome]) -> list[dict[str, Any]]:
    rows = []
    for name in dict.fromkeys(o.candidate for o in outcomes):
        own = [o for o in outcomes if o.candidate == name]
        done = [o for o in own if o.status == "completed"]
        rows.append(
            {
                "candidate": name,
                "runs": len(own),
                "completed": len(done),
                "duration_s": _mean([o.duration_s for o in done]),
                "cost_usd": sum(o.cost_usd for o in own),
                "citations": _score(done, "citas_validas"),
                "coverage": _score(done, "cobertura_plantilla"),
                "errors": sorted(
                    {o.error_code or o.status for o in own if o.status != "completed"}
                ),
            }
        )
    return rows


def _number(value: float | None, pattern: str) -> str:
    return "—" if value is None else format(value, pattern)


def table(rows: Sequence[Mapping[str, Any]]) -> str:
    lines = [
        "| Modelos | Completadas | Duración media | Coste | Citas válidas | Plantilla | Errores |",
        "|---|---|---|---|---|---|---|",
    ]
    for r in rows:
        lines.append(
            f"| {r['candidate']} | {r['completed']}/{r['runs']} "
            f"| {_number(r['duration_s'], '.0f')} s | {r['cost_usd']:.3f} USD "
            f"| {_number(r['citations'], '.2f')} | {_number(r['coverage'], '.2f')} "
            f"| {', '.join(r['errors']) or '—'} |"
        )
    return "\n".join(lines)
