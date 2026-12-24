"""The job page: one page per job that tells the job's story as steps (#1400).

``GET /jobs/{fingerprint}/`` shows the header, the steps (Found, Researched,
Drafts written, Applied or Outreach, Interviewing, Offer or a closing step),
the posting, the details and the notes. Everything comes from the ``jobs`` row,
its stage history and, when the job has one, its prep folder. A job with no
folder still renders: the posting is read from ``jobs.raw_jd_text`` and nothing
on disk is touched. It shows no cost figure.

The existing ``GET /jobs/{fingerprint}/jd`` stays in ``routes.materials``; the two
cannot collide because ``{fingerprint}`` never matches a ``/``.
"""

from __future__ import annotations

import logging
import re
import sqlite3
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, Form, HTTPException, Query, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import HTMLResponse, RedirectResponse, Response

from findajob import (
    actions,
    config_loader,
    posting_checks,
    posting_tidy,
    prep_queue,
    prep_queue_worker,
    rule_files,
    search_pause,
    urlcheck,
    user_rules,
)
from findajob.background_tasks import find_active_for_subject
from findajob.classification import posting_missing
from findajob.config_loader import ConfigError, PatternError, ProfileSectionMissing, load_reject_reasons
from findajob.llm import free_mode
from findajob.llm.tts import gemini_key_usable
from findajob.prep.briefing import has_kept_briefing, research_state
from findajob.score_basis import is_lowered
from findajob.scoring_loop import learned_adjustment_mode, read_evidence, turned_down_summary
from findajob.timeutil import parse_utc
from findajob.web import (
    accept_offer,
    decide,
    hide_check,
    job_actions,
    job_documents,
    job_story,
    posting_state,
    posting_view,
    queue_words,
    return_to,
)
from findajob.web.all_jobs import ListState, origin_from
from findajob.web.all_jobs_bulk import LIST_CHANGED
from findajob.web.company_history import fetch_company_history, history_for_row
from findajob.web.folder_resolver import resolve_folder
from findajob.web.htmx_guard import require_htmx
from findajob.web.return_to import (
    ALL_JOBS_ORIGIN,
    Origin,
    decide_url,
    job_page_url,
    next_url,
    parse_n,
    wants_decide,
    wants_next,
)
from findajob.web.routes.all_jobs import collapse_params
from findajob.web.routes.materials import (
    POST_APPLIED_STAGES,
    _build_podcast_context,
    _build_study_materials_context,
    _free_mode_notice,
    _latest_applied_date,
    _marked_content_warnings,
    _resolve_folder_with_speculative_fallback,
    agreed_redo,
    get_db,
    podcast_note,
)
from findajob.web.title_drafting import draft_title_pattern

router = APIRouter()
logger = logging.getLogger(__name__)

_COLUMNS = (
    "id, fingerprint, title, company, location, remote_status, url, source, raw_jd_text, "
    "relevance_score, llm_relevance_score, scored_by, strengths_alignment, ai_notes, comp_estimate, "
    "known_contacts, stage, "
    "stage_updated, created_at, synthetic, dupe_of, reject_reason, user_notes, "
    "prep_folder_path, speculative_briefing_folder, shadow_evidence, archived_at, jd_clean_md, jd_clean_key"
)

_NO_DOCS: dict[str, list[job_documents.Document]] = {}

# The words for each fixed error code a generate route sends back. Only these codes map to
# text; any other value shows nothing and is never echoed. The free-mode codes
# (``free_mode_refused``, ``free_paused_<reason>``) come from ``materials._free_mode_notice``.
_COMMON_ERRORS = {
    "already_generating": "This is already being made. Give it a minute.",
    "spend_ceiling": job_actions.BUDGET_USED_UP,
    "generation_failed": "That didn't work. Try again later.",
    "posting_missing": job_actions.POSTING_NEEDED,
    "missing_artifacts": (
        "Your briefing and interview notes need to be ready first. "
        "If the notes are still being written, try again in a minute."
    ),
}
_STUDY_ERRORS = _COMMON_ERRORS
_PODCAST_ERRORS = {**_COMMON_ERRORS, "podcasts_unavailable": "Listening isn't available right now."}
_STUDY_KINDS = ("study_guide", "flashcards")
_PODCAST_KINDS = ("podcast",)
# Steps from Researched on: a job that reached one of these can have an episode.
_LISTEN_STEPS = frozenset({"researched", "drafts", "applied", "interviewing", "offer"})


def _error_notice(code: str, table: dict[str, str], kinds: tuple[str, ...]) -> str:
    """The sentence for a fixed error code, or "" for anything else."""
    return table.get(code) or _free_mode_notice(code, kinds)


def _documents(
    row: sqlite3.Row, db: sqlite3.Connection, root: Path
) -> tuple[Path | None, list[tuple[str, float]], dict[str, list[Any]]]:
    """The job's folder (or None), its files and its documents per step.

    Only a row that names a folder is looked up; with neither column set no
    filesystem call is made.
    """
    if not (row["prep_folder_path"] or (row["synthetic"] and row["speculative_briefing_folder"])):
        return None, [], _NO_DOCS
    folder = _resolve_folder_with_speculative_fallback(row["fingerprint"], db, root)
    if folder is None:
        return None, [], _NO_DOCS
    try:
        files = job_documents.list_folder(folder)
    except OSError:
        return folder, [], _NO_DOCS
    return folder, files, job_documents.documents_by_step(files)


def _prep_pack(
    folder: Path | None,
    files: list[tuple[str, float]],
    db: sqlite3.Connection,
    row: sqlite3.Row,
    notice: str,
    *,
    research: actions.InterviewResearch | None,
    has_notes: bool,
) -> dict[str, Any]:
    """What the Interviewing step shows instead of its plain document list.

    ``research`` is ``actions.interview_research_state``, or None for a job that is not at the Interviewing
    stage or is archived: it shows its documents but no control that makes or redoes one (#1465).
    ``job_actions.interview_step`` says what the others offer (#1585).
    """
    running = find_active_for_subject(db, row["id"], "interview_prep") is not None
    step = job_actions.InterviewStep()
    if research is not None:
        podcast = gemini_key_usable()
        step = job_actions.interview_step(
            research=research,
            running=running,
            has_notes=has_notes,
            needs_posting=not row["synthetic"] and posting_missing(row["raw_jd_text"]),
            last_try_stopped=job_actions.last_interview_prep_stopped(db, row["id"]),
            podcast=podcast,
            costs_money=lambda kind: free_mode.click_costs_money(kind, podcast=podcast),
        )
    study = None
    cards: list[Any] = []
    if folder is not None:
        if step.complete:
            try:
                study = _build_study_materials_context(folder, db=db, job_id=row["id"])
            except OSError:
                study = None
        cards = job_documents.latest_flashcards(files, folder) or []
    return {
        "researching": step.researching,
        "writing_notes": running and not step.researching,
        "lines": step.lines,
        "button": step.button,
        # Redo only when there is a pack to redo, and never while a run is writing the notes.
        "can_redo": step.complete and not running,
        "study": study,
        "cards": [c for c in cards if isinstance(c, dict)],
        "error": notice,
    }


def _listen(
    folder: Path,
    db: sqlite3.Connection,
    job_id: str,
    notice: str,
    *,
    notes_ready: bool,
    archived: bool = False,
    note: str = "",
) -> dict[str, Any] | None:
    """The Listen block, or None when there is nothing to show.

    One row per podcast format. Only the label, file name, whether the episode exists
    and whether one is being made are read: no length, size or time. An episode can be
    made only when a key is set and the Interview notes exist in a real prep folder, with the
    research at the Interviewing stage (``notes_ready``); an episode that already exists always
    shows. An archived job makes none (#1465).
    """
    can_make = notes_ready and not archived and gemini_key_usable()
    try:
        entries = _build_podcast_context(folder, db=db, job_id=job_id)
    except OSError:
        entries = []
    rows = [
        {k: e[k] for k in ("format_key", "format_label", "filename", "exists", "generating")}
        for e in entries
        if e["exists"] or can_make
    ]
    if not rows and not notice and not note:
        return None
    return {"rows": rows, "can_make": can_make, "error": notice, "note": note}


