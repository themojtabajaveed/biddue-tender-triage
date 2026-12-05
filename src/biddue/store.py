"""SQLite store. Postgres comes later behind the same methods, tested by the same suite."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from dataclasses import asdict, replace
from datetime import datetime
from typing import Any

from biddue.models import (
    Classification,
    Identifier,
    Opportunity,
    RawDocument,
    RawRelease,
    RunReport,
    sha256_json,
)

# A disagreement between two reporters on one of these needs a human; on anything else
# (a truncated title, say) the first version stands.
MATERIAL_FIELDS = ("deadline_at", "value_max", "status")

SCHEMA = """
CREATE TABLE IF NOT EXISTS source_runs (
    id INTEGER PRIMARY KEY,
    source TEXT NOT NULL,
    window_from TEXT NOT NULL,
    window_to TEXT NOT NULL,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    status TEXT,
    report TEXT
);
CREATE TABLE IF NOT EXISTS raw_releases (
    source TEXT NOT NULL,
    release_id TEXT NOT NULL,
    source_ref TEXT NOT NULL,
    release_date TEXT,
    tags TEXT NOT NULL,
    payload TEXT NOT NULL,
    payload_sha256 TEXT NOT NULL,
    fetched_at TEXT NOT NULL,
    PRIMARY KEY (source, release_id)
);
CREATE TABLE IF NOT EXISTS opportunities (
    id INTEGER PRIMARY KEY,
    source TEXT NOT NULL,
    source_ref TEXT NOT NULL,
    latest_release_id TEXT NOT NULL,
    latest_release_date TEXT,
    published_at TEXT,
    notice_type TEXT,
    title TEXT,
    description TEXT,
    buyer_name TEXT,
    country TEXT,
    regions TEXT NOT NULL,
    classifications TEXT NOT NULL,
    eligibility TEXT NOT NULL,
    value_min REAL,
    value_max REAL,
    currency TEXT,
    deadline_at TEXT,
    deadline_raw TEXT,
    url TEXT,
    status TEXT,
    quality_flags TEXT NOT NULL,
    hashed_view TEXT NOT NULL,
    content_hash TEXT NOT NULL,
    version INTEGER NOT NULL,
    changed_fields TEXT NOT NULL,
    first_seen_at TEXT NOT NULL,
    last_changed_at TEXT NOT NULL,
    revision INTEGER,
    origin TEXT,
    UNIQUE (source, source_ref)
);
CREATE TABLE IF NOT EXISTS raw_documents (
    source TEXT NOT NULL,
    doc_id TEXT NOT NULL,
    received_at TEXT,
    content BLOB NOT NULL,
    sha256 TEXT NOT NULL,
    fetched_at TEXT NOT NULL,
    PRIMARY KEY (source, doc_id)
);
CREATE TABLE IF NOT EXISTS ai_cache (
    key TEXT PRIMARY KEY,
    model TEXT NOT NULL,
    answers TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS ai_usage (
    day TEXT PRIMARY KEY,
    calls INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS digests (
    id INTEGER PRIMARY KEY,
    created_at TEXT NOT NULL,
    path TEXT NOT NULL,
    counts TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS alerts (
    source TEXT NOT NULL,
    source_ref TEXT NOT NULL,
    version INTEGER NOT NULL,
    tier TEXT NOT NULL,
    alerted_at TEXT NOT NULL,
    PRIMARY KEY (source, source_ref, version)
);
CREATE TABLE IF NOT EXISTS monday_items (
    source TEXT NOT NULL,
    source_ref TEXT NOT NULL,
    item_id TEXT NOT NULL,
    pushed_digest TEXT NOT NULL,
    pushed_at TEXT NOT NULL,
    PRIMARY KEY (source, source_ref)
);
CREATE TABLE IF NOT EXISTS sightings (
    source TEXT NOT NULL,
    source_ref TEXT NOT NULL,
    release_id TEXT NOT NULL,
    origin TEXT,
    seen_at TEXT NOT NULL,
    PRIMARY KEY (source, release_id)
);
CREATE TABLE IF NOT EXISTS identifiers (
    source TEXT NOT NULL,
    source_ref TEXT NOT NULL,
    release_id TEXT NOT NULL,
    scheme TEXT NOT NULL,
    value TEXT NOT NULL,
    PRIMARY KEY (source, release_id, scheme, value)
);
CREATE INDEX IF NOT EXISTS identifiers_by_value ON identifiers (value);
CREATE TABLE IF NOT EXISTS rejected (
    id INTEGER PRIMARY KEY,
    source TEXT NOT NULL,
    reason TEXT NOT NULL,
    payload TEXT NOT NULL,
    payload_sha256 TEXT NOT NULL,
    seen_at TEXT NOT NULL,
    UNIQUE (source, payload_sha256)
);
"""


class SqliteStore:
    def __init__(self, path: str = ":memory:") -> None:
        self.conn = sqlite3.connect(path)
        self.conn.row_factory = sqlite3.Row
        self._create_schema(SCHEMA)

    def _create_schema(self, schema: str) -> None:
        for statement in schema.split(";"):
            if statement.strip():
                self._execute(statement)
        self.conn.commit()

    def _execute(self, query: str, params: tuple | list = ()):
        """Every query passes through here; the SQL is written to run on SQLite and Postgres."""
        return self.conn.execute(query, params)

    def close(self) -> None:
        self.conn.close()

    def commit(self) -> None:
        self.conn.commit()

    # --- runs -------------------------------------------------------------------------

    def start_run(
        self, source: str, window_from: datetime, window_to: datetime, now: datetime
    ) -> int:
        cur = self._execute(
            "INSERT INTO source_runs (source, window_from, window_to, started_at) "
            "VALUES (?,?,?,?) RETURNING id",
            (source, _iso(window_from), _iso(window_to), _iso(now)),
        )
        run_id = int(cur.fetchone()["id"])
        self.conn.commit()
        return run_id

    def finish_run(self, run_id: int, report: RunReport, now: datetime) -> None:
        self._execute(
            "UPDATE source_runs SET finished_at=?, status=?, report=? WHERE id=?",
            (_iso(now), report.status, json.dumps(asdict(report), default=str), run_id),
        )
        self.conn.commit()

    def last_watermark(self, source: str) -> datetime | None:
        """End of the last window that finished cleanly. Partial runs never move it."""
        row = self._execute(
            "SELECT window_to FROM source_runs WHERE source=? AND status='ok' "
            "ORDER BY window_to DESC LIMIT 1",
            (source,),
        ).fetchone()
        return datetime.fromisoformat(row["window_to"]) if row else None

    # --- raw ----------------------------------------------------------------------------

    def has_release(self, source: str, release_id: str) -> bool:
        row = self._execute(
            "SELECT 1 FROM raw_releases WHERE source=? AND release_id=?", (source, release_id)
        ).fetchone()
        return row is not None

    def add_raw(self, raw: RawRelease, now: datetime) -> None:
        self._execute(
            "INSERT INTO raw_releases VALUES (?,?,?,?,?,?,?,?)",
            (
                raw.source,
                raw.release_id,
                raw.source_ref,
                _iso(raw.release_date),
                json.dumps(list(raw.tags)),
                json.dumps(raw.payload, ensure_ascii=False),
                raw.payload_sha256,
                _iso(now),
            ),
        )

    def add_rejected(self, source: str, reason: str, payload: Any, now: datetime) -> None:
        """Quarantine once per distinct payload, so re-runs do not pile up copies."""
        self._execute(
            "INSERT INTO rejected (source, reason, payload, payload_sha256, seen_at) "
            "VALUES (?,?,?,?,?) ON CONFLICT DO NOTHING",
            (
                source,
                reason,
                json.dumps(payload, ensure_ascii=False, default=str),
                sha256_json(payload),
                _iso(now),
            ),
        )

    def find_release(self, release_id: str) -> list[dict[str, Any]]:
        """Every stored release with this id, from any source (normally one)."""
        rows = self._execute(
            "SELECT source, source_ref, release_id, release_date, tags FROM raw_releases "
            "WHERE release_id=? ORDER BY source",
            (release_id,),
        ).fetchall()
        return [_release_row(r) for r in rows]

    def releases_for(self, source: str, source_ref: str) -> list[dict[str, Any]]:
        """Every stored release of one opportunity, oldest first, payload included."""
        rows = self._execute(
            "SELECT source, source_ref, release_id, release_date, tags, payload FROM raw_releases "
            "WHERE source=? AND source_ref=? ORDER BY release_date, release_id",
            (source, source_ref),
        ).fetchall()
        return [_release_row(r) for r in rows]

    def iter_raw(self) -> list[RawRelease]:
        rows = self._execute(
            "SELECT * FROM raw_releases ORDER BY source, release_date, release_id"
        ).fetchall()
        return [
            RawRelease(
                source=r["source"],
                release_id=r["release_id"],
                source_ref=r["source_ref"],
                release_date=_dt(r["release_date"]),
                tags=tuple(json.loads(r["tags"])),
                payload=json.loads(r["payload"]),
            )
            for r in rows
        ]

    def refs_matching(self, source_ref: str) -> list[tuple[str, str]]:
        """(source, source_ref) pairs whose stored ref equals this one: exactly if possible,
        else ignoring case. Opportunities and raw-only releases (e.g. awards) both count."""
        for compare in ("source_ref=?", "LOWER(source_ref)=LOWER(?)"):
            rows = self._execute(
                f"SELECT source, source_ref FROM opportunities WHERE {compare} UNION "
                f"SELECT source, source_ref FROM raw_releases WHERE {compare} "
                "ORDER BY source, source_ref",
                (source_ref, source_ref),
            ).fetchall()
            if rows:
                return [(r["source"], r["source_ref"]) for r in rows]
        return []

    def add_identifiers(self, identifiers: list[Identifier]) -> None:
        for i in identifiers:
            self._execute(
                "INSERT INTO identifiers VALUES (?,?,?,?,?) ON CONFLICT DO NOTHING",
                (i.source, i.source_ref, i.release_id, i.scheme, i.value),
            )

    def find_identifiers(self, value: str, schemes: tuple[str, ...]) -> list[Identifier]:
        marks = ",".join("?" for _ in schemes)
        rows = self._execute(
            f"SELECT * FROM identifiers WHERE value=? AND scheme IN ({marks}) "
            "ORDER BY source, source_ref, release_id",
            (value, *schemes),
        ).fetchall()
        return [Identifier(**dict(r)) for r in rows]

    def clear_identifiers(self) -> None:
        self._execute("DELETE FROM identifiers")

    def has_document(self, source: str, doc_id: str) -> bool:
        row = self._execute(
            "SELECT 1 FROM raw_documents WHERE source=? AND doc_id=?", (source, doc_id)
        ).fetchone()
        return row is not None

    def add_document(self, doc: RawDocument, now: datetime) -> None:
        self._execute(
            "INSERT INTO raw_documents VALUES (?,?,?,?,?,?)",
            (
                doc.source,
                doc.doc_id,
                _iso(doc.received_at),
                doc.content,
                hashlib.sha256(doc.content).hexdigest(),
                _iso(now),
            ),
        )

    # --- opportunities ------------------------------------------------------------------

    def upsert_opportunity(self, opp: Opportunity, now: datetime) -> str:
        """Returns one of:
        - 'new': first time this opportunity is seen
        - 'updated': an amendment (higher stated revision, or newer content from the same
          reporter); version goes up and changed_fields records what moved
        - 'duplicate': seen again (another alert, another reporter) with nothing material new
        - 'conflict': another reporter disagrees on a material field; stored values kept,
          `check_conflict:<field>` added to quality_flags
        - 'stale': an older revision or release arrived late; ignored
        """
        existing = self._execute(
            "SELECT * FROM opportunities WHERE source=? AND source_ref=?",
            (opp.source, opp.source_ref),
        ).fetchone()
        if existing is not None and "partial_update" in opp.quality_flags:
            opp = carry_forward(opportunity_from_row(existing), opp)
        view = opp.hashed_view()
        self._add_sighting(opp, now)
        if existing is None:
            self._execute(
                "INSERT INTO opportunities (source, source_ref, latest_release_id, "
                "latest_release_date, published_at, notice_type, title, description, buyer_name, "
                "country, regions, classifications, eligibility, value_min, value_max, currency, "
                "deadline_at, deadline_raw, url, status, quality_flags, hashed_view, content_hash, "
                "revision, origin, version, changed_fields, first_seen_at, last_changed_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,1,'[]',?,?)",
                (
                    opp.source,
                    opp.source_ref,
                    *self._mutable_values(opp, view),
                    _iso(now),
                    _iso(now),
                ),
            )
            return "new"

        old_rev, new_rev = existing["revision"], opp.revision
        if new_rev is not None and new_rev > (old_rev or 0):
            return self._update(existing, opp, view, now)
        if new_rev is not None and old_rev is not None and new_rev < old_rev:
            return "stale"
        if _is_older(opp.release_date, existing["latest_release_date"]):
            return "stale"
        if existing["content_hash"] == opp.content_hash:
            return "duplicate"
        if opp.origin == existing["origin"]:
            return self._update(existing, opp, view, now)

        before = json.loads(existing["hashed_view"])
        disputed = [k for k in MATERIAL_FIELDS if before.get(k) != view[k]]
        if not disputed:
            return "duplicate"
        flags = json.loads(existing["quality_flags"])
        flags += [f"check_conflict:{k}" for k in disputed if f"check_conflict:{k}" not in flags]
        self._execute(
            "UPDATE opportunities SET quality_flags=? WHERE id=?",
            (json.dumps(flags), existing["id"]),
        )
        return "conflict"

    def _update(self, existing: Any, opp: Opportunity, view: dict, now: datetime) -> str:
        before = json.loads(existing["hashed_view"])
        changed = sorted(k for k in view if before.get(k) != view[k])
        self._execute(
            "UPDATE opportunities SET latest_release_id=?, latest_release_date=?, "
            "published_at=COALESCE(published_at, ?), notice_type=?, title=?, description=?, "
            "buyer_name=?, country=?, regions=?, classifications=?, eligibility=?, value_min=?, "
            "value_max=?, currency=?, deadline_at=?, deadline_raw=?, url=?, status=?, "
            "quality_flags=?, hashed_view=?, content_hash=?, revision=?, origin=?, "
            "version=version+1, changed_fields=?, last_changed_at=? WHERE id=?",
            (*self._mutable_values(opp, view), json.dumps(changed), _iso(now), existing["id"]),
        )
        return "updated"

    def _add_sighting(self, opp: Opportunity, now: datetime) -> None:
        self._execute(
            "INSERT INTO sightings VALUES (?,?,?,?,?) ON CONFLICT DO NOTHING",
            (opp.source, opp.source_ref, opp.release_id, opp.origin, _iso(now)),
        )

    def origins(self, source: str, source_ref: str) -> list[str]:
        rows = self._execute(
            "SELECT DISTINCT origin FROM sightings WHERE source=? AND source_ref=? "
            "AND origin IS NOT NULL ORDER BY origin",
            (source, source_ref),
        ).fetchall()
        return [r["origin"] for r in rows]

    def get_opportunity(self, source: str, source_ref: str) -> dict[str, Any] | None:
        row = self._execute(
            "SELECT * FROM opportunities WHERE source=? AND source_ref=?", (source, source_ref)
        ).fetchone()
        return dict(row) if row else None

    def opportunities(self, source: str | None = None) -> list[Opportunity]:
        query, args = "SELECT * FROM opportunities", ()
        if source:
            query, args = query + " WHERE source=?", (source,)
        rows = self._execute(query + " ORDER BY source, source_ref", args).fetchall()
        return [opportunity_from_row(dict(r)) for r in rows]

    def opportunities_with_meta(
        self, since: datetime | None = None
    ) -> list[tuple[Opportunity, dict[str, Any]]]:
        """Opportunities first seen or changed after `since` (all when None), with bookkeeping."""
        rows = self._execute("SELECT * FROM opportunities ORDER BY source, source_ref")
        out = []
        for row in map(dict, rows):
            first, changed = (
                datetime.fromisoformat(row[k]) for k in ("first_seen_at", "last_changed_at")
            )
            if since is not None and first <= since and changed <= since:
                continue
            meta = {
                "version": row["version"],
                "changed_fields": json.loads(row["changed_fields"]),
                "first_seen_at": row["first_seen_at"],
                "last_changed_at": row["last_changed_at"],
            }
            out.append((opportunity_from_row(row), meta))
        return out

    # --- digests and alerts ------------------------------------------------------------

    def last_digest_at(self) -> datetime | None:
        row = self._execute("SELECT MAX(created_at) AS t FROM digests").fetchone()
        return datetime.fromisoformat(row["t"]) if row and row["t"] else None

    def record_digest(self, created_at: datetime, path: str, counts: dict) -> None:
        self._execute(
            "INSERT INTO digests (created_at, path, counts) VALUES (?,?,?)",
            (_iso(created_at), path, json.dumps(counts)),
        )
        self.conn.commit()

    def alerted(self, source: str, source_ref: str, version: int) -> bool:
        row = self._execute(
            "SELECT 1 FROM alerts WHERE source=? AND source_ref=? AND version=?",
            (source, source_ref, version),
        ).fetchone()
        return row is not None

    def record_alert(self, source: str, ref: str, version: int, tier: str, now: datetime) -> None:
        self._execute(
            "INSERT INTO alerts VALUES (?,?,?,?,?) ON CONFLICT DO NOTHING",
            (source, ref, version, tier, _iso(now)),
        )
        self.conn.commit()

    def latest_runs(self) -> list[dict[str, Any]]:
        rows = self._execute(
            "SELECT * FROM source_runs WHERE id IN "
            "(SELECT MAX(id) FROM source_runs GROUP BY source) ORDER BY source"
        ).fetchall()
        return [dict(r) for r in rows]

    def monday_item(self, source: str, source_ref: str) -> dict[str, Any] | None:
        row = self._execute(
            "SELECT * FROM monday_items WHERE source=? AND source_ref=?", (source, source_ref)
        ).fetchone()
        return dict(row) if row else None

    def record_monday_item(
        self, source: str, source_ref: str, item_id: str, digest: str, now: datetime
    ) -> None:
        self._execute(
            "INSERT INTO monday_items VALUES (?,?,?,?,?) ON CONFLICT(source, source_ref) "
            "DO UPDATE SET item_id=excluded.item_id, pushed_digest=excluded.pushed_digest, "
            "pushed_at=excluded.pushed_at",
            (source, source_ref, item_id, digest, _iso(now)),
        )
        self.conn.commit()

    # --- AI cache and budget -----------------------------------------------------------

    def get_ai_cache(self, key: str) -> dict[str, Any] | None:
        row = self._execute("SELECT answers FROM ai_cache WHERE key=?", (key,)).fetchone()
        return json.loads(row["answers"]) if row else None

    def put_ai_cache(self, key: str, model: str, answers: dict, now: datetime) -> None:
        self._execute(
            "INSERT INTO ai_cache VALUES (?,?,?,?) ON CONFLICT (key) DO UPDATE SET "
            "model=excluded.model, answers=excluded.answers, created_at=excluded.created_at",
            (key, model, json.dumps(answers, ensure_ascii=False), _iso(now)),
        )
        self.conn.commit()

    def ai_calls_on(self, day: str) -> int:
        row = self._execute("SELECT calls FROM ai_usage WHERE day=?", (day,)).fetchone()
        return int(row["calls"]) if row else 0

    def add_ai_call(self, day: str) -> None:
        self._execute(
            "INSERT INTO ai_usage VALUES (?, 1) ON CONFLICT(day) DO UPDATE "
            "SET calls=ai_usage.calls+1",
            (day,),
        )
        self.conn.commit()

    def count(self, table: str) -> int:
        if table not in {
            "opportunities",
            "raw_releases",
            "raw_documents",
            "rejected",
            "sightings",
            "source_runs",
            "identifiers",
        }:
            raise ValueError(table)
        return int(self._execute(f"SELECT COUNT(*) AS n FROM {table}").fetchone()["n"])

    @staticmethod
    def _mutable_values(opp: Opportunity, view: dict[str, Any]) -> tuple[Any, ...]:
        return (
            opp.release_id,
            _iso(opp.release_date),
            _iso(opp.release_date),
            opp.notice_type,
            opp.title,
            opp.description,
            opp.buyer_name,
            opp.country,
            json.dumps(opp.regions),
            json.dumps(view["classifications"]),
            json.dumps(opp.eligibility),
            opp.value_min,
            opp.value_max,
            opp.currency,
            _iso(opp.deadline_at),
            opp.deadline_raw,
            opp.url,
            opp.status,
            json.dumps(opp.quality_flags),
            json.dumps(view, sort_keys=True),
            opp.content_hash,
            opp.revision,
            opp.origin,
        )


def _iso(moment: datetime | None) -> str | None:
    return moment.isoformat() if moment else None


def _is_older(candidate: datetime | None, stored: str | None) -> bool:
    if candidate is None or stored is None:
        return False
    return candidate < datetime.fromisoformat(stored)


def opportunity_from_row(row: dict[str, Any]) -> Opportunity:
    return Opportunity(
        source=row["source"],
        source_ref=row["source_ref"],
        release_id=row["latest_release_id"],
        release_date=_dt(row["latest_release_date"]),
        notice_type=row["notice_type"],
        title=row["title"],
        description=row["description"],
        buyer_name=row["buyer_name"],
        country=row["country"],
        regions=json.loads(row["regions"]),
        classifications=[Classification(**c) for c in json.loads(row["classifications"])],
        eligibility=json.loads(row["eligibility"]),
        value_min=row["value_min"],
        value_max=row["value_max"],
        currency=row["currency"],
        deadline_at=_dt(row["deadline_at"]),
        deadline_raw=row["deadline_raw"],
        url=row["url"],
        status=row["status"],
        quality_flags=json.loads(row["quality_flags"]),
        revision=row["revision"],
        origin=row["origin"],
    )


# A partial update (a release that states only what changed) leaves these empty when they did
# not change. Flags with the given prefix travel with the value they describe.
CARRIED_FIELDS = (
    "title", "description", "buyer_name", "regions", "classifications", "eligibility",
    "value_min", "value_max", "currency", "deadline_at", "deadline_raw", "status",
)  # fmt: skip
FLAG_PREFIXES = {"value_max": "value_", "deadline_at": "deadline_"}


def carry_forward(earlier: Opportunity, partial: Opportunity) -> Opportunity:
    """Fill what a partial update left empty from the stored record, so an update that only
    moves the deadline never blanks the value, status or SME flags."""
    empty = (None, "", [])
    changes: dict[str, Any] = {}
    for name in CARRIED_FIELDS:
        if getattr(partial, name) in empty and getattr(earlier, name) not in empty:
            changes[name] = getattr(earlier, name)
    # A partial update states the main CPV only; the earlier release's item codes still apply.
    codes = list(earlier.classifications)
    codes += [c for c in partial.classifications if c not in codes]
    changes["classifications"] = codes
    flags = list(partial.quality_flags)
    for name, prefix in FLAG_PREFIXES.items():
        if name in changes:
            flags = [f for f in flags if not f.startswith(prefix)]
            flags += [f for f in earlier.quality_flags if f.startswith(prefix)]
    return replace(partial, **changes, quality_flags=flags)


def _release_row(row: Any) -> dict[str, Any]:
    data = dict(row)
    data["tags"] = json.loads(data["tags"])
    if "payload" in data:
        data["payload"] = json.loads(data["payload"])
    return data


def _dt(value: str | None) -> datetime | None:
    return datetime.fromisoformat(value) if value else None


class PostgresStore(SqliteStore):
    """The same store on Postgres (e.g. Supabase). Same SQL; only placeholders and three column
    types differ. Times and JSON stay as ISO/JSON text so both backends behave identically."""

    def __init__(self, dsn: str) -> None:
        import psycopg  # optional dependency: pip install "biddue[postgres]"
        from psycopg.rows import dict_row

        # UTF-8 always: on a SQL_ASCII server psycopg would otherwise hand back bytes.
        self.conn = psycopg.connect(dsn, row_factory=dict_row, client_encoding="utf8")
        self._create_schema(postgres_schema(SCHEMA))

    def _execute(self, query: str, params: tuple | list = ()):
        return self.conn.execute(query.replace("?", "%s"), params)


def postgres_schema(schema: str) -> str:
    return (
        schema.replace("INTEGER PRIMARY KEY", "BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY")
        .replace("BLOB", "BYTEA")
        .replace("REAL", "DOUBLE PRECISION")
    )


def open_store(target: str) -> SqliteStore:
    """A postgres:// or postgresql:// URL opens Postgres; anything else is a SQLite path."""
    if target.startswith(("postgres://", "postgresql://")):
        return PostgresStore(target)
    return SqliteStore(target)
