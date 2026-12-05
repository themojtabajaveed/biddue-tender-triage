"""US opportunity alert emails (the client's Gmail) as a BidDue source.

One alert email can list many opportunities. Each email is kept whole as a RawDocument (for
replay after a parser fix), and each opportunity in it becomes a RawRelease keyed by the
normalised solicitation number, so the same solicitation reported by GovTribe, BidSpeed and
eBuy lands on one record. Mailbox access (Gmail API or IMAP with the client's own credentials)
plugs in behind `Mailbox` later; today the mailbox is a folder of .eml files.

Alert formats are GUESSES (see email_formats.py) until checked against real samples.
"""

from __future__ import annotations

import email
import email.header
import email.policy
import hashlib
import re
from collections.abc import Iterable, Iterator
from datetime import UTC, datetime
from email.message import Message
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Protocol

from biddue.models import Classification, Opportunity, RawDocument, RawRelease
from biddue.sources.base import Rejected
from biddue.sources.email_formats import (
    EASTERN,
    FORMATS,
    AlertFormat,
    detect_format,
    message_text,
    normalise_solicitation,
    parse_revision,
    parse_set_asides,
    parse_us_deadline,
)

SOURCE = "us_email_alerts"
AWARD_TYPES = re.compile(r"\baward", re.I)
CANCEL_TYPES = re.compile(r"\bcancel", re.I)


class Mailbox(Protocol):
    def messages(self) -> Iterable[bytes]: ...


class EmlDirectory:
    """Every *.eml file in a folder, as raw bytes."""

    def __init__(self, path: Path | str) -> None:
        self.path = Path(path)

    def messages(self) -> Iterator[bytes]:
        for file in sorted(self.path.glob("*.eml")):
            yield file.read_bytes()


class EmailAlerts:
    name = SOURCE

    def __init__(self, mailbox: Mailbox, formats: tuple[AlertFormat, ...] = FORMATS) -> None:
        self.mailbox = mailbox
        self.formats = formats

    def fetch(
        self, window_from: datetime, window_to: datetime
    ) -> Iterator[RawDocument | RawRelease | Rejected]:
        parsed = []
        for content in self.mailbox.messages():
            msg = email.message_from_bytes(content, policy=email.policy.compat32)
            doc_id = _message_id(msg, content)
            received = _email_date(msg)
            if received is not None and not (window_from <= received < window_to):
                continue
            parsed.append((received, doc_id, msg, content))
        # Oldest first, so "later email from the same reporter" means what it says.
        parsed.sort(key=lambda p: (p[0] or datetime.max.replace(tzinfo=UTC), p[1]))

        for received, doc_id, msg, content in parsed:
            yield RawDocument(SOURCE, doc_id, received, content)
            summary = {"message_id": doc_id, "from": _header(msg, "From"),
                       "subject": _header(msg, "Subject")}  # fmt: skip
            if received is None:
                yield Rejected(SOURCE, "no usable Date header", summary)
                continue
            try:
                text = message_text(msg)
                fmt = detect_format(summary["from"], text, self.formats)
                records = fmt.parse(text, summary["subject"]) if fmt else []
            except Exception as err:  # one strange email must not stop the run
                yield Rejected(SOURCE, f"could not read email: {err!r}", summary)
                continue
            if fmt is None:
                yield Rejected(SOURCE, "unknown alert format", summary)
                continue
            if not records:
                yield Rejected(SOURCE, f"{fmt.name}: no opportunities found", summary)
                continue
            for index, fields in enumerate(records):
                yield _release(fmt, fields, index, received, summary)

    def normalise(self, raw: RawRelease) -> Opportunity | None:
        return normalise_alert(raw)


def _release(
    fmt: AlertFormat, fields: dict[str, str], index: int, received: datetime, summary: dict
) -> RawRelease | Rejected:
    payload = {
        "format": fmt.name,
        "message_id": summary["message_id"],
        "subject": summary["subject"],
        "email_date": received.isoformat(),
        "index": index,
        "fields": fields,
    }
    if not fields.get("title") and not normalise_solicitation(fields.get("solicitation")):
        return Rejected(SOURCE, f"{fmt.name}: record has neither title nor solicitation", payload)
    notice_type = fields.get("notice_type") or fmt.default_notice_type
    return RawRelease(
        source=SOURCE,
        release_id=f"{summary['message_id']}#{index}",
        source_ref=opportunity_key(fields)[0],
        release_date=received,
        tags=(notice_type,),
        payload=payload,
    )