def _saved_day(mtime: float) -> str:
    return job_story.format_day(datetime.fromtimestamp(mtime, UTC))


def _sent_on(folder: Path | None, stage: str) -> date | None:
    """The day of the newest applied snapshot, for a job past the applied step."""
    if folder is None or stage not in POST_APPLIED_STAGES:
        return None
    try:
        day = _latest_applied_date(folder)
        return date.fromisoformat(day) if day else None
    except (OSError, ValueError):
        return None


def _marked_text(folder: Path | None, base_root: Path) -> list[dict[str, Any]]:
    """Resumes that hold text from a master-resume section marked "not for submitted
    resumes", each with the document's plain label instead of its file name."""
    if folder is None:
        return []
    try:
        found = _marked_content_warnings(folder, base_root)
    except OSError:
        return []
    return [{"label": job_documents.document_label(w["file"]), "lines": w["lines"]} for w in found]


def _earlier_notes(db: sqlite3.Connection, job_id: str, current: str) -> list[tuple[str, str]]:
    """(day, text) of the saved versions of the notes, newest first.

    The newest saved versions are the current text (one per save with no
    change), so none of them is listed again.
    """
    rows = db.execute(
        "SELECT notes, updated_at FROM notes_history WHERE job_id=? ORDER BY updated_at DESC, id DESC",
        (job_id,),
    ).fetchall()
    versions = [(r["notes"] or "", r["updated_at"]) for r in rows]
    while versions and versions[0][0].strip() == current.strip():
        versions = versions[1:]
    kept: list[tuple[str, str]] = []
    for text, at in versions:
        if not text.strip():
            continue
        if kept and kept[-1][1].strip() == text.strip():
            continue  # a save with no change (a blur) is the same version
        kept.append((job_story.format_day(parse_utc(at)), text))
    return kept


def _applied_before(db: sqlite3.Connection, row: sqlite3.Row) -> list[dict[str, str]]:
    history = history_for_row(row, fetch_company_history(db))
    return [
        {
            "title": e["title"] or "",
            "status": job_story.status_pill(e["stage"])[0],
            "url": job_page_url(e["fingerprint"]),
        }
        for e in history["entries"]
    ]


def _research_in_flight(db: sqlite3.Connection, job_id: str, stage: str) -> bool:
    """True while research or the interview notes are being written for the job.

    The page adds its poller on this, and ``GET /jobs/{fp}/progress`` answers from it, so the two
    cannot disagree. Same readers as the rest of the page: ``actions.prep_is_running`` for a prep
    run, the running ``interview_prep`` task for the notes.
    """
    return (
        actions.prep_is_running(db, job_id, stage) or find_active_for_subject(db, job_id, "interview_prep") is not None
    )


def _daily_limit_line(action: str) -> str:
    """The daily free limit's sentence while it stops a queued ``action`` from starting, else "" (#1523).

    The pause is read first, so a page view with no pause asks nothing else. The "needs paid models"
    refusal is not a daily limit, and is left out.
    """
    if free_mode.active_pause() is None:
        return ""
    sentence = _free_mode_notice("free_mode_refused", (actions.QUEUE_KINDS[action],))
    return "" if sentence == free_mode.D6_SENTENCE else sentence


@router.get("/jobs/{fingerprint}/progress")
def job_progress(
    fingerprint: str,
    request: Request,
    queued: str = "",
    db: sqlite3.Connection = Depends(get_db),  # noqa: B008
) -> Response:
    """The job page's poll (#1138): 204 while work is in flight, else an empty 200 that reloads the page.

    htmx does not swap a 204, so the page stays as it is; ``HX-Refresh: true`` on the 200 makes
    htmx reload it. A request without ``HX-Request`` (a pasted address) goes to the job page.

    The page of a job in line for prep (#1523) asks with ``queued=1``: 204 while the job is in line, so
    the page reloads once it starts, is held or leaves the queue, and not when only its place changes.
    """
    row = db.execute("SELECT id, stage FROM jobs WHERE fingerprint = ?", (fingerprint,)).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="job not found")
    if not request.headers.get("HX-Request"):
        return RedirectResponse(job_page_url(fingerprint), status_code=303)
    if queued == "1":
        entry = prep_queue.entry(db, row["id"])
        waits = entry is not None and entry.hold_reason is None
    else:
        waits = _research_in_flight(db, row["id"], row["stage"] or "")
    if waits:
        return Response(status_code=204)
    return Response(status_code=200, headers={"HX-Refresh": "true"})


