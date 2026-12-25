"""The story of one job, as dated steps (#1400).

Plain Python, no FastAPI and no templates. The job page route calls this module to
turn a ``jobs`` row and its ``audit_log`` stage history into the words and dates the
page shows: a status pill, the steps (Found, Researched, Drafts written, Applied or
Outreach, Interviewing, Offer, or a closing step), the header line and the details.

The stage codes never reach the user. Everything here maps them to plain words.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from typing import Any, Literal

from findajob import places
from findajob.classification import is_fetch_placeholder
from findajob.timeutil import local_zoneinfo, parse_utc, today_local
from findajob.web import queue_words

# All values of the ``jobs.stage`` CHECK list (migration 0017).
STAGES: tuple[str, ...] = (
    "discovered",
    "enriched",
    "scored",
    "manual_review",
    "prep_in_progress",
    "briefing_ready",
    "materials_drafted",
    "waitlisted",
    "applied",
    "response_received",
    "interview",
    "offer",
    "rejected",
    "not_selected",
    "withdrawn",
    "withdrawn_fallback",
)

# Stages where the job's story has ended (or is parked). They get a closing step.
_CLOSED_STAGES = frozenset({"rejected", "not_selected", "withdrawn", "withdrawn_fallback", "waitlisted"})


# ── status pill ────────────────────────────────────────────────────────────────

# The All jobs chip of the same name, and the pill a job to check wears.
CHECK_LABEL = "Check this one"
# The All jobs chip of the same name, and the pill every archived row wears (#1465).
ARCHIVED_LABEL = "Archived"
# What a batch archive says when it is done, and when its undo finds nothing (#1466, #1485). Here because
# the sweep page's route and ``next_steps`` both read them.
ARCHIVED_ONE = "Archived 1 job. It's in the Archived list on All jobs."
ARCHIVED_MANY = "Archived {n} jobs. They're in the Archived list on All jobs."
NOTHING_TO_UNDO = "Nothing to undo. Those jobs are already back in your lists."
# The pill of an offer the user accepted (#1468): the job page, and the lists unless it is archived.
OFFER_ACCEPTED_LABEL = "Offer accepted"


def status_pill(
    stage: str,
    *,
    synthetic: bool = False,
    dupe: bool = False,
    has_briefing: bool = False,
    drafting: bool = False,
    set_aside: bool = False,
    accepted: bool = False,
    match_group: Literal["new", "check", "other", "archived"] = "new",
    queue: Literal["in_line", "held"] | None = None,
) -> tuple[str, str]:
    """Return (label, tone) for a stage. Never a raw code; an unknown stage reads "New".

    ``set_aside`` marks a closed job that triage closed itself (a duplicate still reads
    "Already listed"); it changes only the ``rejected`` stage. ``accepted`` marks an offer the
    user accepted (:data:`findajob.actions.OFFER_ACCEPTED_SQL`); it changes only the ``offer`` stage.

    ``match_group`` says which All jobs chip holds the job: ``all_jobs`` computes it with the
    chips' own rule. A job to check reads "Check this one". A job no chip holds that would
    otherwise read "New" (a scored job outside the New chip) gets an empty label, which the
    template skips; no other stage reads differently. A job in the Archived chip reads "Archived"
    whatever its stage (#1465): its story line still says where it stood. The default, "new", is for
    a caller with no chip (the job page): it keeps "New".

    ``queue`` says the job waits in the prep queue (#1523): it reads "Queued" or, held, "Waiting"
    at any stage. Only "Archived" comes before it.
    """
    if match_group == "archived":
        return (ARCHIVED_LABEL, "")
    if queue == "in_line":
        return (queue_words.QUEUED, "accent")
    if queue == "held":
        return (queue_words.WAITING, "warn")
    if match_group == "check":
        return (CHECK_LABEL, "")
    if stage == "scored" and match_group == "other" and not has_briefing:
        return ("", "")
    if stage == "scored" and has_briefing:
        return ("Briefing ready", "accent")
    if stage == "prep_in_progress":
        return ("Writing drafts…" if drafting else "Researching…", "accent")
    if stage == "briefing_ready":  # a full Redo writes the drafts here
        return ("Writing drafts…" if drafting else "Briefing ready", "accent")
    if stage == "materials_drafted":
        return ("Drafts ready", "accent")
    if stage in ("applied", "response_received"):
        return ("Outreach" if synthetic else "Applied", "good")
    if stage == "interview":
        return ("Interviewing", "violet")
    if stage == "offer":
        return (OFFER_ACCEPTED_LABEL if accepted else "Offer", "good")
    if stage == "rejected":
        if dupe:
            return ("Already listed", "")
        return ("findajob set this one aside" if set_aside else "You passed", "")
    if stage == "not_selected":
        return ("They passed", "")
    if stage == "withdrawn":
        return ("Withdrew", "")
    if stage == "waitlisted":
        return ("Later", "warn")
    if stage == "withdrawn_fallback":
        return ("Backup", "")
    return ("New", "")


# ── stage history ──────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class StageChange:
    stage: str
    at: datetime | None
    changed_by: str | None


def load_stage_history(db: sqlite3.Connection, job_id: str) -> list[StageChange]:
    """The job's stage changes in order. Timestamps are read by ``parse_utc``, which
    accepts both the audit log's space format and the ISO-T format of ``jobs``."""
    rows = db.execute(
        "SELECT new_value, changed_at, changed_by FROM audit_log "
        "WHERE job_id=? AND field_changed='stage' ORDER BY changed_at, id",
        (job_id,),
    ).fetchall()
    return [StageChange(stage=r[0] or "", at=parse_utc(r[1]), changed_by=r[2]) for r in rows]


# ── milestones ─────────────────────────────────────────────────────────────────

# Story order. The position of a key is its index + 1.
_MILESTONE_KEYS: tuple[str, ...] = ("researched", "drafts", "applied", "interviewing", "offer")

_STAGE_POSITION: dict[str, int] = {
    "discovered": 0,
    "enriched": 0,
    "scored": 0,
    "manual_review": 0,
    "briefing_ready": 1,
    "materials_drafted": 2,
    "applied": 3,
    "response_received": 3,
    "interview": 4,
    "offer": 5,
}


def reached_milestones(
    history: Sequence[StageChange],
    *,
    current_stage: str,
    stage_updated: str | None,
    has_briefing: bool,
    has_drafts: bool,
    has_interview_pack: bool,
) -> dict[str, datetime | None]:
    """Which story steps the job reached, each with the time of its latest entry.

    Replays the stage history. A stage at position p drops every milestone above p.
    For p > 0 it sets milestone p to that row's time only on a forward move (p is
    above the highest step reached so far) or when the step has no date yet, so a
    re-apply after an un-apply takes the newest date, while a move back (un-interview,
    un-apply, promote from Backup, a failed Phase B, a Regenerate) does not re-date the
    step it returns to. A Regenerate (``prep_in_progress``) drops the drafts and
    everything after. Closed stages change nothing. Documents on disk fill gaps
    without a date. The current stage's own step is always present.
    """
    reached: dict[int, datetime | None] = {}
    for change in history:
        if change.stage == "prep_in_progress":
            reached = {p: t for p, t in reached.items() if p < 2}
            continue
        pos = _STAGE_POSITION.get(change.stage)
        if pos is None:
            continue  # closed or unknown: no change
        forward = pos > max(reached, default=0)
        reached = {p: t for p, t in reached.items() if p <= pos}
        if pos > 0 and (forward or reached.get(pos) is None):
            reached[pos] = change.at

    for present, pos in ((has_briefing, 1), (has_drafts, 2), (has_interview_pack, 4)):
        if present and pos not in reached:
            reached[pos] = None

    current_pos = _STAGE_POSITION.get(current_stage, 0)
    if current_pos > 0 and reached.get(current_pos) is None:
        reached[current_pos] = parse_utc(stage_updated)

    if current_stage in ("not_selected", "withdrawn", "withdrawn_fallback") and 3 not in reached:
        reached[3] = None

    return {_MILESTONE_KEYS[p - 1]: reached[p] for p in sorted(reached)}


def end_step(
    history: Sequence[StageChange],
    current_stage: str,
    stage_updated: str | None,
    *,
    synthetic: bool,
    dupe: bool,
    reject_reason: str | None,
    set_aside: bool = False,
) -> tuple[str, datetime | None, str] | None:
    """The closing step for a closed stage: (label, when, reason), else ``None``.

    ``when`` is the latest history row into the current stage, else ``stage_updated``.
    The reason is the words stored with the pass or withdrawal. A duplicate and a job findajob
    set aside itself have none.
    """
    if current_stage not in _CLOSED_STAGES:
        return None
    label, _tone = status_pill(current_stage, synthetic=synthetic, dupe=dupe, set_aside=set_aside)
    when: datetime | None = None
    for change in history:
        if change.stage == current_stage:
            when = change.at  # latest wins (history is in order)
    if when is None:
        when = parse_utc(stage_updated)
    reason = "" if dupe or set_aside else (reject_reason or "").strip()
    return (label, when, reason)


def current_step_key(stage: str) -> str | None:
    """The key of the step that shows where the job is now, or ``None`` when it has none.

    A closed stage is the ``end`` step. A Regenerate in progress is Researched (the
    briefing stands, the drafts are being redone). A stage before research has no step.
    """
    if stage in _CLOSED_STAGES:
        return "end"
    if stage == "prep_in_progress":
        return "researched"
    pos = _STAGE_POSITION.get(stage, 0)
    return _MILESTONE_KEYS[pos - 1] if pos > 0 else None


# ── dates ──────────────────────────────────────────────────────────────────────


def format_day(dt: datetime | date | None, *, tz: str | None = None, today: date | None = None) -> str:
    """ "Mar 10" in the stack's zone, with the year ("Mar 10, 2025") when it is not this year."""
    if dt is None:
        return ""
    if isinstance(dt, datetime):
        aware = dt if dt.tzinfo is not None else dt.replace(tzinfo=UTC)
        d = aware.astimezone(local_zoneinfo(tz)).date()
    else:
        d = dt
    current = today if today is not None else today_local(tz)
    text = f"{d:%b} {d.day}"
    if d.year != current.year:
        text += f", {d.year}"
    return text


# ── header and detail wording ──────────────────────────────────────────────────


def display_title(title: str | None, synthetic: bool) -> str:
    text = title or ""
    if synthetic and text.startswith("[SPEC] "):
        return text[len("[SPEC] ") :]
    return text


_REMOTE_WORDS = {"remote": "Remote", "hybrid": "Hybrid", "onsite": "On-site", "on-site": "On-site"}


def work_mode(remote_status: str | None, location: str | None) -> str:
    """ "Remote", "Hybrid" or "On-site", or "" when unknown or when the place already says it."""
    place = (location or "").strip()
    arrangement = _REMOTE_WORDS.get((remote_status or "").strip().lower(), "")
    # Locations such as "Remote" or "Springfield (Hybrid)" already say it; don't repeat it.
    if arrangement and arrangement.lower() in place.lower():
        return ""
    return arrangement


def where_line(
    company: str | None, location: str | None, remote_status: str | None, other_locations: str | None = None
) -> str:
    place = places.summary(location, other_locations)
    parts = [(company or "").strip(), place, work_mode(remote_status, location)]
    return " · ".join(p for p in parts if p)


def days_ago(moment: datetime | str | None, *, today: date | None = None, tz: str | None = None) -> str:
    """ "today", "yesterday" or "N days ago", counted in the stack's zone.

    A stamp that is missing or unreadable gives ""; one in the future counts as today.
    """
    parsed = _to_datetime(moment)
    if parsed is None:
        return ""
    aware = parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)
    day = aware.astimezone(local_zoneinfo(tz)).date()
    current = today if today is not None else today_local(tz)
    days = max((current - day).days, 0)
    if days == 0:
        return "today"
    if days == 1:
        return "yesterday"
    return f"{days} days ago"


def found_ago(created_at: datetime | str | None, *, today: date | None = None, tz: str | None = None) -> str:
    """ "Found today", "Found yesterday" or "Found N days ago", counted in the stack's zone.

    A stamp that is missing or unreadable gives ""; one in the future counts as today.
    """
    ago = days_ago(created_at, today=today, tz=tz)
    return f"Found {ago}" if ago else ""


def posted_on(posted_at: str | None, *, today: date | None = None, tz: str | None = None) -> str:
    """ "Posted Dec 16", the day in the stack's zone, or "" for a job without a posting date (#1135)."""
    day = format_day(parse_utc(posted_at), tz=tz, today=today)
    return f"Posted {day}" if day else ""


# The first words of the fixed sentences the pre-filter and the scorer write in place of
# a real explanation (scorer_prefilter.py, scoring.py). They say how a row was handled,
# not why it fits, so the page leaves them out.
_MACHINE_EXPLANATIONS: tuple[str, ...] = (
    "Hard reject",
    "Excluded employer",
    "Location mismatch",
    "Title is directionally in-domain",
    "LLM failed",
)


def why_it_matched(strengths_alignment: str | None, ai_notes: str | None, *, synthetic: bool) -> str:
    text = ((ai_notes if synthetic else strengths_alignment) or "").strip()
    if text.startswith(_MACHINE_EXPLANATIONS):
        return ""
    return text


_FOUND_ON: dict[str, str] = {
    # LinkedIn, Indeed, Bing and the other boards the job-board feeds search
    "jobsapi_linkedin": "LinkedIn",
    "gmail_linkedin": "LinkedIn",
    "jobsapi_indeed": "Indeed",
    "gmail_indeed": "Indeed",
    "jobsapi_bing": "Bing",
    "gmail_ziprecruiter": "ZipRecruiter",
    "gmail_google": "Google Jobs",
    "jsearch": "Google Jobs",
    # The job-alert email reader. "gmail" is the adapter's own label; rows carry a
    # gmail_<site> label, but the adapter-level name reads the same as an unknown site.
    "gmail": "A job alert email",
    "gmail_unknown": "A job alert email",
    # Employer applicant systems: the posting came from the company's own page
    "greenhouse_json": "The company's careers page",
    "lever_json": "The company's careers page",
    "ashby_json": "The company's careers page",
    "workday_cxs": "The company's careers page",
    "gem_graphql": "The company's careers page",
    # Remote boards, by their own name
    "remotive_json": "Remotive",
    "remoteok_json": "Remote OK",
    "himalayas_json": "Himalayas",
    "jobicy_json": "Jobicy",
    "wwr_rss": "We Work Remotely",
    "hn_whoishiring": "Hacker News",
    "algora_bounties": "Algora",
    # Added by the user
    "web_manual": "You added it",
    "web_speculative": "You found it through outreach",
}


def found_on(source: str | None) -> str:
    return _FOUND_ON.get(source or "", "A job site")


# ── steps ──────────────────────────────────────────────────────────────────────


@dataclass
class Step:
    key: str
    title: str
    text: str
    current: bool = False
    documents: list[Any] = field(default_factory=list)
    extra: dict[str, Any] = field(default_factory=dict)


_NO_DOCS: Mapping[str, list[Any]] = {}

_APPLIED_NOTE = "Edits here don't change what they received."


def _to_datetime(value: datetime | str | None) -> datetime | None:
    if isinstance(value, datetime):
        return value
    return parse_utc(value)


def build_steps(
    *,
    created_at: datetime | str | None,
    why: str,
    milestones: Mapping[str, datetime | None],
    end: tuple[str, datetime | None, str] | None,
    synthetic: bool,
    sent_on: date | None,
    docs_by_step: Mapping[str, list[Any]] = _NO_DOCS,
    tz: str | None = None,
    today: date | None = None,
    current_key: str | None = None,
    posted_at: str | None = None,
) -> list[Step]:
    """The page's steps in story order.

    The step whose key is ``current_key`` is the current step; with no such step
    (or no key) the last one is.

    Step keys: ``posted`` (only with a ``posted_at``), ``found``, ``researched``, ``drafts``,
    ``applied``, ``interviewing``, ``offer``, ``end``. Documents attach to the step whose key they share.
    ``created_at`` may be a stored timestamp string or a datetime.
    """

    def day(value: datetime | date | None) -> str:
        return format_day(value, tz=tz, today=today)

    def titled(base: str, value: datetime | date | None) -> str:
        text = day(value)
        return f"{base} {text}" if text else base

    steps: list[Step] = []
    if posted := posted_on(posted_at, tz=tz, today=today):
        steps.append(Step("posted", posted, ""))
    steps.append(Step("found", titled("Found", _to_datetime(created_at)), why))

    for key in _MILESTONE_KEYS:
        if key not in milestones:
            continue
        when = milestones[key]
        if key == "researched":
            steps.append(Step(key, titled("Researched", when), ""))
        elif key == "drafts":
            steps.append(Step(key, titled("Drafts written", when), ""))
        elif key == "applied":
            sent = day(sent_on if sent_on is not None else when)
            text = f"Sent on {sent}. {_APPLIED_NOTE}" if sent else _APPLIED_NOTE
            steps.append(Step(key, titled("Outreach" if synthetic else "Applied", when), text))
        elif key == "interviewing":
            steps.append(Step(key, titled("Interviewing", when), ""))
        else:
            steps.append(Step(key, titled("Offer", when), ""))

    if end is not None:
        label, when, reason = end
        steps.append(Step("end", titled(label, when), reason))

    for step in steps:
        step.documents = list(docs_by_step.get(step.key, []))
    (next((s for s in steps if s.key == current_key), None) or steps[-1]).current = True
    return steps


def posting_text(raw: str | None) -> str:
    """The stored posting as the pages show it: stripped, or "" when there is none to read.

    A blank text and a fetch placeholder (``[ERROR fetching JD: …]`` and the like) both read as
    no posting, so a page says "No description saved for this job." instead of the stand-in line.
    """
    text = (raw or "").strip()
    return "" if is_fetch_placeholder(text) else text
