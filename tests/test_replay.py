from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from test_replay_verdicts import replay_store

from biddue.ai import Judgement
from biddue.cli import main
from biddue.models import Classification, Opportunity
from biddue.replay import (
    Label,
    LabelError,
    cautions,
    cohen_kappa,
    load_labels,
    metrics,
    render_report,
    run_replay,
    wilson,
)
from biddue.rubric import load_ruleset
from biddue.store import SqliteStore

ROOT = Path(__file__).parent.parent
RULES = ROOT / "config/rules/example_govcon_it.yaml"
LABELS = ROOT / "tests/fixtures/replay/synthetic_labels.csv"
NOW = datetime(2026, 10, 20, 12, tzinfo=UTC)


def test_wilson_range_for_17_of_20():
    low, high = wilson(17, 20)
    assert round(low, 2) == 0.64 and round(high, 2) == 0.95
    assert wilson(0, 0) == (0.0, 1.0)
    assert wilson(20, 20)[1] == 1.0 and wilson(0, 20)[0] == 0.0


def test_cohen_kappa():
    assert cohen_kappa([("bid", "bid"), ("no_bid", "no_bid")]) == 1.0
    assert cohen_kappa([("no_bid", "no_bid")] * 5) is None  # one class only: undefined
    chance = [("bid", "bid"), ("bid", "no_bid"), ("no_bid", "bid"), ("no_bid", "no_bid")]
    assert cohen_kappa(chance) == 0.0
    assert cohen_kappa([]) is None


def write(tmp_path, text):
    path = tmp_path / "labels.csv"
    path.write_text(text)
    return path


@pytest.mark.parametrize(
    "text, message",
    [
        ("ref,decision\nA,bid\n", "columns source_ref, decision"),
        ("source_ref,decision\nA,maybe\n", "bid or no_bid"),
        ("source_ref,decision\nA,bid\nA,no_bid\n", "labelled twice"),
        ("source_ref,decision,split\nA,bid,test\n", "split must be"),
        ("source_ref,decision,decided_at\nA,bid,yesterday\n", "bad decided_at"),
        ("source_ref,decision\n,bid\n", "empty source_ref"),
    ],
)
def test_label_file_errors(tmp_path, text, message):
    with pytest.raises(LabelError, match=message):
        load_labels(write(tmp_path, text))


def test_label_file_comments_case_and_dates(tmp_path):
    labels = load_labels(
        write(tmp_path, "# a comment\nsource_ref,decision,decided_at\nA,BID,2026-10-01T09:00:00\n")
    )
    # no offset: the buyer's own clock, UK local time (BST on 1 Oct), flagged
    assert labels == [
        Label(
            "A", "bid", "", datetime(2026, 10, 1, 8, tzinfo=UTC), "", ("decided_at_tz_assumed_uk",)
        )
    ]


def test_replay_on_synthetic_labels():
    report = run_replay(replay_store(), load_ruleset(RULES), load_labels(LABELS), ("T1", "T2"), NOW)
    holdout, tune = metrics(report.split("holdout")), metrics(report.split("tune"))
    assert (holdout.agree, holdout.n, holdout.baseline, holdout.majority) == (3, 5, 0.6, "no_bid")
    assert round(holdout.kappa, 2) == 0.17
    assert (tune.agree, tune.n) == (5, 5)
    assert report.not_found == ["NOT-IN-STORE-0001"]
    assert sorted(r.label.source_ref for r in report.rows if not r.agrees) == [
        "FP-B4CC93EA46AA4E7A",
        "RFQ1789012",
    ]


def test_three_runs_by_default_and_rules_alone_never_change_their_verdict():
    report = run_replay(replay_store(), load_ruleset(RULES), load_labels(LABELS), ("T1", "T2"), NOW)
    assert report.repeat == 3 and report.repeat_agreement == 1.0
    assert all(len(r.repeat_tiers) == 3 for r in report.rows)
    assert "Same tier in all 3 runs: 10/10 items (100%)" in render_report(report)


def test_report_wording_is_honest():
    report = run_replay(replay_store(), load_ruleset(RULES), load_labels(LABELS), ("T1", "T2"), NOW)
    text = render_report(report)
    assert "accuracy" not in text.lower() and text.startswith("# BidDue replay on past notices")
    assert "Baseline, skip everything (always no_bid): 60%" in text
    assert "## Headline: held-out items" in text
    assert "3/5 = 60%** (95% range 23% to 88%)" in text
    assert "No better than skipping everything." in text
    assert "the target is not shown to hold" in text  # the tune split's 5/5
    assert "Labels with no stored opportunity (excluded): NOT-IN-STORE-0001" in text
    assert "Note: team was at capacity that week" in text


def test_the_majority_baseline_trap_is_called_out():
    from biddue.replay import Row

    rows = []
    for i in range(20):
        decision = "bid" if i < 3 else "no_bid"
        rows.append(Row(Label(f"R{i}", decision), verdict=None, predicted="no_bid", version=1))
    m = metrics(rows)
    assert (m.agree, m.n, m.baseline, m.skip_all) == (17, 20, 0.85, 0.85)
    notes = cautions(m, 0.85)
    assert "No better than skipping everything." in notes
    assert any("95% range starts at 64%" in n for n in notes)
    assert m.recall_bid == 0.0  # it never agreed with a single bid


