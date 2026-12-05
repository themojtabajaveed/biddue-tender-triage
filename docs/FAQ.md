# FAQ: questions a skeptical reviewer would ask

Every answer points at code or tests in this repository. Numbers come from
`scripts/quickstart.sh` on the sample data and from the test suite.

## 1. Why rule-based tiers, with AI only for soft points?

A bid / no-bid call has to be explainable and repeatable. In `rubric.py` code decides every
verdict: hard rules first (one can set the tier, others can cap it), then whole points, clamped
to 0 to 100, then the tier thresholds from the buyer's YAML. Each rule reports hit, miss or
unknown with the value it saw, and each verdict records the SHA-256 of the ruleset that produced
it.

The AI only answers the rules' `ask:` questions. It gives a score of 0 to 3, and code turns that
into a share of the rule's points (`points × score / 3`, rounded toward zero). It cannot change a
hard rule, a tier, a threshold or how many points a rule is worth, and hard rules cannot `ask`.
When a hard rule sets the tier, no AI call is made. With the AI off, `ask:` rules are `unknown`
and earn their `if_missing` points, so the tool works on rules alone.

## 2. How are the AI's quotes checked?

In `ai.py`, `verify_evidence` lets an answer above 0 count only if:

- it comes with a quote;
- the quote does not look like an instruction (the `INSTRUCTION_LIKE` pattern);
- the quote is at least 2 words and 12 characters;
- after whitespace is collapsed and case ignored, the quote appears in the notice text that was
  sent (title and description, first 8,000 characters).

Otherwise the rule is marked `unsupported` and earns nothing.

A notice whose own text matches `INSTRUCTION_LIKE` is never sent to the model. The reply must be
strict JSON with known question ids and integer scores 0 to 3; anything else becomes a recorded
problem, not an exception. Answers are cached by model, prompt version, notice text and
questions, and there is a daily call cap (default 200). The key is read only from
`GEMINI_API_KEY` and sent as a header, never in the URL. `tests/test_ai.py` covers each of these
cases with a fake model.

## 3. Why does a replay on invented picks prove the method, not accuracy?

The 24 picks in `tests/fixtures/replay/sample_uk_picks.csv` were made up for an invented firm.
They were written by the same side that wrote the rules, so agreement mostly shows that the
two are consistent with each other. It says nothing about how the rules would do on a real
firm's real decisions.

What the replay does show is the method (`replay.py`):

- The tier-to-decision mapping is fixed before the run.
- Picks are split into tuning and held-out items, and the headline uses held-out items only.
- Agreement comes with a 95% Wilson range, Cohen's kappa, a skip-everything baseline and every
  disagreement with its reasons.

On the sample, held-out agreement is 9 of 11 (82%), with a range of 52% to 95%, against 64% for
skipping everything. With 11 items, one item moves agreement by 9 points.

## 4. The first brief was US federal contracting. Why UK tenders?

The US path (`sources/email_alerts.py`) reads opportunity alert emails from a mailbox. No real
alert emails were available: the nine samples in `tests/fixtures/email_alerts` are invented
guesses at the formats, and mailbox access was never built.

UK Find a Tender has an open API that needs no key, and its notices are published under the
Open Government Licence. That made it possible to record real responses and test against them.

The design did not change. Every source maps to one source-neutral `Opportunity`, and the US
adapter and the example GovCon rules are still here and still tested.

## 5. Public notices name real people. How was that handled?

The recorded notices are real, so they contained buyers' contact details. In the fixtures:

- every `contactPoint` name, email, telephone and fax reads `[redacted]`;
- email addresses in free text read `[redacted email]`;
- people named in free text read `[redacted name]`.

Organisation names, office addresses and supplier helpdesk numbers are kept.
`tests/test_dry_run_only.py` fails if a recorded notice contains any email address, a titled
name (Mr, Mrs, Ms, Miss, Dr), a name just before a redacted email, or an unredacted contact
field. Some names in free text were found by hand-checking, not by that test, so the test is a
guard, not a proof.

The development history contained unredacted copies, so this repository was published as a
single fresh commit instead.

## 6. How was it tested?

There are 507 tests, and 7 of them need Postgres. Statement coverage is 97% with all 507 run on
SQLite and Postgres 16. An autouse fixture in `tests/conftest.py` makes any outside network
connection fail, removes `GEMINI_API_KEY` and keeps every push in dry-run mode.

The test data is of three kinds:

- **Real:** Find a Tender responses from a few live calls on 20 Oct 2026, and a recorded day of
  86 releases.
- **Invented, and labelled as such:** Contracts Finder pages and US alert emails.
- **Built in the test:** fake HTTP transports and a fake AI model.

CI (`.github/workflows/tests.yml`) runs ruff lint and format checks, the suite on SQLite and on a
throwaway Postgres 16, and the README quickstart. Further tests pin the safety limits:

- only the AI judge and the guarded Monday client can send a request;
- no code can send email or run commands;
- no workflow switches on live pushing or AI, and no script switches on live pushing
  (`scripts/demo.sh` does call the AI, with the key you set);
- the daily schedule stays commented out.

## 7. What did the AI do, and what did the author do?

There are two different AIs here:

- **The AI that wrote the code.** Most of the code, tests and documentation were written with
  Claude Code, an AI coding assistant, working from the author's instructions. The author set the
  scope and the limits: dry run only, no schedule without approval, free tier only, code decides
  verdicts, redact personal data. Every change was tested, and I merged each one.
- **The AI inside the product.** BidDue itself calls Gemini only for optional soft points, as
  described in question 2.

## 8. What is not done?

- No production use and no customer results. The replay has never been run on a real firm's
  decisions.
- AI scoring has run live only in a 12-call demo (`docs/demo/2026-10-20`), not at scale.
- Contracts Finder has never been checked against the live service. Every item it produces is
  flagged for a human check.
- Some Find a Tender details are unverified: the server's time zone for the update window,
  `tender.minValue`, and the older `YYYY/S` reference mapping.
- Nothing is delivered: the digest and alerts are files, the Monday.com push is a dry run, and
  the daily workflow is manual only.
- The US path runs only on invented emails, with no mailbox access.
