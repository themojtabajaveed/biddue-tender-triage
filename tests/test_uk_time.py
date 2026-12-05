"""UK local time for deadlines and decision times, including both clocks changes of 2026:
forward at 01:00 GMT on Sun 29 Mar, back at 02:00 BST on Sun 25 Oct."""

from datetime import UTC, datetime, timedelta

import pytest

from biddue.models import Classification, Opportunity
from biddue.replay import Label, load_labels, render_report, run_replay
from biddue.rubric import load_ruleset, score
from biddue.sources.uk_fts import parse_datetime
from biddue.store import SqliteStore
from biddue.uk_time import read_uk_time

UK_RULES = "config/rules/example_uk_building_services.yaml"


def utc(*args):
    return datetime(*args, tzinfo=UTC)


@pytest.mark.parametrize(
    "text, expected, flags",
    [
        ("2026-10-14T09:00:00", utc(2026, 10, 14, 8), ["tz_assumed_uk"]),  # BST
        ("2026-01-14T09:00:00", utc(2026, 1, 14, 9), ["tz_assumed_uk"]),  # GMT
        ("2026-10-14", utc(2026, 10, 13, 23), ["time_missing"]),  # start of the UK day
        ("2026-10-14T09:00:00+00:00", utc(2026, 10, 14, 9), []),  # offset given: as written
        ("2026-10-14T09:00:00Z", utc(2026, 10, 14, 9), []),
        # clocks go back: 01:00 to 01:59 happens twice; the first (BST) reading, flagged
        ("2026-10-25T00:59:00", utc(2026, 10, 24, 23, 59), ["tz_assumed_uk"]),
        ("2026-10-25T01:30:00", utc(2026, 10, 25, 0, 30), ["tz_assumed_uk", "ambiguous_uk_time"]),
        ("2026-10-25T02:00:00", utc(2026, 10, 25, 2), ["tz_assumed_uk"]),
        # clocks go forward: 01:00 to 01:59 never happens; the earlier reading, flagged
        ("2026-03-29T00:59:00", utc(2026, 3, 29, 0, 59), ["tz_assumed_uk"]),
        ("2026-03-29T01:30:00", utc(2026, 3, 29, 0, 30), ["tz_assumed_uk", "nonexistent_uk_time"]),
        ("2026-03-29T02:00:00", utc(2026, 3, 29, 1), ["tz_assumed_uk"]),
    ],
)
def test_read_uk_time(text, expected, flags):
    assert read_uk_time(text) == (expected, flags)


def test_deadlines_carry_the_same_flags():
    assert parse_datetime("2026-10-25T01:30:00") == (
        utc(2026, 10, 25, 0, 30),
        ["deadline_tz_assumed_uk", "deadline_ambiguous_uk_time"],
    )
    assert parse_datetime("2026-10-27") == (utc(2026, 10, 27), ["deadline_time_missing"])
    assert parse_datetime("not a date") == (None, ["deadline_unparseable"])


def test_decision_times_without_a_zone_are_uk_local_and_flagged(tmp_path):
    path = tmp_path / "labels.csv"
    path.write_text(
        "source_ref,decision,decided_at\n"
        "SUMMER,bid,2026-10-14T09:00:00\n"
        "WINTER,bid,2026-12-01T09:00:00\n"
        "DAY,bid,2026-10-14\n"
        "BACK,bid,2026-10-25T01:30:00\n"
        "FORWARD,bid,2026-03-29T01:30:00\n"
        "ZONED,bid,2026-10-14T09:00:00+01:00\n"
        "NONE,bid,\n"
    )
    got = {lb.source_ref: (lb.decided_at, lb.flags) for lb in load_labels(path)}
    assert got == {
        "SUMMER": (utc(2026, 10, 14, 8), ("decided_at_tz_assumed_uk",)),
        "WINTER": (utc(2026, 12, 1, 9), ("decided_at_tz_assumed_uk",)),
        "DAY": (utc(2026, 10, 13, 23), ("decided_at_time_missing",)),
        "BACK": (utc(2026, 10, 25, 0, 30),
                 ("decided_at_tz_assumed_uk", "decided_at_ambiguous_uk_time")),
        "FORWARD": (utc(2026, 3, 29, 0, 30),
                    ("decided_at_tz_assumed_uk", "decided_at_nonexistent_uk_time")),
        "ZONED": (utc(2026, 10, 14, 8), ()),
        "NONE": (None, ()),
    }  # fmt: skip


