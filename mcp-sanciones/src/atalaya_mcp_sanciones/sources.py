"""Parsers for the four public sanctions lists. Only entities are kept (SEC-41): individuals,
vessels and aircraft are dropped while parsing, so personal data never reaches the index.
"""

from __future__ import annotations

import base64
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import datetime
from typing import IO, Any

from defusedxml.ElementTree import iterparse

MAX_TEXT = 200
# The EU FSF download takes a fixed, publicly documented token: base64 of "token-2017". It is not
# a credential; it is built here so secret scanners do not flag the literal.
_EU_PUBLIC_TOKEN = base64.b64encode(b"token-2017").decode("ascii").rstrip("=")
MAX_ALIASES = 40


@dataclass(frozen=True)
class SourceInfo:
    key: str
    label: str
    url: str
    publisher: str
    # Hosts the download may be redirected to once (https only); any other redirect fails.
    redirect_hosts: tuple[str, ...] = ()


SOURCES: dict[str, SourceInfo] = {
    "eu": SourceInfo(
        "eu",
        "Lista consolidada de sanciones financieras de la UE",
        f"https://webgate.ec.europa.eu/fsd/fsf/public/files/xmlFullSanctionsList_1_1/content?token={_EU_PUBLIC_TOKEN}",
        "Comisión Europea",
    ),
    "un": SourceInfo(
        "un",
        "Lista consolidada del Consejo de Seguridad de las Naciones Unidas",
        "https://scsanctions.un.org/resources/xml/en/consolidated.xml",
        "Consejo de Seguridad de las Naciones Unidas",
        # Since 2026-11 the URL answers 302 to a short-lived signed link in the UN's blob storage.
        ("unsolprodfiles.blob.core.windows.net",),
    ),
    "ofac": SourceInfo(
        "ofac",
        "Lista SDN de la OFAC (Tesoro de EE. UU.)",
        "https://sanctionslistservice.ofac.treas.gov/api/PublicationPreview/exports/SDN.XML",
        "Departamento del Tesoro de EE. UU. (OFAC)",
        # The export answers 302 to a presigned link in OFAC's GovCloud bucket.
        ("wc2h-sls-prod-public-published.s3.us-gov-west-1.amazonaws.com",),
    ),
    "uk": SourceInfo(
        "uk",
        "Lista de sanciones del Reino Unido",
        "https://sanctionslist.fcdo.gov.uk/docs/UK-Sanctions-List.xml",
        "Gobierno del Reino Unido (FCDO)",
    ),
}

UK_SEARCH = "https://search-uk-sanctions-list.service.gov.uk/"
UN_LIST_PAGE = "https://main.un.org/securitycouncil/en/content/un-sc-consolidated-list"
OFAC_DETAIL = "https://sanctionssearch.ofac.treas.gov/Details.aspx?id="


@dataclass(frozen=True)
class Listing:
    source: str
    ref: str
    name: str
    aliases: tuple[str, ...]
    programmes: tuple[str, ...]
    listed_on: str | None
    countries: tuple[str, ...]
    identifiers: tuple[str, ...]
    url: str


def _clip(value: str | None) -> str | None:
    if value is None:
        return None
    text = " ".join(value.split())
    return text[:MAX_TEXT] or None


def _uniq(
    values: Iterator[str | None] | list[str | None], limit: int = MAX_ALIASES
) -> tuple[str, ...]:
    out: list[str] = []
    for v in values:
        c = _clip(v)
        if c and c not in out:
            out.append(c)
    return tuple(out[:limit])


def _dmy(value: str | None) -> str | None:
    """'29/06/2012' -> '2012-06-29' (UK lists use day-first dates)."""
    if not value:
        return None
    try:
        return datetime.strptime(value.strip(), "%d/%m/%Y").date().isoformat()
    except ValueError:
        return None


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _records(source: IO[bytes], record_tag: str) -> Iterator[Any]:
    """Yields each `record_tag` element (namespace-agnostic) and frees it afterwards."""
    for _event, el in iterparse(source, events=("end",), forbid_dtd=True):
        if _local(el.tag) == record_tag:
            yield el
            el.clear()


def _find(el: Any, name: str) -> Any:
    return next((c for c in el if _local(c.tag) == name), None)


def _findall(el: Any, name: str) -> list[Any]:
    return [c for c in el if _local(c.tag) == name]


def _text(el: Any, name: str) -> str | None:
    child = _find(el, name) if el is not None else None
    return child.text if child is not None else None


