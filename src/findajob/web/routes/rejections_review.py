"""Rejection-review surface for #362 (Task 5).

The detector script (``scripts/detect_rejections.py``, Task 4) writes pending
rows into ``rejection_suggestions`` whenever Gmail flags a likely company
rejection. This module renders the operator's review queue and exposes the
three confirm/dismiss/reattribute endpoints.

Per spec §4.5: never auto-flips; always operator-in-loop. Confirm calls
``handle_not_selected(..., changed_by='gmail_rejection_detector')`` so the
audit trail distinguishes Gmail-confirmed transitions from manual flips.

Routes:
    GET  /board/rejections-review/
        Render the review queue (pending rows, newest detected first).
    POST /board/rejections-review/{id}/confirm
        Apply the suggestion to the matched job.
    POST /board/rejections-review/{id}/dismiss
        Operator says "this isn't a rejection" — leave the job's stage
        alone, mark the suggestion ``user_action='dismissed'``.
    POST /board/rejections-review/{id}/reattribute
        Operator picks a different ``jobs.id`` (form field ``job_id``).
        Updates ``user_chose_job_id``, applies ``handle_not_selected``
        to that job, marks the suggestion ``user_action='reassigned'``.

The page renders on the new shell (``learned/emails.html``, #1405); the old ``rejections_review.html`` stays in
the tree for rollback. Routes, form fields, HTMX ids and targets are as they were. The page shows no sender,
confidence word, reason code or stage.

HTMX support: confirm/dismiss/reattribute return an empty 200 on
HX-Request so the calling card swaps out (``hx-target`` removes itself);
non-HTMX POSTs redirect back to the index.
"""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime
from types import SimpleNamespace

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from findajob.actions import handle_not_selected
from findajob.audit import log_event
from findajob.web import job_story
from findajob.web.routes.materials import get_db

router = APIRouter()

_AUDIT_TAG = "gmail_rejection_detector"

# Visible words of the page on the new shell (plan strings 43 to 47; "Answer" lives on the Learned page).
# The template reads them off ``t``. ``{n}``, ``{company}``, ``{title}`` are filled at render time.
TITLE = "Rejection emails - findajob"
HEADING = "Is this a rejection?"
SUBLINE = "findajob found these emails in your inbox. Say whether each one is a no. Nothing changes until you answer."
WAITING = "{n} waiting."
EMPTY = "No emails waiting. findajob checks your inbox every 30 minutes."
FROM_ABOUT = "From {company}, about {title}."
ABOUT = "About {title}."  # string 45b: a matched job with an empty company
CANNOT_TELL = "findajob couldn't tell which job this is about."
SHOW_EMAIL = "Show the email"
YES = "Yes, it's a rejection"
NO = "No"
DIFFERENT_JOB = "Different job…"
DIFFERENT_TITLE = "Which job is this about?"
JOB_LABEL = "Job"
JOB_OPTION = "{title} at {company}"
CHOOSE = "Choose…"
RECORD = "Record rejection"
NO_JOBS = "No jobs are waiting on a reply, so there is nothing to choose."


# The page's words, and only those, as the ``t`` the template reads.
WORDS = SimpleNamespace(
    TITLE=TITLE,
    HEADING=HEADING,
    SUBLINE=SUBLINE,
    WAITING=WAITING,
    EMPTY=EMPTY,
    FROM_ABOUT=FROM_ABOUT,
    ABOUT=ABOUT,
    CANNOT_TELL=CANNOT_TELL,
    SHOW_EMAIL=SHOW_EMAIL,
    YES=YES,
    NO=NO,
    DIFFERENT_JOB=DIFFERENT_JOB,
    DIFFERENT_TITLE=DIFFERENT_TITLE,
    JOB_LABEL=JOB_LABEL,
    JOB_OPTION=JOB_OPTION,
    CHOOSE=CHOOSE,
    RECORD=RECORD,
    NO_JOBS=NO_JOBS,
)


def _now_iso() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%d %H:%M:%S")


def _load_suggestion(db: sqlite3.Connection, suggestion_id: int) -> sqlite3.Row:
    row = db.execute(
        """
        SELECT id, gmail_message_id, received_at, detected_at, sender, subject,
               body_excerpt, extracted_company, extracted_role, matched_job_id,
               match_status, confidence, suggested_reason, user_action,
               user_action_at, user_chose_job_id
        FROM rejection_suggestions
        WHERE id = ?
        """,
        (suggestion_id,),
    ).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="Suggestion not found.")
    return row


