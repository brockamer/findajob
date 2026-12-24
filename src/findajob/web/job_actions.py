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
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Literal

from findajob.actions import (
    INTERVIEW_MARKED,
    INTERVIEW_POSTING_MISSING,
    INTERVIEW_POSTING_PASTE,
    POST_APPLICATION_STAGES,
)
from findajob.background_tasks import PREP_TASK_KINDS
from findajob.classification import MIN_USABLE_JD_CHARS, is_fetch_placeholder
from findajob.config_loader import REJECT_REASON_ALIASES, legacy_reject_labels, title_pattern_matches
from findajob.timeutil import parse_utc
from findajob.web import job_story, return_to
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
CONFIRM_UNDO_PASS = "findajob will forget why you passed. Undo?"

# Sheet ids the templates open. A button with ``sheet`` set opens the sheet instead of posting.
SHEET_REDO = "redo-drafts"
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
# codes (``free_prep``, ``free_drafts``, ``free_interview``) carry a live sentence the
# route reads through ``FREE_KINDS``; they are not in this table.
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
POSTING_TOO_SHORT = "That's too short to be the full job description, so nothing was saved. Paste the whole posting."
POSTING_EXISTS = "This job already has a description, so nothing was changed."

NOTICES: dict[str, str] = {
    "sent_kept": SENT_KEPT,
    "spend_ceiling": BUDGET_USED_UP,
    "redo_no_posting": REDO_NO_POSTING,
    "prep_running": "findajob is still working on this job. Try again when it finishes.",
    "undo_expired": "It's too late to undo that here.",
    "save_busy": "findajob is busy right now. Try again in a minute.",
    "stale": "This job changed since the page loaded. Here's where it is now.",
    "pick_job": "Choose the job this rejection was for.",
    "missing_target": "Choose the job this rejection was for.",
    "interview_no_posting": INTERVIEW_POSTING_MISSING,
    "interview_no_posting_moved": INTERVIEW_MARKED + INTERVIEW_POSTING_MISSING,
    "interview_paste_posting": INTERVIEW_POSTING_PASTE,
    "interview_paste_posting_moved": INTERVIEW_MARKED + INTERVIEW_POSTING_PASTE,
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
}

# The task kinds each free-mode refusal code speaks for (``materials._free_mode_notice``).
FREE_KINDS: dict[str, tuple[str, ...]] = {
    "free_prep": ("prep",),
    "free_drafts": ("prep_phase_b",),
    "free_interview": ("interview_prep",),
}


def notice(code: str) -> str:
    """The sentence for a fixed error code, or ``""`` for anything else (never echoed)."""
    return NOTICES.get(code, "")


def is_budget_notice(text: str) -> bool:
    """True for the budget-used-up sentence: its notice carries a "See spending" button."""
    return text == BUDGET_USED_UP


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
    It is ``""`` for a line with no Undo (Bring back), and the template then draws no Undo form.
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


_LIST_DONE: dict[str, _ListDone] = {
    return_to.LATER: _ListDone(LIST_RESULT_LATER, "waitlisted", "bring-back", False),
    return_to.PASSED: _ListDone(LIST_RESULT_PASSED, "rejected", "undo-pass", True),
    return_to.THEY_PASSED: _ListDone(LIST_RESULT_THEY_PASSED, "not_selected", "undo-they-passed", True),
    return_to.WITHDREW: _ListDone(LIST_RESULT_WITHDREW, "withdrawn", "undo-withdrew", False),
    return_to.BROUGHT_BACK: _ListDone(LIST_RESULT_BROUGHT_BACK, None, "", False),
}
assert set(_LIST_DONE) == set(return_to.LIST_DONE)


