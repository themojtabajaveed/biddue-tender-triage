import textwrap
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from biddue.models import Classification, Opportunity
from biddue.rubric import RulesetError, load_ruleset, parse_ruleset, score

EXAMPLE = Path(__file__).parent.parent / "config" / "rules" / "example_govcon_it.yaml"
NOW = datetime(2026, 10, 20, 12, tzinfo=UTC)

TIERS = """
tiers:
  - {name: T1, min: 90}
  - {name: T2, min: 70}
  - {name: T3, min: 0}
"""


def rules(body: str, base: int = 0) -> str:
    return f"name: test\nbase: {base}\n{TIERS}\n" + textwrap.dedent(body)


def opp(**overrides) -> Opportunity:
    fields = dict(
        source="us_email_alerts", source_ref="ABC26Q0001", release_id="r1", release_date=NOW,
        notice_type="solicitation", title="Cloud migration", description=None,
        buyer_name="VA", country="US", classifications=[Classification("NAICS", "541512")],
        eligibility=["SB"], deadline_at=NOW + timedelta(days=20), status="open",
    )  # fmt: skip
    fields.update(overrides)
    return Opportunity(**fields)


ZERO_RULE = """
rules:
  - {id: noop, when: {field: country, any_of: [XX]}, points: 0}
"""


@pytest.mark.parametrize(
    "base, tier",
    [(100, "T1"), (90, "T1"), (89, "T2"), (70, "T2"), (69, "T3"), (0, "T3")],
)
def test_tier_boundaries_are_exact(base, tier):
    verdict = score(opp(), parse_ruleset(rules(ZERO_RULE, base)), NOW)
    assert (verdict.score, verdict.tier) == (base, tier)


def test_score_is_clamped_to_0_and_100():
    body = """
    rules:
      - {id: big, when: {field: country, any_of: [US]}, points: 30}
      - {id: bad, when: {field: country, any_of: [GB]}, points: -500}
    """
    assert score(opp(), parse_ruleset(rules(body, 95)), NOW).score == 100
    assert score(opp(country="GB"), parse_ruleset(rules(body, 10)), NOW).score == 0


def test_hard_rule_overrides_a_top_score_and_first_firing_wins():
    body = """
    hard_rules:
      - {id: first, when: {field: status, any_of: [open]}, then: T3}
      - {id: second, when: {field: country, any_of: [US]}, then: T2}
    rules:
      - {id: all_in, when: {field: country, any_of: [US]}, points: 100}
    """
    verdict = score(opp(), parse_ruleset(rules(body)), NOW)
    assert (verdict.score, verdict.tier, verdict.forced_by) == (100, "T3", "first")
    assert [r.outcome for r in verdict.results if r.kind == "hard"] == ["hit", "hit"]


def test_hard_rule_can_force_a_tier_upwards():
    hard = "hard_rules:\n  - {id: key_buyer, when: {field: buyer_name, any_of: [va]}, then: T1}\n"
    body = hard + ZERO_RULE
    verdict = score(opp(), parse_ruleset(rules(body)), NOW)
    assert (verdict.score, verdict.tier, verdict.forced_by) == (0, "T1", "key_buyer")


def test_missing_field_is_unknown_never_a_quiet_miss():
    body = """
    hard_rules:
      - {id: cautious, when: {field: days_to_deadline, max: 3}, then: T3, if_missing: fire}
      - {id: relaxed, when: {field: eligibility, any_of: [8(a)]}, then: T3}
    rules:
      - {id: time, when: {field: days_to_deadline, min: 14}, points: 15, if_missing: -5}
      - {id: value, when: {field: value_max, min: 100000}, points: 10}
    """
    ruleset = parse_ruleset(rules(body))
    verdict = score(opp(deadline_at=None, eligibility=[]), ruleset, NOW)
    by_id = {r.rule_id: r for r in verdict.results}
    assert by_id["cautious"].outcome == "unknown" and verdict.forced_by == "cautious"
    assert by_id["relaxed"].outcome == "unknown"
    assert (by_id["time"].outcome, by_id["time"].points) == ("unknown", -5)
    assert (by_id["value"].outcome, by_id["value"].points) == ("unknown", 0)
    assert verdict.unknown == ["cautious", "relaxed", "time", "value"]
    assert verdict.score == 0  # -5 clamped


def test_missing_test_is_explicit_and_never_unknown():
    body = """
    rules:
      - {id: no_deadline, when: {field: days_to_deadline, missing: true}, points: -20}
      - {id: has_value, when: {field: value_max, missing: false}, points: 5}
    """
    verdict = score(opp(deadline_at=None), parse_ruleset(rules(body, 50)), NOW)
    assert [(r.outcome, r.points) for r in verdict.results] == [("hit", -20), ("miss", 0)]


