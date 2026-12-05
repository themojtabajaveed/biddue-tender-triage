"""Push scored opportunities to the client's Monday.com board. DRY RUN unless told otherwise.

A dry run builds the exact GraphQL requests a live push would send and writes them to a file;
it opens no connection and changes nothing in the store. A live push needs `--live` and the
client's own MONDAY_API_TOKEN, creates one item per solicitation, updates that same item when
the verdict or details change, and skips it when nothing changed.

UNVERIFIED (no live call made): the API URL and version header, the mutation names and the
column-value JSON per column type are from memory of Monday's API docs
(https://developer.monday.com/api-reference). Board, group and column ids are placeholders
until the client shares their board.
"""

from __future__ import annotations

import hashlib
import json
import os
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import yaml

from biddue.ai import Judge
from biddue.digest import Item, collect, reasons, tier_reason
from biddue.http import FetchError, HttpClient, RateLimiter
from biddue.models import unverified_note
from biddue.rubric import Ruleset
from biddue.store import SqliteStore

API_URL = "https://api.monday.com/v2"  # UNVERIFIED
API_VERSION = "2024-10"  # UNVERIFIED: pin to a version the client's account supports
COLUMN_TYPES = {"text", "numbers", "status", "date", "link", "long_text"}
FIELDS = {"tier", "score", "deadline", "solicitation", "buyer", "link", "reasons", "source"}
MAX_NAME = 255  # UNVERIFIED item-name limit

CREATE = """mutation ($board: ID!, $group: String, $name: String!, $values: JSON!) {
  create_item(board_id: $board, group_id: $group, item_name: $name, column_values: $values) { id }
}"""
UPDATE = """mutation ($board: ID!, $item: ID!, $values: JSON!) {
  change_multiple_column_values(board_id: $board, item_id: $item, column_values: $values) { id }
}"""


class MondayError(RuntimeError):
    pass


@dataclass(frozen=True)
class Column:
    id: str
    type: str


@dataclass(frozen=True)
class BoardConfig:
    board_id: str
    group_id: str | None
    push_tiers: tuple[str, ...]
    columns: dict[str, Column]


def load_board_config(path: str | Path) -> BoardConfig:
    try:
        data = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, yaml.YAMLError) as err:
        raise MondayError(f"{path}: cannot read board config: {err}") from err
    if not isinstance(data, dict):
        raise MondayError(f"{path}: top level must be a mapping")
    unknown = set(data) - {"board_id", "group_id", "push_tiers", "columns"}
    if unknown:
        raise MondayError(f"{path}: unknown key(s) {sorted(unknown)}")
    board = data.get("board_id")
    if board is None or not str(board).strip():
        raise MondayError(f"{path}: board_id is required")
    tiers = data.get("push_tiers") or []
    if not isinstance(tiers, list) or not tiers:
        raise MondayError(f"{path}: push_tiers must list at least one tier")
    raw_columns = data.get("columns") or {}
    if not isinstance(raw_columns, dict):
        raise MondayError(f"{path}: columns must be a mapping of field to column")
    columns = {}
    for name, spec in raw_columns.items():
        if name not in FIELDS:
            raise MondayError(f"{path}: unknown field {name!r}; known: {sorted(FIELDS)}")
        if not isinstance(spec, dict) or set(spec) != {"id", "type"}:
            raise MondayError(f"{path}: column {name!r} needs exactly 'id' and 'type'")
        if spec["type"] not in COLUMN_TYPES:
            raise MondayError(f"{path}: column {name!r} type must be one of {sorted(COLUMN_TYPES)}")
        columns[name] = Column(str(spec["id"]), spec["type"])
    group = data.get("group_id")
    return BoardConfig(str(board), str(group) if group else None, tuple(tiers), columns)


# --- what to send ------------------------------------------------------------------------------


def field_values(item: Item) -> dict[str, Any]:
    v = item.verdict
    return {
        "tier": v.tier,
        "score": v.score,
        "deadline": item.deadline_at,
        "solicitation": v.source_ref,
        "buyer": item.buyer,
        "link": item.url,
        "reasons": "\n".join(
            [n for n in (unverified_note(v.source, item.flags),) if n]
            + ([tier_reason(v).removeprefix(", ")] if tier_reason(v) else [])
            + reasons(item)
            + [f"⚠ {w}" for w in item.needs_human]
        ),
        "source": ", ".join(item.origins) or v.source,
    }


def encode(column: Column, value: Any) -> Any:
    """Monday column-value JSON per type (UNVERIFIED shapes). None clears nothing: skipped."""
    if column.type == "text":
        return str(value)
    if column.type == "numbers":
        return str(value)
    if column.type == "status":
        return {"label": str(value)}
    if column.type == "long_text":
        return {"text": str(value)}
    if column.type == "date":
        moment = value.astimezone(UTC)
        return {"date": f"{moment:%Y-%m-%d}", "time": f"{moment:%H:%M:%S}"}
    if column.type == "link":
        return {"url": str(value), "text": "Open the notice"}
    raise MondayError(f"unsupported column type {column.type}")


