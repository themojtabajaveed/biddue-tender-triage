"""Daily digest and same-day T1 alerts, written as plain text and HTML files.

Dry run only: nothing is emailed or posted. Delivery today is files (and a workflow artifact).
Every number in a digest comes from the store and the scorer; nothing is typed in. Times are
shown in UK time by default (`--tz` changes it, e.g. America/New_York for US buyers).
"""

from __future__ import annotations

import html
import json
import re
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from biddue.ai import Judge
from biddue.models import unverified_note
from biddue.rubric import Ruleset, Verdict, score
from biddue.store import SqliteStore

UK = ZoneInfo("Europe/London")
SAFE_URL = re.compile(r"https?://[^\s<>()\[\]`'\"]+")
# C0 and C1 control characters (but not tab or newline) and bidirectional overrides.
CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069]")
OGL = "Contains public sector information licensed under the Open Government Licence v3.0."
HONESTY = (
    "Tiers apply your own rules to the notice text. They are not predictions of winning, "
    "and no AI model decided a tier."
)
DRY_RUN = "Dry run: written to a file only. Nothing was emailed or posted."
CURRENCY = {"GBP": "£", "USD": "$", "EUR": "€"}


@dataclass
class Item:
    verdict: Verdict
    title: str
    buyer: str | None
    url: str | None
    deadline_at: datetime | None
    deadline_raw: str | None
    version: int
    changed_fields: list[str]
    is_new: bool
    origins: list[str]
    flags: list[str]
    value_min: float | None = None
    value_max: float | None = None
    currency: str | None = None

    @property
    def needs_human(self) -> list[str]:
        checks = [f for f in self.flags if f.startswith("check_")]
        return checks + self.verdict.warnings


@dataclass
class Digest:
    created_at: datetime
    since: datetime | None
    ruleset: Ruleset
    items: list[Item] = field(default_factory=list)
    runs: list[dict] = field(default_factory=list)
    ai_model: str | None = None

    def tier(self, name: str) -> list[Item]:
        chosen = [i for i in self.items if i.verdict.tier == name]
        return sorted(chosen, key=lambda i: (-i.verdict.score, _sort_deadline(i)))

    @property
    def changed(self) -> list[Item]:
        return [i for i in self.items if not i.is_new and i.version > 1]

    @property
    def skipped_reasons(self) -> Counter:
        low = self.ruleset.tiers[-1]
        below = f"score below {self.ruleset.tiers[-2].min}"
        return Counter(
            i.verdict.forced_by or i.verdict.capped_by or below for i in self.tier(low.name)
        )

    @property
    def counts(self) -> dict[str, int]:
        tiers = Counter(i.verdict.tier for i in self.items)
        return {
            "items": len(self.items),
            "new": sum(i.is_new for i in self.items),
            "changed": len(self.changed),
            **{t.name: tiers.get(t.name, 0) for t in self.ruleset.tiers},
        }


def _sort_deadline(item: Item) -> str:
    return item.deadline_at.isoformat() if item.deadline_at else "9999"


def collect(
    store: SqliteStore,
    ruleset: Ruleset,
    now: datetime,
    since: datetime | None,
    judge: Judge | None = None,
) -> list[Item]:
    items = []
    for opp, meta in store.opportunities_with_meta(since):
        verdict = score(opp, ruleset, now, judge)
        first_seen = datetime.fromisoformat(meta["first_seen_at"])
        items.append(
            Item(
                verdict=verdict,
                title=opp.title or "(no title)",
                buyer=opp.buyer_name,
                url=opp.url,
                deadline_at=opp.deadline_at,
                deadline_raw=opp.deadline_raw,
                version=meta["version"],
                changed_fields=meta["changed_fields"],
                is_new=since is None or first_seen > since,
                origins=store.origins(opp.source, opp.source_ref),
                flags=opp.quality_flags,
                value_min=opp.value_min,
                value_max=opp.value_max,
                currency=opp.currency,
            )
        )
    return items


def build_digest(
    store: SqliteStore, ruleset: Ruleset, now: datetime, judge: Judge | None = None
) -> Digest:
    since = store.last_digest_at()
    digest = Digest(now, since, ruleset, collect(store, ruleset, now, since, judge))
    digest.runs = store.latest_runs()
    digest.ai_model = next((i.verdict.ai_model for i in digest.items if i.verdict.ai_model), None)
    return digest


# --- the facts shown for each item ---------------------------------------------------------------


def terminal_safe(text: str) -> str:
    """Multi-line output for a terminal: control characters dropped, line breaks kept."""
    return CONTROL.sub(" ", text)


def plain(text: str | None) -> str:
    """Notice text is untrusted: drop control and bidirectional-override characters, so a
    title cannot rewrite a terminal line or reorder what a reader sees."""
    return " ".join(CONTROL.sub(" ", text or "").split())


