"""What needs the user: the Next steps rules (#1404, D2 and D5 to D8).

Plain Python over a connection. Each rule reads the same condition the All jobs chip of that name
reads (``all_jobs.view_where``), so a card count and the chip it belongs to cannot disagree. A job
with no company and no title gets no card of its own but is counted in every summary, so a summary's
number is its chip's (no reply counts the aged part of the Applied chip). A rule
returns frozen :class:`Step` values: the words the page shows and the buttons. No route module is
imported here and no request is read. The one route-module import is indirect: :mod:`findajob.web.spending`
takes ``format_cost`` from ``routes.settings_models``, which loads FastAPI with it. Every button is a
link (D4): the page that already does the job answers it.

This part holds the job steps:

- decide on the new matches (D5);
- research done and drafts ready, split from the Ready chip (D7);
- researching, including a job whose drafts are being written (D7);
- interviewing, with or without a prep pack (D8);
- no reply, 14 to 21 days after applying (D6).

It also holds findajob's own questions and the rest of the page (D2, D3, D9 to D11):

- possible rejection emails and suggested rules, which ask the user a question;
- the money cards (budget, credit), the new-version card and the setup card, from plain values the route reads;
- the count strip, the greeting, the empty states, the in-flight flag and the digest;
- :func:`build`, which assembles all of it into one :class:`Home`.

A kind with more than :data:`PER_KIND_MAX` jobs shows one summary card that links to the matching list.
Every visible string is a constant below, and every one is in the plan's string table (2026-12-01).
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from findajob import cost_rollups
from findajob.background_tasks import PREP_TASK_KINDS, running_prep_sql
from findajob.openrouter_credits import CreditLookup
from findajob.timeutil import local_tz, local_zoneinfo, parse_utc
from findajob.web import all_jobs, decide, job_actions, job_documents, job_story, new_matches, spending, update_check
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
REJECTION = "rejection"
RULE = "rule"
MONEY = "money"
UPDATE = "update"
SETUP = "setup"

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

SUMMARY_INTERVIEWING = "Interviewing for {n} jobs"
SUMMARY_DRAFTS = "Drafts ready for {n} jobs"
SUMMARY_RESEARCH_DONE = "Research done for {n} jobs"
SUMMARY_NO_REPLY = "No reply on {n} jobs in two weeks"
SUMMARY_RESEARCHING = "Researching {n} jobs"

# Findajob's questions and the Also group (plan rows 20 to 36 and the 2026-12-01 rulings).
REJECTION_TITLE = "Help findajob learn: is this a rejection?"
REJECTION_LINE = "\u201c{subject}\u201d from {company} looks like a no for {title}."
REJECTION_LINE_COMPANY = "\u201c{subject}\u201d from {company} looks like a no."
REJECTION_LINE_SUBJECT = "\u201c{subject}\u201d looks like a no."
SUMMARY_REJECTION = "Help findajob learn: {n} emails look like rejections"
ANSWER = "Answer"
ANSWER_THEM = "Answer them"
SUBJECT_MAX = 80

RULE_TITLE_ONE = "findajob suggests a rule"
RULE_TITLE = "findajob suggests {n} rules"
RULE_LINE = "Based on jobs you passed on. Nothing is hidden until you say yes."
HAVE_A_LOOK = "Have a look"

# The notices after an action on this page (#1406c, plan rows 26, 27 and 30). A finished step shows
# as its card leaving, so the only ``done`` code is the update request.
UPDATE_STARTED = "Update requested. findajob restarts in a minute or two."
UPDATE_FAILED = "The update didn't start. Use How to update instead."
EMAIL_MOVED = "That job isn't waiting on a reply any more, so findajob didn't record it. Reload the page."

# The error codes this page owns. Every other code is read from ``job_actions.NOTICES`` (``pick_job``).
NOTICES: dict[str, str] = {
    "email_moved": EMAIL_MOVED,
    "update_failed": UPDATE_FAILED,
}
DONE_NOTICES: dict[str, str] = {"update_started": UPDATE_STARTED}

# The money cards (plan row 64, D8). No figure and no "$": the amounts are on Spending.
BUDGET_USED_UP_TITLE = "Your monthly budget is used up"
BUDGET_USED_UP_LINE = "findajob has paused its AI work until next month, or until you raise the budget."
BUDGET_NEARLY_TITLE = "Your monthly budget is nearly used"
BUDGET_NEARLY_LINE = "New research may stop before the month ends."
CREDIT_LOW_TITLE = "Your AI credit is running low"
CREDIT_LOW_LINE = "Add credit with your AI provider so findajob can keep working."
SEE_SPENDING = "See spending"

UPDATE_TITLE = "A new version is ready"
UPDATE_LINE = "See what's new, then update when it suits you."
WHATS_NEW = "What's new"
HOW_TO_UPDATE = "How to update"

SOURCES_TITLE = "Choose where findajob looks for jobs"
SOURCES_LINE = "It is using its starting list of job sites."
BUDGET_TITLE = "Set a monthly budget"
BUDGET_LINE = "Nothing limits spending yet."
SET_UP = "Set up"
TIMEZONE_TITLE = "New time zone waiting"
TIMEZONE_LINE = "Your new time zone starts after the next update."
TIMEZONE_BUTTON = "Time zone settings"
ONE_MORE_SETUP = " One more setup item is waiting."
TWO_MORE_SETUP = " Two more setup items are waiting."

# Where each button goes: the page that already does the job (D4).
REJECTIONS_URL = "/board/rejections-review/"
RULES_URL = "/board/filter-proposals/"
HOW_TO_UPDATE_URL = "/docs/operations/install-docker#updating"
SOURCES_URL = "/settings/active-sources/"
BUDGET_URL = "/settings/spend-ceiling/"
SPENDING_URL = "/spending/"
TIMEZONE_URL = "/settings/timezone/"

# The page (plan rows 2 to 6 and 37).
GREETING_MORNING = "Good morning"
GREETING_AFTERNOON = "Good afternoon"
GREETING_EVENING = "Good evening"
THINGS_TODAY = "{greeting}. {n} things today."
ONE_THING_TODAY = "{greeting}. 1 thing today."
NO_THINGS_TODAY = "{greeting}."
SUBLINE = "Most important first. Each one takes a minute or two."
ALL_DONE = "All done for today."
ALL_DONE_NEXT = " The next search runs {when}."

# The count strip (D3): its label and the All jobs chip it opens, in order.
STRIP: tuple[tuple[str, str], ...] = (
    ("Found", "all"),
    ("Researching", "researching"),
    ("Ready for you", "ready"),
    ("Applied", "applied"),
    ("Interviewing", "interviewing"),
    ("Offer", "offer"),
)

# The icon and the tone of the icon tile, per kind. Decoration only: the tile is ``aria-hidden``.
_LOOK: dict[str, tuple[str, str]] = {
    DECIDE: ("★", ""),
    INTERVIEWING: ("★", "good"),
    DRAFTS: ("✉", "violet"),
    RESEARCH_DONE: ("✓", ""),
    NO_REPLY: ("!", "warn"),
    RESEARCHING: ("…", "neutral"),
    REJECTION: ("?", "warn"),
    RULE: ("?", "neutral"),
    MONEY: ("!", "warn"),
    UPDATE: ("↑", "good"),
    SETUP: ("⚙", "neutral"),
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

    @property
    def blank(self) -> bool:
        """A posting with neither a company nor a title: it has nothing to show on a card."""
        return not (self.company or self.title)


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
    return [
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


# ── The notice after an action (#1406c) ────────────────────────────────────────


def page_notice(done: str | None, error: str | None) -> str:
    """The sentence for the ``done`` and ``action_error`` query values of ``/next/``, or ``""``.

    An error code is read from :data:`NOTICES`, then from ``job_actions.NOTICES``; ``done`` shows only
    ``update_started``. A code in the wrong parameter and any unknown value show nothing and are never
    echoed. An error wins over ``done``.
    """
    if error:
        sentence = NOTICES.get(error) or job_actions.notice(error)
        if sentence:
            return sentence
    return DONE_NOTICES.get(done or "", "")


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
    """One card per job, or one summary card for the kind when it holds more than ``PER_KIND_MAX``.

    The choice and the summary's number count every row, so the number is the chip's. A job with
    nothing to show (``_Job.blank``) is counted but gets no per-job card.
    """
    if len(jobs) > PER_KIND_MAX:
        return (summary(len(jobs)),)
    return tuple(per_job(j) for j in jobs if not j.blank)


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
    So research done, drafts and ``writing`` add up to the chip's count, except that a job with nothing
    to show has no card while a kind is at most ``PER_KIND_MAX``. The Ready query runs once.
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
        writing=tuple(_researching_card(j, writing=True) for j in ready if j.running and not j.blank),
    )


# ── Researching (D7) ──────────────────────────────────────────────────────────


def _researching_card(job: _Job, *, writing: bool) -> Step:
    title = (WRITING_DRAFTS_TITLE if writing else RESEARCHING_TITLE).format(company=_who(job))
    return _step(RESEARCHING, job.fingerprint, title, _line(job, RESEARCHING_REST), _open_job(job, kind="ghost"))


def researching_steps(db: sqlite3.Connection, kept: frozenset[str], *, writing: tuple[Step, ...]) -> tuple[Step, ...]:
    """The jobs being researched, then the cards for Ready jobs whose drafts are being written.

    The first part is the Researching chip's jobs (``prep_in_progress``): "Writing drafts for" while a
    Phase B task runs, "Researching" otherwise. More than ``PER_KIND_MAX`` of them become one summary
    card, so its number is the chip's count and its link opens that chip's list. ``writing`` is
    ``ReadySteps.writing``; those cards follow, uncapped, because the prep concurrency cap bounds them.
    It is required, so no caller can drop the "Writing drafts for" cards by leaving it out.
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
        if not job.blank
    )


