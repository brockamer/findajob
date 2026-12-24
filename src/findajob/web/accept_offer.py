"""Words and result parameters for "I accepted this offer" (#1468).

Every sentence the flow shows is here, except these: the badge label is
:data:`findajob.web.job_story.OFFER_ACCEPTED_LABEL` (``BADGE`` is the same string), the two
buttons are ``job_actions.ACCEPT_LABEL`` and ``UNACCEPT_LABEL`` (``BUTTON`` and
``UNACCEPT_BUTTON``), and the pause failure line is
:data:`findajob.web.pause_words.ACCEPT_PAUSE_FAILED`. Counted sentences
are ``(one, many)`` pairs for :func:`findajob.web.all_jobs_bulk.count_words`.

How the routes and templates use it:

1. **Sheet** (job at Offer, not yet accepted): :func:`sheet_view`. The form posts the
   ``FIELD_*`` names; ``FIELD_SEEN`` carries ``SheetView.seen``.
2. **After** :func:`findajob.actions.request_accept_offer`: if :func:`shows_card`, redirect with
   :func:`result_pairs`. If not, nothing was done: use the existing notices (``stale``,
   ``save_busy``, ``LIST_CHANGED``), ``?done=DONE_ALREADY`` for ``already`` (:func:`done_notice`), 404 for
   ``not_found``.
3. **Job page**: :func:`parse_result` reads the query, :func:`result_lines` builds the card or
   says there is none. The card decides for itself whether the job's state still fits, so the
   template needs no "is it accepted" test.

The redirect parameters are ``done=accepted``, ``acc_pause``, ``acc_n``, ``acc_skipped``,
``acc_skip``, ``acc_busy`` or ``acc_error`` (why applications were not tried), ``acc_sweep``,
``acc_left`` and ``acc_unmarked``. Request text is never echoed: codes are fixed, numbers are
strict, names and the sweep id are checked by shape, and titles and the archived count come from
the database. The counts themselves cannot be checked against the database.
"""

from __future__ import annotations

import re
import sqlite3
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from findajob import actions, prep_queue, search_pause
from findajob.web import job_actions, job_story, pause_words
from findajob.web.all_jobs_bulk import MAX_NAMED, count_words
from findajob.web.return_to import parse_fingerprint

# ── button and badge ─────────────────────────────────────────────────────────

BUTTON = job_actions.ACCEPT_LABEL
BADGE = job_story.OFFER_ACCEPTED_LABEL
UNACCEPT_BUTTON = job_actions.UNACCEPT_LABEL

# ── sheet ────────────────────────────────────────────────────────────────────

SHEET_TITLE = "I accepted this offer"
SHEET_INTRO = "Congratulations! findajob can wrap up your search. Untick anything you don't want."
PAUSE_LABEL = "Pause my search"
PAUSE_HELP = (
    "findajob stops looking for new jobs and sending reminders until you resume. "
    "A search that is already running finishes first."
)
ALREADY_PAUSED = "Your search is already paused."
WITHDRAW_LABEL = (
    "Mark my 1 other open application as Withdrew",
    "Mark my {n} other open applications as Withdrew",
)
WITHDRAW_HELP = (
    "This only updates findajob. It doesn't tell the employers, so let them know yourself. "
    "You can undo this one job at a time, on each job's page."
)
SHOW_THEM = "Show them"
NO_APPLICATIONS = "You have no other open applications."
ARCHIVE_LABEL = ("Archive the 1 job still waiting", "Archive the {n} jobs still waiting")
ARCHIVE_HELP = (
    "They leave your lists, and you can bring them back at any time. This includes jobs with research "
    "or drafts ready; their files stay saved. Jobs you saved for later stay where they are."
)
NOTHING_WAITING = "No jobs are waiting for you."
# Jobs in the prep queue, held ones included (#1523). Accepting empties it, whatever is ticked.
QUEUE_WONT_START = (
    "1 job in the queue won't start. Nothing you made is deleted.",
    "{n} jobs in the queue won't start. Nothing you made is deleted.",
)
YES_BUTTON = "Yes, I accepted"
CANCEL_BUTTON = "Cancel"

