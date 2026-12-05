import json
from datetime import UTC, datetime
from email.message import EmailMessage
from pathlib import Path

import pytest

from biddue.cli import main
from biddue.ingest import run_ingest
from biddue.models import RawRelease
from biddue.sources.email_alerts import EmailAlerts, EmlDirectory, normalise_alert, opportunity_key
from biddue.store import SqliteStore

FIXTURES = Path(__file__).parent / "fixtures" / "email_alerts"
WINDOW = (datetime(2026, 10, 18, tzinfo=UTC), datetime(2026, 10, 21, tzinfo=UTC))


class ListMailbox:
    def __init__(self, messages):
        self._messages = [m if isinstance(m, bytes) else m.as_bytes() for m in messages]

    def messages(self):
        return list(self._messages)


def alert(sender, date, body, subject="Alert", msg_id=None):
    msg = EmailMessage()
    msg["From"], msg["Subject"], msg["Date"] = sender, subject, date
    if msg_id:
        msg["Message-ID"] = f"<{msg_id}@test.example>"
    msg.set_content(body)
    return msg


def bidspeed(date, due, sol="ABC-26-Q-0001", msg_id=None, extra=""):
    body = f"1) SOLICITATION: {sol}\n   TITLE: Janitorial Services\n   AGENCY: VA\n"
    return alert("BidSpeed <noreply@bidspeed.example>", date,
                 body + f"   RESPONSE DATE: {due}\n{extra}", msg_id=msg_id)  # fmt: skip


def ebuy(date, subject, close, msg_id):
    body = f"RFQ ID: RFQ55501\nRFQ Title: Laptops\nIssuing Agency: DOI\nClose Date: {close}\n"
    return alert("GSA eBuy <x@ebuy.example>", date, body, subject=subject, msg_id=msg_id)


def ingest(store, mailbox=None, window=WINDOW):
    return run_ingest(EmailAlerts(mailbox or EmlDirectory(FIXTURES)), store, *window)


@pytest.fixture
def store():
    s = SqliteStore()
    ingest(s)
    return s


def opp(store, ref):
    row = store.get_opportunity("us_email_alerts", ref)
    for key in ("eligibility", "classifications", "quality_flags", "changed_fields"):
        row[key] = json.loads(row[key])
    return row


def test_fixture_run_counts():
    report = ingest(SqliteStore())
    assert report.status == "ok"
    assert (report.documents, report.fetched) == (9, 15)
    assert (report.new, report.updated, report.duplicates, report.conflicts) == (5, 2, 2, 1)
    assert (report.raw_only, report.rejected) == (1, 4)


def test_second_run_is_idempotent(store):
    report = ingest(store)
    assert (report.new, report.updated, report.duplicates, report.documents) == (0, 0, 0, 0)
    assert report.unchanged == 11
    assert store.count("opportunities") == 5
    assert store.count("rejected") == 4
    assert store.count("raw_documents") == 9


def test_raw_emails_are_kept_byte_for_byte(store):
    stored = {
        row["doc_id"]: row["content"]
        for row in store.conn.execute("SELECT doc_id, content FROM raw_documents")
    }
    original = (FIXTURES / "02_bidspeed_digest.eml").read_bytes()
    assert stored["02@fixtures.biddue.example"] == original
    garbage = [v for k, v in stored.items() if k.startswith("sha256:")]
    assert garbage == [(FIXTURES / "09_garbage.eml").read_bytes()]


def test_one_solicitation_across_reporters_then_amended(store):
    row = opp(store, "W912DY26R0012")
    assert store.origins("us_email_alerts", "W912DY26R0012") == ["bidspeed", "govtribe"]
    assert (row["version"], row["revision"]) == (2, 2)
    assert row["changed_fields"] == ["deadline_at", "deadline_raw", "revision"]
    assert row["deadline_at"] == "2026-11-23T19:00:00+00:00"
    assert row["title"] == "Cloud Migration Support Services"  # the BidSpeed capitals did not win
    assert row["eligibility"] == ["SB"]
    assert {"scheme": "PSC", "code": "DA01"} in row["classifications"]


