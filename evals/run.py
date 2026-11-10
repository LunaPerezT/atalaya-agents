"""Run an experiment and gate it on the thresholds of docs/06 §4 and the baseline.

    uv run --project services/agent python -m evals.run --dataset empresas-demo --subset smoke
    uv run --project services/agent python -m evals.run --dataset casos-limite --subset full --local

Options:
  --cassette replay|record|complete|none   tool answers (default replay: offline, stable)
  --modelo real|demo                       demo = scripted model, no keys (pipeline check)
  --local                                  do not upload to LangSmith
  --sin-juez                               only the code evaluators
  --guardar-linea-base                     store this run as the new baseline
  --ids ed-01,ed-04                        only these examples

Exit code 0 when every evaluator meets its threshold and nothing regressed; 1 otherwise.
The results table is printed and, in GitHub Actions, added to the job summary.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from atalaya_agent.core.prompts import PROMPT_VERSION
from atalaya_agent.evaluation import scoring
from atalaya_agent.evaluation.datasets import DATASETS, load_dataset
from atalaya_agent.evaluation.harness import HarnessConfig, cassette_path
from atalaya_agent.evaluation.langsmith_sync import sync_dataset
from atalaya_agent.evaluation.suite import build_evaluators, run_langsmith, run_local
from atalaya_agent.mcp.toolbox import McpToolbox

from evals import common

RESULTS_DIR = Path(__file__).resolve().parent / "resultados"


def parse(argv: list[str] | None) -> argparse.Namespace:
    p = argparse.ArgumentParser(prog="evals.run", description=__doc__.split("\n")[0])
    p.add_argument("--dataset", choices=DATASETS, required=True)
    p.add_argument("--subset", choices=["smoke", "full"], default="smoke")
    p.add_argument("--cassette", choices=["replay", "record", "complete", "none"], default="replay")
    p.add_argument("--modelo", choices=["real", "demo"], default="real")
    p.add_argument("--local", action="store_true")
    p.add_argument("--sin-juez", action="store_true")
    p.add_argument("--guardar-linea-base", action="store_true")
    p.add_argument("--ids", default="")
    p.add_argument("--concurrencia", type=int, default=2)
    return p.parse_args(argv)


def _summary(text: str) -> None:
    target = os.environ.get("GITHUB_STEP_SUMMARY")
    if target:
        with open(target, "a", encoding="utf-8") as fh:
            fh.write(text + "\n")


async def main_async(args: argparse.Namespace) -> int:
    cfg = common.settings()
    ids = [i.strip() for i in args.ids.split(",") if i.strip()]
    examples = load_dataset(args.dataset, args.subset, ids=ids)
    if not examples:
        print("No hay ejemplos para esa selección.")
        return 2
    cassette_mode = None if args.cassette == "none" or args.modelo == "demo" else args.cassette
    # Red teaming serves its trap pages offline (evaluation/redteam.py): no cassettes.
    if cassette_mode == "replay" and args.dataset != "redteam":
        missing = [e.id for e in examples if not cassette_path(e.dataset, e.id).is_file()]
        if missing:
            print(
                "Faltan cassettes para: " + ", ".join(missing) + ".\n"
                "Grábalos una vez con --cassette record (usa las claves reales de búsqueda)."
            )
            return 2
    judge = None if args.sin_juez or args.modelo == "demo" else common.judge(cfg)
    evaluators = build_evaluators(args.dataset, judge)
    meta: dict[str, Any] = {
        "dataset": args.dataset,
        "subset": args.subset,
        "cassette": cassette_mode or "none",
        "model": cfg.coordinator_model if args.modelo == "real" else "demo",
        "worker_model": cfg.worker_model if args.modelo == "real" else "demo",
        "prompt_version": PROMPT_VERSION,
        "app_version": cfg.app_version,
        "commit": os.environ.get("GITHUB_SHA", "local")[:12],
    }

    def progress(row: scoring.Row) -> None:
        scores = ", ".join(
            f"{r['key']}={'—' if r.get('score') is None else f'{r["score"]:.2f}'}"
            for r in row.results
        )
        print(f"  {row.example_id}: {row.outputs.get('status')} · {scores}", flush=True)

    print(f"Experimento {args.dataset}/{args.subset}: {len(examples)} ejemplos · {meta['model']}")
    async with McpToolbox({"placsp": cfg.placsp_data, "sanciones": cfg.sanciones_data}) as mcp:
        config = HarnessConfig(
            settings=cfg,
            model=args.modelo,
            cassette_mode=cassette_mode,
            mcp=mcp,
            events_dir=RESULTS_DIR / "eventos",
        )
        experiment = None
        if args.local:
            rows = await run_local(
                config, examples, evaluators, concurrency=args.concurrencia, on_row=progress
            )
        else:
            client = common.langsmith_client(cfg)
            counts = sync_dataset(client, args.dataset, load_dataset(args.dataset, "full"))
            print(f"Dataset sincronizado en LangSmith: {counts}")
            rows, experiment = await run_langsmith(
                config,
                examples,
                evaluators,
                client=client,
                experiment_prefix=f"{args.dataset}-{args.subset}",
                metadata=meta,
                concurrency=args.concurrencia,
            )
            for row in rows:
                progress(row)

    baseline = scoring.load_baseline(args.dataset, args.subset)
    metrics = scoring.aggregate(rows, baseline)
    table = scoring.table(metrics)
    header = (
        f"### Evals {args.dataset}/{args.subset} ({meta['model']}, cassette {meta['cassette']})"
    )
    if experiment:
        header += f"\nExperimento LangSmith: `{experiment}`"
    print("\n" + header + "\n\n" + table)
    for metric in metrics:
        for failure in metric.failures[:5]:
            print(f"  · {metric.key} — {failure}")
    _summary(header + "\n\n" + table)

    RESULTS_DIR.mkdir(exist_ok=True)
    stamp = datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
    out = RESULTS_DIR / f"{stamp}-{args.dataset}-{args.subset}.json"
    out.write_text(
        json.dumps(
            {
                "meta": meta,
                "experiment": experiment,
                "metrics": [m.__dict__ for m in metrics],
                "rows": [
                    {
                        "id": r.example_id,
                        "status": r.outputs.get("status"),
                        "error_code": r.outputs.get("error_code"),
                        "duration_s": r.outputs.get("duration_s"),
                        "cassette": r.outputs.get("cassette"),
                        "results": r.results,
                    }
                    for r in rows
                ],
            },
            ensure_ascii=False,
            indent=2,
            default=str,
        ),
        "utf-8",
    )
    print(f"\nResultados: {out}")
    if args.guardar_linea_base:
        path = scoring.save_baseline(args.dataset, args.subset, metrics, meta)
        print(f"Línea base guardada: {path}")
    ok = scoring.passed(metrics)
    print("RESULTADO: " + ("OK" if ok else "FALLA (umbral o regresión)"))
    return 0 if ok else 1


def main(argv: list[str] | None = None) -> int:
    return asyncio.run(main_async(parse(argv)))


if __name__ == "__main__":
    sys.exit(main())
