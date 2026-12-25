"""When a job was posted, as its source says: ``jobs.posted_at`` (#1135).

An adapter puts the source's raw posting date in a row's ``posted_at``, and only a date that says
when the posting went up. The date of its last change, of the day it was created, or of the day another
site copied it is left out: the pages call it "Posted", and an old job must not look new.
Remote OK's copies are a few days late at most, so its date is kept (docs/architecture/models-and-paths.md).
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from findajob.timeutil import parse_utc

_FORMAT = "%Y-%m-%d %H:%M:%S"
_OLDEST_YEAR = 2000  # an empty date often arrives as 1970
_AHEAD = timedelta(days=1)  # a source that names no time zone can be some hours ahead


def _read(value: object) -> datetime | None:
    try:
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return datetime.fromtimestamp(value, UTC)
        if not isinstance(value, str) or ":" not in value:
            return None  # a day without a time can be another day in the user's zone
        return parse_utc(value)
    except (ValueError, OverflowError, OSError):
        return None


def stamp(value: object, now: datetime | None = None) -> str | None:
    """The value to store for a source's posting date, or None when there is no usable one. Never raises.

    Reads ISO 8601 and seconds since 1970. A date without a time zone is read as UTC. One up to a day
    ahead of ``now`` is stored as ``now``. One further ahead, one before 2000 and a day without a time
    are no date.
    """
    moment = _read(value)
    if moment is None or moment.year < _OLDEST_YEAR:
        return None
    current = now if now is not None else datetime.now(UTC)
    if moment > current + _AHEAD:
        return None
    return min(moment, current).strftime(_FORMAT)