@router.get("/jobs/{fingerprint}/", response_class=HTMLResponse)
def job_page(
    fingerprint: str,
    request: Request,
    db: sqlite3.Connection = Depends(get_db),  # noqa: B008
) -> HTMLResponse:
    # Read before the job: a job that starts in between then shows as running, not as New with no poll (#1523).
    queue = prep_queue.rows(db)
    row = db.execute(f"SELECT {_COLUMNS} FROM jobs WHERE fingerprint = ?", (fingerprint,)).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="job not found")

    root: Path = request.app.state.companies_root
    folder, files, docs = _documents(row, db, root)
    prep_folder = resolve_folder(fingerprint, db, root) if folder is not None else None
    has_briefing = any(d.key == "briefing" for d in docs.get("researched", []))
    # The story and documents count any briefing there is to read; the pill and the buttons only
    # one the drafts can be written from (#1548).
    try:
        kept_briefing = has_kept_briefing(row["prep_folder_path"])
    except OSError:
        # An unreadable folder must not take the page down. Caught here only: the drafts gate keeps
        # raising, since reading "no briefing" there would start a second paid research run.
        kept_briefing = False

    stage = row["stage"] or ""
    synthetic = bool(row["synthetic"])
    dupe = bool(row["dupe_of"])
    drafting = stage == "prep_in_progress" and find_active_for_subject(db, row["id"], "prep_phase_b") is not None
    set_aside = job_actions.set_aside_by_findajob(db, row["id"], stage, dupe)
    queue_entry = next((e for e in queue if e.job_id == row["id"]), None)
    if stage == "prep_in_progress" or row["archived_at"] is not None:
        queue_entry = None
    # A stored reason that has since been renamed shows in its current words; the row is not rewritten.
    try:
        reasons = load_reject_reasons()[0]
    except ConfigError:
        # A broken reasons file must not take the page down. The built-in reasons keep Pass and
        # Change reason working; the log line names no file content.
        logger.warning("job_page_reject_reasons_unreadable: using the built-in reasons")
        reasons = config_loader.DEFAULT_REJECT_REASONS
    reject_reason = job_actions.display_reason(row["reject_reason"], reasons)

    history = job_story.load_stage_history(db, row["id"])
    milestones = job_story.reached_milestones(
        history,
        current_stage=stage,
        stage_updated=row["stage_updated"],
        has_briefing=has_briefing,
        has_drafts=job_documents.has_kind(docs, "drafts"),
        has_interview_pack=job_documents.has_kind(docs, "interviewing"),
    )
    end = job_story.end_step(
        history,
        stage,
        row["stage_updated"],
        synthetic=synthetic,
        dupe=dupe,
        reject_reason=reject_reason,
        set_aside=set_aside,
    )
    why = job_story.why_it_matched(row["strengths_alignment"], row["ai_notes"], synthetic=synthetic)
    # The posting from the database wins over the folder's JD file: the JD file
    # only gives the posting its Download (or its Read, when the database has no text).
    researched_docs = docs.get("researched", [])
    posting_doc = next((d for d in researched_docs if d.key == "posting"), None)
    step_docs = {**docs, "researched": [d for d in researched_docs if d.key != "posting"]}
    steps = job_story.build_steps(
        created_at=row["created_at"],
        why=why,
        milestones=milestones,
        end=end,
        synthetic=synthetic,
        sent_on=_sent_on(folder, stage),
        docs_by_step=step_docs,
        current_key=job_story.current_step_key(stage),
    )

    # The posting sits on the Researched step when there is one, else on Found.
    posting = job_story.posting_text(row["raw_jd_text"])
    target = next((s for s in steps if s.key == "researched"), steps[0])
    target.extra["posting"] = posting
    target.extra["posting_view"] = posting_view.from_row(row)
    target.extra["posting_doc"] = posting_doc
    # Whether the company was researched (#1585). It reads the folder, so it is asked only where the page needs it.
    research = None
    if stage == "interview" and row["archived_at"] is None:
        research = actions.interview_research_state(db, row)
    paste_box = None
    if actions.can_paste_posting(row):
        has_saved = bool(posting) or posting_doc is not None
        if (research or actions.interview_research_state(db, row)) == "missing":
            paste_box = (
                job_actions.PASTE_BOX_SHORT_TEXT_UNRESEARCHED
                if has_saved
                else job_actions.PASTE_BOX_NO_TEXT_UNRESEARCHED
            )
        else:
            paste_box = job_actions.PASTE_BOX_SHORT_TEXT if has_saved else job_actions.PASTE_BOX_NO_TEXT
    target.extra["paste_box"] = paste_box

    notes_ready = prep_folder is not None and any(d.key == "interview_notes" for d in docs.get("interviewing", []))
    # The interview prep pack sits on the Interviewing step, in place of its document list.
    interviewing = next((s for s in steps if s.key == "interviewing"), None)
    if interviewing is not None:
        study_notice = _error_notice(request.query_params.get("study_materials_error", ""), _STUDY_ERRORS, _STUDY_KINDS)
        interviewing.extra["pack"] = _prep_pack(
            folder, files, db, row, study_notice, research=research, has_notes=notes_ready
        )
    # Listen is one block on the current step, from Researched on.
    if folder is not None and any(s.key in _LISTEN_STEPS for s in steps):
        podcast_notice = _error_notice(request.query_params.get("podcast_error", ""), _PODCAST_ERRORS, _PODCAST_KINDS)
        listen = _listen(
            folder,
            db,
            row["id"],
            podcast_notice,
            notes_ready=notes_ready and (research is None or research in job_actions.RESEARCHED),
            archived=row["archived_at"] is not None,
            note=podcast_note(request, db, row["id"]),
        )
        if listen is not None:
            next(s for s in steps if s.current).extra["listen"] = listen

    accepted = actions.offer_accepted(db, row["id"])
    pill_label, pill_tone = job_story.status_pill(
        stage,
        synthetic=synthetic,
        dupe=dupe,
        has_briefing=kept_briefing,
        drafting=drafting,
        set_aside=set_aside,
        accepted=accepted,
        queue=None if queue_entry is None else "held" if queue_entry.hold_reason else "in_line",
    )

    learned = None
    if learned_adjustment_mode() in ("shadow", "on"):
        learned = turned_down_summary(read_evidence(row["shadow_evidence"]))
        if learned is not None and learned.count <= 0:
            learned = None

    prep_running = actions.prep_is_running(db, row["id"], stage)
    # What a Redo of the job would do now (#1584). It reads the folder, so it is asked only where the page uses it.
    redo_scope = None
    if stage == "materials_drafted" or (queue_entry is not None and queue_entry.action == "redo"):
        redo_scope = actions.redo_scope(row)
    panel = job_actions.build_panel(
        stage=stage,
        synthetic=synthetic,
        dupe=dupe,
        has_briefing=kept_briefing,
        interrupted=job_actions.interrupted_prep(db, row["id"], stage, kept_briefing),
        set_aside=set_aside,
        prep_running=prep_running,
        reasons=reasons,
        current_reason=row["reject_reason"] or "",
        short_posting=job_actions.is_short_posting(row["raw_jd_text"]),
        weak_match=actions.is_weak_match(row["relevance_score"]),
        accepted=accepted,
        redo_research=actions.research_redo_offered(row),
        redo_drafts=redo_scope != "interview_files",
        redo_scope_research=redo_scope == "research",
    )
    posting_note = job_actions.posting_note(
        stage=stage,
        synthetic=synthetic,
        dupe=dupe,
        prep_running=prep_running,
        posting=row["raw_jd_text"],
        line=panel.line,
        redo_matters=(queue_entry is not None and queue_entry.action == "redo")
        or job_actions.last_prep_stopped(db, row["id"]),
    )
    if row["archived_at"] is not None:
        # An archived job offers only Bring back: no Research or Applied on a job the user's lists leave out (#1465).
        panel = job_actions.archived_panel()
        posting_note = ""
    if queue_entry is not None:
        held = queue_entry.hold_reason is not None
        # A Redo queued as research only is refused when there are drafts by now, so it deletes nothing (#1584).
        deletes = redo_scope == "all" and queue_entry.agreed in (None, "all")
        panel = job_actions.queued_panel(
            panel,
            queue_words.waiting_rows(queue)[row["id"]],
            queue_entry.action,
            # A full Redo deletes the prep folder only, never an outreach job's own briefing folder. The
            # documents alone do not say which Redo it is: a folder that cannot be read shows none.
            has_drafts=deletes and prep_folder is not None and job_documents.has_kind(docs, "drafts"),
            has_research=deletes and prep_folder is not None and has_briefing,
            # Only for a row that can never delete: any other still does a full Redo if draft files appear.
            research_only=queue_entry.agreed == "research"
            and redo_scope == "research"
            and research_state(row["prep_folder_path"], root) == "ready",
            limit_line="" if held else _daily_limit_line(queue_entry.action),
            # It can make a web request, so only for a held job. This connection has no open transaction.
            block=actions.waiting_block(db) if held else None,
            held_count=sum(e.hold_reason is not None for e in queue),
        )
    # The sheet is read only when the panel offers the button: at Offer, not accepted, not archived.
    accept_sheet = None
    if any(b.sheet == job_actions.SHEET_ACCEPT for b in panel.buttons):
        accept_sheet = accept_offer.sheet_view(db, row["id"], request.app.state.base_root)
    query = request.query_params
    # What "I accepted this offer" just did; the card is absent when the job no longer fits it (#1468).
    outcome = accept_offer.parse_result(query)
    accept_card = None
    if outcome:
        paused = search_pause.state(request.app.state.base_root).paused
        accept_card = accept_offer.result_lines(db, row["id"], outcome, paused=paused)
    action_notice = _action_notice(query.get("action_error", ""))
    if action_notice in (job_actions.REDO_NO_POSTING, job_actions.REDO_RESEARCH_NO_POSTING):
        posting_note = ""  # the notice already says it
    notes_notice = ""
    if query.get("done") == "notes_saved":
        # "Notes saved." shows by the notes (the redirect lands there); an error notice stays in the actions block.
        notes_notice = job_actions.done_notice("notes_saved")
    else:
        done = query.get("done", "")
        if done == return_to.LEFT_QUEUE and queue_entry is not None:
            done = ""  # back in the queue since
        action_notice = (
            action_notice or job_actions.done_notice(done) or accept_offer.done_notice(done, stage, accepted)
        )
    # "Marked as applied" shows only while the undo window is open, so a reload after it shows nothing.
    toast_message = (
        job_actions.applied_toast(synthetic)
        if query.get("done") == "applied" and stage == "applied" and actions.undo_apply_open(db, row["id"])
        else None
    )
    shown_title = job_story.display_title(row["title"], synthetic)
    origin = origin_from(collapse_params(request)) or ALL_JOBS_ORIGIN

    notes = (row["user_notes"] or "").strip()
    check = posting_checks.load(db, row["id"])
    applied_at = None
    if check is not None and check.closed_at and stage in actions.APPLIED_ONWARD_STAGES:
        applied_at = actions.applied_entry_times(db, [row["id"]]).get(row["id"])
    posting_line = posting_state.job_line(
        stage,
        synthetic=synthetic,
        dupe=dupe,
        archived=row["archived_at"] is not None,
        check=check,
        applied_at=applied_at,
        has_drafts=job_documents.has_kind(docs, "drafts"),
        has_text=bool(job_story.posting_text(row["raw_jd_text"])),
    )
    lowered = is_lowered(row["relevance_score"], row["llm_relevance_score"], row["scored_by"])
    context: dict[str, Any] = {
        "fp": fingerprint,
        "title": shown_title,
        "where": job_story.where_line(row["company"], row["location"], row["remote_status"]),
        "status": (pill_label, pill_tone),
        "score": row["relevance_score"],
        "lowered": lowered,
        "lowered_undo": lowered and stage == "scored",
        "posting_url": row["url"] if urlcheck.is_http_url(row["url"]) else None,
        "posting_line": posting_line,
        "steps": steps,
        "learned": learned,
        "pay": (row["comp_estimate"] or "").strip(),
        "people": (row["known_contacts"] or "").strip(),
        "applied_before": _applied_before(db, row),
        "found_on": job_story.found_on(row["source"]),
        "notes": notes,
        "notes_raw": row["user_notes"] or "",
        "earlier_notes": _earlier_notes(db, row["id"], notes),
        "folder": folder,
        "prep_folder": prep_folder,
        "can_edit": prep_folder is not None and stage != "prep_in_progress",
        "marked": _marked_text(folder, request.app.state.base_root),
        "no_documents": folder is not None and not any(docs.values()),
        "other_files": docs.get("other", []),
        "voice_lines": job_documents.cover_voice_lines(folder, docs),
        "day_of": _saved_day,
        "panel": panel,
        "posting_note": posting_note,
        "accept_sheet": accept_sheet,
        "accept_words": accept_offer,
        "accept_card": accept_card,
        "withdrawn_url": ListState(view="withdrew").url(),
        "action_notice": action_notice,
        "notes_notice": notes_notice,
        "toast_message": toast_message,
        "hide_phrase": job_actions.hide_phrase(shown_title),
        "hide_pattern": draft_title_pattern(shown_title),
        "labels": job_actions,
        "back": {"href": origin.list_url(), "label": origin.back_label},
        "origin_query": origin.query(),
        "in_flight": _research_in_flight(db, row["id"], stage),
        "in_line": queue_entry is not None and queue_entry.hold_reason is None,
    }
    return request.app.state.templates.TemplateResponse(request=request, name="jobs/job.html", context=context)