def column_values(item: Item, config: BoardConfig) -> dict[str, Any]:
    values = field_values(item)
    out = {}
    for name, column in config.columns.items():
        value = values.get(name)
        if value is None or value == "":
            continue
        if name == "link" and not str(value).startswith(("https://", "http://")):
            continue
        out[column.id] = encode(column, value)
    return out


@dataclass
class Planned:
    action: str  # create | update | skip
    source: str
    source_ref: str
    item_id: str | None
    query: str | None
    variables: dict[str, Any] | None
    digest: str  # hash of what this push would make the item look like

    def as_json(self) -> dict[str, Any]:
        return {
            "action": self.action,
            "source_ref": self.source_ref,
            "item_id": self.item_id,
            "variables": self.variables,
        }


def plan_push(
    store: SqliteStore,
    ruleset: Ruleset,
    config: BoardConfig,
    now: datetime,
    judge: Judge | None = None,
) -> list[Planned]:
    plans = []
    for item in collect(store, ruleset, now, since=None, judge=judge):
        if item.verdict.tier not in config.push_tiers:
            continue
        if item.deadline_at is not None and item.deadline_at <= now:
            continue
        v = item.verdict
        name = item.title[:MAX_NAME]
        values = column_values(item, config)
        digest = hashlib.sha256(json.dumps([name, values], sort_keys=True).encode()).hexdigest()
        known = store.monday_item(v.source, v.source_ref)
        if known and known["pushed_digest"] == digest:
            plans.append(
                Planned("skip", v.source, v.source_ref, known["item_id"], None, None, digest)
            )
        elif known:
            variables = {
                "board": config.board_id,
                "item": known["item_id"],
                "values": json.dumps(values),
            }
            plans.append(
                Planned(
                    "update", v.source, v.source_ref, known["item_id"], UPDATE, variables, digest
                )
            )
        else:
            variables = {"board": config.board_id, "group": config.group_id, "name": name,
                         "values": json.dumps(values)}  # fmt: skip
            plans.append(Planned("create", v.source, v.source_ref, None, CREATE, variables, digest))
    return plans


# --- sending -------------------------------------------------------------------------------------


# Dry run only in this version. Sending for real needs the owner to set this, on purpose,
# as well as MONDAY_API_TOKEN; no workflow or script in this repository sets it.
ALLOW_LIVE_ENV = "BIDDUE_ALLOW_LIVE_PUSH"


class MondayClient:
    def __init__(self, token: str | None = None, client: HttpClient | None = None) -> None:
        if os.environ.get(ALLOW_LIVE_ENV) != "yes":
            raise MondayError(
                f"live push is off: BidDue is dry run only. The plan file shows what would be "
                f"sent. To send for real, the owner sets {ALLOW_LIVE_ENV}=yes as well as "
                f"MONDAY_API_TOKEN"
            )
        self._token = token or os.environ.get("MONDAY_API_TOKEN") or ""
        if not self._token:
            raise MondayError("MONDAY_API_TOKEN is not set")
        # UNVERIFIED: Monday limits by query complexity; a slow steady pace stays well clear.
        # Creates are not safe to repeat, so only a refused (429) request is retried.
        self.client = client or HttpClient(
            limiter=RateLimiter(20, 60.0),
            max_retries=2,
            retry_statuses=HttpClient.REFUSED_ONLY,
            retry_network_errors=False,
        )

    def execute(self, query: str, variables: dict[str, Any]) -> dict[str, Any]:
        headers = {"Authorization": self._token, "API-Version": API_VERSION}
        try:
            data = self.client.post_json(API_URL, {"query": query, "variables": variables}, headers)
        except FetchError as err:
            raise MondayError(str(err)) from err
        errors = data.get("errors")
        if errors:
            if not isinstance(errors, list):
                errors = [errors]
            messages = "; ".join(
                str(e.get("message", e)) if isinstance(e, dict) else str(e) for e in errors
            )
            raise MondayError(f"Monday rejected the request: {messages}")
        result = data.get("data")
        return result if isinstance(result, dict) else {}


def write_plan(plans: list[Planned], path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as fh:
        for p in plans:
            fh.write(json.dumps(p.as_json(), ensure_ascii=False) + "\n")
    return path


def push_live(
    plans: list[Planned], client: MondayClient, store: SqliteStore, now: datetime
) -> dict[str, int]:
    """Sends creates and updates. Stops at the first error, keeping what already succeeded."""
    done = {"create": 0, "update": 0, "skip": 0}
    for p in plans:
        if p.action == "skip":
            done["skip"] += 1
            continue
        data = client.execute(p.query, p.variables)
        if p.action == "create":
            item_id = str((data.get("create_item") or {}).get("id") or "")
            if not item_id:
                raise MondayError(f"no item id returned for {p.source_ref}")
        else:
            item_id = p.item_id
        store.record_monday_item(p.source, p.source_ref, item_id, p.digest, now)
        done[p.action] += 1
    return done