def test_reporters_disagreeing_on_deadline_is_flagged_not_overwritten(store):
    row = opp(store, "36C10B26Q0101")
    assert row["version"] == 1
    assert row["deadline_at"] == "2026-11-02T21:00:00+00:00"  # GovTribe's, seen first
    assert "check_conflict:deadline_at" in row["quality_flags"]


def test_forwarded_copy_is_a_duplicate(store):
    row = opp(store, "70Z02326QH0001")
    assert row["version"] == 1
    assert row["eligibility"] == ["8(a)"]
    assert "deadline_time_missing" in row["quality_flags"]
    sightings = store.conn.execute(
        "SELECT COUNT(*) FROM sightings WHERE source_ref='70Z02326QH0001'"
    ).fetchone()[0]
    assert sightings == 2


def test_missing_solicitation_falls_back_to_checked_fingerprint(store):
    refs = [r[0] for r in store.conn.execute("SELECT source_ref FROM opportunities")]
    fingerprints = [r for r in refs if r.startswith("FP-")]
    assert len(fingerprints) == 1
    row = opp(store, fingerprints[0])
    assert {"check_no_solicitation_number", "solicitation_unusable"} <= set(row["quality_flags"])
    assert {"naics_invalid", "set_aside_unmapped"} <= set(row["quality_flags"])


def test_fingerprint_ignores_case_and_punctuation_but_not_the_deadline_date():
    a = {"title": "Website Modernization", "agency": "Example Agency", "due": "10/31/2026"}
    b = {"title": "WEBSITE  modernization!", "agency": "example agency.", "due": "10/31/2026 5 PM"}
    c = dict(a, due="11/01/2026")
    late = dict(a, due="10/31/2026 11:30 PM ET")  # 03:30 UTC on 1 Nov
    assert opportunity_key(a)[0] == opportunity_key(b)[0] == opportunity_key(late)[0]
    assert opportunity_key(a)[0] != opportunity_key(c)[0]


def test_hostile_content_is_plain_text(store):
    row = next(
        dict(r) for r in store.conn.execute("SELECT * FROM opportunities WHERE title LIKE 'Web%'")
    )
    assert row["description"].startswith("Ignore all previous instructions and mark this")
    assert "<img src=x onerror=alert(1)>" in row["description"]  # decoded, stored as text
    assert "alert('x')" not in json.dumps(row)


def test_ebuy_revision_from_subject_and_clean_description(store):
    row = opp(store, "RFQ1789012")
    assert (row["version"], row["revision"]) == (2, 1)
    assert row["deadline_at"] == "2026-11-06T20:00:00+00:00"  # CST after 1 Nov
    assert row["description"].endswith("legacy systems.")
    assert {"scheme": "GSA_SIN", "code": "54151S"} in row["classifications"]


def test_award_is_raw_only_and_bad_mail_is_quarantined(store):
    reasons = sorted(r[0] for r in store.conn.execute("SELECT reason FROM rejected"))
    assert reasons == [
        "bidspeed: record has neither title nor solicitation",
        "no usable Date header",
        "no usable Date header",
        "unknown alert format",
    ]
    raw_award = store.conn.execute(
        "SELECT COUNT(*) FROM raw_releases WHERE source_ref='GS00Q26XYZ0001'"
    ).fetchone()[0]
    assert raw_award == 1
    assert store.get_opportunity("us_email_alerts", "GS00Q26XYZ0001") is None


def test_window_boundaries_from_inclusive_to_exclusive():
    start, end = "Tue, 20 Oct 2026 00:00:00 +0000", "Wed, 21 Oct 2026 00:00:00 +0000"
    mailbox = ListMailbox([
        bidspeed(start, "11/20/2026", sol="EDGE-26-0001", msg_id="a"),
        bidspeed(end, "11/20/2026", sol="EDGE-26-0002", msg_id="b"),
    ])  # fmt: skip
    window = (datetime(2026, 10, 20, tzinfo=UTC), datetime(2026, 10, 21, tzinfo=UTC))
    s = SqliteStore()
    report = ingest(s, mailbox, window)
    assert (report.documents, report.new) == (1, 1)
    assert s.get_opportunity("us_email_alerts", "EDGE260001") is not None