def _load_job(db: sqlite3.Connection, job_id: str) -> sqlite3.Row:
    row = db.execute(
        "SELECT id, title, company, stage, prep_folder_path FROM jobs WHERE id = ?",
        (job_id,),
    ).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="Job not found.")
    return row


def _load_legal_reattribute_targets(db: sqlite3.Connection) -> list[dict[str, str]]:
    """Rows the operator can legally pick as a reattribute target.

    Mirrors the stage gate in ``confirm`` / ``reattribute`` so the dropdown
    can never offer an option that the POST handler would reject with 409.
    Sort: most-recently-transitioned first, then by insertion order.
    """
    rows = db.execute(
        """
        SELECT id, title, company, stage, synthetic
        FROM jobs
        WHERE stage IN ('applied', 'interview', 'offer') AND synthetic = 0
        ORDER BY stage_updated DESC NULLS LAST, created_at DESC
        """
    ).fetchall()
    targets = []
    for r in rows:
        title = job_story.display_title(r["title"], bool(r["synthetic"]))
        company = r["company"] or ""
        # A job with no company is named by its title alone, as on the Spending page.
        label = JOB_OPTION.format(title=title, company=company) if company else title
        targets.append({"id": r["id"], "title": title, "company": company, "stage": r["stage"], "label": label})
    return targets


def _hx_or_redirect(request: Request, status: int = 200) -> HTMLResponse | RedirectResponse:
    """Return an HTMX-friendly empty fragment, or redirect back to the index."""
    if request.headers.get("HX-Request"):
        return HTMLResponse("", status_code=status)
    return RedirectResponse(url="/board/rejections-review/", status_code=303)


@router.get("/board/rejections-review/", response_class=HTMLResponse)
def index(
    request: Request,
    db: sqlite3.Connection = Depends(get_db),  # noqa: B008
) -> HTMLResponse:
    """Pending rejection-suggestion cards, newest detected first."""
    rows = db.execute(
        """
        SELECT s.id, s.received_at, s.detected_at, s.sender, s.subject,
               s.body_excerpt, s.extracted_company, s.extracted_role,
               s.matched_job_id, s.match_status, s.confidence,
               s.suggested_reason,
               j.id AS joined_job_id, j.title AS matched_title, j.company AS matched_company,
               j.stage AS matched_stage, j.synthetic AS matched_synthetic
        FROM rejection_suggestions s
        LEFT JOIN jobs j ON j.id = s.matched_job_id
        WHERE s.user_action = 'pending'
        ORDER BY s.detected_at DESC, s.id DESC
        """
    ).fetchall()

    items = [
        {
            "id": r["id"],
            "received_at": r["received_at"],
            "detected_at": r["detected_at"],
            "sender": r["sender"],
            "sender_domain": r["sender"].split("@", 1)[-1] if r["sender"] and "@" in r["sender"] else r["sender"],
            "subject": r["subject"],
            "body_excerpt": r["body_excerpt"],
            "extracted_company": r["extracted_company"],
            "extracted_role": r["extracted_role"],
            # A matched id whose job row is gone reads as unmatched: no "Yes", no "From None".
            "matched_job_id": r["joined_job_id"],
            "match_status": r["match_status"],
            "confidence": r["confidence"],
            "suggested_reason": r["suggested_reason"],
            "matched_title": job_story.display_title(r["matched_title"], bool(r["matched_synthetic"])),
            "matched_company": r["matched_company"] or "",
            "matched_stage": r["matched_stage"],
        }
        for r in rows
    ]

    reattribute_targets = _load_legal_reattribute_targets(db)

    templates = request.app.state.templates
    return templates.TemplateResponse(
        request=request,
        name="learned/emails.html",
        context={
            "t": WORDS,
            "items": items,
            "pending_count": len(items),
            "reattribute_targets": reattribute_targets,
        },
    )