def list_result(
    db: sqlite3.Connection, done: str | None, raw_job: str | None, origin: return_to.Origin
) -> ResultLine | None:
    """The result line for ``?done=<code>&job=<fingerprint>`` on a list, or ``None``.

    ``done`` must be one of the list codes and ``raw_job`` a well-formed fingerprint of a job whose
    stage is the one that code leaves it in now, so a reload after Undo, a stale link and a crafted value
    show nothing. Bring back has no stage: its check is only that the job is not archived, so its line
    shows for any job that is not archived, and it has no Undo (#1465). No request value is echoed: the
    text is fixed words and the job's own title.
    """
    fingerprint = return_to.parse_fingerprint(raw_job)
    spec = _LIST_DONE.get(done or "")
    if spec is None or fingerprint is None:
        return None
    row = db.execute(
        "SELECT title, synthetic, stage, archived_at FROM jobs WHERE fingerprint = ?", (fingerprint,)
    ).fetchone()
    if row is None:
        return None
    if spec.stage is None:
        if row["archived_at"] is not None:
            return None
    elif row["stage"] != spec.stage:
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
    ``ActionPanel.pass_reasons`` instead of a sheet.
    """

    label: str
    route: str
    kind: str = ""
    confirm: str | None = None
    sheet: str | None = None


@dataclass
class ActionPanel:
    """Everything the actions block of the page shows for one job.

    ``heading`` and ``line`` are the words above the buttons. ``pass_reasons`` are the chips
    behind the ``pass`` button. ``change_reasons`` are the chips that change the reason of a
    closed job (post to ``change_route``), with ``current_reason`` the one in force, in its
    current words. ``hide_like_this`` and ``different_job`` ask for those two sheets.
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

    A job findajob is working on gets no buttons that start work or move the folder. A job
    before research (found but not yet looked at), a job being researched and a duplicate get
    an empty panel.
    """
    chips = pass_reason_chips(reasons)

    if dupe or stage in ("discovered", "enriched", "prep_in_progress"):
        return ActionPanel()

    panel = ActionPanel()
    if stage in _PRE_APPLICATION:
        panel.hide_like_this = True
        keep = [Button(KEEP_LABEL, "keep")] if stage == "scored" and weak_match else []
        if stage == "scored" and not has_briefing:
            if interrupted == "research":
                panel.line = LINE_RESEARCH_STOPPED
            # An outreach job can be sent from its speculative briefing alone (#1548).
            sent = [_applied_button(synthetic)] if synthetic else []
            panel.buttons = [Button("Research it", "research", "primary"), *sent, *keep, Button("Later", "later")]
        elif stage in ("scored", "briefing_ready"):
            if interrupted == "drafts":
                panel.line = LINE_DRAFTS_STOPPED
                first = Button("Finish my drafts", "write", "primary")
            else:
                first = Button("Write my application", "write", "primary")
            panel.buttons = [first, _applied_button(synthetic), *keep, Button("Later", "later")]
        elif stage == "materials_drafted":
            panel.buttons = [
                _applied_button(synthetic, "primary"),
                Button("Redo my drafts…", "redo-drafts", confirm=CONFIRM_REDO, sheet=SHEET_REDO),
                Button("Later", "later"),
            ]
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


# ── interrupted prep ───────────────────────────────────────────────────────────

# The task's finish time is read to the second, while the job's stage change is stamped to the
# microsecond just before it, so a real failure can look a moment older than its own reset.
_CLOCK_SLACK = timedelta(seconds=2)


def interrupted_prep(
    db: sqlite3.Connection, job_id: str, stage: str, has_briefing: bool
) -> Literal["research", "drafts"] | None:
    """Which prep run stopped early, from the newest prep task of the job, else ``None``.

    Only a ``scored`` or ``briefing_ready`` job can read as interrupted, and only when the
    newest ``prep`` or ``prep_phase_b`` task ``failed`` or was ``paused`` and is newer than
    the job's last stage change (a job passed on and brought back since has moved on).
    The last stage change is the later of ``jobs.stage_updated`` and the newest ``stage`` row of
    ``audit_log``: ``handle_rejection``, ``handle_waitlist``, ``un_reject_job`` and
    ``handle_reactivate`` change the stage without stamping ``stage_updated``.
    ``briefing_ready``, or ``scored`` with a kept briefing, gives ``"drafts"``; ``scored``
    with none gives ``"research"``.

    The times are compared as dates, never as text: the task table stores
    ``YYYY-MM-DD HH:MM:SS`` and the job stores ISO ``T`` with an offset.
    """
    if stage not in ("scored", "briefing_ready"):
        return None
    marks = ",".join("?" for _ in PREP_TASK_KINDS)
    task = db.execute(
        f"SELECT status, started_at, finished_at FROM background_tasks WHERE job_id=? AND kind IN ({marks}) "
        "ORDER BY id DESC LIMIT 1",
        (job_id, *PREP_TASK_KINDS),
    ).fetchone()
    if task is None or task[0] not in ("failed", "paused"):
        return None
    job = db.execute("SELECT stage_updated FROM jobs WHERE id=?", (job_id,)).fetchone()
    # Read every stage row and take the latest as a date: the column's text is not ordered across formats.
    audited = db.execute("SELECT changed_at FROM audit_log WHERE job_id=? AND field_changed='stage'", (job_id,))
    task_at = parse_utc(task[2]) or parse_utc(task[1])
    stamps = [parse_utc(job[0]) if job is not None else None, *(parse_utc(r[0]) for r in audited.fetchall())]
    changed_at = max((t for t in stamps if t is not None), default=None)
    if task_at is None:
        return None
    if changed_at is not None and task_at + _CLOCK_SLACK < changed_at:
        return None
    return "drafts" if stage == "briefing_ready" or has_briefing else "research"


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