# ── actions (#1401) ────────────────────────────────────────────────────────────
#
# One plain form post per action. Each route calls exactly one ``actions.request_*``
# function, adds no gate of its own, and answers 303 to the job page. The gates, and
# the order they run in, live in ``findajob.actions``; a refusal comes back as
# ``?action_error=<code>`` and only the fixed codes in ``job_actions.NOTICES`` (plus
# the free-mode codes) turn into text on the page. ``undo-applied`` is the one
# HTMX route: the toast's Undo swaps into the toast, so it answers 200 with an
# ``HX-Redirect`` instead of a redirect the toast would swallow.
#
# ``research``, ``later``, ``pass`` and ``hide-like-this`` also take ``next``, ``n`` and ``skip``
# (#1402). Only ``next=decide`` changes the answer: the same action runs, then the route answers
# 303 to the decide deck (``/decide/?n=…&skip=…``) instead of the job page. ``n`` is the count of
# cards already passed; ``_answer`` adds one only when the deck moves on to the next card.
#
# ``pass`` and ``they-passed`` also take ``next=next`` (the Pass and They passed buttons of a Next steps
# card, #1406). It changes the answer of a non-HTMX request only: the same action runs, then the route
# answers 303 to ``/next/`` (with the fixed error code when refused). Any other ``next`` and every HTMX
# request are answered as before.
#
# A job page opened from a list carries its origin (``?from=jobs&<list state>``, ``?from=next`` or the deck's
# ``?from=decide&n=…&skip=…``, #1461).
# ``later``, ``pass``, ``they-passed`` and ``withdrew`` that finish (``outcome`` ``done``, or ``already`` for a
# second click), and ``leave-queue`` that took the job out (``done`` only, #1523), with a valid origin answer 303
# to that list instead, with ``?done=<code>&job=<fingerprint>`` for its one-line result and Undo (``_to_list``).
# The order is ``next=decide``, then ``next=next``, then ``_to_list``, then the job page; a refusal, ``lost_race``,
# an HTMX request and a post with no valid origin stay on the job page.

_ACTIONS_ANCHOR = "#actions"
_NOTES_ANCHOR = "#notes"

# Outcomes that map to a fixed error code whatever the action.
_OUTCOME_CODES = {
    "wrong_stage": "stale",
    "sent_kept": "sent_kept",
    "prep_running": "prep_running",
    "redo_no_posting": "redo_no_posting",
    "redo_research_no_posting": "redo_research_no_posting",
    "redo_unreadable": "redo_unreadable",
    "redo_interview_files": "redo_interview_files",
    "redo_changed": "stale",
    "spend_ceiling": "spend_ceiling",
    "undo_expired": "undo_expired",
    "bad_target": "pick_job",
    "busy": "save_busy",
    "posting_exists": "posting_exists",
    "posting_too_short": "posting_too_short",
    "folder_unreadable": "folder_unreadable",
}


# The interview notices that have a second code, ``<code>_moved``, which says first that the job was marked.
_MOVED_NOTICES = ("interview_paste_posting", "interview_no_posting", "interview_no_research", "folder_unreadable")

# The accept sheet's list of open applications went stale. Its words are the All jobs list's own,
# which ``job_actions`` cannot import.
_LIST_CHANGED_CODE = "list_changed"


def _action_notice(code: str) -> str:
    """The sentence for a fixed ``?action_error=`` code, or "" for anything else (never echoed).

    A free-mode code carries the live sentence, and reads as nothing once the refusal has lifted.
    """
    if code == _LIST_CHANGED_CODE:
        return LIST_CHANGED
    if code in job_actions.FREE_KINDS:
        return _free_mode_notice("free_mode_refused", job_actions.FREE_KINDS[code])
    return job_actions.notice(code)


def _origin(request: Request) -> Origin | None:
    """The list the page was opened from, read from the request's query string (#1461), or ``None``.

    ``origin_from`` accepts only the names ``jobs``, ``next`` and ``decide``, rebuilds the All jobs state
    through ``ListState.parse`` and the deck's place through ``parse_n`` and ``parse_skips``. A post with no
    valid ``from`` has no origin and is answered as it always was.
    """
    return origin_from(collapse_params(request))


def _back_url(
    fingerprint: str,
    *,
    done: str | None = None,
    error: str | None = None,
    origin: Origin | None = None,
) -> str:
    pairs = [*(origin.pairs() if origin else []), *((k, v) for k, v in (("done", done), ("action_error", error)) if v)]
    return f"{job_page_url(fingerprint)}{'?' + urlencode(pairs) if pairs else ''}{_ACTIONS_ANCHOR}"


def _back(
    fingerprint: str,
    *,
    done: str | None = None,
    error: str | None = None,
    origin: Origin | None = None,
) -> RedirectResponse:
    """303 to the job page's actions block, with the origin and ``?done=`` or ``?action_error=`` when set."""
    return RedirectResponse(_back_url(fingerprint, done=done, error=error, origin=origin), status_code=303)


# ``already`` means the job is already in the stage the action leaves it in (or, for Bring back, is not
# archived), which is the stage ``job_actions.list_result`` checks before it shows the line. A second click
# therefore lands where the first did, with the same line.
_FINISHED = ("done", "already")


def _to_list(
    request: Request,
    fingerprint: str,
    next_name: str,
    origin: Origin | None,
    result: actions.ActionResult,
    code: str,
) -> RedirectResponse | None:
    """303 to the list the page was opened from, with the one-line result, or ``None`` to answer as before (#1461).

    Only a finished action (``outcome`` ``done``, or ``already`` for a second click on one that has
    finished; not a refusal or ``lost_race``) with a valid origin goes back, and not when the request is
    HTMX or names ``next=decide`` or ``next=next``: those answer as they always did, so the caller checks
    them first. ``origin.list_url`` builds the address from the fixed names and the parsed list state;
    ``code`` is one of ``return_to.LIST_DONE`` and the fingerprint is validated there. The deck's origin
    answers Later and Pass only (``Origin.answers``): it has no line for the others.
    """
    if origin is None or result.outcome not in _FINISHED or not origin.answers(code):
        return None
    if wants_decide(next_name) or wants_next(next_name) or request.headers.get("HX-Request"):
        return None
    return RedirectResponse(origin.list_url(done=code, job=fingerprint), status_code=303)


