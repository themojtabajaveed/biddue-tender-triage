import json
from datetime import UTC, datetime

import pytest
from conftest import PagedTransport, ScriptedTransport, client_for, load_page

from biddue.http import Response
from biddue.ingest import WATERMARK_OVERLAP, check_window, default_window, run_ingest
from biddue.models import RawRelease
from biddue.sources.base import Rejected
from biddue.sources.uk_fts import UkFindATender
from biddue.store import SqliteStore

WINDOW = (datetime(2026, 10, 19, tzinfo=UTC), datetime(2026, 10, 20, tzinfo=UTC))


def ingest(store, transport=None, **source_kwargs):
    source = UkFindATender(client=client_for(transport or PagedTransport()), **source_kwargs)
    return run_ingest(source, store, *WINDOW)


def test_first_run_counts():
    store = SqliteStore()
    report = ingest(store)
    assert report.status == "ok"
    assert (report.fetched, report.new, report.updated, report.unchanged) == (8, 4, 1, 1)
    assert (report.raw_only, report.rejected, report.requests_made) == (1, 1, 2)
    assert store.count("opportunities") == 4
    assert store.count("raw_releases") == 6  # every stage kept, award included


def test_first_request_carries_the_window():
    transport = PagedTransport()
    ingest(SqliteStore(), transport)
    # sent as UK local time (BST on these dates), which is how the server reads them
    assert "updatedFrom=2026-10-19T01%3A00%3A00" in transport.urls[0]
    assert "updatedTo=2026-10-20T01%3A00%3A00" in transport.urls[0]
    assert transport.urls[1].endswith("cursor=SYNTHETIC-2")


def test_second_run_is_idempotent():
    store = SqliteStore()
    ingest(store)
    report = ingest(store)
    assert (report.new, report.updated, report.unchanged) == (0, 0, 7)
    assert store.count("opportunities") == 4
    assert store.count("rejected") == 1  # quarantined once, not once per run


def test_amendment_bumps_version_and_records_deadline_change():
    store = SqliteStore()
    ingest(store)
    opp = store.get_opportunity("uk_fts", "ocds-h6vhtk-SYN001")
    assert opp["version"] == 2
    assert json.loads(opp["changed_fields"]) == ["deadline_at", "deadline_raw"]
    assert opp["deadline_at"] == "2026-11-09T12:00:00+00:00"
    assert opp["latest_release_id"] == "SYN-000201-2026"
    assert opp["published_at"] == "2026-10-19T09:15:00+00:00"  # first release date kept


def test_late_older_release_does_not_overwrite_newer():
    store = SqliteStore()
    newer = load_page("page_2.json")["releases"][0]
    older = load_page("page_1.json")["releases"][0]
    pages = {None: {"releases": [newer, older], "links": {}}}
    report = ingest(store, PagedTransport(pages))
    assert (report.new, report.unchanged) == (1, 1)
    opp = store.get_opportunity("uk_fts", "ocds-h6vhtk-SYN001")
    assert opp["deadline_at"] == "2026-11-09T12:00:00+00:00"
    assert opp["version"] == 1


def test_page_cap_gives_partial_and_keeps_watermark():
    store = SqliteStore()
    report = ingest(store, max_pages=1)
    assert report.status == "partial"
    assert "stopped after 1 pages" in report.errors[0]
    assert report.new == 3  # page 1 work is kept
    assert store.last_watermark("uk_fts") is None


def test_fetch_failure_gives_partial_not_crash():
    store = SqliteStore()
    report = ingest(store, ScriptedTransport([Response(503)] * 4))
    assert report.status == "partial"
    assert store.last_watermark("uk_fts") is None


def test_clean_run_moves_watermark_with_overlap():
    store = SqliteStore()
    ingest(store)
    assert store.last_watermark("uk_fts") == WINDOW[1]
    now = datetime(2026, 10, 21, tzinfo=UTC)
    assert default_window(store, "uk_fts", now) == (WINDOW[1] - WATERMARK_OVERLAP, now)


def test_normalise_crash_is_quarantined():
    store = SqliteStore()
    # A tender that is not an object cannot be read at all (a bad sub-field no longer crashes).
    bad = {"ocid": "ocds-h6vhtk-BAD", "id": "BAD-1", "tag": ["tender"], "tender": [1]}
    report = ingest(store, PagedTransport({None: {"releases": [bad], "links": {}}}))
    assert report.status == "ok"
    assert report.rejected == 1
    assert store.count("raw_releases") == 1  # raw kept for re-normalising after a fix


# --- hardening: a run that crashes never counts as ok; malformed pages stop as partial -----


class Exploding:
    """A source that yields one good release, then fails with `error`."""

    name = "uk_fts"

    def __init__(self, error: BaseException):
        self.error = error

    def fetch(self, window_from, window_to):
        yield Rejected("uk_fts", "synthetic", {"n": 1})
        raise self.error

    def normalise(self, raw: RawRelease):
        return None


def test_unexpected_error_marks_the_run_failed_and_keeps_the_watermark():
    """Before: a non-FetchError left the status at 'ok', so the watermark moved past notices
    that were never read."""
    store = SqliteStore()
    report = run_ingest(Exploding(KeyError("surprise")), store, *WINDOW)
    assert report.status == "failed"
    assert "run stopped: KeyError('surprise')" in report.errors
    assert report.rejected == 1  # what arrived before the failure is kept
    assert store.last_watermark("uk_fts") is None


