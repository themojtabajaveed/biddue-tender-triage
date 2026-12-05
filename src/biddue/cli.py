"""Command line: `python -m biddue ingest --source uk_fts --since 24h`."""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from biddue.ai import (
    CachedBudgetedJudge,
    GeminiJudge,
    JudgeAuthError,
    JudgeRequired,
    JudgeUnavailable,
)
from biddue.digest import (
    DRY_RUN,
    UK,
    build_digest,
    pending_alerts,
    terminal_safe,
    write_alerts,
    write_digest,
)
from biddue.http import HttpClient, RateLimiter, Response
from biddue.ingest import check_window, default_window, run_ingest
from biddue.lookup import find, reindex, resolve, resolve_labels
from biddue.models import unverified_note
from biddue.monday import (
    MondayClient,
    MondayError,
    load_board_config,
    plan_push,
    push_live,
    write_plan,
)
from biddue.replay import LabelError, load_labels, render_report, render_summary, run_replay
from biddue.rubric import RulesetError, load_ruleset, score
from biddue.sources.email_alerts import EmailAlerts, EmlDirectory
from biddue.sources.uk_cf import UkContractsFinder
from biddue.sources.uk_fts import DEFAULT_LIMIT, UkFindATender
from biddue.store import open_store
from biddue.uk_time import read_uk_time

SOURCES = ("uk_fts", "uk_cf", "us_email_alerts")
# A SQLite path, or a postgresql:// URL. Prefer the BIDDUE_DB environment variable for URLs so
# a password never appears on a command line or in a log.
DEFAULT_DB = os.environ.get("BIDDUE_DB") or "biddue.db"  # an empty value must not mean ":memory:"
DB_HELP = "SQLite file or postgresql:// URL (default: $BIDDUE_DB or biddue.db)"


def time_zone(name: str) -> ZoneInfo:
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError) as err:
        raise argparse.ArgumentTypeError(f"unknown time zone {name!r}") from err


def whole_number(minimum: int):
    """An argparse type: a whole number no smaller than `minimum`."""

    def parse(text: str) -> int:
        try:
            value = int(text)
        except ValueError as err:
            raise argparse.ArgumentTypeError(f"not a whole number: {text!r}") from err
        if value < minimum:
            raise argparse.ArgumentTypeError(f"must be {minimum} or more, got {value}")
        return value

    return parse


def fraction(text: str) -> float:
    try:
        value = float(text)
    except ValueError as err:
        raise argparse.ArgumentTypeError(f"not a number: {text!r}") from err
    if not 0 <= value <= 1:
        raise argparse.ArgumentTypeError(f"must be between 0 and 1, got {text}")
    return value


def parse_since(value: str, now: datetime) -> datetime:
    """24h, 3d, or an ISO time. An ISO time without a zone is UK local time, as everywhere
    else in BidDue (biddue.uk_time); write +00:00 to mean UTC."""
    match = re.fullmatch(r"(\d+)([hd])", value)
    if match:
        amount, unit = int(match[1]), match[2]
        return now - (timedelta(hours=amount) if unit == "h" else timedelta(days=amount))
    try:
        return read_uk_time(value)[0]
    except ValueError as err:
        raise SystemExit(f"not a time: {value!r} (use e.g. 24h, 3d or 2026-10-14T09:00)") from err


class ReplayTransport:
    """Serves saved package pages in order, for offline demos. Ignores the URL."""

    def __init__(self, directory: Path) -> None:
        self.pages = sorted(directory.glob("*page_*.json"))
        if not self.pages:
            raise SystemExit(f"no *page_*.json files in {directory}")
        self.index = 0

    def __call__(self, url: str, timeout: float, **request) -> Response:
        self.index += 1
        if self.index > len(self.pages):  # past the last saved page: an empty, final page
            return Response(200, {}, b'{"releases": [], "links": {}}')
        return Response(200, {}, self.pages[self.index - 1].read_bytes())


def build_source(args: argparse.Namespace) -> UkFindATender | UkContractsFinder | EmailAlerts:
    if args.source == "us_email_alerts":
        return EmailAlerts(EmlDirectory(args.eml_dir))
    if args.replay_dir:
        client = HttpClient(transport=ReplayTransport(args.replay_dir))
    else:
        client = HttpClient(limiter=RateLimiter(*DEFAULT_LIMIT))
    if args.source == "uk_cf":
        return UkContractsFinder(client=client, max_pages=args.max_pages)
    return UkFindATender(client=client, max_pages=args.max_pages)


