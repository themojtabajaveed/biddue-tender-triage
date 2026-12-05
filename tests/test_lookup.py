"""Past-pick lookup on real recorded notices (sample_uk_20261013, live_20261020 and the
corrigendum pair in live_20261020_replay)."""

import copy
import json
from datetime import UTC, datetime
from pathlib import Path

import pytest
from conftest import client_for
from test_replay_verdicts import replay_store
from test_store_contract import BACKENDS, fresh

from biddue.cli import ReplayTransport, main
from biddue.ingest import run_ingest
from biddue.lookup import find, reindex, resolve, resolve_labels
from biddue.refs import Ref, parse_ref
from biddue.replay import LabelError, load_labels
from biddue.sources.uk_fts import UkFindATender, parse_release, release_identifiers

FTS = Path(__file__).parent / "fixtures" / "uk_fts"
SAMPLE = FTS / "sample_uk_20261013"
CORRIGENDUM = FTS / "live_20261020_replay"
WHEN = datetime(2026, 10, 20, 9, tzinfo=UTC)
WINDOW = (datetime(2026, 10, 1, tzinfo=UTC), datetime(2026, 10, 20, 8, tzinfo=UTC))


class Releases(UkFindATender):
    """Serves single recorded releases, in the order given."""

    def __init__(self, *releases):
        super().__init__(client=client_for(ReplayTransport(SAMPLE)))
        self.releases = releases

    def fetch(self, window_from, window_to):
        for release in self.releases:
            yield parse_release(release)


def release(name):
    return json.loads((CORRIGENDUM / name).read_text())


def filled(store, corrigendum=("corrigendum_original.json", "corrigendum_partial.json")):
    for directory in (SAMPLE, FTS / "live_20261020"):
        source = UkFindATender(client=client_for(ReplayTransport(directory)))
        run_ingest(source, store, *WINDOW, clock=lambda: WHEN)
    extra = Releases(*(release(n) for n in corrigendum))
    run_ingest(extra, store, *WINDOW, clock=lambda: WHEN)
    return store


@pytest.fixture(scope="module")
def store():
    return filled(fresh("sqlite"))


# --- parse_ref ---------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "text, kind, value",
    [
        ("098747-2026", "fts_notice", "098747-2026"),
        ("98747/2026", "fts_notice", "098747-2026"),
        (" 098747 \u2013 2026 ", "fts_notice", "098747-2026"),
        ("2026/S 000-098747", "fts_notice", "098747-2026"),
        ("ocds-h6vhtk-078b5a", "ocid", "ocds-h6vhtk-078b5a"),
        ("OCDS-H6VHTK-078B5A", "ocid", "ocds-h6vhtk-078B5A"),
        ("https://www.find-tender.service.gov.uk/Notice/098747-2026", "fts_notice", "098747-2026"),
        ("https://www.find-tender.service.gov.uk/Notice/098747-2026?origin=x", "fts_notice",
         "098747-2026"),
        ("https://api.publiccontractsscotland.gov.uk/v1/Notice?id=ocds-r6ebe6-0000842316", "ocid",
         "ocds-r6ebe6-0000842316"),
        ("3F2A1B9C-1111-2222-3333-444455556666", "cf_notice",
         "3f2a1b9c-1111-2222-3333-444455556666"),
        ("CCHA-0328", "buyer_ref", "CCHA0328"),
        ("ccha 0328", "buyer_ref", "CCHA0328"),
        ("06f476", "invalid", ""),
        ("Highways maintenance", "invalid", ""),
        ("https://evil.example/Notice/098747-2026", "invalid", ""),
        ("javascript:alert(1)", "invalid", ""),
    ],
)  # fmt: skip
def test_parse_ref(text, kind, value):
    ref = parse_ref(text)
    assert (ref.kind, ref.value) == (kind, value)
    assert ref.text == text


def test_parse_ref_placeholders_are_not_references():
    assert all(parse_ref(t) is None for t in ("", "  ", None, "N/A", "tbd", "TBC", "-"))


