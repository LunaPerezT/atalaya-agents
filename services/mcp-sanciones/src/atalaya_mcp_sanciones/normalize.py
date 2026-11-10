"""Name normalization for sanctions screening (Latin script, multilingual legal forms)."""

from __future__ import annotations

import re
import unicodedata

# Legal forms and filler words in the languages that dominate the lists. Removing them avoids
# matches on "LLC" or "TRADING COMPANY" alone.
_STOP = frozenset(
    {
        "SA", "SL", "SLU", "SAU", "SAS", "SARL", "SRL", "SPA", "AG", "GMBH", "KG", "BV", "NV",
        "LLC", "LLP", "LP", "LTD", "LIMITED", "INC", "INCORPORATED", "CO", "COMPANY", "CORP",
        "CORPORATION", "PLC", "JSC", "PJSC", "OJSC", "CJSC", "OAO", "ZAO", "PAO", "AO", "OOO",
        "TOO", "FZE", "FZCO", "FZ", "DMCC", "SDN", "BHD", "PTE", "PVT", "PTY", "LIABILITY",
        "JOINT", "STOCK", "OPEN", "CLOSED", "PUBLIC", "PRIVATE", "SOCIEDAD", "ANONIMA",
        "LIMITADA", "THE", "OF", "AND", "DE", "DEL", "LA", "EL", "Y", "E", "AL",
    }
)  # fmt: skip


def strip_accents(text: str) -> str:
    decomposed = unicodedata.normalize("NFKD", text)
    return "".join(c for c in decomposed if not unicodedata.combining(c))


def tokens(name: str) -> list[str]:
    text = strip_accents(name).upper().replace(".", "").replace("&", " AND ")
    raw = re.sub(r"[^A-Z0-9]+", " ", text).split()
    return [t for t in raw if t not in _STOP]


def normalize(name: str) -> str:
    return " ".join(tokens(name))


def clean_identifier(value: str) -> str:
    return re.sub(r"[^A-Z0-9]", "", strip_accents(value).upper())
