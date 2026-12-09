"""contains_any / contains_none: how a term's words, dashes, apostrophes and plural are matched.

The rule is in rubric._find_term. These tests pin what it adds to the whole-word rule of
a06b815 (hyphen or dash = space between a phrase's words, ies after a consonant + y, curly =
straight apostrophe), what it must still refuse, and that it is a strict superset: on every
recorded notice, nothing the earlier rule matched stops matching.
"""

import json
import re
from datetime import UTC, datetime
from pathlib import Path

import pytest
import yaml
from test_rubric import NOW, opp, rules

from biddue.models import RawRelease
from biddue.rubric import _ALNUM, FIELDS, _find_term, parse_ruleset, score
from biddue.sources import uk_cf, uk_fts
from biddue.sources.email_alerts import EmailAlerts, EmlDirectory

FIXTURES = Path(__file__).parent / "fixtures"
RULES = Path(__file__).parent.parent / "config" / "rules"


def matches(term: str, text: str) -> str | None:
    m = _find_term(text, term)
    return m.group(0) if m else None


# --- a phrase's words: whitespace or one hyphen or dash, either way round ---------------------


@pytest.mark.parametrize(
    "term, text, matched",
    [
        # a spaced term finds the hyphenated spelling, as real notices write it
        ("multi storey car park", "The Friary Multi-Storey Car Park Refurbishment",
         "Multi-Storey Car Park"),  # uk_fts 096721-2026
        ("on site", "On-site support and anti-virus updates", "On-site"),  # 096684-2026
        ("f gas", "Including F-Gas compliance checks", "F-Gas"),  # 096598-2026
        ("new build", "New-build primary school", "New-build"),
        ("risk assessment", "Fire risk-assessments of flats", "risk-assessments"),
        # a hyphenated term finds the spaced spelling
        ("fit-out", "Office fit out, second floor", "fit out"),
        ("multi-storey", "Multi storey car park", "Multi storey"),
        # Unicode hyphens and dashes count as a hyphen, in the text and in the term
        ("fit-out", "Office fit‑out (non-breaking hyphen)", "fit‑out"),
        ("fit-out", "Office fit–out (en dash)", "fit–out"),
        ("fit–out", "Office fit-out", "fit-out"),
        ("new build", "New‐build school", "New‐build"),
        # the plural still applies to the last word only
        ("fit-out", "Two fit-outs and a strip-out", "fit-outs"),
    ],
)  # fmt: skip
def test_hyphen_dash_and_space_between_words_are_the_same(term, text, matched):
    assert matches(term, text) == matched


@pytest.mark.parametrize(
    "term, text",
    [
        # words are never joined or split: list `helpdesk` too if you mean it
        ("help desk", "Contact the Helpdesk on 0800 000 000"),
        ("helpdesk", "Help desk and service desk"),
        ("fit-out", "Fitout of the ground floor"),
        # a spaced hyphen separates clauses, not a phrase's words
        ("4 building", "Lot 4 - Building Surveyors"),
        ("fire safety", "Lot 1 – Fire – Safety signage"),
        # two separators are not one: a phrase's words must be next to each other
        ("fire safety", "Fire--safety"),
        ("fire safety", "Fire -safety"),
        # still whole words at both ends: a hyphenated term does not match inside a longer word
        ("fit-out", "Refit-outfitting store"),
        ("on site", "Common-sited plant"),
    ],
)
def test_words_are_not_joined_and_spaced_dashes_do_not_join_a_phrase(term, text):
    assert matches(term, text) is None


# --- the plural: s or es, and ies after a consonant + y ---------------------------------------


@pytest.mark.parametrize(
    "term, text, matched",
    [
        ("study", "Feasibility studies for two sites", "studies"),
        ("feasibility study", "Two feasibility studies", "feasibility studies"),
        ("facility", "Facilities management", "Facilities"),
        ("battery", "Replacement batteries for UPS units", "batteries"),
        ("study", "A feasibility study", "study"),  # the singular still matches
        ("survey", "Condition surveys", "surveys"),  # vowel + y: the plural is the s form
    ],
)
def test_consonant_y_plural_is_ies(term, text, matched):
    assert matches(term, text) == matched


@pytest.mark.parametrize(
    "term, text",
    [
        ("survey", "Panel of building surveyors"),  # -ors is a different word, not a plural
        ("survey", "Topographical surveying"),  # nor is -ing
        ("roof", "Flat roofing system"),
        ("roof", "Proof of cover"),  # nor is a longer word
        ("survey", "Surveies"),  # ies only after a consonant + y
        ("study", "Studied options"),  # nor is -ied
        ("city", "Authenticity checks"),  # whole words at the start too
    ],
)
def test_no_other_word_endings(term, text):
    assert matches(term, text) is None


