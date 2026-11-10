"""Streaming parser for PLACSP syndication files (Atom + CODICE).

Each `<entry>` is one version of a contract folder; the same folder appears once per change.
Parsing is defensive: XML comes from a fixed government source, but DTDs are forbidden and
every text field is length-capped before it reaches the index.
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import datetime
from typing import IO, Any

from defusedxml.ElementTree import iterparse

from atalaya_mcp_placsp.normalize import (
    classify_nif,
    has_entity_marker,
    looks_like_person_id,
    normalize_name,
)

ATOM = "{http://www.w3.org/2005/Atom}"
TOMBSTONE = "{http://purl.org/atompub/tombstones/1.0}deleted-entry"
CBC = "{urn:dgpe:names:draft:codice:schema:xsd:CommonBasicComponents-2}"
CAC = "{urn:dgpe:names:draft:codice:schema:xsd:CommonAggregateComponents-2}"
EXT_CAC = "{urn:dgpe:names:draft:codice-place-ext:schema:xsd:CommonAggregateComponents-2}"
EXT_CBC = "{urn:dgpe:names:draft:codice-place-ext:schema:xsd:CommonBasicComponents-2}"

OFFICIAL_HOSTS = (
    "https://contrataciondelestado.es/",
    "https://contrataciondelsectorpublico.gob.es/",
)
MAX_TEXT = 300
MAX_CRITERIA = 12
MAX_DOCUMENTS = 4
_ENTRY_ID = re.compile(r"/(\d{1,15})$")
_CPV = re.compile(r"^\d{8}$")
_NUTS = re.compile(r"^ES[0-9A-Z]{0,3}$")


@dataclass(frozen=True)
class Award:
    lot: str | None
    winner_nif: str | None  # None when the winner is a natural person (SEC-41)
    winner_name: str | None
    winner_kind: str  # company | other (organization without valid NIF) | person | unknown
    amount: float | None
    award_date: str | None
    received: int | None
    sme: bool | None


@dataclass(frozen=True)
class Tender:
    entry_id: int
    updated: datetime
    url: str
    folder_id: str | None
    title: str
    status: str
    buyer_name: str | None
    buyer_nif: str | None
    contract_type: str | None
    procedure: str | None
    nuts: str | None
    budget: float | None
    deadline: str | None  # local Spanish time, ISO "YYYY-MM-DDTHH:MM:SS"
    cpvs: tuple[str, ...]
    criteria: tuple[tuple[str, float | None], ...] = ()
    documents: tuple[tuple[str, str], ...] = ()
    lots: int = 0
    awards: tuple[Award, ...] = field(default=())


@dataclass(frozen=True)
class Deleted:
    entry_id: int
    when: datetime


def _text(el: Any, path: str) -> str | None:
    found = el.find(path)
    if found is None or found.text is None:
        return None
    value = " ".join(found.text.split())
    return value[:MAX_TEXT] or None


def _amount(el: Any, path: str) -> float | None:
    raw = _text(el, path)
    try:
        value = float(raw) if raw else None
    except ValueError:
        return None
    return value if value is not None and 0 <= value < 1e12 else None


def _int(el: Any, path: str) -> int | None:
    raw = _text(el, path)
    return int(raw) if raw and raw.isdigit() and len(raw) < 7 else None


def _entry_id(ref: str | None) -> int | None:
    m = _ENTRY_ID.search(ref or "")
    return int(m.group(1)) if m else None


def _official(url: str | None) -> str | None:
    return url if url and url.startswith(OFFICIAL_HOSTS) and len(url) <= 600 else None


def _party_nif(party: Any) -> str | None:
    for ident in party.iter(f"{CAC}PartyIdentification"):
        id_el = ident.find(f"{CBC}ID")
        if id_el is not None and id_el.get("schemeName") == "NIF" and id_el.text:
            return str(id_el.text).strip()[:20]
    return None


def _award(result: Any) -> Award:
    party = result.find(f"{CAC}WinningParty")
    nif = _party_nif(party) if party is not None else None
    name = _text(party, f"{CAC}PartyName/{CBC}Name") if party is not None else None
    kind: str = classify_nif(nif) if nif else "other"
    person = kind == "person" or (nif is not None and looks_like_person_id(nif))
    # Without a company NIF, keep the name only if it clearly names an organization (SEC-41).
    if person or (kind != "company" and not (name and has_entity_marker(name))):
        kind, nif, name = "person" if person else "unknown", None, None
    sme = _text(result, f"{CBC}SMEAwardedIndicator")
    project = result.find(f"{CAC}AwardedTenderedProject")
    amount = None
    lot = None
    if project is not None:
        amount = _amount(project, f"{CAC}LegalMonetaryTotal/{CBC}TaxExclusiveAmount")
        lot = _text(project, f"{CBC}ProcurementProjectLotID")
    return Award(
        lot=lot,
        winner_nif=nif.upper() if nif else None,
        winner_name=name,
        winner_kind=kind,
        amount=amount,
        award_date=_text(result, f"{CBC}AwardDate"),
        received=_int(result, f"{CBC}ReceivedTenderQuantity"),
        sme=None if sme is None else sme == "true",
    )


def parse_entry(entry: Any) -> Tender | None:
    entry_id = _entry_id(_text(entry, f"{ATOM}id"))
    updated_raw = _text(entry, f"{ATOM}updated")
    status_el = entry.find(f"{EXT_CAC}ContractFolderStatus")
    if entry_id is None or updated_raw is None or status_el is None:
        return None
    link = entry.find(f"{ATOM}link")
    url = _official(link.get("href") if link is not None else None)
    if url is None:
        return None
    project = status_el.find(f"{CAC}ProcurementProject")
    party = status_el.find(f"{EXT_CAC}LocatedContractingParty/{CAC}Party")

    cpvs: list[str] = []
    for code in status_el.iter(f"{CBC}ItemClassificationCode"):
        value = (code.text or "").strip()
        if _CPV.match(value) and value not in cpvs:
            cpvs.append(value)

    nuts = None
    if project is not None:
        nuts = _text(project, f"{CAC}RealizedLocation/{CBC}CountrySubentityCode")
    deadline = None
    period = status_el.find(f"{CAC}TenderingProcess/{CAC}TenderSubmissionDeadlinePeriod")
    if period is not None and (end := _text(period, f"{CBC}EndDate")):
        deadline = f"{end}T{_text(period, f'{CBC}EndTime') or '23:59:59'}"[:19]

    criteria = tuple(
        (desc, _amount(c, f"{CBC}WeightNumeric"))
        for c in status_el.iter(f"{CAC}AwardingCriteria")
        if (desc := _text(c, f"{CBC}Description"))
    )[:MAX_CRITERIA]
    documents: list[tuple[str, str]] = []
    for tag in ("TechnicalDocumentReference", "LegalDocumentReference"):
        for doc in status_el.iter(f"{CAC}{tag}"):
            uri = _official(_text(doc, f"{CAC}Attachment/{CAC}ExternalReference/{CBC}URI"))
            if uri:
                documents.append((_text(doc, f"{CBC}ID") or tag, uri))

    return Tender(
        entry_id=entry_id,
        updated=datetime.fromisoformat(updated_raw),
        url=url,
        folder_id=_text(status_el, f"{CBC}ContractFolderID"),
        title=_text(entry, f"{ATOM}title") or "(sin título)",
        status=(_text(status_el, f"{EXT_CBC}ContractFolderStatusCode") or "")[:8],
        buyer_name=_text(party, f"{CAC}PartyName/{CBC}Name") if party is not None else None,
        buyer_nif=_party_nif(party) if party is not None else None,
        contract_type=_text(project, f"{CBC}TypeCode") if project is not None else None,
        procedure=_text(status_el, f"{CAC}TenderingProcess/{CBC}ProcedureCode"),
        nuts=nuts if nuts and _NUTS.match(nuts) else None,
        budget=(
            _amount(project, f"{CAC}BudgetAmount/{CBC}TaxExclusiveAmount")
            if project is not None
            else None
        ),
        deadline=deadline,
        cpvs=tuple(cpvs),
        criteria=criteria,
        documents=tuple(documents[:MAX_DOCUMENTS]),
        lots=len(status_el.findall(f"{CAC}ProcurementProjectLot")),
        awards=tuple(_award(r) for r in status_el.findall(f"{CAC}TenderResult")),
    )


def iter_feed(source: IO[bytes]) -> Iterator[Tender | Deleted | str]:
    """Yields tenders, tombstones and, as a plain string, the `rel="next"` URL if present."""
    depth = 0
    for event, el in iterparse(source, events=("start", "end"), forbid_dtd=True):
        if event == "start":
            depth += 1
            continue
        depth -= 1
        if el.tag == f"{ATOM}link" and depth == 1 and el.get("rel") == "next":
            if nxt := _official(el.get("href")):
                yield nxt
        elif el.tag == f"{ATOM}entry":
            if tender := parse_entry(el):
                yield tender
            el.clear()
        elif el.tag == TOMBSTONE:
            entry_id = _entry_id(el.get("ref"))
            when = el.get("when")
            if entry_id is not None and when:
                yield Deleted(entry_id, datetime.fromisoformat(when))
            el.clear()


def name_key(name: str | None) -> str | None:
    return normalize_name(name) if name else None
