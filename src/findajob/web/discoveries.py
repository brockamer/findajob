"""Helper for #288 Section B — read `discovered_companies.json` for the Dashboard widget.

The discoverer (#284) writes a JSON sidecar alongside the markdown each weekly run.
This module loads that sidecar into a simple summary tuple consumed by the Dashboard
template. The widget reads JSON, never markdown — parsing markdown is fragile.
"""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path
from typing import NamedTuple

from findajob.timeutil import local_zoneinfo, parse_utc, today_local

STALE_THRESHOLD_DAYS = 10
"""7-day cron interval + 3-day grace before flagging a stale weekly run."""


class DiscoveriesSummary(NamedTuple):
    count: int  # type: ignore[assignment]  # NamedTuple field shadows tuple.count method
    generated_at_date: str  # the run's day in the stack's zone (a date-only stamp: that date as written)
    days_since: int
    is_stale: bool
    top_names: list[str]


def load_discoveries_summary(
    base_root: Path, *, today: date | None = None, tz: str | None = None
) -> DiscoveriesSummary | None:
    """Read `candidate_context/discovered_companies.json` into a summary.

    Returns None if the file is missing, unreadable, or malformed — the widget
    renders an empty-state on None instead of erroring on a bad weekly run.

    `generated_at` is a UTC timestamp, read as a day in ``tz`` (the stack's zone by default).
    A date-only stamp, written before #1439, is taken as that calendar day in any zone.
    `today` is injected for tests; defaults to today in ``tz``.
    """
    json_path = base_root / "candidate_context" / "discovered_companies.json"
    if not json_path.is_file():
        return None
    try:
        payload = json.loads(json_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):  # ValueError covers bad JSON and non-UTF-8 bytes
        return None
    if not isinstance(payload, dict):
        return None

    companies = payload.get("companies")
    generated_at = payload.get("generated_at")
    if not isinstance(companies, list) or not isinstance(generated_at, str):
        return None

    gen_date = _run_day(generated_at, tz)
    if gen_date is None:
        return None

    ref_today = today if today is not None else today_local(tz)
    days_since = (ref_today - gen_date).days

    top_names: list[str] = []
    for c in companies[:5]:
        if isinstance(c, dict):
            name = c.get("name")
            if isinstance(name, str) and name.strip():
                top_names.append(name.strip())

    return DiscoveriesSummary(
        count=len(companies),
        generated_at_date=gen_date.isoformat(),
        days_since=days_since,
        is_stale=days_since > STALE_THRESHOLD_DAYS,
        top_names=top_names,
    )


def _run_day(generated_at: str, tz: str | None) -> date | None:
    """The run's calendar day in ``tz``, or None when the stamp cannot be read. Never raises."""
    if len(generated_at) == 10:  # date only: an older version's file, taken as that calendar day
        try:
            return date.fromisoformat(generated_at)
        except ValueError:
            return None
    moment = parse_utc(generated_at)
    if moment is None:
        return None
    try:
        return moment.astimezone(local_zoneinfo(tz)).date()
    except OverflowError:  # a year at the edge of the calendar, from a damaged file
        return None
