"""CPV 2008 and Spanish NUTS 2021 catalogs bundled with the package (official CODICE lists)."""

from __future__ import annotations

from functools import cache
from importlib.resources import files

from atalaya_mcp_placsp.normalize import normalize_text


def _load(name: str) -> dict[str, str]:
    text = files("atalaya_mcp_placsp").joinpath("data", name).read_text("utf-8")
    pairs = (line.split("\t", 1) for line in text.splitlines() if "\t" in line)
    return {code: label for code, label in pairs}


@cache
def cpv_catalog() -> dict[str, str]:
    return _load("cpv.tsv")


@cache
def nuts_catalog() -> dict[str, str]:
    return _load("nuts_es.tsv")


def cpv_label(code: str) -> str | None:
    return cpv_catalog().get(code)


def cpv_prefix(code: str) -> str:
    """'72300000' -> '723': trailing zeros are the CPV hierarchy (min. division, 2 digits)."""
    stripped = code.rstrip("0")
    return stripped if len(stripped) >= 2 else code[:2]


def search_cpv(text: str, limit: int) -> list[tuple[str, str]]:
    catalog = cpv_catalog()
    query = text.strip()
    if query.isdigit():
        hits = [(c, label) for c, label in catalog.items() if c.startswith(query)]
    else:
        tokens = [t for t in normalize_text(query).split() if len(t) > 2]
        if not tokens:
            return []
        hits = [
            (c, label)
            for c, label in catalog.items()
            if all(t in normalize_text(label) for t in tokens)
        ]
    # General codes first (more trailing zeros), then by code.
    hits.sort(key=lambda h: (len(h[0].rstrip("0")), h[0]))
    return hits[:limit]


def resolve_region(value: str) -> str | None:
    """A NUTS code from the catalog, or a region/province name matched exactly."""
    catalog = nuts_catalog()
    upper = value.strip().upper()
    if upper in catalog:
        return upper
    wanted = normalize_text(value)
    matches = [c for c, label in catalog.items() if normalize_text(label) == wanted]
    return min(matches, key=len) if matches else None