def test_interrupted_run_is_recorded_failed_and_the_interrupt_propagates():
    store = SqliteStore()
    with pytest.raises(KeyboardInterrupt):
        run_ingest(Exploding(KeyboardInterrupt()), store, *WINDOW)
    assert store.last_watermark("uk_fts") is None
    assert store.latest_runs()[0]["status"] == "failed"


@pytest.mark.parametrize(
    "page, message",
    [
        ([], "not an object"),
        ({"releases": {"id": "x"}}, "'releases' is a dict"),
        ({"releases": [], "links": ["next"]}, "'links' is not an object"),
        ({"releases": [], "links": {"next": 7}}, "'links.next' is not text"),
    ],
)
def test_malformed_page_stops_the_run_as_partial(page, message):
    store = SqliteStore()
    report = ingest(store, ScriptedTransport([Response(200, {}, json.dumps(page).encode())]))
    assert report.status == "partial"
    assert any(message in e for e in report.errors), report.errors
    assert store.last_watermark("uk_fts") is None


@pytest.mark.parametrize(
    "next_url",
    [
        "https://attacker.example/api/1.0/ocdsReleasePackages?cursor=2",
        "http://www.find-tender.service.gov.uk/api/1.0/ocdsReleasePackages?cursor=2",
    ],
)
def test_next_link_off_the_source_host_is_not_followed(next_url):
    store = SqliteStore()
    page = load_page("page_1.json") | {"links": {"next": next_url}}
    transport = PagedTransport({None: page})
    report = ingest(store, transport)
    assert report.status == "partial"
    assert "refused next page on another host" in report.errors[0]
    assert len(transport.urls) == 1  # the other host was never asked
    assert report.new > 0  # the first page's releases are still kept


def test_next_link_that_loops_stops_before_the_page_cap():
    store = SqliteStore()
    page = load_page("page_2.json") | {
        "links": {
            "next": "https://www.find-tender.service.gov.uk/api/1.0/ocdsReleasePackages"
            "?cursor=SYNTHETIC-2"
        }
    }
    transport = PagedTransport({None: load_page("page_1.json"), "SYNTHETIC-2": page})
    report = ingest(store, transport)
    assert report.status == "partial"
    assert "repeats a page already read" in report.errors[0]
    assert len(transport.urls) == 2


def test_empty_links_and_missing_releases_end_cleanly():
    store = SqliteStore()
    report = ingest(store, ScriptedTransport([Response(200, {}, b'{"links": {"next": ""}}')]))
    assert report.status == "ok" and report.fetched == 0


def test_check_window_refuses_windows_that_would_lose_notices():
    now = datetime(2026, 10, 20, 12, tzinfo=UTC)
    check_window(WINDOW[0], WINDOW[1], now)  # a past window is fine
    with pytest.raises(ValueError, match="in the future"):
        check_window(WINDOW[0], datetime(2026, 10, 21, tzinfo=UTC), now)
    with pytest.raises(ValueError, match="at or after its end"):
        check_window(WINDOW[1], WINDOW[0], now)
    with pytest.raises(ValueError, match="at or after its end"):
        check_window(WINDOW[0], WINDOW[0], now)


def test_watermark_left_in_the_future_is_refused_not_skipped_quietly():
    """A store with a watermark ahead of the clock (left by an older run) used to fetch an
    empty window and report ok. Now the default window is refused with a way out."""
    store = SqliteStore()
    now = datetime(2026, 10, 20, 12, tzinfo=UTC)
    future = datetime(2026, 12, 1, tzinfo=UTC)
    report = run_ingest(
        UkFindATender(client=client_for(PagedTransport())), store, WINDOW[0], future
    )
    assert report.status == "ok"
    with pytest.raises(ValueError, match="give --since"):
        check_window(*default_window(store, "uk_fts", now), now)


def test_relative_next_link_is_read_against_the_source_host():
    store = SqliteStore()
    page = load_page("page_1.json") | {
        "links": {"next": "/api/1.0/ocdsReleasePackages?cursor=SYNTHETIC-2"}
    }
    transport = PagedTransport({None: page, "SYNTHETIC-2": load_page("page_2.json")})
    report = ingest(store, transport)
    assert report.status == "ok"
    assert transport.urls[1] == (
        "https://www.find-tender.service.gov.uk/api/1.0/ocdsReleasePackages?cursor=SYNTHETIC-2"
    )


def test_page_cap_holds_even_when_the_repeat_check_is_bypassed(monkeypatch):
    """The cap is its own counter: a loop the repeat check missed still ends at max_pages."""
    import biddue.sources.uk_fts as fts

    same = "https://www.find-tender.service.gov.uk/api/1.0/ocdsReleasePackages?cursor=SYNTHETIC-2"
    monkeypatch.setattr(fts, "next_page_url", lambda package, base, seen: same)
    page = {"releases": [], "links": {"next": same}}
    transport = PagedTransport({None: page, "SYNTHETIC-2": page})
    report = ingest(SqliteStore(), transport, max_pages=3)
    assert report.status == "partial" and "stopped after 3 pages" in report.errors[0]
    assert len(transport.urls) == 3
