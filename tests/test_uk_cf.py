"""Contracts Finder adapter on SYNTHETIC pages (tests/fixtures/uk_cf/synthetic_run): the host
was not reachable, so these test the adapter's logic against guessed shapes, not the live API."""

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest
from conftest import ScriptedTransport, client_for
from test_store_contract import BACKENDS, fresh

from biddue.cli import ReplayTransport, main
from biddue.digest import build_digest, render_text
from biddue.http import Response
from biddue.ingest import run_ingest
from biddue.lookup import reindex, resolve
from biddue.models import RawRelease
from biddue.rubric import load_ruleset
from biddue.sources.base import Rejected
from biddue.sources.uk_cf import (
    UkContractsFinder,
    normalise_release,
    notice_guid,
    parse_release,
    release_identifiers,
)

SYNTHETIC = Path(__file__).parent / "fixtures" / "uk_cf" / "synthetic_run"
WINDOW = (datetime(2026, 10, 13, tzinfo=UTC), datetime(2026, 10, 15, tzinfo=UTC))
WHEN = datetime(2026, 10, 14, 9, tzinfo=UTC)
G1 = "5b0e2f9a-3c41-4d7e-9a2b-1f6c8d0e4a11"
G2 = "7c1d3e5f-8a92-4b0c-b1d2-3e4f5a6b7c22"
G3 = "9e2f4a6b-0c13-4d5e-8f60-7a8b9c0d1e33"
G4 = "1a3b5c7d-9e0f-4a1b-a2c3-d4e5f6a7b844"


class Recording(ReplayTransport):
    def __init__(self):
        super().__init__(SYNTHETIC)
        self.urls = []

    def __call__(self, url, timeout, **request):
        self.urls.append(url)
        return super().__call__(url, timeout, **request)


def ingest(store, transport=None):
    source = UkContractsFinder(client=client_for(transport or ReplayTransport(SYNTHETIC)))
    return run_ingest(source, store, *WINDOW, clock=lambda: WHEN)


@pytest.mark.parametrize("kind", BACKENDS)
def test_synthetic_pages_ingest_on_both_backends(kind):
    store = fresh(kind)
    report = ingest(store)
    assert report.status == "ok"
    counts = (report.fetched, report.new, report.updated, report.raw_only, report.rejected)
    assert counts == (6, 3, 1, 1, 1)
    assert store.count("raw_releases") == 5 and store.count("opportunities") == 3
    assert store.last_watermark("uk_cf") == WINDOW[1]
    assert store.last_watermark("uk_fts") is None  # its own watermark, never Find a Tender's
    store.close()


def test_the_request_and_paging():
    transport = Recording()
    store = fresh("sqlite")
    assert ingest(store, transport).requests_made == 2  # page 2 has no next link: done
    first = transport.urls[0]
    assert first.startswith("https://www.contractsfinder.service.gov.uk/Published/Notices/OCDS/")
    assert "publishedFrom=2026-10-13T00%3A00%3A00Z" in first and "limit=100" in first
    assert transport.urls[1].endswith("cursor=SYNTHETIC-2")


def test_fields_normalise_into_the_shared_table():
    store = fresh("sqlite")
    ingest(store)
    amended = store.get_opportunity("uk_cf", f"ocds-b5fd17-{G1}")
    assert amended["version"] == 2
    assert json.loads(amended["changed_fields"]) == ["deadline_at", "deadline_raw", "description"]
    assert amended["deadline_at"] == "2026-11-13T12:00:00+00:00"
    assert json.loads(amended["eligibility"]) == ["SME"]  # tender-level suitability
    assert amended["url"] == f"https://www.contractsfinder.service.gov.uk/Notice/{G1}"
    assert (amended["country"], amended["value_max"], amended["currency"]) == ("GB", 85000.0, "GBP")
    gross = store.get_opportunity("uk_cf", f"ocds-b5fd17-{G2}")
    assert json.loads(gross["quality_flags"]) == [
        "check_source_fields_unverified", "value_is_gross", "deadline_time_missing"]  # fmt: skip
    naive = store.get_opportunity("uk_cf", f"ocds-b5fd17-{G4}")
    assert naive["deadline_at"] == "2026-11-20T17:00:00+00:00"  # 17:00 GMT
    assert "deadline_tz_assumed_uk" in json.loads(naive["quality_flags"])
    assert store.get_opportunity("uk_cf", f"ocds-b5fd17-{G3}") is None  # award: raw only


def test_parse_and_normalise_are_strict_and_pure():
    assert isinstance(parse_release("nope"), Rejected)
    assert parse_release({"id": "x", "tag": ["tender"]}).reason == "missing id or ocid"
    bare = RawRelease("uk_cf", "rel-1", "ocds-b5fd17-noguid", None, ("tender",),
                      {"tender": {"title": "No GUID anywhere"}})  # fmt: skip
    opp = normalise_release(bare)
    assert opp.url is None and "notice_link_missing" in opp.quality_flags
    assert notice_guid(bare) is None and release_identifiers(bare)[0].scheme == "ocid"
    from_tender = RawRelease("uk_cf", "rel-2", "ocds-b5fd17-x", None, ("tender",),
                             {"tender": {"id": G2.upper()}})  # fmt: skip
    assert notice_guid(from_tender) == G2
    assert normalise_release(RawRelease("uk_cf", "r", "o", None, ("award",), {})) is None


