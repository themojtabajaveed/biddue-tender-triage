from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from conftest import SAMPLE_DIR

from biddue.cli import main, parse_since
from biddue.store import SqliteStore


def test_parse_since_durations_and_iso():
    now = datetime(2026, 10, 20, 12, tzinfo=UTC)
    assert parse_since("24h", now) == now - timedelta(hours=24)
    assert parse_since("3d", now) == now - timedelta(days=3)
    assert parse_since("2026-10-19T00:00:00", now) == datetime(2026, 10, 18, 23, tzinfo=UTC)  # BST
    assert parse_since("2026-10-19T00:00:00Z", now) == datetime(2026, 10, 19, tzinfo=UTC)


def test_cli_replay_twice(tmp_path, capsys):
    db = str(tmp_path / "t.db")
    args = ["ingest", "--replay-dir", str(SAMPLE_DIR), "--db", db, "--since", "24h"]
    assert main(args) == 0
    assert "new 4, updated 1" in capsys.readouterr().out
    assert main(args) == 0
    assert "new 0, updated 0, unchanged 7" in capsys.readouterr().out


def test_cli_replay_of_recorded_live_pages_finishes_cleanly(tmp_path, capsys):
    live = SAMPLE_DIR.parent / "live_20261020"
    args = ["ingest", "--replay-dir", str(live), "--db", str(tmp_path / "l.db"), "--since", "24h"]
    assert main(args) == 0
    out = capsys.readouterr().out
    assert out.startswith("[uk_fts] ok: fetched 10, new 1") and out.rstrip().endswith("requests 3")


def test_cli_stops_on_an_ai_auth_refusal(tmp_path, capsys, monkeypatch):
    from pathlib import Path

    import biddue.cli as cli
    from biddue.ai import JudgeAuthError

    class Refused:
        model = "x"

        def judge(self, notice, questions):
            raise JudgeAuthError("Gemini refused the request (403); stopping")

    monkeypatch.setattr(cli, "GeminiJudge", Refused)
    db = str(tmp_path / "e.db")
    fixtures = Path(__file__).parent / "fixtures" / "email_alerts"
    main(["ingest", "--source", "us_email_alerts", "--eml-dir", str(fixtures), "--db", db,
          "--since", "2026-10-18T00:00:00", "--until", "2026-10-21T00:00:00"])  # fmt: skip
    rules = str(Path(__file__).parent.parent / "config/rules/example_govcon_it.yaml")
    code = main(["score", "--db", db, "--rules", rules, "--now", "2026-10-20T12:00:00", "--ai"])
    assert code == 3
    assert "STOPPED: Gemini refused the request (403)" in capsys.readouterr().err


def test_cli_require_ai_stops_when_ai_calls_fail(tmp_path, capsys, monkeypatch):
    from pathlib import Path

    import biddue.cli as cli
    from biddue.ai import JudgeUnavailable

    class Down:
        model = "x"

        def judge(self, notice, questions):
            raise JudgeUnavailable("HTTP 404 from the model API")

    monkeypatch.setattr(cli, "GeminiJudge", Down)
    db = str(tmp_path / "e.db")
    fixtures = Path(__file__).parent / "fixtures" / "email_alerts"
    main(["ingest", "--source", "us_email_alerts", "--eml-dir", str(fixtures), "--db", db,
          "--since", "2026-10-18T00:00:00", "--until", "2026-10-21T00:00:00"])  # fmt: skip
    rules = str(Path(__file__).parent.parent / "config/rules/example_govcon_it.yaml")
    base = ["score", "--db", db, "--rules", rules, "--now", "2026-10-20T12:00:00", "--ai"]
    assert main(base) == 0  # lenient: AI rules become "unknown"
    capsys.readouterr()
    assert main([*base, "--require-ai"]) == 4
    assert "STOPPED: AI call failed and --require-ai is set: HTTP 404" in capsys.readouterr().err


# --- hardening: bad command-line input is refused with a reason, not a traceback -----------

ROOT = Path(__file__).parent.parent
RULES = str(ROOT / "config/rules/example_uk_building_services.yaml")


def test_ingest_refuses_an_until_in_the_future(tmp_path, capsys):
    """A clean run's end becomes the watermark: a future end made later runs skip notices."""
    db = tmp_path / "f.db"
    args = ["ingest", "--replay-dir", str(SAMPLE_DIR), "--db", str(db),
            "--since", "24h", "--until", "2999-01-01T00:00:00Z"]  # fmt: skip
    assert main(args) == 2
    assert "window ends in the future" in capsys.readouterr().err
    store = SqliteStore(str(db))
    assert store.count("source_runs") == 0  # nothing recorded, so no watermark moved
    store.close()


def test_ingest_refuses_a_backwards_window(tmp_path, capsys):
    args = ["ingest", "--replay-dir", str(SAMPLE_DIR), "--db", str(tmp_path / "b.db"),
            "--since", "2026-10-14T08:00:00", "--until", "2026-10-13T08:00:00"]  # fmt: skip
    assert main(args) == 2
    assert "starts at or after its end" in capsys.readouterr().err


@pytest.mark.parametrize(
    "extra",
    [["--max-pages", "0"], ["--max-pages", "-1"], ["--max-pages", "two"]],
)
def test_ingest_refuses_bad_page_caps(tmp_path, capsys, extra):
    args = ["ingest", "--replay-dir", str(SAMPLE_DIR), "--db", str(tmp_path / "p.db"), *extra]
    with pytest.raises(SystemExit) as stop:
        main(args)
    assert stop.value.code == 2
    assert "--max-pages" in capsys.readouterr().err


@pytest.mark.parametrize(
    "extra, flag",
    [
        (["--repeat", "0"], "--repeat"),
        (["--target", "1.5"], "--target"),
        (["--target", "high"], "--target"),
        (["--ai-daily-cap", "-1"], "--ai-daily-cap"),
    ],
)
def test_replay_refuses_out_of_range_numbers(tmp_path, capsys, extra, flag):
    labels = tmp_path / "picks.csv"
    labels.write_text("source_ref,decision\nocds-h6vhtk-SYN001,bid\n")
    args = ["replay", "--db", str(tmp_path / "r.db"), "--rules", RULES,
            "--labels", str(labels), "--bid-tiers", "T1", *extra]  # fmt: skip
    with pytest.raises(SystemExit) as stop:
        main(args)
    assert stop.value.code == 2
    assert flag in capsys.readouterr().err


def test_missing_labels_file_is_a_clean_error(tmp_path, capsys):
    args = ["replay", "--db", str(tmp_path / "r.db"), "--rules", RULES,
            "--labels", str(tmp_path / "absent.csv"), "--bid-tiers", "T1"]  # fmt: skip
    assert main(args) == 2
    assert "labels error" in capsys.readouterr().err


def test_non_utf8_rules_file_is_a_clean_error(tmp_path, capsys):
    rules = tmp_path / "rules.yaml"
    rules.write_bytes("name: Caf\xe9 rules\n".encode("latin-1"))
    assert main(["score", "--db", str(tmp_path / "s.db"), "--rules", str(rules)]) == 2
    assert "not UTF-8" in capsys.readouterr().err
