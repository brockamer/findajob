"""The words a page shows about a job's posting (#1485): closed, posted again, or still open.

Every string is here. What is known comes from ``findajob.posting_checks``; a job with nothing
known shows nothing. A synthetic, duplicate, archived or passed-on job shows nothing either, and a
job already applied to gets only the "since you applied" line.
"""

from __future__ import annotations

from datetime import date

from findajob.actions import APPLIED_ONWARD_STAGES, NOT_YET_APPLIED_STAGES
from findajob.posting_checks import PostingCheck
from findajob.timeutil import parse_utc
from findajob.web import job_story

CLOSED_PILL = "Closed"
CLOSED_LINE = "This posting has closed."
CLOSED_SINCE_APPLIED_LINE = "The posting has closed since you applied."
STILL_OPEN_LINE = "Still open. Checked {day}."
POSTED_AGAIN_PILL = "Posted again on {day}"
POSTED_AGAIN_LINE = "Posted again on {day}."
POSTED_AGAIN_DRAFTS_LINE = "Posted again on {day}. Your drafts were written for the earlier posting."
POSTED_AGAIN_TEXT_LINE = "Posted again on {day}. The job description here is from the earlier posting."

# A sighting counts for two local days; after that the page says nothing.
_RECENT_DAYS = frozenset({"today", "yesterday", "2 days ago"})
_NOT_YET_APPLIED = frozenset(NOT_YET_APPLIED_STAGES)


def row_pill(
    stage: str,
    *,
    synthetic: bool = False,
    dupe: bool = False,
    archived: bool = False,
    closed_at: str | None = None,
    posted_again_at: str | None = None,
    today: date | None = None,
    tz: str | None = None,
) -> str:
    """The list row's extra pill for a job not yet applied to: "Closed", "Posted again on …" or ""."""
    if synthetic or dupe or archived or stage not in _NOT_YET_APPLIED:
        return ""
    if closed_at:
        return CLOSED_PILL
    day = job_story.format_day(parse_utc(posted_again_at), tz=tz, today=today)
    return POSTED_AGAIN_PILL.format(day=day) if day else ""


def job_line(
    stage: str,
    *,
    synthetic: bool = False,
    dupe: bool = False,
    archived: bool = False,
    check: PostingCheck | None = None,
    applied_at: str | None = None,
    has_drafts: bool = False,
    has_text: bool = True,
    today: date | None = None,
    tz: str | None = None,
) -> str:
    """The job page's one sentence about the posting, or "".

    ``applied_at`` is when the current application started; it is read only for a job already
    applied to whose posting is closed. ``has_drafts`` and ``has_text`` (a stored
    job description to read) pick the words for a job posted again at a new address.
    """
    if synthetic or dupe or archived or check is None:
        return ""
    if stage in APPLIED_ONWARD_STAGES:
        missed = parse_utc(check.missed_at)
        applied = parse_utc(applied_at)
        if check.closed_at and missed is not None and applied is not None and missed > applied:
            return CLOSED_SINCE_APPLIED_LINE
        return ""
    if stage not in _NOT_YET_APPLIED:
        return ""
    if check.closed_at:
        return CLOSED_LINE
    posted = job_story.format_day(parse_utc(check.posted_again_at), tz=tz, today=today)
    if posted:
        line = POSTED_AGAIN_LINE
        if check.text_is_older and has_drafts:
            line = POSTED_AGAIN_DRAFTS_LINE
        elif check.text_is_older and has_text:
            line = POSTED_AGAIN_TEXT_LINE
        return line.format(day=posted)
    if check.missed_at:
        return ""
    day = job_story.days_ago(check.last_seen_at, today=today, tz=tz)
    return STILL_OPEN_LINE.format(day=day) if day in _RECENT_DAYS else ""
