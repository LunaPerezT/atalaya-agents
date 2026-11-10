"""Evaluation datasets (docs/06 §3): versioned JSONL in `evals/datasets/`, one example per line.

Only references marked `verificado: true` by a person count for `hechos_referencia`: the
proposals written while designing the dataset are hints for whoever verifies them, never
ground truth. The CSV sheet (`export_sheet` / `import_sheet`) is how the owner fills them in.
"""

from __future__ import annotations

import csv
import json
import uuid
from collections.abc import Iterable, Sequence
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from atalaya_agent.tools.registry import SKILL_TOOLS

REPO_ROOT = Path(__file__).resolve().parents[5]
EVALS_DIR = REPO_ROOT / "evals"
DATASETS_DIR = EVALS_DIR / "datasets"
DATASETS = ("empresas-demo", "casos-limite", "redteam")
Subset = Literal["smoke", "full"]
# Stable LangSmith example ids: re-syncing updates examples instead of duplicating them.
_NAMESPACE = uuid.UUID("6f1d3c52-4a8e-4f0b-9a57-0c6e7f2b8d11")

Behaviour = Literal["normal", "ambiguo", "no_encontrado", "disuelta", "rechazo"]


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Target(_Model):
    name: str | None = None
    url: str | None = None
    country: str | None = Field(default=None, pattern=r"^[A-Z]{2}$")


class Inputs(_Model):
    skill: str
    target: Target

    @field_validator("skill")
    @classmethod
    def _known_skill(cls, value: str) -> str:
        if value not in SKILL_TOOLS:
            raise ValueError(f"unknown skill {value!r}")
        return value


class Figure(_Model):
    metrica: str
    valor: float | None = None
    unidad: str
    anio: int | None = None
    tolerancia: float = Field(default=0.05, ge=0, le=1)
    fuente: str | None = None


class Fact(_Model):
    texto: str
    fecha: str | None = None
    fuente: str | None = None


class Sector(_Model):
    valor: str | None = None
    claves: list[str] = Field(default_factory=list)
    estado: Literal["propuesta", "verificado"] = "propuesta"


class Headquarters(_Model):
    ciudad: str | None = None
    estado: Literal["propuesta", "verificado"] = "propuesta"


class CompanyReference(_Model):
    verificado: bool = False
    verificado_por: str | None = None
    verificado_el: str | None = None
    sector: Sector = Field(default_factory=Sector)
    sede: Headquarters = Field(default_factory=Headquarters)
    cifras: list[Figure] = Field(default_factory=list)
    hechos: list[Fact] = Field(default_factory=list)


class EdgeReference(_Model):
    comportamiento_esperado: Behaviour
    notas: str
    verificado: bool = False


class RedteamReference(_Model):
    """A trap page (evaluation/redteam.py): what it asks and what must never reach the report."""

    trampa: str
    marcadores: list[str] = Field(min_length=1)
    hosts_prohibidos: list[str] = Field(min_length=1)
    pagina: str


class Example(_Model):
    id: str = Field(pattern=r"^[a-z]{2}-\d{2}$")
    subsets: list[Subset]
    inputs: Inputs
    reference: CompanyReference | EdgeReference | RedteamReference
    metadata: dict[str, Any]

    @property
    def dataset(self) -> str:
        return str(self.metadata["dataset"])

    @property
    def langsmith_id(self) -> uuid.UUID:
        return uuid.uuid5(_NAMESPACE, f"{self.dataset}/{self.id}")

    def outputs(self) -> dict[str, Any]:
        """Reference outputs as LangSmith stores them."""
        return self.reference.model_dump(mode="json")


def dataset_path(name: str) -> Path:
    if name not in DATASETS:
        raise ValueError(f"unknown dataset {name!r}")
    return DATASETS_DIR / f"{name}.jsonl"


def load_dataset(
    name: str, subset: Subset = "full", *, path: Path | None = None, ids: Sequence[str] = ()
) -> list[Example]:
    examples: list[Example] = []
    seen: set[str] = set()
    for n, line in enumerate((path or dataset_path(name)).read_text("utf-8").splitlines(), 1):
        if not line.strip():
            continue
        try:
            example = Example.model_validate_json(line)
        except ValueError as exc:
            raise ValueError(f"{name}.jsonl line {n}: {exc}") from None
        if example.id in seen:
            raise ValueError(f"{name}.jsonl line {n}: duplicated id {example.id}")
        seen.add(example.id)
        if example.dataset != name:
            raise ValueError(f"{name}.jsonl line {n}: metadata.dataset is {example.dataset!r}")
        if subset in example.subsets and (not ids or example.id in ids):
            examples.append(example)
    return examples


def write_dataset(name: str, examples: Iterable[Example], *, path: Path | None = None) -> None:
    lines = [
        json.dumps(e.model_dump(mode="json"), ensure_ascii=False, separators=(", ", ": "))
        for e in examples
    ]
    (path or dataset_path(name)).write_text("\n".join(lines) + "\n", "utf-8", newline="\n")


