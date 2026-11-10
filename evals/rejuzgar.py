"""Score saved reports again with the current judge, without running the agent or the search.

    uv run --project services/agent python -m evals.rejuzgar --estimar
    uv run --project services/agent python -m evals.rejuzgar --tope-usd 1

--estimar needs no key and spends nothing. Otherwise a dry pass measures the prompts first, and the
command stops if the estimate goes over --tope-usd. Only ANTHROPIC_API_KEY (or the key of the judge
in --juez) is used. Results: evals/resultados/rejuzgado-*.
"""

from __future__ import annotations

import argparse
import asyncio
import json
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any

from atalaya_agent.evaluation.cassette import ToolCassette
from atalaya_agent.evaluation.compare import load_catalog
from atalaya_agent.evaluation.datasets import load_dataset
from atalaya_agent.evaluation.harness import cassette_path
from atalaya_agent.evaluation.judges import Judge
from atalaya_agent.evaluation.rejudge import (
    DryJudge,
    dataset_of,
    estimate_usd,
    judged_only,
    report_from_events,
    rescore,
    summary,
)
from atalaya_agent.evaluation.suite import build_evaluators

from evals import common
from evals.comparar import EVALS_DIR, RESULTS_DIR, build_judge, provider_keys

EXPERIMENTS = "20261106-010139,20261106-012755,20261106-010144"


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--experimentos", default=EXPERIMENTS, help="sellos separados por comas")
    p.add_argument("--juez", default="anthropic/claude-haiku-5-5", help="modelo del catálogo")
    p.add_argument("--ids", default="", help="solo estos ejemplos, separados por comas")
    p.add_argument("--tope-usd", type=float, default=1.0)
    p.add_argument("--estimar", action="store_true", help="solo calcula el coste, sin gastar")
    return p.parse_args()


def load_lines(stamps: str, ids: set[str]) -> list[dict[str, Any]]:
    """Finished reports of the runs that have a cassette; the latest one of each example wins."""
    latest: dict[str, dict[str, Any]] = {}
    for stamp in (s.strip() for s in stamps.split(",") if s.strip()):
        path = RESULTS_DIR / f"comparacion-{stamp}.jsonl"
        for raw in path.read_text("utf-8").splitlines():
            line = json.loads(raw)
            example_id = line["example_id"]
            if ids and example_id not in ids:
                continue
            if dataset_of(example_id) is None or report_from_events(line["events"]) is None:
                continue
            latest[example_id] = line
    return list(latest.values())


async def score_all(lines: list[dict[str, Any]], judge: Judge, log: Any = None) -> list[Any]:
    rows: list[dict[str, Any]] = []
    for line in lines:
        example_id = line["example_id"]
        dataset = str(dataset_of(example_id))
        path = cassette_path(dataset, example_id)
        if not path.is_file():
            print(f"  {example_id}: sin casete, se omite")
            continue
        example = load_dataset(dataset, "full", ids=[example_id])[0]
        inputs: Mapping[str, Any] = example.inputs.model_dump(mode="json")
        evaluators = judged_only(build_evaluators(dataset, judge))
        texts = ToolCassette(path, "replay").source_texts
        row = await rescore(line, evaluators, example.outputs(), inputs, texts)
        rows.append(row)
        if log is not None:
            log.write(json.dumps(row, ensure_ascii=False) + "\n")
            log.flush()
            print(f"  {example_id}: {row['despues']}", flush=True)
    return rows


async def main_async(args: argparse.Namespace) -> int:
    catalog = load_catalog(EVALS_DIR / "modelos.json")
    ref = catalog.get(args.juez)
    if ref is None:
        print(f"El juez {args.juez} no está en el catálogo.")
        return 2
    ids = {i.strip() for i in args.ids.split(",") if i.strip()}
    lines = load_lines(args.experimentos, ids)
    if not lines:
        print("No hay informes que rejuzgar.")
        return 2

    dry = DryJudge()
    await score_all(lines, dry)
    cost = estimate_usd(dry, ref)
    print(f"{len(lines)} informes, {dry.calls} llamadas al juez, unos {cost:.2f} USD ({ref.label})")
    if args.estimar:
        return 0
    if cost > args.tope_usd:
        print(f"La estimación supera el tope de {args.tope_usd} USD: no se ejecuta.")
        return 2

    cfg = common.settings()
    keys = provider_keys()
    if ref.provider not in keys:
        print(f"Sin clave de {ref.provider} para el juez.")
        return 2
    stamp = datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
    with (RESULTS_DIR / f"rejuzgado-{stamp}.jsonl").open("a", encoding="utf-8") as log:
        rows = await score_all(lines, build_judge(ref, cfg, keys), log)
    text = summary(rows)
    summary_path = RESULTS_DIR / f"rejuzgado-{stamp}.md"
    summary_path.write_text(text + "\n", "utf-8")
    print("\n" + text + f"\n\nResultados: {summary_path}")
    return 0


def main() -> None:
    raise SystemExit(asyncio.run(main_async(parse_args())))


if __name__ == "__main__":
    main()
