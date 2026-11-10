"""Verification sheet of `empresas-demo` (CSV for Excel, `;` separated).

    uv run --project services/agent python -m evals.hoja exportar   # -> evals/hojas/*.csv
    uv run --project services/agent python -m evals.hoja importar   # CSV -> empresas-demo.jsonl

A row counts as verified only when `verificado_por` and `verificado_el` are filled in.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from atalaya_agent.evaluation.datasets import (
    export_sheet,
    import_sheet,
    load_dataset,
    write_dataset,
)

SHEET = Path(__file__).resolve().parent / "hojas" / "empresas-demo.csv"


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="evals.hoja")
    p.add_argument("accion", choices=["exportar", "importar"])
    p.add_argument("--hoja", type=Path, default=SHEET)
    args = p.parse_args(argv)
    examples = load_dataset("empresas-demo", "full")
    if args.accion == "exportar":
        args.hoja.parent.mkdir(parents=True, exist_ok=True)
        print(f"{export_sheet(examples, args.hoja)} filas -> {args.hoja}")
        return 0
    merged = import_sheet(examples, args.hoja)
    write_dataset("empresas-demo", merged)
    done = sum(1 for e in merged if getattr(e.reference, "verificado", False))
    print(f"empresas-demo.jsonl actualizado: {done}/{len(merged)} empresas verificadas")
    return 0


if __name__ == "__main__":
    sys.exit(main())