# --- apostrophes -----------------------------------------------------------------------------


@pytest.mark.parametrize(
    "term, text, matched",
    [
        ("client's", "The Client’s intention is to procure", "Client’s"),  # 096538-2026
        ("client’s", "The client's own surveyor", "client's"),
        ("contractor's all risk", "Contractor’s All Risk insurance", "Contractor’s All Risk"),
    ],
)  # fmt: skip
def test_straight_and_curly_apostrophes_are_the_same(term, text, matched):
    assert matches(term, text) == matched


def test_apostrophe_is_not_a_wildcard():
    assert matches("client's", "The clients intention") is None
    assert matches("client's", "The client`s intention") is None  # a backtick is not one


# --- rules and evidence ----------------------------------------------------------------------


def test_a_works_cap_fires_on_fit_out_and_is_lifted_by_studies_with_the_quote_it_hit():
    body = """
    hard_rules:
      - id: works
        when:
          all:
            - {field: title, contains_any: [refurbishment, fit out]}
            - {field: title, contains_none: [study, survey]}
        cap: T2
    rules:
      - {id: r, when: {field: title, contains_any: [fit out]}, points: 1}
    """
    ruleset = parse_ruleset(rules(body))
    fit_out = score(opp(title="Office fit-out, Block C"), ruleset, NOW).results
    assert [(r.rule_id, r.outcome) for r in fit_out] == [("works", "hit"), ("r", "hit")]
    assert fit_out[1].evidence == "Office fit-out, Block C"  # the quote is the match itself
    studies = score(opp(title="Feasibility studies for the Block C refurbishment"), ruleset, NOW)
    assert studies.results[0].outcome == "miss"  # a professional service: not capped


def test_terms_with_no_word_never_match():
    assert matches(" - ", "Lot 1 - Fire") is None
    assert matches("", "anything") is None


# --- a strict superset of the earlier rule, on every recorded notice -------------------------


def earlier_rule(text: str, term: str) -> re.Match[str] | None:
    """_find_term as of a06b815, verbatim: whitespace between words, a trailing s or es."""
    words = str(term).split()
    if not words:
        return None
    body = r"\s+".join(re.escape(w) for w in words)
    return re.search(rf"(?<!{_ALNUM}){body}(?:s|es)?(?!{_ALNUM})", text, re.IGNORECASE)


def recorded_notices() -> list:
    notices = []
    for folder, source in (("uk_fts", uk_fts), ("uk_cf", uk_cf)):
        for page in sorted((FIXTURES / folder).rglob("*.json")):
            for release in json.loads(page.read_text()).get("releases", []):
                raw = source.parse_release(release)
                if isinstance(raw, RawRelease) and (o := source.normalise_release(raw)):
                    notices.append(o)
    alerts = EmailAlerts(EmlDirectory(FIXTURES / "email_alerts"))
    window = (datetime(2000, 1, 1, tzinfo=UTC), datetime(2100, 1, 1, tzinfo=UTC))
    for item in alerts.fetch(*window):
        if isinstance(item, RawRelease) and (o := alerts.normalise(item)):
            notices.append(o)
    return notices


def example_terms() -> set[str]:
    terms: set[str] = set()

    def walk(when):
        for part in when.get("all") or when.get("any") or []:
            walk(part)
        terms.update(when.get("contains_any", []) + when.get("contains_none", []))

    for path in RULES.glob("*.yaml"):
        data = yaml.safe_load(path.read_text())
        for rule in (data.get("hard_rules") or []) + data["rules"]:
            if "when" in rule:
                walk(rule["when"])
    return terms


# Terms a buyer could plausibly write, beyond the examples: phrases notices hyphenate, ies plurals.
PROBES = {
    "multi storey car park", "on site", "in house", "f gas", "long term", "day to day",
    "end to end", "anti virus", "cloud hosted", "client's", "facility", "help desk", "IT",
}  # fmt: skip


def test_nothing_the_earlier_rule_matched_stops_matching_on_recorded_notices():
    notices = recorded_notices()
    assert len(notices) > 100  # every normalised notice in tests/fixtures
    terms = example_terms() | PROBES
    newly = set()
    for notice in notices:
        for field in ("title", "description", "text"):
            text = FIELDS[field](notice, NOW) or ""
            for term in terms:
                before, after = earlier_rule(text, term), _find_term(text, term)
                assert after or not before, (term, notice.release_id, field)
                if after and not before:
                    newly.add(term)
    # The example rules' own terms match exactly as before on this data: no verdict changes.
    assert newly.isdisjoint(example_terms())
    # What the change is for: these spellings appear in the recorded notices.
    assert {"multi storey car park", "on site", "f gas", "client's", "facility"} <= newly