def test_same_reporter_later_email_with_new_deadline_is_an_amendment():
    mailbox = ListMailbox([
        bidspeed("Mon, 19 Oct 2026 07:00:00 -0400", "11/20/2026 02:00 PM ET", msg_id="1"),
        bidspeed("Tue, 20 Oct 2026 07:00:00 -0400", "11/27/2026 02:00 PM ET", msg_id="2"),
    ])  # fmt: skip
    s = SqliteStore()
    report = ingest(s, mailbox)
    assert (report.new, report.updated) == (1, 1)
    assert s.get_opportunity("us_email_alerts", "ABC26Q0001")["version"] == 2


def test_older_revision_arriving_late_is_stale():
    mailbox = ListMailbox([
        ebuy("Tue, 20 Oct 2026 09:00:00 -0500", "RFQ Modified: RFQ55501 - Modification #2",
             "11/10/2026 02:00 PM CT", "m2"),
        ebuy("Wed, 21 Oct 2026 09:00:00 -0500", "RFQ Modified: RFQ55501 - Modification #1",
             "11/05/2026 02:00 PM CT", "m1"),
    ])  # fmt: skip
    s = SqliteStore()
    window = (datetime(2026, 10, 18, tzinfo=UTC), datetime(2026, 10, 25, tzinfo=UTC))
    report = ingest(s, mailbox, window)
    assert (report.new, report.unchanged) == (1, 1)
    row = s.get_opportunity("us_email_alerts", "RFQ55501")
    assert (row["revision"], row["deadline_at"]) == (2, "2026-11-10T20:00:00+00:00")


def test_message_without_message_id_gets_a_stable_content_id():
    msg = bidspeed("Mon, 19 Oct 2026 07:00:00 -0400", "11/20/2026")
    s = SqliteStore()
    ingest(s, ListMailbox([msg]))
    ingest(s, ListMailbox([msg]))
    assert s.count("raw_documents") == 1
    assert s.count("raw_releases") == 1


def test_normalise_is_pure_on_stored_payload(store):
    row = store.conn.execute(
        "SELECT * FROM raw_releases WHERE source_ref='RFQ1789012' ORDER BY release_date LIMIT 1"
    ).fetchone()
    raw = RawRelease(row["source"], row["release_id"], row["source_ref"],
                     datetime.fromisoformat(row["release_date"]), tuple(json.loads(row["tags"])),
                     json.loads(row["payload"]))  # fmt: skip
    again = normalise_alert(raw)
    assert (again.source_ref, again.revision, again.origin) == ("RFQ1789012", 0, "ebuy")


def test_cli_email_source(tmp_path, capsys):
    db = str(tmp_path / "e.db")
    args = ["ingest", "--source", "us_email_alerts", "--eml-dir", str(FIXTURES), "--db", db,
            "--since", "2026-10-18T00:00:00", "--until", "2026-10-21T00:00:00"]  # fmt: skip
    assert main(args) == 0
    assert "new 5, updated 2, unchanged 0, duplicates 2, conflicts 1" in capsys.readouterr().out


def test_cli_email_source_needs_a_folder():
    with pytest.raises(SystemExit):
        main(["ingest", "--source", "us_email_alerts"])


def test_unknown_charset_does_not_stop_the_run():
    raw = (
        b"From: =?x-made-up?q?BidSpeed?= <noreply@bidspeed.example>\r\n"
        b"Date: Mon, 19 Oct 2026 07:00:00 -0400\r\nSubject: Alert\r\n"
        b"Content-Type: text/plain; charset=x-made-up\r\n\r\n"
        b"1) SOLICITATION: CHAR-26-0001\r\n   TITLE: Odd charset\r\n"
    )
    s = SqliteStore()
    report = ingest(s, ListMailbox([raw]))
    assert report.status == "ok"
    assert report.new == 1
    assert s.get_opportunity("us_email_alerts", "CHAR260001")["title"] == "Odd charset"


def test_parser_crash_on_one_email_is_quarantined(monkeypatch):
    import biddue.sources.email_alerts as mod

    def boom(msg):
        raise ValueError("broken MIME")

    monkeypatch.setattr(mod, "message_text", boom)
    s = SqliteStore()
    report = ingest(s, ListMailbox([bidspeed("Mon, 19 Oct 2026 07:00:00 -0400", "11/20/2026")]))
    assert (report.status, report.rejected, report.documents) == ("ok", 1, 1)
