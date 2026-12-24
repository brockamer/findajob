"""What the job page offers to do, per state (#1401).

Plain Python, no FastAPI and no templates. The job page route calls this module to
turn a job's stage and a few facts about it into an :class:`ActionPanel`: the heading
and line to show, the buttons (each one a plain form post to ``/jobs/{fp}/<route>``),
the reason chips and the two sheets. The page templates draw the panel; the routes
that receive the posts are in ``web/routes/jobs.py``.

Stage codes never reach the user. Every label here is plain words.

Button routes are the last path segment: ``Button("Research it", "research")`` posts
to ``/jobs/{fp}/research``.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field, replace
from datetime import timedelta
from typing import Literal

from findajob import prep_queue
from findajob.actions import (
    INTERVIEW_FOLDER_UNREADABLE,
    INTERVIEW_MARKED,
    INTERVIEW_NO_RESEARCH,
    INTERVIEW_OVER_BUDGET,
    INTERVIEW_OVER_BUDGET_NOTES_KEPT,
    INTERVIEW_POSTING_MISSING,
    INTERVIEW_POSTING_PASTE,
    POST_APPLICATION_STAGES,
    RESEARCH_REDO_FROM,
    research_redo_origin,
)
from findajob.background_tasks import PREP_TASK_KINDS
from findajob.classification import MIN_USABLE_JD_CHARS, is_fetch_placeholder, posting_missing
from findajob.config_loader import REJECT_REASON_ALIASES, legacy_reject_labels, title_pattern_matches
from findajob.prep.failure_words import REDO_FOLDER_UNREADABLE, REDO_INTERVIEW_FILES, REDO_RESEARCH_NO_POSTING
from findajob.timeutil import parse_utc
from findajob.web import job_story, queue_words, return_to
from findajob.web.title_drafting import draft_title_pattern, draft_title_tokens

# ── words ──────────────────────────────────────────────────────────────────────

PASS_LABEL = "Pass ▾"
HIDE_LABEL = "Hide jobs like this…"
DIFFERENT_JOB_LABEL = "This rejection was for a different job…"
# The two buttons of an accepted offer (#1468). ``accept_offer`` reads them from here: it imports
# this module (through ``all_jobs_bulk``), so the words cannot be imported the other way.
ACCEPT_LABEL = "I accepted this offer"
UNACCEPT_LABEL = "I didn't accept this offer"

KEEP_LABEL = "Looks fine — keep it"
HEADING_CHECK = "Check this one"
LINE_TOO_SHORT = "The posting was too short to judge."
LINE_RESEARCH_STOPPED = "Research stopped before it finished."
LINE_DRAFTS_STOPPED = "Your drafts stopped before they finished."

CONFIRM_REDO = "findajob will delete these drafts and write new ones. Redo them?"
# A Redo that does the research only (#1584). The older pages' confirm uses the sentence too.
REDO_RESEARCH_LABEL = "Redo the research…"
CONFIRM_REDO_RESEARCH = "findajob will research this company again and replace the research you have. Redo it?"
CONFIRM_UNDO_PASS = "findajob will forget why you passed. Undo?"

# Sheet ids the templates open. A button with ``sheet`` set opens the sheet instead of posting.
SHEET_REDO = "redo-drafts"
SHEET_REDO_RESEARCH = "redo-research"
SHEET_UNDO_PASS = "undo-pass"
SHEET_DIFFERENT_JOB = "different-job"
SHEET_ACCEPT = "accept-offer"
SHEET_HIDE = "hide-like-this"

# The reason a company rejection moves with it when the source has none, and the board's own
# default for a re-attribution, which the page shows as the fallback.
FALLBACK_REASON = "Company passed"
REATTRIBUTED_REASON = "Reattributed"

# The one line a list shows after Later, Pass, They passed or Withdrew took the user back to it (#1461).
LIST_RESULT_LATER = "Moved to Later"
LIST_RESULT_PASSED = "Passed"
LIST_RESULT_THEY_PASSED = "They passed"
LIST_RESULT_WITHDREW = "Withdrew"
LIST_RESULT_BROUGHT_BACK = "Brought back"
CHANGE_REASON = "Change reason"
UNDO = "Undo"

TOAST_APPLIED = "Marked as applied"
TOAST_SENT = "Marked as sent."

# Words for a fixed ``?action_error=<code>`` the job page's routes send back. Only these
# codes turn into text; any other value shows nothing and is never echoed. The free-mode
# codes (``free_prep``, ``free_drafts``, ``free_interview``, ``free_interview_research``) carry a
# live sentence the route reads through ``FREE_KINDS``; they are not in this table.
SENT_KEPT = "You already sent these drafts, so findajob kept them."
"""Redo refused: the job's folder holds the drafts it sent (the job page notice and the board's 409)."""

REDO_NO_POSTING = (
    "findajob can't redo these drafts because the saved job description is missing or too short. "
    "Your drafts are unchanged."
)
"""Redo refused at the click (#1523): a run could not replace the drafts it would delete first."""

BUDGET_USED_UP = "Your monthly budget is used up."
"""The notice for a refused generate or research request when the monthly budget is spent."""
SEE_SPENDING = "See spending"
SPENDING_URL = "/spending/"

# The paste box for a missing posting (#1575) and what saving it answers.
PASTE_BOX_NO_TEXT = (
    "No job description saved. Paste it here to use interview prep, the study guide, flashcards and the podcast."
)
# A short text is saved, or the folder has a posting document.
PASTE_BOX_SHORT_TEXT = (
    "The saved job description is missing or too short. Paste the full one here to use interview prep, "
    "the study guide, flashcards and the podcast."
)
# The same two on a job whose company was never researched (#1585): the research needs the posting first.
PASTE_BOX_NO_TEXT_UNRESEARCHED = (
    "No job description saved. findajob needs it to research this company for an interview. Paste it here."
)
PASTE_BOX_SHORT_TEXT_UNRESEARCHED = (
    "The saved job description is missing or too short. findajob needs the full one to research this company "
    "for an interview. Paste it here."
)
POSTING_NEEDED = "This needs the job description, and the saved one is missing or too short."
"""A paid step cannot run without the posting: a refused generate request, and :func:`posting_note`."""
POSTING_TOO_SHORT = "That's too short to be the full job description, so nothing was saved. Paste the whole posting."
POSTING_EXISTS = "This job already has a description, so nothing was changed."

# The Interviewing step before the notes are there (#1585). These are the only sentences on the job page that
# speak of cost, and only when the click is not known to cost nothing. None of them gives a figure.
_RESEARCH_FIRST = "findajob has to research this company before it can prepare you for the interview."
RESEARCH_OFFER = (
    f"{_RESEARCH_FIRST} This costs money. One click pays for the research, your interview notes, "
    "a study guide and flashcards."
)
RESEARCH_OFFER_PODCAST = (
    f"{_RESEARCH_FIRST} This costs money. One click pays for the research, your interview notes, "
    "a study guide, flashcards and a podcast episode."
)
RESEARCH_OFFER_FREE = (
    f"{_RESEARCH_FIRST} One click does the research, your interview notes, a study guide and flashcards."
)
RESEARCH_NEEDS_POSTING = f"{_RESEARCH_FIRST} It needs the job description first. Paste it above."
RESEARCH_RUNNING = "findajob is researching this company. After that, it writes your interview notes."
RESEARCH_RETRY_FREE = "The last try stopped before it finished. A new try does the research from the start."
RESEARCH_RETRY = (
    "The last try stopped before it finished. A new try does the research from the start and costs money again."
)
NOTES_OFFER_FREE = "Your research is saved, but your interview notes aren't written yet."
NOTES_OFFER = f"{NOTES_OFFER_FREE} Writing them costs money. You don't pay for the research again."
RESEARCH_BUTTON = "Research the company and write my notes"
NOTES_BUTTON = "Write my interview notes"
STARTING = "Starting…"
"""What either button reads after the click."""

STILL_WORKING = "findajob is still working on this job. Try again when it finishes."

NOTICES: dict[str, str] = {
    "sent_kept": SENT_KEPT,
    "spend_ceiling": BUDGET_USED_UP,
    "redo_no_posting": REDO_NO_POSTING,
    "redo_research_no_posting": REDO_RESEARCH_NO_POSTING,
    "redo_unreadable": REDO_FOLDER_UNREADABLE,
    "redo_interview_files": REDO_INTERVIEW_FILES,
    "prep_running": STILL_WORKING,
    "interview_running": STILL_WORKING,
    "undo_expired": "It's too late to undo that here.",
    "save_busy": "findajob is busy right now. Try again in a minute.",
    "stale": "This job changed since the page loaded. Here's where it is now.",
    "pick_job": "Choose the job this rejection was for.",
    "missing_target": "Choose the job this rejection was for.",
    "interview_no_posting": INTERVIEW_POSTING_MISSING,
    "interview_no_posting_moved": INTERVIEW_MARKED + INTERVIEW_POSTING_MISSING,
    "interview_paste_posting": INTERVIEW_POSTING_PASTE,
    "interview_paste_posting_moved": INTERVIEW_MARKED + INTERVIEW_POSTING_PASTE,
    "interview_no_research": INTERVIEW_NO_RESEARCH,
    "interview_no_research_moved": INTERVIEW_MARKED + INTERVIEW_NO_RESEARCH,
    "interview_over_budget": INTERVIEW_OVER_BUDGET,
    "interview_over_budget_notes_kept": INTERVIEW_OVER_BUDGET_NOTES_KEPT,
    "folder_unreadable": INTERVIEW_FOLDER_UNREADABLE,
    "folder_unreadable_moved": INTERVIEW_MARKED + INTERVIEW_FOLDER_UNREADABLE,
    "posting_too_short": POSTING_TOO_SHORT,
    "posting_exists": POSTING_EXISTS,
    "hide_empty": "Write what to hide first.",
    "hide_pattern": "findajob couldn't read that pattern.",
    "hide_failed": "findajob couldn't save that. Try again.",
    "hide_no_section": "findajob couldn't save this to your profile. Add it in Setup instead.",
}

# The words for a fixed ``?done=<code>`` that shows a message (``applied`` is the toast).
DONE_NOTICES: dict[str, str] = {
    "hidden": "findajob will hide jobs like this from now on.",
    "notes_saved": "Notes saved.",
    "score_restored": "Back to how findajob first ranked it.",
    "brought_back": "Brought back. This job is in your lists again.",
    "posting_saved": "Job description saved. You can now make your interview notes.",
    "posting_saved_only": "Job description saved.",  # the company was never researched (#1585)
    return_to.LEFT_QUEUE: queue_words.TAKEN_OUT,
}

# The task kinds each free-mode refusal code speaks for (``materials._free_mode_notice``).
FREE_KINDS: dict[str, tuple[str, ...]] = {
    "free_prep": ("prep",),
    "free_drafts": ("prep_phase_b",),
    "free_interview": ("interview_prep",),
    "free_interview_research": ("interview_research",),
}


def notice(code: str) -> str:
    """The sentence for a fixed error code, or ``""`` for anything else (never echoed)."""
    return NOTICES.get(code, "")


def is_budget_notice(text: str) -> bool:
    """True for a sentence that says the budget is used up: its notice carries a "See spending" button."""
    return text in (BUDGET_USED_UP, INTERVIEW_OVER_BUDGET, INTERVIEW_OVER_BUDGET_NOTES_KEPT)


def done_notice(code: str) -> str:
    """The sentence for a fixed ``done`` code, or ``""`` for anything else."""
    return DONE_NOTICES.get(code, "")


def applied_toast(synthetic: bool) -> str:
    """The toast after "I applied" (or "I sent it" on an outreach job)."""
    return TOAST_SENT if synthetic else TOAST_APPLIED


# ── the list's one-line result (#1461) ─────────────────────────────────────────


@dataclass(frozen=True)
class ResultLine:
    """What a list says after an action took the user back to it: ``{label}: {title}.`` and the buttons.

    ``title_href`` and each of ``links`` (``(text, href)``) go to the job page, with the origin and ``#actions``.
    ``undo_action`` is the address of the existing undo route, with the origin; the template posts to it.
    It is ``""`` for a line with no Undo (Bring back, Take out of the queue), and the template then draws
    no Undo form.
    """

    label: str
    title: str
    title_href: str
    links: tuple[tuple[str, str], ...]
    undo_action: str
    undo_label: str = UNDO


@dataclass(frozen=True)
class _ListDone:
    label: str
    stage: str | None  # the job's stage the line is true for; None: true while the job is not archived
    undo_route: str  # "" for a line with no Undo
    change_reason: bool
    left_queue: bool = False  # true only while the job has no row in the prep queue


_LIST_DONE: dict[str, _ListDone] = {
    return_to.LATER: _ListDone(LIST_RESULT_LATER, "waitlisted", "bring-back", False),
    return_to.PASSED: _ListDone(LIST_RESULT_PASSED, "rejected", "undo-pass", True),
    return_to.THEY_PASSED: _ListDone(LIST_RESULT_THEY_PASSED, "not_selected", "undo-they-passed", True),
    return_to.WITHDREW: _ListDone(LIST_RESULT_WITHDREW, "withdrawn", "undo-withdrew", False),
    return_to.BROUGHT_BACK: _ListDone(LIST_RESULT_BROUGHT_BACK, None, "", False),
    return_to.LEFT_QUEUE: _ListDone(queue_words.TAKEN_OUT, None, "", False, left_queue=True),
}
assert set(_LIST_DONE) == set(return_to.LIST_DONE)


def list_result(
    db: sqlite3.Connection, done: str | None, raw_job: str | None, origin: return_to.Origin
) -> ResultLine | None:
    """The result line for ``?done=<code>&job=<fingerprint>`` on a list, or ``None``.

    ``done`` must be one of the list codes and ``raw_job`` a well-formed fingerprint of a job whose
    stage is the one that code leaves it in now, so a reload after Undo, a stale link and a crafted value
    show nothing. Bring back has no stage: its check is only that the job is not archived, so its line
    shows for any job that is not archived, and it has no Undo (#1465). Take out of the queue is the same,
    and its line also needs the job to have no row in the prep queue (#1523). No request value is echoed:
    the text is fixed words and the job's own title.
    """
    fingerprint = return_to.parse_fingerprint(raw_job)
    spec = _LIST_DONE.get(done or "")
    if spec is None or fingerprint is None:
        return None
    row = db.execute(
        "SELECT id, title, synthetic, stage, archived_at FROM jobs WHERE fingerprint = ?", (fingerprint,)
    ).fetchone()
    if row is None:
        return None
    if spec.stage is None:
        if row["archived_at"] is not None:
            return None
    elif row["stage"] != spec.stage:
        return None
    if spec.left_queue and prep_queue.entry(db, row["id"]) is not None:
        return None
    job_page = return_to.job_page_url(fingerprint)
    href = f"{job_page}{origin.query()}#actions"
    return ResultLine(
        label=spec.label,
        title=job_story.display_title(row["title"], bool(row["synthetic"])),
        title_href=href,
        links=((CHANGE_REASON, href),) if spec.change_reason else (),
        undo_action=f"{job_page}{spec.undo_route}{origin.query()}" if spec.undo_route else "",
    )


# ── the posting ────────────────────────────────────────────────────────────────


def is_short_posting(text: str | None) -> bool:
    """True when the stored posting is too short to judge.

    The floor is the scorer's own (``classification.MIN_USABLE_JD_CHARS``): under it the
    scorer treats the posting as missing and works from the title and company alone.
    Prep's 50-character floor says whether prep can run, which is another question.
    A fetch stand-in line (``[ERROR fetching JD: …]`` and the like, #1517) is no posting, however
    long its error text is. The wall-page phrases ``jd_is_usable`` also checks are not about
    length, so they are left out.
    """
    return len((text or "").strip()) < MIN_USABLE_JD_CHARS or is_fetch_placeholder(text)


# ── the panel ──────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class Button:
    """One action. ``route`` is the last path segment of ``/jobs/{fp}/<route>``.

    ``kind`` is the button style (``primary``, ``ghost``, ``danger`` or ``""``).
    ``sheet`` is the id of the sheet to open instead of posting at once; ``confirm`` is the
    sentence that sheet asks. The ``pass`` button opens the reason chips in
    ``ActionPanel.pass_reasons`` instead of a sheet. ``agreed`` is sent along by the sheet's form.
    """

    label: str
    route: str
    kind: str = ""
    confirm: str | None = None
    sheet: str | None = None
    agreed: str | None = None


@dataclass
class ActionPanel:
    """Everything the actions block of the page shows for one job.

    ``heading`` and ``line`` are the words above the buttons. ``pass_reasons`` are the chips
    behind the ``pass`` button. ``change_reasons`` are the chips that change the reason of a
    closed job (post to ``change_route``), with ``current_reason`` the one in force, in its
    current words. ``hide_like_this`` and ``different_job`` ask for those two sheets.

    The last three are for a job in the prep queue (:func:`queued_panel`): ``queue_lines`` say where it
    stands, ``see_spending`` adds the "See spending" button and ``start_label`` is the start button's
    words, or ``""``. The template draws that button itself, because it posts to
    ``/jobs/start-waiting``, which is not under the job's address.
    """

    heading: str | None = None
    line: str | None = None
    buttons: list[Button] = field(default_factory=list)
    pass_reasons: tuple[str, ...] = ()
    change_reasons: tuple[str, ...] = ()
    change_route: str = ""
    current_reason: str = ""
    hide_like_this: bool = False
    different_job: bool = False
    queue_lines: tuple[str, ...] = ()
    see_spending: bool = False
    start_label: str = ""

    @property
    def empty(self) -> bool:
        return not (
            self.heading
            or self.line
            or self.buttons
            or self.change_reasons
            or self.hide_like_this
            or self.different_job
        )


def pass_reason_chips(reasons: Sequence[str]) -> tuple[str, ...]:
    """The user's reasons in their order, with "Not relevant" (any case) first when present."""
    listed = [r for r in reasons if r and r.strip()]
    first = [r for r in listed if r.strip().lower() == "not relevant"]
    return (*first, *(r for r in listed if r not in first))


def display_reason(stored: str | None, reasons: Sequence[str]) -> str:
    """A stored reason in its current words: an old label that has been renamed shows as the new one.

    Only a label ``config_loader.legacy_reject_labels`` reports as active is mapped (the new
    label is listed and the old one is not). The board's "Reattributed" shows as "Company passed".
    The row is not rewritten.
    """
    text = (stored or "").strip()
    if text == REATTRIBUTED_REASON:
        return FALLBACK_REASON
    if text in legacy_reject_labels(reasons):
        return REJECT_REASON_ALIASES[text]
    return text


# Routes that start a prep run or move the job's folder (into or out of ``_waitlisted/``,
# ``_rejected/`` and the other stage folders). While prep runs they are not offered.
_FOLDER_ROUTES = frozenset(
    {
        "research",
        "write",
        "applied",
        "later",
        "pass",
        "redo-drafts",
        "redo-research",
        "bring-back",
        "bring-back-research",
        "undo-pass",
        "back-in-play",
    }
)

_PRE_APPLICATION = frozenset({"scored", "briefing_ready", "materials_drafted", "manual_review", "waitlisted"})
_APPLIED_GROUP = frozenset({"applied", "response_received", "interview", "offer"})


def _applied_button(synthetic: bool, kind: str = "") -> Button:
    return Button("I sent it" if synthetic else "I applied", "applied", kind)


ARCHIVED_LINE = "You archived this job. It stays out of your lists until you bring it back."
BRING_BACK_FROM_ARCHIVE = "Bring back"


def archived_panel() -> ActionPanel:
    """The panel of an archived job (#1465): one line and one button, Bring back.

    It replaces ``build_panel``'s answer while ``jobs.archived_at`` is set, so the page offers no
    Research, I applied or Pass on a job that stays out of the user's lists. Notes and documents are
    not part of the panel and work as before.
    """
    return ActionPanel(line=ARCHIVED_LINE, buttons=[Button(BRING_BACK_FROM_ARCHIVE, "unarchive", "primary")])


def build_panel(
    *,
    stage: str,
    synthetic: bool,
    dupe: bool,
    has_briefing: bool,
    interrupted: Literal["research", "drafts"] | None,
    set_aside: bool,
    prep_running: bool,
    reasons: Sequence[str],
    current_reason: str = "",
    short_posting: bool = False,
    weak_match: bool = False,
    accepted: bool = False,
    redo_research: bool = False,
    redo_drafts: bool = True,
    redo_scope_research: bool = False,
) -> ActionPanel:
    """The actions for one job, from its stage and a few facts about it.

    ``has_briefing`` is true for a ``scored`` job that kept its briefing
    (``prep.briefing.has_kept_briefing``). ``interrupted`` comes
    from :func:`interrupted_prep`, ``set_aside`` from :func:`set_aside_by_findajob`, and
    ``prep_running`` from ``actions.prep_is_running``. ``reasons`` is the user's reason list
    (``config_loader.load_reject_reasons()[0]``); ``current_reason`` is the stored reason of
    a closed job. ``short_posting`` is :func:`is_short_posting` of the stored posting.
    ``weak_match`` is ``actions.is_weak_match`` of the job's score: the board counts the job
    as a weak match, so a ``scored`` job offers "Looks fine — keep it" as the Archive tab's
    Promote does. ``accepted`` is ``actions.offer_accepted``: at Offer it swaps the accept
    button (which opens its own sheet, ``_accept_sheet.html``) for the one that takes it back.
    ``redo_research`` is ``actions.research_redo_offered``. With the drafts ready it takes the place of
    "Redo my drafts…", because there are none. ``redo_drafts`` is false when a Redo at that stage would
    be refused and there are no drafts, so "Redo my drafts…" would promise what cannot happen (#1584).
    ``redo_scope_research``: a Redo would do the research only. With the drafts ready and no
    ``redo_research`` the folder holds neither, and the button is still "Redo the research…", on the route
    that accepts a job without research.

    A job findajob is working on gets no buttons that start work or move the folder. A job
    before research (found but not yet looked at), a job being researched and a duplicate get
    an empty panel.
    """
    chips = pass_reason_chips(reasons)

    if dupe or stage in ("discovered", "enriched", "prep_in_progress"):
        return ActionPanel()

    panel = ActionPanel()
    redo: list[Button] = []
    if redo_research:
        redo = [Button(REDO_RESEARCH_LABEL, "redo-research", confirm=CONFIRM_REDO_RESEARCH, sheet=SHEET_REDO_RESEARCH)]
    if stage in _PRE_APPLICATION:
        panel.hide_like_this = True
        keep = [Button(KEEP_LABEL, "keep")] if stage == "scored" and weak_match else []
        if stage == "scored" and not has_briefing:
            if interrupted == "research":
                panel.line = LINE_RESEARCH_STOPPED
            # An outreach job can be sent from its speculative briefing alone (#1548).
            sent = [_applied_button(synthetic)] if synthetic else []
            research = Button("Research it", "research", "primary")
            panel.buttons = [research, *sent, *redo, *keep, Button("Later", "later")]
        elif stage in ("scored", "briefing_ready"):
            if interrupted == "drafts":
                panel.line = LINE_DRAFTS_STOPPED
                first = Button("Finish my drafts", "write", "primary")
            else:
                if interrupted == "research":  # a research redo that stopped (#1584)
                    panel.line = LINE_RESEARCH_STOPPED
                first = Button("Write my application", "write", "primary")
            panel.buttons = [first, _applied_button(synthetic), *redo, *keep, Button("Later", "later")]
        elif stage == "materials_drafted":
            if interrupted == "research":
                panel.line = LINE_RESEARCH_STOPPED
            if redo_scope_research and not redo:
                redo = [
                    Button(
                        REDO_RESEARCH_LABEL,
                        "redo-drafts",
                        confirm=CONFIRM_REDO_RESEARCH,
                        sheet=SHEET_REDO_RESEARCH,
                        agreed="research",
                    )
                ]
            if redo_drafts and not redo:
                redo = [Button("Redo my drafts…", "redo-drafts", confirm=CONFIRM_REDO, sheet=SHEET_REDO)]
            panel.buttons = [_applied_button(synthetic, "primary"), *redo, Button("Later", "later")]
        elif stage == "manual_review":
            panel.heading = HEADING_CHECK
            if short_posting:
                panel.line = LINE_TOO_SHORT
            panel.buttons = [
                Button(KEEP_LABEL, "keep", "primary"),
                Button("Research it", "research"),
                Button("Later", "later"),
            ]
        else:  # waitlisted
            panel.buttons = [
                Button("Bring back", "bring-back", "primary"),
                Button("Bring back and research", "bring-back-research"),
            ]
        panel.buttons.append(Button(PASS_LABEL, "pass", "ghost"))
        panel.pass_reasons = chips
    elif stage in _APPLIED_GROUP:
        panel.buttons = _applied_group_buttons(stage, accepted)
    elif stage == "rejected":
        if set_aside:
            panel.buttons = [Button("Bring it back", "undo-pass", "primary")]
        else:
            panel.buttons = [Button("Undo pass", "undo-pass", confirm=CONFIRM_UNDO_PASS, sheet=SHEET_UNDO_PASS)]
            panel.change_reasons = chips
            panel.change_route = "pass-reason"
            panel.current_reason = display_reason(current_reason, reasons)
            panel.hide_like_this = True
    elif stage == "not_selected":
        panel.buttons = [Button("Undo — they didn't pass", "undo-they-passed")]
        panel.change_reasons = chips
        panel.change_route = "they-passed-reason"
        panel.current_reason = display_reason(current_reason, reasons)
        panel.different_job = True
    elif stage == "withdrawn":
        panel.buttons = [Button("Undo withdraw", "undo-withdrew"), Button("Keep as a backup", "keep-as-backup")]
    elif stage == "withdrawn_fallback":
        panel.buttons = [Button("Back in play", "back-in-play", "primary"), Button(PASS_LABEL, "pass", "ghost")]
        panel.pass_reasons = chips

    if prep_running:
        panel.buttons = [b for b in panel.buttons if b.route not in _FOLDER_ROUTES]
        panel.pass_reasons = ()
        if interrupted:
            panel.line = None
    return panel


# The buttons a job in the prep queue does not show (#1523): each starts a prep, except Bring back,
# which would take a queued "Bring back and research" out of the queue without saying so.
_QUEUED_DROPS = frozenset({"research", "write", "redo-drafts", "redo-research", "bring-back", "bring-back-research"})
LEAVE_QUEUE_ROUTE = "leave-queue"


def queued_panel(
    panel: ActionPanel,
    waiting: queue_words.Waiting,
    action: str,
    *,
    has_drafts: bool,
    has_research: bool,
    research_only: bool = False,
    limit_line: str = "",
    block: str | None = None,
    held_count: int = 0,
) -> ActionPanel:
    """``build_panel``'s answer for a job that waits in the prep queue, in line or held (#1523).

    It drops :data:`_QUEUED_DROPS` and the "stopped" lines, and adds the job's line and "Take out of the
    queue". Every other button stays. ``action`` is the row's: a queued Redo also says what happens to what
    the job has. ``has_drafts`` and ``has_research`` are what a Redo that deletes the prep folder would
    delete now. ``research_only``: the Redo would do the research only, and there is research now (#1584).

    In line, ``limit_line`` is the daily free limit's sentence while it stops this job, else ``""``.
    Held, ``block`` is ``actions.waiting_block`` and ``held_count`` is every held job, because the one
    start button starts them all. The button shows only when nothing blocks.
    """
    held = waiting.hold_reason is not None
    if waiting.hold_reason is None:
        lines = [queue_words.job_line(waiting.ahead), limit_line]
    else:
        lines = [queue_words.held_job_line(block, waiting.hold_reason)]
    if action == "redo":
        if research_only:
            lines.append(queue_words.KEEPS_RESEARCH_UNTIL_READY)
        elif has_drafts:
            lines.append(queue_words.KEEPS_DRAFTS)
        elif has_research:
            lines.append(queue_words.KEEPS_RESEARCH)
    return replace(
        panel,
        line=None if panel.line in (LINE_RESEARCH_STOPPED, LINE_DRAFTS_STOPPED) else panel.line,
        buttons=[
            Button(queue_words.TAKE_OUT, LEAVE_QUEUE_ROUTE),
            *(b for b in panel.buttons if b.route not in _QUEUED_DROPS),
        ],
        queue_lines=tuple(line for line in lines if line),
        see_spending=held and block == "budget",
        start_label=queue_words.start_button(held_count) if held and block is None else "",
    )


def posting_note(
    *,
    stage: str,
    synthetic: bool,
    dupe: bool,
    prep_running: bool,
    posting: str | None,
    line: str | None = None,
    redo_matters: bool = False,
) -> str:
    """:data:`POSTING_NEEDED` when the page offers a prep that cannot run without a posting, else ``""``.

    For a real job before applying whose stored posting is missing or too short (#1523): the notice about a
    waiting job that could not start sends the user here, and this says why. The paste box is not
    offered at these stages (``actions.can_paste_posting``).

    With the drafts ready the next step is to apply, which needs no posting, so there it shows only when
    ``redo_matters``: a Redo waits in the queue, or :func:`last_prep_stopped`. It is left out when ``line``,
    the panel's own line, already says that the posting is short.
    """
    if stage not in _PRE_APPLICATION or synthetic or dupe or prep_running or line == LINE_TOO_SHORT:
        return ""
    if stage == "materials_drafted" and not redo_matters:
        return ""
    return POSTING_NEEDED if posting_missing(posting) else ""


def _applied_group_buttons(stage: str, accepted: bool = False) -> list[Button]:
    """Applied, Interviewing, Offer and a reply received: what the user can record next."""
    interview = Button("Interview scheduled", "interview", "primary")
    offer = Button("Got an offer", "offer")
    passed = Button("They passed", "they-passed")
    withdrew = Button("I withdrew", "withdrew")
    backup = Button("I withdrew — keep as a backup", "withdrew-backup")
    if stage == "offer":
        rest = [Button("Interview scheduled", "interview"), passed, withdrew, backup]
        if accepted:
            return [*rest, Button(UNACCEPT_LABEL, "not-accepted", "ghost")]
        return [Button(ACCEPT_LABEL, "accepted", "primary", sheet=SHEET_ACCEPT), *rest]
    # No "Interview scheduled" at interview: a second click re-runs the paid interview prep.
    # The redo is its own button with a confirm sheet, in the prep pack (_pack.html).
    if stage == "interview":
        return [offer, passed, withdrew, backup, Button("Undo interview", "undo-interview")]
    if stage == "response_received":  # the handlers refuse "They passed" and "keep as a backup" here
        return [interview, offer, withdrew]
    assert stage in POST_APPLICATION_STAGES
    return [interview, offer, passed, withdrew, backup]


# ── the Interviewing step (#1585) ──────────────────────────────────────────────

RESEARCHED = ("ready", "speculative")
"""The answers of ``actions.interview_research_state`` that mean the notes can be written. An outreach job's
approved research counts."""


@dataclass(frozen=True)
class InterviewStep:
    """What the Interviewing step adds to its documents.

    ``researching`` shows :data:`RESEARCH_RUNNING`. ``lines`` and ``button`` are what is missing and the
    click that makes it. ``complete``: the research and the notes are both there, so the page offers to redo
    the notes and to make the study guide, flashcards and episodes.
    """

    researching: bool = False
    lines: tuple[str, ...] = ()
    button: Button | None = None
    complete: bool = False


def interview_step(
    *,
    research: Literal["ready", "missing", "unknown", "speculative"],
    running: bool,
    has_notes: bool,
    needs_posting: bool,
    last_try_stopped: bool,
    podcast: bool,
    costs_money: Callable[[str], bool],
) -> InterviewStep:
    """The Interviewing step of a job at ``interview`` that is not archived. The first match wins.

    ``research`` is ``actions.interview_research_state``. ``running``: an ``interview_prep`` task is going.
    ``needs_posting``: a real job whose stored posting is missing. ``last_try_stopped`` is
    :func:`last_interview_prep_stopped`. ``podcast``: the click would also make an episode. ``costs_money`` is
    asked, with a launch kind of ``free_mode.KIND_ROLES``, only when a button shows.
    """
    researched = research in RESEARCHED
    if running:
        return InterviewStep(researching=not researched, complete=researched and has_notes)
    if research == "unknown":
        return InterviewStep(lines=(INTERVIEW_FOLDER_UNREADABLE,))
    if researched:
        if has_notes:
            return InterviewStep(complete=True)
        line = NOTES_OFFER if costs_money("interview_prep") else NOTES_OFFER_FREE
        return InterviewStep(lines=(line,), button=Button(NOTES_BUTTON, "interview", "primary"))
    if needs_posting:
        return InterviewStep(lines=(RESEARCH_NEEDS_POSTING,))
    if costs_money("interview_research"):
        retry, offer = RESEARCH_RETRY, RESEARCH_OFFER_PODCAST if podcast else RESEARCH_OFFER
    else:
        retry, offer = RESEARCH_RETRY_FREE, RESEARCH_OFFER_FREE
    return InterviewStep(
        lines=(retry, offer) if last_try_stopped else (offer,),
        button=Button(RESEARCH_BUTTON, "interview-research", "primary"),
    )


def last_interview_prep_stopped(db: sqlite3.Connection, job_id: str) -> bool:
    """True when the job's newest ``interview_prep`` task failed or was paused."""
    task = db.execute(
        "SELECT status FROM background_tasks WHERE job_id=? AND kind='interview_prep' ORDER BY id DESC LIMIT 1",
        (job_id,),
    ).fetchone()
    return task is not None and task[0] in ("failed", "paused")


# ── interrupted prep ───────────────────────────────────────────────────────────

# The task's finish time is read to the second, while the job's stage change is stamped to the
# microsecond just before it, so a real failure can look a moment older than its own reset.
_CLOCK_SLACK = timedelta(seconds=2)


def interrupted_prep(
    db: sqlite3.Connection, job_id: str, stage: str, has_briefing: bool
) -> Literal["research", "drafts"] | None:
    """Which prep run stopped early, from the newest prep task of the job, else ``None``.

    Only when :func:`last_prep_stopped`. A research redo gives ``"research"`` at every stage it can
    start from on this page (#1584). For any other run, only a ``scored`` or ``briefing_ready`` job can read as
    interrupted: ``briefing_ready``, or ``scored`` with a kept briefing, gives ``"drafts"``; ``scored``
    with none gives ``"research"``.
    """
    if stage not in RESEARCH_REDO_FROM or not last_prep_stopped(db, job_id):
        return None
    task = _newest_prep_task(db, job_id)
    # The run's own claim, not the newest one: a claim that was handed back started no run.
    if task is not None and research_redo_origin(db, job_id, run_started_at=task[1]) is not None:
        return "research"
    if stage not in ("scored", "briefing_ready"):
        return None
    return "drafts" if stage == "briefing_ready" or has_briefing else "research"


def _newest_prep_task(db: sqlite3.Connection, job_id: str) -> tuple[str, str | None, str | None] | None:
    """``(status, started_at, finished_at)`` of the job's newest prep task, or ``None``."""
    marks = ",".join("?" for _ in PREP_TASK_KINDS)
    task = db.execute(
        f"SELECT status, started_at, finished_at FROM background_tasks WHERE job_id=? AND kind IN ({marks}) "
        "ORDER BY id DESC LIMIT 1",
        (job_id, *PREP_TASK_KINDS),
    ).fetchone()
    return None if task is None else (task[0], task[1], task[2])


def last_prep_stopped(db: sqlite3.Connection, job_id: str) -> bool:
    """True when the job's last prep run stopped early and nothing has moved the job since.

    That is: the newest ``prep`` or ``prep_phase_b`` task ``failed`` or was ``paused`` and is newer
    than the job's last stage change (a job passed on and brought back since has moved on).
    The last stage change is the later of ``jobs.stage_updated`` and the newest ``stage`` row of
    ``audit_log``: ``handle_rejection``, ``handle_waitlist``, ``un_reject_job`` and
    ``handle_reactivate`` change the stage without stamping ``stage_updated``.

    The times are compared as dates, never as text: the task table stores
    ``YYYY-MM-DD HH:MM:SS`` and the job stores ISO ``T`` with an offset.
    """
    task = _newest_prep_task(db, job_id)
    if task is None or task[0] not in ("failed", "paused"):
        return False
    job = db.execute("SELECT stage_updated FROM jobs WHERE id=?", (job_id,)).fetchone()
    # Read every stage row and take the latest as a date: the column's text is not ordered across formats.
    audited = db.execute("SELECT changed_at FROM audit_log WHERE job_id=? AND field_changed='stage'", (job_id,))
    task_at = parse_utc(task[2]) or parse_utc(task[1])
    stamps = [parse_utc(job[0]) if job is not None else None, *(parse_utc(r[0]) for r in audited.fetchall())]
    changed_at = max((t for t in stamps if t is not None), default=None)
    if task_at is None:
        return False
    return changed_at is None or task_at + _CLOCK_SLACK >= changed_at


# ── set aside ──────────────────────────────────────────────────────────────────


# A rejected job triage closed itself (#1403, D7): the newest stage change into ``rejected`` came
# from ``discovered`` or ``enriched``, and the job is not a duplicate. The COALESCE makes a rejected
# job with no such history read as "not set aside" (0), so ``NOT (...)`` keeps it.
SET_ASIDE_SQL = (
    "(jobs.stage = 'rejected' AND COALESCE(jobs.dupe_of,'') = '' AND "
    "COALESCE((SELECT a.old_value FROM audit_log a "
    "WHERE a.job_id = jobs.id AND a.field_changed = 'stage' AND a.new_value = 'rejected' "
    "ORDER BY a.changed_at DESC, a.id DESC LIMIT 1), '') IN ('discovered','enriched'))"
)


def set_aside_by_findajob(db: sqlite3.Connection, job_id: str, stage: str, dupe: bool) -> bool:
    """True when triage closed this job itself, not the user.

    ``changed_by`` cannot tell the two apart, so the rule is :data:`SET_ASIDE_SQL`: the newest
    stage change into ``rejected`` came from ``discovered`` or ``enriched`` (triage writes those
    rows only from those stages; a user passes from ``scored`` or later), and the job is not a
    duplicate.
    """
    if stage != "rejected" or dupe:
        return False
    return db.execute(f"SELECT 1 FROM jobs WHERE id = ? AND {SET_ASIDE_SQL}", (job_id,)).fetchone() is not None


# ── Hide jobs like this ────────────────────────────────────────────────────────


def hide_phrase(title: str) -> str:
    """The words the drafted title rule matches, joined by spaces.

    The Hide sheet quotes these, not the whole title, because they are what the rule hides. It is ""
    when the title drafts nothing, and when the drafted rule would not match its own title (a
    seniority word between two content words, a trailing symbol the word boundary cannot anchor):
    the sheet then offers no title choice. The match is the prefilter's own
    (``config_loader.title_pattern_matches``), so the check cannot drift from the real filter.
    """
    title = title or ""
    words = " ".join(draft_title_tokens(title))
    if words and not title_pattern_matches(draft_title_pattern(title), title):
        return ""
    return words