def _moves_on(error: str | None) -> bool:
    """True when the deck leaves the card: a done choice (no error), or a job that changed (``moved``).

    ``already``, ``queued`` and ``lost_race`` carry no error, so they count as done. A refusal that
    keeps the same card (``spend_ceiling``, ``free_prep``) and any code this map does not
    know stay on it.
    """
    return error is None or error in decide.DECIDE_CODE_MAP


def _answer(
    fingerprint: str,
    next_name: str,
    n: str,
    skip: list[str],
    *,
    moved_on: bool,
    done: str | None = None,
    error: str | None = None,
    origin: Origin | None = None,
) -> RedirectResponse:
    """The job page's answer, or with ``next=decide`` the deck's (#1402).

    Any other ``next`` is the job page, byte for byte. With ``next=decide``, ``stale`` and
    ``prep_running`` read as ``moved``, ``n`` rises by one only when ``moved_on`` is true, and
    ``return_to.decide_url`` validates ``n`` and ``skip`` and builds the URL. A bad ``n`` is dropped,
    not counted.
    """
    if not wants_decide(next_name):
        return _back(fingerprint, done=done, error=error, origin=origin)
    passed = parse_n(n)
    if moved_on and passed is not None:
        passed += 1
    code = decide.DECIDE_CODE_MAP.get(error, error) if error else None
    return RedirectResponse(decide_url(n=passed, skip=skip, done=done, error=code), status_code=303)


def _error_code(result: actions.ActionResult, free: str | None = None) -> str | None:
    """The ``?action_error`` code for a refused result; ``None`` for ``done``, ``already``, ``queued`` and
    ``lost_race``: the page shows where the job is now. ``None`` for ``posting_missing`` too: the Interviewing
    step itself says that the posting is needed first.

    ``free`` is the code a free-mode refusal gets for this action (``free_prep``, ``free_drafts``,
    ``free_interview`` or ``free_interview_research``). A missing job is a 404, except a reattribute
    target, which the page answers in words (``missing_target``).
    """
    outcome = result.outcome
    if outcome == "not_found":
        if result.missing == "target":
            return "missing_target"
        raise HTTPException(status_code=404, detail="job not found")
    if outcome == "free_refused":
        if free is None:
            raise RuntimeError("a free-mode refusal from an action with no free-mode code")
        return free
    return _OUTCOME_CODES.get(outcome)


def _wake_if_queued(result: actions.ActionResult) -> None:
    """After a click that waits in line (#1523), let the worker look at the queue at once."""
    if result.outcome == "queued":
        prep_queue_worker.wake()


@router.post("/jobs/{fingerprint}/research")
def research(
    fingerprint: str,
    next: str = Form(""),
    n: str = Form(""),
    skip: list[str] = Form([]),  # noqa: B008
    db: sqlite3.Connection = Depends(get_db),  # noqa: B008
    origin: Origin | None = Depends(_origin),  # noqa: B008
) -> RedirectResponse:
    result = actions.request_prep(db, fingerprint, source_event="job_page_prep_dispatched")
    _wake_if_queued(result)
    error = _error_code(result, "free_prep")
    # Only the deck says it in a notice, and not for a held job, which does not start by itself.
    done = "queued" if result.outcome == "queued" and not result.held and wants_decide(next) else None
    return _answer(fingerprint, next, n, skip, moved_on=_moves_on(error), done=done, error=error, origin=origin)


@router.post("/jobs/{fingerprint}/later")
def later(
    request: Request,
    fingerprint: str,
    next: str = Form(""),
    n: str = Form(""),
    skip: list[str] = Form([]),  # noqa: B008
    db: sqlite3.Connection = Depends(get_db),  # noqa: B008
    origin: Origin | None = Depends(_origin),  # noqa: B008
) -> RedirectResponse:
    result = actions.request_waitlist(db, fingerprint)
    error = _error_code(result)
    if (to_list := _to_list(request, fingerprint, next, origin, result, return_to.LATER)) is not None:
        return to_list
    return _answer(fingerprint, next, n, skip, moved_on=_moves_on(error), error=error, origin=origin)


@router.post("/jobs/{fingerprint}/pass")
def pass_job(
    request: Request,
    fingerprint: str,
    reason: str = Form(""),
    next: str = Form(""),
    n: str = Form(""),
    skip: list[str] = Form([]),  # noqa: B008
    db: sqlite3.Connection = Depends(get_db),  # noqa: B008
    origin: Origin | None = Depends(_origin),  # noqa: B008
) -> RedirectResponse:
    result = actions.request_reject(db, fingerprint, reason)
    error = _error_code(result)
    if wants_next(next) and not request.headers.get("HX-Request"):
        return RedirectResponse(next_url(error=error), status_code=303)
    if (to_list := _to_list(request, fingerprint, next, origin, result, return_to.PASSED)) is not None:
        return to_list
    return _answer(fingerprint, next, n, skip, moved_on=_moves_on(error), error=error, origin=origin)


@router.post("/jobs/{fingerprint}/write")
def write_application(
    fingerprint: str,
    db: sqlite3.Connection = Depends(get_db),  # noqa: B008
    origin: Origin | None = Depends(_origin),  # noqa: B008
) -> RedirectResponse:
    result = actions.request_continue_prep(
        db, fingerprint, resurface_kept_briefing=True, source_event="job_page_continue_prep_dispatched"
    )
    _wake_if_queued(result)
    return _back(fingerprint, error=_error_code(result, "free_drafts"), origin=origin)


@router.post("/jobs/{fingerprint}/applied")
def applied(
    fingerprint: str,
    db: sqlite3.Connection = Depends(get_db),  # noqa: B008
    origin: Origin | None = Depends(_origin),  # noqa: B008
) -> RedirectResponse:
    result = actions.request_apply(db, fingerprint)
    error = _error_code(result)
    return _back(fingerprint, done="applied" if result.outcome == "done" else None, error=error, origin=origin)


@router.post("/jobs/{fingerprint}/undo-applied", dependencies=[Depends(require_htmx)])
def undo_applied(
    fingerprint: str,
    db: sqlite3.Connection = Depends(get_db),  # noqa: B008
    origin: Origin | None = Depends(_origin),  # noqa: B008
) -> Response:
    """The toast's Undo: 200 with an empty body and ``HX-Redirect``, never a 303 the toast would swallow."""
    result = actions.request_un_apply(db, fingerprint)
    return Response(
        status_code=200, headers={"HX-Redirect": _back_url(fingerprint, error=_error_code(result), origin=origin)}
    )


@router.post("/jobs/{fingerprint}/redo-drafts")
def redo_drafts(
    fingerprint: str,
    db: sqlite3.Connection = Depends(get_db),  # noqa: B008
    origin: Origin | None = Depends(_origin),  # noqa: B008
    agreed: str = Form(""),
) -> RedirectResponse:
    """Redo my drafts. With ``agreed=research``, the research of a job that has neither drafts nor research (#1584)."""
    result = actions.request_regenerate(
        db, fingerprint, agreed=agreed_redo(agreed), source_event="job_page_regen_dispatched"
    )
    _wake_if_queued(result)
    return _back(fingerprint, error=_error_code(result, "free_prep"), origin=origin)


@router.post("/jobs/{fingerprint}/redo-research")
def redo_research(
    fingerprint: str,
    db: sqlite3.Connection = Depends(get_db),  # noqa: B008
    origin: Origin | None = Depends(_origin),  # noqa: B008
) -> RedirectResponse:
    """Research the company again before there are drafts (#1584). It never starts a full Redo."""
    result = actions.request_regenerate(
        db, fingerprint, research_only=True, source_event="job_page_redo_research_dispatched"
    )
    _wake_if_queued(result)
    return _back(fingerprint, error=_error_code(result, "free_prep"), origin=origin)


