"""UK Contracts Finder adapter, OCDS release packages, in the same shape as Find a Tender.

NOTHING HERE IS VERIFIED AGAINST THE LIVE API. The host was not reachable from the development
environment (its network policy refused the connection), so the endpoint, its parameters, the
paging, the OCID and release id formats, where the notice GUID lives and which fields carry
values are taken from the OCDS 1.1 standard and from Contracts Finder's published API notes as
remembered. The fixtures under tests/fixtures/uk_cf/ are SYNTHETIC. Record a few real responses
(as was done for Find a Tender) before relying on any of it; see the README's field table.

What is shared with Find a Tender is deliberate: both publish OCDS, so value, deadline,
classification, region and buyer handling reuse the same, tested, helpers.
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlencode

from biddue.http import HttpClient, RateLimiter
from biddue.models import UNVERIFIED_FLAG, Identifier, Opportunity, RawRelease
from biddue.refs import GUID, ocid_key
from biddue.sources.base import PageCapReached, Rejected, next_page_url, page_releases
from biddue.sources.uk_fts import (
    TENDER_TAGS,
    _buyer_name,
    _classifications,
    _deadline_field,
    _eligibility,
    _regions,
    _status,
    _text,
    _value,
    parse_datetime,
    release_problem,
    release_tags,
)

SOURCE = "uk_cf"
BASE_URL = "https://www.contractsfinder.service.gov.uk/Published/Notices/OCDS/Search"  # UNVERIFIED
NOTICE_URL = "https://www.contractsfinder.service.gov.uk/Notice/{guid}"  # UNVERIFIED
OCID_PREFIX = "ocds-b5fd17-"  # UNVERIFIED: Contracts Finder's OCDS publisher prefix
# No published rate limit is known; stay at Find a Tender's polite pace. HttpClient honours
# Retry-After and backs off on 429 and 5xx whatever the server's real limit turns out to be.
DEFAULT_LIMIT = (10, 120.0)
DEFAULT_PAGE_SIZE = 100  # UNVERIFIED: the parameter name and its maximum
GUID_IN_TEXT = re.compile(GUID.pattern, re.I)


class UkContractsFinder:
    name = SOURCE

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
        # UNVERIFIED: parameter names and time format. Sent as UTC with a Z, so a server that
        # reads them either way gets the same instant.
        query = {
            "publishedFrom": _cf_time(window_from),
            "publishedTo": _cf_time(window_to),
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


def parse_release(release: Any) -> RawRelease | Rejected:
    if not isinstance(release, dict):
        return Rejected(SOURCE, "release is not an object", {"value": release})
    problem = release_problem(release)
    if problem:
        return Rejected(SOURCE, problem, release)
    release_id, ocid = release["id"], release["ocid"]
    release_date, _ = parse_datetime(release.get("date"))
    return RawRelease(
        source=SOURCE,
        release_id=str(release_id),
        source_ref=str(ocid),
        release_date=release_date,
        tags=release_tags(release),
        payload=release,
    )


def notice_guid(raw: RawRelease) -> str | None:
    """The notice GUID that Contracts Finder links use. UNVERIFIED: taken from the OCID, else
    from the release id, else from tender.id, whichever first holds a GUID."""
    tender = raw.payload.get("tender") if isinstance(raw.payload.get("tender"), dict) else {}
    for text in (raw.source_ref, raw.release_id, str(tender.get("id") or "")):
        match = GUID_IN_TEXT.search(text)
        if match:
            return match[0].lower()
    return None


def normalise_release(raw: RawRelease) -> Opportunity | None:
    notice_type = next((t for t in TENDER_TAGS if t in raw.tags), None)
    if notice_type is None:
        return None  # planning, award and contract stages: stored raw only

    rel = raw.payload
    tender = rel.get("tender") if isinstance(rel.get("tender"), dict) else {}
    # Every item asks for a human check until real responses are recorded and checked.
    flags: list[str] = [UNVERIFIED_FLAG]

    title = _text(tender.get("title"))
    if not title:
        flags.append("title_missing")
    buyer_name = _buyer_name(rel)
    if not buyer_name:
        flags.append("buyer_missing")

    value_min, value_max, currency, value_flags = _value(tender)
    flags.extend(value_flags)

    deadline_raw, deadline_flags = _deadline_field(tender)
    deadline_at, parse_flags = parse_datetime(deadline_raw)
    flags.extend(deadline_flags + parse_flags)

    status = _status(tender)
    if notice_type == "tenderCancellation":
        status = "cancelled"

    guid = notice_guid(raw)
    if guid is None:
        flags.append("notice_link_missing")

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
        regions=_regions(rel, tender, buyer_fallback=True),
        classifications=_classifications(tender),
        eligibility=_eligibility_cf(tender),
        value_min=value_min,
        value_max=value_max,
        currency=currency,
        deadline_at=deadline_at,
        deadline_raw=deadline_raw,
        url=NOTICE_URL.format(guid=guid) if guid else None,
        status=status,
        quality_flags=flags,
    )


def _eligibility_cf(tender: dict[str, Any]) -> list[str]:
    """Lots first, as on Find a Tender; UNVERIFIED: Contracts Finder may put suitability on
    the tender itself, so that is read too."""
    found = _eligibility(tender)
    suitability = tender.get("suitability") if isinstance(tender.get("suitability"), dict) else {}
    for key, label in (("sme", "SME"), ("vcse", "VCSE")):
        if suitability.get(key) and label not in found:
            found.append(label)
    return found


def release_identifiers(raw: RawRelease) -> list[Identifier]:
    found = [("ocid", ocid_key(raw.source_ref)), ("cf_notice", notice_guid(raw))]
    return [
        Identifier(raw.source, raw.source_ref, raw.release_id, scheme, value)
        for scheme, value in found
        if value
    ]


def _cf_time(moment: datetime) -> str:
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
