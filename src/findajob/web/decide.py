"""The decide deck's model (#1402): progress, the next-search words, the check reason and the card.

Plain Python, no FastAPI and no templates. ``routes/decide.py`` calls this module to turn the
queue (``new_matches``) and a ``jobs`` row into the words and facts the page shows. It imports no
route module, so the page and its tests share one source of wording.

The card's Research it, Later and Pass buttons come from ``job_actions.build_panel``, as the job
page's do; ``card_buttons`` filters the panel to those three and never offers "Looks fine, keep
it" (Open question 3).

No score, stage code or raw flag reason reaches a string here.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, datetime
from zoneinfo import ZoneInfo

from findajob import actions, places
from findajob.classification import MIN_USABLE_JD_CHARS
from findajob.timeutil import local_zoneinfo, parse_utc, today_local
from findajob.triage.schedule import next_triage_time
from findajob.web import job_actions, job_story, pause_words
from findajob.web.company_history import fetch_company_history, history_for_row

# ── labels (the approved strings; see the plan's "New user-visible strings") ───

PAGE_TITLE = "New matches - findajob"
DONE_FOR_NOW = "← Done for now"
HEADING_CHECK = job_actions.HEADING_CHECK
RESEARCH = "Research it"
RESEARCH_SUB = "findajob writes a briefing"
LATER = "Later"
LATER_SUB = "keep it for another day"
PASS = "Pass"
PASS_SUB = "tell findajob why"
WHY_PASS = "Why pass?"
KEYS_LINE = "r research · l later · p pass · → skip"
SKIP = "Skip"
READ_POSTING = "Read the posting"
HIDE_POSTING = "Hide the posting"
OPEN_JOB_PAGE = "Open the job page"
NO_POSTING = "No description saved for this job."
SEE_ALL = "See all as a list"
NEXT_PREFIX = "Next: "
WHY_MATCHED = "Why it matched."
PEOPLE_YOU_KNOW = "People you know"
SEARCH_NOW = "Search now"
GO_BACK = "Go back to them"
END = "That's everything for now."
FIRST_RUN = "Your first search hasn't run yet."
SEARCHING = "findajob is searching now. New matches show up here when it finishes."
SKIPPED_ONE = "You skipped 1 job."
MOVED = "That job had changed, so findajob moved on to the next one."
SEARCH_FAILED = "findajob couldn't start a search. Try again in a few minutes."
QUEUED = "Queued. It starts by itself when its turn comes."
CHECK_FAILED = "findajob couldn't finish judging this one. Have a look yourself."
CHECK_UNSURE = "findajob wasn't sure about this one. Have a look yourself."


# A choice route's refusal code, as the deck says it: the job has changed, so the deck moves on
# (the job page's "Here's where it is now." would be false on a deck). Every other code passes through.
DECIDE_CODE_MAP = {"stale": "moved", "prep_running": "moved"}


# ── notices (D3) ───────────────────────────────────────────────────────────────

# The allow-list of ``?action_error=`` codes the page shows, with their words. The shared codes
# reuse the job page's sentences; only ``moved`` and ``search_failed`` are the deck's own. Any
# other value (``stale``, ``prep_running``, a code from another page, or anything typed) shows
# nothing and is never echoed.
_ERROR_NOTICES: dict[str, str] = {
    "moved": MOVED,
    "search_failed": SEARCH_FAILED,
    "resume_failed": pause_words.RESUME_FAILED,
    **{
        code: job_actions.NOTICES[code]
        for code in ("spend_ceiling", "hide_empty", "hide_pattern", "hide_failed", "hide_no_section")
    },
}
# The free-mode codes and the task kinds whose live sentence each one speaks for. The route reads
# that sentence (``materials._free_mode_notice``): this module imports no route module.
FREE_KINDS: dict[str, tuple[str, ...]] = {
    "free_prep": job_actions.FREE_KINDS["free_prep"],
    "free_search": ("triage",),  # Search now refused by free mode (Open question 1, A)
}
# A live sentence like the free-mode ones: the route shows it only while the search is paused (#1467).
SEARCH_PAUSED_CODE = "search_paused"
NOTICE_CODES: frozenset[str] = frozenset({*_ERROR_NOTICES, *FREE_KINDS, SEARCH_PAUSED_CODE})
_DONE_NOTICES: dict[str, str] = {"hidden": job_actions.DONE_NOTICES["hidden"], "queued": QUEUED}


def error_notice(code: str) -> str:
    """The sentence for a fixed ``?action_error=`` code, or "" (a free-mode code is the route's to read)."""
    return _ERROR_NOTICES.get(code, "")


def done_notice(code: str) -> str:
    """The sentence for a fixed ``?done=`` code (``hidden`` or ``queued``), or ""."""
    return _DONE_NOTICES.get(code, "")


def skipped_text(count: int) -> str:
    """ "You skipped 1 job." or "You skipped N jobs."."""
    return SKIPPED_ONE if count == 1 else f"You skipped {count} jobs."


def progress_text(position: int, total: int) -> str:
    return f"{position} of {total}"


# ── progress (D5) ──────────────────────────────────────────────────────────────


def progress(passed: int | None, unskipped: int) -> tuple[int, int]:
    """``(position, total)`` for "2 of 6".

    ``passed`` is how many cards the user has already moved past in this session (every choice
    that moves on, and every skip, adds one; ``None`` on a fresh visit) and ``unskipped`` is how
    many unskipped jobs are left in the queue, the current card included. The position is ``passed + 1`` and
    the total is ``passed + unskipped``, so a new arrival raises only the total and the position
    never goes back. The position never passes the total, and the total is at least 1.
    """
    done = passed or 0
    total = max(done + unskipped, 1)
    return min(done + 1, total), total


# ── when the next search runs (D7) ─────────────────────────────────────────────

_TONIGHT_FROM_HOUR = 18
_TONIGHT_BEFORE_HOUR = 5
_YEAR_SHOWN_AFTER_DAYS = 300  # a run more than this many days away shows its year, in any calendar year


def next_search_words(now: datetime) -> str | None:
    """ "tonight at 9:00 PM", "tomorrow at 8:00 AM", "on Tuesday at 2:00 AM", or ``None``.

    ``now`` is naive local time, in the zone the scheduler runs in. ``None`` means no search is
    scheduled (turned off, or a schedule form ``next_triage_time`` does not read).
    """
    run = next_triage_time(now=now)
    if run is None:
        return None
    clock = "midnight" if (run.hour, run.minute) == (0, 0) else run.strftime("%-I:%M %p")
    days = (run.date() - now.date()).days
    night = run.hour >= _TONIGHT_FROM_HOUR or run.hour < _TONIGHT_BEFORE_HOUR
    if days <= 0:
        # At 01:00 "tonight" is the night in progress, so a run from 5 AM on is still "today".
        in_progress = now.hour < _TONIGHT_BEFORE_HOUR and run.hour >= _TONIGHT_BEFORE_HOUR
        return f"tonight at {clock}" if night and not in_progress else f"today at {clock}"
    if days == 1:
        # Before the cut-off it is still last night, and a run the next morning is a day away.
        coming_night = run.hour < _TONIGHT_BEFORE_HOUR and now.hour >= _TONIGHT_BEFORE_HOUR
        return f"tonight at {clock}" if coming_night else f"tomorrow at {clock}"
    if days <= 6:
        return f"on {run:%A} at {clock}"
    if days <= _YEAR_SHOWN_AFTER_DAYS:
        return f"on {run:%b} {run.day} at {clock}"
    return f"on {run:%b} {run.day}, {run.year} at {clock}"


def end_text(when: str | None) -> str:
    """The end-of-queue sentence, with the next search when one is scheduled."""
    return f"{END} The next search runs {when}." if when else END


def first_run_text(when: str | None) -> str:
    """The first-run sentence, with the time of the first search when one is scheduled."""
    return f"{FIRST_RUN} It runs {when}." if when else FIRST_RUN


# ── the card's buttons (D4) ────────────────────────────────────────────────────


@dataclass(frozen=True)
class CardButton:
    """One of the card's choices. ``route`` is the last segment of ``/jobs/{fp}/<route>``.

    ``kind`` is the panel button's style (``primary``, ``ghost``, ``danger`` or ``""``).
    """

    label: str
    subtitle: str
    route: str
    kind: str = ""


# route -> (label, subtitle); the order here is the order on the card.
_CARD_CHOICES = (
    ("research", RESEARCH, RESEARCH_SUB),
    ("later", LATER, LATER_SUB),
    ("pass", PASS, PASS_SUB),
)


def card_buttons(panel: job_actions.ActionPanel) -> tuple[CardButton, ...]:
    """The card's choices: the panel's ``research``, ``later`` and ``pass`` buttons, in that order.

    Returns a tuple of ``CardButton`` (label, subtitle, route, kind) that the card template loops
    over, with the decide words. A route the panel does not offer is left out, so the card never
    shows a button the job page would not. ``keep`` and every other route is dropped for every
    panel, a Check-this-one or weak-match one included (Open question 3).
    """
    by_route = {b.route: b for b in panel.buttons}
    return tuple(
        CardButton(label, subtitle, route, by_route[route].kind)
        for route, label, subtitle in _CARD_CHOICES
        if route in by_route
    )


# ── why a job needs a check (D6) ───────────────────────────────────────────────


def check_reason(
    score_flag_reason: str | None,
    raw_jd_text: str | None,
    relevance_score: int | float | None,
    *,
    jd_len: int | None = None,
) -> str:
    """One plain sentence for a job flagged for a check. Never the raw flag text.

    A list does not read the posting (it is large): it passes ``jd_len``, the length of the
    trimmed text or 0 for a fetch stand-in line (``all_jobs.JD_LEN_SQL``), and ``raw_jd_text`` is
    then ignored. The answer is the same as for the text
    (#1403, D6). ``jd_len`` of ``None`` means no length was given: the text decides.
    """
    short = job_actions.is_short_posting(raw_jd_text) if jd_len is None else jd_len < MIN_USABLE_JD_CHARS
    if short:
        return job_actions.LINE_TOO_SHORT
    flag = (score_flag_reason or "").strip()
    if flag.startswith(("Scorer ", "Validation:")) or (not flag and relevance_score is None):
        return CHECK_FAILED
    return CHECK_UNSURE


# ── the card's facts (D8) ──────────────────────────────────────────────────────


@dataclass(frozen=True)
class CardFacts:
    """What the card shows about one job. An empty string means "leave it out"."""

    place: str
    work_mode: str
    found: str
    posted: str  # "Posted Dec 16"; "" when the source gave no posting date
    pay: str
    people: str  # PEOPLE_YOU_KNOW when the job has known contacts, never a count
    why: str
    applied_before: str


def _local_day(changed_at: str | None, zone: ZoneInfo) -> date | None:
    moment = parse_utc(changed_at) if changed_at else None
    return moment.astimezone(zone).date() if moment else None


def _applied_day(db: sqlite3.Connection, fingerprint: str, tz: str | None) -> date | None:
    """The day a job entered ``applied`` in its current application, in the stack's zone.

    An undo back to ``applied`` (Un-interview, Un-withdraw, Un-not-selected, Promote from
    Fallback) does not move it; a real re-apply does (#1544). Same rule as :func:`applied_days`.
    """
    row = db.execute("SELECT id FROM jobs WHERE fingerprint = ?", (fingerprint,)).fetchone()
    if row is None:
        return None
    entered = actions.applied_entry_times(db, [row[0]]).get(row[0])
    return _local_day(entered, local_zoneinfo(tz))


def applied_days(db: sqlite3.Connection, tz: str | None = None) -> dict[str, date]:
    """The day each job entered ``applied`` in its current application, by fingerprint (#1544).

    An undo back to ``applied`` does not move the day; a re-apply does. Two queries for a whole
    list, whatever its size: the stage rows (``actions.applied_entry_times``) and the id-to-fingerprint map.
    """
    entered = actions.applied_entry_times(db)
    if not entered:
        return {}
    zone = local_zoneinfo(tz)
    days: dict[str, date] = {}
    rows = db.execute(
        "SELECT id, fingerprint FROM jobs WHERE id IN "
        "(SELECT job_id FROM audit_log WHERE field_changed = 'stage' AND new_value = 'applied')"
    ).fetchall()
    for job_id, fingerprint in rows:
        day = _local_day(entered.get(job_id), zone)
        if day is not None:
            days[fingerprint] = day
    return days


def applied_before_line(
    db: sqlite3.Connection,
    row: sqlite3.Row,
    *,
    today: date | None = None,
    tz: str | None = None,
    company_history: dict[str, dict] | None = None,
    applied_days: Mapping[str, date] | None = None,
) -> str:
    """ "You applied here before: {title}, 12 days ago.", or "" when the company has no history.

    Names the company's newest entry (``company_history``). With no ``applied`` audit row (an old
    import) the line drops the date. A list passes ``company_history`` (one ``fetch_company_history``
    for the request); with none, the line fetches it. A list also passes ``applied_days`` (one
    ``applied_days`` call), so the line runs no query; with none, it runs :func:`_applied_day` per entry.
    """
    history = company_history if company_history is not None else fetch_company_history(db)
    entries = history_for_row(row, history)["entries"]
    if not entries:
        return ""
    dated = [
        (
            applied_days.get(e["fingerprint"]) if applied_days is not None else _applied_day(db, e["fingerprint"], tz),
            e,
        )
        for e in entries
    ]
    # The newest applied day first; an entry with no date sorts last.
    dated.sort(key=lambda pair: pair[0] or date.min, reverse=True)
    day, entry = dated[0]
    title = job_story.display_title(entry["title"], True)
    prefix = f"You applied here before: {title}"
    if day is None:
        return f"{prefix}."
    current = today if today is not None else today_local(tz)
    days = max((current - day).days, 0)
    if days == 0:
        return f"{prefix}, today."
    if days == 1:
        return f"{prefix}, yesterday."
    return f"{prefix}, {days} days ago."


def card_facts(db: sqlite3.Connection, row: sqlite3.Row, *, group: str, today: date | None = None) -> CardFacts:
    """The facts for one card, all from the ``jobs`` row. None is a score.

    ``group`` is the queue item's group. A "check" card has no "Why it matched": the job was not
    judged a match, so its card says why it needs a look and nothing about a fit.
    """
    synthetic = bool(row["synthetic"])
    return CardFacts(
        place=places.summary(row["location"], row["other_locations"]),
        work_mode=job_story.work_mode(row["remote_status"], row["location"]),
        found=job_story.found_ago(row["created_at"], today=today),
        posted=job_story.posted_on(row["posted_at"], today=today),
        pay=(row["comp_estimate"] or "").strip(),
        people=PEOPLE_YOU_KNOW if (row["known_contacts"] or "").strip() else "",
        why=""
        if group == "check"
        else job_story.why_it_matched(row["strengths_alignment"], row["ai_notes"], synthetic=synthetic),
        applied_before=applied_before_line(db, row, today=today),
    )