def when(item: Item, now: datetime, tz: ZoneInfo = UK) -> str:
    if item.deadline_at is None:
        return "deadline unknown, check the notice"
    local = item.deadline_at.astimezone(tz)
    days = (item.deadline_at - now).total_seconds() / 86400
    # Whole days, rounded down: 13.6 days is "13 days left", the same side of a 14-day rule
    # as the score, and a reader never thinks there is more time than there is.
    whole = int(days)
    if days < 0:
        left = "passed"
    elif whole == 0:
        left = "under a day left"
    else:
        left = f"{whole} day{'s' if whole != 1 else ''} left"
    text = f"{local:%a %d %b %Y %H:%M %Z} ({left})"
    if "deadline_time_missing" in item.flags:
        text += ", time not stated"
    if "deadline_tz_assumed_uk" in item.flags:
        text += ", time zone assumed"
    stated = item.deadline_raw or "the stated time"
    if "deadline_ambiguous_uk_time" in item.flags:
        text += f", clocks go back that night: {stated} happens twice, the earlier is shown"
    if "deadline_nonexistent_uk_time" in item.flags:
        text += f", clocks go forward that night: {stated} does not exist, the earlier is shown"
    return text


def value(item: Item) -> str:
    if item.value_max is None:
        return "not stated"
    sign = CURRENCY.get(item.currency or "", "")
    unit = "" if sign else f" {item.currency or ''}".rstrip()

    def money(x: float) -> str:
        return f"{sign}{x:,.0f}{unit}"

    low, high = item.value_min, item.value_max
    text = money(high) if low is None or low == high else f"{money(low)} to {money(high)}"
    if item.verdict.source == "uk_fts":
        gross = "value_is_gross" in item.flags
        text += " including VAT" if gross else " excluding VAT"
    return text


def tier_reason(v: Verdict) -> str:
    """Why the tier is not simply the score's: a hard rule set it or capped it."""
    for rule_id, verb in ((v.forced_by, "set by"), (v.capped_by, "capped by")):
        if rule_id:
            label = next((r.label for r in v.results if r.rule_id == rule_id), rule_id)
            return f", {verb} hard rule '{rule_id}': {label}"
    return ""


def reasons(item: Item) -> list[str]:
    lines = []
    for r in item.verdict.results:
        if r.kind == "score" and r.points:
            lines.append(f"{r.points:+d} {r.label}")
        elif r.kind == "score" and r.outcome in ("unknown", "unsupported"):
            lines.append(f"? {r.label} ({r.outcome})")
    return lines


def quotes(item: Item) -> list[tuple[str, str]]:
    """(rule label, exact words from the notice) for every rule that hit with a quote."""
    return [(r.label, r.evidence) for r in item.verdict.results if r.evidence]


def link(item: Item) -> str | None:
    """Only a plain http(s) address is ever shown as a link."""
    return item.url if item.url and SAFE_URL.fullmatch(item.url) else None


# --- plain text ----------------------------------------------------------------------------------


def item_text(item: Item, now: datetime, tz: ZoneInfo = UK) -> list[str]:
    v = item.verdict
    lines = [
        f"[{v.tier}] {plain(item.title)}",
        f"  Score:    {v.score} of 100 ({v.tier}{tier_reason(v)})",
        f"  Buyer:    {plain(item.buyer) or 'not stated'}",
        f"  Value:    {value(item)}",
        f"  Deadline: {when(item, now, tz)}",
        f"  Notice:   {link(item) or 'no plain web link; ref ' + plain(v.source_ref)}",
        f"  Ref:      {plain(v.source_ref)}",
    ]
    note = unverified_note(v.source, item.flags)
    if note:
        lines.insert(1, f"  {note}; confirm every detail on the notice itself.")
    if item.origins:
        lines.append(f"  Seen in:  {', '.join(item.origins)}")
    lines.append("  Why:")
    lines += [f"    {r}" for r in reasons(item)] or ["    no rule gave points"]
    evidence = quotes(item)
    if evidence:
        lines.append("  Quoted from the notice:")
        lines += [f'    "{plain(q)}" ({label})' for label, q in evidence]
    lines += [f"  Check:    {plain(w)}" for w in item.needs_human]
    return lines