@router.post("/jobs/{fingerprint}/interview")
def interview(
    fingerprint: str,
    db: sqlite3.Connection = Depends(get_db),  # noqa: B008
    origin: Origin | None = Depends(_origin),  # noqa: B008
) -> RedirectResponse:
    result = actions.request_interview(db, fingerprint)
    error = _error_code(result)
    if error is None and result.launch_note == "free_refused":
        error = "free_interview"  # "already_running" needs no notice: the page says it is writing the notes
    elif error is None and result.launch_note == "posting_missing":
        paste = result.sentence == actions.INTERVIEW_POSTING_PASTE
        error = "interview_paste_posting" if paste else "interview_no_posting"
    elif error is None and result.launch_note == "no_research":
        error = "interview_no_research"
    elif error is None and result.launch_note == "folder_unreadable":
        error = "folder_unreadable"
    elif error is None and result.launch_note == "over_budget":
        kept = result.sentence == actions.INTERVIEW_OVER_BUDGET_NOTES_KEPT
        error = "interview_over_budget_notes_kept" if kept else "interview_over_budget"
    if error in _MOVED_NOTICES and result.stage_changed:
        error += "_moved"
    return _back(fingerprint, error=error, origin=origin)


@router.post("/jobs/{fingerprint}/interview-research")
def interview_research(
    fingerprint: str,
    db: sqlite3.Connection = Depends(get_db),  # noqa: B008
    origin: Origin | None = Depends(_origin),  # noqa: B008
) -> RedirectResponse:
    """Research the company of a job applied to without it, then write the interview notes (#1585)."""
    result = actions.request_interview_research(db, fingerprint)
    return _back(fingerprint, error=_error_code(result, "free_interview_research"), origin=origin)


@router.post("/jobs/{fingerprint}/posting")
def save_posting(
    fingerprint: str,
    posting: str = Form(""),
    db: sqlite3.Connection = Depends(get_db),  # noqa: B008
    origin: Origin | None = Depends(_origin),  # noqa: B008
) -> RedirectResponse:
    result = actions.request_save_posting(db, fingerprint, posting)
    done = None
    if result.outcome == "done":
        job = db.execute("SELECT id FROM jobs WHERE fingerprint = ?", (fingerprint,)).fetchone()
        researched = job is not None and actions.interview_research_state(db, job) in job_actions.RESEARCHED
        done = "posting_saved" if researched else "posting_saved_only"
    return _back(fingerprint, done=done, error=_error_code(result), origin=origin)


@router.post("/jobs/{fingerprint}/score-fine")
def score_fine(
    fingerprint: str,
    db: sqlite3.Connection = Depends(get_db),  # noqa: B008
    origin: Origin | None = Depends(_origin),  # noqa: B008
) -> RedirectResponse:
    result = actions.request_keep_learned_score(db, fingerprint)
    error = _error_code(result)
    done = "score_restored" if result.outcome in ("done", "already") else None
    return _back(fingerprint, done=done, error=error, origin=origin)


@router.post("/jobs/{fingerprint}/offer")
def offer(
    fingerprint: str,
    db: sqlite3.Connection = Depends(get_db),  # noqa: B008
    origin: Origin | None = Depends(_origin),  # noqa: B008
) -> RedirectResponse:
    return _back(fingerprint, error=_error_code(actions.request_offer(db, fingerprint)), origin=origin)


@router.post("/jobs/{fingerprint}/accepted")
async def accept_job_offer(
    request: Request,
    fingerprint: str,
    pause_search: str = Form(""),
    withdraw: str = Form(""),
    archive_waiting: str = Form(""),
    seen: str = Form(""),
    db: sqlite3.Connection = Depends(get_db),  # noqa: B008
    origin: Origin | None = Depends(_origin),  # noqa: B008
) -> RedirectResponse:
    """ "I accepted this offer" (#1468): one ``request_accept_offer`` call, off the event loop.

    A checkbox is ticked when its field is present. Whenever steps ran, the answer carries the
    result for the card (``accept_offer.result_pairs``), also when the offer itself could not be
    marked, so that is checked before the refusals.
    """
    result = await run_in_threadpool(
        actions.request_accept_offer,
        db,
        fingerprint,
        pause_search=bool(pause_search),
        withdraw=bool(withdraw),
        seen=seen,
        archive_waiting=bool(archive_waiting),
        base=request.app.state.base_root,
    )
    if result.outcome == "not_found":
        raise HTTPException(status_code=404, detail="job not found")
    if pairs := accept_offer.result_pairs(result):
        query = urlencode([*(origin.pairs() if origin else []), *pairs])
        return RedirectResponse(f"{job_page_url(fingerprint)}?{query}{_ACTIONS_ANCHOR}", status_code=303)
    if result.outcome == "already":
        return _back(fingerprint, done=accept_offer.DONE_ALREADY, origin=origin)
    error = _LIST_CHANGED_CODE if result.outcome == "changed" else _OUTCOME_CODES[result.outcome]
    return _back(fingerprint, error=error, origin=origin)


@router.post("/jobs/{fingerprint}/not-accepted")
def unaccept_job_offer(
    fingerprint: str,
    db: sqlite3.Connection = Depends(get_db),  # noqa: B008
    origin: Origin | None = Depends(_origin),  # noqa: B008
) -> RedirectResponse:
    """Take the accepted mark off; nothing else changes. A second click (``already``) says nothing."""
    result = actions.request_unaccept_offer(db, fingerprint)
    error = _error_code(result)
    done = accept_offer.DONE_REMOVED if result.outcome == "done" else None
    return _back(fingerprint, done=done, error=error, origin=origin)


@router.post("/jobs/{fingerprint}/they-passed")
def they_passed(
    request: Request,
    fingerprint: str,
    reason: str = Form(""),
    next: str = Form(""),
    db: sqlite3.Connection = Depends(get_db),  # noqa: B008
    origin: Origin | None = Depends(_origin),  # noqa: B008
) -> RedirectResponse:
    result = actions.request_not_selected(db, fingerprint, reason)
    error = _error_code(result)
    if wants_next(next) and not request.headers.get("HX-Request"):
        return RedirectResponse(next_url(error=error), status_code=303)
    if (to_list := _to_list(request, fingerprint, next, origin, result, return_to.THEY_PASSED)) is not None:
        return to_list
    return _back(fingerprint, error=error, origin=origin)


@router.post("/jobs/{fingerprint}/withdrew")
def withdrew(
    request: Request,
    fingerprint: str,
    db: sqlite3.Connection = Depends(get_db),  # noqa: B008
    origin: Origin | None = Depends(_origin),  # noqa: B008
) -> RedirectResponse:
    result = actions.request_withdraw(db, fingerprint)
    if (to_list := _to_list(request, fingerprint, "", origin, result, return_to.WITHDREW)) is not None:
        return to_list
    return _back(fingerprint, error=_error_code(result), origin=origin)


@router.post("/jobs/{fingerprint}/withdrew-backup")
def withdrew_backup(
    fingerprint: str,
    db: sqlite3.Connection = Depends(get_db),  # noqa: B008
    origin: Origin | None = Depends(_origin),  # noqa: B008
) -> RedirectResponse:
    return _back(fingerprint, error=_error_code(actions.request_withdraw_as_fallback(db, fingerprint)), origin=origin)


@router.post("/jobs/{fingerprint}/undo-interview")
def undo_interview(
    fingerprint: str,
    db: sqlite3.Connection = Depends(get_db),  # noqa: B008
    origin: Origin | None = Depends(_origin),  # noqa: B008
) -> RedirectResponse:
    return _back(fingerprint, error=_error_code(actions.request_un_interview(db, fingerprint)), origin=origin)


