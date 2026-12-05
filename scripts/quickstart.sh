#!/usr/bin/env bash
# BidDue quickstart on SAMPLE DATA: 86 real Find a Tender releases recorded for 13-14 Oct 2026
# (Open Government Licence v3.0), example rules for an invented firm, and invented bid / no-bid
# picks. Offline, rules only (no AI, no key needed), and nothing is emailed or posted anywhere.
set -euo pipefail
cd "$(dirname "$0")/.."
PY="${PYTHON:-.venv/bin/python}"
OUT="${QUICKSTART_OUT:-out/quickstart}"
DB="$OUT/sample.db"
RULES=config/rules/example_uk_building_services.yaml
SAMPLE=tests/fixtures/uk_fts/sample_uk_20261013
NOW=2026-10-14T10:00:00   # UK time (09:00 UTC): the morning after the sample window
mkdir -p "$OUT"
rm -f "$DB"               # start clean each time; output files are overwritten

echo "== 1. Intake: recorded Find a Tender pages, read from disk (no network)"
"$PY" -m biddue ingest --source uk_fts --replay-dir "$SAMPLE" --db "$DB" \
  --since 2026-10-13T08:00:00 --until 2026-10-14T08:00:00

echo; echo "== 2. Tiers from the example rules (T1 90+, T2 70-89, T3 below 70)"
"$PY" -m biddue score --db "$DB" --rules "$RULES" --now "$NOW" > "$OUT/scores.txt"
"$PY" -m biddue score --db "$DB" --rules "$RULES" --now "$NOW" --explain \
  > "$OUT/scores-explained.txt"
grep -E "^(ruleset|T1|T2) " "$OUT/scores.txt"
echo "   ... and $(grep -c '^T3 ' "$OUT/scores.txt") at T3. Every rule, per notice: $OUT/scores-explained.txt"

echo; echo "== 3. Digest and same-day T1 alerts (files only)"
"$PY" -m biddue digest --db "$DB" --rules "$RULES" --now "$NOW" --out "$OUT"
"$PY" -m biddue alerts --db "$DB" --rules "$RULES" --now "$NOW" --out "$OUT"

echo; echo "== 4. Key past picks by notice number, link or OCID"
set +e
"$PY" -m biddue lookup --db "$DB" --labels tests/fixtures/replay/sample_uk_picks.csv \
  --out "$OUT/labels.csv" > "$OUT/lookup.txt"
code=$?
set -e
[ "$code" -le 1 ] || exit "$code"   # 1 = some picks set aside, which this sample includes
tail -n 1 "$OUT/lookup.txt"
grep "^# UNRESOLVED" "$OUT/labels.csv" || true

echo; echo "== 5. Replay on past notices (each notice scored 3 times)"
"$PY" -m biddue replay --db "$DB" --rules "$RULES" --now "$NOW" \
  --labels "$OUT/labels.csv" --bid-tiers T1,T2 --sample \
  --report "$OUT/replay.md" --summary "$OUT/replay-summary.txt" \
  --data-note "86 recorded Find a Tender releases, 13-14 Oct 2026" > /dev/null
cat "$OUT/replay-summary.txt"

echo; echo "Files written to $OUT:"
ls -1 "$OUT"