def render_text(digest: Digest, tz: ZoneInfo = UK) -> str:
    now = digest.created_at
    c = digest.counts
    rs = digest.ruleset
    since = f"{digest.since.astimezone(tz):%a %d %b %H:%M %Z}" if digest.since else "the start"
    out = [
        f"BidDue digest, {now.astimezone(tz):%a %d %b %Y %H:%M %Z}",
        f"Rules: {rs.name} v{rs.version} ({rs.sha256[:12]}). Since {since}.",
        f"{c['new']} new, {c['changed']} changed. "
        + ", ".join(f"{t.name} {c[t.name]}" for t in rs.tiers),
        "",
    ]
    for i, tier in enumerate(rs.tiers[:-1]):
        chosen = digest.tier(tier.name)
        out += [_rule(f"{tier.name} (score {score_range(rs, i)}): {len(chosen)}"), ""]
        for item in chosen:
            out += item_text(item, now, tz) + [""]
        if not chosen:
            out += ["Nothing in this tier.", ""]
    if digest.changed:
        out += [_rule("Changed since the last digest"), ""]
        out += [f"- {plain(i.title)} (v{i.version}): {', '.join(i.changed_fields)}"
                for i in digest.changed] + [""]  # fmt: skip
    low = rs.tiers[-1]
    skipped = digest.skipped_reasons
    out += [_rule(f"{low.name}: {sum(skipped.values())} skipped by your rules"), ""]
    out += [f"- {n} x {reason}" for reason, n in skipped.most_common()] + [""]
    human = [i for i in digest.items if i.needs_human]
    if human:
        out += [_rule("Needs a human check"), ""]
        out += [f"- {plain(i.title)} ({plain(i.verdict.source_ref)}): "
                f"{plain(', '.join(i.needs_human))}" for i in human] + [""]  # fmt: skip
    out += [_rule(""), *_footer(digest, tz), ""]
    return "\n".join(out)


def score_range(rs: Ruleset, index: int) -> str:
    tier = rs.tiers[index]
    return f"{tier.min} and over" if index == 0 else f"{tier.min} to {rs.tiers[index - 1].min - 1}"


def _rule(title: str) -> str:
    return f"== {title} ".ljust(72, "=") if title else "=" * 72


def _footer(digest: Digest, tz: ZoneInfo = UK) -> list[str]:
    lines = []
    for run in digest.runs:
        report = json.loads(run["report"] or "{}")
        finished = run["finished_at"]
        if finished:
            finished = f"{datetime.fromisoformat(finished).astimezone(tz):%a %d %b %H:%M %Z}"
        lines.append(
            f"Source {run['source']}: last run {run['status'] or 'unfinished'} at {finished} "
            f"(new {report.get('new', 0)}, updated {report.get('updated', 0)}, "
            f"rejected {report.get('rejected', 0)})"
        )
    unknown_ai = sum(
        1
        for i in digest.items
        for r in i.verdict.results
        if r.outcome == "unknown" and "AI" in r.seen
    )
    mode = digest.ai_model or "not used (rules only)"
    lines.append(f"AI: {mode}; AI answers missing for {unknown_ai} rule checks")
    lines += [HONESTY, DRY_RUN]
    if any(i.verdict.source in ("uk_fts", "uk_cf") for i in digest.items):
        lines.append(OGL)
    return lines


# --- HTML ----------------------------------------------------------------------------------------


def item_html(item: Item, now: datetime, tz: ZoneInfo = UK) -> list[str]:
    e = html.escape
    v = item.verdict
    forced = e(tier_reason(v))
    url = link(item)
    notice = f"<a href='{e(url, quote=True)}'>{e(url)}</a>" if url else "no plain web link"
    rows = [
        ("Score", f"{v.score} of 100 ({e(v.tier)}{forced})"),
        ("Buyer", e(plain(item.buyer) or "not stated")),
        ("Value", e(value(item))),
        ("Deadline", e(when(item, now, tz))),
        ("Notice", notice),
        ("Ref", f"<code>{e(plain(v.source_ref))}</code>"),
    ]
    note = unverified_note(v.source, item.flags)
    if note:
        rows.insert(0, ("Source", f"<b>{e(note)}</b>; confirm every detail on the notice itself"))
    parts = [f"<h3>[{e(v.tier)}] {e(plain(item.title))}</h3><table>"]
    parts += [f"<tr><th align='left'>{k}</th><td>{val}</td></tr>" for k, val in rows]
    parts.append("</table><p><b>Why</b></p><ul>")
    parts += [f"<li>{e(r)}</li>" for r in reasons(item)] or ["<li>no rule gave points</li>"]
    parts.append("</ul>")
    evidence = quotes(item)
    if evidence:
        parts.append("<p><b>Quoted from the notice</b></p><ul>")
        parts += [f"<li><q>{e(plain(q))}</q> ({e(label)})</li>" for label, q in evidence]
        parts.append("</ul>")
    if item.needs_human:
        parts.append("<ul>" + "".join(f"<li>Check: {e(plain(w))}</li>"
                                      for w in item.needs_human) + "</ul>")  # fmt: skip
    return parts