@router.post("/jobs/{fingerprint}/bring-back")
def bring_back(
    fingerprint: str,
    db: sqlite3.Connection = Depends(get_db),  # noqa: B008
    origin: Origin | None = Depends(_origin),  # noqa: B008
) -> RedirectResponse:
    return _back(fingerprint, error=_error_code(actions.request_reactivate(db, fingerprint)), origin=origin)


@router.post("/jobs/{fingerprint}/unarchive")
def unarchive(
    request: Request,
    fingerprint: str,
    db: sqlite3.Connection = Depends(get_db),  # noqa: B008
    origin: Origin | None = Depends(_origin),  # noqa: B008
) -> RedirectResponse:
    """Bring an archived job back (#1465): one ``request_unarchive`` call, no gate of its own.

    A job brought back from an All jobs list answers 303 to that list with ``done=brought_back`` for its
    one-line result (no Undo). With no origin, a Next steps origin or an HTMX request it answers the job
    page, whose notice says the job is in the lists again. A second click on a job that is no longer
    archived (``already``) goes to the list the same way, because the line is true while the job is not
    archived; with no origin it answers the job page with no notice.
    """
    result = actions.request_unarchive(db, fingerprint)
    error = _error_code(result)
    if origin is not None and origin.name == return_to.FROM_ALL_JOBS:
        if (to_list := _to_list(request, fingerprint, "", origin, result, return_to.BROUGHT_BACK)) is not None:
            return to_list
    done = return_to.BROUGHT_BACK if result.outcome == "done" else None
    return _back(fingerprint, done=done, error=error, origin=origin)


@router.post("/jobs/{fingerprint}/leave-queue")
def leave_queue(
    request: Request,
    fingerprint: str,
    db: sqlite3.Connection = Depends(get_db),  # noqa: B008
    origin: Origin | None = Depends(_origin),  # noqa: B008
) -> RedirectResponse:
    """Take the job out of the prep queue (#1523): one ``request_leave_prep_queue`` call.

    A job that has just started answers ``stale`` on the job page, and its run goes on. ``already`` (no row
    and nothing running) can be a second click, but also a job that ran since a list was loaded, so it goes
    to the job page and claims nothing.
    """
    result = actions.request_leave_prep_queue(db, fingerprint)
    error = _error_code(result)
    if result.outcome != "done":
        return _back(fingerprint, error=error, origin=origin)
    prep_queue_worker.wake()
    if (to_list := _to_list(request, fingerprint, "", origin, result, return_to.LEFT_QUEUE)) is not None:
        return to_list
    return _back(fingerprint, done=return_to.LEFT_QUEUE, origin=origin)


@router.post("/jobs/{fingerprint}/bring-back-research")
def bring_back_research(
    fingerprint: str,
    db: sqlite3.Connection = Depends(get_db),  # noqa: B008
    origin: Origin | None = Depends(_origin),  # noqa: B008
) -> RedirectResponse:
    result = actions.request_reactivate_and_prep(
        db, fingerprint, source_event="job_page_reactivate_and_prep_dispatched"
    )
    _wake_if_queued(result)
    return _back(fingerprint, error=_error_code(result, "free_prep"), origin=origin)


@router.post("/jobs/{fingerprint}/back-in-play")
def back_in_play(
    fingerprint: str,
    db: sqlite3.Connection = Depends(get_db),  # noqa: B008
    origin: Origin | None = Depends(_origin),  # noqa: B008
) -> RedirectResponse:
    return _back(fingerprint, error=_error_code(actions.request_promote_from_fallback(db, fingerprint)), origin=origin)


@router.post("/jobs/{fingerprint}/undo-pass")
def undo_pass(
    fingerprint: str,
    db: sqlite3.Connection = Depends(get_db),  # noqa: B008
    origin: Origin | None = Depends(_origin),  # noqa: B008
) -> RedirectResponse:
    return _back(fingerprint, error=_error_code(actions.request_un_reject(db, fingerprint)), origin=origin)


@router.post("/jobs/{fingerprint}/pass-reason")
def pass_reason(
    fingerprint: str,
    reason: str = Form(""),
    db: sqlite3.Connection = Depends(get_db),  # noqa: B008
    origin: Origin | None = Depends(_origin),  # noqa: B008
) -> RedirectResponse:
    return _back(
        fingerprint, error=_error_code(actions.request_change_reject_reason(db, fingerprint, reason)), origin=origin
    )


@router.post("/jobs/{fingerprint}/undo-they-passed")
def undo_they_passed(
    fingerprint: str,
    db: sqlite3.Connection = Depends(get_db),  # noqa: B008
    origin: Origin | None = Depends(_origin),  # noqa: B008
) -> RedirectResponse:
    return _back(fingerprint, error=_error_code(actions.request_un_not_selected(db, fingerprint)), origin=origin)


@router.post("/jobs/{fingerprint}/they-passed-reason")
def they_passed_reason(
    fingerprint: str,
    reason: str = Form(""),
    db: sqlite3.Connection = Depends(get_db),  # noqa: B008
    origin: Origin | None = Depends(_origin),  # noqa: B008
) -> RedirectResponse:
    result = actions.request_change_not_selected_reason(db, fingerprint, reason)
    return _back(fingerprint, error=_error_code(result), origin=origin)


@router.post("/jobs/{fingerprint}/different-job")
def different_job(
    fingerprint: str,
    target_fingerprint: str = Form(""),
    db: sqlite3.Connection = Depends(get_db),  # noqa: B008
    origin: Origin | None = Depends(_origin),  # noqa: B008
) -> RedirectResponse:
    """Move this company rejection to another job, with the reason it already has.

    The reason is read from the stored row here, never from the form: the page's sheet has no
    reason field, and a posted one is ignored. A job with no reason (or the board's own
    "Reattributed") goes over as "Company passed".
    """
    row = db.execute("SELECT reject_reason FROM jobs WHERE fingerprint = ?", (fingerprint,)).fetchone()
    stored = ((row["reject_reason"] if row else "") or "").strip()
    carried = "" if stored == job_actions.REATTRIBUTED_REASON else stored
    result = actions.request_reattribute(db, fingerprint, target_fingerprint, carried or job_actions.FALLBACK_REASON)
    return _back(fingerprint, error=_error_code(result), origin=origin)


@router.post("/jobs/{fingerprint}/posting/tidy", response_class=HTMLResponse, dependencies=[Depends(require_htmx)])
def tidy_job_posting(
    fingerprint: str,
    request: Request,
    db: sqlite3.Connection = Depends(get_db),  # noqa: B008
) -> Response:
    """Tidy the posting once, the first time it is opened (#1512).

    200 with the new posting body when a tidied copy exists (just made, or already there). 204
    otherwise (nothing to do, a result that failed the word check, or a pause): htmx then swaps
    nothing and the plain layout the page already shows stays. The page never waits on the model
    on a GET; only this POST can call it, and only once per posting text.
    """
    row = db.execute(
        "SELECT id, raw_jd_text, jd_clean_md, jd_clean_key, synthetic FROM jobs WHERE fingerprint = ?", (fingerprint,)
    ).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="job not found")
    outcome = posting_tidy.tidy_posting(db, row["id"])
    if outcome.status not in ("tidied", "cached"):
        return Response(status_code=204)
    fresh = db.execute(
        "SELECT raw_jd_text, jd_clean_md, jd_clean_key, synthetic FROM jobs WHERE id = ?", (row["id"],)
    ).fetchone()
    view = posting_view.from_row(fresh)
    return request.app.state.templates.TemplateResponse(
        request=request, name="jobs/_posting_body.html", context={"view": view}
    )


