"""A replay on past notices: the rules against a buyer's past bid / no-bid picks, honestly.

What this measures: how often the rules' tier, mapped to bid / no-bid by a mapping fixed
BEFORE the run, agrees with what the buyer actually decided on past notices. It is agreement
with past human labels and nothing more. The report always shows the sample size, a 95% range
(Wilson), two baselines (skip everything; always say the majority), Cohen's kappa, the
confusion matrix and every disagreement, and it separates a held-out split from the items used
to tune the rules. By default each notice is scored three times to check the verdict is stable.
"""

from __future__ import annotations

import csv
import math
import textwrap
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from biddue.ai import Judge
from biddue.models import unverified_note
from biddue.rubric import Ruleset, Verdict, score
from biddue.store import SqliteStore
from biddue.uk_time import read_uk_time

DECISIONS = ("bid", "no_bid")
SPLITS = ("tune", "holdout", "")
SMALL_SAMPLE = 30
DEFAULT_REPEAT = 3  # same verdict across 3 runs, or the report says which items moved


class LabelError(ValueError):
    pass


@dataclass(frozen=True)
class Label:
    source_ref: str
    decision: str  # bid | no_bid: what the buyer actually did
    split: str = ""  # tune | holdout | "" (unsplit)
    decided_at: datetime | None = None  # score as of this moment when given (UTC)
    note: str = ""
    # What was assumed about decided_at, like a deadline's flags: decided_at_tz_assumed_uk,
    # decided_at_time_missing, decided_at_ambiguous_uk_time, decided_at_nonexistent_uk_time.
    flags: tuple[str, ...] = ()


def load_labels(path: str | Path) -> list[Label]:
    """CSV with columns source_ref, decision[, split, decided_at, note]. Lines starting # skip.
    A decided_at with no offset is UK local time (the buyer's own clock), flagged."""
    reader = csv.DictReader(read_label_lines(path))
    if not reader.fieldnames or not {"source_ref", "decision"} <= set(reader.fieldnames):
        raise LabelError(f"{path}: needs at least the columns source_ref, decision")
    labels, seen = [], set()
    for number, row in enumerate(reader, start=2):
        ref = (row.get("source_ref") or "").strip()
        decision = (row.get("decision") or "").strip().lower()
        split = (row.get("split") or "").strip().lower()
        when = (row.get("decided_at") or "").strip()
        if not ref:
            raise LabelError(f"{path} row {number}: empty source_ref")
        if ref in seen:
            raise LabelError(f"{path} row {number}: {ref} labelled twice")
        if decision not in DECISIONS:
            raise LabelError(
                f"{path} row {number}: decision must be bid or no_bid, got {decision!r}"
            )
        if split not in SPLITS:
            raise LabelError(f"{path} row {number}: split must be tune, holdout or empty")
        decided_at, flags = None, []
        if when:
            try:
                decided_at, flags = read_uk_time(when)
            except ValueError as err:
                raise LabelError(f"{path} row {number}: bad decided_at {when!r}") from err
        seen.add(ref)
        note = (row.get("note") or "").strip()
        flags = tuple(f"decided_at_{f}" for f in flags)
        labels.append(Label(ref, decision, split, decided_at, note, flags))
    return labels


def read_label_lines(path: str | Path) -> list[str]:
    """The non-blank, non-comment lines of a picks CSV. A missing, unreadable or non-UTF-8 file
    is a LabelError with the reason, not a traceback."""
    try:
        with open(path, newline="", encoding="utf-8-sig") as fh:  # utf-8-sig: Excel adds a BOM
            return [line for line in fh if line.strip() and not line.lstrip().startswith("#")]
    except UnicodeDecodeError as err:
        raise LabelError(f"{path}: not UTF-8 text (save the CSV as UTF-8): {err.reason}") from err
    except OSError as err:
        raise LabelError(f"{path}: cannot read: {err.strerror or err}") from err


# --- statistics ---------------------------------------------------------------------------------


def wilson(k: int, n: int, z: float = 1.96) -> tuple[float, float]:
    """95% range for a proportion k/n that stays sensible for small n."""
    if n == 0:
        return 0.0, 1.0
    p = k / n
    centre = (p + z * z / (2 * n)) / (1 + z * z / n)
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / (1 + z * z / n)
    return max(0.0, centre - half), min(1.0, centre + half)


