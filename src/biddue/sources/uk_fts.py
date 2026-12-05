"""UK Find a Tender (FTS) adapter, OCDS release packages.

Checked against four live calls on 20 Oct 2026 (recorded under tests/fixtures/uk_fts/live_20261020):
the endpoint, `updatedFrom`/`updatedTo`/`limit`, `links.next` cursor paging, the notice URL,
`tender.value.amount`/`amountGross`, lot-level `suitability`, CPV in `tender.classification` or
`items[].additionalClassifications`, and both full-timestamp and date-only deadlines.
Still UNVERIFIED (marked below): the largest accepted `limit`, and the time zone the server
applies to `updatedFrom`/`updatedTo` (inferred, not documented).
"""

from __future__ import annotations

import math
import re
from collections.abc import Iterator
from datetime import datetime
from typing import Any
from urllib.parse import urlencode

from biddue.http import HttpClient, RateLimiter
from biddue.models import Classification, Identifier, Opportunity, RawRelease
from biddue.refs import buyer_ref_key, notice_key, ocid_key
from biddue.sources.base import PageCapReached, Rejected, next_page_url, page_releases
from biddue.uk_time import LONDON, read_uk_time

BASE_URL = "https://www.find-tender.service.gov.uk/api/1.0/ocdsReleasePackages"
NOTICE_URL = "https://www.find-tender.service.gov.uk/Notice/{release_id}"

# The API says "Rate limit of 12 exceeded" with Retry-After: 120. Stay under it. The egress IP
# may be shared, so 429s can still happen; the client honours Retry-After.
DEFAULT_LIMIT = (10, 120.0)
DEFAULT_PAGE_SIZE = 100  # accepted live on 21 Oct 2026; larger values UNVERIFIED

# Do NOT filter with the API's `stages` parameter: on 20 Oct it returned 3 releases for a window
# whose unfiltered feed held a tender-tagged release it left out. Fetch everything, filter here.
# Most specific first, so a release tagged ['planning', 'tender'] is typed 'tender'.
TENDER_TAGS = ("tenderCancellation", "tenderAmendment", "tenderUpdate", "tender")
STATUS_MAP = {
    "planning": "planned",
    "planned": "planned",
    "active": "open",
    "cancelled": "cancelled",
    "unsuccessful": "closed",
    "complete": "closed",
    "withdrawn": "cancelled",
}


class UkFindATender:
    name = "uk_fts"

    def __init__(
        self,
        client: HttpClient | None = None,
        page_size: int = DEFAULT_PAGE_SIZE,
        max_pages: int = 20,
        base_url: str = BASE_URL,
    ) -> None:
        self.client = client or HttpClient(limiter=RateLimiter(*DEFAULT_LIMIT))
        self.page_size = page_size
        self.max_pages = max_pages
        self.base_url = base_url

    def fetch(self, window_from: datetime, window_to: datetime) -> Iterator[RawRelease | Rejected]:
        query = {
            "updatedFrom": _fts_time(window_from),
            "updatedTo": _fts_time(window_to),
            "limit": self.page_size,
        }
        url: str | None = f"{self.base_url}?{urlencode(query)}"
        seen: set[str] = set()
        pages = 0  # counted on its own: the cap must hold even if a URL repeats
        while url:
            if pages >= self.max_pages:
                raise PageCapReached(f"stopped after {self.max_pages} pages; window not finished")
            seen.add(url)
            package = self.client.get_json(url)
            pages += 1
            for release in page_releases(package):
                yield parse_release(release)
            url = next_page_url(package, self.base_url, seen)

    def normalise(self, raw: RawRelease) -> Opportunity | None:
        return normalise_release(raw)

    def identifiers(self, raw: RawRelease) -> list[Identifier]:
        return release_identifiers(raw)


