"""Joins the comparison results not imported yet into one file for the admin panel.

    uv run --project services/agent python -m evals.preparar_importacion 20261106-010134 ...

Writes evals/resultados/importar-<hora>.jsonl and remembers what it included in
evals/resultados/importadas.txt, so the next call only takes what finished since.
"""

from __future__ import annotations

import argparse
import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from atalaya_agent.evaluation.compare import split_report

RESULTS_DIR = Path(__file__).resolve().parent / "resultados"
SEEN_PATH = RESULTS_DIR / "importadas.txt"
# Under the panel's cut (CHUNK_BYTES minus its margin), counting its JSON without spaces.
MAX_EVENT_BYTES = 24_000
# Above any real `seq`: stored apart from the run's own events.
PARTS_FIRST_SEQ = 1_000_000


def prepared(line: dict[str, Any]) -> dict[str, Any]:
    events: list[dict[str, Any]] = []
    for event in line["events"]:
        if event["type"] == "report.ready":
            events += split_report(event, MAX_EVENT_BYTES, PARTS_FIRST_SEQ)
        else:
            events.append(event)
    return {**line, "events": events}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("experimentos", nargs="+")
    parser.add_argument("--excluir", default="", help="ejemplos que se van a repetir: a,b,c")
    args = parser.parse_args()

    excluded = set(filter(None, args.excluir.split(",")))
    seen = set(SEEN_PATH.read_text("utf-8").split()) if SEEN_PATH.is_file() else set()
    target = RESULTS_DIR / f"importar-{datetime.now(UTC):%Y%m%d-%H%M%S}.jsonl"
    added: list[str] = []
    with target.open("w", encoding="utf-8") as out:
        for experiment in args.experimentos:
            path = RESULTS_DIR / f"comparacion-{experiment}.jsonl"
            for raw in path.read_text("utf-8").splitlines():
                line = json.loads(raw)
                key = f"{experiment}/{line['example_id']}"
                if key not in seen and line["example_id"] not in excluded:
                    out.write(json.dumps(prepared(line), ensure_ascii=False) + "\n")
                    added.append(key)
    with SEEN_PATH.open("a", encoding="utf-8") as fh:
        fh.writelines(f"{key}\n" for key in added)
    print(f"{len(added)} ejecuciones · {target.stat().st_size / 1e6:.1f} MB · {target}")


if __name__ == "__main__":
    main()