def cohen_kappa(pairs: list[tuple[str, str]]) -> float | None:
    """Agreement beyond chance. None when chance agreement is total (one class only)."""
    n = len(pairs)
    if n == 0:
        return None
    observed = sum(a == b for a, b in pairs) / n
    actual, predicted = Counter(a for a, _ in pairs), Counter(b for _, b in pairs)
    expected = sum(actual[c] * predicted[c] for c in DECISIONS) / (n * n)
    if expected >= 1:
        return None
    return (observed - expected) / (1 - expected)


# --- the replay ---------------------------------------------------------------------------------


@dataclass
class Row:
    label: Label
    verdict: Verdict
    predicted: str
    version: int
    repeat_tiers: list[str] = field(default_factory=list)
    # per repeat: {ask-rule id: (outcome, points)} for rules the AI actually answered
    repeat_ai: list[dict[str, tuple[str, int]]] = field(default_factory=list)
    unverified: str | None = None  # set when the notice came from an unverified source

    @property
    def agrees(self) -> bool:
        return self.predicted == self.label.decision


@dataclass
class Metrics:
    n: int
    agree: int
    low: float
    high: float
    kappa: float | None
    baseline: float
    majority: str | None
    skip_all: float  # agreement if every notice were skipped (always no_bid)
    matrix: dict[tuple[str, str], int]  # (actual, predicted) -> count
    recall_bid: float | None
    recall_no_bid: float | None

    @property
    def agreement(self) -> float:
        return self.agree / self.n if self.n else 0.0


def metrics(rows: list[Row]) -> Metrics:
    pairs = [(r.label.decision, r.predicted) for r in rows]
    n, agree = len(pairs), sum(a == b for a, b in pairs)
    actual = Counter(a for a, _ in pairs)
    majority, majority_n = actual.most_common(1)[0] if actual else (None, 0)
    matrix = Counter(pairs)

    def recall(cls: str) -> float | None:
        total = actual.get(cls, 0)
        return matrix[(cls, cls)] / total if total else None

    low, high = wilson(agree, n)
    return Metrics(
        n=n,
        agree=agree,
        low=low,
        high=high,
        kappa=cohen_kappa(pairs),
        baseline=majority_n / n if n else 0.0,
        majority=majority,
        skip_all=actual.get("no_bid", 0) / n if n else 0.0,
        matrix={(a, p): matrix[(a, p)] for a in DECISIONS for p in DECISIONS},
        recall_bid=recall("bid"),
        recall_no_bid=recall("no_bid"),
    )


@dataclass
class ReplayReport:
    ruleset: Ruleset
    bid_tiers: tuple[str, ...]
    rows: list[Row]
    not_found: list[str]
    repeat: int
    target: float

    def split(self, name: str) -> list[Row]:
        return [r for r in self.rows if r.label.split == name]

    @property
    def headline_rows(self) -> tuple[str, list[Row]]:
        holdout = self.split("holdout")
        return (
            ("held-out items", holdout) if holdout else ("all items (no held-out split)", self.rows)
        )

    @property
    def repeat_agreement(self) -> float | None:
        if self.repeat < 2 or not self.rows:
            return None
        same = sum(len(set(r.repeat_tiers)) == 1 for r in self.rows)
        return same / len(self.rows)

    @property
    def ai_answer_pairs(self) -> tuple[int, int, list[str]]:
        """(same, total, unstable) over (notice, AI question) pairs the model actually answered
        in every repeat: 'same' means identical outcome and points each time."""
        same = total = 0
        unstable = []
        for row in self.rows:
            if len(row.repeat_ai) < 2 or not row.repeat_ai[0]:
                continue
            for rule_id in row.repeat_ai[0]:
                answers = [run.get(rule_id) for run in row.repeat_ai]
                if None in answers:
                    continue
                total += 1
                if len(set(answers)) == 1:
                    same += 1
                else:
                    points = ", ".join(f"{p:+d}" for _, p in answers)
                    unstable.append(f"{row.label.source_ref} / {rule_id}: {points}")
        return same, total, unstable