# ── Rejection emails ──────────────────────────────────────────────────────────

_PENDING_EMAILS_SQL = "SELECT COUNT(*) FROM rejection_suggestions WHERE user_action = 'pending'"
# The columns the review page reads, without the sender: its address is never shown.
_EMAILS_SQL = (
    "SELECT s.id, s.subject, s.extracted_company, j.company, j.title, j.synthetic "
    "FROM rejection_suggestions s LEFT JOIN jobs j ON j.id = s.matched_job_id "
    "WHERE s.user_action = 'pending' ORDER BY s.detected_at DESC, s.id DESC LIMIT ?"
)


def _subject(raw: object) -> str:
    """One line of the subject, cut at ``SUBJECT_MAX`` characters with an ellipsis."""
    text = " ".join(str(raw or "").split())
    return text if len(text) <= SUBJECT_MAX else text[:SUBJECT_MAX] + "\u2026"


def rejection_steps(db: sqlite3.Connection) -> tuple[Step, ...]:
    """A card per email that looks like a rejection and waits for an answer, newest first.

    The line names the subject, and the company and title when the email is matched to a job (or
    names a company). More than ``PER_KIND_MAX`` become one summary card. The sender's address is
    never read, so it cannot be shown. The button opens the review page, which does the answering.
    """
    pending = int(db.execute(_PENDING_EMAILS_SQL).fetchone()[0])
    if pending == 0:
        return ()
    if pending > PER_KIND_MAX:
        return (
            _step(
                REJECTION,
                f"{REJECTION}:all",
                SUMMARY_REJECTION.format(n=pending),
                "",
                Action(ANSWER_THEM, REJECTIONS_URL, "primary"),
            ),
        )
    cards = []
    for row in db.execute(_EMAILS_SQL, (PER_KIND_MAX,)).fetchall():
        subject = _subject(row[1])
        company = str(row[3] or row[2] or "").strip()
        title = job_story.display_title(str(row[4] or ""), bool(row[5])) if row[4] else ""
        if company and title:
            line = REJECTION_LINE.format(subject=subject, company=company, title=title)
        elif company:
            line = REJECTION_LINE_COMPANY.format(subject=subject, company=company)
        else:
            line = REJECTION_LINE_SUBJECT.format(subject=subject)
        cards.append(_step(REJECTION, str(row[0]), REJECTION_TITLE, line, Action(ANSWER, REJECTIONS_URL, "primary")))
    return tuple(cards)