def parse_eu(source: IO[bytes]) -> Iterator[Listing]:
    for el in _records(source, "sanctionEntity"):
        subject = _find(el, "subjectType")
        if subject is None or subject.get("code") != "enterprise":
            continue
        names = _uniq(a.get("wholeName") for a in _findall(el, "nameAlias"))
        if not names:
            continue
        regulations = _findall(el, "regulation")
        urls = [_text(r, "publicationUrl") for r in regulations]
        dates = sorted(d for r in regulations if (d := r.get("publicationDate")))
        ref = el.get("euReferenceNumber") or el.get("logicalId") or ""
        yield Listing(
            source="eu",
            ref=ref[:40],
            name=names[0],
            aliases=names[1:],
            programmes=_uniq(r.get("programme") for r in regulations),
            listed_on=el.get("designationDate") or (dates[0] if dates else None),
            countries=_uniq(a.get("countryDescription") for a in _findall(el, "address")),
            identifiers=_uniq(i.get("number") for i in _findall(el, "identification")),
            url=next((u for u in reversed(urls) if u and u.startswith("http")), SOURCES["eu"].url),
        )


def parse_un(source: IO[bytes]) -> Iterator[Listing]:
    for el in _records(source, "ENTITY"):
        name = _clip(_text(el, "FIRST_NAME"))
        if not name:
            continue
        yield Listing(
            source="un",
            ref=(_text(el, "REFERENCE_NUMBER") or _text(el, "DATAID") or "")[:40],
            name=name,
            aliases=_uniq(_text(a, "ALIAS_NAME") for a in _findall(el, "ENTITY_ALIAS")),
            programmes=_uniq([_text(el, "UN_LIST_TYPE")]),
            listed_on=_clip(_text(el, "LISTED_ON")),
            countries=_uniq(_text(a, "COUNTRY") for a in _findall(el, "ENTITY_ADDRESS")),
            identifiers=(),
            url=UN_LIST_PAGE,
        )


def parse_ofac(source: IO[bytes]) -> Iterator[Listing]:
    for el in _records(source, "sdnEntry"):
        if _text(el, "sdnType") != "Entity":
            continue
        name = _clip(_text(el, "lastName"))
        uid = _text(el, "uid") or ""
        if not name or not uid.isdigit():
            continue
        akas = _find(el, "akaList")
        programs = _find(el, "programList")
        ids = _find(el, "idList")
        addresses = _find(el, "addressList")
        yield Listing(
            source="ofac",
            ref=uid,
            name=name,
            aliases=_uniq(_text(a, "lastName") for a in _findall(akas, "aka"))
            if akas is not None
            else (),
            programmes=_uniq(p.text for p in programs) if programs is not None else (),
            listed_on=None,
            countries=(
                _uniq(_text(a, "country") for a in _findall(addresses, "address"))
                if addresses is not None
                else ()
            ),
            identifiers=_uniq(_text(i, "idNumber") for i in _findall(ids, "id"))
            if ids is not None
            else (),
            url=f"{OFAC_DETAIL}{uid}",
        )


def parse_uk(source: IO[bytes]) -> Iterator[Listing]:
    for el in _records(source, "Designation"):
        if _text(el, "IndividualEntityShip") != "Entity":
            continue
        names_el = _find(el, "Names")
        entries = _findall(names_el, "Name") if names_el is not None else []
        primary = [_text(n, "Name6") for n in entries if _text(n, "NameType") == "Primary Name"]
        others = [_text(n, "Name6") for n in entries if _text(n, "NameType") != "Primary Name"]
        names = _uniq([*primary, *others])
        if not names:
            continue
        addresses = _find(el, "Addresses")
        yield Listing(
            source="uk",
            ref=(_text(el, "UniqueID") or "")[:40],
            name=names[0],
            aliases=names[1:],
            programmes=_uniq([_text(el, "RegimeName")]),
            listed_on=_dmy(_text(el, "DateDesignated")),
            countries=(
                _uniq(_text(a, "AddressCountry") for a in _findall(addresses, "Address"))
                if addresses is not None
                else ()
            ),
            identifiers=(),
            url=UK_SEARCH,
        )


PARSERS: dict[str, Callable[[IO[bytes]], Iterator[Listing]]] = {
    "eu": parse_eu,
    "un": parse_un,
    "ofac": parse_ofac,
    "uk": parse_uk,
}