@pytest.mark.parametrize(
    "condition, overrides, expected",
    [
        ("{field: eligibility, any_of: [sb]}", {}, "hit"),  # case-insensitive
        ("{field: country, none_of: [US]}", {}, "miss"),
        ("{field: naics, any_prefix: ['5415']}", {}, "hit"),
        ("{field: naics, any_prefix: ['5416']}", {}, "miss"),
        ("{field: text, contains_any: [MIGRATION]}", {}, "hit"),
        ("{field: days_to_deadline, min: 20}", {}, "hit"),  # inclusive
        ("{field: days_to_deadline, max: 20}", {}, "hit"),  # inclusive
        ("{field: days_to_deadline, min: 20.01}", {}, "miss"),
        ("{field: days_to_deadline, max: 0}", {"deadline_at": NOW - timedelta(days=1)}, "hit"),
        ("{field: value_max, min: 100, max: 200}", {"value_max": 150.0}, "hit"),
        ("{field: value_max, min: 100, max: 200}", {"value_max": 250.0}, "miss"),
        ("{all: [{field: country, any_of: [US]}, {field: value_max, min: 1}]}", {}, "unknown"),
        ("{all: [{field: country, any_of: [GB]}, {field: value_max, min: 1}]}", {}, "miss"),
        ("{any: [{field: country, any_of: [US]}, {field: value_max, min: 1}]}", {}, "hit"),
        ("{any: [{field: country, any_of: [GB]}, {field: value_max, min: 1}]}", {}, "unknown"),
    ],
)
def test_operators(condition, overrides, expected):
    body = f"rules:\n  - {{id: r, when: {condition}, points: 1}}\n"
    verdict = score(opp(**overrides), parse_ruleset(rules(body)), NOW)
    assert verdict.results[0].outcome == expected


@pytest.mark.parametrize(
    "body, message",
    [
        ("rules: [{id: r, when: {field: country, any_of: [US]}, point: 1}]", "unknown key"),
        ("rules: [{id: r, when: {field: colour, any_of: [US]}, points: 1}]", "unknown field"),
        ("rules: [{id: r, when: {field: country, equals: US}, points: 1}]", "unknown key"),
        ("rules: [{id: r, when: {field: country, any_of: [US]}, points: 2.5}]", "whole number"),
        ("rules: [{id: r, when: {field: country, any_of: [US]}, points: true}]", "whole number"),
        ("rules: [{id: r, when: {field: country, any_of: [US]}}]", "'points' is required"),
        ("rules: [{id: r, when: {field: country, any_of: []}, points: 1}]", "non-empty list"),
        ("rules: [{id: r, when: {field: value_max, min: lots}, points: 1}]", "needs a number"),
        ("rules: [{id: r, when: {field: text, missing: true, contains_any: [x]}, points: 1}]",
         "cannot be combined"),
        ("rules: [{id: r, when: {field: naics, any_of: [1], any_prefix: [2]}, points: 1}]",
         "use 'all'"),
        ("rules: [{id: r, when: {all: []}, points: 1}]", "non-empty list of conditions"),
        ("rules:\n  - {id: r, when: {field: country, any_of: [US]}, points: 1}\n"
         "  - {id: r, when: {field: country, any_of: [US]}, points: 1}", "duplicate id"),
        ("hard_rules: [{id: h, when: {field: country, any_of: [US]}, then: T9}]\nrules: []",
         "'then' must be one of"),
        ("rules: []", "at least one entry"),
    ],
)  # fmt: skip
def test_schema_errors_are_caught_on_load(body, message):
    with pytest.raises(RulesetError, match=message):
        parse_ruleset(rules(body))


@pytest.mark.parametrize(
    "tiers, message",
    [
        ("tiers: [{name: T1, min: 70}, {name: T2, min: 90}, {name: T3, min: 0}]", "strictly"),
        ("tiers: [{name: T1, min: 90}, {name: T2, min: 10}]", "down to 0"),
        ("tiers: [{name: T1, min: 0}]", "at least two"),
        ("tiers: [{name: T1, min: 90}, {name: T1, min: 0}]", "duplicate tier"),
        ("tiers: [{name: T1, min: 90, colour: red}, {name: T2, min: 0}]", "exactly 'name'"),
    ],
)
def test_bad_tiers_are_rejected(tiers, message):
    with pytest.raises(RulesetError, match=message):
        parse_ruleset(f"name: t\n{tiers}\n{ZERO_RULE}")


def test_bad_yaml_and_wrong_top_level():
    with pytest.raises(RulesetError, match="not valid YAML"):
        parse_ruleset("name: [unclosed")
    with pytest.raises(RulesetError, match="mapping"):
        parse_ruleset("- just a list")
    with pytest.raises(RulesetError, match="'name' is required"):
        parse_ruleset(f"{TIERS}\n{ZERO_RULE}")


def test_yaml_tags_cannot_run_code():
    with pytest.raises(RulesetError):
        parse_ruleset("name: !!python/object/apply:os.system ['echo hi']\n" + TIERS + ZERO_RULE)