def run_replay(
    store: SqliteStore,
    ruleset: Ruleset,
    labels: list[Label],
    bid_tiers: tuple[str, ...],
    default_now: datetime,
    judge: Judge | None = None,
    repeat: int = DEFAULT_REPEAT,
    target: float = 0.85,
) -> ReplayReport:
    tier_names = {t.name for t in ruleset.tiers}
    unknown = set(bid_tiers) - tier_names
    if not bid_tiers or unknown:
        raise LabelError(f"bid tiers must be tiers of the ruleset {sorted(tier_names)}: {unknown}")
    known = {o.source_ref: (o, meta) for o, meta in store.opportunities_with_meta(None)}
    ask_ids = {r.id for r in ruleset.rules if r.ask}
    rows, missing = [], []
    for label in labels:
        if label.source_ref not in known:
            missing.append(label.source_ref)
            continue
        opp, meta = known[label.source_ref]
        when = label.decided_at or default_now
        runs = [score(opp, ruleset, when, judge) for _ in range(max(1, repeat))]
        verdict = runs[0]
        asked = [
            {r.rule_id: (r.outcome, r.points) for r in v.results if r.rule_id in ask_ids
             and r.outcome in ("hit", "miss", "unsupported")}
            for v in runs
        ]  # fmt: skip
        predicted = "bid" if verdict.tier in bid_tiers else "no_bid"
        rows.append(
            Row(label, verdict, predicted, meta["version"], [v.tier for v in runs], asked,
                unverified_note(opp.source, opp.quality_flags))
        )  # fmt: skip
    return ReplayReport(ruleset, tuple(bid_tiers), rows, missing, repeat, target)


# --- the report ---------------------------------------------------------------------------------


def _pct(x: float | None) -> str:
    return "n/a" if x is None else f"{x * 100:.0f}%"


def _metrics_block(title: str, m: Metrics, target: float) -> list[str]:
    if m.n == 0:
        return [f"### {title}", "", "No items.", ""]
    kappa = "undefined (only one decision present)" if m.kappa is None else f"{m.kappa:.2f}"
    lines = [
        f"### {title}",
        "",
        f"- Agreement with past picks: **{m.agree}/{m.n} = {_pct(m.agreement)}** "
        f"(95% range {_pct(m.low)} to {_pct(m.high)})",
        f"- Baseline, skip everything (always no_bid): {_pct(m.skip_all)}",
        f"- Baseline, always saying the majority '{m.majority}': {_pct(m.baseline)}",
        f"- Cohen's kappa (agreement beyond chance): {kappa}",
        f"- Agreement on the buyer's bids: {_pct(m.recall_bid)}; "
        f"on their no-bids: {_pct(m.recall_no_bid)}",
        "",
        "| buyer did \\ rules said | bid | no_bid |",
        "|---|---|---|",
        f"| bid | {m.matrix[('bid', 'bid')]} | {m.matrix[('bid', 'no_bid')]} |",
        f"| no_bid | {m.matrix[('no_bid', 'bid')]} | {m.matrix[('no_bid', 'no_bid')]} |",
        "",
    ]
    lines += [f"- ⚠ {w}" for w in cautions(m, target)]
    return lines + [""]


def cautions(m: Metrics, target: float) -> list[str]:
    notes = []
    if m.n < SMALL_SAMPLE:
        notes.append(
            f"Small sample: {m.n} items. One item moves agreement by {100 / m.n:.0f} points; "
            f"the 95% range above is the honest figure."
        )
    if m.agreement <= m.skip_all:
        notes.append("No better than skipping everything.")
    elif m.agreement <= m.baseline:
        notes.append(f"No better than always saying '{m.majority}'.")
    if m.agreement >= target and m.low < target:
        notes.append(
            f"Meets the {_pct(target)} target on this sample, but the 95% range starts at "
            f"{_pct(m.low)}, so the target is not shown to hold."
        )
    return notes