@router.post("/board/rejections-review/{suggestion_id}/confirm", response_model=None)
def confirm(
    suggestion_id: int,
    request: Request,
    db: sqlite3.Connection = Depends(get_db),  # noqa: B008
) -> HTMLResponse | RedirectResponse:
    """Apply ``not_selected`` to the matched job and mark the suggestion confirmed."""
    suggestion = _load_suggestion(db, suggestion_id)

    if suggestion["user_action"] != "pending":
        # Idempotent — operator double-clicked or HTMX retried.
        return _hx_or_redirect(request)

    job_id = suggestion["matched_job_id"]
    if not job_id:
        raise HTTPException(
            status_code=409,
            detail="No matched job: pick one with the Different job button before confirming.",
        )
    job = _load_job(db, job_id)

    if job["stage"] not in ("applied", "interview", "offer"):
        raise HTTPException(
            status_code=409,
            detail=f"Job stage is '{job['stage']}'; only applied/interview/offer can be marked not_selected.",
        )

    handle_not_selected(db, job, suggestion["suggested_reason"], changed_by=_AUDIT_TAG)

    db.execute(
        "UPDATE rejection_suggestions SET user_action = 'confirmed', user_action_at = ? WHERE id = ?",
        (_now_iso(), suggestion_id),
    )
    db.commit()

    log_event(
        "rejection_suggestion_confirmed",
        suggestion_id=suggestion_id,
        job_id=job_id,
        reason=suggestion["suggested_reason"],
        confidence=suggestion["confidence"],
    )

    return _hx_or_redirect(request)


@router.post("/board/rejections-review/{suggestion_id}/dismiss", response_model=None)
def dismiss(
    suggestion_id: int,
    request: Request,
    db: sqlite3.Connection = Depends(get_db),  # noqa: B008
) -> HTMLResponse | RedirectResponse:
    """Operator-rejected the suggestion. Leave the job's stage; mark the row dismissed."""
    suggestion = _load_suggestion(db, suggestion_id)

    if suggestion["user_action"] != "pending":
        return _hx_or_redirect(request)

    db.execute(
        "UPDATE rejection_suggestions SET user_action = 'dismissed', user_action_at = ? WHERE id = ?",
        (_now_iso(), suggestion_id),
    )
    db.commit()

    log_event("rejection_suggestion_dismissed", suggestion_id=suggestion_id)

    return _hx_or_redirect(request)


@router.post("/board/rejections-review/{suggestion_id}/reattribute", response_model=None)
def reattribute(
    suggestion_id: int,
    request: Request,
    job_id: str = Form(...),
    db: sqlite3.Connection = Depends(get_db),  # noqa: B008
) -> HTMLResponse | RedirectResponse:
    """Apply ``not_selected`` to a job the operator picked; mark the suggestion reassigned."""
    suggestion = _load_suggestion(db, suggestion_id)

    if suggestion["user_action"] != "pending":
        return _hx_or_redirect(request)

    job = _load_job(db, job_id)

    if job["stage"] not in ("applied", "interview", "offer"):
        raise HTTPException(
            status_code=409,
            detail=f"Job stage is '{job['stage']}'; only applied/interview/offer can be marked not_selected.",
        )

    handle_not_selected(db, job, suggestion["suggested_reason"], changed_by=_AUDIT_TAG)

    db.execute(
        """
        UPDATE rejection_suggestions
        SET user_action = 'reassigned', user_action_at = ?, user_chose_job_id = ?
        WHERE id = ?
        """,
        (_now_iso(), job_id, suggestion_id),
    )
    db.commit()

    log_event(
        "rejection_suggestion_reassigned",
        suggestion_id=suggestion_id,
        original_matched_job_id=suggestion["matched_job_id"],
        operator_chose_job_id=job_id,
        reason=suggestion["suggested_reason"],
    )

    return _hx_or_redirect(request)


@router.get("/board/rejections-review/widget", response_class=HTMLResponse)
def widget(
    request: Request,
    db: sqlite3.Connection = Depends(get_db),  # noqa: B008
) -> HTMLResponse:
    """Dashboard partial — renders an info bar when pending count > 0, empty otherwise."""
    n = db.execute("SELECT COUNT(*) FROM rejection_suggestions WHERE user_action = 'pending'").fetchone()[0]

    templates = request.app.state.templates
    return templates.TemplateResponse(
        request=request,
        name="board/_rejections_widget.html",
        context={"rejections_pending": n},
    )
