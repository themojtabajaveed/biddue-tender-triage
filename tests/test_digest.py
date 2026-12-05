from datetime import UTC, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
import yaml
from test_replay_verdicts import replay_store

from biddue.cli import main
from biddue.digest import (
    build_digest,
    pending_alerts,
    render_html,
    render_text,
    when,
    write_alerts,
    write_digest,
)
from biddue.models import Classification, Opportunity
from biddue.rubric import load_ruleset
from biddue.store import SqliteStore

ROOT = Path(__file__).parent.parent
RULES = ROOT / "config/rules/example_govcon_it.yaml"
EASTERN = ZoneInfo("America/New_York")
NOW = datetime(2026, 10, 20, 12, tzinfo=UTC)


def ruleset():
    return load_ruleset(RULES)


def t1_opp(ref="X26Q0001", **overrides):
    fields = dict(
        source="us_email_alerts", source_ref=ref, release_id=f"{ref}#0", release_date=NOW,
        notice_type="solicitation", title="Cloud migration", description="Cloud migration work.",
        buyer_name="Army", country="US", classifications=[Classification("NAICS", "541512")],
        eligibility=["SB"], deadline_at=NOW + timedelta(days=20), status="open",
        url="https://example.gov/x", origin="govtribe",
    )  # fmt: skip
    fields.update(overrides)
    return Opportunity(**fields)


def test_digest_sections_counts_and_footer():
    digest = build_digest(replay_store(), ruleset(), NOW)
    assert digest.counts == {"items": 10, "new": 10, "changed": 0, "T1": 1, "T2": 2, "T3": 7}
    text = render_text(digest, EASTERN)
    t1, t2 = text.index("== T1 (score 90 and over): 1 "), text.index("== T2 (score 70 to 89): 2 ")
    assert t1 < t2 < text.index("== T3: 7 skipped by your rules")
    assert "[T1] Cloud Migration Support Services" in text
    assert "Deadline: Mon 23 Nov 2026 14:00 EST (34 days left)" in text
    assert "+40 Core NAICS" in text and "Seen in:  bidspeed, govtribe" in text
    assert "- 5 x not_us" in text and "- 1 x restricted_set_aside" in text
    assert "check_conflict:deadline_at" in text
    assert "not predictions of winning" in text and "Nothing was emailed or posted" in text
    assert "Open Government Licence v3.0" in text
    assert "AI: not used (rules only)" in text


@pytest.mark.parametrize(
    "hours, words",
    [(-1, "passed"), (0.5, "under a day left"), (25, "1 day left"), (13.6 * 24, "13 days left"),
     (14 * 24, "14 days left")],
)  # fmt: skip
def test_days_left_round_down_like_the_rules(hours, words):
    store = SqliteStore()
    store.upsert_opportunity(t1_opp(deadline_at=NOW + timedelta(hours=hours)), NOW)
    item = build_digest(store, ruleset(), NOW).items[0]
    assert when(item, NOW).endswith(f"({words})")


def test_deadlines_are_shown_in_uk_time_by_default():
    digest = build_digest(replay_store(), ruleset(), NOW)
    assert "Deadline: Mon 23 Nov 2026 19:00 GMT (34 days left)" in render_text(digest)
    store = SqliteStore()
    store.upsert_opportunity(t1_opp(deadline_at=datetime(2026, 10, 24, 11, tzinfo=UTC)), NOW)
    text = render_text(build_digest(store, ruleset(), NOW))
    assert "Sat 24 Oct 2026 12:00 BST (3 days left)" in text  # 3.96 days: rounded down


def test_digest_only_covers_what_is_new_or_changed_since_the_last_one(tmp_path):
    store = replay_store()
    write_digest(store, build_digest(store, ruleset(), NOW), tmp_path)
    later = build_digest(store, ruleset(), NOW + timedelta(hours=24))
    assert later.counts["items"] == 0
    store.upsert_opportunity(t1_opp(), NOW + timedelta(hours=25))
    amended = t1_opp(release_id="X26Q0001#1", revision=1, deadline_at=NOW + timedelta(days=27))
    store.upsert_opportunity(amended, NOW + timedelta(hours=26))
    next_day = build_digest(store, ruleset(), NOW + timedelta(hours=27))
    assert next_day.counts["new"] == 1  # new since the last digest, amended once already


def test_changed_section_lists_amended_fields(tmp_path):
    store = SqliteStore()
    store.upsert_opportunity(t1_opp(), NOW)
    write_digest(store, build_digest(store, ruleset(), NOW), tmp_path)
    amended = t1_opp(release_id="X26Q0001#1", revision=1, deadline_at=NOW + timedelta(days=27))
    store.upsert_opportunity(amended, NOW + timedelta(hours=1))
    text = render_text(build_digest(store, ruleset(), NOW + timedelta(hours=2)))
    assert "== Changed since the last digest" in text
    assert "- Cloud migration (v2): deadline_at, revision" in text


