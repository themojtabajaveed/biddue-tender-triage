"""UK local time, read without silent guesses, including at the clocks change.

Used for notice deadlines and for the decision times on past picks: a time written with no
offset is read as UK local time and flagged, never assumed to be UTC.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime
from zoneinfo import ZoneInfo

LONDON = ZoneInfo("Europe/London")
DATE_ONLY = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def read_uk_time(text: str) -> tuple[datetime, list[str]]:
    """ISO 8601 text to an aware UTC datetime, with flags saying what was assumed.

    - With an offset: used as written, no flags.
    - No offset: UK local time, flagged `tz_assumed_uk`.
    - Date only: the start of that UK day (errs early), flagged `time_missing`.
    - At a clocks change there are two possible readings; the EARLIER instant is taken, so a
      deadline errs early, and the time is flagged:
      - a wall time that happens twice (clocks go back, e.g. 01:30 on 25 Oct 2026) is read as
        BST (00:30 UTC), flagged `ambiguous_uk_time`;
      - a wall time that never happens (clocks go forward, e.g. 01:30 on 29 Mar 2026) is read
        with BST's offset (00:30 UTC, which is 00:30 GMT), flagged `nonexistent_uk_time`.

    Raises ValueError for text that is not ISO 8601.
    """
    text = text.strip()
    parsed = datetime.fromisoformat(text)
    if parsed.tzinfo is not None:
        return parsed.astimezone(UTC), []
    flags = ["time_missing"] if DATE_ONLY.match(text) else ["tz_assumed_uk"]
    readings = [parsed.replace(tzinfo=LONDON, fold=f).astimezone(UTC) for f in (0, 1)]
    if readings[0] != readings[1]:
        exists = readings[0].astimezone(LONDON).replace(tzinfo=None) == parsed
        flags.append("ambiguous_uk_time" if exists else "nonexistent_uk_time")
    return min(readings), flags