def render_report(report: ReplayReport) -> str:
    rs = report.ruleset
    title, headline = report.headline_rows
    out = [
        "# BidDue replay on past notices",
        "",
        f"Rules: **{rs.name}** v{rs.version} (`{rs.sha256[:12]}`). "
        f"Mapping fixed before the run: tiers {', '.join(report.bid_tiers)} = bid, "
        "others = no_bid.",
        "",
        "This is a replay on past notices: agreement between the rules and the buyer's own past "
        "decisions, and nothing more. Past picks also reflect workload, timing and luck, so "
        "agreement says how alike the two are, not how often either was right.",
        "",
        "## Headline: " + title,
        "",
        *_metrics_block(title, metrics(headline), report.target),
    ]
    if report.split("holdout") and report.split("tune"):
        out += [
            "## Items used to tune the rules (expect these to look better)",
            "",
            *_metrics_block("tune", metrics(report.split("tune")), report.target),
        ]
    if report.repeat_agreement is not None:
        same_tier = sum(len(set(r.repeat_tiers)) == 1 for r in report.rows)
        same, total, unstable = report.ai_answer_pairs
        out += [
            f"## Same verdict across {report.repeat} runs",
            "",
            f"- Same tier in all {report.repeat} runs: {same_tier}/{len(report.rows)} items "
            f"({_pct(report.repeat_agreement)})",
            f"- Same AI answer every time: {same}/{total} notice-question pairs"
            + (f" ({_pct(same / total)})" if total else " (the AI answered none)"),
        ]
        out += [f"- Changed between runs: {u}" for u in unstable]
        out += [f"- Tier changed between runs: `{r.label.source_ref}` {', '.join(r.repeat_tiers)}"
                for r in report.rows if len(set(r.repeat_tiers)) > 1] + [""]  # fmt: skip
    disagreements = [r for r in report.rows if not r.agrees]
    out += [f"## Disagreements: {len(disagreements)}", ""]
    for r in disagreements:
        v = r.verdict
        why = "; ".join(
            f"{x.points:+d} {x.label}" for x in v.results if x.kind == "score" and x.points
        )
        forced = f", forced by {v.forced_by}" if v.forced_by else ""
        forced += f", capped by {v.capped_by}" if v.capped_by else ""
        out.append(
            f"- `{v.source_ref}` {v.title}: buyer **{r.label.decision}**, rules "
            f"**{r.predicted}** ({v.tier}, score {v.score}{forced}). {why or 'no rule gave points'}"
            + (f". Note: {r.label.note}" if r.label.note else "")
        )
    out.append("")
    later = [r.label.source_ref for r in report.rows if r.version > 1]
    if later:
        out += [
            "⚠ Scored on the latest stored version, which may include amendments made after the "
            f"decision: {', '.join(later)}.",
            "",
        ]
    unchecked = [r for r in report.rows if r.unverified]
    if unchecked:
        out += [
            f"⚠ Scored on data from a source not yet checked against the live service "
            f"({len(unchecked)} of {len(report.rows)} items): "
            + ", ".join(f"`{r.label.source_ref}`" for r in unchecked)
            + ". Treat their part of this replay on past notices as provisional.",
            "",
        ]
    assumed = [r for r in report.rows if r.label.flags]
    if assumed:
        out += [
            "Decision times written without a time zone were read as UK local time: "
            + ", ".join(f"`{r.label.source_ref}` ({', '.join(r.label.flags)})" for r in assumed)
            + ".",
            "",
        ]
    if report.not_found:
        out += [f"Labels with no stored opportunity (excluded): {', '.join(report.not_found)}", ""]
    out += [
        "What would make this convincing: freeze the rules and the mapping in writing first; "
        "keep a held-out split the rules were never tuned on; use 50+ labelled items; have the "
        "buyer re-label 10 items blind to see how consistent past picks themselves are; then run "
        "two weeks in shadow mode on live notices.",
        "",
    ]
    return "\n".join(out)


def _row(label: str, value: str) -> str:
    return f"   {label:<28}{value}"


def _wrap(text: str, indent: str = "   ", width: int = 72) -> list[str]:
    return textwrap.wrap(text, width=width, initial_indent=indent, subsequent_indent=indent + "  ")