def test_reading_a_decision_as_uk_time_can_change_a_verdict():
    """A deadline 14 days and 30 minutes after 09:00 BST: read as UK time the decision had
    14.02 days to go (the 14-day rule hits); read as UTC it had 13.98 (it would miss)."""
    store = SqliteStore()
    opp = Opportunity(
        source="uk_fts", source_ref="ocds-h6vhtk-tz0001", release_id="000001-2026",
        release_date=utc(2026, 10, 1), notice_type="tender", title="Fire risk assessments",
        description="Fire risk assessments of council housing.", buyer_name="A council",
        country="GB", classifications=[Classification("CPV", "71317100")], eligibility=["SME"],
        value_min=50000.0, value_max=50000.0, currency="GBP",
        deadline_at=utc(2026, 10, 28, 8, 30), status="open",
    )  # fmt: skip
    store.upsert_opportunity(opp, utc(2026, 10, 1))
    rules = load_ruleset(UK_RULES)
    uk = Label(opp.source_ref, "bid", decided_at=utc(2026, 10, 14, 8),
               flags=("decided_at_tz_assumed_uk",))  # fmt: skip
    report = run_replay(store, rules, [uk], ("T1", "T2"), utc(2026, 10, 20))
    timing = next(r for r in report.rows[0].verdict.results if r.rule_id == "time_to_bid")
    assert (timing.outcome, timing.points) == ("hit", 15)
    as_utc = score(opp, rules, utc(2026, 10, 14, 9))
    assert next(r for r in as_utc.results if r.rule_id == "time_to_bid").outcome == "miss"
    text = render_report(report)
    assert "read as UK local time: `ocds-h6vhtk-tz0001` (decided_at_tz_assumed_uk)" in text
    assert report.rows[0].verdict.scored_at == (utc(2026, 10, 14, 8)).isoformat()
    assert timedelta(days=14) < opp.deadline_at - utc(2026, 10, 14, 8)


@pytest.mark.parametrize(
    "raw, shown",
    [
        ("2026-10-25T01:30:00", "Sun 25 Oct 2026 01:30 BST (4 days left), time zone assumed, "
         "clocks go back that night: 2026-10-25T01:30:00 happens twice, the earlier is shown"),
        ("2026-03-29T01:30:00", "Sun 29 Mar 2026 00:30 GMT (passed), time zone assumed, "
         "clocks go forward that night: 2026-03-29T01:30:00 does not exist, the earlier is shown"),
    ],
)  # fmt: skip
def test_the_digest_explains_a_deadline_at_the_clocks_change(raw, shown):
    from biddue.digest import Item, when

    class V:
        source = "uk_fts"

    at, flags = parse_datetime(raw)
    item = Item(V, "t", None, None, at, raw, 1, [], True, [], flags)
    assert when(item, utc(2026, 10, 20, 9)) == shown


@pytest.mark.parametrize(
    "text, expected",
    [
        ("2026-10-14T10:00:00", utc(2026, 10, 14, 9)),  # no zone: UK time, as everywhere else
        ("2026-12-01T10:00:00", utc(2026, 12, 1, 10)),
        ("2026-10-14T10:00:00+00:00", utc(2026, 10, 14, 10)),
        ("2026-10-25T01:30:00", utc(2026, 10, 25, 0, 30)),  # clocks change: the earlier
    ],
)
def test_cli_times_without_a_zone_are_uk_local(text, expected):
    from biddue.cli import parse_since

    assert parse_since(text, utc(2026, 10, 20)) == expected