def test_parse_ref_hints_and_sources():
    assert "did you mean ocds-h6vhtk-06f476?" in parse_ref("06f476").note
    assert parse_ref("ocds-h6vhtk-078b5a").source == "uk_fts"
    assert parse_ref("ocds-r6ebe6-0000842316").source == "pcs"
    assert parse_ref("2026/S 000-098747").note.startswith("converted")


# --- identifiers -------------------------------------------------------------------------------


def test_identifiers_of_a_live_tender_notice():
    page = json.loads((FTS / "live_20261020" / "all_stages_page_2.json").read_text())
    tender = next(r for r in page["releases"] if r["id"] == "098747-2026")
    found = {(i.scheme, i.value) for i in release_identifiers(parse_release(tender))}
    assert found == {
        ("fts_notice", "098747-2026"),
        ("ocid", "ocds-h6vhtk-078b5a"),
        ("buyer_ref", "CCHA0328"),
        ("tender_notice_doc", "098747-2026"),
    }


def test_no_buyer_reference_when_tender_id_is_the_ocid_and_canonical_link_is_kept():
    found = {(i.scheme, i.value) for i in release_identifiers(parse_release(release(
        "corrigendum_partial.json")))}  # fmt: skip
    assert found == {
        ("fts_notice", "098689-2026"),
        ("ocid", "ocds-h6vhtk-06f476"),
        ("canonical", "ocds-r6ebe6-0000842316"),
    }


def test_identifiers_survive_an_odd_payload():
    raw = parse_release({"id": "1-2026", "ocid": "ocds-h6vhtk-x", "tag": ["tender"],
                         "tender": "not an object", "links": ["nope"]})  # fmt: skip
    assert {i.scheme for i in release_identifiers(raw)} == {"fts_notice", "ocid"}


# --- resolve -----------------------------------------------------------------------------------


@pytest.mark.parametrize("kind", BACKENDS)
def test_resolve_on_both_backends(kind):
    store = filled(fresh(kind))
    by_notice = resolve(store, "96730/2026")
    assert (by_notice.status, by_notice.ocid) == ("found", "ocds-h6vhtk-077bad")
    assert by_notice.title == "Fire Risk Assessments - Domestic"
    assert resolve(store, "OCDS-H6VHTK-077BAD").flags == ["matched_ignoring_case", "regime:pa2023"]
    assert resolve(store, "ccha 0328").ocid == "ocds-h6vhtk-078b5a"
    assert store.count("identifiers") > 2 * 79
    store.close()


def test_a_corrigendum_number_resolves_to_its_procurement(store):
    r = resolve(store, "098689-2026")
    assert (r.status, r.ocid, r.named_stage) == ("found", "ocds-h6vhtk-06f476", "tenderUpdate")
    assert r.releases == ["084863-2026", "098689-2026"]
    assert r.flags == ["named_corrigendum", "regime:pcr2015"]
    row = store.get_opportunity("uk_fts", r.ocid)
    assert (row["value_max"], row["status"], row["version"]) == (650000.0, "open", 2)


def test_a_public_contracts_scotland_reference_resolves_through_the_syndicated_copy(store):
    r = resolve(
        store, "https://api.publiccontractsscotland.gov.uk/v1/Notice?id=ocds-r6ebe6-0000842316"
    )
    assert (r.status, r.ocid) == ("found", "ocds-h6vhtk-06f476")
    assert "syndicated_from_pcs" in r.flags


def test_a_direct_award_has_no_tender_to_score(store):
    r = resolve(store, "096779-2026")
    assert (r.status, r.ocid) == ("no_tender_notice", "ocds-h6vhtk-07870a")
    assert {"named_award_notice", "direct_award"} <= set(r.flags)


def test_an_award_whose_tender_was_never_ingested(store):
    r = resolve(store, "098752-2026")
    assert (r.status, r.ocid) == ("tender_not_stored", "ocds-h6vhtk-06ba50")
    assert r.title == "Hired Plant Equipment"
    assert "ingest the window" in r.message


def test_a_corrigendum_stored_without_its_original_is_flagged():
    store = filled(fresh("sqlite"), corrigendum=("corrigendum_partial.json",))
    r = resolve(store, "098689-2026")
    assert r.status == "found" and "partial_update_without_original" in r.flags


