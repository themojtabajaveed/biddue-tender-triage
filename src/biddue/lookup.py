"""Key a buyer's past bid / no-bid picks by whatever number they kept.

A pick is always keyed by the OCID (the procurement), never by a notice number: one OCID holds
the tender, its corrigenda and its award notices, and only the OCID survives all of them. The
number the buyer typed is kept as `input_ref` for audit.

Local only: this resolves against what ingest has already stored. A notice outside every
ingested window is reported (`tender_not_stored`, `not_found`), never guessed.
"""

from __future__ import annotations

import csv
import io
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from biddue.refs import Ref, parse_ref
from biddue.replay import DECISIONS, SPLITS, LabelError, read_label_lines
from biddue.sources.uk_cf import release_identifiers as cf_release_identifiers
from biddue.sources.uk_fts import release_identifiers
from biddue.store import SqliteStore

# Sources whose raw releases carry identifiers worth indexing.
EXTRACTORS = {"uk_fts": release_identifiers, "uk_cf": cf_release_identifiers}
TENDER_STAGES = ("tender", "tenderUpdate", "tenderAmendment", "tenderCancellation")
# What the input named, when it was not the tender notice itself.
NAMED = {
    "tenderUpdate": "named_corrigendum",
    "tenderAmendment": "named_corrigendum",
    "tenderCancellation": "named_cancellation",
    "award": "named_award_notice",
    "contract": "named_contract_notice",
    "planning": "named_planning_notice",
}
LABEL_COLUMNS = ["source_ref", "decision", "split", "decided_at", "note"]
OUT_COLUMNS = [*LABEL_COLUMNS, "source", "input_ref", "resolution", "flags"]
STATUSES = (
    "found",  # a scoreable opportunity is stored for this OCID
    "tender_not_stored",  # only later notices (e.g. the award) are stored; ingest its window
    "no_tender_notice",  # a direct award: there never was a tender notice to score
    "ambiguous",  # more than one procurement matches; pick one by OCID
    "not_found",
    "invalid",
)


@dataclass
class Resolution:
    input: str
    status: str
    ref: Ref | None = None
    source: str | None = None
    ocid: str | None = None  # what a labels file keys on
    named_release: str | None = None  # the notice the input pointed at, when it named one
    named_stage: str | None = None
    releases: list[str] = field(default_factory=list)  # every stored notice, oldest first
    title: str | None = None
    buyer_name: str | None = None
    candidates: list[dict[str, Any]] = field(default_factory=list)
    flags: list[str] = field(default_factory=list)
    message: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def resolve(store: SqliteStore, text: str) -> Resolution:
    ref = parse_ref(text)
    if ref is None:
        return Resolution(text, "invalid", message="empty or a placeholder (N/A, TBD)")
    if ref.kind == "invalid":
        return Resolution(text, "invalid", ref, message=ref.note)
    flags = [f"note:{ref.note}"] if ref.note else []
    if ref.kind == "cf_notice":
        rows = [_id_row(i) for i in store.find_identifiers(ref.value, ("cf_notice",))]
        return _pick(store, ref, rows, flags)
    if ref.kind == "fts_notice":
        rows = store.find_release(ref.value)
        if not rows:  # a corrigendum may name the original notice in its documents
            rows = [_id_row(i) for i in store.find_identifiers(ref.value, ("tender_notice_doc",))]
        return _pick(store, ref, rows, flags, named=ref.value)
    if ref.kind == "ocid" and ref.source == "pcs":
        rows = [_id_row(i) for i in store.find_identifiers(ref.value.lower(), ("canonical",))]
        return _pick(store, ref, rows, [*flags, "syndicated_from_pcs"])
    if ref.kind == "ocid":
        pairs = store.refs_matching(ref.value)
        if pairs and pairs[0][1] != ref.value:
            flags.append("matched_ignoring_case")
        return _pick(store, ref, [{"source": s, "source_ref": r} for s, r in pairs], flags)
    # buyer_ref: the buyer's own reference, or another source's key (a US solicitation number)
    rows = [_id_row(i) for i in store.find_identifiers(ref.value, ("buyer_ref",))]
    if rows:
        return _pick(store, ref, rows, [*flags, "named_buyer_reference"])
    pairs = store.refs_matching(ref.value) or store.refs_matching(ref.text.strip())
    return _pick(store, ref, [{"source": s, "source_ref": r} for s, r in pairs], flags)


