"""The buyer's own rules, from YAML, applied by code. No model decides a verdict.

A ruleset has three parts (see config/rules/README.md for the full schema):
  tiers       score thresholds, highest first; the last must start at 0
  hard_rules  checked first; the first that fires forces its tier, whatever the score
  rules       each adds (or subtracts) whole points; the total is clamped to 0..100

Every rule reports hit / miss / unknown, the points it gave and the value it saw, so a
verdict can always be explained line by line. "Unknown" means a field the rule needs is
missing; it is never silently treated as a miss.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

import yaml

from biddue.ai import (
    Judge,
    JudgeUnavailable,
    Question,
    looks_like_instructions,
    notice_text,
    scaled_points,
    verify_evidence,
)
from biddue.models import Opportunity

# --- fields a rule may test -------------------------------------------------------------------


def _codes(opp: Opportunity, scheme: str) -> list[str]:
    return [c.code for c in opp.classifications if c.scheme == scheme]


def _days_to_deadline(opp: Opportunity, now: datetime) -> float | None:
    if opp.deadline_at is None:
        return None
    return round((opp.deadline_at - now).total_seconds() / 86400, 2)


FIELDS: dict[str, Any] = {
    "source": lambda o, now: o.source,
    "country": lambda o, now: o.country,
    "origin": lambda o, now: o.origin,
    "notice_type": lambda o, now: o.notice_type,
    "status": lambda o, now: o.status,
    "title": lambda o, now: o.title,
    "description": lambda o, now: o.description,
    "text": lambda o, now: " ".join(t for t in (o.title, o.description) if t) or None,
    "buyer_name": lambda o, now: o.buyer_name,
    "currency": lambda o, now: o.currency,
    "regions": lambda o, now: o.regions,
    "eligibility": lambda o, now: o.eligibility,
    "quality_flags": lambda o, now: o.quality_flags,
    "naics": lambda o, now: _codes(o, "NAICS"),
    "cpv": lambda o, now: _codes(o, "CPV"),
    # The notice's main CPV code: tender.classification when given, else the first item's.
    "main_cpv": lambda o, now: _codes(o, "CPV")[:1],
    "psc": lambda o, now: _codes(o, "PSC"),
    "gsa_sin": lambda o, now: _codes(o, "GSA_SIN"),
    "value_min": lambda o, now: o.value_min,
    "value_max": lambda o, now: o.value_max,
    "days_to_deadline": _days_to_deadline,
    "revision": lambda o, now: o.revision,
}
# Fields where an empty list is a real answer, not a missing one: no flags means no problems.
NEVER_MISSING = {"quality_flags"}
LIST_OPERATORS = ("any_of", "none_of", "any_prefix", "none_prefix", "contains_any", "contains_none")
NUMBER_OPERATORS = ("min", "max")
CONDITION_KEYS = {"field", "missing", *LIST_OPERATORS, *NUMBER_OPERATORS}
RULE_KEYS = {"id", "label", "when", "ask", "points", "if_missing"}
HARD_RULE_KEYS = {"id", "label", "when", "then", "cap", "if_missing"}
TOP_KEYS = {"name", "version", "base", "tiers", "hard_rules", "rules"}


class RulesetError(ValueError):
    pass


# --- loading and validation -------------------------------------------------------------------


@dataclass(frozen=True)
class Tier:
    name: str
    min: int


@dataclass(frozen=True)
class Rule:
    id: str
    label: str
    when: dict[str, Any] | None  # None for `ask` rules
    points: int = 0  # score rules (for `ask` rules: the most an AI answer can earn)
    then: str | None = None  # hard rules: the tier to force
    cap: str | None = None  # hard rules: the highest tier allowed (never raises a tier)
    if_missing: Any = None  # score rules: points when unknown; hard rules: "ignore" | "fire"
    ask: str | None = None  # a question for the AI judge instead of a `when` condition

    @property
    def hard(self) -> bool:
        return self.then is not None or self.cap is not None


@dataclass(frozen=True)
class Ruleset:
    name: str
    version: int
    base: int
    tiers: tuple[Tier, ...]
    hard_rules: tuple[Rule, ...]
    rules: tuple[Rule, ...]
    sha256: str

    def tier_for(self, score: int) -> str:
        for tier in self.tiers:
            if score >= tier.min:
                return tier.name
        raise AssertionError("unreachable: the last tier starts at 0")


def load_ruleset(path: str | Path) -> Ruleset:
    try:
        text = Path(path).read_text(encoding="utf-8")
    except UnicodeDecodeError as err:
        raise RulesetError(f"{path}: not UTF-8 text: {err.reason}") from err
    return parse_ruleset(text, source=str(path))


def parse_ruleset(text: str, source: str = "<string>") -> Ruleset:
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as err:
        raise RulesetError(f"{source}: not valid YAML: {err}") from err
    if not isinstance(data, dict):
        raise RulesetError(f"{source}: top level must be a mapping")
    _no_unknown_keys(data, TOP_KEYS, f"{source}: top level")

    name = data.get("name")
    if not isinstance(name, str) or not name.strip():
        raise RulesetError(f"{source}: 'name' is required")
    version = _int(data.get("version", 1), f"{source}: version")
    base = _int(data.get("base", 0), f"{source}: base")
    tiers = _tiers(data.get("tiers"), source)
    tier_names = {t.name for t in tiers}

    seen: set[str] = set()
    hard = tuple(_rule(r, source, seen, tier_names, hard=True) for r in _list(data, "hard_rules"))
    rules = tuple(_rule(r, source, seen, tier_names, hard=False) for r in _list(data, "rules"))
    if not rules:
        raise RulesetError(f"{source}: at least one entry under 'rules' is needed")
    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
    return Ruleset(name.strip(), version, base, tiers, hard, rules, digest)


def _tiers(raw: Any, source: str) -> tuple[Tier, ...]:
    if not isinstance(raw, list) or len(raw) < 2:
        raise RulesetError(f"{source}: 'tiers' must list at least two tiers, highest first")
    tiers = []
    for entry in raw:
        if not isinstance(entry, dict) or set(entry) != {"name", "min"}:
            raise RulesetError(f"{source}: each tier needs exactly 'name' and 'min': {entry!r}")
        tiers.append(Tier(str(entry["name"]), _int(entry["min"], f"{source}: tier min")))
    mins = [t.min for t in tiers]
    if mins != sorted(mins, reverse=True) or len(set(mins)) != len(mins):
        raise RulesetError(f"{source}: tier 'min' values must strictly decrease: {mins}")
    if mins[-1] != 0 or mins[0] > 100:
        raise RulesetError(f"{source}: tiers must run from at most 100 down to 0: {mins}")
    if len({t.name for t in tiers}) != len(tiers):
        raise RulesetError(f"{source}: duplicate tier names")
    return tuple(tiers)


def _rule(raw: Any, source: str, seen: set[str], tiers: set[str], hard: bool) -> Rule:
    kind = "hard rule" if hard else "rule"
    if not isinstance(raw, dict):
        raise RulesetError(f"{source}: each {kind} must be a mapping: {raw!r}")
    rule_id = raw.get("id")
    where = f"{source}: {kind} {rule_id!r}"
    if not isinstance(rule_id, str) or not rule_id:
        raise RulesetError(f"{source}: every {kind} needs an 'id'")
    if rule_id in seen:
        raise RulesetError(f"{where}: duplicate id")
    seen.add(rule_id)
    _no_unknown_keys(raw, HARD_RULE_KEYS if hard else RULE_KEYS, where)
    ask = raw.get("ask")
    if ask is not None:
        if "when" in raw:
            raise RulesetError(f"{where}: use either 'when' or 'ask', not both")
        if not isinstance(ask, str) or not ask.strip():
            raise RulesetError(f"{where}: 'ask' must be a question")
    else:
        _check_when(raw.get("when"), where)
    label = str(raw.get("label") or rule_id)
    if hard:
        if ("then" in raw) == ("cap" in raw):
            raise RulesetError(f"{where}: a hard rule needs exactly one of 'then' or 'cap'")
        key = "then" if "then" in raw else "cap"
        if raw[key] not in tiers:
            raise RulesetError(f"{where}: '{key}' must be one of the tiers {sorted(tiers)}")
        if_missing = raw.get("if_missing", "ignore")
        if if_missing not in ("ignore", "fire"):
            raise RulesetError(f"{where}: 'if_missing' must be 'ignore' or 'fire'")
        return Rule(rule_id, label, raw["when"], if_missing=if_missing, **{key: raw[key]})
    if "points" not in raw:
        raise RulesetError(f"{where}: 'points' is required")
    points = _int(raw["points"], f"{where}: points")
    if_missing = _int(raw.get("if_missing", 0), f"{where}: if_missing")
    if ask is not None:
        return Rule(rule_id, label, None, points=points, if_missing=if_missing, ask=ask.strip())
    return Rule(rule_id, label, raw["when"], points=points, if_missing=if_missing)


def _check_when(when: Any, where: str) -> None:
    if not isinstance(when, dict) or not when:
        raise RulesetError(f"{where}: 'when' must be a condition")
    if set(when) <= {"all"} or set(when) <= {"any"}:
        (key,) = when
        parts = when[key]
        if not isinstance(parts, list) or not parts:
            raise RulesetError(f"{where}: '{key}' needs a non-empty list of conditions")
        for part in parts:
            _check_when(part, where)
        return
    _no_unknown_keys(when, CONDITION_KEYS, where)
    name = when.get("field")
    if name not in FIELDS:
        raise RulesetError(f"{where}: unknown field {name!r}; known: {sorted(FIELDS)}")
    operators = [k for k in when if k != "field"]
    if not operators:
        raise RulesetError(f"{where}: a condition needs an operator")
    if "missing" in operators and len(operators) > 1:
        raise RulesetError(f"{where}: 'missing' cannot be combined with another operator")
    for op in operators:
        value = when[op]
        if op in LIST_OPERATORS and not (isinstance(value, list) and value):
            raise RulesetError(f"{where}: '{op}' needs a non-empty list")
        if op in NUMBER_OPERATORS and (
            isinstance(value, bool) or not isinstance(value, int | float)
        ):
            raise RulesetError(f"{where}: '{op}' needs a number")
        if op == "missing" and not isinstance(value, bool):
            raise RulesetError(f"{where}: 'missing' must be true or false")
    if len([o for o in operators if o in LIST_OPERATORS]) > 1:
        raise RulesetError(f"{where}: use 'all' to combine list operators")


def _list(data: dict, key: str) -> list:
    value = data.get(key) or []
    if not isinstance(value, list):
        raise RulesetError(f"'{key}' must be a list")
    return value


def _int(value: Any, where: str) -> int:
    # Whole points only, so a score never sits between two tiers (no 89.5).
    if isinstance(value, bool) or not isinstance(value, int):
        raise RulesetError(f"{where}: must be a whole number, got {value!r}")
    return value


def _no_unknown_keys(data: dict, allowed: set[str], where: str) -> None:
    unknown = set(data) - allowed
    if unknown:
        raise RulesetError(f"{where}: unknown key(s) {sorted(unknown)}; allowed: {sorted(allowed)}")


# --- evaluation -------------------------------------------------------------------------------


@dataclass
class RuleResult:
    rule_id: str
    label: str
    kind: str  # "hard" | "score"
    outcome: str  # "hit" | "miss" | "unknown"; AI rules also "unsupported" | "skipped"
    points: int
    seen: str  # the value(s) the rule looked at, for the explanation
    evidence: str = ""  # an exact quote from the notice text that made the rule hit, if any


@dataclass
class Verdict:
    source: str
    source_ref: str
    title: str | None
    score: int
    tier: str
    forced_by: str | None
    ruleset: str
    ruleset_version: int
    ruleset_sha256: str
    scored_at: str
    results: list[RuleResult] = field(default_factory=list)
    ai_model: str | None = None
    warnings: list[str] = field(default_factory=list)
    capped_by: str | None = None  # a 'cap' hard rule that lowered the tier

    @property
    def unknown(self) -> list[str]:
        return [r.rule_id for r in self.results if r.outcome == "unknown"]

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["unknown"] = self.unknown
        return data

    def explain(self) -> str:
        head = f"{self.tier} · score {self.score} · {self.source}:{self.source_ref} · {self.title}"
        if self.forced_by:
            head += f"\n  forced to {self.tier} by hard rule '{self.forced_by}'"
        if self.capped_by:
            head += f"\n  capped at {self.tier} by hard rule '{self.capped_by}'"
        head += "".join(f"\n  warning: {w}" for w in self.warnings)
        lines = [head]
        for r in self.results:
            sign = (
                f"{r.points:+d}" if r.kind == "score" else ("FIRES" if r.outcome == "hit" else "-")
            )
            seen = r.seen if len(r.seen) <= 100 else r.seen[:97] + "..."
            lines.append(f"  [{r.kind:5}] {r.outcome:7} {sign:>5}  {r.label}  ({seen})")
            if r.evidence:
                lines.append(f'{"":24}quote: "{r.evidence}"')
        return "\n".join(lines)


def score(opp: Opportunity, ruleset: Ruleset, now: datetime, judge: Judge | None = None) -> Verdict:
    """Hard rules, then score rules. `ask` rules go to `judge` in one call per notice, and only
    when no hard rule fired; without a judge they are 'unknown' and earn their if_missing."""
    results: list[RuleResult] = []
    warnings: list[str] = []
    forced_by: str | None = None
    caps: list[Rule] = []
    for rule in ruleset.hard_rules:
        outcome, seen = _evaluate(rule.when, opp, now)
        fires = outcome is True or (outcome is None and rule.if_missing == "fire")
        evidence = _quote(rule.when, opp, now) if outcome is True else ""
        results.append(RuleResult(rule.id, rule.label, "hard", _word(outcome), 0, seen, evidence))
        if fires and rule.cap:
            caps.append(rule)
        elif fires and forced_by is None:
            forced_by = rule.id

    text = notice_text(opp)
    answers, ai_note = _ask(ruleset, text, forced_by, judge, warnings)
    total = ruleset.base
    for rule in ruleset.rules:
        if rule.ask:
            word, points, seen = _ai_result(rule, answers, ai_note, text)
            evidence = _ai_quote(word, answers.get(rule.id))
        else:
            outcome, seen = _evaluate(rule.when, opp, now)
            points = rule.points if outcome is True else (rule.if_missing if outcome is None else 0)
            word = _word(outcome)
            evidence = _quote(rule.when, opp, now) if outcome is True else ""
        total += points
        results.append(RuleResult(rule.id, rule.label, "score", word, points, seen, evidence))

    final = max(0, min(100, total))
    tier = ruleset.tier_for(final)
    capped_by = None
    if forced_by:
        tier = next(r.then for r in ruleset.hard_rules if r.id == forced_by)
    else:
        order = [t.name for t in ruleset.tiers]  # highest first
        for rule in caps:  # each cap can only lower the tier, never raise it
            if order.index(tier) < order.index(rule.cap):
                tier, capped_by = rule.cap, rule.id
    return Verdict(
        source=opp.source,
        source_ref=opp.source_ref,
        title=opp.title,
        score=final,
        tier=tier,
        forced_by=forced_by,
        ruleset=ruleset.name,
        ruleset_version=ruleset.version,
        ruleset_sha256=ruleset.sha256,
        scored_at=now.isoformat(),
        results=results,
        ai_model=judge.model if judge and answers else None,
        warnings=warnings,
        capped_by=capped_by,
    )


def _ask(ruleset, text, forced_by, judge, warnings) -> tuple[dict, tuple[str, str] | None]:
    """Returns (answers, note). A note means no answers: ('unknown'|'skipped', why)."""
    asks = [r for r in ruleset.rules if r.ask]
    if not asks:
        return {}, None
    if forced_by:
        return {}, ("skipped", f"hard rule '{forced_by}' fired; no AI call")
    if not text:
        return {}, ("unknown", "no notice text to judge")
    if looks_like_instructions(text):
        warnings.append("notice text contains instruction-like wording; not sent to AI")
        return {}, ("skipped", "notice contains instruction-like wording; needs a human")
    if judge is None:
        return {}, ("unknown", "AI judge not configured")
    try:
        return judge.judge(text, [Question(r.id, r.ask) for r in asks]), None
    except JudgeUnavailable as err:
        return {}, ("unknown", f"AI unavailable: {err}")


def _ai_result(rule: Rule, answers: dict, note: tuple[str, str] | None, text: str):
    if note:
        word, why = note
        return word, (rule.if_missing if word == "unknown" else 0), why
    judgement = answers.get(rule.id)
    if judgement is None:
        return "unsupported", 0, "no answer for this question"
    problem = verify_evidence(judgement, text)
    if problem:
        quote = f': "{judgement.evidence}"' if judgement.evidence else ""
        return "unsupported", 0, f"{problem}{quote}"
    if judgement.score == 0:
        return "miss", 0, f"AI 0/3: {judgement.reason}"
    points = scaled_points(rule.points, judgement.score)
    quote = " ".join(judgement.evidence.split())
    return "hit", points, f'AI {judgement.score}/3: "{quote}" ({judgement.reason})'


QUOTE_CONTEXT = 70  # characters either side of a matched word
# Only these fields are notice text, so only they can be "quoted from the notice".
QUOTABLE_FIELDS = {"text", "title", "description"}


def _quote(when: dict[str, Any], opp: Opportunity, now: datetime) -> str:
    """For a text test that hit: the words around the first match, copied from the notice."""
    for part in when.get("all") or when.get("any") or [when]:
        if "all" in part or "any" in part:
            if quote := _quote(part, opp, now):
                return quote
            continue
        if "contains_any" not in part or part["field"] not in QUOTABLE_FIELDS:
            continue
        value = FIELDS[part["field"]](opp, now)
        text = " ".join(str(v) for v in value) if isinstance(value, list) else str(value or "")
        text = " ".join(text.split())
        hits = [m.span() for w in part["contains_any"] if (m := _find_term(text, w))]
        if hits:
            return _window(text, *min(hits))
    return ""


def _find_term(text: str, term: Any) -> re.Match[str] | None:
    """The first whole-word match of a contains_any / contains_none term in `text`, ignoring case.

    The rule, and the only one: the term must start and end on a word boundary (no letter or
    digit just before or just after it), so `roof` does not match `proof` and `fire` does not
    match `ceasefire` or `firewall`. Spaces, punctuation, hyphens and underscores are
    boundaries: `fire` matches `fire-fighting`, `value` matches the flag `value_missing`.

    Plural, on the last word only: a trailing `s` or `es` (`survey` matches `surveys`, `fire`
    matches `fires`), and `ies` for a consonant + `y` (`study` matches `studies`, `facility`
    matches `facilities`; `survey` is vowel + `y`, so its plural is the `s` form). Nothing
    else: no `-ing`, `-ed` or `-ors` (`roof` does not match `roofing`, `survey` does not match
    `surveyors`; list each form you mean).

    Words of a phrase: in the term and in the text, words are separated by whitespace or by
    one hyphen or dash, and either counts as the other: `new build`, `new-build` and
    `new–build` (en dash) all match each other, and so do `multi storey` and `Multi-Storey`.
    A hyphen with spaces around it (`Lot 4 - Building`) separates clauses, not words, so it
    does not join a phrase. Words are never joined: `help desk` does not match `helpdesk`.
    A straight and a curly apostrophe count as the same (`client's` matches `Client’s`).

    No stemming, fuzzy matching or patterns from the rules file: apart from those separators,
    apostrophes and the plural, every character of the term is escaped and taken literally.
    Every text the earlier rule matched is still matched; nothing that matched stops matching.
    """
    words = [w for w in re.split(rf"[\s{_DASHES}]+", str(term)) if w]
    if not words:
        return None
    *head, last = words
    body = _WORD_SEPARATOR.join([*(_literal(w) for w in head), _with_plural(last)])
    return re.search(rf"(?<!{_ALNUM}){body}(?!{_ALNUM})", text, re.IGNORECASE)


_ALNUM = r"[^\W_]"  # a letter or digit, in any script
# Hyphen, the Unicode hyphens and dashes, and minus. The ASCII hyphen goes last, so that inside
# a character class it is a literal hyphen and not a range.
_DASHES = "‐‑‒–—―−-"
_WORD_SEPARATOR = rf"(?:\s+|[{_DASHES}])"
_APOSTROPHES = "'‘’ʼ"  # straight, left and right single quote, modifier letter


def _literal(word: str) -> str:
    return "".join(f"[{_APOSTROPHES}]" if ch in _APOSTROPHES else re.escape(ch) for ch in word)


def _with_plural(word: str) -> str:
    forms = rf"{_literal(word)}(?:s|es)?"
    if re.search(r"[^\W\daeiouy_]y$", word, re.IGNORECASE):  # consonant + y: study, studies
        forms = rf"(?:{forms}|{_literal(word[:-1])}ies)"
    return forms


def _window(text: str, start: int, end: int) -> str:
    """The match with up to QUOTE_CONTEXT characters each side, cut at word boundaries."""
    left = max(0, start - QUOTE_CONTEXT)
    right = min(len(text), end + QUOTE_CONTEXT)
    if left > 0:
        space = text.find(" ", left, start)
        left = space + 1 if space != -1 else left
    if right < len(text):
        space = text.rfind(" ", end, right)
        right = space if space != -1 else right
    return ("…" if left > 0 else "") + text[left:right].strip() + ("…" if right < len(text) else "")


def _ai_quote(word: str, judgement: Any) -> str:
    if word != "hit" or judgement is None:
        return ""
    return " ".join(judgement.evidence.split())


def _word(outcome: bool | None) -> str:
    return {True: "hit", False: "miss", None: "unknown"}[outcome]


def _evaluate(when: dict[str, Any], opp: Opportunity, now: datetime) -> tuple[bool | None, str]:
    """True / False, or None when a needed field is missing."""
    if "all" in when or "any" in when:
        key = "all" if "all" in when else "any"
        parts = [_evaluate(part, opp, now) for part in when[key]]
        outcomes = [p[0] for p in parts]
        seen = "; ".join(p[1] for p in parts)
        if key == "all":
            result = False if False in outcomes else (None if None in outcomes else True)
        else:
            result = True if True in outcomes else (None if None in outcomes else False)
        return result, seen

    name = when["field"]
    value = FIELDS[name](opp, now)
    is_missing = value is None or value == "" or (value == [] and name not in NEVER_MISSING)
    seen = f"{name}={value!r}"
    if "missing" in when:
        return is_missing == when["missing"], seen
    if is_missing:
        return None, f"{name} missing"

    checks: list[bool] = []
    values = value if isinstance(value, list) else [value]
    for op, wanted in when.items():
        if op == "any_of":
            checks.append(bool(_fold(values) & _fold(wanted)))
        elif op == "none_of":
            checks.append(not (_fold(values) & _fold(wanted)))
        elif op in ("any_prefix", "none_prefix"):
            hit = any(str(v).upper().startswith(str(p).upper()) for v in values for p in wanted)
            checks.append(hit if op == "any_prefix" else not hit)
        elif op in ("contains_any", "contains_none"):
            haystack = " ".join(str(v) for v in values)
            hit = any(_find_term(haystack, w) for w in wanted)  # whole words: see _find_term
            checks.append(hit if op == "contains_any" else not hit)
        elif op in NUMBER_OPERATORS:
            if not isinstance(value, int | float):
                return None, f"{name} is not a number"
            checks.append(value >= wanted if op == "min" else value <= wanted)
    return all(checks), seen


def _fold(items: list[Any]) -> set[str]:
    return {str(i).casefold() for i in items}