def test_a_reference_two_buyers_share_is_ambiguous():
    store = fresh("sqlite")
    first = release("corrigendum_original.json")
    first["tender"]["id"] = "LOT-2026-01"
    second = copy.deepcopy(first)
    second["id"], second["ocid"] = "000001-2026", "ocds-h6vhtk-other1"
    run_ingest(Releases(first, second), store, *WINDOW, clock=lambda: WHEN)
    r = resolve(store, "LOT 2026 01")
    assert r.status == "ambiguous"
    assert [c["ocid"] for c in r.candidates] == ["ocds-h6vhtk-06f476", "ocds-h6vhtk-other1"]


@pytest.mark.parametrize(
    "text, status",
    [("", "invalid"), ("N/A", "invalid"), ("06f476", "invalid"), ("999999-2026", "not_found"),
     ("ocds-h6vhtk-zzzzzz", "not_found"), ("NOPE-0001", "not_found"),
     ("3f2a1b9c-1111-2222-3333-444455556666", "not_found"),
     ("ocds-b5fd17-3f2a1b9c-1111-2222-3333-444455556666", "not_found")],
)  # fmt: skip
def test_what_cannot_be_resolved_says_why(store, text, status):
    r = resolve(store, text)
    assert r.status == status and r.ocid is None and r.message


def test_us_solicitation_numbers_and_fingerprints_resolve_as_stored():
    store = replay_store()
    assert resolve(store, "W912DY-26-R-0012").ocid == "W912DY26R0012"
    assert resolve(store, "FP-B4CC93EA46AA4E7A").ocid == "FP-B4CC93EA46AA4E7A"


def test_reindex_rebuilds_the_index_from_raw_releases():
    store = filled(fresh("sqlite"))
    before = store.count("identifiers")
    store.clear_identifiers()
    assert resolve(store, "CCHA-0328").status == "not_found"
    assert reindex(store) == before == store.count("identifiers")
    assert resolve(store, "CCHA-0328").status == "found"


def test_find_lists_candidates_without_writing(store):
    found = find(store, "fire risk", buyer="lancashire")
    assert [m["ocid"] for m in found] == ["ocds-h6vhtk-077bad"]
    assert find(store, "no such words anywhere") == []


# --- labels files ------------------------------------------------------------------------------


def test_labels_keyed_by_notice_numbers_become_labels_replay_reads(store, tmp_path):
    picks = tmp_path / "picks.csv"
    picks.write_text(
        "# synthetic picks\n"
        "ref,decision,split,decided_at,note\n"
        "096730-2026,bid,holdout,2026-10-14T09:00:00+00:00,fire risk\n"
        "https://www.find-tender.service.gov.uk/Notice/096730-2026,bid,holdout,,again\n"
        "098689-2026,no_bid,tune,,corrigendum number\n"
        "096779-2026,no_bid,tune,,direct award\n"
        '999999-2026,bid,,,"not, stored"\n'
    )
    out = tmp_path / "labels.csv"
    results = resolve_labels(store, picks, out)
    assert [r.status for r in results] == [
        "found", "found", "found", "no_tender_notice", "not_found"]  # fmt: skip
    labels = load_labels(out)
    assert [(lb.source_ref, lb.decision, lb.split) for lb in labels] == [
        ("ocds-h6vhtk-077bad", "bid", "holdout"),
        ("ocds-h6vhtk-06f476", "no_bid", "tune"),
    ]
    assert labels[0].decided_at == datetime(2026, 10, 14, 9, tzinfo=UTC)
    text = out.read_text()
    assert "096730-2026 + https://www.find-tender.service.gov.uk/Notice/096730-2026" in text
    assert "merged_duplicate" in text
    assert "# UNRESOLVED no_tender_notice: 096779-2026,no_bid,tune,,direct award" in text
    assert '# UNRESOLVED not_found: 999999-2026,bid,,,"not, stored"' in text


def test_two_numbers_for_one_procurement_with_different_decisions_is_an_error(store, tmp_path):
    picks = tmp_path / "picks.csv"
    picks.write_text("ref,decision\n084863-2026,bid\n098689-2026,no_bid\n")
    with pytest.raises(LabelError, match="same procurement as 084863-2026"):
        resolve_labels(store, picks, tmp_path / "out.csv")


