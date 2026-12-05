"""One ingest run: fetch a window, keep every raw record, dedupe, upsert, report."""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime, timedelta

from biddue.http import FetchError
from biddue.models import RawDocument, RunReport
from biddue.sources.base import Rejected, Source
from biddue.store import SqliteStore

# Re-read a little before the last watermark so a notice published at the boundary is
# never missed. Dedupe makes the overlap free.
WATERMARK_OVERLAP = timedelta(minutes=10)
DEFAULT_LOOKBACK = timedelta(hours=24)


def default_window(store: SqliteStore, source: str, now: datetime) -> tuple[datetime, datetime]:
    watermark = store.last_watermark(source)
    start = watermark - WATERMARK_OVERLAP if watermark else now - DEFAULT_LOOKBACK
    return start, now


def check_window(window_from: datetime, window_to: datetime, now: datetime) -> None:
    """Raise ValueError for a window that would quietly lose notices. A clean run's end becomes
    the watermark, so an end in the future would make later runs skip everything up to it, and
    an empty or backwards window would fetch nothing yet report `ok`."""
    if window_from >= window_to:
        raise ValueError(
            f"window starts at or after its end ({window_from} to {window_to}); "
            "give --since (and --until, if used) so the start comes first"
        )
    if window_to > now:
        raise ValueError(f"window ends in the future ({window_to}); --until may not be after now")


def run_ingest(
    source: Source,
    store: SqliteStore,
    window_from: datetime,
    window_to: datetime,
    clock: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> RunReport:
    report = RunReport(source.name, window_from, window_to)
    run_id = store.start_run(source.name, window_from, window_to, clock())
    finished = False
    try:
        for item in source.fetch(window_from, window_to):
            now = clock()
            if isinstance(item, RawDocument):
                if not store.has_document(item.source, item.doc_id):
                    store.add_document(item, now)
                    report.documents += 1
                continue
            report.fetched += 1
            if isinstance(item, Rejected):
                store.add_rejected(item.source, item.reason, item.payload, now)
                report.rejected += 1
                continue
            if store.has_release(item.source, item.release_id):
                report.unchanged += 1
                continue
            store.add_raw(item, now)
            identify = getattr(source, "identifiers", None)
            if identify is not None:
                try:
                    store.add_identifiers(identify(item))
                except Exception as err:  # an odd payload must not lose the release
                    report.errors.append(f"identifiers for {item.release_id}: {err!r}")
            try:
                opp = source.normalise(item)
            except Exception as err:  # bad data must never stop the run
                store.add_rejected(item.source, f"normalise failed: {err!r}", item.payload, now)
                report.rejected += 1
                continue
            if opp is None:
                report.raw_only += 1
                continue
            outcome = store.upsert_opportunity(opp, now)
            if outcome == "new":
                report.new += 1
            elif outcome == "updated":
                report.updated += 1
            elif outcome == "duplicate":
                report.duplicates += 1
            elif outcome == "conflict":
                report.conflicts += 1
            else:
                report.unchanged += 1
        finished = True
    except FetchError as err:
        report.status = "partial"
        report.errors.append(str(err))
        finished = True
    except Exception as err:  # a bug or a store error: recorded as failed, never as ok
        report.status = "failed"
        report.errors.append(f"run stopped: {err!r}")
        finished = True
    finally:
        if not finished:  # interrupted (e.g. Ctrl-C): the watermark must not move
            report.status = "failed"
            report.errors.append("run interrupted")
        client = getattr(source, "client", None)
        report.requests_made = getattr(client, "requests_made", 0)
        store.commit()
        store.finish_run(run_id, report, clock())
    return report
