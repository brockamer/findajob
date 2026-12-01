"""What needs the user: the Next steps rules (#1404, D2 and D5 to D8).

Plain Python over a connection. Each rule reads the same condition the All jobs chip of that name
reads (``all_jobs.view_where``), so a card count and the chip it belongs to cannot disagree. A rule
returns frozen :class:`Step` values: the words the page shows and the buttons. No route is imported
here, and every button is a link (D4): the page that already does the job answers it.

This part holds the job steps:

- decide on the new matches (D5);
- research done and drafts ready, split from the Ready chip (D7);
- researching, including a job whose drafts are being written (D7);
- interviewing, with or without a prep pack (D8);
- no reply, 14 to 21 days after applying (D6).

A kind with more than :data:`PER_KIND_MAX` jobs shows one summary card that links to the matching list.
Every visible string is a constant below, and every one is in the plan's string table (2026-12-01).
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import date
from pathlib import Path

from findajob.background_tasks import running_prep_sql
from findajob.timeutil import local_zoneinfo, parse_utc
from findajob.web import all_jobs, decide, job_documents, job_story, new_matches
from findajob.web.folder_resolver import resolve_folder
from findajob.web.return_to import DECIDE_PATH, job_page_url

PER_KIND_MAX = 3
NO_REPLY_MIN_DAYS = 14
NO_REPLY_MAX_DAYS = 21

# The step kinds. ``Step.kind`` is one of these.
DECIDE = "decide"
INTERVIEWING = "interviewing"
DRAFTS = "drafts"
RESEARCH_DONE = "research_done"
NO_REPLY = "no_reply"
RESEARCHING = "researching"

# ── Words (the plan's string table, rows 7 to 19 and 23 to 27) ─────────────────

DECIDE_TITLE = "Decide on {n} new matches"
DECIDE_TITLE_ONE = "Decide on 1 new match"
DECIDE_LINE = "{parts}."
DECIDE_MORE = " {k} more need a look."
DECIDE_MORE_ONE = " 1 more needs a look."
CHECK_TITLE = "Have a look at {k} jobs"
CHECK_TITLE_ONE = "Have a look at 1 job"
CHECK_LINE = "findajob wasn't sure about these."
CHECK_LINE_ONE = "findajob wasn't sure about this one."
START_DECIDING = "Start deciding"

INTERVIEWING_TITLE = "Interviewing at {company}"
INTERVIEWING_PACK = "Your prep pack is ready."
INTERVIEWING_WRITING = "findajob is writing your interview notes."
OPEN_PREP_PACK = "Open prep pack"

DRAFTS_TITLE = "Drafts ready for {company}"
DRAFTS_REST = "Review the resume and cover letter, send them, then mark it applied."
REVIEW_AND_SEND = "Review and send"

RESEARCH_DONE_TITLE = "Research done: {company}"
RESEARCH_DONE_REST = "Read the briefing, then decide whether to write the application."
READ_BRIEFING = "Read briefing"

NO_REPLY_TITLE = "No reply from {company} in {days} days"
NO_REPLY_REST = "Follow up, or record that they passed."

RESEARCHING_TITLE = "Researching {company}"
WRITING_DRAFTS_TITLE = "Writing drafts for {company}"
RESEARCHING_REST = "This page updates when it's done."

OPEN = "Open"
SEE_THEM = "See them"

SUMMARY_INTERVIEWING = "Interviewing at {n} companies"
SUMMARY_DRAFTS = "Drafts ready for {n} jobs"
SUMMARY_RESEARCH_DONE = "Research done for {n} jobs"
SUMMARY_NO_REPLY = "No reply from {n} companies in two weeks"
SUMMARY_RESEARCHING = "Researching {n} jobs"

# The icon and the tone of the icon tile, per kind. Decoration only: the tile is ``aria-hidden``.
_LOOK: dict[str, tuple[str, str]] = {
    DECIDE: ("★", ""),
    INTERVIEWING: ("★", "good"),
    DRAFTS: ("✉", "violet"),
    RESEARCH_DONE: ("✓", ""),
    NO_REPLY: ("!", "warn"),
    RESEARCHING: ("…", "neutral"),
}


@dataclass(frozen=True)
class Action:
    """One button: a link. ``kind`` is the button macro's style (``primary``, ``ghost`` or ``""``)."""

    label: str
    href: str
    kind: str = ""
    external: bool = False  # opens in a new tab, with ``rel="noopener"``