# ── result ───────────────────────────────────────────────────────────────────

RESULT_TITLE = "Congratulations on your new job!"
PAUSED_NOW = "Your search is paused."
PAUSED_BEFORE = "Your search was already paused."
WITHDREW = ("Marked 1 application as Withdrew.", "Marked {n} applications as Withdrew.")
# ``{titles}`` ends with its own punctuation: "." or "… and {n} more."
LEFT_ALONE = (
    "1 application was left alone, because it was just updated or findajob is still working on it: {titles}",
    "{n} applications were left alone, because they were just updated or findajob is still working on them: {titles}",
)
# When the job itself moved or was archived, LEFT_ALONE's reason would be false: UNMARKED_MOVED gives the true one.
LEFT_ALONE_MOVED = ("1 application was left alone: {titles}", "{n} applications were left alone: {titles}")
ARCHIVED = ("Archived 1 waiting job.", "Archived {n} waiting jobs.")
NOTHING_TO_ARCHIVE = "No waiting jobs to archive."
STILL_WORKING = (
    "findajob is still working on 1 job, so it stays in your lists.",
    "findajob is still working on {n} jobs, so they stay in your lists.",
)
RESUME_LINK = "Resume your search"
WITHDRAWN_LINK = "See withdrawn applications"
UNDO_SWEEP_BUTTON = "Undo this sweep"

# ── when something didn't work ───────────────────────────────────────────────

NOT_CHANGED_BUSY = (
    "1 application wasn't changed because findajob is busy. "
    "Open All jobs, choose Applied, Interviewing or Offer, tick it and choose I withdrew.",
    "{n} applications weren't changed because findajob is busy. "
    "Open All jobs, choose Applied, Interviewing or Offer, tick them and choose I withdrew.",
)
NOT_CHANGED_ERROR = (
    "1 application wasn't changed because something went wrong. "
    "Open All jobs, choose Applied, Interviewing or Offer, tick it and choose I withdrew.",
    "{n} applications weren't changed because something went wrong. "
    "Open All jobs, choose Applied, Interviewing or Offer, tick them and choose I withdrew.",
)
ARCHIVE_FAILED = "findajob couldn't archive your waiting jobs. Open All jobs, tick them and choose Archive."
ALREADY_ACCEPTED = "You already marked this offer as accepted, so nothing changed just now."
REMOVED = "Removed the accepted mark. Your search, your applications and your archived jobs stay as they are."
# The steps ran and the offer was not marked.
UNMARKED_BUSY = (
    "This offer isn't marked as accepted yet, because findajob is busy. What it did so far is below. "
    "Choose I accepted this offer again to finish."
)
UNMARKED_MOVED = (
    "This offer isn't marked as accepted, because the job was moved or archived while findajob was "
    "working. What it did is below."
)

# ── form fields and codes ────────────────────────────────────────────────────

# The sheet's checkboxes (ticked is present) and its hidden list digest.
FIELD_PAUSE = "pause_search"
FIELD_WITHDRAW = "withdraw"
FIELD_ARCHIVE = "archive_waiting"
FIELD_SEEN = "seen"

# ``?done=`` codes. DONE_ACCEPTED goes with the result card; the other two are one-line notices.
DONE_ACCEPTED = "accepted"
DONE_ALREADY = "offer_already_accepted"
DONE_REMOVED = "offer_unaccepted"
NOTICES: dict[str, str] = {DONE_ALREADY: ALREADY_ACCEPTED, DONE_REMOVED: REMOVED}


def done_notice(done: str, stage: str, accepted: bool) -> str:
    """The :data:`NOTICES` sentence for ``?done=``, or ``""`` when the job's state shows it is not true."""
    if stage != "offer" or accepted != (done == DONE_ALREADY):
        return ""
    return NOTICES.get(done, "")


_PAUSE_CODES = ("off", "done", "already", "failed")
_SWEEP_WORDS = ("nothing", "busy", "failed")
_UNMARKED_CODES = ("busy", "moved")
# Not BULK_CAP: one run can withdraw any number of applications, in chunks.
_NUMBER_RE = re.compile(r"[0-9]{1,6}\Z")