def render_summary(
    report: ReplayReport, ai: dict | None = None, data_note: str = "", sample: bool = False
) -> str:
    """A short, screenshot-ready block (72 columns). Every number is computed here."""
    title, rows = report.headline_rows
    m = metrics(rows)
    rule = "=" * 72
    mx = m.matrix
    ask_ids = {x.id for x in report.ruleset.rules if x.ask}
    firsts = [row.verdict for row in report.rows]
    forced = sum(1 for v in firsts if v.forced_by)
    held_back = sum(1 for v in firsts if v.warnings)
    asked = sum(1 for row in report.rows if row.repeat_ai and row.repeat_ai[0])
    lines = [
        rule,
        " BidDue replay on past notices"
        + (": SAMPLE DATA, INVENTED PICKS" if sample else ""),
        rule,
        *_wrap(f"Rules: {report.ruleset.name} v{report.ruleset.version} "
               f"({report.ruleset.sha256[:12]})", " "),
        *_wrap(f"Mapping: {', '.join(report.bid_tiers)} = bid, others = no_bid "
               "(fixed before the run)", " "),
    ]  # fmt: skip
    if data_note:
        lines += _wrap(f"Data: {data_note}", " ")
    lines += _wrap(
        f"Labels: {len(report.rows)} items scored ({len(report.split('tune'))} tune, "
        f"{len(report.split('holdout'))} held out); "
        f"{len(report.not_found)} with no stored notice",
        " ",
    )
    lines += ["-" * 72, " What happened"]
    lines += _wrap(f"{forced} of {len(firsts)} notices stopped by a hard rule (no AI call)")
    lines += _wrap(f"{held_back} held back from the AI: instruction-like wording in the notice")
    if ai or asked:
        lines += _wrap(f"{asked} notices answered by the AI, each with a quote checked by code")
    else:
        lines += _wrap("AI not used: rules only")
    if ai:
        lines += _wrap(
            f"AI {ai['model']}: {ai['calls']} calls sent by this replay, "
            f"{ai.get('failed', 0)} failed, {ai.get('invalid', 0)} unusable, "
            f"{ai['cache_hits']} reused from cache"
        )
    if ask_ids:
        used = Counter(r.outcome for v in firsts for r in v.results if r.rule_id in ask_ids)
        kinds = ("hit", "miss", "unsupported", "skipped", "unknown")
        lines += _wrap("AI rule results: " + ", ".join(f"{used[k]} {k}" for k in kinds))
    lines += [
        "-" * 72,
        f" Headline: {title}",
        _row("Agreement with past picks", f"{m.agree}/{m.n} = {_pct(m.agreement)}"),
        _row("95% range", f"{_pct(m.low)} to {_pct(m.high)}"),
        _row("Skip everything (no_bid)", _pct(m.skip_all)),
        _row(f"Always saying '{m.majority}'", _pct(m.baseline)),
        _row("Cohen's kappa", "undefined" if m.kappa is None else f"{m.kappa:.2f}"),
        f"   Buyer bid:    rules bid {mx[('bid', 'bid')]}, rules no_bid {mx[('bid', 'no_bid')]}",
        f"   Buyer no_bid: rules bid {mx[('no_bid', 'bid')]}, "
        f"rules no_bid {mx[('no_bid', 'no_bid')]}",
    ]
    tune = report.split("tune")
    if tune and report.split("holdout"):
        t = metrics(tune)
        lines.append(f"   (tuning items, expect better: {t.agree}/{t.n} = {_pct(t.agreement)})")
    if report.repeat > 1:
        same, total, _ = report.ai_answer_pairs
        same_tier = sum(len(set(r.repeat_tiers)) == 1 for r in report.rows)
        lines += [
            "-" * 72,
            f" Same verdict across {report.repeat} runs",
            _row(f"Same tier in all {report.repeat}", f"{same_tier}/{len(report.rows)} items"),
            _row("Same AI answer every time", f"{same}/{total} notice-question pairs"),
        ]
    lines += ["-" * 72, " Reading it"]
    unchecked = sum(1 for r in report.rows if r.unverified)
    notes = [
        *cautions(m, report.target),
        *(
            [
                f"{unchecked} item(s) come from a source not yet checked against the live "
                "service; their results are provisional."
            ]
            if unchecked
            else []
        ),
        "A replay on past notices: agreement with past human picks, nothing more.",
    ]
    if sample:
        notes.append("Invented picks and sample notices: it shows the method, not results.")
    for note in notes:
        lines += _wrap(f"- {note}")
    lines.append(rule)
    return "\n".join(lines)