# ── Suggested rules ───────────────────────────────────────────────────────────


def rule_step(db: sqlite3.Connection) -> Step | None:
    """One card for the rules findajob suggests, or ``None``. The rule's pattern is never shown."""
    n = int(db.execute("SELECT COUNT(*) FROM filter_proposals WHERE status = 'pending'").fetchone()[0])
    if n == 0:
        return None
    title = RULE_TITLE_ONE if n == 1 else RULE_TITLE.format(n=n)
    return _step(RULE, "rules", title, RULE_LINE, Action(HAVE_A_LOOK, RULES_URL))


# ── The money cards (D8) ──────────────────────────────────────────────────────


def money_steps(budget_state: spending.BudgetState, credit: CreditLookup | None) -> tuple[Step, ...]:
    """The budget card (used up, or nearly used), then the low-credit card. Either, both or neither.

    A budget that is fine, or not set, gives no card (a budget not set is the setup card's). Credit
    gives a card only for a figure whose state is not normal: a key with no limit and a failed lookup
    have no figure, so there is nothing to warn about. No card shows a figure.
    """
    button = Action(SEE_SPENDING, SPENDING_URL)
    cards: list[Step] = []
    if budget_state == "used_up":
        cards.append(_step(MONEY, "budget", BUDGET_USED_UP_TITLE, BUDGET_USED_UP_LINE, button))
    elif budget_state == "nearly":
        cards.append(_step(MONEY, "budget", BUDGET_NEARLY_TITLE, BUDGET_NEARLY_LINE, button))
    if credit is not None and credit.status == "ok" and credit.info is not None and credit.info.state != "normal":
        cards.append(_step(MONEY, "credit", CREDIT_LOW_TITLE, CREDIT_LOW_LINE, button))
    return tuple(cards)