# ── the result ───────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class AcceptOutcome:
    """An :class:`~findajob.actions.AcceptResult` as the redirect parameters carry it.

    ``busy`` and ``broke`` count applications not tried: because findajob was busy, or because
    something else went wrong. ``sweep`` is a sweep id, ``nothing``, ``busy``, ``failed``, or
    ``None`` when Archive was not ticked. ``unmarked`` is ``None`` when the offer was marked.
    """

    pause: str
    withdrew: int = 0
    skipped: int = 0
    named: tuple[str, ...] = ()
    busy: int = 0
    broke: int = 0
    sweep: str | None = None
    still_working: int = 0
    unmarked: str | None = None


def steps_ran(result: actions.AcceptResult) -> bool:
    """Whether a step changed something, or did not work after starting.

    ``False`` for every answer of the gate's pre-check, which does nothing. Also ``False`` when the
    steps ran and found nothing to do (already paused, nothing to archive): nothing to report.
    The prep queue is emptied before the steps and does not count here (#1523).
    """
    withdrew = result.withdrew
    return bool(
        result.pause in ("done", "failed")
        or withdrew.changed
        or withdrew.skipped
        or withdrew.not_tried
        or (result.sweep is not None and result.sweep.outcome in ("done", "busy"))
        or result.sweep_failed
    )


def shows_card(result: actions.AcceptResult) -> bool:
    """Whether the route answers with the result card: the offer was marked, or the steps ran first."""
    return result.outcome == "done" or (result.outcome in ("busy", "wrong_stage") and steps_ran(result))


def result_pairs(result: actions.AcceptResult) -> list[tuple[str, str]]:
    """The redirect's query pairs, or ``[]`` when :func:`shows_card` is false."""
    if not shows_card(result):
        return []
    withdrew = result.withdrew
    pairs = [("done", DONE_ACCEPTED), ("acc_pause", result.pause), ("acc_n", str(len(withdrew.changed)))]
    if withdrew.skipped:
        pairs.append(("acc_skipped", str(len(withdrew.skipped))))
        names = [fp for fp in withdrew.skipped if parse_fingerprint(fp) == fp and "," not in fp][:MAX_NAMED]
        if names:
            pairs.append(("acc_skip", ",".join(names)))
    if withdrew.not_tried:
        pairs.append(("acc_error" if result.withdraw_error else "acc_busy", str(len(withdrew.not_tried))))
    sweep = None
    if result.sweep_failed:
        sweep = "failed"
    elif result.sweep is not None:
        sweep = result.sweep.batch if result.sweep.outcome == "done" else result.sweep.outcome
    if sweep:
        pairs.append(("acc_sweep", sweep))
        if result.still_working:
            pairs.append(("acc_left", str(result.still_working)))
    if result.outcome != "done":
        pairs.append(("acc_unmarked", "busy" if result.outcome == "busy" else "moved"))
    return pairs


def _number(raw: str | None) -> int | None:
    return int(raw) if raw is not None and _NUMBER_RE.match(raw) else None


def parse_result(params: Mapping[str, str]) -> AcceptOutcome | None:
    """Read :func:`result_pairs` back. Any missing or malformed value gives ``None``."""
    pause = params.get("acc_pause")
    withdrew = _number(params.get("acc_n"))
    if params.get("done") != DONE_ACCEPTED or pause not in _PAUSE_CODES or withdrew is None:
        return None
    counts: dict[str, int] = {}
    for key in ("acc_skipped", "acc_busy", "acc_error", "acc_left"):
        value = _number(params.get(key, "0"))
        if value is None:
            return None
        counts[key] = value
    skipped = counts["acc_skipped"]
    raw_names = params.get("acc_skip")
    named: tuple[str, ...] = ()
    if raw_names is not None:
        parts = raw_names.split(",", MAX_NAMED)
        if len(parts) > min(MAX_NAMED, skipped) or len(set(parts)) != len(parts):
            return None
        if any(parse_fingerprint(part) != part for part in parts):
            return None
        named = tuple(parts)
    sweep = params.get("acc_sweep")
    if sweep is not None and sweep not in _SWEEP_WORDS and not actions.SWEEP_BATCH_RE.match(sweep):
        return None
    unmarked = params.get("acc_unmarked")
    if unmarked is not None and unmarked not in _UNMARKED_CODES:
        return None
    if (counts["acc_busy"] and counts["acc_error"]) or (counts["acc_left"] and sweep is None):
        return None
    return AcceptOutcome(
        pause=pause,
        withdrew=withdrew,
        skipped=skipped,
        named=named,
        busy=counts["acc_busy"],
        broke=counts["acc_error"],
        sweep=sweep,
        still_working=counts["acc_left"],
        unmarked=unmarked,
    )


