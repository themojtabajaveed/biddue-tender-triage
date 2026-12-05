"""The same flows on SQLite and on Postgres. Postgres runs only when BIDDUE_TEST_PG_DSN points
at a throwaway database (its tables are dropped and recreated), so the default suite stays
offline and needs no server."""

import os
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from conftest import PagedTransport, client_for
from test_live_fixtures import LiveTransport

from biddue.ai import CachedBudgetedJudge, Judgement, Question
from biddue.digest import build_digest, pending_alerts, render_text, write_alerts
from biddue.ingest import run_ingest
from biddue.models import Classification, Opportunity
from biddue.rubric import load_ruleset, score
from biddue.sources.email_alerts import EmailAlerts, EmlDirectory
from biddue.sources.uk_fts import UkFindATender
from biddue.store import PostgresStore, SqliteStore, open_store, postgres_schema

ROOT = Path(__file__).parent.parent
RULES = ROOT / "config/rules/example_govcon_it.yaml"
NOW = datetime(2026, 10, 20, 12, tzinfo=UTC)
PG_DSN = os.environ.get("BIDDUE_TEST_PG_DSN")

BACKENDS = ["sqlite", pytest.param("postgres", marks=pytest.mark.skipif(
    not PG_DSN, reason="set BIDDUE_TEST_PG_DSN to a throwaway Postgres database"))]  # fmt: skip


def fresh(kind):
    if kind == "sqlite":
        return SqliteStore()
    import psycopg

    with psycopg.connect(PG_DSN, autocommit=True) as conn:
        conn.execute("DROP SCHEMA public CASCADE")
        conn.execute("CREATE SCHEMA public")
    return PostgresStore(PG_DSN)


def clock():
    return NOW - timedelta(hours=2)


def fill(store):
    uk = (datetime(2026, 10, 19, tzinfo=UTC), datetime(2026, 10, 20, 8, tzinfo=UTC))
    reports = [
        run_ingest(UkFindATender(client=client_for(LiveTransport())), store, *uk, clock=clock),
        run_ingest(UkFindATender(client=client_for(PagedTransport())), store, *uk, clock=clock),
    ]
    emails = (datetime(2026, 10, 18, tzinfo=UTC), datetime(2026, 10, 21, tzinfo=UTC))
    mailbox = EmailAlerts(EmlDirectory(ROOT / "tests/fixtures/email_alerts"))
    reports.append(run_ingest(mailbox, store, *emails, clock=clock))
    return reports


def snapshot(store):
    rules = load_ruleset(RULES)
    opps = store.opportunities()
    verdicts = {o.source_ref: (score(o, rules, NOW).tier, score(o, rules, NOW).score) for o in opps}
    return opps, verdicts


@pytest.mark.parametrize("kind", BACKENDS)
def test_full_pipeline_gives_identical_results(kind):
    store = fresh(kind)
    reports = fill(store)
    assert [
        (r.status, r.new, r.updated, r.duplicates, r.conflicts, r.rejected) for r in reports
    ] == [
        ("ok", 1, 0, 0, 0, 0),
        ("ok", 4, 1, 0, 0, 1),
        ("ok", 5, 2, 2, 1, 4),
    ]
    reference = SqliteStore()
    fill(reference)
    assert snapshot(store) == snapshot(reference)
    for table in ("opportunities", "raw_releases", "raw_documents", "rejected", "sightings"):
        assert store.count(table) == reference.count(table), table
    assert store.origins("us_email_alerts", "W912DY26R0012") == ["bidspeed", "govtribe"]


@pytest.mark.parametrize("kind", BACKENDS)
def test_second_run_is_idempotent_and_watermark_moves(kind):
    store = fresh(kind)
    fill(store)
    again = fill(store)
    assert [r.new + r.updated + r.duplicates for r in again] == [0, 0, 0]
    assert store.last_watermark("uk_fts") == datetime(2026, 10, 20, 8, tzinfo=UTC)


