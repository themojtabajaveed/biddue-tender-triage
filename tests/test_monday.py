import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from conftest import ScriptedTransport, client_for
from test_replay_verdicts import replay_store

from biddue.cli import main
from biddue.http import Response
from biddue.models import Classification, Opportunity
from biddue.monday import (
    CREATE,
    UPDATE,
    Column,
    MondayClient,
    MondayError,
    encode,
    load_board_config,
    plan_push,
    push_live,
)
from biddue.rubric import load_ruleset

ROOT = Path(__file__).parent.parent
RULES = ROOT / "config/rules/example_govcon_it.yaml"
BOARD = ROOT / "config/monday/example_board.yaml"
NOW = datetime(2026, 10, 20, 12, tzinfo=UTC)


class Recording(ScriptedTransport):
    def __init__(self, responses):
        super().__init__(responses)
        self.requests = []

    def __call__(self, url, timeout, **request):
        self.requests.append((url, request))
        return super().__call__(url, timeout)


def ok(data):
    return Response(200, {}, json.dumps({"data": data}).encode())


def plans(store=None):
    return plan_push(store or replay_store(), load_ruleset(RULES), load_board_config(BOARD), NOW)


def test_column_value_shapes():
    when = datetime(2026, 11, 16, 19, tzinfo=UTC)
    assert encode(Column("s", "status"), "T1") == {"label": "T1"}
    assert encode(Column("n", "numbers"), 85) == "85"
    assert encode(Column("d", "date"), when) == {"date": "2026-11-16", "time": "19:00:00"}
    assert encode(Column("l", "link"), "https://x.example") == {
        "url": "https://x.example",
        "text": "Open the notice",
    }
    assert encode(Column("t", "long_text"), "a\nb") == {"text": "a\nb"}


def test_plan_creates_one_item_per_top_tier_solicitation():
    planned = plans()
    assert [(p.action, p.source_ref) for p in planned] == [
        ("create", "36C10B26Q0101"),
        ("create", "RFQ1789012"),
        ("create", "W912DY26R0012"),
    ]
    first = planned[0].variables
    values = json.loads(first["values"])
    assert first["board"] == "1234567890" and first["group"] == "new_group"
    assert first["name"] == "Help Desk Support Services"
    assert values["status"] == {"label": "T2"} and values["numbers"] == "75"
    assert values["date4"] == {"date": "2026-11-02", "time": "21:00:00"}
    assert "check_conflict:deadline_at" in values["long_text"]["text"]
    assert values["text1"] == "bidspeed, govtribe"


def test_untrusted_title_travels_as_a_variable_not_inside_the_query():
    planned = plans()
    assert all(p.query == CREATE for p in planned)
    assert "Help Desk" not in CREATE  # values never spliced into GraphQL text


def test_dry_run_sends_nothing_and_changes_nothing(tmp_path, capsys):
    replay_store(tmp_path).close()
    plan = tmp_path / "plan.jsonl"
    args = [
        "monday",
        "--db",
        str(tmp_path / "replay.db"),
        "--rules",
        str(RULES),
        "--board",
        str(BOARD),
        "--now",
        "2026-10-20T12:00:00",
        "--plan",
        str(plan),
    ]
    assert main(args) == 0  # conftest blocks sockets: any network attempt would fail the test
    out = capsys.readouterr().out
    assert out.startswith("DRY RUN: 3 create, 0 update, 0 skip. Nothing sent.")
    assert len(plan.read_text().splitlines()) == 3
    assert main(args) == 0  # still all creates: a dry run never marks anything as pushed
    assert "3 create" in capsys.readouterr().out


def test_live_push_creates_then_skips_then_updates(monkeypatch):
    monkeypatch.setenv("BIDDUE_ALLOW_LIVE_PUSH", "yes")  # fake transport: nothing leaves
    store = replay_store()
    transport = Recording([ok({"create_item": {"id": str(n)}}) for n in (101, 102, 103)])
    client = MondayClient(token="TOKEN-SECRET", client=client_for(transport))
    assert push_live(plans(store), client, store, NOW) == {"create": 3, "update": 0, "skip": 0}
    url, request = transport.requests[0]
    assert (
        url == "https://api.monday.com/v2" and request["headers"]["Authorization"] == "TOKEN-SECRET"
    )
    assert store.monday_item("us_email_alerts", "W912DY26R0012")["item_id"] == "103"

    again = plans(store)
    assert {p.action for p in again} == {"skip"}

    store.upsert_opportunity(
        Opportunity(
            source="us_email_alerts",
            source_ref="RFQ1789012",
            release_id="new",
            release_date=NOW,
            notice_type="rfq",
            title="Data Analytics Platform",
            description="Cloud data platform.",
            buyer_name="Department of Agriculture",
            country="US",
            classifications=[Classification("GSA_SIN", "54151S")],
            deadline_at=NOW + timedelta(days=30),
            status="open",
            revision=2,
            origin="ebuy",
        ),  # fmt: skip
        NOW,
    )
    changed = [p for p in plans(store) if p.action != "skip"]
    assert [(p.action, p.source_ref, p.item_id) for p in changed] == [
        ("update", "RFQ1789012", "102")
    ]
    assert changed[0].query == UPDATE


def test_monday_errors_stop_the_push_and_never_show_the_token(monkeypatch):
    monkeypatch.setenv("BIDDUE_ALLOW_LIVE_PUSH", "yes")  # fake transport: nothing leaves
    store = replay_store()
    rejected = Response(200, {}, json.dumps({"errors": [{"message": "Column not found"}]}).encode())
    client = MondayClient(token="TOKEN-SECRET", client=client_for(Recording([rejected])))
    with pytest.raises(MondayError) as err:
        push_live(plans(store), client, store, NOW)
    assert "Column not found" in str(err.value) and "TOKEN-SECRET" not in str(err.value)
    assert store.monday_item("us_email_alerts", "36C10B26Q0101") is None


