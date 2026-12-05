#!/usr/bin/env bash
# BidDue demo on SYNTHETIC / SAMPLE data only. Every number printed is computed by the code.
# Live AI calls: the score step (cached afterwards) and the replay's repeat check (uncached,
# by design). Budget: --ai-daily-cap below; the client also stays under 10 requests a minute.
set -euo pipefail
cd "$(dirname "$0")/.."
PY="${PYTHON:-.venv/bin/python}"
OUT="${DEMO_OUT:-out/demo}"
DB="$OUT/demo.db"            # kept between runs so cached AI answers are reused
RULES=config/rules/example_govcon_it.yaml
NOW=2026-10-20T12:00:00+00:00  # fixed scoring time (UTC), so runs are comparable
CAP="${DEMO_AI_CAP:-40}"
mkdir -p "$OUT"

echo "== 1. Intake: recorded UK pages, synthetic UK pages, synthetic US alert emails"
"$PY" -m biddue ingest --source uk_fts --replay-dir tests/fixtures/uk_fts/live_20261020 \
  --db "$DB" --since 2026-10-19T00:00:00 --until 2026-10-20T08:00:00
"$PY" -m biddue ingest --source uk_fts --replay-dir tests/fixtures/uk_fts/sample_run \
  --db "$DB" --since 2026-10-19T00:00:00 --until 2026-10-20T08:00:00
"$PY" -m biddue ingest --source us_email_alerts --eml-dir tests/fixtures/email_alerts \
  --db "$DB" --since 2026-10-18T00:00:00 --until 2026-10-21T00:00:00

echo; echo "== 2. Scoring: the buyer's rules + live AI soft criteria"
"$PY" -m biddue score --db "$DB" --rules "$RULES" --now "$NOW" --ai --require-ai --ai-daily-cap "$CAP" \
  --explain > "$OUT/scores-explained.txt"      # every rule's contribution, per notice
"$PY" -m biddue score --db "$DB" --rules "$RULES" --now "$NOW" --ai --require-ai \
  --ai-daily-cap "$CAP"                         # same verdicts, cached AI answers, compact

echo; echo "== 3. Replay against (synthetic) past picks, each notice scored 3 times"
"$PY" -m biddue replay --db "$DB" --rules "$RULES" --now "$NOW" --ai --require-ai --ai-daily-cap "$CAP" \
  --labels tests/fixtures/replay/synthetic_labels.csv --bid-tiers T1,T2 --repeat 3 --sample \
  --report "$OUT/replay.md" --summary "$OUT/summary.txt" \
  --data-note "2 recorded UK pages + synthetic UK pages + 9 synthetic US alert emails" \
  > "$OUT/replay-stdout.txt"
cat "$OUT/summary.txt"