@pytest.mark.parametrize("kind", BACKENDS)
def test_raw_email_bytes_round_trip(kind):
    store = fresh(kind)
    fill(store)
    row = store._execute(
        "SELECT content FROM raw_documents WHERE doc_id=?", ("02@fixtures.biddue.example",)
    ).fetchone()
    assert (
        bytes(row["content"])
        == (ROOT / "tests/fixtures/email_alerts/02_bidspeed_digest.eml").read_bytes()
    )


@pytest.mark.parametrize("kind", BACKENDS)
def test_digest_alerts_ai_budget_and_monday_state(kind, tmp_path):
    store = fresh(kind)
    fill(store)
    rules = load_ruleset(RULES)
    text = render_text(build_digest(store, rules, NOW))
    assert "== T1 (score 90 and over): 1 " in text
    assert len(write_alerts(store, pending_alerts(store, rules, NOW), NOW, tmp_path)) == 1
    assert pending_alerts(store, rules, NOW) == []

    class One:
        model = "fake"

        def judge(self, notice, questions):
            return {q.id: Judgement(1, notice[:10], "") for q in questions}

    judge = CachedBudgetedJudge(One(), store, daily_cap=1, clock=lambda: NOW)
    question = [Question("q", "Is it IT?")]
    judge.judge("Cloud migration work", question)
    judge.judge("Cloud migration work", question)  # cached
    assert store.ai_calls_on("2026-10-20") == 1

    store.record_monday_item("us_email_alerts", "W912DY26R0012", "101", "d1", NOW)
    store.record_monday_item("us_email_alerts", "W912DY26R0012", "101", "d2", NOW)
    assert store.monday_item("us_email_alerts", "W912DY26R0012")["pushed_digest"] == "d2"


@pytest.mark.parametrize("kind", BACKENDS)
def test_upsert_outcomes(kind):
    store = fresh(kind)
    base = dict(
        source="us_email_alerts", source_ref="K26Q0001", release_date=NOW, notice_type="rfq",
        title="Laptops", description=None, buyer_name="DOI", country="US",
        classifications=[Classification("NAICS", "541512")], deadline_at=NOW + timedelta(days=9),
        status="open", origin="ebuy", revision=0,
    )  # fmt: skip
    outcomes = [
        store.upsert_opportunity(Opportunity(release_id="a", **base), NOW),
        store.upsert_opportunity(Opportunity(release_id="b", **base), NOW),
        store.upsert_opportunity(Opportunity(release_id="c", **{**base, "revision": 2}), NOW),
        store.upsert_opportunity(Opportunity(release_id="d", **{**base, "revision": 1}), NOW),
        store.upsert_opportunity(
            Opportunity(
                release_id="e",
                **{
                    **base,
                    "revision": None,
                    "origin": "govtribe",
                    "deadline_at": NOW + timedelta(days=12),
                },
            ),
            NOW,
        ),  # fmt: skip
    ]
    assert outcomes == ["new", "duplicate", "updated", "stale", "conflict"]
    row = store.get_opportunity("us_email_alerts", "K26Q0001")
    assert (row["version"], row["revision"]) == (2, 2)
    assert "check_conflict:deadline_at" in row["quality_flags"]


def test_open_store_chooses_the_backend(tmp_path):
    assert type(open_store(str(tmp_path / "x.db"))) is SqliteStore
    assert "BYTEA" in postgres_schema("content BLOB") and "IDENTITY" in postgres_schema(
        "id INTEGER PRIMARY KEY"
    )


def test_empty_biddue_db_falls_back_to_a_file(monkeypatch):
    import importlib

    import biddue.cli

    monkeypatch.setenv("BIDDUE_DB", "")
    assert importlib.reload(biddue.cli).DEFAULT_DB == "biddue.db"
    monkeypatch.delenv("BIDDUE_DB")
    importlib.reload(biddue.cli)