def release_identifiers(raw: RawRelease) -> list[Identifier]:
    """Every number a buyer might have kept for this release, for the past-pick lookup.
    Seen live: the release id is the notice number; `tender.id` is the buyer's own reference
    (or a copy of the OCID); a syndicated notice links to its original as `links[canonical]`."""
    rel = raw.payload
    tender = rel.get("tender") if isinstance(rel.get("tender"), dict) else {}
    found: list[tuple[str, str | None]] = [
        ("fts_notice", notice_key(raw.release_id)),
        ("ocid", ocid_key(raw.source_ref)),
    ]
    own = _text(tender.get("id"))
    if own and own.lower() != raw.source_ref.lower():
        found.append(("buyer_ref", buyer_ref_key(own)))
    for doc in tender.get("documents") or []:
        if isinstance(doc, dict) and doc.get("documentType") == "tenderNotice":
            found.append(("tender_notice_doc", notice_key(str(doc.get("id") or ""))))
    for link in rel.get("links") or []:
        if isinstance(link, dict) and link.get("rel") == "canonical":
            match = re.search(r"ocds-[a-z0-9]{6}-[A-Za-z0-9-]+", str(link.get("href") or ""))
            if match:
                found.append(("canonical", (ocid_key(match[0]) or "").lower()))
    out: list[Identifier] = []
    for scheme, value in found:
        item = Identifier(raw.source, raw.source_ref, raw.release_id, scheme, value or "")
        if value and item not in out:
            out.append(item)
    return out


def parse_release(release: Any) -> RawRelease | Rejected:
    if not isinstance(release, dict):
        return Rejected(UkFindATender.name, "release is not an object", {"value": release})
    problem = release_problem(release)
    if problem:
        return Rejected(UkFindATender.name, problem, release)
    release_id, ocid = release["id"], release["ocid"]
    release_date, _ = parse_datetime(release.get("date"))
    return RawRelease(
        source=UkFindATender.name,
        release_id=str(release_id),
        source_ref=str(ocid),
        release_date=release_date,
        tags=release_tags(release),
        payload=release,
    )


def release_problem(release: dict[str, Any]) -> str | None:
    """Why a release cannot be identified, or None. Shared with Contracts Finder."""
    release_id, ocid = release.get("id"), release.get("ocid")
    if not release_id or not ocid:
        return "missing id or ocid"
    if not (_is_scalar(release_id) and _is_scalar(ocid)):
        return "id or ocid is not text"
    tags = release.get("tag")
    if tags is not None and not isinstance(tags, str | list):
        return "tag is not a list"
    return None


def release_tags(release: dict[str, Any]) -> tuple[str, ...]:
    tags = release.get("tag") or []
    if isinstance(tags, str):
        tags = [tags]
    return tuple(t for t in tags if isinstance(t, str))


def normalise_release(raw: RawRelease) -> Opportunity | None:
    notice_type = next((t for t in TENDER_TAGS if t in raw.tags), None)
    if notice_type is None:
        return None  # planning/award/contract stages: stored raw for the replay harness

    rel = raw.payload
    tender = rel.get("tender") or {}
    if not isinstance(tender, dict):
        raise ValueError("tender is not an object")  # quarantined by the ingest run
    flags: list[str] = []

    title = _text(tender.get("title"))
    if not title:
        flags.append("title_missing")
    buyer_name = _buyer_name(rel)
    if not buyer_name:
        flags.append("buyer_missing")

    value_min, value_max, currency, value_flags = _value(tender)
    flags.extend(value_flags)

    deadline_raw, deadline_flags = _deadline_field(tender)
    partial = _is_partial(notice_type, tender)
    if partial:
        # Seen live (PCR 2015 corrigenda): the release carries only what changed, so empty
        # fields mean "unchanged", not "removed". The store keeps the earlier values.
        flags.append("partial_update")
        changed = _corrigendum_deadline(tender)
        if deadline_raw is None and changed:
            deadline_raw, deadline_flags = changed, ["deadline_from_corrigendum"]
    deadline_at, parse_flags = parse_datetime(deadline_raw)
    flags.extend(deadline_flags + parse_flags)

    status = _status(tender)
    if notice_type == "tenderCancellation":
        status = "cancelled"

    return Opportunity(
        source=raw.source,
        source_ref=raw.source_ref,
        release_id=raw.release_id,
        release_date=raw.release_date,
        notice_type=notice_type,
        title=title,
        description=_text(tender.get("description")),
        buyer_name=buyer_name,
        country="GB",
        regions=_regions(rel, tender, buyer_fallback=not partial),
        classifications=_classifications(tender),
        eligibility=_eligibility(tender),
        value_min=value_min,
        value_max=value_max,
        currency=currency,
        deadline_at=deadline_at,
        deadline_raw=deadline_raw,
        url=NOTICE_URL.format(release_id=raw.release_id),
        status=status,
        quality_flags=flags,
    )