def opportunity_key(fields: dict[str, str]) -> tuple[str, list[str]]:
    """Normalised solicitation number, or a fingerprint flagged for a human to check."""
    key = normalise_solicitation(fields.get("solicitation"))
    if key:
        return key, []
    deadline, _ = parse_us_deadline(fields.get("due"))
    basis = "|".join(
        [
            _squash(fields.get("agency")),
            _squash(fields.get("title")),
            # the US calendar day, so a late-evening deadline keeps its own date
            deadline.astimezone(EASTERN).date().isoformat() if deadline else "nodate",
        ]
    )
    flags = ["check_no_solicitation_number"]
    if fields.get("solicitation"):
        flags.append("solicitation_unusable")
    return "FP-" + hashlib.sha256(basis.encode()).hexdigest()[:16].upper(), flags


def normalise_alert(raw: RawRelease) -> Opportunity | None:
    payload = raw.payload
    fields: dict[str, str] = payload["fields"]
    notice_type = raw.tags[0] if raw.tags else "solicitation"
    if AWARD_TYPES.search(notice_type):
        return None  # awards are kept raw for the replay harness, not alerted on

    key, flags = opportunity_key(fields)
    title = fields.get("title") or None
    if not title:
        flags.append("title_missing")
    deadline_at, deadline_flags = parse_us_deadline(fields.get("due"))
    eligibility, set_aside_flags = parse_set_asides(fields.get("set_aside"))
    classifications, class_flags = _classifications(fields)
    subject = payload.get("subject") or ""
    single = payload["format"] == "ebuy"  # GUESS: eBuy states revision and status in subject
    revision = parse_revision(fields.get("notice_type"), fields.get("solicitation"),
                              subject if single else None)  # fmt: skip
    cancelled = CANCEL_TYPES.search(notice_type) or (single and CANCEL_TYPES.search(subject))

    return Opportunity(
        source=SOURCE,
        source_ref=key,
        release_id=raw.release_id,
        release_date=raw.release_date,
        notice_type=notice_type,
        title=title,
        description=fields.get("description"),
        buyer_name=fields.get("agency") or None,
        country="US",
        classifications=classifications,
        eligibility=eligibility,
        deadline_at=deadline_at,
        deadline_raw=fields.get("due"),
        url=fields.get("link"),
        status="cancelled" if cancelled else "open",
        quality_flags=flags + deadline_flags + set_aside_flags + class_flags + ["value_missing"],
        revision=revision if revision is not None else (0 if single else None),
        origin=payload["format"],
    )


def _classifications(fields: dict[str, str]) -> tuple[list[Classification], list[str]]:
    found: list[Classification] = []
    flags: list[str] = []
    naics = fields.get("naics")
    if naics is not None:
        codes = re.findall(r"(?<!\d)\d{6}(?!\d)", naics)
        found += [Classification("NAICS", c) for c in codes]
        if not codes:
            flags.append("naics_invalid")
    psc = fields.get("psc")
    if psc and re.fullmatch(r"[A-Z0-9]{4}", psc.strip().split()[0].upper()):
        found.append(Classification("PSC", psc.strip().split()[0].upper()))
    sin = fields.get("sin")
    if sin:
        found.append(Classification("GSA_SIN", sin.strip().split()[0].upper()))
    return found, flags


def _message_id(msg: Message, content: bytes) -> str:
    message_id = (_header(msg, "Message-ID") or "").strip().strip("<>")
    return message_id or "sha256:" + hashlib.sha256(content).hexdigest()[:32]


def _email_date(msg: Message) -> datetime | None:
    value = _header(msg, "Date")
    if not value:
        return None
    try:
        moment = parsedate_to_datetime(value)
    except (TypeError, ValueError, IndexError):
        return None
    return (moment if moment.tzinfo else moment.replace(tzinfo=UTC)).astimezone(UTC)


def _header(msg: Message, name: str) -> str:
    value = msg.get(name)
    if value is None:
        return ""
    try:
        return str(email.header.make_header(email.header.decode_header(str(value)))).strip()
    except (LookupError, UnicodeError, ValueError):  # unknown charset or broken encoding
        return str(value).strip()


def _squash(value: str | None) -> str:
    return re.sub(r"[^a-z0-9]+", " ", (value or "").lower()).strip()