def test_deadline_wording():
    store = SqliteStore()
    store.upsert_opportunity(t1_opp("A26Q0001", deadline_at=None), NOW)
    store.upsert_opportunity(
        t1_opp("B26Q0001", deadline_at=datetime(2026, 11, 20, 5, tzinfo=UTC),
               quality_flags=["deadline_time_missing"]), NOW)  # fmt: skip
    text = render_text(build_digest(store, ruleset(), NOW), EASTERN)
    assert "deadline unknown, check the notice" in text
    assert "Fri 20 Nov 2026 00:00 EST (30 days left), time not stated" in text


def test_untrusted_text_and_links_are_escaped():
    store = SqliteStore()
    hostile = t1_opp(title="<script>alert(1)</script> Cloud [x](javascript:alert(1))",
                     url="javascript:alert(1)")  # fmt: skip
    store.upsert_opportunity(hostile, NOW)
    digest = build_digest(store, ruleset(), NOW)
    html_out = render_html(digest)
    assert "<script>" not in html_out and "&lt;script&gt;" in html_out
    assert "href='javascript" not in html_out and 'href="javascript' not in html_out
    text = render_text(digest)
    assert "Notice:   no plain web link; ref X26Q0001" in text  # never shown as a link


def test_control_characters_in_notice_text_are_dropped():
    store = SqliteStore()
    store.upsert_opportunity(t1_opp(title="Cloud\x1b[2J\u202emigration\r\nFake:\x9b line"), NOW)
    text = render_text(build_digest(store, ruleset(), NOW))
    assert "[T1] Cloud [2J migration Fake: line" in text
    assert not any(c in text for c in "\x1b\u202e\r\x9b")


def test_files_are_written_and_the_digest_recorded(tmp_path):
    store = replay_store()
    path = write_digest(store, build_digest(store, ruleset(), NOW), tmp_path)
    assert path.name == "digest-2026-10-20-1300.txt" and path.with_suffix(".html").exists()
    assert store.last_digest_at() == NOW


def test_t1_alerts_once_per_version_and_again_after_an_amendment(tmp_path):
    store = replay_store()
    first = write_alerts(store, pending_alerts(store, ruleset(), NOW), NOW, tmp_path)
    assert [p.name for p in first] == ["alert-T1-W912DY26R0012-v2.txt"]
    alert = first[0].read_text()
    assert alert.startswith("Amended T1 today: Cloud Migration Support Services")
    assert "Notice:   https://" in alert and "Nothing was emailed or posted" in alert
    assert pending_alerts(store, ruleset(), NOW) == []
    store.upsert_opportunity(t1_opp("W912DY26R0012", release_id="z", revision=3,
                                    deadline_at=NOW + timedelta(days=40)), NOW)  # fmt: skip
    again = pending_alerts(store, ruleset(), NOW)
    assert [(i.verdict.source_ref, i.version) for i in again] == [("W912DY26R0012", 3)]


def test_no_alert_once_the_deadline_has_passed():
    store = SqliteStore()
    store.upsert_opportunity(t1_opp(deadline_at=NOW + timedelta(days=20)), NOW)
    assert len(pending_alerts(store, ruleset(), NOW)) == 1
    assert pending_alerts(store, ruleset(), NOW + timedelta(days=21)) == []


def test_cli_digest_and_alerts(tmp_path, capsys):
    replay_store(tmp_path).close()
    db = str(tmp_path / "replay.db")
    common = [
        "--db",
        db,
        "--rules",
        str(RULES),
        "--now",
        "2026-10-20T12:00:00",
        "--out",
        str(tmp_path / "out"),
    ]
    assert main(["digest", *common]) == 0
    out = capsys.readouterr().out
    assert "digest written" in out and "Nothing was emailed or posted" in out
    assert list((tmp_path / "out").glob("digest-*.txt"))
    with pytest.raises(SystemExit):
        main(["digest", *common, "--tz", "Not/AZone"])
    assert main(["alerts", *common]) == 0
    assert "1 alert(s) written" in capsys.readouterr().out
    assert main(["alerts", *common]) == 0
    assert "0 alert(s) written" in capsys.readouterr().out


def test_workflow_is_manual_only_until_the_owner_says_yes():
    workflow = yaml.safe_load((ROOT / ".github/workflows/biddue-daily.yml").read_text())
    triggers = workflow[True]  # YAML 1.1 reads the key `on` as True
    assert set(triggers) == {"workflow_dispatch"}
    assert workflow["permissions"] == {"contents": "read"}