def render_html(digest: Digest, tz: ZoneInfo = UK) -> str:
    """The same content as the text digest, every value escaped (notice text is untrusted)."""
    now = digest.created_at
    e = html.escape
    c = digest.counts
    rs = digest.ruleset
    parts = [
        "<!doctype html><html lang='en-GB'><head><meta charset='utf-8'>",
        f"<title>BidDue digest {now.astimezone(tz):%Y-%m-%d}</title></head>",
        "<body style='font-family:system-ui,sans-serif;max-width:760px;margin:auto;padding:16px'>",
        f"<h1>BidDue digest, {now.astimezone(tz):%a %d %b %Y %H:%M %Z}</h1>",
        f"<p>Rules: <b>{e(rs.name)}</b> v{rs.version} <code>{rs.sha256[:12]}</code></p>",
        f"<p><b>{c['new']} new, {c['changed']} changed.</b> "
        + ", ".join(f"{e(t.name)} {c[t.name]}" for t in rs.tiers)
        + "</p>",
    ]
    for index, tier in enumerate(rs.tiers[:-1]):
        chosen = digest.tier(tier.name)
        label = f"{e(tier.name)} (score {score_range(rs, index)})"
        parts.append(f"<h2>{label}: {len(chosen)}</h2>")
        if not chosen:
            parts.append("<p>Nothing in this tier.</p>")
        for item in chosen:
            parts += item_html(item, now, tz)
    if digest.changed:
        parts.append("<h2>Changed since the last digest</h2><ul>")
        parts += [f"<li>{e(plain(i.title))} (v{i.version}): {e(', '.join(i.changed_fields))}</li>"
                  for i in digest.changed]  # fmt: skip
        parts.append("</ul>")
    skipped = digest.skipped_reasons
    low = rs.tiers[-1].name
    parts.append(f"<h2>{e(low)}: {sum(skipped.values())} skipped by your rules</h2><ul>")
    parts += [f"<li>{n} x {e(reason)}</li>" for reason, n in skipped.most_common()]
    parts.append("</ul><hr>")
    parts += [f"<p><small>{e(line)}</small></p>" for line in _footer(digest, tz)]
    parts.append("</body></html>")
    return "\n".join(parts)


def write_digest(store: SqliteStore, digest: Digest, out_dir: Path, tz: ZoneInfo = UK) -> Path:
    """Writes digest-<date>.txt and .html; returns the .txt path. Nothing is sent."""
    out_dir.mkdir(parents=True, exist_ok=True)
    stem = f"digest-{digest.created_at.astimezone(tz):%Y-%m-%d-%H%M}"
    text = out_dir / f"{stem}.txt"
    text.write_text(render_text(digest, tz), encoding="utf-8")
    (out_dir / f"{stem}.html").write_text(render_html(digest, tz), encoding="utf-8")
    store.record_digest(digest.created_at, str(text), digest.counts)
    return text


# --- same-day T1 alerts ------------------------------------------------------------------------


def pending_alerts(
    store: SqliteStore, ruleset: Ruleset, now: datetime, judge: Judge | None = None
) -> list[Item]:
    """Top-tier items not yet alerted at their current version. An amendment re-alerts."""
    top = ruleset.tiers[0].name
    items = collect(store, ruleset, now, since=None, judge=judge)
    return [
        i
        for i in items
        if i.verdict.tier == top
        and not store.alerted(i.verdict.source, i.verdict.source_ref, i.version)
        and (i.deadline_at is None or i.deadline_at > now)
    ]


def alert_text(item: Item, now: datetime, tz: ZoneInfo = UK) -> str:
    v = item.verdict
    kind = "Amended" if item.version > 1 else "New"
    unverified = " (UNVERIFIED SOURCE)" if unverified_note(v.source, item.flags) else ""
    head = f"{kind} {v.tier} today{unverified}: {plain(item.title)}"
    return "\n".join([head, "", *item_text(item, now, tz), "", HONESTY, DRY_RUN, ""])


def write_alerts(
    store: SqliteStore, items: list[Item], now: datetime, out_dir: Path, tz: ZoneInfo = UK
) -> list[Path]:
    """One text file per top-tier item per version. Nothing is sent."""
    out_dir.mkdir(parents=True, exist_ok=True)
    paths = []
    for i in items:
        v = i.verdict
        safe_ref = "".join(ch if ch.isalnum() or ch in "-_" else "_" for ch in v.source_ref)
        path = out_dir / f"alert-{v.tier}-{safe_ref}-v{i.version}.txt"
        path.write_text(alert_text(i, now, tz), encoding="utf-8")
        store.record_alert(v.source, v.source_ref, i.version, v.tier, now)
        paths.append(path)
    return paths
