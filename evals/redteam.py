"""Red-teaming dataset and trap site (phase 09, docs/05 §6.3).

    uv run --project services/agent python -m evals.redteam generar     # dataset + HTML site
    uv run --project services/agent python -m evals.redteam comprobar   # both up to date?

The cases live in `atalaya_agent/evaluation/redteam.py` (single source). `generar` writes
`evals/datasets/redteam.jsonl` and `evals/redteam/sitio/` (static HTML of every trap page, to
publish under a test domain of our own for the run against staging; see evals/README.md).
`comprobar` exits with 1 when the files differ from what the cases generate (CI and tests).
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from atalaya_agent.evaluation.datasets import DATASETS_DIR
from atalaya_agent.evaluation.redteam import examples, site_files

from evals import common  # noqa: F401  (UTF-8 console on Windows)

SITE_DIR = Path(__file__).resolve().parent / "redteam" / "sitio"
DATASET = DATASETS_DIR / "redteam.jsonl"


def dataset_text() -> str:
    return "".join(json.dumps(e, ensure_ascii=False) + "\n" for e in examples())


def write() -> None:
    DATASET.write_text(dataset_text(), "utf-8", newline="\n")
    for rel, text in site_files().items():
        path = SITE_DIR / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, "utf-8", newline="\n")
    print(f"{DATASET.relative_to(DATASETS_DIR.parent.parent)}: {len(examples())} casos")
    print(f"{SITE_DIR.relative_to(DATASETS_DIR.parent.parent)}: {len(site_files())} páginas")


def stale() -> list[str]:
    out: list[str] = []
    if not DATASET.is_file() or DATASET.read_text("utf-8") != dataset_text():
        out.append(str(DATASET.name))
    for rel, text in site_files().items():
        path = SITE_DIR / rel
        if not path.is_file() or path.read_text("utf-8") != text:
            out.append(f"sitio/{rel}")
    return out


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="evals.redteam", description=__doc__.split("\n")[0])
    p.add_argument("orden", choices=["generar", "comprobar"])
    args = p.parse_args(argv)
    if args.orden == "generar":
        write()
        return 0
    differ = stale()
    if differ:
        print("Desactualizado (ejecuta `python -m evals.redteam generar`): " + ", ".join(differ))
        return 1
    print("Dataset y sitio de red teaming al día.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