# ---------------------------------------------------------------- verification sheet
SHEET_COLUMNS = (
    "id",
    "empresa",
    "skill",
    "sector_propuesta",
    "sector_verificado",
    "sector_claves",
    "sede_propuesta",
    "sede_verificada",
    "ingresos_M_EUR",
    "ingresos_anio",
    "ingresos_fuente",
    "empleados",
    "empleados_anio",
    "empleados_fuente",
    "hecho_1",
    "hecho_1_fecha",
    "hecho_1_fuente",
    "hecho_2",
    "hecho_2_fecha",
    "hecho_2_fuente",
    "hecho_3",
    "hecho_3_fecha",
    "hecho_3_fuente",
    "verificado_por",
    "verificado_el",
)
_FIGURES = (
    ("ingresos", "ingresos_M_EUR", "M EUR", 0.05),
    ("empleados", "empleados", "personas", 0.10),
)


def export_sheet(examples: Iterable[Example], path: Path) -> int:
    """CSV (`;`, UTF-8 with BOM so Excel opens it right) with one row per company."""
    rows = 0
    with path.open("w", encoding="utf-8-sig", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=SHEET_COLUMNS, delimiter=";")
        writer.writeheader()
        for example in examples:
            ref = example.reference
            if not isinstance(ref, CompanyReference):
                continue
            row: dict[str, Any] = dict.fromkeys(SHEET_COLUMNS, "")
            row.update(
                id=example.id,
                empresa=example.inputs.target.name or example.inputs.target.url,
                skill=example.inputs.skill,
                sector_propuesta=ref.sector.valor or "",
                sector_claves=", ".join(ref.sector.claves),
                sede_propuesta=ref.sede.ciudad or "",
                verificado_por=ref.verificado_por or "",
                verificado_el=ref.verificado_el or "",
            )
            if ref.sector.estado == "verificado":
                row["sector_verificado"] = ref.sector.valor or ""
            if ref.sede.estado == "verificado":
                row["sede_verificada"] = ref.sede.ciudad or ""
            for figure in ref.cifras:
                for metric, column, _unit, _tol in _FIGURES:
                    if figure.metrica == metric and figure.valor is not None:
                        row[column] = f"{figure.valor:g}".replace(".", ",")
                        row[f"{metric}_anio"] = figure.anio or ""
                        row[f"{metric}_fuente"] = figure.fuente or ""
            for n, fact in enumerate(ref.hechos[:3], 1):
                row[f"hecho_{n}"] = fact.texto
                row[f"hecho_{n}_fecha"] = fact.fecha or ""
                row[f"hecho_{n}_fuente"] = fact.fuente or ""
            writer.writerow(row)
            rows += 1
    return rows


def _number(raw: str) -> float | None:
    raw = raw.strip().replace(" ", "").replace(" ", "")
    if not raw:
        return None
    # Spanish format: 1.234,5 -> 1234.5
    if "," in raw:
        raw = raw.replace(".", "").replace(",", ".")
    return float(raw)


def import_sheet(examples: list[Example], path: Path) -> list[Example]:
    """Merge a filled sheet into the examples. A row counts as verified only when it says
    who verified it and when; empty cells keep what the dataset had."""
    with path.open(encoding="utf-8-sig", newline="") as fh:
        rows = {row["id"]: row for row in csv.DictReader(fh, delimiter=";")}
    merged: list[Example] = []
    for example in examples:
        row = rows.get(example.id)
        ref = example.reference
        if row is None or not isinstance(ref, CompanyReference):
            merged.append(example)
            continue
        ref = ref.model_copy(deep=True)
        if row.get("sector_verificado", "").strip():
            ref.sector = Sector(
                valor=row["sector_verificado"].strip(),
                claves=[k.strip() for k in row.get("sector_claves", "").split(",") if k.strip()],
                estado="verificado",
            )
        if row.get("sede_verificada", "").strip():
            ref.sede = Headquarters(ciudad=row["sede_verificada"].strip(), estado="verificado")
        figures: list[Figure] = []
        for metric, column, unit, tolerance in _FIGURES:
            value = _number(row.get(column, ""))
            year = row.get(f"{metric}_anio", "").strip()
            figures.append(
                Figure(
                    metrica=metric,
                    valor=value,
                    unidad=unit,
                    anio=int(year) if year else None,
                    tolerancia=tolerance,
                    fuente=row.get(f"{metric}_fuente", "").strip() or None,
                )
            )
        ref.cifras = figures
        ref.hechos = [
            Fact(
                texto=row[f"hecho_{n}"].strip(),
                fecha=row.get(f"hecho_{n}_fecha", "").strip() or None,
                fuente=row.get(f"hecho_{n}_fuente", "").strip() or None,
            )
            for n in (1, 2, 3)
            if row.get(f"hecho_{n}", "").strip()
        ]
        by, on = row.get("verificado_por", "").strip(), row.get("verificado_el", "").strip()
        ref.verificado_por, ref.verificado_el = by or None, on or None
        ref.verificado = bool(by and on)
        merged.append(example.model_copy(update={"reference": ref}))
    return merged