@dataclass(frozen=True)
class Step:
    """One card: an icon, a title, one line and its buttons.

    ``kind`` names the rule that made it and ``key`` is stable across requests (a fingerprint, or
    ``<kind>:all`` for a summary card), so the digest of a page changes only when a card does.
    """

    kind: str
    key: str
    title: str
    line: str
    actions: tuple[Action, ...]
    icon: str = ""
    tone: str = ""


@dataclass(frozen=True)
class ReadySteps:
    """The Ready chip's jobs, split: ``research_done`` and ``drafts``, each capped on its own.

    ``writing`` holds the jobs of the chip whose drafts are still being written, as "Writing drafts for"
    cards (uncapped: the prep concurrency cap bounds them). They belong to the Researching group, so
    the caller hands them to :func:`researching_steps`.
    """

    research_done: tuple[Step, ...]
    drafts: tuple[Step, ...]
    writing: tuple[Step, ...] = ()


@dataclass(frozen=True)
class _Job:
    id: str
    fingerprint: str
    title: str
    company: str
    stage: str
    stage_updated: str | None
    stage_at: str  # when it reached its stage, as a sortable text (``_STAGE_AT``)
    running: bool  # a prep-kind task is running for the job
    phase_b: bool  # a ``prep_phase_b`` task is running for the job
    notes_running: bool  # an ``interview_prep`` task is running for the job


# One EXISTS per flag, in the SELECT, so a list costs one statement however many jobs it holds.
_PHASE_B_SQL = (
    "EXISTS (SELECT 1 FROM background_tasks WHERE job_id = jobs.id AND status = 'running' AND kind = 'prep_phase_b')"
)
_INTERVIEW_PREP_SQL = (
    "EXISTS (SELECT 1 FROM background_tasks WHERE job_id = jobs.id AND status = 'running' AND kind = 'interview_prep')"
)
# When the job reached its stage: ``stage_updated``, or the day it was found when that is empty.
_STAGE_AT = "COALESCE(datetime(jobs.stage_updated), datetime(jobs.created_at))"
_COLUMNS = (
    "jobs.id, jobs.fingerprint, jobs.title, jobs.company, jobs.stage, jobs.stage_updated, "
    f"{_STAGE_AT}, {running_prep_sql('jobs.id')}, {_PHASE_B_SQL}, {_INTERVIEW_PREP_SQL}, jobs.synthetic"
)
_WAITING_LONGEST = f"{_STAGE_AT} ASC, jobs.id ASC"
_NEWEST_FIRST = f"{_STAGE_AT} DESC, jobs.id DESC"


def _jobs(db: sqlite3.Connection, where: all_jobs.Where, order_by: str, extra: str = "") -> list[_Job]:
    sql, params = where
    rows = db.execute(f"SELECT {_COLUMNS} FROM jobs WHERE ({sql}){extra} ORDER BY {order_by}", params).fetchall()
    jobs = [
        _Job(
            id=str(r[0]),
            fingerprint=str(r[1]),
            title=job_story.display_title(str(r[2] or ""), bool(r[10])),
            company=str(r[3] or ""),
            stage=str(r[4]),
            stage_updated=r[5],
            stage_at=str(r[6] or ""),
            running=bool(r[7]),
            phase_b=bool(r[8]),
            notes_running=bool(r[9]),
        )
        for r in rows
    ]
    # A posting with neither a company nor a title has nothing to show on a card, so it gets none.
    return [j for j in jobs if j.company or j.title]


# ── Building blocks ───────────────────────────────────────────────────────────


def _step(kind: str, key: str, title: str, line: str, *actions: Action) -> Step:
    icon, tone = _LOOK[kind]
    return Step(kind=kind, key=key, title=title, line=line, actions=actions, icon=icon, tone=tone)


def _who(job: _Job) -> str:
    """The company, or the title for a posting that names none."""
    return job.company or job.title


def _line(job: _Job, rest: str = "") -> str:
    """``"{Title}. {rest}"``, or just ``rest`` when the job has no title."""
    if not job.title:
        return rest
    return f"{job.title}. {rest}" if rest else f"{job.title}."


