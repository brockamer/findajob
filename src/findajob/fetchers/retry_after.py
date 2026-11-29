"""Parse an HTTP ``Retry-After`` header into a bounded wait in seconds (#1140).

RFC 9110 §10.2.3 allows the header to carry delay-seconds (``"120"``) or an
HTTP-date (``"Wed, 21 Oct 2015 07:28:00 GMT"``). Calling ``int()`` on the
header raises ``ValueError`` on the date form, so every fetcher parses it here.
The helper never raises: a value it cannot read gives ``default``.
"""

from __future__ import annotations

import math
import re
from collections.abc import Mapping
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime

_DELAY_SECONDS = re.compile(r"[0-9]+")


def retry_after_seconds(headers: Mapping[str, str], *, default: int = 10, cap: int = 60) -> int:
    """Return the wait the server asked for, clamped to ``0..cap``.

    A missing or unreadable header gives ``default`` (also clamped). An
    HTTP-date in the past gives 0.
    """
    raw = (headers.get("Retry-After") or "").strip()
    if _DELAY_SECONDS.fullmatch(raw):
        # Past 9 digits the wait is over the cap anyway, and int() on a
        # string over 4300 digits raises ValueError on Python 3.11+.
        return cap if len(raw) > 9 else min(int(raw), cap)
    if raw:
        try:
            when = parsedate_to_datetime(raw)
        except (TypeError, ValueError, IndexError, OverflowError):
            when = None
        if when is not None:
            if when.tzinfo is None:
                when = when.replace(tzinfo=UTC)
            delta = (when - datetime.now(UTC)).total_seconds()
            return max(0, min(math.ceil(delta), cap))
    return max(0, min(default, cap))
