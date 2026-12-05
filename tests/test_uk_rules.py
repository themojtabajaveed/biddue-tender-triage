"""The example UK tier rules on a day of real Find a Tender notices (sample_uk_20261013),
scored as of the next morning. Rules decide; an AI may only add or remove soft points, and
only with a quote that is really in the notice."""

import re
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path

import pytest
from conftest import client_for

from biddue.ai import Judgement
from biddue.cli import ReplayTransport, main
from biddue.ingest import run_ingest
from biddue.rubric import load_ruleset, parse_ruleset, score
from biddue.sources.uk_fts import UkFindATender, normalise_release, parse_release
from biddue.store import SqliteStore

ROOT = Path(__file__).parent.parent
RULES = ROOT / "config/rules/example_uk_building_services.yaml"
SAMPLE = ROOT / "tests/fixtures/uk_fts/sample_uk_20261013"
NOW = datetime(2026, 10, 14, 9, tzinfo=UTC)

# Rules only (no AI). The car park scores 90 (it carries CPV 71000000 among its construction
# codes and mentions fire protection), but the construction_works cap holds it at T2.
EXPECTED_TOP = {
    "ocds-h6vhtk-077bad": ("T1", 90),  # Fire Risk Assessments - Domestic
    "ocds-h6vhtk-0786ea": ("T2", 90),  # The Friary Multi-Storey Car Park Refurbishment: capped
    "ocds-h6vhtk-06f8e3": ("T2", 80),  # Fire alarm and fire fighting systems maintenance
    "ocds-h6vhtk-0786ae": ("T2", 75),  # Medical Gas Pipeline Authorising Engineer
    "ocds-h6vhtk-0786d9": ("T2", 75),  # RIBA Stage 1 Feasibility Study
}


def sample_store(path=":memory:") -> SqliteStore:
    store = SqliteStore(path)
    source = UkFindATender(client=client_for(ReplayTransport(SAMPLE)))
    window = (datetime(2026, 10, 13, 8, tzinfo=UTC), datetime(2026, 10, 14, 8, tzinfo=UTC))
    run_ingest(source, store, *window, clock=lambda: NOW)
    store.commit()
    return store


@pytest.fixture(scope="module")
def verdicts():
    rules = load_ruleset(RULES)
    return {o.source_ref: (o, score(o, rules, NOW)) for o in sample_store().opportunities()}


def test_tiers_are_t1_90_t2_70_t3_below():
    rules = load_ruleset(RULES)
    assert [(t.name, t.min) for t in rules.tiers] == [("T1", 90), ("T2", 70), ("T3", 0)]
    assert [rules.tier_for(s) for s in (100, 90, 89, 70, 69, 0)] == [
        "T1", "T1", "T2", "T2", "T3", "T3"]  # fmt: skip


def test_rules_only_verdicts_on_real_notices(verdicts):
    top = {ref: (v.tier, v.score) for ref, (_, v) in verdicts.items() if v.tier != "T3"}
    assert top == EXPECTED_TOP
    forced = Counter(v.forced_by for _, v in verdicts.values())
    assert forced == {None: 51, "too_big": 12, "not_open": 7, "too_late": 5}
    assert Counter(v.tier for _, v in verdicts.values()) == {"T1": 1, "T2": 4, "T3": 70}
    capped = {ref: v.capped_by for ref, (_, v) in verdicts.items() if v.capped_by}
    assert capped == {"ocds-h6vhtk-0786ea": "construction_works"}
    assert all(v.ai_model is None for _, v in verdicts.values())


def test_an_unreadable_amount_asks_for_a_human_check():
    """value_unreadable (an amount that is NaN, negative, true/false...) is a data gap like
    a missing deadline: the example rules take 5 points off and say why."""
    release = parse_release({
        "ocid": "ocds-h6vhtk-SYNV01", "id": "SYN-V01-2026", "tag": ["tender"],
        "tender": {"title": "Fire alarm servicing (synthetic)", "value": {"amount": "NaN"}},
    })  # fmt: skip
    opp = normalise_release(release)
    assert "value_unreadable" in opp.quality_flags
    gaps = next(r for r in score(opp, load_ruleset(RULES), NOW).results if r.rule_id == "data_gaps")
    assert (gaps.outcome, gaps.points) == ("hit", -5)
    assert "unreadable" in gaps.label


def test_ai_rules_are_unknown_without_a_judge_and_cost_nothing(verdicts):
    _, v = verdicts["ocds-h6vhtk-077bad"]
    ai = [r for r in v.results if r.rule_id.startswith("ai_")]
    assert [(r.outcome, r.points, r.seen) for r in ai] == [
        ("unknown", 0, "AI judge not configured")] * 2  # fmt: skip


