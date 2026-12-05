from datetime import UTC, datetime

import pytest

from biddue.sources.email_formats import (
    BIDSPEED,
    EBUY,
    GOVTRIBE,
    detect_format,
    html_to_text,
    normalise_solicitation,
    parse_fields,
    parse_revision,
    parse_set_asides,
    parse_us_deadline,
)


@pytest.mark.parametrize(
    "raw",
    ["W912DY-26-R-0012", "w912dy-26-r-0012", "W912DY 26 R 0012", "W912DY26R0012",
     "W912DY–26–R–0012", " W912DY-26-R-0012. ", "W912DY-26-R-0012 Amendment 0002"],
)  # fmt: skip
def test_solicitation_variants_share_one_key(raw):
    assert normalise_solicitation(raw) == "W912DY26R0012"


@pytest.mark.parametrize(
    "raw", [None, "", "N/A", "n/a", "TBD", "None", "Not provided", "AB12", "ABCDEFG", "W912@DY26"]
)
def test_unusable_solicitations(raw):
    assert normalise_solicitation(raw) is None


def test_solicitation_length_boundary():
    assert normalise_solicitation("AB123") == "AB123"
    assert normalise_solicitation("AB-12") is None  # 4 characters once the dash goes


@pytest.mark.parametrize(
    "text, expected",
    [("Solicitation (Amendment 0002)", 2), ("RFQ Modified: RFQ1 - Modification #1", 1),
     ("Mod #12", 12), ("Amd 3", 3), ("Amendment No. 4", 4), ("Solicitation", None),
     ("Model 3000 servers", None), ("Amendment", None), (None, None)],
)  # fmt: skip
def test_parse_revision(text, expected):
    assert parse_revision(text) == expected


def utc(*args):
    return datetime(*args, tzinfo=UTC)


@pytest.mark.parametrize(
    "raw, expected, flags",
    [
        # US clocks go back on Sunday 1 November 2026.
        ("10/31/2026 02:00 PM ET", utc(2026, 10, 31, 18), []),
        ("11/02/2026 02:00 PM ET", utc(2026, 11, 2, 19), []),
        ("Nov 16, 2026 2:00 PM EST", utc(2026, 11, 16, 19), []),
        ("November 16, 2026 2:00 PM Eastern Time", utc(2026, 11, 16, 19), []),
        ("10/30/2026 02:00 PM CT", utc(2026, 10, 30, 19), []),
        ("10/30/2026 02:00 PM PT", utc(2026, 10, 30, 21), []),
        ("10/30/2026 02:00 P.M. ET", utc(2026, 10, 30, 18), []),
        ("2026-11-20 14:00", utc(2026, 11, 20, 19), ["deadline_tz_assumed_et"]),
        ("11/20/2026 02:00 PM", utc(2026, 11, 20, 19), ["deadline_tz_assumed_et"]),
        ("11/20/2026", utc(2026, 11, 20, 5), ["deadline_time_missing"]),
        ("Nov 20, 2026", utc(2026, 11, 20, 5), ["deadline_time_missing"]),
        ("next Friday", None, ["deadline_unparseable"]),
        ("", None, ["deadline_missing"]),
        (None, None, ["deadline_missing"]),
    ],
)
def test_us_deadlines(raw, expected, flags):
    assert parse_us_deadline(raw) == (expected, flags)


def test_est_label_in_daylight_season_is_read_as_new_york_wall_time():
    # GUESS: alerts write "EST" loosely. 30 Oct is EDT, so 2 PM is 18:00 UTC, not 19:00.
    assert parse_us_deadline("Oct 30, 2026 2:00 PM EST")[0] == utc(2026, 10, 30, 18)


def test_repeated_hour_at_clock_change_takes_the_earlier_moment():
    # 01:30 happens twice on 1 Nov; the first (EDT) is earlier, so the digest errs early.
    assert parse_us_deadline("11/01/2026 01:30 AM ET")[0] == utc(2026, 11, 1, 5, 30)


def test_set_asides():
    assert parse_set_asides("Total Small Business") == (["SB"], [])
    assert parse_set_asides("SDVOSB, 8(a)") == (["SDVOSB", "8(a)"], [])
    assert parse_set_asides("HUBZone Set-Aside") == (["HUBZONE"], [])
    assert parse_set_asides("Unrestricted") == ([], [])
    assert parse_set_asides("Veteran Preferred Program") == ([], ["set_aside_unmapped"])
    assert parse_set_asides(None) == ([], [])


def test_html_to_text_keeps_visible_text_only():
    html = (
        "<head><title>t</title><style>p{}</style></head><h3><a href='https://x.example/1'>"
        "Title &amp; Co</a></h3><script>alert('x')</script><table><tr><td>Agency</td>"
        "<td>Dept &gt; Office</td></tr></table><p>&lt;b&gt;literal&lt;/b&gt;</p>"
        "<a href='javascript:alert(1)'>bad link</a>"
    )
    text = html_to_text(html)
    assert "## Title & Co <https://x.example/1>" in text
    assert "Agency\tDept > Office" in text
    assert "<b>literal</b>" in text
    assert "alert('x')" not in text and "javascript:" not in text


def test_detect_format_by_sender_and_forwarded_body():
    assert detect_format("GovTribe Alerts <alerts@govtribe.example>", "") is GOVTRIBE
    assert detect_format("noreply@bidspeed.example", "") is BIDSPEED
    assert detect_format("GSA eBuy <x@ebuy.example>", "") is EBUY
    forwarded = "---------- Forwarded message ---------\nFrom: BidSpeed <noreply@bidspeed.example>"
    assert detect_format("ops@client.example", forwarded) is BIDSPEED
    assert detect_format("ops@client.example", "From: BidSpeed (not forwarded)") is None
    assert detect_format("news@vendor.example", "") is None


def test_parse_fields_pipes_continuations_and_colons():
    fields = parse_fields(
        [
            "TITLE: Phase 2: Support",
            "NAICS: 541512 | SET-ASIDE: SDVOSB",
            "Description: line one",
            "line two: with a colon",
            "",
            "Thank you,",
            "Agency: Second agency is ignored? no, first wins",
        ]
    )
    assert fields["title"] == "Phase 2: Support"
    assert (fields["naics"], fields["set_aside"]) == ("541512", "SDVOSB")
    assert fields["description"] == "line one\nline two: with a colon"
    assert fields["agency"].startswith("Second agency")


def test_lone_heading_is_not_a_record():
    text = "## New opportunities for you\nYour saved search found things.\n---\n"
    assert GOVTRIBE.parse(text, "") == []
