"""What needs the user: the Next steps rules (#1404, D2 and D5 to D8).

Plain Python over a connection. Each rule reads the same condition the All jobs chip of that name
reads (``all_jobs.view_where``), so a card count and the chip it belongs to cannot disagree. A job
with no company and no title gets no card of its own but is counted in every summary, so a summary's
number is its chip's (no reply counts the aged part of the Applied chip). A rule
returns frozen :class:`Step` values: the words the page shows and the buttons. No route module is
imported here and no request is read. The one route-module import is indirect: :mod:`findajob.web.spending`
takes ``format_cost`` from ``routes.settings_models``, which loads FastAPI with it. Every button is a
link (D4) except the buttons that act in place (#1406c): a plain form post to a route that already does the job,
with a hidden ``next=next``, so a non-HTMX answer comes back to this page. Those are Pass, They passed, the three
answers to a rejection email and Update now.

This part holds the job steps:

- scoring has stopped because a rule file cannot be read, always first (#1420);
- decide on the new matches (D5);
- research done and drafts ready, split from the Ready chip (D7);
- researching, including a job whose drafts are being written (D7), and one card each for the jobs
  waiting in line and the held ones (#1523);
- interviewing, with or without a prep pack (D8);
- no reply, 14 to 21 days after applying (D6).

It also holds findajob's own questions and the rest of the page (D2, D3, D9 to D11):

- possible rejection emails and suggested rules, which ask the user a question;
- the money cards (budget, credit), the new-version card and the setup card, from plain values the route reads;
- the closed-jobs card (#1485);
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
from typing import Literal
from zoneinfo import ZoneInfo

from findajob import actions, cost_rollups, prep_queue, rule_files, user_rules
from findajob.background_tasks import PREP_TASK_KINDS, running_prep_sql
from findajob.list_digest import list_digest
from findajob.openrouter_credits import CreditLookup
from findajob.timeutil import local_tz, local_zoneinfo, parse_utc
from findajob.title_rule_audit import FlaggedRule, Rule, flagged_rules
from findajob.title_rule_narrow import NoOffer, Offer
from findajob.web import (
    all_jobs,
    decide,
    job_actions,
    job_documents,
    job_story,
    learned,
    new_matches,
    pause_words,
    queue_words,
    rejection_words,
    rule_button_words,
    spending,
    update_check,
)
from findajob.web.folder_resolver import resolve_folder
from findajob.web.return_to import DECIDE_PATH, LEARNED_PATH, NEXT_ORIGIN, job_page_url, parse_rule_id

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
RULE_CHECK = "rule_check"
MONEY = "money"
UPDATE = "update"
SETUP = "setup"
CLOSED = "closed"
STOPPED = "stopped"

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
PASS = decide.PASS
WHY_PASS = decide.WHY_PASS
READ_BRIEFING = "Read briefing"

NO_REPLY_TITLE = "No reply from {company} in {days} days"
NO_REPLY_REST = "Follow up, or record that they passed."
THEY_PASSED = "They passed"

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
# The three answers to a rejection email and the sheet of "Different job…" are read from
# ``rejection_words``, which the review page reads too, so there is one copy.
YES_REJECTION = rejection_words.YES
NOT_REJECTION = rejection_words.NO
DIFFERENT_JOB = rejection_words.DIFFERENT_JOB
ELSEWHERE = rejection_words.ELSEWHERE
DIFFERENT_TITLE = rejection_words.DIFFERENT_TITLE
JOB_LABEL = rejection_words.JOB_LABEL
CHOOSE = rejection_words.CHOOSE
RECORD = rejection_words.RECORD
NO_JOBS = rejection_words.NO_JOBS
ANSWER_THEM = "Answer them"
SUBJECT_MAX = 80

RULE_TITLE_ONE = "findajob suggests a rule"
RULE_TITLE = "findajob suggests {n} rules"
RULE_LINE = "Based on jobs you passed on. Nothing is hidden until you say yes."
RULE_TITLE_WORDS = "Hide jobs with “{words}” in the title?"
RULE_PASSED = "You passed on {n} jobs like these{examples}."
RULE_PASSED_ONE = "You passed on 1 job like this{examples}."
RULE_PASSED_NONE = "Based on jobs you passed on."
RULE_EXAMPLES = ", such as {examples}"
RULE_EFFECT = (
    "Hide them and findajob hides these in your list now, and new ones it finds. "
    "You can still see them under Weak matches on All jobs, and undo this any time on Learned."
)
# Sentence 2 of a card that would also hide good matches: it has no Hide them button, so it names none.
RULE_LOOK_FIRST = "Some of these look like good matches, so have a look before you decide."
HAVE_A_LOOK = "Have a look"
RULE_CHECK_TITLE = "A rule may be hiding jobs you'd want"
RULE_CHECK_LINE = "{words}. findajob checked a few jobs this rule hid, and {n} looked like good matches."
RULE_CHECK_LINE_ONE = "{words}. findajob checked a few jobs this rule hid, and 1 looked like a good match."
RULE_CHECK_SUMMARY = "{n} rules may be hiding jobs you'd want"
SHOW_AGAIN = learned.SHOW_AGAIN
KEEP_HIDING = learned.KEEP_HIDING
NARROW = learned.NARROW
HIDE_THEM = rule_button_words.HIDE_THEM
SKIP = rule_button_words.SKIP

# The notices after an action on this page (#1406c, plan rows 26, 27 and 30). A finished step shows
# as its card leaving, so the only ``done`` code is the update request.
UPDATE_STARTED = "Update requested. findajob restarts in a minute or two."
UPDATE_FAILED = "The update didn't start. Use How to update instead."
EMAIL_MOVED = rejection_words.EMAIL_MOVED
# An in-place action on a job that changed since the page loaded. The job page's own sentence ("Here's where
# it is now") would be wrong here: the page redirects to itself, and the list it shows is already current.
STALE = "That job changed since the page loaded, so findajob didn't do it. The list below is up to date."

# The error codes this page owns. Every other code is read from ``job_actions.NOTICES`` (``pick_job``).
NOTICES: dict[str, str] = {
    "email_moved": EMAIL_MOVED,
    "stale": STALE,
    "update_failed": UPDATE_FAILED,
    "rule_gone": learned.NOTICES["rule_gone"],
    "rule_changed": learned.NOTICES["rule_changed"],
    "rule_not_saved": learned.NOTICES["rule_not_saved"],
    "resume_failed": pause_words.RESUME_FAILED,
    "closed_changed": (
        "Nothing was archived. The closed jobs have changed since this page loaded. Check them and try again."
    ),
    "closed_none": ("No closed jobs are left to archive. Any you archived are in the Archived list on All jobs."),
    "closed_undo_none": job_story.NOTHING_TO_UNDO,
}
CLOSED_UNDONE_ONE = "Undone. The job is back in your lists."
CLOSED_UNDONE = "Undone. The jobs are back in your lists."
RULE_SKIPPED = "OK, findajob will keep showing them. It will ask again only if you pass on more jobs like these."
RULE_HIDDEN = "Done. findajob hides jobs with “{words}” in the title now and any new ones it finds."
RULE_HIDDEN_NO_WORDS = "Done. findajob hides jobs like these now and any new ones it finds."
UNDO_LABEL = "Undo"
DONE_NOTICES: dict[str, str] = {
    "update_started": UPDATE_STARTED,
    "rule_undone": learned.NOTICES["rule_undone"],
    "rule_skipped": RULE_SKIPPED,
}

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
UPDATE_NOW = "Update now"

SOURCES_TITLE = "Choose where findajob looks for jobs"
SOURCES_LINE = "It is using its starting list of job sites."
SOURCES_EMPTY_LINE = "Nothing is ticked, so findajob isn't looking for new jobs."
BUDGET_TITLE = "Set a monthly budget"
BUDGET_LINE = "Nothing limits spending yet."
SET_UP = "Set up"
TIMEZONE_TITLE = "New time zone waiting"
TIMEZONE_LINE = "Your new time zone starts after the next update."
TIMEZONE_BUTTON = "Time zone settings"
ONE_MORE_SETUP = " One more setup item is waiting."
TWO_MORE_SETUP = " Two more setup items are waiting."

# Where each button goes: the page that already does the job (D4).
SHOW_URL = "/learned/title-rules/{id}/show"
KEEP_URL = "/learned/title-rules/{id}/keep"
NARROW_URL = "/learned/title-rules/{id}/narrow"
REJECTIONS_URL = "/board/rejections-review/"
RULES_URL = "/board/filter-proposals/"
HOW_TO_UPDATE_URL = "/docs/operations/install-docker#updating"
UPDATE_NOW_URL = "/update/now"
SOURCES_URL = "/settings/active-sources/"
BUDGET_URL = "/settings/spend-ceiling/"
SPENDING_URL = "/spending/"
TIMEZONE_URL = "/settings/timezone/"
ARCHIVE_CLOSED_URL = "/archive-closed/"
CONFIG_FILE_URL = "/config/files/{file}"

# The closed-jobs card (#1485), one job and several.
CLOSED_TITLE_ONE = "1 job you haven't applied to has closed"
CLOSED_TITLE = "{n} jobs you haven't applied to have closed"
CLOSED_LINE_ONE = "Its posting is gone. You can archive it, and undo that later."
CLOSED_LINE = "Their postings are gone. You can archive them, and undo that later."
ARCHIVE_IT = "Archive it"
ARCHIVE_THEM = "Archive them"
SEE_IT = "See it"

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
    RULE_CHECK: ("?", "warn"),
    MONEY: ("!", "warn"),
    UPDATE: ("↑", "good"),
    SETUP: ("⚙", "neutral"),
    CLOSED: ("✕", "neutral"),
    STOPPED: ("!", "warn"),
}


@dataclass(frozen=True)
class Pick:
    """A sheet's choice of one job: a labelled ``<select>`` of ``(job id, label)`` and a submit button.

    With no ``options`` the sheet shows ``empty`` instead of the form.
    """

    label: str
    placeholder: str
    submit: str
    empty: str
    options: tuple[tuple[str, str], ...] = ()
    field: str = "job_id"


@dataclass(frozen=True)
class Sheet:
    """The dialog a button opens: ``chips`` (each a form button) or one :class:`Pick`, under ``title``."""

    title: str
    chips: tuple[Action, ...] = ()
    pick: Pick | None = None


@dataclass(frozen=True)
class Action:
    """One button. ``kind`` is the button macro's style (``primary``, ``ghost``, ``chip`` or ``""``).

    ``method`` ``"get"`` is a link to ``href``. ``"post"`` is a form post to ``href`` carrying the hidden
    ``fields`` (``(name, value)`` pairs; an in-place button carries ``next=next``). With a ``sheet`` the
    button opens that dialog instead: a ``"post"`` button's ``href`` and ``fields`` are then the dialog's
    own form (the :class:`Pick`), and a sheet of chips needs neither.
    """

    label: str
    href: str
    kind: str = ""
    external: bool = False  # opens in a new tab, with ``rel="noopener"``
    method: str = "get"
    fields: tuple[tuple[str, str], ...] = ()
    sheet: Sheet | None = None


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


def page_notice(
    done: str | None, error: str | None, n: int | None = None, when: str | None = None, *, paused: bool | None = None
) -> str:
    """The sentence for the ``done`` and ``action_error`` query values of ``/next/``, or ``""``.

    An error code is read from :data:`NOTICES`, then from ``job_actions.NOTICES``; ``done`` shows
    ``update_started``, ``closed_undone`` (worded by ``n``, the jobs brought back),
    ``search_resumed`` (worded by ``when``, the next search's time or ``None``) and the
    title-rule answers (``learned.rule_notice``, worded by ``n``, the validated count of good matches
    that came back). A code in the wrong parameter and any unknown value
    show nothing and are never echoed. An error wins over ``done``.
    """
    if error == "resume_failed" and paused is False:
        return ""  # shown only while the search is still paused
    if error:
        sentence = NOTICES.get(error) or job_actions.notice(error)
        if sentence:
            return sentence
    if done in learned.TITLE_RULE_DONE:
        return learned.rule_notice(done, n)
    if done == "closed_undone":
        return CLOSED_UNDONE_ONE if n == 1 else CLOSED_UNDONE  # plural too when ``n`` was not carried
    if done in ("restore_paused", "restore_resumed"):
        # Shown only while it is still true: a reload or bookmark after the pause changed again shows nothing.
        # ``paused`` is the live pause state; a caller that does not pass it gets no restore sentence.
        if paused is not None and (done == "restore_paused") == paused:
            return pause_words.RESTORE_PAUSED if paused else pause_words.RESTORE_RESUMED
        return ""
    if done == "search_resumed":
        if paused:
            return ""  # "back on" would contradict a search that is paused again
        return pause_words.resumed_notice(when)  # ``when`` is read at request time, so it is not in DONE_NOTICES
    if done == "alerts_not_skipped":
        return "" if paused else pause_words.ALERTS_NOT_SKIPPED  # a search paused again makes it moot
    return DONE_NOTICES.get(done or "", "")


def rule_result(db: sqlite3.Connection, done: str | None, raw_rule: str | None) -> tuple[str, Action] | None:
    """The confirmation after Hide them (#1559): its sentence and its Undo button, or ``None``.

    Shown only for ``done=rule_hidden`` and only while that rule is still applied, so a reload after Undo, an
    unknown id, a rule that is not applied and a malformed ``rule`` show nothing. The words come from the
    stored row; nothing from the request is echoed. Undo is a plain form post to the revert route.
    """
    rule_id = parse_rule_id(raw_rule)
    if done != "rule_hidden" or rule_id is None:
        return None
    row = db.execute("SELECT pattern FROM filter_proposals WHERE id = ? AND status = 'applied'", (rule_id,)).fetchone()
    if row is None:
        return None
    words = learned.rule_phrase(str(row[0] or ""))
    text = RULE_HIDDEN.format(words=words) if words else RULE_HIDDEN_NO_WORDS
    return text, Action(UNDO_LABEL, f"{RULES_URL}{rule_id}/revert", "", method="post", fields=IN_PLACE)


def closed_result(db: sqlite3.Connection, done: str | None, raw_batch: str | None) -> tuple[str, Action] | None:
    """The confirmation after "Archive them" (#1485): its sentence and its Undo button, or ``None``.

    Shown only for ``done=closed_archived`` and only while a job is still archived under that batch, with
    the number that still is, so a reload after Undo and a malformed or unknown ``batch`` show nothing.
    Nothing from the request is echoed. Undo is a plain form post.
    """
    if done != "closed_archived" or raw_batch is None or not actions.CLOSED_BATCH_RE.match(raw_batch):
        return None
    for batch, count, _at in actions.closed_archives(db):
        if batch == raw_batch:
            text = job_story.ARCHIVED_ONE if count == 1 else job_story.ARCHIVED_MANY.format(n=count)
            return text, Action(UNDO_LABEL, f"{ARCHIVE_CLOSED_URL}undo/{batch}", "", method="post")
    return None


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
    return Action(label, job_page_url(job.fingerprint) + NEXT_ORIGIN.query(), kind)


IN_PLACE: tuple[tuple[str, str], ...] = (("next", "next"),)  # the hidden field of an in-place button


def _pass_action(job: _Job, reasons: Sequence[str]) -> Action | None:
    """Pass: opens a sheet of the user's reason chips, each a form post to ``/jobs/{fp}/pass``.

    The labels are decide's (``PASS``, ``WHY_PASS``) and the reasons are the user's own, in the order the
    decide card shows them. With no reasons there is nothing to choose, so there is no button.
    """
    chips = job_actions.pass_reason_chips(reasons)
    if not chips:
        return None
    url = f"{job_page_url(job.fingerprint)}pass"
    return Action(
        PASS,
        "",
        "",
        sheet=Sheet(
            WHY_PASS,
            chips=tuple(Action(r, url, "chip", method="post", fields=(*IN_PLACE, ("reason", r))) for r in chips),
        ),
    )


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


def ready_steps(db: sqlite3.Connection, kept: frozenset[str], reasons: Sequence[str] = ()) -> ReadySteps:
    """The Ready chip's jobs as research done and drafts ready, oldest waiting first.

    A job in the chip whose prep is still running (a ``--phase=all`` run in its Phase B) is in
    neither: it is a "Writing drafts for" card in ``writing``, which :func:`researching_steps` shows.
    So research done, drafts and ``writing`` add up to the chip's count, except that a job with nothing
    to show has no card while a kind is at most ``PER_KIND_MAX``. The Ready query runs once.

    ``reasons`` are the user's pass reasons: a research done card gets a Pass button that opens them as
    chips (none given, no button).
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
                *((pass_action,) if (pass_action := _pass_action(j, reasons)) else ()),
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

    The first part is the Researching chip's running jobs (``prep_in_progress``; the chip also lists the
    waiting ones, which :func:`queue_steps` counts): "Writing drafts for" while a Phase B task runs,
    "Researching" otherwise. More than ``PER_KIND_MAX`` of them become one summary card, whose number is
    the running jobs and whose link opens that chip's list. ``writing`` is
    ``ReadySteps.writing``; those cards follow, uncapped, because the prep concurrency cap bounds them.
    It is required, so no caller can drop the "Writing drafts for" cards by leaving it out.
    Nothing is asked of the user, so the buttons are not primary.
    """
    jobs = _jobs(db, all_jobs.view_where("researching", kept), _WAITING_LONGEST, " AND jobs.stage = 'prep_in_progress'")
    cards = _kind_cards(
        jobs,
        lambda j: _researching_card(j, writing=j.phase_b),
        lambda n: _summary(RESEARCHING, SUMMARY_RESEARCHING.format(n=n), "researching", "ghost"),
    )
    return cards + tuple(writing)


def queue_steps(
    db: sqlite3.Connection,
    entries: Sequence[prep_queue.QueueEntry],
    block: Literal["budget", "credit"] | None = None,
) -> tuple[Step, ...]:
    """One card for the jobs in line, then one for the held jobs (#1523). No card per job.

    ``entries`` is one read of ``prep_queue.rows``. ``block`` is ``actions.waiting_block``, what stops a
    held job from starting now; it words the held card only. A card about one job opens that job's page,
    and a card about several opens the Researching list, where each is named and the held ones can be
    started. A one-job card carries its job in its key, so the poll sees when the job is another.
    """
    in_line = [entry.job_id for entry in entries if not entry.hold_reason]
    held = [entry.job_id for entry in entries if entry.hold_reason]
    singles = [ids[0] for ids in (in_line, held) if len(ids) == 1]
    marks = ",".join("?" * len(singles))
    found = db.execute(f"SELECT id, fingerprint FROM jobs WHERE id IN ({marks})", singles) if singles else ()
    fingerprints = {row[0]: row[1] for row in found}

    def card(name: str, job_ids: list[str], title: str) -> Step:
        fingerprint = fingerprints.get(job_ids[0]) if len(job_ids) == 1 else None
        if fingerprint is None:
            button = Action(SEE_THEM, all_jobs.view_url("researching"), "ghost")
            return _step(RESEARCHING, f"queue:{name}", title, "", button)
        button = Action(OPEN, job_page_url(fingerprint) + NEXT_ORIGIN.query(), "ghost")
        return _step(RESEARCHING, f"queue:{name}:{fingerprint}", title, "", button)

    cards: list[Step] = []
    if in_line:
        cards.append(card("in_line", in_line, queue_words.next_in_line(len(in_line))))
    if held:
        cards.append(card("held", held, queue_words.next_held(block, len(held))))
    return tuple(cards)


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
    ``response_received``, which ends the wait). The clock starts on the day the job entered ``applied``
    in its current application, in the stack's zone: an undo back to ``applied`` does not move it, a
    re-apply does (#1544). With no audit row it starts at the day of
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
            Action(THEY_PASSED, f"{job_page_url(job.fingerprint)}they-passed", "ghost", method="post", fields=IN_PLACE),
        )
        for days, job in aged
        if not job.blank
    )


# ── Rejection emails ──────────────────────────────────────────────────────────

_PENDING_EMAILS_SQL = "SELECT COUNT(*) FROM rejection_suggestions WHERE user_action = 'pending'"
# The columns the review page reads, without the sender: its address is never shown.
_EMAILS_SQL = (
    "SELECT s.id, s.subject, s.extracted_company, j.company, j.title, j.synthetic, j.id "
    "FROM rejection_suggestions s LEFT JOIN jobs j ON j.id = s.matched_job_id "
    "WHERE s.user_action = 'pending' ORDER BY s.detected_at DESC, s.id DESC LIMIT ?"
)


def _subject(raw: object) -> str:
    """One line of the subject, cut at ``SUBJECT_MAX`` characters with an ellipsis."""
    text = " ".join(str(raw or "").split())
    return text if len(text) <= SUBJECT_MAX else text[:SUBJECT_MAX] + "\u2026"


def _pick_sheet(targets: Sequence[Mapping[str, str]]) -> Sheet:
    options = tuple((t["id"], t["label"]) for t in targets)
    return Sheet(DIFFERENT_TITLE, pick=Pick(JOB_LABEL, CHOOSE, RECORD, NO_JOBS, options))


def rejection_steps(
    db: sqlite3.Connection, targets: Callable[[], Sequence[Mapping[str, str]]] | None = None
) -> tuple[Step, ...]:
    """A card per email that looks like a rejection and waits for an answer, newest first.

    The line names the subject, and the company and title when the email is matched to a job (or
    names a company). More than ``PER_KIND_MAX`` become one summary card, which opens the review page.
    The sender's address is never read, so it cannot be shown. A card answers in place: "Yes, it's a
    rejection" (only for an email matched to a job), "No" and "Applied outside findajob" (#1558) are form
    posts to the review routes, and "Different job…" opens a sheet to choose the job. ``targets`` (called
    once, only when a card shows) gives the jobs the sheet may offer as ``{"id", "label"}``; with none the
    sheet says there is nothing to choose.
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
    sheet = _pick_sheet(targets() if targets is not None else ())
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
        review = f"{REJECTIONS_URL}{row[0]}/"
        matched = row[6] is not None  # the job row exists (a gone job reads as unmatched, as on the review page)
        buttons = (
            *(
                (Action(YES_REJECTION, f"{review}confirm", "primary", method="post", fields=IN_PLACE),)
                if matched
                else ()
            ),
            Action(NOT_REJECTION, f"{review}dismiss", "", method="post", fields=IN_PLACE),
            Action(DIFFERENT_JOB, f"{review}reattribute", "ghost", method="post", fields=IN_PLACE, sheet=sheet),
            Action(ELSEWHERE, f"{review}elsewhere", "ghost", method="post", fields=IN_PLACE),
        )
        cards.append(_step(REJECTION, str(row[0]), REJECTION_TITLE, line, *buttons))
    return tuple(cards)


# ── Suggested rules ───────────────────────────────────────────────────────────


def _quoted_list(titles: Sequence[str]) -> str:
    """``“A”``, ``“A” and “B”`` or ``“A”, “B” and “C”``."""
    quoted = [f"“{t}”" for t in titles]
    if len(quoted) <= 1:
        return "".join(quoted)
    return ", ".join(quoted[:-1]) + " and " + quoted[-1]


def _rule_passed(sample: Sequence[object], count: object) -> str:
    """Sentence 1 of a rule card: how many jobs the user passed on, with up to three example titles."""
    if not isinstance(count, int) or isinstance(count, bool) or count <= 0:
        return RULE_PASSED_NONE
    titles = [t.strip() for t in sample if isinstance(t, str) and t.strip()][:3]
    examples = RULE_EXAMPLES.format(examples=_quoted_list(titles)) if titles else ""
    template = RULE_PASSED_ONE if count == 1 else RULE_PASSED
    return template.format(n=count, examples=examples)


def _rule_card(row: Sequence[object]) -> Step:
    """One suggested rule as a card: its words, and "Hide them" and "No, keep showing them" when hiding is safe.

    ``row`` is ``(id, pattern, support_sample, preview_danger_count, support_count)``. The title names the
    rule's words (``learned.rule_phrase``); the line says how many passes it is based on, with up to three
    example titles, then what Hide them does, where the jobs go and how to undo it (#1559). The pattern
    itself is never shown, and the
    "Hide them" form carries only ``next=next``, so the rules route applies the stored pattern. A rule that
    would hide a job the user has not acted on and may want (a danger count above zero, or one that
    cannot be read) keeps one "Have a look" button to the rules page, where the confirm lives, and its
    second sentence (``RULE_LOOK_FIRST``) names no button it does not have.
    """
    pid = int(row[0])  # type: ignore[call-overload]
    try:
        loaded = json.loads(str(row[2] or "[]"))
    except (TypeError, ValueError):
        loaded = []
    sample = loaded if isinstance(loaded, list) else []
    words = learned.rule_phrase(str(row[1] or ""))
    title = RULE_TITLE_WORDS.format(words=words) if words else RULE_TITLE_ONE
    passed = _rule_passed(sample, row[4] if len(row) > 4 else None)
    buttons: tuple[Action, ...]
    if row[3] == 0:
        line = f"{passed} {RULE_EFFECT}"
        buttons = (
            Action(HIDE_THEM, f"{RULES_URL}{pid}/apply", "primary", method="post", fields=IN_PLACE),
            Action(SKIP, f"{RULES_URL}{pid}/skip", "", method="post", fields=IN_PLACE),
        )
    else:
        line = f"{passed} {RULE_LOOK_FIRST}"
        buttons = (Action(HAVE_A_LOOK, RULES_URL, "primary"),)
    return _step(RULE, str(pid), title, line, *buttons)


def rule_steps(db: sqlite3.Connection) -> tuple[Step, ...]:
    """A card per pending rule, newest first (the rules page's order), or one summary card.

    Up to ``PER_KIND_MAX`` rules each get a card in plain words that can be answered in place. More than
    that become one summary card ("findajob suggests N rules") that opens the rules page. The summary's
    key is ``rules``, a rule card's is the rule's id, so the digest changes when a rule is decided.
    """
    n = int(db.execute("SELECT COUNT(*) FROM filter_proposals WHERE status = 'pending'").fetchone()[0])
    if n == 0:
        return ()
    if n > PER_KIND_MAX:
        return (_step(RULE, "rules", RULE_TITLE.format(n=n), RULE_LINE, Action(HAVE_A_LOOK, RULES_URL)),)
    rows = db.execute(
        "SELECT id, pattern, support_sample, preview_danger_count, support_count FROM filter_proposals "
        "WHERE status = 'pending' ORDER BY created_at DESC, id DESC LIMIT ?",
        (PER_KIND_MAX,),
    ).fetchall()
    return tuple(_rule_card(r) for r in rows)


def rule_check_steps(
    flagged: Sequence[FlaggedRule],
    offers: Mapping[Rule, Offer | NoOffer] | None = None,
    exceptions: Mapping[Rule, Sequence[str]] | None = None,
) -> tuple[Step, ...]:
    """A card per title rule that may be hiding good matches, or one summary card (#1474).

    Up to ``PER_KIND_MAX`` rules each get a card in plain words, with "Show these jobs again" and "Keep
    hiding them" as plain forms to the two title-rule routes. More than that become one summary card that
    opens Learned, where each rule can be undone. The count in a line is ``FlaggedRule.good``, never the
    number of titles. A card's key is the rule's id, the summary's is ``rule_check:all``.

    ``offers`` and ``exceptions`` are by ``(category, pattern)``. A card with an offer has a third button
    between the two and says which words it would let through; without one it says why (#1537), and keeps the
    button only when the rule already lets every good match through (:func:`learned.offer_seen`). A rule
    missing from ``offers`` gets neither. The summary card has none of this.
    """
    if not flagged:
        return ()
    if len(flagged) > PER_KIND_MAX:
        return (
            _step(
                RULE_CHECK,
                "rule_check:all",
                RULE_CHECK_SUMMARY.format(n=len(flagged)),
                "",
                Action(HAVE_A_LOOK, LEARNED_PATH),
            ),
        )
    cards: list[Step] = []
    for rule in flagged:
        rid = user_rules.rule_id(rule.category, rule.pattern)
        template = RULE_CHECK_LINE_ONE if rule.good == 1 else RULE_CHECK_LINE
        key = (rule.category, rule.pattern)
        offer = (offers or {}).get(key)
        current = (exceptions or {}).get(key, ())
        line = template.format(words=learned.rule_words(rule.pattern, rule.titles, current), n=rule.good)
        if note := learned.offer_note(offer, current):
            line = f"{line} {note}"
        narrow: tuple[Action, ...] = ()
        if seen := learned.offer_seen(offer, current):
            fields = (("next", "next"), ("seen", seen))
            narrow = (Action(NARROW, NARROW_URL.format(id=rid), method="post", fields=fields),)
        cards.append(
            _step(
                RULE_CHECK,
                rid,
                RULE_CHECK_TITLE,
                line,
                Action(SHOW_AGAIN, SHOW_URL.format(id=rid), "primary", method="post", fields=(("next", "next"),)),
                *narrow,
                Action(KEEP_HIDING, KEEP_URL.format(id=rid), method="post", fields=(("next", "next"),)),
            )
        )
    return tuple(cards)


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


# ── Scoring has stopped (#1420) ────────────────────────────────────────────────


def stopped_step(unusable: Sequence[rule_files.Problem]) -> Step | None:
    """The card for the rule files the scorer cannot use, or ``None``. One card, with a button for each file.

    The buttons open the raw editor: the excluded-employers settings page shows an unreadable file as an
    empty list, so saving there would lose it.
    """
    if not unusable:
        return None
    buttons = [
        Action(
            rule_files.FIX_RULES if p.file == rule_files.TITLE_RULES else rule_files.FIX_LIST,
            CONFIG_FILE_URL.format(file=p.file),
            "primary" if i == 0 else "",
        )
        for i, p in enumerate(unusable)
    ]
    return _step(STOPPED, STOPPED, rule_files.CARD_TITLE, rule_files.card_line(unusable), *buttons)


# ── The new version and setup (D10, rulings) ──────────────────────────────────


def setup_steps(
    *,
    update: update_check.UpdateBanner | None,
    timezone: str | None,
    budget: bool,
    sources: tuple[bool, int],
    can_update: bool = False,
    sources_empty: bool = False,
) -> tuple[Step, ...]:
    """The update card, then one setup card. The inputs are the plain results of the reminders.

    The update card has "Update now", a form post to ``/update/now``, only when ``can_update`` is true
    (the operator set up the Watchtower trigger).

    "A new version is ready" is its own card. Of the setup items (sources, budget, time zone, in that
    order) only the first pending one is a card; when others wait, its line says how many, as plain
    text. The zone name, the version numbers and the sources count are never shown.
    ``sources_empty`` (a saved list in which no name is a source findajob searches, #1472) gives the
    sources card its own line.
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
                *(
                    (
                        Action(HOW_TO_UPDATE, HOW_TO_UPDATE_URL),
                        Action(UPDATE_NOW, UPDATE_NOW_URL, "primary", method="post", fields=IN_PLACE),
                    )
                    if can_update
                    else (Action(HOW_TO_UPDATE, HOW_TO_UPDATE_URL, "primary"),)
                ),
            )
        )
    pending: list[Step] = []
    if sources[0]:
        pending.append(_step(SETUP, "sources", SOURCES_TITLE, SOURCES_LINE, Action(SET_UP, SOURCES_URL)))
    elif sources_empty:
        pending.append(_step(SETUP, "sources", SOURCES_TITLE, SOURCES_EMPTY_LINE, Action(SET_UP, SOURCES_URL)))
    if budget:
        pending.append(_step(SETUP, "budget", BUDGET_TITLE, BUDGET_LINE, Action(SET_UP, BUDGET_URL)))
    if timezone is not None:
        pending.append(_step(SETUP, "timezone", TIMEZONE_TITLE, TIMEZONE_LINE, Action(TIMEZONE_BUTTON, TIMEZONE_URL)))
    if pending:
        first, extra = pending[0], len(pending) - 1
        more = {0: "", 1: ONE_MORE_SETUP}.get(extra, TWO_MORE_SETUP)
        cards.append(replace(first, line=first.line + more))
    return tuple(cards)


# ── Closed postings (#1485) ───────────────────────────────────────────────────


def closed_step(db: sqlite3.Connection) -> Step | None:
    """The card for the jobs whose posting closed (``actions.CLOSED_JOBS_SQL``), or ``None``.

    "See them" opens All jobs with the "Posting closed" filter. "Archive them" is a plain form post that
    carries the digest of these job ids, so the click archives nothing if the set has changed since. The
    key holds the digest too: one job replaced by another changes the page's digest, so the poll swaps in
    the new form although the words did not change. Neither button is primary.
    """
    ids = actions.closed_job_ids(db)
    if not ids:
        return None
    seen = list_digest(ids)
    n = len(ids)
    one = n == 1
    return _step(
        CLOSED,
        f"{CLOSED}:{seen}",
        CLOSED_TITLE_ONE if one else CLOSED_TITLE.format(n=n),
        CLOSED_LINE_ONE if one else CLOSED_LINE,
        Action(SEE_IT if one else SEE_THEM, all_jobs.ListState(closed=True).url()),
        Action(ARCHIVE_IT if one else ARCHIVE_THEM, ARCHIVE_CLOSED_URL, method="post", fields=(("seen", seen),)),
    )


# ── The strip, the greeting and the in-flight flag ────────────────────────────


@dataclass(frozen=True)
class StripItem:
    """One count in the strip: its label, the number and the All jobs list it opens."""

    label: str
    count: int
    href: str


def strip(counts: Mapping[str, int]) -> tuple[StripItem, ...]:
    """The six counts, zeros included. Empty when nothing was ever found (first run).

    ``all`` leaves archived jobs out (#1465), so a stack whose every job is archived has ``all`` at 0
    but is not a first run: the strip stays, with its zeros.
    """
    if counts["all"] == 0 and counts.get("archived", 0) == 0:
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
    """True while a prep or interview-notes run is working on a job that is not a duplicate, or a job is
    in line for a prep (#1523). A held job starts only on a click, so it is not waited for."""
    return bool(db.execute(_IN_FLIGHT_SQL).fetchone()[0]) or prep_queue.anyone_in_line(db)


# ── The page (D2, D9, D11) ────────────────────────────────────────────────────


@dataclass(frozen=True)
class Empty:
    """What the page says when it has nothing to ask.

    ``kind`` is ``first_run``, ``all_done``, ``searching`` or ``paused``. ``search_now`` is true when the page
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
    held: bool = False
    """A job is held in the prep queue, so the page needed ``block`` (#1523)."""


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
    paused: bool = False,
) -> Empty | None:
    """The empty state. Each search fact is read here, only when the state needs it.

    While the search is paused (#1467) the state says so and offers no Search now. A running search
    still comes first.
    """
    first_run = not db.execute("SELECT EXISTS (SELECT 1 FROM jobs)").fetchone()[0]
    if has_researching and not first_run:
        return None  # something is still being worked on, so the day is not done
    if searching():
        return Empty("searching", decide.SEARCHING, False)
    if paused:
        return Empty("paused", pause_words.FIRST_RUN if first_run else pause_words.NEXT_ALL_DONE, False)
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
    reasons: Sequence[str] = (),
    email_targets: Callable[[], Sequence[Mapping[str, str]]] | None = None,
    can_update: bool = False,
    sources_empty: bool = False,
    title_rules: Sequence[tuple[str, str]] = (),
    exceptions: Mapping[Rule, Sequence[str]] | None = None,
    paused: bool = False,
    block: Literal["budget", "credit"] | None = None,
    unusable: Sequence[rule_files.Problem] = (),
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
    The buttons that act in place need three more inputs, all optional: ``reasons`` (the user's pass
    reasons, for the Pass sheet of a research done card), ``email_targets`` (a callable that gives the jobs
    a rejection email may be recorded against, read only when an email card shows) and ``can_update``
    (the Watchtower trigger is set up, so the update card has "Update now"). ``sources_empty`` is
    ``setup_reminders.sources_empty()``: no name in the saved sources list is a source findajob searches.
    ``title_rules`` is the ``(category, pattern)`` pairs of the rules file, read by the route before the
    snapshot; the rules that keep hiding good matches get a card (:func:`rule_check_steps`), right after the
    suggested-rule cards. The main cards come in the order of D2, and ``count`` is how many there are.
    ``exceptions`` is the rules' own exceptions from the same file, read with ``title_rules``; offers are
    worked out only for flagged rules that get their own card (#1537).
    ``paused`` is ``search_pause.is_paused(base_root)``, read by the route before the snapshot (#1467).
    ``block`` is ``actions.waiting_block(db)``, read by the route before the snapshot and only when a job
    is held, because it can make a web request (#1523).
    ``unusable`` is ``rule_files.broken()``, read by the route before the snapshot: no job is scored while
    it is not empty, so its card comes first (#1420).
    """
    ready = ready_steps(db, kept, reasons)
    decide_card = decide_step(db, kept)
    main = (
        *((stopped_card,) if (stopped_card := stopped_step(unusable)) else ()),
        *((decide_card,) if decide_card else ()),
        *interviewing_steps(db, kept, companies_root),
        *ready.drafts,
        *ready.research_done,
        *no_reply_steps(db, kept, today, tz),
        *rejection_steps(db, email_targets),
    )
    waiting = prep_queue.rows(db)
    researching = (*researching_steps(db, kept, writing=ready.writing), *queue_steps(db, waiting, block))
    rules = rule_steps(db)
    zone = tz or local_tz()
    spent = (
        cost_rollups.spend_this_month(db, zone, now=now.replace(tzinfo=ZoneInfo(zone))) if ceiling is not None else 0.0
    )
    flagged = flagged_rules(db, title_rules) if title_rules else []
    excepted = exceptions or {}
    offers: dict[Rule, Offer | NoOffer] = {}
    if len(flagged) <= PER_KIND_MAX:  # more than that is one summary card, which offers nothing
        keys = [(f.category, f.pattern) for f in flagged]
        offers = learned.offers_for(db, keys, excepted, now=now.replace(tzinfo=ZoneInfo(zone)))
    also = (
        *rules,
        *rule_check_steps(flagged, offers, excepted),
        *money_steps(spending.budget_state(spent, ceiling), credit),
        *setup_steps(
            update=update,
            timezone=timezone,
            budget=budget,
            sources=sources,
            can_update=can_update,
            sources_empty=sources_empty,
        ),
        *((closed_card,) if (closed_card := closed_step(db)) else ()),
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
            db,
            when=when,
            search_enabled=search_enabled,
            searching=searching,
            has_researching=bool(researching),
            paused=paused,
        ),
        in_flight=in_flight(db),
        digest="",
        held=any(entry.hold_reason for entry in waiting),
    )
    return replace(home, digest=digest(home))
