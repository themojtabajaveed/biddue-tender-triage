"""Parsers for government opportunity alert emails.

EVERY FORMAT HERE IS A GUESS. The layouts, labels, sender tokens and date styles below were
invented to be plausible for GovTribe-, BidSpeed- and GSA eBuy-style alerts. They are not
copied from real emails and must be replaced or confirmed with the client's real (redacted)
samples. Keep each guess marked GUESS until it is checked.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from email.message import Message
from html.parser import HTMLParser
from zoneinfo import ZoneInfo

# --- message text ---------------------------------------------------------------------------


class _TextExtractor(HTMLParser):
    """Visible text only. Script/style content is dropped; entities are decoded; table cells
    become `label<TAB>value`; headings become `## title`; links keep their URL as `<url>`."""

    BLOCK = {"p", "div", "br", "li", "ul", "ol", "table", "section", "tbody", "thead"}
    SKIP = {"script", "style", "head", "title"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.out: list[str] = []
        self.skip_depth = 0
        self.href: str | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in self.SKIP:
            self.skip_depth += 1
        elif tag in {"h1", "h2", "h3", "h4"}:
            self.out.append("\n## ")
        elif tag == "tr" or tag in self.BLOCK:
            self.out.append("\n")
        elif tag == "td" or tag == "th":
            self.out.append("\t")
        elif tag == "hr":
            self.out.append("\n---\n")
        elif tag == "a":
            href = dict(attrs).get("href") or ""
            self.href = href if href.startswith(("http://", "https://")) else None

    def handle_endtag(self, tag: str) -> None:
        if tag in self.SKIP:
            self.skip_depth = max(0, self.skip_depth - 1)
        elif tag in {"h1", "h2", "h3", "h4", "tr"} or tag in self.BLOCK:
            self.out.append("\n")
        elif tag == "a" and self.href:
            self.out.append(f" <{self.href}>")
            self.href = None

    def handle_data(self, data: str) -> None:
        if not self.skip_depth:
            self.out.append(data)


def html_to_text(html: str) -> str:
    parser = _TextExtractor()
    parser.feed(html)
    parser.close()
    lines = []
    for line in "".join(parser.out).splitlines():
        # tidy whitespace but keep the first TAB that separates a table label from its value
        cells = [re.sub(r"\s+", " ", c).strip() for c in line.split("\t")]
        cells = [c for c in cells if c]
        lines.append("\t".join(cells))
    return "\n".join(lines)


def message_text(msg: Message) -> str:
    """Prefer text/plain; fall back to HTML converted to visible text."""
    plain, html = None, None
    for part in msg.walk() if msg.is_multipart() else [msg]:
        if part.get_content_maintype() != "text" or part.get_filename():
            continue
        payload = part.get_payload(decode=True) or b""
        try:
            text = payload.decode(part.get_content_charset() or "utf-8", errors="replace")
        except LookupError:  # unknown charset: keep going rather than lose the email
            text = payload.decode("utf-8", errors="replace")
        if part.get_content_subtype() == "plain" and plain is None:
            plain = text
        elif part.get_content_subtype() == "html" and html is None:
            html = text
    if plain is not None:
        return plain.replace("\r\n", "\n")
    return html_to_text(html) if html is not None else ""


# --- labelled-block parsing -----------------------------------------------------------------

# GUESS: label wording per provider. Keys are labels lower-cased with non-alphanumerics removed.
LABELS = {
    "solicitation": "solicitation",
    "solicitation#": "solicitation",
    "solicitationnumber": "solicitation",
    "solicitationno": "solicitation",
    "noticeid": "solicitation",
    "rfqid": "solicitation",
    "title": "title",
    "rfqtitle": "title",
    "agency": "agency",
    "department": "agency",
    "issuingagency": "agency",
    "buyeragency": "agency",
    "naics": "naics",
    "naicscode": "naics",
    "psc": "psc",
    "category": "sin",
    "sin": "sin",
    "setaside": "set_aside",
    "setasidetype": "set_aside",
    "duedate": "due",
    "responsedate": "due",
    "responsedeadline": "due",
    "closedate": "due",
    "offersdue": "due",
    "noticetype": "notice_type",
    "type": "notice_type",
    "link": "link",
    "url": "link",
    "description": "description",
    "summary": "description",
}
LABEL_LINE = re.compile(r"^\s*([A-Za-z][A-Za-z0-9 #./()&-]{0,40}?)\s*(?::|\t)\s*(.*)$")
SEPARATOR = re.compile(r"^\s*[-=_*]{3,}\s*$")
URL_SUFFIX = re.compile(r"\s*<(https?://[^>]+)>\s*$")


def label_key(label: str) -> str | None:
    return LABELS.get(re.sub(r"[^a-z0-9#]", "", label.lower()))


def parse_fields(lines: list[str]) -> dict[str, str]:
    fields: dict[str, str] = {}
    last: str | None = None
    for line in lines:
        if not line.strip():
            last = None  # a blank line ends a multi-line description
            continue
        for piece in re.split(r"\s+\|\s+", line):  # GUESS: BidSpeed packs fields with " | "
            match = LABEL_LINE.match(piece)
            key = label_key(match[1]) if match else None
            if key and match:
                value = match[2].strip()
                if key == "title":
                    value, link = _split_url(value)
                    if link and "link" not in fields:
                        fields["link"] = link
                fields.setdefault(key, value)
                last = key
            elif last == "description" and piece.strip():
                fields["description"] += "\n" + piece.strip()
    return fields


def _split_url(value: str) -> tuple[str, str | None]:
    match = URL_SUFFIX.search(value)
    if not match:
        return value, None
    return value[: match.start()].strip(), match[1]


@dataclass(frozen=True)
class AlertFormat:
    name: str  # also the `origin` of every record it yields
    sender_tokens: tuple[str, ...]  # GUESS: matched against the From header (or forwarded From)
    split: Callable[[str, str], list[list[str]]]  # (text, subject) -> record blocks
    default_notice_type: str

    def parse(self, text: str, subject: str) -> list[dict[str, str]]:
        records = []
        for block in self.split(text, subject):
            fields = parse_fields(block)
            # A lone heading ("New opportunities for you") is layout, not a record.
            if len(fields) >= 2:
                fields["_block"] = "\n".join(block).strip()
                records.append(fields)
        return records


def _split_on(start: re.Pattern[str], first_line_is_title: bool) -> Callable[[str, str], list]:
    def split(text: str, subject: str) -> list[list[str]]:
        blocks: list[list[str]] = []
        current: list[str] | None = None
        for line in text.splitlines():
            match = start.match(line)
            if match:
                current = []
                blocks.append(current)
                rest = line[match.end() :].strip()
                if rest:
                    current.append(f"Title: {rest}" if first_line_is_title else rest)
            elif SEPARATOR.match(line):
                current = None
            elif current is not None:
                current.append(line)
        return blocks

    return split


def _whole_body(text: str, subject: str) -> list[list[str]]:
    return [text.splitlines()]


GOVTRIBE = AlertFormat(  # GUESS: HTML digest, one heading + label table per opportunity
    name="govtribe",
    sender_tokens=("govtribe",),
    split=_split_on(re.compile(r"^##\s+"), first_line_is_title=True),
    default_notice_type="solicitation",
)
BIDSPEED = AlertFormat(  # GUESS: plain-text digest, numbered "1) LABEL: value" blocks
    name="bidspeed",
    sender_tokens=("bidspeed",),
    split=_split_on(re.compile(r"^\s*\d+\)\s+"), first_line_is_title=False),
    default_notice_type="solicitation",
)
EBUY = AlertFormat(  # GUESS: one RFQ per email, revision and status in the subject line
    name="ebuy",
    sender_tokens=("ebuy",),
    split=_whole_body,
    default_notice_type="rfq",
)
FORMATS = (GOVTRIBE, BIDSPEED, EBUY)

FORWARDED_FROM = re.compile(r"^\s*From:\s*(.+)$", re.MULTILINE)


def detect_format(sender: str, text: str, formats=FORMATS) -> AlertFormat | None:
    """Match the sender; for a forwarded alert, the original From line in the body."""
    candidates = [sender]
    if "forwarded message" in text.lower():
        candidates += FORWARDED_FROM.findall(text[:3000])
    for candidate in candidates:
        lowered = candidate.lower()
        for fmt in formats:
            if any(token in lowered for token in fmt.sender_tokens):
                return fmt
    return None


# --- field normalisation --------------------------------------------------------------------

DASHES = re.compile(r"[\s\-‐-―−]+")
REVISION = re.compile(r"\b(?:amendment|amd|mod(?:ification)?)\s*(?:no\.?|#)?\s*0*(\d+)", re.I)
PLACEHOLDERS = {"NA", "N/A", "TBD", "NONE", "NOTPROVIDED", "UNKNOWN", "PENDING"}


def normalise_solicitation(raw: str | None) -> str | None:
    """Uppercase, spaces and dashes removed (Unicode dashes too). Strips a trailing amendment
    phrase. Returns None for placeholders or anything too short to be an identifier."""
    if not raw:
        return None
    text = REVISION.split(raw)[0] if REVISION.search(raw) else raw
    key = DASHES.sub("", text.upper()).strip(".,;:#")
    if key in PLACEHOLDERS or len(key) < 5 or not re.search(r"\d", key):
        return None
    if not re.fullmatch(r"[A-Z0-9./_()]+", key):
        return None
    return key


def parse_revision(*texts: str | None) -> int | None:
    for text in texts:
        if text:
            match = REVISION.search(text)
            if match:
                return int(match[1])
    return None


# GUESS: which set-aside wordings the providers use.
SET_ASIDES = {
    "totalsmallbusiness": "SB",
    "totalsmallbusinesssetaside": "SB",
    "smallbusiness": "SB",
    "smallbusinesssetaside": "SB",
    "sba": "SB",
    "partialsmallbusiness": "SB_PARTIAL",
    "8a": "8(a)",
    "8asetaside": "8(a)",
    "8asolesource": "8(a)",
    "sdvosb": "SDVOSB",
    "sdvosbc": "SDVOSB",
    "servicedisabledveteranownedsmallbusiness": "SDVOSB",
    "vosb": "VOSB",
    "wosb": "WOSB",
    "womenownedsmallbusiness": "WOSB",
    "edwosb": "EDWOSB",
    "hubzone": "HUBZONE",
    "hubzonesetaside": "HUBZONE",
}
NO_SET_ASIDE = {"", "none", "na", "unrestricted", "fullandopen", "notapplicable"}


def parse_set_asides(raw: str | None) -> tuple[list[str], list[str]]:
    if raw is None:
        return [], []
    found, flags = [], []
    for part in re.split(r"[,;/]| and ", raw):
        key = re.sub(r"[^a-z0-9]", "", part.lower())
        if key in NO_SET_ASIDE:
            continue
        label = SET_ASIDES.get(key)
        if label and label not in found:
            found.append(label)
        elif not label:
            flags.append("set_aside_unmapped")
    return found, sorted(set(flags))


# --- US deadlines ---------------------------------------------------------------------------

EASTERN = ZoneInfo("America/New_York")
ZONES = {  # GUESS: "EST" in an alert means New York wall time, not a fixed UTC-5 offset
    "et": EASTERN,
    "est": EASTERN,
    "edt": EASTERN,
    "eastern": EASTERN,
    "easterntime": EASTERN,
    "ct": ZoneInfo("America/Chicago"),
    "cst": ZoneInfo("America/Chicago"),
    "cdt": ZoneInfo("America/Chicago"),
    "central": ZoneInfo("America/Chicago"),
    "mt": ZoneInfo("America/Denver"),
    "mst": ZoneInfo("America/Denver"),
    "mdt": ZoneInfo("America/Denver"),
    "mountain": ZoneInfo("America/Denver"),
    "pt": ZoneInfo("America/Los_Angeles"),
    "pst": ZoneInfo("America/Los_Angeles"),
    "pdt": ZoneInfo("America/Los_Angeles"),
    "pacific": ZoneInfo("America/Los_Angeles"),
}
ZONE_SUFFIX = re.compile(
    r"\s+(ET|EST|EDT|Eastern(?:\s+Time)?|CT|CST|CDT|Central|MT|MST|MDT|Mountain|PT|PST|PDT|Pacific)"
    r"\.?\s*$",
    re.I,
)
DATETIME_FORMATS = (
    "%m/%d/%Y %I:%M %p",
    "%m/%d/%Y %I %p",
    "%b %d, %Y %I:%M %p",
    "%B %d, %Y %I:%M %p",
    "%Y-%m-%d %H:%M",
    "%m/%d/%Y %H:%M",
)
DATE_FORMATS = ("%m/%d/%Y", "%b %d, %Y", "%B %d, %Y", "%Y-%m-%d")


def parse_us_deadline(raw: str | None) -> tuple[datetime | None, list[str]]:
    """US alert deadline to UTC. Never guesses silently:
    no zone -> Eastern, flagged; date only -> start of that Eastern day, flagged (errs early)."""
    if raw is None or not raw.strip():
        return None, ["deadline_missing"]
    text = re.sub(r"\s+", " ", raw.strip())
    flags: list[str] = []
    zone_match = ZONE_SUFFIX.search(text)
    if zone_match:
        zone = ZONES[re.sub(r"\s", "", zone_match[1].lower())]
        text = text[: zone_match.start()]
    else:
        zone = EASTERN
    text = text.upper().replace("A.M.", "AM").replace("P.M.", "PM")
    for fmt in DATETIME_FORMATS:
        try:
            moment = datetime.strptime(text, fmt)
        except ValueError:
            continue
        if not zone_match:
            flags.append("deadline_tz_assumed_et")
        return moment.replace(tzinfo=zone).astimezone(UTC), flags
    for fmt in DATE_FORMATS:
        try:
            day = datetime.strptime(text, fmt)
        except ValueError:
            continue
        return day.replace(tzinfo=zone).astimezone(UTC), ["deadline_time_missing"]
    return None, ["deadline_unparseable"]