@dataclass(frozen=True)
class ResultCard:
    """What the card says, top to bottom: ``title``, ``lead``, ``lines``, then its links.

    ``title`` is :data:`RESULT_TITLE` only when the offer was marked, and the celebration belongs
    to it: no title, no celebration. ``lead`` is set only when it was not. ``resume``: show
    :data:`RESUME_LINK` (to ``/settings/pause/``). ``withdrawn_link``: show :data:`WITHDRAWN_LINK`
    (the Withdrew list). ``undo_batch``: show :data:`UNDO_SWEEP_BUTTON`, posting to
    ``/settings/archive-old/undo/{undo_batch}``.
    """

    title: str | None
    lead: str | None
    lines: tuple[str, ...]
    resume: bool = False
    withdrawn_link: bool = False
    undo_batch: str | None = None


def _card_fits(db: sqlite3.Connection, job_id: str, unmarked: str | None) -> bool:
    """A marked card needs an accepted job; an unmarked one a job that still is not.

    The busy sentence says to choose the accept button again, so it also needs the job to be an
    unarchived Offer.
    """
    row = db.execute("SELECT stage, archived_at FROM jobs WHERE id=?", (job_id,)).fetchone()
    if row is None:
        return False
    if unmarked is None:
        return actions.offer_accepted(db, job_id)
    if actions.offer_accepted(db, job_id):
        return False
    return unmarked == "moved" or (row[0] == "offer" and row[1] is None)


def _left_alone(db: sqlite3.Connection, outcome: AcceptOutcome) -> str | None:
    """The refused applications by title, or ``None`` when the database has none of the names."""
    if not outcome.named:
        return None
    marks = ",".join("?" * len(outcome.named))
    rows = db.execute(
        f"SELECT fingerprint, title, synthetic FROM jobs WHERE fingerprint IN ({marks})",  # noqa: S608
        outcome.named,
    ).fetchall()
    by_fp = {r[0]: job_story.display_title(r[1], bool(r[2])) for r in rows}
    titles = [by_fp[name] for name in outcome.named if by_fp.get(name)]
    if not titles:
        return None
    more = outcome.skipped - len(titles)
    tail = f"… and {more} more." if more > 0 else "."
    # Not count_words: these also take the titles.
    one, many = LEFT_ALONE_MOVED if outcome.unmarked == "moved" else LEFT_ALONE
    return (one if outcome.skipped == 1 else many).format(n=outcome.skipped, titles=", ".join(titles) + tail)


def _still_archived(db: sqlite3.Connection, batch: str) -> int:
    sql = "SELECT COUNT(*) FROM jobs WHERE archive_batch=? AND archived_at IS NOT NULL"
    return int(db.execute(sql, (batch,)).fetchone()[0])


