"""The contract every source adapter meets: UK Find a Tender, US alert emails, and later
SAM.gov all plug in the same way."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Protocol
from urllib.parse import urljoin, urlsplit

from biddue.http import FetchError
from biddue.models import Opportunity, RawDocument, RawRelease


@dataclass(frozen=True)
class Rejected:
    """A record the source sent that we cannot identify. Quarantined, never dropped."""

    source: str
    reason: str
    payload: dict[str, Any]


class PageCapReached(FetchError):
    pass


def page_releases(package: Any) -> list[Any]:
    """The releases on one package page. A page that is not an object, or whose `releases` is
    not a list, stops the run as partial rather than being read as an empty page."""
    if not isinstance(package, dict):
        raise FetchError(f"malformed page: expected an object, got {type(package).__name__}")
    releases = package.get("releases")
    if releases is None:
        return []
    if not isinstance(releases, list):
        raise FetchError(f"malformed page: 'releases' is a {type(releases).__name__}, not a list")
    return releases


def next_page_url(package: dict[str, Any], base_url: str, seen: set[str]) -> str | None:
    """The `links.next` cursor, checked before it is followed: it must be text, use https on the
    same host as `base_url` (a relative link is read against it), and not repeat a page already
    read (a loop would only end at the page cap). Anything else stops the run as partial; the
    window is re-read next time."""
    links = package.get("links")
    if links is None:
        return None
    if not isinstance(links, dict):
        raise FetchError("malformed page: 'links' is not an object")
    url = links.get("next")
    if url is None or url == "":
        return None
    if not isinstance(url, str):
        raise FetchError("malformed page: 'links.next' is not text")
    url = urljoin(base_url, url)
    expected, given = urlsplit(base_url), urlsplit(url)
    if given.scheme != expected.scheme or given.netloc.lower() != expected.netloc.lower():
        raise FetchError(f"refused next page on another host: {given.scheme}://{given.netloc}")
    if url in seen:
        raise FetchError("next page repeats a page already read; window not finished")
    return url


class Source(Protocol):
    name: str

    def fetch(
        self, window_from: datetime, window_to: datetime
    ) -> Iterator[RawDocument | RawRelease | Rejected]:
        """Yield every record changed in the window. Handles paging and rate limits.
        A source whose documents hold several records (alert emails) yields each RawDocument
        before its records, so the original is kept for replay.
        Raises FetchError (after yielding what it got) if the run cannot finish."""
        ...

    def normalise(self, raw: RawRelease) -> Opportunity | None:
        """Pure, no I/O. None means 'keep raw only' (e.g. award notices)."""
        ...

    # Optional: `identifiers(raw) -> list[Identifier]`, pure, for the past-pick lookup.
