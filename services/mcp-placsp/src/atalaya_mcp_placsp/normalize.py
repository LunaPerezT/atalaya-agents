"""Company names and Spanish tax ids (NIF).

Only legal persons are exposed by this server (SEC-41): a natural-person NIF (DNI/NIE) is never
stored or accepted as a query.
"""

from __future__ import annotations

import re
import unicodedata
from typing import Literal

NifKind = Literal["company", "person", "other"]

_DNI_LETTERS = "TRWAGMYFPDXBNJZSQVHLCKE"
_CIF_LETTERS = "JABCDEFGHI"
_CIF = re.compile(r"^([ABCDEFGHJNPQRSUVW])(\d{7})([0-9A-J])$")
_DNI = re.compile(r"^(\d{8})([A-Z])$")
_NIE = re.compile(r"^([XYZ])(\d{7})([A-Z])$")
_KLM = re.compile(r"^[KLM]\d{7}[A-Z]$")
# Legal forms and filler words dropped when comparing names.
_LEGAL_FORMS = frozenset(
    {
        "SA", "SL", "SLU", "SAU", "SLL", "SAL", "SLP", "SC", "SCOOP", "COOP", "AIE", "SRL",
        "SOCIEDAD", "ANONIMA", "LIMITADA", "UNIPERSONAL", "LABORAL", "COOPERATIVA",
        "PROFESIONAL", "RESPONSABILIDAD", "DE", "DEL", "LA", "EL", "LOS", "LAS", "Y", "E",
    }
)  # fmt: skip


# Words that mark an organization when a winner has no valid company NIF.
_ENTITY_MARKERS = frozenset(
    {
        "SA", "SL", "SLU", "SAU", "SLL", "SAL", "SLP", "SCOOP", "COOP", "AIE", "UTE", "SRL",
        "SOCIEDAD", "COOPERATIVA", "FUNDACION", "ASOCIACION", "LLC", "LTD", "LIMITED", "INC",
        "GMBH", "AG", "SAS", "SARL", "BV", "NV", "SPA", "PLC", "CORP", "CORPORATION",
        "CONSORCIO", "AGRUPACION", "SAT", "CB", "SCP",
    }
)  # fmt: skip


def has_entity_marker(name: str) -> bool:
    return any(token in _ENTITY_MARKERS for token in normalize_text(name).split())


def clean_nif(value: str) -> str:
    return re.sub(r"[\s.\-]", "", value).upper().removeprefix("ES")


def _cif_control(digits: str) -> tuple[str, str]:
    even = sum(int(d) for d in digits[1::2])
    odd = sum(sum(divmod(int(d) * 2, 10)) for d in digits[0::2])
    check = (10 - (even + odd) % 10) % 10
    return str(check), _CIF_LETTERS[check]


def classify_nif(value: str) -> NifKind:
    """`company` only for a well-formed CIF with a valid control character."""
    nif = clean_nif(value)
    if m := _CIF.match(nif):
        letter, digits, control = m.groups()
        number, char = _cif_control(digits)
        if letter in "PQRSNW":  # public bodies and foreign entities: control is a letter
            return "company" if control == char else "other"
        if letter in "ABEH":  # control is a digit
            return "company" if control == number else "other"
        return "company" if control in (number, char) else "other"
    if m := _DNI.match(nif):
        return "person" if _DNI_LETTERS[int(m.group(1)) % 23] == m.group(2) else "other"
    if m := _NIE.match(nif):
        prefix, digits, letter = m.groups()
        serial = int(str("XYZ".index(prefix)) + digits)
        return "person" if _DNI_LETTERS[serial % 23] == letter else "other"
    if _KLM.match(nif):
        return "person"
    return "other"


def looks_like_person_id(value: str) -> bool:
    """Shape of a DNI/NIE even with a wrong control letter: treat as personal data."""
    nif = clean_nif(value)
    return bool(_DNI.match(nif) or _NIE.match(nif) or _KLM.match(nif))


def strip_accents(text: str) -> str:
    decomposed = unicodedata.normalize("NFKD", text)
    return "".join(c for c in decomposed if not unicodedata.combining(c))


def normalize_text(text: str) -> str:
    text = strip_accents(text).upper().replace(".", "")
    return " ".join(re.sub(r"[^A-Z0-9]+", " ", text).split())


def name_tokens(name: str) -> list[str]:
    return [t for t in normalize_text(name).split() if t not in _LEGAL_FORMS]


def normalize_name(name: str) -> str:
    return " ".join(name_tokens(name))