def _open_job(job: _Job, label: str = OPEN, kind: str = "primary") -> Action:
    return Action(label, job_page_url(job.fingerprint), kind)


def _kind_cards(
    jobs: Sequence[_Job], per_job: Callable[[_Job], Step], summary: Callable[[int], Step]
) -> tuple[Step, ...]:
    """One card per job, or one summary card for the kind when it holds more than ``PER_KIND_MAX``."""
    if len(jobs) > PER_KIND_MAX:
        return (summary(len(jobs)),)
    return tuple(per_job(j) for j in jobs)


def _summary(kind: str, title: str, view_id: str, button_kind: str = "primary") -> Step:
    return _step(kind, f"{kind}:all", title, "", Action(SEE_THEM, all_jobs.view_url(view_id), button_kind))


# ── Decide (D5) ───────────────────────────────────────────────────────────────


def decide_step(db: sqlite3.Connection, kept: frozenset[str] | None = None) -> Step | None:
    """ "Decide on N new matches", or ``None`` when the deck is empty.

    N is the deck's match group (strong plus good), which is the New chip's count. The check group
    adds a clause to the line and never changes N. With no match and some check cards, the step says
    to have a look, because "Decide on 0 new matches" would be wrong while the deck still has cards.
    """
    strong, good, check = new_matches.counts(new_matches.load_queue(db, kept))
    matches = strong + good
    action = Action(START_DECIDING, DECIDE_PATH, "primary")
    if matches:
        title = DECIDE_TITLE_ONE if matches == 1 else DECIDE_TITLE.format(n=matches)
        parts = ", ".join(p for p in (f"{strong} strong" if strong else "", f"{good} good" if good else "") if p)
        line = DECIDE_LINE.format(parts=parts)
        if check:
            line += DECIDE_MORE_ONE if check == 1 else DECIDE_MORE.format(k=check)
        return _step(DECIDE, DECIDE, title, line, action)
    if check:
        title = CHECK_TITLE_ONE if check == 1 else CHECK_TITLE.format(k=check)
        return _step(DECIDE, DECIDE, title, CHECK_LINE_ONE if check == 1 else CHECK_LINE, action)
    return None


# ── Ready, split (D7) ─────────────────────────────────────────────────────────


def ready_steps(db: sqlite3.Connection, kept: frozenset[str]) -> ReadySteps:
    """The Ready chip's jobs as research done and drafts ready, oldest waiting first.

    A job in the chip whose prep is still running (a ``--phase=all`` run in its Phase B) is in
    neither: it is a "Writing drafts for" card in ``writing``, which :func:`researching_steps` shows.
    So research done, drafts and ``writing`` add up to the chip's count. The Ready query runs once.
    """
    ready = _jobs(db, all_jobs.view_where("ready", kept), _WAITING_LONGEST)
    idle = [j for j in ready if not j.running]
    drafts = [j for j in idle if j.stage == "materials_drafted"]
    done = [j for j in idle if j.stage != "materials_drafted"]
    return ReadySteps(
        research_done=_kind_cards(
            done,
            lambda j: _step(
                RESEARCH_DONE,
                j.fingerprint,
                RESEARCH_DONE_TITLE.format(company=_who(j)),
                _line(j, RESEARCH_DONE_REST),
                _open_job(j, READ_BRIEFING),
            ),
            lambda n: _summary(RESEARCH_DONE, SUMMARY_RESEARCH_DONE.format(n=n), "ready"),
        ),
        drafts=_kind_cards(
            drafts,
            lambda j: _step(
                DRAFTS,
                j.fingerprint,
                DRAFTS_TITLE.format(company=_who(j)),
                _line(j, DRAFTS_REST),
                _open_job(j, REVIEW_AND_SEND),
            ),
            lambda n: _summary(DRAFTS, SUMMARY_DRAFTS.format(n=n), "ready"),
        ),
        writing=tuple(_researching_card(j, writing=True) for j in ready if j.running),
    )


# ── Researching (D7) ──────────────────────────────────────────────────────────


def _researching_card(job: _Job, *, writing: bool) -> Step:
    title = (WRITING_DRAFTS_TITLE if writing else RESEARCHING_TITLE).format(company=_who(job))
    return _step(RESEARCHING, job.fingerprint, title, _line(job, RESEARCHING_REST), _open_job(job, kind="ghost"))


