# Case study: BidDue

## The problem

A small firm that sells to the UK public sector has to watch Find a Tender every day, read each
notice and decide whether to bid. Most notices are irrelevant, a few are worth a look, and the
reasons for each decision live in someone's head. Keyword alerts are noisy and do not explain
themselves. A language model on its own explains itself but cannot be trusted to apply the same
rules twice, and it can be steered by text inside a notice.

## What BidDue does

- **Fetches** new notices from the Find a Tender API, removes duplicates, tracks amendments, and
  keeps every raw release.
- **Scores** each notice on the buyer's own rules, written in YAML: hard rules first (exclude,
  force a tier, or cap it), then points. Each notice gets a tier (T1, T2 or T3) with the reasons
  and the words in the notice that matched.
- **Writes** a daily digest and same-day alerts for T1 notices, as text and HTML files, with
  deadlines in UK time.
- **Replays** the rules on past notices and compares the result with the buyer's earlier bid /
  no-bid picks, beside a skip-everything baseline.

## How it is built

- Python 3.12, one runtime dependency (PyYAML), with SQLite or Postgres behind one store
  interface. About 5,500 lines of source and 4,600 lines of tests.
- **Code decides every verdict.** The optional AI step (Gemini free tier) only answers the
  rules' soft `ask:` questions, 0 to 3 points each, and must quote the notice. Code checks the
  quote is really in the notice; if not, the rule earns nothing. Notices that match a short list
  of instruction-like phrases are never sent. Answers are cached and calls are capped per day.
- **Polite and recoverable intake.** At most 10 requests per 2 minutes, `Retry-After` honoured,
  one deadline per request. A run that cannot finish is marked partial and does not move the
  watermark, so the next run re-reads the window.
- **Nothing goes out by accident.** Digests and alerts are files. The Monday.com push is a dry
  run unless the owner sets an extra switch. A test fails if any workflow turns on live
  sending or AI, if any script turns on live sending, or if any code could send email
  (`scripts/demo.sh` does call the AI, with the key you set).
- **Checked against the real API.** The Find a Tender adapter was first written from the OCDS
  standard, then checked with a few live calls; the wrong guesses (time zones, where SME
  suitability and values sit, date-only deadlines, partial corrigenda) were fixed and the
  responses recorded as test fixtures.

## Numbers from the sample run

All from `scripts/quickstart.sh`, offline, on 86 real Find a Tender releases recorded for
13 to 14 Oct 2026 and an invented firm's rules:

| Step | Result |
|---|---|
| Intake | 86 fetched, 75 new notices, 7 repeats, 4 award notices kept raw only, 0 rejected |
| Tiers | 1 at T1, 4 at T2, 70 at T3; a car park refurbishment scoring 90 is held at T2 by a cap |
| Past-pick lookup | 22 of 24 picks resolved; 2 award notices set aside with the reason |
| Replay, held-out items | 9 of 11 agree with the picks (95% range 52% to 95%); skip everything scores 64%; kappa 0.56 |

The 24 picks are invented, so the replay shows the method, not accuracy. Rules alone always give
the same verdict, so the 22 of 22 "same verdict across 3 runs" in that report only becomes a
real test when the AI is on.

Tests: 500 pass and 7 Postgres tests skip locally; CI runs those 7 against a throwaway Postgres
16, then runs the quickstart.

## Honest scope

- A working prototype, not in production use, with no customer results.
- AI scoring has been run live once, on a 12-call demo, not at scale.
- Contracts Finder has an adapter, but its host was not reachable during development, so it is
  tested only on invented pages and every item it produces is flagged for a human check.
- The US alert-email parser was written for an earlier brief and runs on invented emails only;
  mailbox access is not built.
- The daily GitHub Actions workflow is manual only.