def parse_datetime(value: Any) -> tuple[datetime | None, list[str]]:
    """ISO 8601 to UTC, never silently guessing (see biddue.uk_time). Flags are prefixed
    `deadline_`: no offset is read as UK local time (`deadline_tz_assumed_uk`); a date only
    (seen live, e.g. "2026-10-27") is the earliest moment of that UK day
    (`deadline_time_missing`), so a digest errs early rather than late."""
    if value is None or value == "":
        return None, []
    try:
        moment, flags = read_uk_time(str(value))
    except ValueError:
        return None, ["deadline_unparseable"]
    return moment, [f"deadline_{flag}" for flag in flags]


def _deadline_field(tender: dict[str, Any]) -> tuple[str | None, list[str]]:
    end = _text(_obj(tender.get("tenderPeriod")).get("endDate"))
    if end:
        return end, []
    # Seen live: an open-procedure tender with no tenderPeriod, only this field.
    interest = _text(tender.get("expressionOfInterestDeadline"))
    if interest:
        return interest, ["deadline_from_expression_of_interest"]
    return None, ["deadline_missing"]


def _is_partial(notice_type: str, tender: dict[str, Any]) -> bool:
    return notice_type == "tenderUpdate" and not any(
        tender.get(key) for key in ("status", "tenderPeriod", "lots", "value")
    )


def _corrigendum_deadline(tender: dict[str, Any]) -> str | None:
    """The new 'Time limit' (PCR 2015 section IV.2.2) when the corrigendum states it as a date.
    Free-text changes are left for a human: they are not parsed."""
    found = None
    for amendment in _items(tender.get("amendments")):
        for change in _items(amendment.get("unstructuredChanges")):
            if _obj(change.get("where")).get("section") == "IV.2.2":
                found = _text(_obj(change.get("newValue")).get("date")) or found
    return found


def _fts_time(moment: datetime) -> str:
    # UNVERIFIED but inferred from the live call: the server reads these naive times as UK local
    # time (a window ending 09:00 returned nothing after 08:58+01:00). Send UK local to match.
    return moment.astimezone(LONDON).strftime("%Y-%m-%dT%H:%M:%S")


def _text(value: Any) -> str | None:
    """Text, or None. An object or list where text belongs reads as missing, so the existing
    `*_missing` flags say so, rather than storing its Python repr."""
    if not _is_scalar(value):
        return None
    text = str(value).strip()
    return text or None


def _is_scalar(value: Any) -> bool:
    return isinstance(value, str | int | float) and not isinstance(value, bool)


def _obj(value: Any) -> dict[str, Any]:
    """A sub-object, or {} when it is missing or the wrong type: one malformed field must not
    cost the whole notice."""
    return value if isinstance(value, dict) else {}


def _items(value: Any) -> list[dict[str, Any]]:
    """The objects in a list; anything that is not a list, or not an object, is skipped."""
    return [v for v in value if isinstance(v, dict)] if isinstance(value, list) else []


def _roles(party: dict[str, Any]) -> list[Any]:
    """A party's roles. A single role written as text counts as a list of one."""
    roles = party.get("roles")
    if isinstance(roles, str):
        return [roles]
    return roles if isinstance(roles, list) else []


def _status(tender: dict[str, Any]) -> str | None:
    status = _text(tender.get("status"))
    return STATUS_MAP.get(status, status) if status else None


