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

import os
import sqlite3
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse

from findajob import urlcheck
from findajob.background_tasks import find_active_for_subject
from findajob.scoring_loop import learned_adjustment_mode, read_evidence, turned_down_summary
from findajob.timeutil import parse_utc
from findajob.web import job_documents, job_story
from findajob.web.company_history import fetch_company_history, history_for_row
from findajob.web.folder_resolver import resolve_folder
from findajob.web.return_to import job_page_url
from findajob.web.routes.materials import (
    POST_APPLIED_STAGES,
    _build_podcast_context,
    _build_study_materials_context,
    _free_mode_notice,
    _latest_applied_date,
    _marked_content_warnings,
    _resolve_folder_with_speculative_fallback,
    get_db,
)

router = APIRouter()

_COLUMNS = (
    "id, fingerprint, title, company, location, remote_status, url, source, raw_jd_text, "
    "relevance_score, strengths_alignment, ai_notes, comp_estimate, known_contacts, stage, "
    "stage_updated, created_at, synthetic, dupe_of, reject_reason, user_notes, "
    "prep_folder_path, speculative_briefing_folder, shadow_evidence"
)

_NO_DOCS: dict[str, list[job_documents.Document]] = {}

# The words for each fixed error code a generate route sends back. Only these codes map to
# text; any other value shows nothing and is never echoed. The free-mode codes
# (``free_mode_refused``, ``free_paused_<reason>``) come from ``materials._free_mode_notice``.
_COMMON_ERRORS = {
    "already_generating": "This is already being made. Give it a minute.",
    "spend_ceiling": "Your monthly budget is used up.",
    "generation_failed": "That didn't work. Try again later.",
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
) -> dict[str, Any]:
    """What the Interviewing step shows instead of its plain document list."""
    study = None
    cards: list[Any] = []
    if folder is not None:
        if row["stage"] == "interview":
            try:
                study = _build_study_materials_context(folder, db=db, job_id=row["id"])
            except OSError:
                study = None
        cards = job_documents.latest_flashcards(files, folder) or []
    return {
        "writing_notes": find_active_for_subject(db, row["id"], "interview_prep") is not None,
        "study": study,
        "cards": [c for c in cards if isinstance(c, dict)],
        "error": notice,
    }


def _listen(
    folder: Path, db: sqlite3.Connection, job_id: str, notice: str, *, notes_ready: bool
) -> dict[str, Any] | None:
    """The Listen block, or None when there is nothing to show.

    One row per podcast format. Only the label, file name, whether the episode exists
    and whether one is being made are read: no length, size or time. An episode can be
    made only when a key is set and the Interview notes exist in a real prep folder
    (``notes_ready``); an episode that already exists always shows.
    """
    can_make = notes_ready and bool(os.environ.get("GEMINI_API_KEY", "").strip())
    try:
        entries = _build_podcast_context(folder, db=db, job_id=job_id)
    except OSError:
        entries = []
    rows = [
        {k: e[k] for k in ("format_key", "format_label", "filename", "exists", "generating")}
        for e in entries
        if e["exists"] or can_make
    ]
    if not rows and not notice:
        return None
    return {"rows": rows, "can_make": can_make, "error": notice}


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


@router.get("/jobs/{fingerprint}/", response_class=HTMLResponse)
def job_page(
    fingerprint: str,
    request: Request,
    db: sqlite3.Connection = Depends(get_db),  # noqa: B008
) -> HTMLResponse:
    row = db.execute(f"SELECT {_COLUMNS} FROM jobs WHERE fingerprint = ?", (fingerprint,)).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="job not found")

    root: Path = request.app.state.companies_root
    folder, files, docs = _documents(row, db, root)
    prep_folder = resolve_folder(fingerprint, db, root) if folder is not None else None
    has_briefing = any(d.key == "briefing" for d in docs.get("researched", []))

    stage = row["stage"] or ""
    synthetic = bool(row["synthetic"])
    dupe = bool(row["dupe_of"])
    drafting = stage == "prep_in_progress" and find_active_for_subject(db, row["id"], "prep_phase_b") is not None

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
        reject_reason=row["reject_reason"],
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
    posting = (row["raw_jd_text"] or "").strip()
    target = next((s for s in steps if s.key == "researched"), steps[0])
    target.extra["posting"] = posting
    target.extra["posting_doc"] = posting_doc

    # The interview prep pack sits on the Interviewing step, in place of its document list.
    interviewing = next((s for s in steps if s.key == "interviewing"), None)
    if interviewing is not None:
        study_notice = _error_notice(request.query_params.get("study_materials_error", ""), _STUDY_ERRORS, _STUDY_KINDS)
        interviewing.extra["pack"] = _prep_pack(folder, files, db, row, study_notice)
    # Listen is one block on the current step, from Researched on.
    if folder is not None and any(s.key in _LISTEN_STEPS for s in steps):
        podcast_notice = _error_notice(request.query_params.get("podcast_error", ""), _PODCAST_ERRORS, _PODCAST_KINDS)
        notes_ready = prep_folder is not None and any(d.key == "interview_notes" for d in docs.get("interviewing", []))
        listen = _listen(folder, db, row["id"], podcast_notice, notes_ready=notes_ready)
        if listen is not None:
            next(s for s in steps if s.current).extra["listen"] = listen

    pill_label, pill_tone = job_story.status_pill(
        stage, synthetic=synthetic, dupe=dupe, has_briefing=has_briefing, drafting=drafting
    )

    learned = None
    if learned_adjustment_mode() == "shadow":
        learned = turned_down_summary(read_evidence(row["shadow_evidence"]))
        if learned is not None and learned.count <= 0:
            learned = None

    notes = (row["user_notes"] or "").strip()
    context: dict[str, Any] = {
        "fp": fingerprint,
        "title": job_story.display_title(row["title"], synthetic),
        "where": job_story.where_line(row["company"], row["location"], row["remote_status"]),
        "status": (pill_label, pill_tone),
        "score": row["relevance_score"],
        "posting_url": row["url"] if urlcheck.is_http_url(row["url"]) else None,
        "steps": steps,
        "learned": learned,
        "pay": (row["comp_estimate"] or "").strip(),
        "people": (row["known_contacts"] or "").strip(),
        "applied_before": _applied_before(db, row),
        "found_on": job_story.found_on(row["source"]),
        "notes": notes,
        "earlier_notes": _earlier_notes(db, row["id"], notes),
        "folder": folder,
        "prep_folder": prep_folder,
        "can_edit": prep_folder is not None and stage != "prep_in_progress",
        "marked": _marked_text(folder, request.app.state.base_root),
        "no_documents": folder is not None and not any(docs.values()),
        "other_files": docs.get("other", []),
        "day_of": _saved_day,
    }
    return request.app.state.templates.TemplateResponse(request=request, name="jobs/job.html", context=context)