# ── The new version and setup (D10, rulings) ──────────────────────────────────


def setup_steps(
    *,
    update: update_check.UpdateBanner | None,
    timezone: str | None,
    budget: bool,
    sources: tuple[bool, int],
) -> tuple[Step, ...]:
    """The update card, then one setup card. The inputs are the plain results of the reminders.

    "A new version is ready" is its own card. Of the setup items (sources, budget, time zone, in that
    order) only the first pending one is a card; when others wait, its line says how many, as plain
    text. The zone name, the version numbers and the sources count are never shown.
    """
    cards: list[Step] = []
    if update is not None:
        cards.append(
            _step(
                UPDATE,
                "update",
                UPDATE_TITLE,
                UPDATE_LINE,
                Action(WHATS_NEW, update.changelog_url, "ghost", external=True),
                Action(HOW_TO_UPDATE, HOW_TO_UPDATE_URL, "primary"),
            )
        )
    pending: list[Step] = []
    if sources[0]:
        pending.append(_step(SETUP, "sources", SOURCES_TITLE, SOURCES_LINE, Action(SET_UP, SOURCES_URL)))
    if budget:
        pending.append(_step(SETUP, "budget", BUDGET_TITLE, BUDGET_LINE, Action(SET_UP, BUDGET_URL)))
    if timezone is not None:
        pending.append(_step(SETUP, "timezone", TIMEZONE_TITLE, TIMEZONE_LINE, Action(TIMEZONE_BUTTON, TIMEZONE_URL)))
    if pending:
        first, extra = pending[0], len(pending) - 1
        more = {0: "", 1: ONE_MORE_SETUP}.get(extra, TWO_MORE_SETUP)
        cards.append(replace(first, line=first.line + more))
    return tuple(cards)


# ── The strip, the greeting and the in-flight flag ────────────────────────────


@dataclass(frozen=True)
class StripItem:
    """One count in the strip: its label, the number and the All jobs list it opens."""

    label: str
    count: int
    href: str


def strip(counts: Mapping[str, int]) -> tuple[StripItem, ...]:
    """The six counts, zeros included. Empty when nothing was ever found (first run)."""
    if counts["all"] == 0:
        return ()
    return tuple(StripItem(label, counts[view_id], all_jobs.view_url(view_id)) for label, view_id in STRIP)


def greeting(now: datetime) -> str:
    """ "Good morning" from 05:00, "Good afternoon" from 12:00, "Good evening" from 18:00 to 04:59."""
    if 5 <= now.hour < 12:
        return GREETING_MORNING
    if 12 <= now.hour < 18:
        return GREETING_AFTERNOON
    return GREETING_EVENING


_IN_FLIGHT_KINDS = ", ".join(f"'{k}'" for k in (*PREP_TASK_KINDS, "interview_prep"))
_IN_FLIGHT_SQL = (
    "SELECT EXISTS (SELECT 1 FROM background_tasks t JOIN jobs ON jobs.id = t.job_id "
    f"WHERE t.status = 'running' AND t.kind IN ({_IN_FLIGHT_KINDS}) "
    f"AND {new_matches.NOT_DUPLICATE_SQL})"
)


def in_flight(db: sqlite3.Connection) -> bool:
    """True while a prep or interview-notes run is working on a job that is not a duplicate."""
    return bool(db.execute(_IN_FLIGHT_SQL).fetchone()[0])


# ── The page (D2, D9, D11) ────────────────────────────────────────────────────


@dataclass(frozen=True)
class Empty:
    """What the page says when it has nothing to ask.

    ``kind`` is ``first_run``, ``all_done`` or ``searching``. ``search_now`` is true when the page
    offers the Search now button.
    """

    kind: str
    text: str
    search_now: bool


@dataclass(frozen=True)
class Home:
    """Everything the page shows. ``count`` is the number of main cards (summary cards count once)."""

    heading: str
    subline: str
    count: int
    strip: tuple[StripItem, ...]
    steps: tuple[Step, ...]
    researching: tuple[Step, ...]
    also: tuple[Step, ...]
    empty: Empty | None
    in_flight: bool
    digest: str


