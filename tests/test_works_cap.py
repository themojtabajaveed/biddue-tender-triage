"""The `cap` hard rule and the UK example's construction_works check, on SYNTHETIC notices
(invented titles and codes, written to sit on each side of the rule)."""

from datetime import UTC, datetime, timedelta

import pytest

from biddue.models import Classification, Opportunity
from biddue.rubric import RulesetError, load_ruleset, parse_ruleset, score

NOW = datetime(2026, 10, 14, 9, tzinfo=UTC)
UK_RULES = load_ruleset("config/rules/example_uk_building_services.yaml")


def synthetic(title, cpvs, description="Includes fire safety checks."):
    """Scores 90 on the UK example's rules before any cap: core CPV 71, a scope word, SME,
    a value in band and 20 days to respond."""
    return Opportunity(
        source="uk_fts", source_ref=f"SYN-{abs(hash(title)) % 10**6}", release_id="x",
        release_date=NOW, notice_type="tender", title=title, description=description,
        buyer_name="A council", country="GB",
        classifications=[Classification("CPV", c) for c in cpvs], eligibility=["SME"],
        value_min=400000.0, value_max=400000.0, currency="GBP",
        deadline_at=NOW + timedelta(days=20), status="open",
    )  # fmt: skip


@pytest.mark.parametrize(
    "title, cpvs, tier, capped_by",
    [
        # construction works whose title names building work: held at T2
        ("Refurbishment of Central Library", ["45453000", "71000000"], "T2", "construction_works"),
        ("Extension to Hillside Primary School", ["45214200", "71200000"], "T2",
         "construction_works"),
        ("Multi-storey car park resurfacing", ["45233000", "71000000"], "T2",
         "construction_works"),
        # services, or the firm's own installation trades: not capped
        ("Roof condition survey of council offices", ["71315000"], "T1", None),  # main CPV 71
        ("Fire alarm installation and replacement", ["45312100", "71000000"], "T1", None),  # 4531
        ("Refurbishment of heating plant", ["45331000", "71000000"], "T1", None),  # 4533
        ("Construction design and management advice", ["71000000", "45000000"], "T1", None),
        # services that name building work in the title: never demoted (review finding)
        ("Refurbishment feasibility study for the town hall", ["45453000", "71241000"], "T1", None),
        ("Condition survey ahead of roof replacement", ["45261000", "71315000"], "T1", None),
        ("Extension of fire door inspection contract", ["45343000", "71317100"], "T1", None),
        ("Design and inspection services for school extension", ["45214200", "71000000"], "T1",
         None),
        ("Fire door replacement and roof void fire stopping", ["45343000", "71317100"], "T1",
         None),  # fire-prevention installation (45343) is the firm's own trade
    ],
)  # fmt: skip
def test_construction_works_are_capped_at_t2_and_services_are_not(title, cpvs, tier, capped_by):
    v = score(synthetic(title, cpvs), UK_RULES, NOW)
    assert (v.score, v.tier, v.capped_by) == (90, tier, capped_by)
    hard = next(r for r in v.results if r.rule_id == "construction_works")
    if capped_by:
        assert hard.outcome == "hit" and hard.evidence == title  # the title is quoted
        assert "capped at T2 by hard rule 'construction_works'" in v.explain()


RULES = """
name: caps
tiers: [{name: T1, min: 90}, {name: T2, min: 70}, {name: T3, min: 0}]
hard_rules:
  - {id: soft_cap, when: {field: title, contains_any: [works]}, cap: T2}
  - {id: hard_cap, when: {field: title, contains_any: [demolition]}, cap: T3}
  - {id: closed, when: {field: status, any_of: [closed]}, then: T3}
  - {id: rescue, when: {field: title, contains_any: [rescue]}, then: T1}
rules:
  - {id: base_points, when: {field: country, any_of: [GB]}, points: 95}
  - {id: low, when: {field: title, contains_any: [low]}, points: -40}
"""


def tiny(title, status="open"):
    return Opportunity(source="s", source_ref=title, release_id="r", release_date=NOW,
                       notice_type="tender", title=title, description=None, buyer_name=None,
                       country="GB", status=status)  # fmt: skip


@pytest.mark.parametrize(
    "title, status, tier, capped_by, forced_by",
    [
        ("plain", "open", "T1", None, None),
        ("works", "open", "T2", "soft_cap", None),
        ("works and demolition", "open", "T3", "hard_cap", None),  # the strictest cap wins
        ("low works", "open", "T3", None, None),  # 55 is T3 already: a cap never raises it
        ("works", "closed", "T3", None, "closed"),  # a forcing rule decides, caps do not apply
        ("rescue works", "open", "T1", None, "rescue"),
    ],
)
def test_cap_semantics(title, status, tier, capped_by, forced_by):
    v = score(tiny(title, status), parse_ruleset(RULES), NOW)
    assert (v.tier, v.capped_by, v.forced_by) == (tier, capped_by, forced_by)


@pytest.mark.parametrize(
    "rule, message",
    [
        ("{id: x, when: {field: title, contains_any: [a]}, then: T3, cap: T2}", "exactly one"),
        ("{id: x, when: {field: title, contains_any: [a]}}", "exactly one"),
        ("{id: x, when: {field: title, contains_any: [a]}, cap: T9}", "'cap' must be one of"),
    ],
)
def test_a_hard_rule_sets_or_caps_never_both(rule, message):
    text = f"name: x\ntiers: [{{name: T1, min: 50}}, {{name: T2, min: 0}}]\nhard_rules: [{rule}]\n"
    text += "rules: [{id: r, when: {field: country, any_of: [GB]}, points: 1}]\n"
    with pytest.raises(RulesetError, match=message):
        parse_ruleset(text)


def test_none_prefix_and_main_cpv():
    rules = parse_ruleset(
        "name: x\ntiers: [{name: T1, min: 1}, {name: T2, min: 0}]\nrules:\n"
        "  - {id: works, when: {field: main_cpv, none_prefix: ['4531']}, points: 1}\n"
    )
    cases = (["45312100", "71000000"], ["71000000", "45312100"], [])
    scores = [score(synthetic("t", c), rules, NOW).score for c in cases]
    assert scores == [0, 1, 0]  # the main (first) CPV only; no CPV at all is unknown


def test_contains_none():
    rules = parse_ruleset(
        "name: x\ntiers: [{name: T1, min: 1}, {name: T2, min: 0}]\nrules:\n"
        "  - {id: plain, when: {field: title, contains_none: [survey, design]}, points: 1}\n"
    )
    assert score(synthetic("Roof SURVEY", ["71000000"]), rules, NOW).score == 0  # any case
    assert score(synthetic("Roof works", ["71000000"]), rules, NOW).score == 1


class GenerousJudge:
    model = "fake"

    def judge(self, notice, questions):
        from biddue.ai import Judgement

        quote = " ".join(notice.split()[:4])
        return {q.id: Judgement(3, quote, "yes") if "fit" in q.id else Judgement(0, "", "no")
                for q in questions}  # fmt: skip


def test_ai_soft_points_cannot_lift_a_capped_notice():
    opp = synthetic("Refurbishment of Central Library", ["45453000", "71000000"])
    v = score(opp, UK_RULES, NOW, GenerousJudge())
    fit = next(r for r in v.results if r.rule_id == "ai_scope_fit")
    assert (fit.outcome, fit.points) == ("hit", 10)
    assert (v.score, v.tier, v.capped_by) == (100, "T2", "construction_works")
