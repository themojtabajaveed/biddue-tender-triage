"""Turn whatever number a buyer kept for a past notice into one canonical key. Pure, no I/O.

Accepted (checked against recorded Find a Tender data unless marked):
  098747-2026, 98747/2026, "098747 - 2026"     Find a Tender notice number (the release id)
  2026/S 000-098747                            older FTS reference style (UNVERIFIED mapping)
  ocds-h6vhtk-078b5a                           an OCID (the procurement, across all its notices)
  https://www.find-tender.service.gov.uk/Notice/098747-2026
  a Public Contracts Scotland link or OCID     resolved through the syndicated copy on FTS
  a Contracts Finder GUID or link              recognised, not supported yet (no adapter)
  anything else with a digit in it             the buyer's own reference, e.g. "CCHA-0328"
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from urllib.parse import parse_qs, urlsplit

PLACEHOLDERS = {"", "NA", "N/A", "TBD", "TBC", "NONE", "UNKNOWN", "-", "?"}
DASHES = "\u2010\u2011\u2012\u2013\u2014\u2015\u2212"  # hyphens, dashes, minus
NOTICE = re.compile(r"(\d{1,6})\s*[-/]\s*(20\d{2})")
OLD_REFERENCE = re.compile(r"(20\d{2})\s*/\s*S\s*\d{1,3}\s*-\s*(\d{1,6})", re.I)
OCID = re.compile(r"ocds-([a-z0-9]{6})-([a-z0-9-]+)", re.I)
GUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.I)
BARE_FTS_SUFFIX = re.compile(r"[0-9a-f]{6}", re.I)
REFERENCE_CHARS = re.compile(r"[A-Za-z0-9 ./_#()-]{1,60}")  # what buyers' references use

# OCID publisher prefixes. h6vhtk and r6ebe6 are seen in recorded data; b5fd17 is UNVERIFIED.
OCID_SOURCES = {"h6vhtk": "uk_fts", "b5fd17": "uk_cf", "r6ebe6": "pcs"}
FTS_HOSTS = {"www.find-tender.service.gov.uk", "find-tender.service.gov.uk"}
CF_HOSTS = {"www.contractsfinder.service.gov.uk", "contractsfinder.service.gov.uk"}
PCS_HOSTS = {"www.publiccontractsscotland.gov.uk", "api.publiccontractsscotland.gov.uk"}


@dataclass(frozen=True)
class Ref:
    text: str  # exactly as typed
    kind: str  # fts_notice | ocid | buyer_ref | cf_notice | invalid
    value: str  # canonical key ("" for invalid)
    source: str | None = None  # uk_fts | uk_cf | pcs | None (any source)
    note: str = ""  # a hint for invalid input, or how the value was derived


def notice_key(text: str) -> str | None:
    """'98747/2026' -> '098747-2026'; None if it is not a notice number."""
    match = NOTICE.fullmatch(_plain(text))
    return f"{int(match[1]):06d}-{match[2]}" if match else None


def ocid_key(text: str) -> str | None:
    """Prefix lower-cased (it is case-insensitive); the rest kept as typed."""
    match = OCID.fullmatch(_plain(text))
    return f"ocds-{match[1].lower()}-{match[2]}" if match else None


def buyer_ref_key(text: str) -> str | None:
    """Upper case, letters and digits only: 'ccha 0328' and 'CCHA-0328' are one key.
    None for placeholders and for text with no digit (words are not a reference)."""
    plain = _plain(text)
    if not REFERENCE_CHARS.fullmatch(plain):
        return None
    key = re.sub(r"[^A-Z0-9]", "", plain.upper())
    if key in PLACEHOLDERS or len(key) < 3 or not re.search(r"\d", key):
        return None
    return key


def parse_ref(text: str | None) -> Ref | None:
    """None for empty or placeholder input ('N/A', 'TBD'); otherwise a Ref, possibly invalid."""
    raw = text or ""
    plain = _plain(raw)
    if plain.upper() in PLACEHOLDERS:
        return None
    if re.match(r"https?://", plain, re.I):
        return _from_url(raw, plain)
    if key := notice_key(plain):
        return Ref(raw, "fts_notice", key, "uk_fts")
    if match := OLD_REFERENCE.fullmatch(plain):
        key = f"{int(match[2]):06d}-{match[1]}"
        return Ref(raw, "fts_notice", key, "uk_fts", "converted from the YYYY/S style reference")
    if key := ocid_key(plain):
        return Ref(raw, "ocid", key, OCID_SOURCES.get(key.split("-")[1]))
    if GUID.fullmatch(plain):
        return Ref(raw, "cf_notice", plain.lower(), "uk_cf")
    if BARE_FTS_SUFFIX.fullmatch(plain) and not plain.isdigit():
        hint = f"did you mean ocds-h6vhtk-{plain.lower()}?"
        return Ref(raw, "invalid", "", None, f"part of an OCID only; {hint}")
    if key := buyer_ref_key(plain):
        return Ref(raw, "buyer_ref", key)
    return Ref(raw, "invalid", "", None, "not a notice number, OCID or reference")


def _from_url(raw: str, url: str) -> Ref:
    """Only the id is taken from a link; the link itself is never fetched."""
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    candidates = [p for p in parts.path.split("/") if p]
    candidates += [v for values in parse_qs(parts.query).values() for v in values]
    if host in FTS_HOSTS | PCS_HOSTS:
        for part in reversed(candidates):
            if key := ocid_key(part):
                return Ref(raw, "ocid", key, OCID_SOURCES.get(key.split("-")[1]))
        if host in FTS_HOSTS:
            for part in reversed(candidates):
                if key := notice_key(part):
                    return Ref(raw, "fts_notice", key, "uk_fts")
    if host in CF_HOSTS:
        for part in reversed(candidates):
            if GUID.fullmatch(part):
                return Ref(raw, "cf_notice", part.lower(), "uk_cf")
    return Ref(raw, "invalid", "", None, f"no notice number or OCID found in a link to {host}")


def _plain(text: str) -> str:
    for dash in DASHES:
        text = text.replace(dash, "-")
    return " ".join(text.split())