def test_lookup_resolves_contracts_finder_references():
    store = fresh("sqlite")
    ingest(store)
    assert resolve(store, G1).ocid == f"ocds-b5fd17-{G1}"
    by_link = resolve(store, f"https://www.contractsfinder.service.gov.uk/Notice/{G2}")
    assert (by_link.status, by_link.source) == ("found", "uk_cf")
    award = resolve(store, f"ocds-b5fd17-{G3}")
    assert award.status == "tender_not_stored"
    missing = resolve(store, "0f0f0f0f-0000-4000-8000-000000000000")
    assert missing.status == "not_found" and "--source uk_cf" in missing.message
    before = store.count("identifiers")
    store.clear_identifiers()
    assert reindex(store) == before


def test_digest_asks_a_human_to_check_unverified_source_fields():
    store = fresh("sqlite")
    ingest(store)
    rules = load_ruleset("config/rules/example_uk_building_services.yaml")
    text = render_text(build_digest(store, rules, WHEN))
    assert "[T1] Fire risk assessments for council housing (SYNTHETIC)" in text
    assert "Check:    check_source_fields_unverified" in text
    assert "Value:    £85,000\n" in text  # no VAT basis claimed for an unverified source
    assert "Open Government Licence v3.0" in text


def test_cli_ingest_and_a_failed_fetch_is_partial(tmp_path, capsys):
    db = str(tmp_path / "cf.db")
    args = ["ingest", "--source", "uk_cf", "--replay-dir", str(SYNTHETIC), "--db", db,
            "--since", "2026-10-13T00:00:00", "--until", "2026-10-15T00:00:00"]  # fmt: skip
    assert main(args) == 0
    assert capsys.readouterr().out.startswith("[uk_cf] ok: fetched 6, new 3, updated 1")
    store = fresh("sqlite")

    def refused(url, timeout, **request):
        return Response(503, {}, b"")

    source = UkContractsFinder(client=client_for(refused))
    report = run_ingest(source, store, *WINDOW, clock=lambda: WHEN)
    assert report.status == "partial" and store.last_watermark("uk_cf") is None


def test_every_output_says_a_contracts_finder_item_is_unverified(tmp_path, capsys):
    from biddue.digest import alert_text, collect, render_html
    from biddue.monday import field_values
    from biddue.replay import Label, render_report, render_summary, run_replay

    store = fresh("sqlite")
    ingest(store)
    rules = load_ruleset("config/rules/example_uk_building_services.yaml")
    note = "UNVERIFIED SOURCE: Contracts Finder data, not yet checked against the live service"
    digest = build_digest(store, rules, WHEN)
    assert render_text(digest).count(note) == 1  # the one T1 item
    assert note in render_html(digest)
    item = next(i for i in collect(store, rules, WHEN, None) if i.verdict.tier == "T1")
    alert = alert_text(item, WHEN)
    assert alert.startswith("Amended T1 today (UNVERIFIED SOURCE):") and note in alert
    assert field_values(item)["reasons"].startswith(note)
    report = run_replay(store, rules, [Label(f"ocds-b5fd17-{G1}", "bid")], ("T1",), WHEN)
    text = render_report(report)
    assert "not yet checked against the live service (1 of 1 items)" in text
    assert "provisional" in render_summary(report)
    db = tmp_path / "cf.db"
    ingest(fresh_file(db))
    args = ["score", "--db", str(db), "--rules", "config/rules/example_uk_building_services.yaml",
            "--now", "2026-10-14T10:00:00"]  # fmt: skip
    assert main(args) == 0 and main([*args, "--explain"]) == 0
    out = capsys.readouterr().out
    assert out.count("[UNVERIFIED SOURCE]") == 6  # 3 items, listed then explained


def test_find_a_tender_items_never_carry_the_warning():
    from test_uk_rules import NOW, RULES, sample_store

    text = render_text(build_digest(sample_store(), load_ruleset(RULES), NOW))
    assert "UNVERIFIED" not in text


def fresh_file(path):
    from biddue.store import SqliteStore

    return SqliteStore(str(path))


def test_cf_next_link_off_host_is_refused_and_ids_must_be_text():
    page = json.loads((SYNTHETIC / "page_1.json").read_text())
    page["links"] = {"next": "https://www.find-tender.service.gov.uk/api/1.0/x?cursor=2"}
    transport = ScriptedTransport([Response(200, {}, json.dumps(page).encode())])
    store = fresh("sqlite")
    report = run_ingest(UkContractsFinder(client=client_for(transport)), store, *WINDOW)
    assert report.status == "partial"
    assert "refused next page on another host" in report.errors[0]
    assert transport.calls == 1
    rejected = parse_release({"ocid": "ocds-b5fd17-x", "id": {"guid": "x"}, "tag": ["tender"]})
    assert isinstance(rejected, Rejected) and rejected.reason == "id or ocid is not text"
