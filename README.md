# BidDue

[![tests](https://github.com/themojtabajaveed/biddue-tender-triage/actions/workflows/tests.yml/badge.svg?branch=main)](https://github.com/themojtabajaveed/biddue-tender-triage/actions/workflows/tests.yml)

Tender alerts and bid / no-bid triage for UK public tenders on Find a Tender (and, not yet
checked against the live service, Contracts Finder), scored on a buyer's own rules. It fetches notices, removes duplicates, gives each one a tier with the reasons and
quoted evidence, writes a daily digest and same-day alerts, and replays the rules on past
notices to compare them with the buyer's earlier decisions.

**Status: working prototype.** It runs end to end on UK public tenders, and the quickstart
runs offline on recorded sample notices. It is not in production use and has no customer
results. Nothing is emailed or posted: digests and alerts are files, and the Monday.com push is
a dry run unless the owner switches it on. The replay numbers come from invented bid / no-bid
picks, so they show the method, not accuracy. AI scoring is optional and has only been run live
on a 12-call demo, not at scale; with `--ai`, notice text is sent to Google's Gemini API.
Contracts Finder support is not yet checked against the live service.

A static page built from this code's own output is at
[themojtabajaveed.github.io/biddue-tender-triage](https://themojtabajaveed.github.io/biddue-tender-triage/):
the quickstart digest it wrote, published unmodified, with the terminal output of that run.

Built with AI coding assistance (Claude Code). Every change was tested, and I merged each one.

The code is MIT licensed ([LICENSE](LICENSE)). A short write-up is in
[docs/case-study.md](docs/case-study.md), and the questions a skeptical reviewer would ask are
answered in [docs/FAQ.md](docs/FAQ.md).

## Quickstart (about 5 minutes, sample data)

You need Python 3.12 or newer. No API key, no account, and no network after the install.

```bash
cd biddue-tender-triage
python3 -m venv .venv
.venv/bin/pip install -e ".[dev]"
scripts/quickstart.sh
```

The script runs offline on sample data and prints each step. It uses:

- **86 real Find a Tender releases** recorded for 13 to 14 Oct 2026
  (`tests/fixtures/uk_fts/sample_uk_20261013`, Open Government Licence v3.0);
- **example rules for an invented firm** that does building services, fire safety and survey
  work (`config/rules/example_uk_building_services.yaml`);
- **24 invented bid / no-bid picks** on those notices (`tests/fixtures/replay/sample_uk_picks.csv`).
  No real firm made these decisions.

What you should see, in this order:

1. Intake: `fetched 86, new 75, ... raw-only 4, rejected 0`.
2. Tiers: 1 at T1 (90 and over), 4 at T2 (70 to 89), 70 at T3 (below 70). A car park
   refurbishment scores 90 but is held at T2 by the `construction_works` cap; the digest says so.
3. A digest (`.txt` and `.html`) and one T1 alert file. Nothing is emailed or posted.
4. The lookup turns notice numbers, links and OCIDs into labels: 22 of 24 resolve; the two
   award notices are set aside with the reason.
5. A replay on past notices: agreement with the invented picks on held-out items, the
   skip-everything baseline beside it, and the same verdict across 3 runs. Rules alone always
   give the same verdict; the 3-run check matters when the AI is on.

Everything lands in `out/quickstart/`. Open `digest-2026-10-14-1000.html` in a browser.

| Quickstart output | The HTML digest |
|---|---|
| [![Terminal output of scripts/quickstart.sh](docs/images/quickstart-terminal.png)](docs/images/quickstart-terminal.png) | [![Top of the HTML digest](docs/images/digest.png)](docs/images/digest.png) |

Both images are from a real run of `scripts/quickstart.sh` on the sample data.

To run the steps one at a time:

```bash
DB=out/quickstart/sample.db; RULES=config/rules/example_uk_building_services.yaml
.venv/bin/python -m biddue ingest --replay-dir tests/fixtures/uk_fts/sample_uk_20261013 \
    --db $DB --since 2026-10-13T08:00:00 --until 2026-10-14T08:00:00
.venv/bin/python -m biddue score  --db $DB --rules $RULES --now 2026-10-14T10:00:00 --explain
.venv/bin/python -m biddue digest --db $DB --rules $RULES --now 2026-10-14T10:00:00 --out out/quickstart
.venv/bin/python -m biddue alerts --db $DB --rules $RULES --now 2026-10-14T10:00:00 --out out/quickstart
.venv/bin/python -m biddue lookup --db $DB 096730-2026          # one past pick, by notice number
.venv/bin/python -m biddue lookup --db $DB --labels tests/fixtures/replay/sample_uk_picks.csv \
    --out out/quickstart/labels.csv
.venv/bin/python -m biddue replay --db $DB --rules $RULES --now 2026-10-14T10:00:00 \
    --labels out/quickstart/labels.csv --bid-tiers T1,T2 --sample
```

Run the tests with `.venv/bin/python -m pytest -q` and the linter with `.venv/bin/ruff check .`.
The suite has 507 tests and makes no network calls; 7 of them need Postgres and skip without
`BIDDUE_TEST_PG_DSN`. Statement coverage is 97% (3,203 statements, all 507 tests on SQLite and
Postgres 16, coverage 7.18), measured with
`.venv/bin/pip install pytest-cov && .venv/bin/python -m pytest -q --cov=biddue`.

## Live use (optional)

**Find a Tender** needs no key. Fetch the last day into your own store:

```bash
.venv/bin/python -m biddue ingest --source uk_fts --since 24h --db biddue.db
```

The service allows about 12 requests per 2 minutes; BidDue stays at 10 and waits when told to.
A run that cannot finish is marked `partial` and the next run re-reads the window.

**AI soft points** are optional and use Gemini's free tier. The AI only answers the rules'
`ask:` questions, must quote the notice, and cannot change a hard rule or a tier boundary. To
turn it on, put a free-tier key in your environment (never in a file in this repository) and
add `--ai`:

```bash
export GEMINI_API_KEY=...        # from Google AI Studio; keep billing off so it stays free
.venv/bin/python -m biddue digest --db biddue.db \
    --rules config/rules/example_uk_building_services.yaml --ai --out out
```

Without `--ai` BidDue runs on rules only, and the AI rules show as `unknown`. There is a daily
cap (`--ai-daily-cap`, default 200 calls) and no paid fallback.

## Architecture

```mermaid
flowchart LR
    FTS["Find a Tender API"] --> SRC
    CF["Contracts Finder API<br/>(not verified live)"] --> SRC
    EML["US alert emails<br/>(invented samples)"] --> SRC
    SRC["Source adapters<br/>sources/"] --> ING["Intake<br/>ingest.py"]
    ING --> DB[("Store<br/>SQLite or Postgres")]
    YAML[/"Buyer's rules (YAML)"/] --> RUB
    DB --> RUB["Rules engine<br/>rubric.py"]
    AI["Optional AI soft points<br/>ai.py"] -. "score 0-3 + exact quote" .-> RUB
    RUB --> DIG["Digest and T1 alerts<br/>digest.py (files only)"]
    RUB --> MON["Monday.com plan<br/>monday.py (dry run)"]
    PICKS[/"Past bid / no-bid picks (CSV)"/] --> LOOK["Lookup<br/>refs.py, lookup.py"]
    DB --> LOOK
    LOOK --> REP["Replay on past notices<br/>replay.py"]
    RUB --> REP
```

Every source turns its records into one source-neutral `Opportunity` (`models.py`). Intake
removes duplicates and versions amendments; the store keeps every raw release. The rules engine
decides each tier in code. The AI, when switched on, only answers the rules' `ask:` questions,
and code checks each answer's quote against the notice before it can earn points. Nothing leaves
the machine except the opt-in AI call and the guarded Monday push.

## How it works

- **Intake** (`sources/uk_fts.py`): Find a Tender OCDS release packages, paged and rate-limited.
  Every raw release is kept, including award notices. A new release of a known notice updates
  it and records what changed; an older one arriving late never overwrites a newer one.
  Corrigenda that state only what changed keep the earlier values. A malformed page, or a next
  link to another host, stops the run as `partial`; a run that crashes or is interrupted is
  recorded as `failed`. Neither moves the watermark. A field of the wrong type reads as missing
  and is flagged (an amount that is not a usable number is flagged `value_unreadable`).
  `--until` may not be in the future.
- **Contracts Finder** (`sources/uk_cf.py`, `--source uk_cf`): the same shape and the same
  table, with its own watermark. Not yet checked against the live API (see the table below);
  every item it produces is flagged for a human check until it is.
- **Times**: a time written without a time zone is UK local time, wherever it appears: a
  notice's deadline, a past pick's `decided_at`, and `--now`, `--since` and `--until` on the
  command line (write `+00:00` for UTC). Deadlines and decision times are flagged
  (`*_tz_assumed_uk`); a date alone is the start of that UK day. At the clocks change, a time
  that happens twice or never happens takes the earlier possible moment, is flagged, and the
  digest says so.
- **Past-pick lookup** (`refs.py`, `lookup.py`): accepts a notice number (`096730-2026`,
  `96730/2026`), the older `2026/S 000-096730` style, an OCID, a Find a Tender or Public Contracts
  Scotland link, or the buyer's own reference, and keys the pick by OCID. Award, corrigendum
  and cancellation numbers resolve to their procurement. A direct award (no tender to bid on),
  an award whose tender is not stored or an ambiguous reference is reported with the reason,
  never guessed. Contracts Finder GUIDs, links and OCIDs resolve too. `biddue reindex` rebuilds the
  index from stored notices.
- **Rules** (`rubric.py`, [schema](config/rules/README.md)): hard rules first (one may set the
  tier, others may cap it at a highest tier), then whole points, clamped to 0 to 100. Each ruleset sets its
  own tier thresholds; in both examples T1 is 90 and over, T2 70 to 89, T3 below 70. Code decides every verdict. Each rule reports hit, miss or
  unknown with the value it saw, and a text rule that hits quotes the words it matched. A
  capped verdict names the rule that capped it, in the digest too.
- **AI soft points** (`ai.py`): one call per notice for all questions, answers 0 to 3 with an
  exact quote. Code checks the quote is in the notice; if not, the rule earns nothing and is
  marked `unsupported`. Notices that match a short list of instruction-like phrases are never
  sent. Answers are cached.
- **Digest and alerts** (`digest.py`): plain text and HTML. T1 first, each item with the notice
  link, deadline in UK time, buyer, value, the rules that gave points and the quoted evidence.
  One alert file per T1 per version. Files only: nothing is emailed or posted.
- **Replay on past notices** (`replay.py`): the tier-to-decision mapping (`--bid-tiers`) is
  fixed before the run. The report gives agreement with the buyer's past picks and its 95%
  range, a skip-everything baseline and the majority baseline, Cohen's kappa, every
  disagreement with its reasons, held-out items first, and whether each notice got the same
  verdict across 3 runs. It measures how alike the rules and the past picks are, nothing more.

## Checked against the live API

Recorded responses live in `tests/fixtures/uk_fts/` (20 and 21 Oct 2026) and have their own
tests.

- **Confirmed:** endpoint `/api/1.0/ocdsReleasePackages`; `updatedFrom`, `updatedTo`, `limit`
  (100 accepted); `links.next` cursor paging; notice URL `/Notice/{release id}`; the release id
  is the notice number and `tender.id` is often the buyer's own reference; OGL v3 licence in
  each package; 429 body "Rate limit of 12 exceeded" with `Retry-After: 120`.
- **Corrected from the first guesses:** times are sent as UK local (inferred); SME and VCSE
  suitability is on `tender.lots[]`; value may be on lots, and 0 means "not stated"; `amount`
  is net and `amountGross` includes VAT; deadlines can be date-only or missing in favour of
  `expressionOfInterestDeadline`; releases carry several tags; corrigenda may carry only what
  changed.
- **Do not use** the `stages` filter: it left out a tender-tagged release in the same window.
- **Still unverified:** the time zone the server applies to `updatedFrom`/`updatedTo`;
  `tender.minValue`; the older `YYYY/S` reference mapping.

### Contracts Finder: nothing verified yet

The host was not reachable from the development environment (its network policy refused the
connection), so no live response has been recorded. The adapter's tests run on invented pages
(`tests/fixtures/uk_cf/synthetic_run`, labelled as such). Every item it produces carries
`check_source_fields_unverified`.

| What | Assumed | Verified live |
|---|---|---|
| Endpoint | `/Published/Notices/OCDS/Search` | no |
| Window parameters | `publishedFrom`, `publishedTo` (UTC, `Z`), `limit` | no |
| Paging | `links.next` | no |
| Rate limit | unknown; BidDue sends at most 10 requests per 2 minutes and honours `Retry-After` | no |
| OCID | `ocds-b5fd17-{notice GUID}` | no |
| Notice link | `/Notice/{GUID}`, GUID taken from the OCID, else the release id, else `tender.id` | no |
| Title, description, buyer, CPV, regions, deadline | the OCDS places Find a Tender uses | no |
| Value | `tender.value`, net or gross unknown, so no VAT basis is shown | no |
| SME / VCSE | on lots, or on `tender.suitability` | no |

Recording two or three real responses (one search page, one amended notice, one award) would
settle most of this; the Find a Tender adapter needed four calls.

## Other parts

- **US alert emails** (`sources/email_alerts.py`): opportunity alert digests parsed into the same
  table, one record per solicitation number across reporters, amendments versioned,
  disagreements between reporters flagged. Formats are guesses until real samples arrive;
  mailbox access is not built. Example rules: `config/rules/example_govcon_it.yaml`, and
  `scripts/demo.sh` runs that example with live AI.
- **Monday.com push** (`monday.py`): top tiers become board items. Dry run only: it writes the
  exact requests to a plan file. `--live` is refused unless the owner also sets
  `BIDDUE_ALLOW_LIVE_PUSH=yes` and the buyer's own `MONDAY_API_TOKEN`; no workflow or script
  here sets either.
- **Postgres** (`store.py`): `--db` (or `BIDDUE_DB`) takes a SQLite path or a `postgresql://`
  URL; one set of SQL runs on both. Set the URL in the environment, not on the command line.
  `BIDDUE_TEST_PG_DSN` runs the test suite on a throwaway Postgres database too (it drops and
  recreates the tables). Without it the 7 Postgres tests skip. The `tests` workflow sets it;
  the optional `postgres` workflow runs just those 7 and fails if any of them skips.
- **Schedule** (`.github/workflows/biddue-daily.yml`): manual only. The schedule is written but
  commented out until the owner says yes, and a test fails if it is switched on by accident.

## What I would do next

1. **Measure on real decisions.** Run the replay on a real firm's past bid / no-bid picks. Until
   then the replay shows the method, not how well the rules work.
2. **Run the AI at scale.** Score a full day or more of notices with `--ai` and report how often
   answers are unsupported or unknown, and whether they stay the same across 3 runs.
3. **Verify Contracts Finder.** Record two or three live responses and settle the table above.
4. **Close the open Find a Tender questions.** The server's time zone for `updatedFrom` and
   `updatedTo`, `tender.minValue`, and the older `YYYY/S` reference mapping.
5. **Deliver, with the owner's yes.** Send the digest by email (today it is a file), choose UK
   times and switch on the daily schedule, and keep state in Postgres.
6. **Decide on the US path.** Get real, redacted alert emails and build mailbox access, or remove
   it; check the Monday.com API version against a real board.
7. **Tidy the tests.** About 100 tests leave SQLite connections open (Python reports a
   `ResourceWarning` under coverage or with `-W default`).

## Licence

Code: MIT, see [LICENSE](LICENSE).

Recorded notices in `tests/fixtures/uk_fts/` come from the
[Find a Tender service](https://www.find-tender.service.gov.uk/) (Cabinet Office) and contain
public sector information licensed under the
[Open Government Licence v3.0](https://www.nationalarchives.gov.uk/doc/open-government-licence/version/3/).
Personal contact details in them are redacted. The Contracts Finder pages, the US alert emails
and every bid / no-bid pick are invented.

Security issues: see [SECURITY.md](SECURITY.md).