def _id_row(identifier) -> dict[str, Any]:
    return {"source": identifier.source, "source_ref": identifier.source_ref}


def _pick(store, ref: Ref, rows: list[dict], flags: list[str], named: str | None = None):
    pairs = sorted({(r["source"], r["source_ref"]) for r in rows})
    if not pairs:
        return Resolution(ref.text, "not_found", ref, flags=flags, message=_not_found(ref))
    if len(pairs) > 1:
        candidates = [_candidate(store, s, r) for s, r in pairs]
        return Resolution(
            ref.text, "ambiguous", ref, candidates=candidates, flags=flags,
            message=f"{len(pairs)} procurements match; use one of their OCIDs",
        )  # fmt: skip
    return describe(store, ref, *pairs[0], flags=flags, named=named)


def _not_found(ref: Ref) -> str:
    if ref.kind == "fts_notice":
        return "not in the store; ingest the window it was published in"
    if ref.kind == "cf_notice" or ref.source == "uk_cf":
        return "not in the store; ingest Contracts Finder (--source uk_cf) for its window"
    if ref.kind == "buyer_ref" or ref.source == "pcs":
        return "no stored notice carries this reference (run `biddue reindex` on an older store)"
    return "not in the store"


def _candidate(store, source: str, source_ref: str) -> dict[str, Any]:
    row = store.get_opportunity(source, source_ref)
    title = row["title"] if row else _payload_title(store.releases_for(source, source_ref))
    return {"source": source, "ocid": source_ref, "title": title}


def describe(store, ref, source, ocid, flags=(), named=None) -> Resolution:
    releases = store.releases_for(source, ocid)
    flags = list(flags)
    out = Resolution(ref.text, "found", ref, source, ocid, named, flags=flags)
    out.releases = [r["release_id"] for r in releases]
    named_row = next((r for r in releases if r["release_id"] == named), None)
    if named_row:
        out.named_stage = _stage(named_row["tags"])
        if out.named_stage in NAMED:
            flags.append(NAMED[out.named_stage])
    if releases:
        basis = ((releases[-1]["payload"].get("tender") or {}).get("legalBasis") or {}).get("id")
        regime = {"2023/54": "pa2023", "32014L0024": "pcr2015"}.get(str(basis))
        if regime:
            flags.append(f"regime:{regime}")
    row = store.get_opportunity(source, ocid)
    if row:
        out.title, out.buyer_name = row["title"], row["buyer_name"]
        tender_stages = [r for r in releases if _stage(r["tags"]) in TENDER_STAGES]
        if tender_stages and all(_stage(r["tags"]) == "tenderUpdate" for r in tender_stages):
            flags.append("partial_update_without_original")
            out.message = "only a corrigendum is stored; some fields may be missing"
        return out
    if not releases:
        out.status, out.message = "not_found", "not in the store"
        return out
    latest = releases[-1]["payload"]
    tender = latest.get("tender") if isinstance(latest.get("tender"), dict) else {}
    out.title = _payload_title(releases)
    out.buyer_name = (latest.get("buyer") or {}).get("name")
    details = str(tender.get("procurementMethodDetails") or "").lower()
    if tender.get("procurementMethod") == "direct" or "without competition" in details:
        flags.append("direct_award")
        out.status = "no_tender_notice"
        out.message = "a direct award: there was no tender notice to bid on"
    else:
        out.status = "tender_not_stored"
        out.message = "only later notices are stored; ingest the window the tender was published"
    return out


def _stage(tags: list[str]) -> str | None:
    """Most specific stage first, as the FTS adapter types releases."""
    for stage in (*TENDER_STAGES[::-1], "award", "contract", "planning"):
        if stage in tags:
            return stage
    return tags[0] if tags else None


def _payload_title(releases: list[dict]) -> str | None:
    for r in reversed(releases):
        tender = r.get("payload", {}).get("tender") or {}
        if isinstance(tender, dict) and tender.get("title"):
            return str(tender["title"])
    return None


# --- reindex and find ---------------------------------------------------------------------------


