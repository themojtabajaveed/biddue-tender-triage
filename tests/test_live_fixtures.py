"""Tests on real Find a Tender responses recorded on 20 Oct 2026 (see the fixture README)."""

import json
from datetime import UTC, datetime
from pathlib import Path

from conftest import PagedTransport, client_for

from biddue.ingest import run_ingest
from biddue.models import Classification
from biddue.sources.uk_fts import UkFindATender, _fts_time, normalise_release, parse_release
from biddue.store import SqliteStore

LIVE = Path(__file__).parent / "fixtures" / "uk_fts" / "live_20261020"
PAGE_2_CURSOR = (
    "dXBkYXRlZEZyb209MjAyNi0xMC0xOVQwOTowMDowMHx1cGRhdGVkVG89MjAyNi0xMC0yMFQwOTowMDowMHxuZXh0"
    "Q3Vyc29yPTc1MTE2NQ=="
)


def live(name):
    return json.loads((LIVE / name).read_text())


def live_opportunity(name, release_id):
    release = next(r for r in live(name)["releases"] if r["id"] == release_id)
    return normalise_release(parse_release(release))


class LiveTransport(PagedTransport):
    """Page 1, then page 2 via its real cursor; page 2's own next link ends the run."""

    def __init__(self):
        empty = {"releases": [], "links": {}}
        super().__init__(
            {None: live("all_stages_page_1.json"), PAGE_2_CURSOR: live("all_stages_page_2.json")}
        )
        self.empty = empty

    def __call__(self, url, timeout):
        cursor = url.split("cursor=")[1] if "cursor=" in url else None
        if cursor not in self.pages:
            self.pages[cursor] = self.empty
        return super().__call__(url, timeout)


def test_live_pages_ingest_through_the_cursor():
    store = SqliteStore()
    source = UkFindATender(client=client_for(LiveTransport()))
    window = (datetime(2026, 10, 19, 8, tzinfo=UTC), datetime(2026, 10, 20, 8, tzinfo=UTC))
    report = run_ingest(source, store, *window)
    assert report.status == "ok"
    assert (report.fetched, report.new, report.raw_only, report.rejected) == (10, 1, 9, 0)
    assert report.requests_made == 3
    assert store.count("raw_releases") == 10  # award notices kept for the replay harness


def test_live_open_tender_with_lot_values_and_expression_of_interest_deadline():
    opp = live_opportunity("all_stages_page_2.json", "098747-2026")
    assert opp.notice_type == "tender"
    assert opp.title == "CCHA 0328 Legal Services Framework for Land and Development"
    assert opp.buyer_name == "Castles and Coasts"
    assert (opp.value_min, opp.value_max, opp.currency) == (650000.0, 650000.0, "GBP")  # net
    assert opp.eligibility == ["SME", "VCSE"]
    assert opp.classifications == [Classification("CPV", "72000000")]
    assert opp.regions == ["UK"]
    assert opp.deadline_at == datetime(2026, 11, 24, 12, 0, tzinfo=UTC)
    assert opp.quality_flags == ["deadline_from_expression_of_interest"]
    assert opp.url == "https://www.find-tender.service.gov.uk/Notice/098747-2026"


def test_live_date_only_deadline_errs_early_and_is_flagged():
    opp = live_opportunity("stages_tender.json", "098407-2026")
    assert opp.notice_type == "tender"  # tagged ['planning', 'tender']
    assert opp.deadline_raw == "2026-10-27"
    assert opp.deadline_at == datetime(2026, 10, 27, 0, 0, tzinfo=UTC)  # UK midnight, GMT by then
    assert set(opp.quality_flags) == {"deadline_time_missing", "value_missing"}
    assert opp.classifications == [Classification("CPV", "77300000")]
    assert len(opp.regions) == 9


def test_live_full_timestamp_deadline():
    opp = live_opportunity("stages_tender.json", "098313-2026")
    assert opp.buyer_name == "Maidstone and Tunbridge Wells NHS Trust"
    assert opp.deadline_at == datetime(2026, 11, 16, 12, 0, tzinfo=UTC)
    assert opp.classifications == [Classification("CPV", "50531100")]
    assert opp.regions == ["UKJ45"]
    assert opp.status == "open"


def test_live_award_releases_are_raw_only():
    for release in live("all_stages_page_1.json")["releases"]:
        assert release["tag"] == ["award", "contract"]
        assert normalise_release(parse_release(release)) is None


def test_live_package_carries_ogl_licence():
    assert "open-government-licence/version/3" in live("all_stages_page_1.json")["license"]


def test_window_times_are_sent_as_uk_local():
    assert _fts_time(datetime(2026, 10, 20, 8, tzinfo=UTC)) == "2026-10-20T09:00:00"  # BST
    assert _fts_time(datetime(2026, 10, 26, 9, tzinfo=UTC)) == "2026-10-26T09:00:00"  # GMT


# --- real releases from the 20 Oct 2026 replay (see live_20261020_replay/README.md) -----------

REPLAY = LIVE.parent / "live_20261020_replay"


def replay_release(name):
    return parse_release(json.loads((REPLAY / name).read_text()))


def test_zero_value_on_tender_and_every_lot_reads_as_not_stated():
    opp = normalise_release(replay_release("zero_value.json"))
    assert (opp.value_min, opp.value_max, opp.currency) == (None, None, None)
    assert {"value_missing", "value_stated_as_zero"} <= set(opp.quality_flags)
    assert "value_is_gross" not in opp.quality_flags


def test_zero_tender_total_falls_back_to_lot_values():
    raw = replay_release("zero_value.json")
    raw.payload["tender"]["lots"][0]["value"] = {"amount": 40000, "currency": "GBP"}
    opp = normalise_release(raw)
    assert (opp.value_max, opp.currency) == (40000.0, "GBP")
    assert "value_missing" not in opp.quality_flags


def test_partial_corrigendum_takes_its_stated_deadline_and_no_buyer_region():
    opp = normalise_release(replay_release("corrigendum_partial.json"))
    assert opp.notice_type == "tenderUpdate"
    assert opp.deadline_at == datetime(2026, 10, 23, 11, tzinfo=UTC)
    assert opp.regions == []  # the buyer's office is not where the work is
    assert {"partial_update", "deadline_from_corrigendum"} <= set(opp.quality_flags)


def test_partial_corrigendum_keeps_what_it_did_not_change():
    store = SqliteStore()
    when = datetime(2026, 10, 20, tzinfo=UTC)
    for name in ("corrigendum_original.json", "corrigendum_partial.json"):
        raw = replay_release(name)
        store.add_raw(raw, when)
        assert store.upsert_opportunity(normalise_release(raw), when) in ("new", "updated")
    row = store.get_opportunity("uk_fts", "ocds-h6vhtk-06f476")
    assert row["version"] == 2
    assert json.loads(row["changed_fields"]) == ["deadline_at", "deadline_raw"]
    assert row["deadline_at"] == "2026-10-23T11:00:00+00:00"
    assert (row["value_max"], row["status"]) == (650000.0, "open")
    assert json.loads(row["regions"]) == ["UKM"]
    codes = [c["code"] for c in json.loads(row["classifications"])]
    assert codes == ["73000000", "72222300", "33693300"]