TIER_ORDER = {"T1": 0, "T2": 1, "T3": 2}


def run_scoring_command(args: argparse.Namespace) -> int:
    try:
        ruleset = load_ruleset(args.rules)
    except (OSError, RulesetError) as err:
        print(f"ruleset error: {err}", file=sys.stderr)
        return 2
    now = parse_since(args.now, datetime.now(UTC)) if args.now else datetime.now(UTC)
    store = open_store(args.db)
    judge = None
    if args.ai:
        try:
            fresh = getattr(args, "repeat", 1) > 1  # repeats must really re-ask the model
            judge = CachedBudgetedJudge(
                GeminiJudge(),
                store,
                daily_cap=args.ai_daily_cap,
                use_cache=not fresh,
                strict=args.require_ai,
            )
        except JudgeUnavailable as err:
            print(f"AI unavailable: {err}", file=sys.stderr)
            return 2
    try:
        if args.command == "digest":
            digest = build_digest(store, ruleset, now, judge)
            path = write_digest(store, digest, args.out, args.tz)
            print(f"digest written: {path} (and .html). {DRY_RUN}")
        elif args.command == "alerts":
            items = pending_alerts(store, ruleset, now, judge)
            paths = write_alerts(store, items, now, args.out, args.tz)
            print(f"{len(paths)} alert(s) written" + "".join(f"\n  {p}" for p in paths))
            print(DRY_RUN)
        elif args.command == "monday":
            return run_monday(store, ruleset, now, judge, args)
        elif args.command == "replay":
            labels = load_labels(args.labels)
            tiers = tuple(t.strip() for t in args.bid_tiers.split(",") if t.strip())
            report = run_replay(store, ruleset, labels, tiers, now, judge, args.repeat, args.target)
            text = render_report(report)
            print(terminal_safe(text))
            if args.report:
                args.report.write_text(text, encoding="utf-8")
            if args.summary:
                ai = None
                if judge is not None:
                    ai = {
                        "model": judge.model,
                        "calls": judge.calls_made,
                        "failed": judge.failures,
                        "invalid": judge.invalid,
                        "cache_hits": judge.cache_hits,
                    }
                summary = render_summary(report, ai, args.data_note, args.sample)
                print(summary)
                args.summary.parent.mkdir(parents=True, exist_ok=True)
                args.summary.write_text(summary + "\n", encoding="utf-8")
        else:
            print_scores(store, ruleset, now, judge, args)
    except LabelError as err:
        print(f"labels error: {err}", file=sys.stderr)
        return 2
    except JudgeRequired as err:
        print(f"STOPPED: {err}", file=sys.stderr)
        return 4
    except JudgeAuthError as err:
        print(
            f"STOPPED: {err}. No workaround attempted; check the environment's access.",
            file=sys.stderr,
        )
        return 3
    finally:
        store.close()
    return 0


def run_lookup(args: argparse.Namespace) -> int:
    """0 when every reference resolved, 1 when some did not, 2 for bad input."""
    store = open_store(args.db)
    try:
        if args.command == "reindex":
            print(f"reindexed: {reindex(store)} identifiers from stored notices")
            return 0
        if args.find:
            matches = find(store, args.find, args.buyer)
            if args.json:
                print(json.dumps(matches, indent=2))  # ASCII escapes: no raw controls
            for m in [] if args.json else matches:
                line = f"{m['ocid']}  {m['notice']}  {m['title']}  | {m['buyer_name']}"
                print(terminal_safe(line))
            if not args.json:
                print(f"{len(matches)} match(es); nothing written. Key a pick by its OCID.")
            return 0 if matches else 1
        if args.labels:
            if not args.out:
                print("--labels needs --out", file=sys.stderr)
                return 2
            results = resolve_labels(store, args.labels, args.out)
        elif args.refs:
            results = [resolve(store, ref) for ref in args.refs]
        else:
            print("give one or more references, --labels or --find", file=sys.stderr)
            return 2
    except LabelError as err:
        print(f"labels error: {err}", file=sys.stderr)
        return 2
    finally:
        store.close()
    if args.json:
        print(json.dumps([r.to_dict() for r in results], indent=2))
    else:
        for r in results:
            print(terminal_safe(format_resolution(r)))
    found = sum(r.status == "found" for r in results)
    summary = f"{found} of {len(results)} resolved"
    if args.labels:
        summary += f"; labels written to {args.out} (unresolved picks are commented out)"
    print(summary, file=sys.stderr if args.json else sys.stdout)
    return 0 if found == len(results) else 1


