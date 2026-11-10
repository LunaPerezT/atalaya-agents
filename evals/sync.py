"""Upload the JSONL datasets to LangSmith.

uv run --project services/agent python -m evals.sync [--dataset empresas-demo]
"""

from __future__ import annotations

import argparse
import sys

from atalaya_agent.evaluation.datasets import DATASETS, load_dataset
from atalaya_agent.evaluation.langsmith_sync import sync_dataset

from evals import common


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="evals.sync")
    p.add_argument("--dataset", choices=DATASETS, action="append")
    args = p.parse_args(argv)
    client = common.langsmith_client(common.settings())
    for name in args.dataset or DATASETS:
        counts = sync_dataset(client, name, load_dataset(name, "full"))
        print(f"{name}: {counts}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