def test_mapping_must_name_real_tiers():
    with pytest.raises(LabelError, match="bid tiers"):
        run_replay(SqliteStore(), load_ruleset(RULES), [], ("T9",), NOW)
    with pytest.raises(LabelError, match="bid tiers"):
        run_replay(SqliteStore(), load_ruleset(RULES), [], (), NOW)


def test_scoring_happens_as_of_the_decision_date():
    store = SqliteStore()
    deadline = NOW + timedelta(days=20)
    opp = Opportunity(
        source="us_email_alerts", source_ref="P26Q0001", release_id="p", release_date=NOW,
        notice_type="solicitation", title="Cloud migration", description=None, buyer_name="VA",
        country="US", classifications=[Classification("NAICS", "541512")], eligibility=["SB"],
        deadline_at=deadline, status="open",
    )  # fmt: skip
    store.upsert_opportunity(opp, NOW)
    early = Label("P26Q0001", "bid", decided_at=NOW)
    late = Label("P26Q0001", "bid", decided_at=deadline - timedelta(days=2))
    rules = load_ruleset(RULES)
    assert run_replay(store, rules, [early], ("T1", "T2"), NOW).rows[0].verdict.tier == "T1"
    late_row = run_replay(store, rules, [late], ("T1", "T2"), NOW).rows[0]
    assert late_row.verdict.forced_by == "too_late"


def test_repeat_runs_expose_an_unstable_judge():
    class Flaky:
        model = "flaky"

        def __init__(self):
            self.n = 0

        def judge(self, notice, questions):
            self.n += 1
            return {q.id: Judgement(3 if self.n % 2 else 0, notice[:15], "") for q in questions}

    from biddue.rubric import parse_ruleset

    rules = parse_ruleset(
        "name: swing\nbase: 80\ntiers: [{name: T1, min: 90}, {name: T2, min: 0}]\n"
        "rules: [{id: fit, ask: 'Is it IT?', points: 20}]\n"
    )  # the AI answer alone decides T1 (100) or T2 (80)
    labels = [Label("RFQ1789012", "bid")]
    report = run_replay(replay_store(), rules, labels, ("T1",), NOW, judge=Flaky(), repeat=3)
    assert report.rows[0].repeat_tiers == ["T1", "T2", "T1"]
    assert report.repeat_agreement is not None and report.repeat_agreement < 1
    assert report.ai_answer_pairs == (0, 1, ["RFQ1789012 / fit: +20, +0, +20"])
    text = render_report(report)
    assert "## Same verdict across 3 runs" in text
    assert "Same tier in all 3 runs: 0/1 items (0%)" in text
    assert "Tier changed between runs: `RFQ1789012` T1, T2, T1" in text
    assert "Same AI answer every time: 0/1 notice-question pairs (0%)" in text
    assert "Changed between runs: RFQ1789012 / fit: +20, +0, +20" in text


def test_summary_block_numbers_come_from_the_report():
    from biddue.replay import render_summary

    report = run_replay(replay_store(), load_ruleset(RULES), load_labels(LABELS), ("T1", "T2"), NOW)
    ai = {"model": "m", "calls": 4, "failed": 1, "invalid": 0, "cache_hits": 2}
    assert "SAMPLE DATA" not in render_summary(report, ai, "fixtures")  # real data: no label
    text = render_summary(report, ai, "fixtures", sample=True)
    assert "SAMPLE DATA, INVENTED PICKS" in text
    assert "Agreement with past picks   3/5 = 60%" in text and "23% to 88%" in text
    assert "   Skip everything (no_bid)    60%" in text
    assert "   Always saying 'no_bid'      60%" in text
    assert " Same verdict across 3 runs" in text
    assert "AI m: 4 calls sent by this replay, 1 failed, 0 unusable, 2 reused" in text
    assert "AI rule results: 0 hit, 0 miss, 0 unsupported, 14 skipped, 6 unknown" in text
    assert "6 of 10 notices stopped by a hard rule" in text
    assert "1 held back from the AI" in text
    assert "accuracy" not in text.lower() and "replay on past notices" in text
    assert max(len(line) for line in text.splitlines()) <= 72


def test_cli_replay(tmp_path, capsys):
    replay_store(tmp_path).close()
    out = tmp_path / "report.md"
    args = ["replay", "--db", str(tmp_path / "replay.db"), "--rules", str(RULES),
            "--labels", str(LABELS), "--bid-tiers", "T1,T2", "--now", "2026-10-20T12:00:00",
            "--report", str(out)]  # fmt: skip
    assert main(args) == 0
    assert "Agreement with past picks" in capsys.readouterr().out and out.exists()
    bad = write(tmp_path, "source_ref,decision\nA,perhaps\n")
    assert main([*args[:5], "--labels", str(bad), "--bid-tiers", "T1"]) == 2
    assert "labels error" in capsys.readouterr().err


def test_unreadable_labels_files_are_label_errors(tmp_path):
    from biddue.lookup import resolve_labels

    with pytest.raises(LabelError, match="cannot read"):
        load_labels(tmp_path / "absent.csv")
    latin = tmp_path / "latin.csv"
    latin.write_bytes("source_ref,decision,note\nX,bid,caf\xe9\n".encode("latin-1"))
    with pytest.raises(LabelError, match="not UTF-8"):
        load_labels(latin)
    with pytest.raises(LabelError, match="not UTF-8"):
        resolve_labels(SqliteStore(), latin, tmp_path / "out.csv")