def monday_args(tmp_path):
    replay_store(tmp_path).close()
    return ["monday", "--db", str(tmp_path / "replay.db"), "--rules", str(RULES),
            "--board", str(BOARD), "--now", "2026-10-20T12:00:00",
            "--plan", str(tmp_path / "p.jsonl"), "--live"]  # fmt: skip


def test_live_is_refused_unless_the_owner_switches_it_on(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("MONDAY_API_TOKEN", "TOKEN-SECRET")  # a token alone is not enough
    assert main(monday_args(tmp_path)) == 2
    err = capsys.readouterr().err
    assert "live push is off: BidDue is dry run only" in err and "TOKEN-SECRET" not in err
    assert (tmp_path / "p.jsonl").exists()  # the plan is still written; no client was built


def test_live_needs_a_token(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("BIDDUE_ALLOW_LIVE_PUSH", "yes")
    assert main(monday_args(tmp_path)) == 2
    assert "MONDAY_API_TOKEN is not set" in capsys.readouterr().err


@pytest.mark.parametrize(
    "text, message",
    [
        ("push_tiers: [T1]\n", "board_id is required"),
        ("board_id: 1\npush_tiers: []\n", "push_tiers"),
        (
            "board_id: 1\npush_tiers: [T1]\ncolumns: {colour: {id: c, type: text}}\n",
            "unknown field",
        ),
        (
            "board_id: 1\npush_tiers: [T1]\ncolumns: {tier: {id: c, type: rainbow}}\n",
            "type must be",
        ),
        ("board_id: 1\npush_tiers: [T1]\ncolumns: {tier: {id: c}}\n", "exactly 'id' and 'type'"),
        ("board_id: 1\npush_tiers: [T1]\nboard: 2\n", "unknown key"),
        ("board_id: 1\npush_tiers: [T1]\ncolumns: [tier]\n", "columns must be a mapping"),
        ("board_id: [1\n", "cannot read board config"),
    ],
)
def test_board_config_errors(tmp_path, text, message):
    path = tmp_path / "board.yaml"
    path.write_text(text)
    with pytest.raises(MondayError, match=message):
        load_board_config(path)


def test_a_capped_item_says_why_on_the_board():
    from test_uk_rules import NOW as UK_NOW
    from test_uk_rules import RULES as UK_RULES
    from test_uk_rules import sample_store

    from biddue.digest import collect
    from biddue.monday import field_values

    items = collect(sample_store(), load_ruleset(UK_RULES), UK_NOW, since=None)
    car_park = next(i for i in items if i.verdict.source_ref == "ocds-h6vhtk-0786ea")
    reasons = field_values(car_park)["reasons"].splitlines()
    label = "Construction works led by a main contractor, not our services"
    assert reasons[0] == f"capped by hard rule 'construction_works': {label}"
    assert reasons[1].startswith("+40 Core work")
    fire = next(i for i in items if i.verdict.source_ref == "ocds-h6vhtk-077bad")
    assert field_values(fire)["reasons"].startswith("+40 Core work")  # no reason when not capped


def test_missing_or_non_utf8_board_config_is_a_monday_error(tmp_path):
    with pytest.raises(MondayError, match="cannot read board config"):
        load_board_config(tmp_path / "absent.yaml")
    latin = tmp_path / "latin.yaml"
    latin.write_bytes("board_id: caf\xe9\n".encode("latin-1"))
    with pytest.raises(MondayError, match="cannot read board config"):
        load_board_config(latin)


def test_monday_client_retries_only_requests_the_server_refused(monkeypatch):
    """A create that got a 5xx or a dropped connection may have landed; repeating it could
    make a duplicate board item. Only a 429 is retried."""
    from biddue.http import HttpClient

    monkeypatch.setenv("BIDDUE_ALLOW_LIVE_PUSH", "yes")  # nothing is sent: no request is made
    client = MondayClient(token="TOKEN-SECRET").client
    assert client.retry_statuses == HttpClient.REFUSED_ONLY
    assert client.retry_network_errors is False


@pytest.mark.parametrize(
    "errors, shown",
    [
        (["plain text error"], "plain text error"),
        ("one string", "one string"),
        ([{"message": "bad"}, "and text"], "bad; and text"),
    ],
)
def test_odd_error_shapes_still_stop_the_push(monkeypatch, errors, shown):
    monkeypatch.setenv("BIDDUE_ALLOW_LIVE_PUSH", "yes")  # fake transport: nothing leaves
    body = json.dumps({"errors": errors}).encode()
    transport = Recording([Response(200, {}, body)])
    client = MondayClient(token="TOKEN-SECRET", client=client_for(transport))
    with pytest.raises(MondayError) as stop:
        client.execute("query { me { id } }", {})
    assert str(stop.value) == f"Monday rejected the request: {shown}"


def test_data_that_is_not_an_object_reads_as_empty(monkeypatch):
    monkeypatch.setenv("BIDDUE_ALLOW_LIVE_PUSH", "yes")  # fake transport: nothing leaves
    body = json.dumps({"data": ["odd"]}).encode()
    transport = Recording([Response(200, {}, body)])
    client = MondayClient(token="TOKEN-SECRET", client=client_for(transport))
    assert client.execute("query { me { id } }", {}) == {}
