"""Replay: recorded UK responses + synthetic UK pages + synthetic alert emails, scored by the
example ruleset at a fixed time. The table below is the expected verdict for each record."""

from datetime import UTC, datetime
from pathlib import Path

from conftest import PagedTransport, client_for
from test_live_fixtures import LiveTransport

from biddue.cli import main
from biddue.ingest import run_ingest
from biddue.rubric import load_ruleset, score
from biddue.sources.email_alerts import EmailAlerts, EmlDirectory
from biddue.sources.uk_fts import UkFindATender
from biddue.store import SqliteStore

ROOT = Path(__file__).parent.parent
NOW = datetime(2026, 10, 20, 12, tzinfo=UTC)

EXPECTED = {
    # UK notices: a US buyer's rules force them all to T3, but the score is still shown
    "ocds-h6vhtk-078b5a": ("T3", 15, "not_us"),
    "ocds-h6vhtk-SYN001": ("T3", 35, "not_us"),
    "ocds-h6vhtk-SYN002": ("T3", 0, "not_us"),
    "ocds-h6vhtk-SYN004": ("T3", 0, "not_us"),
    "ocds-h6vhtk-SYN005": ("T3", 0, "not_us"),
    # US alerts
    "W912DY26R0012": ("T1", 100, None),  # core NAICS + SB + scope + time
    "36C10B26Q0101": ("T2", 75, None),  # 13.4 days, and a reporter conflict costs 10
    "RFQ1789012": ("T2", 75, None),  # GSA SIN + scope + time, no set-aside stated
    "70Z02326QH0001": ("T3", 15, "restricted_set_aside"),  # 8(a)
    "FP-B4CC93EA46AA4E7A": ("T3", 0, None),  # nothing matches; needs a human check
}


# Ingested before NOW, on a fixed clock, so "new since the last digest" does not depend on the
# day the suite runs.
INGESTED_AT = datetime(2026, 10, 20, 9, tzinfo=UTC)


def replay_store(tmp_path=None) -> SqliteStore:
    store = SqliteStore(str(tmp_path / "replay.db") if tmp_path else ":memory:")
    clock = lambda: INGESTED_AT  # noqa: E731
    uk = (datetime(2026, 10, 19, tzinfo=UTC), datetime(2026, 10, 20, 8, tzinfo=UTC))
    run_ingest(UkFindATender(client=client_for(LiveTransport())), store, *uk, clock=clock)
    run_ingest(UkFindATender(client=client_for(PagedTransport())), store, *uk, clock=clock)
    emails = (datetime(2026, 10, 18, tzinfo=UTC), datetime(2026, 10, 21, tzinfo=UTC))
    mail = EmailAlerts(EmlDirectory(ROOT / "tests/fixtures/email_alerts"))
    run_ingest(mail, store, *emails, clock=clock)
    store.commit()
    return store


def test_replay_verdicts():
    ruleset = load_ruleset(ROOT / "config/rules/example_govcon_it.yaml")
    verdicts = {o.source_ref: score(o, ruleset, NOW) for o in replay_store().opportunities()}
    assert {k: (v.tier, v.score, v.forced_by) for k, v in verdicts.items()} == EXPECTED


def test_cli_score_lists_tiers_in_order(tmp_path, capsys):
    replay_store(tmp_path).close()
    args = ["score", "--db", str(tmp_path / "replay.db"),
            "--rules", str(ROOT / "config/rules/example_govcon_it.yaml"),
            "--now", "2026-10-20T12:00:00", "--source", "us_email_alerts"]  # fmt: skip
    assert main(args) == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines[0].startswith("ruleset: Example GovCon IT services (synthetic buyer) v1")
    assert [line.split()[0] for line in lines[1:]] == ["T1", "T2", "T2", "T3", "T3"]
    assert "70Z02326QH0001" in lines[4] and lines[4].endswith("[forced: restricted_set_aside]")


def test_cli_score_reports_a_broken_ruleset(tmp_path, capsys):
    bad = tmp_path / "bad.yaml"
    bad.write_text("name: x\ntiers: [{name: T1, min: 50}]\nrules: []\n")
    assert main(["score", "--db", str(tmp_path / "e.db"), "--rules", str(bad)]) == 2
    assert "ruleset error" in capsys.readouterr().err


class AgreeableJudge:
    """Answers every question in the notice's favour: the most an AI could add."""

    model = "agreeable-fake"

    def __init__(self):
        self.notices = []

    def judge(self, notice, questions):
        from biddue.ai import Judgement

        self.notices.append(notice)
        # yes to fit, no to risk: the largest upward push the example rules allow
        return {
            q.id: Judgement(0, "", "fake no")
            if "risk" in q.id
            else Judgement(3, notice[:20], "yes")
            for q in questions
        }


def test_replay_with_an_agreeable_ai_shows_its_bounded_effect():
    ruleset = load_ruleset(ROOT / "config/rules/example_govcon_it.yaml")
    judge = AgreeableJudge()
    verdicts = {o.source_ref: score(o, ruleset, NOW, judge) for o in replay_store().opportunities()}
    moved = {k: (v.tier, v.score) for k, v in verdicts.items() if v.score != EXPECTED[k][1]}
    # +10 at most, and only where no hard rule fired and the notice reads cleanly
    assert moved == {"36C10B26Q0101": ("T2", 85), "RFQ1789012": ("T2", 85)}
    assert all(v.tier == EXPECTED[k][0] for k, v in verdicts.items())
    assert len(judge.notices) == 3  # W912DY (clamped at 100 anyway), 36C10B, RFQ
    hostile = verdicts["FP-B4CC93EA46AA4E7A"]
    assert hostile.warnings == ["notice text contains instruction-like wording; not sent to AI"]
    assert not any("Ignore all previous" in n for n in judge.notices)