def reindex(store: SqliteStore) -> int:
    """Rebuild the identifiers table from every stored raw release. No network."""
    store.clear_identifiers()
    count = 0
    for raw in store.iter_raw():
        extract = EXTRACTORS.get(raw.source)
        if extract is None:
            continue
        found = extract(raw)
        store.add_identifiers(found)
        count += len(found)
    store.commit()
    return count


def find(store: SqliteStore, words: str, buyer: str | None = None) -> list[dict[str, Any]]:
    """Stored opportunities whose title (and buyer, if given) contain every word. A list of
    candidates for a person to choose from; nothing is written."""
    wanted = [w.casefold() for w in words.split()]
    out = []
    for opp in store.opportunities():
        title = (opp.title or "").casefold()
        if not all(w in title for w in wanted):
            continue
        if buyer and buyer.casefold() not in (opp.buyer_name or "").casefold():
            continue
        out.append(
            {"source": opp.source, "ocid": opp.source_ref, "notice": opp.release_id,
             "title": opp.title, "buyer_name": opp.buyer_name}
        )  # fmt: skip
    return out


# --- labels files ----------------------------------------------------------------------------


def resolve_labels(store: SqliteStore, path: Path, out: Path) -> list[Resolution]:
    """Read past picks keyed by any reference (column `ref`, or `source_ref`), write a labels
    file keyed by OCID that `biddue replay` reads as it is. Unresolved picks are written as
    `# UNRESOLVED` comment lines, so they can never be scored by mistake."""
    reader = csv.DictReader(read_label_lines(path))
    columns = set(reader.fieldnames or [])
    key = "ref" if "ref" in columns else "source_ref" if "source_ref" in columns else None
    if key is None or "decision" not in columns:
        raise LabelError(f"{path}: needs the columns ref (or source_ref) and decision")
    kept: dict[tuple[str, str], dict[str, str]] = {}
    unresolved: list[str] = []
    results = []
    for number, row in enumerate(reader, start=2):
        decision = (row.get("decision") or "").strip().lower()
        split = (row.get("split") or "").strip().lower()
        if decision not in DECISIONS:
            raise LabelError(f"{path} row {number}: decision must be bid or no_bid")
        if split not in SPLITS:
            raise LabelError(f"{path} row {number}: split must be tune, holdout or empty")
        when = (row.get("decided_at") or "").strip()
        if when:
            try:
                datetime.fromisoformat(when)
            except ValueError as err:
                raise LabelError(f"{path} row {number}: bad decided_at {when!r}") from err
        text = (row.get(key) or "").strip()
        result = resolve(store, text)
        results.append(result)
        if result.status != "found":
            original = _csv_line([row.get(c) or "" for c in reader.fieldnames or []])
            unresolved.append(f"# UNRESOLVED {result.status}: {original}")
            continue
        label = {
            "source_ref": result.ocid, "decision": decision, "split": split,
            "decided_at": when,
            "note": (row.get("note") or "").strip(), "source": result.source,
            "input_ref": text, "resolution": result.status, "flags": " ".join(result.flags),
        }  # fmt: skip
        pair = (result.source, result.ocid)
        if pair in kept:
            earlier = kept[pair]
            if earlier["decision"] != decision:
                raise LabelError(
                    f"{path} row {number}: {text} is the same procurement as "
                    f"{earlier['input_ref']} ({result.ocid}) but labelled {decision}, "
                    f"not {earlier['decision']}"
                )
            earlier["input_ref"] += f" + {text}"
            if "merged_duplicate" not in earlier["flags"]:
                earlier["flags"] = (earlier["flags"] + " merged_duplicate").strip()
            continue
        kept[pair] = label
    out.parent.mkdir(parents=True, exist_ok=True)
    buffer = io.StringIO()
    buffer.write(f"# Written by `biddue lookup --labels {path.name}`; keyed by OCID.\n")
    writer = csv.DictWriter(buffer, fieldnames=OUT_COLUMNS, lineterminator="\n")
    writer.writeheader()
    writer.writerows(kept.values())
    buffer.writelines(line + "\n" for line in unresolved)
    out.write_text(buffer.getvalue(), encoding="utf-8")
    return results


def _csv_line(values: list[str]) -> str:
    buffer = io.StringIO()
    csv.writer(buffer, lineterminator="").writerow(values)
    return buffer.getvalue().replace("\n", " ").replace("\r", " ")