def researching_steps(db: sqlite3.Connection, kept: frozenset[str], writing: tuple[Step, ...] = ()) -> tuple[Step, ...]:
    """The jobs being researched, then the cards for Ready jobs whose drafts are being written.

    The first part is the Researching chip's jobs (``prep_in_progress``): "Writing drafts for" while a
    Phase B task runs, "Researching" otherwise. More than ``PER_KIND_MAX`` of them become one summary
    card, so its number is the chip's count and its link opens that chip's list. ``writing`` is
    ``ReadySteps.writing``; those cards follow, uncapped, because the prep concurrency cap bounds them.
    Nothing is asked of the user, so the buttons are not primary.
    """
    jobs = _jobs(db, all_jobs.view_where("researching", kept), _WAITING_LONGEST)
    cards = _kind_cards(
        jobs,
        lambda j: _researching_card(j, writing=j.phase_b),
        lambda n: _summary(RESEARCHING, SUMMARY_RESEARCHING.format(n=n), "researching", "ghost"),
    )
    return cards + tuple(writing)


# ── Interviewing (D8) ─────────────────────────────────────────────────────────


def _has_prep_pack(db: sqlite3.Connection, job: _Job, companies_root: Path) -> bool:
    """True when the job's folder holds interview documents. No folder, or one that cannot be read, is no pack."""
    try:
        folder = resolve_folder(job.fingerprint, db, companies_root)
        if folder is None:
            return False
        files = job_documents.list_folder(folder)
    except OSError:
        return False
    return job_documents.has_kind(job_documents.documents_by_step(files), "interviewing")


def interviewing_steps(db: sqlite3.Connection, kept: frozenset[str], companies_root: Path) -> tuple[Step, ...]:
    """One card per interview, newest first. A pack is looked for only on the (at most three) per-job cards."""
    jobs = _jobs(db, all_jobs.view_where("interviewing", kept), _NEWEST_FIRST)

    def card(job: _Job) -> Step:
        if _has_prep_pack(db, job, companies_root):
            rest, button = INTERVIEWING_PACK, OPEN_PREP_PACK
        elif job.notes_running:
            rest, button = INTERVIEWING_WRITING, OPEN
        else:
            rest, button = "", OPEN
        return _step(
            INTERVIEWING,
            job.fingerprint,
            INTERVIEWING_TITLE.format(company=_who(job)),
            _line(job, rest),
            _open_job(job, button),
        )

    return _kind_cards(jobs, card, lambda n: _summary(INTERVIEWING, SUMMARY_INTERVIEWING.format(n=n), "interviewing"))


# ── No reply (D6) ─────────────────────────────────────────────────────────────


def no_reply_steps(
    db: sqlite3.Connection, kept: frozenset[str], today: date, tz: str | None = None
) -> tuple[Step, ...]:
    """Applications with no answer for 14 to 21 days, most days first.

    A job qualifies when it is in the Applied chip and still ``applied`` (a reply moves it to
    ``response_received``, which ends the wait). The clock starts at the newest ``applied`` audit
    day in the stack's zone, so a re-apply restarts it. With no audit row it starts at the day of
    ``stage_updated``; with neither the job has no step. Outreach (``synthetic``) counts like any other.
    """
    jobs = _jobs(db, all_jobs.view_where("applied", kept), "jobs.id ASC", " AND jobs.stage = 'applied'")
    applied = decide.applied_days(db, tz)
    zone = local_zoneinfo(tz)
    aged: list[tuple[int, _Job]] = []
    for job in jobs:
        day = applied.get(job.fingerprint)
        if day is None:
            moment = parse_utc(job.stage_updated)
            if moment is None:
                continue
            day = moment.astimezone(zone).date()
        days = (today - day).days
        if NO_REPLY_MIN_DAYS <= days <= NO_REPLY_MAX_DAYS:
            aged.append((days, job))
    aged.sort(key=lambda pair: (-pair[0], pair[1].id))
    if len(aged) > PER_KIND_MAX:
        return (_summary(NO_REPLY, SUMMARY_NO_REPLY.format(n=len(aged)), "applied"),)
    return tuple(
        _step(
            NO_REPLY,
            job.fingerprint,
            NO_REPLY_TITLE.format(company=_who(job), days=days),
            _line(job, NO_REPLY_REST),
            _open_job(job),
        )
        for days, job in aged
    )