@router.get("/jobs/{fingerprint}/other-jobs", response_class=HTMLResponse)
def other_jobs(
    fingerprint: str,
    request: Request,
    q: str = Query(default=""),
    db: sqlite3.Connection = Depends(get_db),  # noqa: B008
) -> HTMLResponse:
    """The "different job" sheet's search: up to 10 jobs this rejection could belong to."""
    found = actions.reattribute_candidates(db, q, fingerprint)
    # The shared search selects no ``synthetic`` or ``dupe_of``; an outreach row reads plainly only with them.
    extra: dict[str, sqlite3.Row] = {}
    if found:
        marks = ", ".join("?" for _ in found)
        extra = {
            r["fingerprint"]: r
            for r in db.execute(
                f"SELECT fingerprint, synthetic, dupe_of FROM jobs WHERE fingerprint IN ({marks})",
                [r["fingerprint"] for r in found],
            ).fetchall()
        }
    rows = []
    for r in found:
        more = extra.get(r["fingerprint"])
        synthetic = bool(more["synthetic"]) if more else False
        dupe = bool(more["dupe_of"]) if more else False
        rows.append(
            {
                "fingerprint": r["fingerprint"],
                "title": job_story.display_title(r["title"], synthetic),
                "company": r["company"] or "",
                "status": job_story.status_pill(r["stage"] or "", synthetic=synthetic, dupe=dupe)[0],
            }
        )
    return request.app.state.templates.TemplateResponse(
        request=request, name="jobs/_other_jobs.html", context={"rows": rows, "query": q.strip()}
    )


@router.post("/jobs/{fingerprint}/undo-withdrew")
def undo_withdrew(
    fingerprint: str,
    db: sqlite3.Connection = Depends(get_db),  # noqa: B008
    origin: Origin | None = Depends(_origin),  # noqa: B008
) -> RedirectResponse:
    return _back(fingerprint, error=_error_code(actions.request_un_withdraw(db, fingerprint)), origin=origin)


@router.post("/jobs/{fingerprint}/keep-as-backup")
def keep_as_backup(
    fingerprint: str,
    db: sqlite3.Connection = Depends(get_db),  # noqa: B008
    origin: Origin | None = Depends(_origin),  # noqa: B008
) -> RedirectResponse:
    return _back(fingerprint, error=_error_code(actions.request_mark_as_fallback(db, fingerprint)), origin=origin)


@router.post("/jobs/{fingerprint}/keep")
def keep(
    fingerprint: str,
    db: sqlite3.Connection = Depends(get_db),  # noqa: B008
    origin: Origin | None = Depends(_origin),  # noqa: B008
) -> RedirectResponse:
    return _back(fingerprint, error=_error_code(actions.request_promote(db, fingerprint)), origin=origin)


@router.post("/jobs/{fingerprint}/notes")
def save_notes(
    fingerprint: str,
    notes: str = Form(""),
    db: sqlite3.Connection = Depends(get_db),  # noqa: B008
    origin: Origin | None = Depends(_origin),  # noqa: B008
) -> RedirectResponse:
    """Save the job's notes from the job page's form: always a history row, then back to the notes.

    The board's own writer (``/board/jobs/{fp}/notes``) calls the same ``actions.save_notes``.
    """
    if actions.save_notes(db, fingerprint, notes, history=True) == "not_found":
        raise HTTPException(status_code=404, detail="job not found")
    pairs = [*(origin.pairs() if origin else []), ("done", "notes_saved")]
    url = f"{job_page_url(fingerprint)}?{urlencode(pairs)}{_NOTES_ANCHOR}"
    return RedirectResponse(url, status_code=303)


@router.get("/jobs/{fingerprint}/hide-like-this")
def hide_like_this_address(
    fingerprint: str,
    origin: Origin | None = Depends(_origin),  # noqa: B008
) -> RedirectResponse:
    """The question page's address, opened again as a link: back to the job page. It changes nothing (#1420)."""
    return _back(fingerprint, origin=origin)


@router.post("/jobs/{fingerprint}/hide-like-this", response_model=None)
def hide_like_this(
    fingerprint: str,
    request: Request,
    choice: str = Form(""),
    pattern: str = Form(""),
    sentence: str = Form(""),
    confirm: str = Form(""),
    next: str = Form(""),
    n: str = Form(""),
    skip: list[str] = Form([]),  # noqa: B008
    db: sqlite3.Connection = Depends(get_db),  # noqa: B008
    origin: Origin | None = Depends(_origin),  # noqa: B008
) -> RedirectResponse | HTMLResponse:
    """ "Hide jobs like this…": the per-job exclusion path of #653, as a plain form post.

    ``choice=title`` adds the (possibly edited) title pattern to ``prefilter_rules.yaml``;
    ``choice=describe`` adds the sentence to the profile's excluded categories. Both call the
    ``config_loader`` functions ``exclusion_rule.exclude_apply`` calls. The rule is the user's own
    and affects only jobs found from now on. The route checks an empty value and compiles the
    pattern first, so ``ConfigError`` text never reaches the page: a failure is a fixed code.

    A title rule that also matches good matches on the list, or most jobs found, is answered with a question
    page and saves nothing (``hide_check``, #1420). Its form repeats this post with ``confirm=1``; its Cancel
    is a link back to where the user was.

    With ``next=decide`` the answer goes to the deck instead, and every outcome keeps the card (and
    ``n``): the user can still Pass the job after hiding jobs like it.
    """

    def answer(*, done: str | None = None, error: str | None = None) -> RedirectResponse:
        return _answer(fingerprint, next, n, skip, moved_on=False, done=done, error=error, origin=origin)

    job = db.execute("SELECT id FROM jobs WHERE fingerprint = ?", (fingerprint,)).fetchone()
    if job is None:
        raise HTTPException(status_code=404, detail="job not found")
    if choice not in ("title", "describe"):
        return answer(error="hide_failed")
    # The sentence is one line of prose: runs of whitespace and line breaks become one space, so a
    # line break inside it cannot start a new line in profile.md. (A sentence that itself begins
    # with "## " is written as typed, as on the board.) A pattern keeps its inner text; the writer
    # refuses a line break in it.
    value = pattern.strip() if choice == "title" else " ".join(sentence.split())
    if not value:
        return answer(error="hide_empty")
    if choice == "title":
        try:
            re.compile(value)
        except config_loader.REGEX_ERRORS:
            return answer(error="hide_pattern")
        if rule_files.title_rules_broken():  # the file was broken before: this pattern is not to blame (#1420)
            return answer(error="hide_rules_broken")
    added = False
    try:
        if choice == "title":
            ask = None if confirm == "1" else hide_check.question(db, value, job_id=job["id"])
            if ask is not None:
                fields = [("choice", "title"), ("pattern", value), ("confirm", "1"), ("next", next), ("n", n)]
                return request.app.state.templates.TemplateResponse(
                    request=request,
                    name="jobs/hide_check.html",
                    context={
                        "ask": ask,
                        "action": f"{job_page_url(fingerprint)}hide-like-this{origin.query() if origin else ''}",
                        "fields": [*fields, *(("skip", fp) for fp in skip)],
                        "cancel_url": answer().headers["location"],
                        "hide_anyway": hide_check.HIDE_ANYWAY,
                        "cancel": hide_check.CANCEL,
                    },
                )
            # A rule with this text that was narrowed must hide them all again: the page says it will (#1537).
            # Only then is the gate called, since it takes the database's write lock.
            if any(rule.pattern == value for rule in user_rules.title_rules()) and (
                config_loader.load_rule_exceptions().get((user_rules.CATEGORY, value))
            ):
                rule_id = user_rules.rule_id(user_rules.CATEGORY, value)
                if user_rules.request_clear_title_rule_exceptions(db, rule_id) == "not_saved":
                    return answer(error="hide_failed")
            # The rule is already there: the user's goal is met, so it is not an error.
            if not config_loader.prefilter_title_pattern_present(value):
                config_loader.add_prefilter_title_pattern(value)
                added = True
        elif not config_loader.profile_excluded_category_present(value):
            config_loader.append_profile_excluded_category(value)
            added = True
    except PatternError:
        return answer(error="hide_pattern")
    except ProfileSectionMissing:
        return answer(error="hide_no_section")
    except (ConfigError, OSError) as exc:
        logger.warning("job_page_hide_failed: %s", type(exc).__name__)  # never the message: it can quote a file
        return answer(error="hide_failed")
    if added:
        if choice == "title":
            user_rules.record_title_rule_added(db, value)
        else:
            user_rules.record_exclusion_added(db, value)
    return answer(done="hidden")