def format_resolution(r) -> str:
    head = f"{r.input:<22} {r.status:<18}"
    if r.ocid:
        head += f" {r.source}:{r.ocid}"
    if r.title:
        head += f"  {r.title[:60]}"
    if r.buyer_name:
        head += f" | {r.buyer_name}"
    lines = [head]
    if r.releases:
        lines.append(f"{'':23}notices stored: {', '.join(r.releases)}")
    if r.flags:
        lines.append(f"{'':23}flags: {' '.join(r.flags)}")
    for c in r.candidates:
        lines.append(f"{'':23}candidate {c['source']}:{c['ocid']}  {c['title']}")
    if r.message:
        lines.append(f"{'':23}{r.message}")
    return "\n".join(lines)


def run_monday(store, ruleset, now, judge, args) -> int:
    try:
        config = load_board_config(args.board)
        plans = plan_push(store, ruleset, config, now, judge)
        counts = {a: sum(p.action == a for p in plans) for a in ("create", "update", "skip")}
        path = write_plan(plans, args.plan)
        summary = ", ".join(f"{n} {a}" for a, n in counts.items())
        if not args.live:
            print(f"DRY RUN: {summary}. Nothing sent. Plan written to {path}")
            return 0
        done = push_live(plans, MondayClient(), store, now)
        print("LIVE: " + ", ".join(f"{n} {a}" for a, n in done.items()))
        return 0
    except MondayError as err:
        print(f"monday error: {err}", file=sys.stderr)
        return 2


