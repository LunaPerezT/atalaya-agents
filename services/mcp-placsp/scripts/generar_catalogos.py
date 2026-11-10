"""Regenerate data/cpv.tsv and data/nuts_es.tsv from the official CODICE genericode lists.

Usage (offline, files downloaded beforehand):
    uv run python scripts/generar_catalogos.py CPV2008-2.04.gc NUTS-2021.gc

Sources: https://contrataciondelestado.es/codice/cl/2.04/CPV2008-2.04.gc and
https://contrataciondelestado.es/codice/cl/2.08/NUTS-2021.gc. Origen de los datos: Ministerio
de Hacienda (reuse under Ley 37/2007).
"""

from __future__ import annotations

import sys
from pathlib import Path

from defusedxml import ElementTree

DATA = Path(__file__).resolve().parents[1] / "src" / "atalaya_mcp_placsp" / "data"


def rows(path: Path) -> list[dict[str, str]]:
    root = ElementTree.parse(path, forbid_dtd=True).getroot()
    out: list[dict[str, str]] = []
    for row in root.iter("Row"):
        values: dict[str, str] = {}
        for value in row.iter("Value"):
            simple = value.find("SimpleValue")
            if simple is not None and simple.text:
                values[value.get("ColumnRef", "")] = " ".join(simple.text.split())
        out.append(values)
    return out


def main() -> None:
    cpv_path, nuts_path = (Path(p) for p in sys.argv[1:3])
    cpv = sorted((r["code"], r["nombre"]) for r in rows(cpv_path) if r.get("nombre"))
    (DATA / "cpv.tsv").write_text(
        "".join(f"{code}\t{name}\n" for code, name in cpv), encoding="utf-8", newline="\n"
    )
    nuts = sorted(
        (r["code"], r["nombre"])
        for r in rows(nuts_path)
        if r.get("code", "").startswith("ES") and r.get("nombre")
    )
    (DATA / "nuts_es.tsv").write_text(
        "".join(f"{code}\t{name}\n" for code, name in nuts), encoding="utf-8", newline="\n"
    )
    print(f"cpv: {len(cpv)} · nuts ES: {len(nuts)}")


if __name__ == "__main__":
    main()