def test_example_ruleset_loads_with_the_agreed_tiers():
    ruleset = load_ruleset(EXAMPLE)
    assert [(t.name, t.min) for t in ruleset.tiers] == [("T1", 90), ("T2", 70), ("T3", 0)]
    assert len(ruleset.sha256) == 64


def test_verdict_is_inspectable_and_deterministic():
    ruleset = load_ruleset(EXAMPLE)
    verdict = score(opp(), ruleset, NOW)
    data = verdict.to_dict()
    assert data == score(opp(), ruleset, NOW).to_dict()
    assert sum(r["points"] for r in data["results"]) == 100  # 40 + 25 + 20 + 15
    assert (data["tier"], data["forced_by"], data["ruleset_sha256"]) == ("T1", None, ruleset.sha256)
    explained = verdict.explain()
    assert "Core NAICS" in explained and "+40" in explained


def test_hard_rule_deadline_boundary_at_exactly_three_days():
    ruleset = load_ruleset(EXAMPLE)
    at_three = score(opp(deadline_at=NOW + timedelta(days=3)), ruleset, NOW)
    just_over = score(opp(deadline_at=NOW + timedelta(days=3, hours=1)), ruleset, NOW)
    assert at_three.forced_by == "too_late"
    assert just_over.forced_by is None


def test_ruleset_hash_changes_with_the_rules():
    a = parse_ruleset(rules(ZERO_RULE))
    b = parse_ruleset(rules(ZERO_RULE.replace("points: 0", "points: 1")))
    assert a.sha256 != b.sha256


def test_non_utf8_ruleset_is_a_ruleset_error(tmp_path):
    path = tmp_path / "rules.yaml"
    path.write_bytes("name: Caf\xe9\n".encode("latin-1"))
    with pytest.raises(RulesetError, match="not UTF-8"):
        load_ruleset(path)


# --- contains_any / contains_none match whole words, not substrings ---------------------------
# Terms from the UK example rules. Rule: no letter or digit just before or after the term; one
# plural (a trailing s or es, or ies after a consonant + y); a phrase's words in order. Phrase
# separators, dashes and apostrophes: tests/test_text_match.py.


def text_outcome(op: str, terms: str, title: str, description: str | None = None) -> str:
    body = f"rules:\n  - {{id: r, when: {{field: text, {op}: [{terms}]}}, points: 1}}\n"
    verdict = score(opp(title=title, description=description), parse_ruleset(rules(body)), NOW)
    return verdict.results[0].outcome


@pytest.mark.parametrize(
    "terms, title, expected",
    [
        # substring false positives: the term sits inside a longer word
        ("roof", "Waterproofing of basement walls", "miss"),
        ("roof", "Proof of cover required at tender", "miss"),
        ("fire", "Ceasefire monitoring support", "miss"),
        ("fire", "Firewall replacement for the data centre", "miss"),
        ("survey", "Panel of building surveyors", "miss"),  # -ors is not a plural
        ("roof", "Roofing contractor framework", "miss"),  # nor is -ing
        # true positives that must still match, whatever the case or punctuation
        ("roof", "Roof replacement at the depot", "hit"),
        ("fire", "FIRE alarm servicing", "hit"),
        ("fire", "Fire-fighting equipment maintenance", "hit"),
        ("fire", "Annual check (fire).", "hit"),
        # the one plural rule: a trailing s or es
        ("survey", "Condition surveys of 40 schools", "hit"),
        ("fire", "Fires and floods recovery", "hit"),
        ("risk assessment", "Fire risk assessments - domestic", "hit"),
        # multi-word phrases: whole words, any whitespace between them
        ("risk assessment", "Fire risk\n  assessment of flats", "hit"),
        ("risk assessment", "A brisk assessment of options", "miss"),
        ("new build", "New build primary school", "hit"),
        ("new build", "Renew building insurance", "miss"),
    ],
)
def test_contains_any_matches_whole_words(terms, title, expected):
    assert text_outcome("contains_any", terms, title) == expected


@pytest.mark.parametrize(
    "terms, title, expected",
    [
        ("design", "Works at designated sites", "hit"),  # 'design' is not in 'designated'
        ("design", "Design and build of a pavilion", "miss"),
        ("survey, study", "Feasibility studies for two sites", "miss"),  # study -> studies
        ("survey", "Panel of building surveyors", "hit"),  # -ors is not a plural
    ],
)
def test_contains_none_matches_whole_words(terms, title, expected):
    assert text_outcome("contains_none", terms, title) == expected


def test_quote_points_at_the_whole_word_not_a_substring():
    filler = "The supplier must hold public liability insurance for the full contract term. " * 2
    title = "Proof of cover is required. " + filler + "Works include roof repairs to block C."
    body = "rules:\n  - {id: r, when: {field: title, contains_any: [roof]}, points: 1}\n"
    result = score(opp(title=title), parse_ruleset(rules(body)), NOW).results[0]
    assert result.outcome == "hit"
    assert "roof repairs" in result.evidence and "Proof" not in result.evidence