def print_scores(store, ruleset, now, judge, args) -> None:
    opps = store.opportunities(args.source)
    unverified = {o.source_ref for o in opps if unverified_note(o.source, o.quality_flags)}
    verdicts = [score(o, ruleset, now, judge) for o in opps]
    verdicts.sort(key=lambda v: (TIER_ORDER.get(v.tier, 9), -v.score, v.source_ref))
    stamp = f"{ruleset.sha256[:12]}) · now {now:%Y-%m-%d %H:%M} UTC"
    print(f"ruleset: {ruleset.name} v{ruleset.version} ({stamp}")
    for v in verdicts:
        if args.explain:
            note = "\n  [UNVERIFIED SOURCE]" if v.source_ref in unverified else ""
            print(terminal_safe(v.explain()) + note)
        else:
            forced = f" [forced: {v.forced_by}]" if v.forced_by else ""
            forced += f" [capped: {v.capped_by}]" if v.capped_by else ""
            forced += " [UNVERIFIED SOURCE]" if v.source_ref in unverified else ""
            line = f"{v.tier}  {v.score:3d}  {v.source}:{v.source_ref}  {v.title}{forced}"
            print(terminal_safe(line))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="biddue")
    sub = parser.add_subparsers(dest="command", required=True)
    ingest = sub.add_parser("ingest", help="fetch, normalise, dedupe and store notices")
    ingest.add_argument("--source", choices=SOURCES, default="uk_fts")
    ingest.add_argument(
        "--since", help="e.g. 24h, 3d or an ISO time (no zone: UK time); default: last watermark"
    )
    ingest.add_argument("--until", help="ISO time (no zone: UK time); default: now")
    ingest.add_argument("--db", default=DEFAULT_DB, help=DB_HELP)
    ingest.add_argument("--dry-run", action="store_true", help="use a throwaway in-memory db")
    ingest.add_argument("--replay-dir", type=Path, help="read saved pages instead of the API")
    ingest.add_argument("--max-pages", type=whole_number(1), default=20)
    ingest.add_argument("--eml-dir", type=Path, help="us_email_alerts: folder of .eml files")
    scorer = sub.add_parser("score", help="score stored opportunities against a ruleset")
    scorer.add_argument("--source", choices=SOURCES)
    scorer.add_argument("--explain", action="store_true", help="show every rule's contribution")
    digest = sub.add_parser("digest", help="write the digest of what is new since the last one")
    alerts = sub.add_parser("alerts", help="write an alert for each top-tier item not yet alerted")
    replay = sub.add_parser(
        "replay", help="replay on past notices: agreement with past bid/no-bid picks"
    )
    replay.add_argument("--labels", type=Path, required=True, help="CSV of past picks")
    replay.add_argument("--bid-tiers", required=True, help="fixed BEFORE the run, e.g. T1,T2")
    replay.add_argument("--target", type=fraction, default=0.85)
    replay.add_argument(
        "--repeat", type=whole_number(1), default=3, help="score each notice N times (default 3)"
    )
    replay.add_argument("--report", type=Path, help="also write the report to this file")
    replay.add_argument("--summary", type=Path, help="also print a short summary and save it here")
    replay.add_argument(
        "--data-note", default="", help="one line describing the data, for the summary"
    )
    replay.add_argument(
        "--sample", action="store_true", help="label the summary as sample data, invented picks"
    )
    monday = sub.add_parser("monday", help="push top tiers to Monday.com (dry run by default)")
    monday.add_argument("--board", type=Path, required=True, help="board config YAML")
    monday.add_argument("--plan", type=Path, default=Path("out/monday-plan.jsonl"))
    monday.add_argument("--live", action="store_true", help="really send (needs MONDAY_API_TOKEN)")
    lookup = sub.add_parser("lookup", help="key past picks by notice number, OCID or reference")
    lookup.add_argument("refs", nargs="*", help="notice numbers, OCIDs, links or references")
    lookup.add_argument("--labels", type=Path, help="CSV of past picks with a `ref` column")
    lookup.add_argument("--out", type=Path, help="labels file keyed by OCID, for `replay`")
    lookup.add_argument("--find", help="search stored titles for these words")
    lookup.add_argument("--buyer", help="with --find: buyer name contains this")
    lookup.add_argument("--json", action="store_true", help="machine-readable output")
    reindex_cmd = sub.add_parser("reindex", help="rebuild the lookup index from stored notices")
    for p in (lookup, reindex_cmd):
        p.add_argument("--db", default=DEFAULT_DB, help=DB_HELP)
    for p in (scorer, digest, alerts, replay, monday):
        p.add_argument("--db", default=DEFAULT_DB, help=DB_HELP)
        p.add_argument("--rules", type=Path, required=True)
        p.add_argument("--now", help="ISO time to score against (no zone: UK time); default: now")
        p.add_argument("--ai", action="store_true", help="answer `ask` rules with Gemini (live)")
        p.add_argument(
            "--ai-daily-cap", type=whole_number(0), default=200, help="max real AI calls per day"
        )
        p.add_argument("--require-ai", action="store_true", help="stop if any AI call fails")
    for p in (digest, alerts):
        p.add_argument("--out", type=Path, default=Path("out"))
        p.add_argument(
            "--tz", type=time_zone, default=UK, help="time zone for times shown (default UK)"
        )
    args = parser.parse_args(argv)
    if args.command in ("lookup", "reindex"):
        return run_lookup(args)
    if args.command in ("score", "digest", "alerts", "replay", "monday"):
        return run_scoring_command(args)
    if args.source == "us_email_alerts" and not args.eml_dir:
        parser.error("--source us_email_alerts needs --eml-dir (mailbox access comes later)")

    now = datetime.now(UTC)
    store = open_store(":memory:" if args.dry_run else args.db)
    source = build_source(args)

    if args.since:
        window = (parse_since(args.since, now), now)
        if args.until:
            window = (window[0], parse_since(args.until, now))
    else:
        window = default_window(store, source.name, now)
    try:
        check_window(*window, now)
    except ValueError as err:
        store.close()
        print(f"ingest refused: {err}", file=sys.stderr)
        return 2
    report = run_ingest(source, store, *window)
    print(report.summary())
    store.close()
    return 0 if report.status == "ok" else 1


if __name__ == "__main__":
    sys.exit(main())