def result_lines(
    db: sqlite3.Connection, job_id: str, outcome: AcceptOutcome, *, paused: bool = True
) -> ResultCard | None:
    """The card for this job's page, or ``None`` when the job's state no longer fits the result.

    A line appears only for something that happened: no withdrawals, no withdrew line. ``paused``:
    whether the search is paused now; when it is not, the card does not say that it is and offers
    no Resume link.
    """
    if not _card_fits(db, job_id, outcome.unmarked):
        return None
    lines: list[str] = []
    pause_line = {"done": PAUSED_NOW, "already": PAUSED_BEFORE, "failed": pause_words.ACCEPT_PAUSE_FAILED}
    says_paused = outcome.pause in ("done", "already")
    if outcome.pause in pause_line and (paused or not says_paused):
        lines.append(pause_line[outcome.pause])
    if outcome.withdrew:
        lines.append(count_words(outcome.withdrew, *WITHDREW))
    if left_alone := _left_alone(db, outcome):
        lines.append(left_alone)
    if outcome.busy:
        lines.append(count_words(outcome.busy, *NOT_CHANGED_BUSY))
    if outcome.broke:
        lines.append(count_words(outcome.broke, *NOT_CHANGED_ERROR))
    undo_batch = None
    if outcome.sweep == "nothing":
        lines.append(NOTHING_TO_ARCHIVE)
    elif outcome.sweep in ("busy", "failed"):
        lines.append(ARCHIVE_FAILED)
    elif outcome.sweep:
        # Zero means the sweep has been undone since: say nothing and offer no Undo.
        if count := _still_archived(db, outcome.sweep):
            lines.append(count_words(count, *ARCHIVED))
            undo_batch = outcome.sweep
    if outcome.still_working:
        lines.append(count_words(outcome.still_working, *STILL_WORKING))
    return ResultCard(
        title=None if outcome.unmarked else RESULT_TITLE,
        lead={"busy": UNMARKED_BUSY, "moved": UNMARKED_MOVED, None: None}[outcome.unmarked],
        lines=tuple(lines),
        resume=says_paused and paused,
        withdrawn_link=outcome.withdrew > 0,
        undo_batch=undo_batch,
    )


# ── the sheet ────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class SheetApplication:
    """One open application, as the "Show them" list names it. ``status`` is its pill label."""

    title: str
    company: str
    status: str


@dataclass(frozen=True)
class SheetView:
    """What the sheet shows.

    ``paused``: show :data:`ALREADY_PAUSED` in place of the Pause box. ``withdraw_label`` is
    ``None`` with no open application (show :data:`NO_APPLICATIONS`, no box). ``archive_label``
    is ``None`` with no waiting job (show :data:`NOTHING_WAITING`, no box). ``seen`` is the
    hidden :data:`FIELD_SEEN` value for the list shown. ``queue_label`` is ``None`` with an empty
    prep queue (show nothing).
    """

    paused: bool
    applications: tuple[SheetApplication, ...]
    withdraw_label: str | None
    seen: str
    waiting: int
    archive_label: str | None
    queue_label: str | None


def sheet_view(db: sqlite3.Connection, job_id: str, base: Path | str | None) -> SheetView:
    """The sheet's data for the job at Offer ``job_id``. Read-only. ``base`` holds the pause file."""
    rows = actions.open_applications(db, job_id)
    marks = ",".join("?" * len(rows))
    outreach = (
        {
            r[0]
            for r in db.execute(
                f"SELECT id FROM jobs WHERE synthetic=1 AND id IN ({marks})",  # noqa: S608
                [row["id"] for row in rows],
            )
        }
        if rows
        else set()
    )
    applications = tuple(
        SheetApplication(
            title=job_story.display_title(row["title"], row["id"] in outreach),
            company=row["company"] or "",
            status=job_story.status_pill(
                row["stage"],
                synthetic=row["id"] in outreach,
                accepted=row["stage"] == "offer" and actions.offer_accepted(db, row["id"]),
            )[0],
        )
        for row in rows
    )
    counts = actions.archive_sweep_counts(db, actions.SWEEP_DEFAULT_DAYS, any_age=True)
    waiting = sum(counts[name] for name in actions.SWEEP_DEFAULT_LISTS)
    queued = len(prep_queue.rows(db))  # every row: that is what accepting deletes
    return SheetView(
        paused=search_pause.state(base).paused,
        applications=applications,
        withdraw_label=count_words(len(applications), *WITHDRAW_LABEL) if applications else None,
        seen=actions.applications_digest(rows),
        waiting=waiting,
        archive_label=count_words(waiting, *ARCHIVE_LABEL) if waiting else None,
        queue_label=count_words(queued, *QUEUE_WONT_START) if queued else None,
    )
