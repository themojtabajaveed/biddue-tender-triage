"""Replay on past notices, end to end on sample data: invented picks keyed by notice numbers,
links and OCIDs, resolved by the lookup, scored by the example UK rules (rules only)."""

from pathlib import Path

from test_uk_rules import NOW, RULES, sample_store

from biddue.cli import main
from biddue.lookup import resolve_labels
from biddue.replay import load_labels, metrics, render_report, render_summary, run_replay
from biddue.rubric import load_ruleset

PICKS = Path(__file__).parent / "fixtures" / "replay" / "sample_uk_picks.csv"


def replay(tmp_path):
    store = sample_store()
    labels_file = tmp_path / "labels.csv"
    results = resolve_labels(store, PICKS, labels_file)
    report = run_replay(store, load_ruleset(RULES), load_labels(labels_file), ("T1", "T2"), NOW)
    return results, report


def test_picks_resolve_and_the_unscoreable_are_set_aside(tmp_path):
    results, report = replay(tmp_path)
    assert len(results) == 24 and len(report.rows) == 22 and report.not_found == []
    skipped = {r.input: r.status for r in results if r.status != "found"}
    assert skipped == {"096779-2026": "no_tender_notice", "096769-2026": "tender_not_stored"}


def test_replay_numbers_on_sample_data(tmp_path):
    _, report = replay(tmp_path)
    held = metrics(report.split("holdout"))
    assert (held.agree, held.n, round(held.skip_all, 2)) == (9, 11, 0.64)
    assert round(held.kappa, 2) == 0.56
    tune = metrics(report.split("tune"))
    assert (tune.agree, tune.n, round(tune.skip_all, 2)) == (9, 11, 0.73)
    assert report.repeat == 3 and report.repeat_agreement == 1.0
    assert sorted(r.label.source_ref for r in report.rows if not r.agrees) == [
        "ocds-h6vhtk-06f71c",  # bid; electrical testing scores only 50 on these rules
        "ocds-h6vhtk-0786a8",  # bid on one lot; the rules skip anything over 10 million
        "ocds-h6vhtk-0786ab",  # bid; HVAC management scores 65
        "ocds-h6vhtk-0786ea",  # no bid; the car park, now held at T2 (still 'bid' at T1,T2)
    ]
    car_park = next(r for r in report.rows if r.label.source_ref == "ocds-h6vhtk-0786ea")
    assert (car_park.verdict.tier, car_park.verdict.capped_by) == ("T2", "construction_works")


def test_report_and_summary_wording(tmp_path):
    _, report = replay(tmp_path)
    text = render_report(report) + render_summary(report, sample=True)
    assert "accuracy" not in text.lower()
    assert text.startswith("# BidDue replay on past notices")
    assert "Baseline, skip everything (always no_bid): 64%" in text
    assert "Same tier in all 3 runs: 22/22 items (100%)" in text
    assert "SAMPLE DATA, INVENTED PICKS" in text
    assert "AI not used: rules only" in text and "0 with no stored notice" in text


def test_cli_lookup_then_replay(tmp_path, capsys):
    db = str(tmp_path / "s.db")
    sample_store(db).close()
    labels = tmp_path / "labels.csv"
    assert main(["lookup", "--db", db, "--labels", str(PICKS), "--out", str(labels)]) == 1
    assert "22 of 24 resolved" in capsys.readouterr().out
    args = ["replay", "--db", db, "--rules", str(RULES), "--labels", str(labels),
            "--bid-tiers", "T1,T2", "--now", "2026-10-14T10:00:00",
            "--summary", str(tmp_path / "summary.txt"), "--sample"]  # fmt: skip
    assert main(args) == 0
    summary = (tmp_path / "summary.txt").read_text()
    assert "Agreement with past picks   9/11 = 82%" in summary
    assert "Skip everything (no_bid)    64%" in summary