def test_every_quote_is_copied_from_the_notice(verdicts):
    quoted = 0
    for opp, v in verdicts.values():
        text = " ".join(" ".join(t for t in (opp.title, opp.description) if t).split())
        for r in v.results:
            if r.evidence:
                quoted += 1
                assert r.outcome == "hit"
                assert r.evidence.strip("…") in text
    assert quoted == 18  # 16 score-rule quotes, 2 construction_works titles
    _, fire = verdicts["ocds-h6vhtk-077bad"]
    scope = next(r for r in fire.results if r.rule_id == "scope_words")
    assert scope.evidence.startswith("Fire Risk Assessments - Domestic")
    _, car_park = verdicts["ocds-h6vhtk-0786ea"]
    scope = next(r for r in car_park.results if r.rule_id == "scope_words")
    assert "fire protection" in scope.evidence


def test_only_notice_text_is_ever_quoted():
    rules = parse_ruleset(
        "name: x\ntiers: [{name: T1, min: 1}, {name: T2, min: 0}]\nrules:\n"
        "  - {id: flags, when: {field: quality_flags, contains_any: [value]}, points: 1}\n"
        "  - {id: words, when: {field: title, contains_any: [fire]}, points: 1}\n"
    )
    opp = sample_store().opportunities()[0]
    opp.quality_flags, opp.title = ["value_missing"], "Fire door inspections"
    results = {r.rule_id: (r.outcome, r.evidence) for r in score(opp, rules, NOW).results}
    assert results == {"flags": ("hit", ""), "words": ("hit", "Fire door inspections")}


class QuotingJudge:
    """Answers both AI questions with a fixed score and quote."""

    model = "fake-judge"

    def __init__(self, fit, risk):
        self.answers, self.calls = {"ai_scope_fit": fit, "ai_capability_risk": risk}, 0

    def judge(self, notice, questions):
        self.calls += 1
        return {q.id: self.answers[q.id] for q in questions}


def test_an_ai_answer_without_a_real_quote_earns_nothing(verdicts):
    opp, before = verdicts["ocds-h6vhtk-0786ea"]
    judge = QuotingJudge(
        Judgement(3, "a refurbishment of a car park", "invented quote"),
        Judgement(2, "", "no quote at all"),
    )
    after = score(opp, load_ruleset(RULES), NOW, judge)
    ai = {r.rule_id: (r.outcome, r.points, r.evidence) for r in after.results if r.points == 0
          and r.rule_id.startswith("ai_")}  # fmt: skip
    assert ai == {
        "ai_scope_fit": ("unsupported", 0, ""),
        "ai_capability_risk": ("unsupported", 0, ""),
    }
    assert (after.tier, after.score) == (before.tier, before.score)


def test_a_one_word_quote_cannot_carry_an_ai_claim(verdicts):
    opp, before = verdicts["ocds-h6vhtk-0786ea"]
    assert "the" in opp.description and "fire" in opp.description.lower()
    judge = QuotingJudge(Judgement(3, "fire", "one word"), Judgement(0, "", "no"))
    after = score(opp, load_ruleset(RULES), NOW, judge)
    fit = next(r for r in after.results if r.rule_id == "ai_scope_fit")
    assert (fit.outcome, fit.points, fit.evidence) == ("unsupported", 0, "")
    assert "quote too short" in fit.seen and after.score == before.score


def test_a_quoted_ai_answer_moves_soft_points_only(verdicts):
    opp, before = verdicts["ocds-h6vhtk-0786ea"]
    judge = QuotingJudge(
        Judgement(0, "", "a car park refurbishment, not inspection work"),
        Judgement(3, "works to the fire protection of the existing steelwork", "specialist"),
    )
    after = score(opp, load_ruleset(RULES), NOW, judge)
    risk = next(r for r in after.results if r.rule_id == "ai_capability_risk")
    assert (risk.outcome, risk.points) == ("hit", -10)
    assert risk.evidence == "works to the fire protection of the existing steelwork"
    assert (before.tier, before.capped_by) == ("T2", "construction_works")
    assert (after.tier, after.score, after.capped_by) == ("T2", 80, None)  # 80: no cap needed


def test_the_ai_is_never_asked_once_a_hard_rule_has_decided(verdicts):
    opp, _ = verdicts["ocds-h6vhtk-0552df"]  # 280 million pounds: too_big
    judge = QuotingJudge(Judgement(3, opp.title, "yes"), Judgement(0, "", "no"))
    after = score(opp, load_ruleset(RULES), NOW, judge)
    assert (after.tier, after.forced_by, judge.calls) == ("T3", "too_big", 0)


def test_cli_explain_shows_quotes(tmp_path, capsys):
    sample_store(str(tmp_path / "s.db")).close()
    args = ["score", "--db", str(tmp_path / "s.db"), "--rules", str(RULES),
            "--now", "2026-10-14T10:00:00", "--explain"]  # fmt: skip
    assert main(args) == 0
    out = capsys.readouterr().out
    assert re.search(r'quote: "Fire Risk Assessments - Domestic', out)
    assert out.index("T1 · score 90") < out.index("T2 · score 80") < out.index("T3 · score")
