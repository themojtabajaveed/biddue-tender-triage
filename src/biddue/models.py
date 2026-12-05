"""Source-neutral records. Every source adapter produces these, so UK and US notices
share one table and one scoring path."""

from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass, field
from datetime import datetime
from typing import Any

# Fields that define what a notice says. A change in any of them is a real update;
# release ids, URLs and fetch times are bookkeeping and stay out of the hash.
HASHED_FIELDS = (
    "title",
    "description",
    "buyer_name",
    "classifications",
    "eligibility",
    "regions",
    "value_min",
    "value_max",
    "currency",
    "deadline_at",
    "deadline_raw",
    "status",
    "revision",
)


# A source whose adapter has not been checked against the live service marks every item with
# this flag; every output that shows the item says so in plain words (see unverified_note).
UNVERIFIED_FLAG = "check_source_fields_unverified"
SOURCE_NAMES = {"uk_fts": "Find a Tender", "uk_cf": "Contracts Finder"}


def unverified_note(source: str, flags: list[str]) -> str | None:
    if UNVERIFIED_FLAG not in flags:
        return None
    name = SOURCE_NAMES.get(source, source)
    return f"UNVERIFIED SOURCE: {name} data, not yet checked against the live service"


@dataclass(frozen=True)
class Classification:
    scheme: str  # "CPV", later "NAICS", "PSC"
    code: str


@dataclass(frozen=True)
class RawRelease:
    """One record exactly as the source returned it."""

    source: str
    release_id: str
    source_ref: str  # stable id of the opportunity across releases (FTS: ocid)
    release_date: datetime | None
    tags: tuple[str, ...]
    payload: dict[str, Any]

    @property
    def payload_sha256(self) -> str:
        return sha256_json(self.payload)


@dataclass(frozen=True)
class RawDocument:
    """A whole source document (e.g. one alert email) that yields several records.
    Kept byte-for-byte so a parser fix can be replayed without re-fetching."""

    source: str
    doc_id: str
    received_at: datetime | None
    content: bytes


@dataclass(frozen=True)
class Identifier:
    """One way a person might refer to a notice: its notice number, its OCID, the buyer's own
    reference. Indexed so past picks can be keyed by whatever number the buyer kept."""

    source: str
    source_ref: str
    release_id: str
    scheme: str  # fts_notice | ocid | buyer_ref | canonical | tender_notice_doc
    value: str  # canonical form, as produced by biddue.lookup


@dataclass
class Opportunity:
    source: str
    source_ref: str
    release_id: str
    release_date: datetime | None
    notice_type: str
    title: str | None
    description: str | None
    buyer_name: str | None
    country: str | None
    regions: list[str] = field(default_factory=list)
    classifications: list[Classification] = field(default_factory=list)
    eligibility: list[str] = field(default_factory=list)
    value_min: float | None = None
    value_max: float | None = None
    currency: str | None = None
    deadline_at: datetime | None = None  # always UTC
    deadline_raw: str | None = None  # exactly as published
    url: str | None = None
    status: str | None = None
    quality_flags: list[str] = field(default_factory=list)
    # Amendment number when the source states one (0 = original). None = not stated.
    revision: int | None = None
    # Who reported it (e.g. "govtribe"). None for single-origin sources such as UK FTS.
    origin: str | None = None

    def hashed_view(self) -> dict[str, Any]:
        data = asdict(self)
        view = {k: data[k] for k in HASHED_FIELDS}
        view["deadline_at"] = self.deadline_at.isoformat() if self.deadline_at else None
        return view

    @property
    def content_hash(self) -> str:
        return sha256_json(self.hashed_view())


@dataclass
class RunReport:
    source: str
    window_from: datetime
    window_to: datetime
    requests_made: int = 0
    fetched: int = 0
    new: int = 0
    updated: int = 0
    unchanged: int = 0
    duplicates: int = 0
    conflicts: int = 0
    documents: int = 0
    raw_only: int = 0
    rejected: int = 0
    status: str = "ok"  # ok | partial | failed
    errors: list[str] = field(default_factory=list)

    def summary(self) -> str:
        return (
            f"[{self.source}] {self.status}: fetched {self.fetched}, new {self.new}, "
            f"updated {self.updated}, unchanged {self.unchanged}, "
            f"duplicates {self.duplicates}, conflicts {self.conflicts}, raw-only {self.raw_only}, "
            f"rejected {self.rejected}, documents {self.documents}, requests {self.requests_made}"
            + (f" | errors: {'; '.join(self.errors)}" if self.errors else "")
        )


def sha256_json(value: Any) -> str:
    blob = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()