def digest(home: Home) -> str:
    """16 hex characters that change when the strip, any card's words or the empty state's kind change, in page order.

    The heading, the greeting and the empty state's text are left out: they follow the clock, and a
    poll that answered "changed" only because the hour moved would swap the page for nothing. The
    empty state's kind is in, because going from "searching" to "all done" is a real change.
    """
    cards = [[s.kind, s.key, s.title, s.line] for s in (*home.steps, *home.researching, *home.also)]
    strip = [[i.label, i.count] for i in home.strip]
    empty = home.empty.kind if home.empty is not None else None
    payload = json.dumps({"strip": strip, "cards": cards, "empty": empty}, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


def _empty(
    db: sqlite3.Connection,
    *,
    when: Callable[[], str | None],
    search_enabled: Callable[[], bool],
    searching: Callable[[], bool],
    has_researching: bool,
) -> Empty | None:
    """The empty state. Each search fact is read here, only when the state needs it."""
    first_run = not db.execute("SELECT EXISTS (SELECT 1 FROM jobs)").fetchone()[0]
    if has_researching and not first_run:
        return None  # something is still being worked on, so the day is not done
    if searching():
        return Empty("searching", decide.SEARCHING, False)
    next_search = when()
    if first_run:
        return Empty("first_run", decide.first_run_text(next_search), search_enabled())
    text = ALL_DONE + (ALL_DONE_NEXT.format(when=next_search) if next_search else "")
    return Empty("all_done", text, search_enabled())


def build(
    db: sqlite3.Connection,
    *,
    kept: frozenset[str],
    today: date,
    tz: str | None,
    now: datetime,
    companies_root: Path,
    update: update_check.UpdateBanner | None,
    timezone: str | None,
    budget: bool,
    sources: tuple[bool, int],
    when: Callable[[], str | None],
    search_enabled: Callable[[], bool],
    searching: Callable[[], bool],
    ceiling: float | None = None,
    credit: CreditLookup | None = None,
) -> Home:
    """The whole page. The route supplies the clock, the setup facts and the search facts, so this stays pure.

    ``kept`` is ``new_matches.kept_briefing_fingerprints(db)``, read once and handed to every rule.
    ``now`` is naive local time. ``update``, ``timezone``, ``budget`` and ``sources`` are the results of
    ``update_check.update_banner_state`` and ``setup_reminders``. The search facts are callables, called
    only when the page shows an empty state, so a page with steps (and every poll of it) reads none:
    ``when`` gives ``decide.next_search_words``, ``search_enabled`` whether the triage tile is on, and
    ``searching`` whether a search is running. ``ceiling`` is ``load_spend_ceiling()`` and ``credit`` is
    ``openrouter_credits.credit_lookup()``, both read by the route before its snapshot (the credit lookup
    is a cached HTTP call). With no ceiling the month's spend is not read, and with no credit there is no
    credit card.
    The main cards come in the order of D2, and ``count`` is how many there are.
    """
    ready = ready_steps(db, kept)
    decide_card = decide_step(db, kept)
    main = (
        *((decide_card,) if decide_card else ()),
        *interviewing_steps(db, kept, companies_root),
        *ready.drafts,
        *ready.research_done,
        *no_reply_steps(db, kept, today, tz),
        *rejection_steps(db),
    )
    researching = researching_steps(db, kept, writing=ready.writing)
    rule = rule_step(db)
    zone = tz or local_tz()
    spent = (
        cost_rollups.spend_this_month(db, zone, now=now.replace(tzinfo=ZoneInfo(zone))) if ceiling is not None else 0.0
    )
    also = (
        *((rule,) if rule else ()),
        *money_steps(spending.budget_state(spent, ceiling), credit),
        *setup_steps(update=update, timezone=timezone, budget=budget, sources=sources),
    )
    n = len(main)
    word = greeting(now)
    home = Home(
        heading=THINGS_TODAY.format(greeting=word, n=n)
        if n > 1
        else ONE_THING_TODAY.format(greeting=word)
        if n == 1
        else NO_THINGS_TODAY.format(greeting=word),
        subline=SUBLINE if n else "",
        count=n,
        strip=strip(all_jobs.counts(db, kept=kept)),
        steps=main,
        researching=researching,
        also=also,
        empty=None
        if n
        else _empty(
            db, when=when, search_enabled=search_enabled, searching=searching, has_researching=bool(researching)
        ),
        in_flight=in_flight(db),
        digest="",
    )
    return replace(home, digest=digest(home))