def _buyer_name(rel: dict[str, Any]) -> str | None:
    name = _text(_obj(rel.get("buyer")).get("name"))
    if name:
        return name
    for party in _items(rel.get("parties")):
        if "buyer" in _roles(party):
            return _text(party.get("name"))
    return None


def _value(
    tender: dict[str, Any],
) -> tuple[float | None, float | None, str | None, list[str]]:
    """Net value (`amount`, excluding VAT) preferred; gross only as a flagged fallback.
    Falls back to the lots when the tender carries no total. A zero (seen live, often on every
    lot) means "not stated", so it is dropped and flagged rather than read as a value."""
    flags: list[str] = []
    amounts, currency = _amounts([tender.get("value")], flags)
    if not amounts:
        lots = [lot.get("value") for lot in _items(tender.get("lots"))]
        amounts, currency = _amounts(lots, flags)
    if not amounts:
        return None, None, None, sorted({"value_missing", *flags})
    low = _number(_obj(tender.get("minValue")).get("amount"), flags)  # UNVERIFIED: not seen live
    return (low if low is not None else min(amounts)), max(amounts), currency, sorted(set(flags))


def _amounts(entries: list[Any], flags: list[str]) -> tuple[list[float], str | None]:
    amounts: list[float] = []
    currency = None
    for entry in entries:
        if not entry:
            continue
        if not isinstance(entry, dict):
            flags.append("value_unreadable")
            continue
        unreadable: list[str] = []
        net = _number(entry.get("amount"), unreadable)
        gross = _number(entry.get("amountGross"), unreadable)
        amount = net if net is not None else gross
        if amount is None:
            flags.extend(unreadable)  # flagged only when the entry gave no usable amount
        if amount == 0:
            flags.append("value_stated_as_zero")
            continue
        if amount is None:
            continue
        if net is None:
            flags.append("value_is_gross")
        amounts.append(amount)
        currency = currency or _text(entry.get("currency"))
    return amounts, currency


def _number(value: Any, flags: list[str] | None = None) -> float | None:
    """A money amount, or None. Text that is not a number, true/false, NaN, infinity and
    negative amounts are not values: they read as missing and, given `flags`, are flagged
    `value_unreadable` so the gap is visible rather than silent."""
    if value is None:
        return None
    number = None
    if not isinstance(value, bool):
        try:
            number = float(value)
        except (TypeError, ValueError):
            number = None
    if number is None or not math.isfinite(number) or number < 0:
        if flags is not None:
            flags.append("value_unreadable")
        return None
    return number


def _classifications(tender: dict[str, Any]) -> list[Classification]:
    found: list[Classification] = []
    candidates = [tender.get("classification")]
    for item in _items(tender.get("items")):
        candidates.append(item.get("classification"))
        candidates.extend(_items(item.get("additionalClassifications")))
    for entry in candidates:
        if not isinstance(entry, dict) or not _text(entry.get("id")):
            continue
        scheme = _text(entry.get("scheme")) or "CPV"
        cls = Classification(scheme.upper(), _text(entry["id"]) or "")
        if cls not in found:
            found.append(cls)
    return found


def _regions(rel: dict[str, Any], tender: dict[str, Any], buyer_fallback: bool) -> list[str]:
    regions: list[str] = []
    for item in _items(tender.get("items")):
        for address in _items(item.get("deliveryAddresses")):
            region = _text(address.get("region"))
            if region and region not in regions:
                regions.append(region)
    if not regions and buyer_fallback:  # a partial update would put the buyer's office here
        for party in _items(rel.get("parties")):
            region = _text(_obj(party.get("address")).get("region"))
            if "buyer" in _roles(party) and region:
                regions.append(region)
    return regions


def _eligibility(tender: dict[str, Any]) -> list[str]:
    """Suitability lives on the lots (seen live). A label applies if any lot carries it."""
    found: list[str] = []
    for lot in _items(tender.get("lots")):
        suitability = _obj(lot.get("suitability"))
        for key, label in (("sme", "SME"), ("vcse", "VCSE")):
            if suitability.get(key) and label not in found:
                found.append(label)
    return found
