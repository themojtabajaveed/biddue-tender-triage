# Ruleset schema (v1)

A ruleset is one YAML file. Code applies it; no model decides a verdict.

```yaml
name: <text>                 # required
version: <whole number>      # optional, default 1; bump when you change the rules
base: <whole number>         # optional, default 0; starting score before rules
tiers:                       # required, at least two, highest first, last min must be 0
  - {name: T1, min: 90}
  - {name: T2, min: 70}
  - {name: T3, min: 0}
hard_rules:                  # optional; checked first, in order
  - id: <unique id>
    label: <text shown in explanations>
    when: <condition>
    then: <a tier name>      # forces this tier; the first such rule that fires decides
    # or, instead of then:
    cap: <a tier name>       # the highest tier allowed; it can lower a tier, never raise it
    if_missing: ignore       # optional: ignore (default) or fire, when the field is missing
rules:                       # required, at least one
  - id: <unique id>
    label: <text>
    when: <condition>
    points: <whole number>   # may be negative
    if_missing: 0            # optional: points when the field is missing (default 0)
```

AI questions (S4): a score rule may use `ask: <question>` instead of `when`. An AI judge answers
0-3 with an exact quote from the notice; the rule earns `points x answer/3` (whole points,
truncated toward zero). A quote not found in the notice, one shorter than two words or 12
characters, or one that reads like an instruction, earns nothing (`unsupported`). The AI is
never asked when a hard rule has fired, or when the notice's own text contains
instruction-like wording (`skipped`, with a warning). Without a judge,
or past the daily budget, the rule is `unknown` and earns `if_missing`. Hard rules cannot `ask`.
Quote questions that contain `?` or `:` when written inline: `ask: 'Is it IT?'`.

**Evidence**: a `contains_any` test that hits on notice text records the words around the
match, copied from the notice; an AI answer that counts records its quote. Digests and
`score --explain` show these quotes, so every point can be checked against the notice itself.

Examples: [example_uk_building_services.yaml](example_uk_building_services.yaml) (UK Find a
Tender) and [example_govcon_it.yaml](example_govcon_it.yaml) (US alert emails). Both describe
invented buyers.

**Caps**: a `cap` rule is for "never this high, whatever the score". The UK example's
`construction_works` rule holds construction jobs (main CPV 45, building work named in the
title) at T2 at most, so a car park refurbishment that happens to carry an engineering code and
the word "fire" cannot reach T1. The verdict, the digest and `score` name the rule that capped
it. When several caps fire, the strictest wins; a `then` rule that fires overrides any cap.

**Score** = `base` + points of every rule that hits, clamped to 0..100. Whole numbers only, so a
score never falls between tiers. Tier = the first tier whose `min` the score reaches. A hard rule
that fires overrides the tier but the score is still computed and shown.

**Condition**: one field and one test, or `all:` / `any:` with a list of conditions.

| test | meaning |
|---|---|
| `any_of: [..]` | the value (or any item of a list) equals one of these, ignoring case |
| `none_of: [..]` | none of the values equals any of these |
| `any_prefix: [..]` | a value starts with one of these (codes: `"5415"` matches `541512`) |
| `none_prefix: [..]` | no value starts with any of these |
| `contains_any: [..]` | the text contains one of these as a whole word or phrase, ignoring case |
| `contains_none: [..]` | the text contains none of these as a whole word or phrase, ignoring case |
| `min: n` / `max: n` | number at least / at most n (both inclusive; may be used together) |
| `missing: true/false` | the field is (not) missing; the only test that never reports unknown |

**Text matching** (`contains_any`, `contains_none`): whole words, not raw substrings. A term
matches only where no letter or digit sits just before or just after it, so `roof` does not
match `proof` or `waterproofing`, and `fire` does not match `ceasefire` or `firewall`. Spaces,
punctuation, hyphens and underscores are boundaries: `fire` matches `fire-fighting`. One plural
rule, and no other: a trailing `s` or `es` also matches (`survey` matches `surveys`, `fire`
matches `fires`). No `-ing`, `-ed`, `-ors` or `y`/`ies`: `roof` does not match `roofing`,
`survey` does not match `surveyors`, `study` does not match `studies`, so list each form you
mean. A phrase (`new build`) matches its words in order with any whitespace between them; the
plural applies to its last word. Terms are taken literally: no stemming, no fuzzy matching, no
patterns. The quote shown as evidence is the same match the test made.

**Fields**: `source`, `country`, `origin`, `notice_type`, `status`, `title`, `description`,
`text` (title + description), `buyer_name`, `currency`, `regions`, `eligibility`,
`quality_flags`, `naics`, `cpv`, `main_cpv` (the notice's main CPV code: `tender.classification`,
else the first item's), `psc`, `gsa_sin`, `value_min`, `value_max`,
`days_to_deadline` (from the scoring time; negative when passed), `revision`.

**Missing fields** (absent, empty text or empty list) make a test report `unknown`, never a quiet
miss. The exception is `quality_flags`: an empty list there means no data problems were found. A score rule then gives its `if_missing` points; a hard rule fires only with
`if_missing: fire`. Every verdict lists which rules were unknown.

Unknown keys, fields or tests are rejected when the file loads, so a typo cannot silently
disable a rule.