@pytest.mark.parametrize(
    "body, match",
    [("ref,choice\n1-2026,bid\n", "needs the columns"), ("ref,decision\n1-2026,maybe\n", "bid or"),
     ("ref,decision,split\n1-2026,bid,test\n", "split"),
     ("ref,decision,decided_at\n1-2026,bid,last tuesday\n", "row 2: bad decided_at")],
)  # fmt: skip
def test_bad_label_files_are_refused(store, tmp_path, body, match):
    picks = tmp_path / "picks.csv"
    picks.write_text(body)
    with pytest.raises(LabelError, match=match):
        resolve_labels(store, picks, tmp_path / "out.csv")


# --- CLI ---------------------------------------------------------------------------------------


@pytest.fixture
def db(tmp_path):
    path = tmp_path / "lookup.db"
    store = filled(fresh_file(path))
    store.close()
    return str(path)


def fresh_file(path):
    from biddue.store import SqliteStore

    return SqliteStore(str(path))


def test_cli_lookup_text_and_exit_codes(db, capsys):
    assert main(["lookup", "--db", db, "096730-2026"]) == 0
    out = capsys.readouterr().out
    assert "found" in out and "uk_fts:ocds-h6vhtk-077bad" in out and "1 of 1 resolved" in out
    assert main(["lookup", "--db", db, "096730-2026", "999999-2026"]) == 1
    assert main(["lookup", "--db", db]) == 2


def test_cli_lookup_json(db, capsys):
    assert main(["lookup", "--db", db, "--json", "098689-2026"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data[0]["ocid"] == "ocds-h6vhtk-06f476" and data[0]["ref"]["kind"] == "fts_notice"
    assert Ref(**data[0]["ref"]).value == "098689-2026"


def test_cli_lookup_labels_find_and_reindex(db, tmp_path, capsys):
    picks = tmp_path / "picks.csv"
    picks.write_text("ref,decision\n096730-2026,bid\n")
    out = tmp_path / "labels.csv"
    assert main(["lookup", "--db", db, "--labels", str(picks), "--out", str(out)]) == 0
    assert load_labels(out)[0].source_ref == "ocds-h6vhtk-077bad"
    assert main(["lookup", "--db", db, "--labels", str(picks)]) == 2
    assert main(["lookup", "--db", db, "--find", "fire risk"]) == 0
    assert "ocds-h6vhtk-077bad" in capsys.readouterr().out
    assert main(["reindex", "--db", db]) == 0
    assert "reindexed:" in capsys.readouterr().out


def test_cli_output_never_carries_control_characters(tmp_path, capsys):
    store = fresh_file(tmp_path / "hostile.db")
    hostile = release("corrigendum_original.json")
    hostile["tender"]["title"] = "Survey\x1b]0;owned\x07 work\x9b2J \u202eevil"
    run_ingest(Releases(hostile), store, *WINDOW, clock=lambda: WHEN)
    store.close()
    db = str(tmp_path / "hostile.db")
    assert main(["lookup", "--db", db, "084863-2026"]) == 0
    assert main(["lookup", "--db", db, "--find", "survey"]) == 0
    assert main(["lookup", "--db", db, "--json", "084863-2026"]) == 0
    out = capsys.readouterr().out
    assert "Survey" in out and not any(c in out for c in "\x1b\x07\x9b\u202e")


def test_a_picks_file_saved_by_excel_is_read(store, tmp_path):
    picks = tmp_path / "picks.csv"
    picks.write_bytes(b"\xef\xbb\xbfref,decision\r\n096730-2026,bid\r\n")  # BOM, CRLF
    out = tmp_path / "labels.csv"
    assert [r.status for r in resolve_labels(store, picks, out)] == ["found"]
    labels = tmp_path / "excel_labels.csv"
    labels.write_bytes(out.read_text().replace("\n", "\r\n").encode("utf-8-sig"))
    assert load_labels(labels)[0].source_ref == "ocds-h6vhtk-077bad"
