"""Board action POST handlers — web write surface for 14c PR-A (#61).

One handler per operator action. Handlers are idempotent (the DB stage is
re-read before any write), return a re-rendered ``<tr>`` for HTMX
``outerHTML`` swap, and raise 404 on unknown fingerprint. Prep dispatch
launches ``prep_application.py`` via ``subprocess.Popen`` with
``start_new_session=True`` so the HTTP response returns immediately while
prep keeps running after the request finishes.
"""

from __future__ import annotations

import os
import sqlite3
import subprocess  # noqa: F401 — tests patch ``board_actions.subprocess.Popen``; it is the shared module object
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import parse_qsl

from fastapi import APIRouter, Depends, Form, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from findajob import actions as actions_module
from findajob import prep_queue_worker, search_pause
from findajob.actions import INTERVIEW_MARKED
from findajob.background_tasks import running_prep_sql
from findajob.timeutil import local_zoneinfo
from findajob.web import view_prefs
from findajob.web.company_history import build_history_by_fp, fetch_company_history
from findajob.web.cron_dispatch import dispatch_cron
from findajob.web.cron_registry import CRON_TILES_BY_SLUG, is_currently_running
from findajob.web.filters import ColumnSpec, ordered_specs, parse_filter_params
from findajob.web.filters import registry as filter_registry
from findajob.web.htmx_guard import require_htmx
from findajob.web.job_actions import CONFIRM_REDO_RESEARCH, NOTICES
from findajob.web.launch_refusal import TOAST_DETAIL_HEADER, SearchPausedRefusal, free_mode_refusal
from findajob.web.return_to import DECIDE_PATH, decide_url, job_page_url, wants_decide
from findajob.web.routes.materials import agreed_redo, get_db

router = APIRouter()
# HX-Request gate for the HTMX-only POST routes in this module; see
# findajob.web.htmx_guard and tests/test_web_htmx_guard.py.
_HTMX = [Depends(require_htmx)]

# The prep plumbing lives in findajob.actions (#1401). These names stay bound to
# the same objects: sibling routes and tests import or patch them here.
MAX_CONCURRENT_PREPS = actions_module.MAX_CONCURRENT_PREPS
_prep_in_flight = actions_module._prep_in_flight
_claim_prep_slot = actions_module.claim_prep_slot
_launch_prep_subprocess = actions_module._launch_prep_subprocess
_launch_interview_prep_subprocess = actions_module._launch_interview_prep_subprocess
_transition_stage = actions_module._transition_stage
_move_folder_to_applied = actions_module._move_folder_to_applied
_execute_regenerate = actions_module._execute_regenerate
_POST_APPLICATION_STAGES = actions_module.POST_APPLICATION_STAGES
_PROMOTABLE_STAGES = actions_module.PROMOTABLE_STAGES

ROW_OUTCOME_HEADER = "X-Row-Outcome"
"""Names why a response removes its row ("rejected", "waitlisted", "applied",
"flagged"). /static/row_fade.js tints the row for that outcome and delays the
swap so it fades out first (#1219). Only success paths set it; idempotent
no-ops and errors keep the instant removal."""


def _row_leaves(outcome: str) -> HTMLResponse:
    return HTMLResponse("", headers={ROW_OUTCOME_HEADER: outcome})


def _to_queued_job(fingerprint: str) -> HTMLResponse:
    """The prep waits in line (#1523): send the user to the job page, which shows its place."""
    prep_queue_worker.wake()
    return HTMLResponse("", headers={"HX-Redirect": job_page_url(fingerprint)})


def _refusal_error(result: actions_module.ActionResult) -> HTTPException | None:
    """The board's error for a gate function's refusal, or ``None`` when it did not refuse.

    404 for an unknown fingerprint, 402 with the amounts for the spend ceiling,
    the free-mode 409 for a free-mode refusal, and a 409 with its sentence while an
    interview-prep run of the job goes. The 409 stage detail differs per
    route, so each route maps that itself.
    """
    if result.outcome == "not_found":
        return HTTPException(status_code=404, detail="Job not found")
    if result.outcome == "spend_ceiling":
        assert result.spend is not None
        return HTTPException(
            status_code=402,
            detail=(
                f"Monthly LLM spend ceiling reached: ${result.spend.current_sum_usd:.2f} / "
                f"${result.spend.ceiling_usd:.2f}. Raise or disable the ceiling in /settings/."
            ),
        )
    if result.outcome == "free_refused":
        assert result.sentence is not None
        return free_mode_refusal(result.sentence)
    if result.outcome == "interview_running":
        # The row shows nothing of this run, so the toast says it (#1614).
        return HTTPException(status_code=409, detail=NOTICES["interview_running"], headers={TOAST_DETAIL_HEADER: "1"})
    return None


# prep and regenerate refuse a job at or after applied (#1401); the detail is
# theirs alone, so the other routes keep their own 409 text.
# Both 409s below are approved user copy, so they carry TOAST_DETAIL_HEADER and the
# board toast shows the sentence instead of the generic failure text.
_APPLIED_ONWARD_DETAIL = "Not available after the job is marked applied"

# A stage action that finds the job no longer where the page said it was (a stale page or
# a direct POST). Sent with TOAST_DETAIL_HEADER, so the toast shows this sentence.
WRONG_STAGE_TOAST = "This job has changed since the page loaded. Reload the page to see what you can do now."

# What a refused Regenerate says, sent the same way. The sentences are the job page's own.
_REGENERATE_REFUSALS = {
    **{
        outcome: NOTICES[outcome]
        for outcome in (
            "sent_kept",
            "redo_no_posting",
            "redo_research_no_posting",
            "redo_unreadable",
            "redo_interview_files",
            "prep_running",
        )
    },
    "redo_changed": WRONG_STAGE_TOAST,
}


def _raise_for(
    result: actions_module.ActionResult,
    *,
    wrong_stage: str | None = None,
    prep_running: str | None = None,
    undo_expired: str | None = None,
    toast: tuple[str, ...] = (),
) -> None:
    """Raise the board's error for a transition gate function's refusal; return on any other outcome.

    ``not_found`` is the 404 "Job not found". ``wrong_stage``, ``prep_running`` and
    ``undo_expired`` are the 409s, each with the detail the route has always sent.
    ``toast`` names the outcomes whose 409 detail is approved user copy: those carry
    ``TOAST_DETAIL_HEADER``, so the board's toast shows the sentence.
    ``already`` and ``done`` return: the route decides what an idempotent hit answers.
    """
    if result.outcome == "not_found":
        raise HTTPException(status_code=404, detail="Job not found")
    details = {"wrong_stage": wrong_stage, "prep_running": prep_running, "undo_expired": undo_expired}
    if result.outcome in details:
        detail = details[result.outcome]
        if detail is None:
            raise RuntimeError(f"the route maps no 409 detail for {result.outcome}")
        headers = {TOAST_DETAIL_HEADER: "1"} if result.outcome in toast else None
        raise HTTPException(status_code=409, detail=detail, headers=headers)


_DASHBOARD_ROW_SQL = (
    "SELECT fingerprint, title, company, location, remote_status, known_contacts, "
    "comp_estimate, ai_notes, relevance_score, fit_score, probability_score, "
    "interview_likelihood, stage, created_at, stage_updated, url, prep_folder_path, "
    f"{running_prep_sql('jobs.id')} AS prep_running "
    "FROM jobs WHERE fingerprint=?"
)


def _fetch_dashboard_row(db: sqlite3.Connection, fingerprint: str) -> sqlite3.Row | None:
    return db.execute(_DASHBOARD_ROW_SQL, (fingerprint,)).fetchone()


def _persisted_columns(
    db: sqlite3.Connection, tab: str, specs: tuple[ColumnSpec, ...]
) -> tuple[tuple[ColumnSpec, ...], set[str]]:
    """Display-ordered specs and visible names from the tab's saved view.

    A re-rendered row must match the header the user is looking at, which
    the page rendered from the same persisted view (#1220). No saved
    ``cols`` falls back to the registry order and ``default_visible``.
    """
    parsed = parse_filter_params(specs, dict(parse_qsl(view_prefs.load(db, tab) or "")))
    visible = set(parsed.cols) if parsed.cols else {s.name for s in specs if s.default_visible}
    return ordered_specs(specs, parsed.cols), visible


def _render_current_dashboard_row(request: Request, db: sqlite3.Connection, fingerprint: str) -> HTMLResponse:
    """Re-read the dashboard row and render it (after a gate function ran)."""
    row = _fetch_dashboard_row(db, fingerprint)
    assert row is not None  # the gate function found it a moment ago
    return _render_dashboard_row(request, row, db)


def _render_dashboard_row(request: Request, row: sqlite3.Row, db: sqlite3.Connection) -> HTMLResponse:
    """Render a single dashboard row for HTMX outerHTML swap.

    Annotates the row with its company-history cell (#234) so the HTMX
    swap doesn't erase the history column until the next full-page reload.
    """
    templates = request.app.state.templates
    history_by_fp = build_history_by_fp([row], fetch_company_history(db))
    specs, visible = _persisted_columns(db, "dashboard", filter_registry.DASHBOARD_COLUMNS)
    return templates.TemplateResponse(
        request=request,
        name="_job_row.html",
        context={
            "specs": specs,
            "visible": visible,
            "row": row,
            "history_by_fp": history_by_fp,
            "tab": "dashboard",
            "materials_base_url": os.environ.get("FINDAJOB_MATERIALS_BASE_URL", ""),
        },
    )


_APPLIED_ROW_SQL = """
    SELECT j.fingerprint, j.title, j.company, j.stage, j.location, j.remote_status,
           j.known_contacts, j.comp_estimate, j.ai_notes, j.user_notes, j.created_at,
           j.url,
           al.applied_date,
           CAST((julianday('now') - julianday(al.applied_date)) AS INTEGER) AS days_since_applied,
           (SELECT SUM(cl.cost_usd) FROM cost_log cl
            WHERE cl.job_id = j.id AND cl.cost_usd IS NOT NULL) AS cost
    FROM jobs j
    LEFT JOIN (
      SELECT job_id, MIN(changed_at) AS applied_date
      FROM audit_log
      WHERE field_changed = 'stage' AND new_value IN ('applied','interview','offer')
      GROUP BY job_id
    ) al ON al.job_id = j.id
    WHERE j.fingerprint = ?
"""


def _fetch_applied_row(db: sqlite3.Connection, fingerprint: str) -> sqlite3.Row | None:
    return db.execute(_APPLIED_ROW_SQL, (fingerprint,)).fetchone()


def _render_applied_row(request: Request, row: sqlite3.Row, db: sqlite3.Connection) -> HTMLResponse:
    """Render a single Applied-tab row for HTMX outerHTML swap."""
    templates = request.app.state.templates
    specs, visible = _persisted_columns(db, "applied", filter_registry.APPLIED_COLUMNS)
    return templates.TemplateResponse(
        request=request,
        name="_job_row.html",
        context={
            "specs": specs,
            "visible": visible,
            "row": row,
            "tab": "applied",
            "materials_base_url": os.environ.get("FINDAJOB_MATERIALS_BASE_URL", ""),
        },
    )


_STAGE_LABELS = {
    "applied": "Applied",
    "interview": "Interviewing",
    "offer": "Offer",
    "withdrawn": "Withdrawn",
    "withdrawn_fallback": "Fallback",
    "not_selected": "Not Selected",
}


def _stage_change_toast_html(request: Request, new_stage: str, message: str | None = None) -> str:
    """Render the stage-change toast partial (#830) as a string for OOB swap.

    ``message`` replaces the default "Stage changed to …" text."""
    label = _STAGE_LABELS.get(new_stage, new_stage)
    templates = request.app.state.templates
    text = message if message is not None else f"Stage changed to {label}."
    return templates.get_template("board/_stage_change_toast.html").render({"message": text})


def _applied_row_with_stage_toast(
    request: Request,
    row: sqlite3.Row,
    new_stage: str,
    db: sqlite3.Connection,
    message: str | None = None,
) -> HTMLResponse:
    """Render the Applied-tab row plus an OOB stage-change toast (#830).

    Used by /interview and /offer where the row stays on the Applied tab
    after the transition — HTMX needs both the primary <tr> swap and the
    OOB toast in one response. HTMX strips OOB elements before applying
    the primary swap, so concatenation order doesn't matter.
    """
    row_html = bytes(_render_applied_row(request, row, db).body).decode()
    return HTMLResponse(row_html + _stage_change_toast_html(request, new_stage, message))


@router.post("/board/jobs/{fingerprint}/prep", response_class=HTMLResponse, dependencies=_HTMX)
def prep(
    fingerprint: str,
    request: Request,
    db: sqlite3.Connection = Depends(get_db),  # noqa: B008
) -> HTMLResponse:
    """Research it: Phase A through :func:`findajob.actions.request_prep` (gate order in its docstring)."""
    result = actions_module.request_prep(db, fingerprint)
    error = _refusal_error(result)
    if error is not None:
        raise error
    if result.outcome == "wrong_stage":
        # Applied onward keeps its own sentence; any other stage is a stale page.
        detail = _APPLIED_ONWARD_DETAIL if result.stage in actions_module.APPLIED_ONWARD_STAGES else WRONG_STAGE_TOAST
        raise HTTPException(status_code=409, detail=detail, headers={TOAST_DETAIL_HEADER: "1"})
    if result.outcome == "queued":
        return _to_queued_job(fingerprint)
    # done, already (in flight or prepped), lost_race or prep_running (a run owns the job): the current row.
    return _render_current_dashboard_row(request, db, fingerprint)


@router.post("/board/jobs/{fingerprint}/regenerate", response_class=HTMLResponse, dependencies=_HTMX)
def regenerate(
    fingerprint: str,
    request: Request,
    db: sqlite3.Connection = Depends(get_db),  # noqa: B008
    agreed: str = Form(""),
) -> HTMLResponse:
    """Redo the job's prep: from scratch when it has drafts, the research only when it has none (#1584).

    The refusals (402, 409) come before the 404, as they always did here
    (``refusals_first=True``); see :func:`findajob.actions.request_regenerate`.
    Every refusal of the Redo itself is a 409 with its sentence (:data:`_REGENERATE_REFUSALS`).
    ``agreed`` is what the confirm said (:func:`~findajob.web.routes.materials.agreed_redo`).
    """
    result = actions_module.request_regenerate(db, fingerprint, agreed=agreed_redo(agreed), refusals_first=True)
    error = _refusal_error(result)
    if error is not None:
        raise error
    if result.outcome == "wrong_stage":
        raise HTTPException(status_code=409, detail=_APPLIED_ONWARD_DETAIL, headers={TOAST_DETAIL_HEADER: "1"})
    if result.outcome in _REGENERATE_REFUSALS:
        detail = _REGENERATE_REFUSALS[result.outcome]
        raise HTTPException(status_code=409, detail=detail, headers={TOAST_DETAIL_HEADER: "1"})
    if result.outcome == "queued":
        return _to_queued_job(fingerprint)
    # done, already (a live run), or lost_race (a concurrent claim): the current row.
    return _render_current_dashboard_row(request, db, fingerprint)


@router.get("/board/jobs/{fingerprint}/regenerate/confirm", response_class=HTMLResponse)
def regenerate_confirm(
    fingerprint: str,
    request: Request,
    db: sqlite3.Connection = Depends(get_db),  # noqa: B008
) -> HTMLResponse:
    """Render the regenerate confirm modal into the row's status cell.

    Triggered by the Dashboard dropdown's Regenerate option (#700). Confirm
    posts to /regenerate; Cancel restores the status cell via /regenerate/cell.
    Returns 404 for unknown fingerprint, 409 for stages other than
    materials_drafted and prep_in_progress. The cell hides Regenerate while a prep
    run owns the job, and the confirm POST is refused then.

    With the drafts ready the text says what the confirm would do now (#1584), and the confirm sends that
    along, so a folder that changes meanwhile cannot make it do more. A job without drafts whose
    Redo would be refused gets that 409 here, with nothing to confirm. This is one job on a click, so
    the folder read costs the list nothing.
    """
    row = db.execute(
        "SELECT id, fingerprint, stage, synthetic, prep_folder_path FROM jobs WHERE fingerprint=?",
        (fingerprint,),
    ).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="Job not found")
    if row["stage"] not in ("materials_drafted", "prep_in_progress"):
        raise HTTPException(
            status_code=409,
            detail="Regenerate is only valid for prep_in_progress or materials_drafted",
        )
    scope = actions_module.redo_scope(row) if row["stage"] == "materials_drafted" else "all"
    if scope in ("interview_files", "unreadable"):
        detail = _REGENERATE_REFUSALS[f"redo_{scope}"]
        raise HTTPException(status_code=409, detail=detail, headers={TOAST_DETAIL_HEADER: "1"})

    # Pin on old_value='prep_in_progress' — handle_reactivate also writes a
    # ('waitlisted' → 'materials_drafted') audit row; without the old_value
    # filter, a reactivation timestamp would surface as "Last generated".
    last_prep_utc = db.execute(
        "SELECT MAX(changed_at) FROM audit_log "
        "WHERE job_id=? AND field_changed='stage' "
        "AND old_value='prep_in_progress' AND new_value='materials_drafted'",
        (row["id"],),
    ).fetchone()[0]

    context_lines: list[str] = []
    if last_prep_utc:
        local = local_zoneinfo()
        dt = datetime.fromisoformat(last_prep_utc).replace(tzinfo=UTC).astimezone(local)
        context_lines.append(f"Last generated: {dt.strftime('%Y-%m-%d %H:%M %Z')}")

    templates = request.app.state.templates
    return templates.TemplateResponse(
        request=request,
        name="board/_confirm_modal.html",
        context={
            "copy": CONFIRM_REDO_RESEARCH
            if scope == "research"
            else (
                "Regenerating will delete your tailored materials for this job "
                "(resume, cover letter, recruiter critique, outreach drafts). Continue?"
            ),
            "context_lines": context_lines,
            "confirm_url": f"/board/jobs/{fingerprint}/regenerate",
            "confirm_target": "closest tr",
            "confirm_vals": {"agreed": "research"} if scope == "research" else None,
            "cancel_url": f"/board/jobs/{fingerprint}/regenerate/cell",
            "modal_id": fingerprint,
        },
    )


@router.get("/board/jobs/{fingerprint}/regenerate/cell", response_class=HTMLResponse)
def regenerate_cell(
    fingerprint: str,
    request: Request,
    db: sqlite3.Connection = Depends(get_db),  # noqa: B008
) -> HTMLResponse:
    """Re-render the Dashboard status cell — Cancel-restoration endpoint for
    the regenerate confirm modal (#700). Returns 404 for unknown fingerprint."""
    row = _fetch_dashboard_row(db, fingerprint)
    if row is None:
        raise HTTPException(status_code=404, detail="Job not found")
    templates = request.app.state.templates
    return templates.TemplateResponse(
        request=request,
        name="board/_status_cell.html",
        context={"row": row, "tab": "dashboard"},
    )


@router.post("/board/jobs/{fingerprint}/continue-prep", response_class=HTMLResponse, dependencies=_HTMX)
def continue_prep(
    fingerprint: str,
    request: Request,
    db: sqlite3.Connection = Depends(get_db),  # noqa: B008
) -> HTMLResponse:
    """Promote a briefing_ready job into the Phase B subprocess (#691).

    The briefing-first gate's "continue" half: the operator has read the Phase A
    briefing and decided to spend the Phase B budget. The gates live in
    :func:`findajob.actions.request_continue_prep`. This route keeps its own
    order (``refusals_first=True``): 402 (spend ceiling) -> 409 (free mode) ->
    404 -> idempotent on already-advanced rows -> 409 (a prep run of the job is
    still going; the job page's sentence, shown as a toast) -> 409 (stage). When
    every slot is taken the job waits in line and the user goes to its page.

    The stage change (``briefing_ready -> prep_in_progress``) happens BEFORE the
    subprocess spawn, so the watchdog and the concurrency cap see a consistent
    in-flight state. A Phase B failure resets to ``briefing_ready`` and keeps the
    prep folder, so the operator can retry without re-paying Phase A.
    """
    result = actions_module.request_continue_prep(db, fingerprint, refusals_first=True)
    error = _refusal_error(result)
    if error is not None:
        raise error
    if result.outcome == "wrong_stage":
        raise HTTPException(
            status_code=409,
            detail="Continue-prep only valid for jobs at stage='briefing_ready'",
        )
    if result.outcome == "prep_running":
        raise HTTPException(status_code=409, detail=NOTICES["prep_running"], headers={TOAST_DETAIL_HEADER: "1"})
    if result.outcome == "queued":
        return _to_queued_job(fingerprint)
    # done, already (in flight or finished), or lost_race: the current row.
    return _render_current_dashboard_row(request, db, fingerprint)


@router.post("/board/jobs/{fingerprint}/apply", response_class=HTMLResponse, dependencies=_HTMX)
def apply(
    fingerprint: str,
    request: Request,
    db: sqlite3.Connection = Depends(get_db),  # noqa: B008
) -> HTMLResponse:
    """Move job to the Applied tab. Response body is the undo toast partial
    (#699 F3) carrying an out-of-band swap into #undo-toast — HTMX strips the
    OOB element from the response before doing the primary swap into the row,
    so the row is removed *and* the toast appears in the same request.

    Idempotency: re-clicking on an already-applied row returns empty (no toast)
    — the 30s window has either already passed or is being handled by an
    earlier in-flight toast."""
    result = actions_module.request_apply(db, fingerprint)
    _raise_for(
        result,
        wrong_stage=WRONG_STAGE_TOAST,
        prep_running=NOTICES["prep_running"],
        toast=("wrong_stage", "prep_running"),
    )
    if result.outcome == "already":
        return HTMLResponse("")

    templates = request.app.state.templates
    response = templates.TemplateResponse(
        request=request,
        name="board/_undo_toast.html",
        context={"fingerprint": fingerprint},
    )
    response.headers[ROW_OUTCOME_HEADER] = "applied"
    return response


@router.post("/board/jobs/{fingerprint}/un-apply", response_class=HTMLResponse, dependencies=_HTMX)
def un_apply(
    fingerprint: str,
    request: Request,  # noqa: ARG001
    db: sqlite3.Connection = Depends(get_db),  # noqa: B008
) -> HTMLResponse:
    """Reverse a recent /apply within the 30-second undo window (#699 F3).

    Gates:
      - 404 if fingerprint unknown
      - 409 if stage != 'applied' (the dropdown surface is no longer applicable)
      - 409 if no audit_log row '… → applied' within the last 30 seconds
        (the undo window has expired)

    On success, returns empty body — HTMX's outerHTML swap of the toast cell
    with empty content removes it from the DOM. The row reappears on the
    Dashboard at the next page load (not auto-inserted)."""
    result = actions_module.request_un_apply(db, fingerprint)
    _raise_for(result, wrong_stage="Job is not at stage='applied'", undo_expired="Undo window expired")
    return HTMLResponse("")


# The board toast has no button, so it says where to go when the company was never researched (#1585).
_OPEN_THE_JOB = "Open the job to go on."


@router.post("/board/jobs/{fingerprint}/interview", response_class=HTMLResponse, dependencies=_HTMX)
def interview(
    fingerprint: str,
    request: Request,
    db: sqlite3.Connection = Depends(get_db),  # noqa: B008
) -> HTMLResponse:
    # A used-up budget is a 402 only on a job already at Interviewing; otherwise the stage is recorded (#1612).
    result = actions_module.request_interview(db, fingerprint)
    error = _refusal_error(result)
    if error is not None:
        raise error
    _raise_for(
        result,
        wrong_stage=WRONG_STAGE_TOAST,
        prep_running=NOTICES["prep_running"],
        toast=("wrong_stage", "prep_running"),
    )
    # A free-mode refusal (a daily-limit pause, or a step with no free model) stops only the
    # interview-prep launch: the stage change is a record, not LLM work. The toast says why.
    # Re-clicking "Interviewing" regenerates the interview-prep artifact,
    # unless a run is already in flight (#1171); the toast then says so.
    refused: str | None = None
    message: str | None = None
    if result.launch_note == "free_refused":
        refused = result.sentence
    elif result.launch_note == "posting_missing":
        sentence = result.sentence or ""
        message = INTERVIEW_MARKED + sentence if result.stage_changed else sentence
    elif result.launch_note == "no_research":
        # For this and the next, ``sentence`` already starts with "Marked as interviewing. " when the stage moved.
        message = f"{result.sentence} {_OPEN_THE_JOB}"
    elif result.launch_note in ("folder_unreadable", "over_budget"):
        message = result.sentence
    elif result.launch_note == "already_running":
        refused = "Interview prep is already running; no new run started."
    if refused is not None:
        message = f"Stage changed to Interviewing. {refused}" if result.stage_changed else refused
    updated = _fetch_applied_row(db, fingerprint)
    assert updated is not None
    return _applied_row_with_stage_toast(request, updated, "interview", db, message)


@router.post("/board/jobs/{fingerprint}/offer", response_class=HTMLResponse, dependencies=_HTMX)
def offer(
    fingerprint: str,
    request: Request,
    db: sqlite3.Connection = Depends(get_db),  # noqa: B008
) -> HTMLResponse:
    _raise_for(
        actions_module.request_offer(db, fingerprint),
        wrong_stage=WRONG_STAGE_TOAST,
        prep_running=NOTICES["prep_running"],
        toast=("wrong_stage", "prep_running"),
    )
    updated = _fetch_applied_row(db, fingerprint)
    assert updated is not None
    return _applied_row_with_stage_toast(request, updated, "offer", db)


@router.post("/board/jobs/{fingerprint}/un-interview", response_class=HTMLResponse, dependencies=_HTMX)
def un_interview(
    fingerprint: str,
    request: Request,
    db: sqlite3.Connection = Depends(get_db),  # noqa: B008
) -> HTMLResponse:
    """Reverse an interview stage transition. Restores the prior stage from
    audit_log (fallback 'applied'). Row stays on Applied tab with updated
    dropdown; OOB stage-change toast names the restored stage (#830)."""
    result = actions_module.request_un_interview(db, fingerprint)
    _raise_for(result, wrong_stage="Only interview-stage jobs can be un-interviewed")
    assert result.stage is not None
    updated = _fetch_applied_row(db, fingerprint)
    assert updated is not None
    return _applied_row_with_stage_toast(request, updated, result.stage, db)


@router.post("/board/jobs/{fingerprint}/withdraw", response_class=HTMLResponse, dependencies=_HTMX)
def withdraw(
    fingerprint: str,
    request: Request,
    db: sqlite3.Connection = Depends(get_db),  # noqa: B008
) -> HTMLResponse:
    """Withdraw from the application. Row drops off Applied; OOB stage-change
    toast confirms the transition (#830)."""
    result = actions_module.request_withdraw(db, fingerprint)
    _raise_for(
        result,
        wrong_stage=WRONG_STAGE_TOAST,
        prep_running=NOTICES["prep_running"],
        toast=("wrong_stage", "prep_running"),
    )
    if result.outcome == "already":
        return HTMLResponse("")
    return HTMLResponse(_stage_change_toast_html(request, "withdrawn"))


@router.post("/board/jobs/{fingerprint}/waitlist", response_class=HTMLResponse, dependencies=_HTMX)
def waitlist(
    fingerprint: str,
    request: Request,  # noqa: ARG001
    db: sqlite3.Connection = Depends(get_db),  # noqa: B008
) -> HTMLResponse:
    """Defer a job to the Waitlist tab. Returns empty — row leaves the source tab."""
    result = actions_module.request_waitlist(db, fingerprint)
    _raise_for(
        result,
        wrong_stage=WRONG_STAGE_TOAST,
        prep_running=NOTICES["prep_running"],
        toast=("wrong_stage", "prep_running"),
    )
    if result.outcome == "already":
        return HTMLResponse("")
    return _row_leaves("waitlisted")


@router.post("/board/jobs/{fingerprint}/reactivate", response_class=HTMLResponse, dependencies=_HTMX)
def reactivate(
    fingerprint: str,
    request: Request,  # noqa: ARG001
    db: sqlite3.Connection = Depends(get_db),  # noqa: B008
) -> HTMLResponse:
    """Restore a waitlisted job to scored or materials_drafted."""
    _raise_for(actions_module.request_reactivate(db, fingerprint), wrong_stage="Job is not waitlisted")
    return HTMLResponse("")


@router.post("/board/jobs/{fingerprint}/reactivate-and-prep", response_class=HTMLResponse, dependencies=_HTMX)
def reactivate_and_prep(
    fingerprint: str,
    request: Request,  # noqa: ARG001
    db: sqlite3.Connection = Depends(get_db),  # noqa: B008
) -> HTMLResponse:
    """Collapse the two-step waitlist -> reactivate -> prep flow (#702 G9).

    Gates, in :func:`findajob.actions.request_reactivate_and_prep`: 404 ->
    idempotent success on an already-advanced row -> 409 -> 402 (spend ceiling)
    -> 409 (free mode). A tripped gate leaves the row at ``stage='waitlisted'``,
    and so does waiting in line, which sends the user to the job page.
    """
    result = actions_module.request_reactivate_and_prep(db, fingerprint)
    error = _refusal_error(result)
    if error is not None:
        raise error
    if result.outcome == "wrong_stage":
        raise HTTPException(status_code=409, detail="Job is not waitlisted")
    if result.outcome == "queued":
        return _to_queued_job(fingerprint)
    if result.outcome == "done":
        return _row_leaves("flagged")
    if result.outcome == "prep_running":
        return HTMLResponse("")
    # already (in flight or prepped) or lost_race (a concurrent claim): idempotent no-op.
    return HTMLResponse("")


@router.post("/board/jobs/{fingerprint}/promote", response_class=HTMLResponse, dependencies=_HTMX)
def promote(
    fingerprint: str,
    request: Request,  # noqa: ARG001
    db: sqlite3.Connection = Depends(get_db),  # noqa: B008
) -> HTMLResponse:
    """Promote a job onto the Dashboard with relevance_score=7.

    Two surfaces invoke this:
    - Review tab: rows at stage='manual_review' (raises score, keeps stage)
    - Archive tab: rows at stage='scored' with score<7 (bumps score to 7
      so the row appears on the Dashboard's score>=7 filter).
    """
    _raise_for(
        actions_module.request_promote(db, fingerprint),
        wrong_stage="Job is not promotable from its current stage",
        prep_running=NOTICES["prep_running"],
        toast=("prep_running",),
    )
    return HTMLResponse("")


@router.post("/board/jobs/{fingerprint}/un-reject", response_class=HTMLResponse, dependencies=_HTMX)
def un_reject(
    fingerprint: str,
    request: Request,  # noqa: ARG001
    db: sqlite3.Connection = Depends(get_db),  # noqa: B008
) -> HTMLResponse:
    """Reverse a user rejection of a job — clears the feedback_log row,
    restores stage='scored', moves the prep folder out of _rejected/, sets
    relevance_score=8. Only valid for stage='rejected' (user rejection);
    rows at stage='not_selected' (company rejection) cannot be revived
    this way and return 409.
    """
    _raise_for(
        actions_module.request_un_reject(db, fingerprint),
        wrong_stage="Only user-rejected jobs can be un-rejected",
        prep_running=NOTICES["prep_running"],
        toast=("prep_running",),
    )
    return HTMLResponse("")


def _fetch_un_reject_job_with_date(db: sqlite3.Connection, fingerprint: str) -> sqlite3.Row | None:
    """The un-reject confirm row: the job's rejected fields plus the rejection date from audit_log.

    Mirrors the LEFT JOIN subquery from _rejected_source() in board.py so the
    confirm-modal context can show 'rejected on YYYY-MM-DD'. Indexed by j.id;
    the GROUP BY + MAX(changed_at) handles re-reject sequences.
    """
    return db.execute(
        "SELECT j.id, j.fingerprint, j.title, j.company, j.url, j.stage, "
        "       j.reject_reason, j.synthetic, al.rejected_date "
        "FROM jobs j "
        "LEFT JOIN ( "
        "  SELECT job_id, MAX(changed_at) AS rejected_date "
        "  FROM audit_log "
        "  WHERE field_changed='stage' AND new_value IN ('rejected','not_selected') "
        "  GROUP BY job_id "
        ") al ON al.job_id = j.id "
        "WHERE j.fingerprint=?",
        (fingerprint,),
    ).fetchone()


@router.get("/board/jobs/{fingerprint}/un-reject/confirm", response_class=HTMLResponse)
def un_reject_confirm(
    fingerprint: str,
    request: Request,
    db: sqlite3.Connection = Depends(get_db),  # noqa: B008
) -> HTMLResponse:
    """Render the un-reject confirm modal into the row's un-reject cell.

    Only valid for stage='rejected'. Returns 404 on unknown fingerprint and
    409 on any other stage (not_selected, scored, applied, etc.).
    """
    job = _fetch_un_reject_job_with_date(db, fingerprint)
    if job is None:
        raise HTTPException(status_code=404, detail="Job not found")
    if job["stage"] != "rejected":
        raise HTTPException(status_code=409, detail="Only user-rejected jobs can be un-rejected")

    context_lines = []
    if job["rejected_date"]:
        context_lines.append(f"Rejected: {job['rejected_date']}")
    if job["reject_reason"]:
        context_lines.append(f"Reason: {job['reject_reason']}")

    templates = request.app.state.templates
    return templates.TemplateResponse(
        request=request,
        name="board/_confirm_modal.html",
        context={
            "copy": "Undo this rejection? findajob will stop learning from it.",
            "context_lines": context_lines,
            "confirm_url": f"/board/jobs/{fingerprint}/un-reject",
            "confirm_target": "closest tr",
            "cancel_url": f"/board/jobs/{fingerprint}/un-reject/cell",
            "modal_id": fingerprint,
        },
    )


@router.get("/board/jobs/{fingerprint}/un-reject/cell", response_class=HTMLResponse)
def un_reject_cell(
    fingerprint: str,
    request: Request,
    db: sqlite3.Connection = Depends(get_db),  # noqa: B008
) -> HTMLResponse:
    """Render the un-reject button cell — the Cancel-restoration endpoint
    for the confirm modal swap. Returns 404 on unknown fingerprint; cells
    on non-rejected rows render the inert dash (no 409)."""
    row = db.execute(
        "SELECT fingerprint, stage, title FROM jobs WHERE fingerprint=?",
        (fingerprint,),
    ).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="Job not found")
    templates = request.app.state.templates
    return templates.TemplateResponse(
        request=request,
        name="board/_unreject_cell.html",
        context={"row": row},
    )


@router.post("/board/jobs/{fingerprint}/change-reject-reason", response_class=HTMLResponse, dependencies=_HTMX)
def change_reject_reason(
    fingerprint: str,
    request: Request,
    reason: str = Form(""),
    db: sqlite3.Connection = Depends(get_db),  # noqa: B008
) -> HTMLResponse:
    """Update jobs.reject_reason in place and keep feedback_log in step (#1337).
    No folder move. Writes audit_log so the change is durable in history.

    Matches /reject's no-validation convention — any non-empty string is
    accepted; blank defaults to 'Other'. Returns the re-rendered cell.
    """
    _raise_for(
        actions_module.request_change_reject_reason(db, fingerprint, reason),
        wrong_stage="Only user-rejected jobs can have their reason changed",
    )

    updated = db.execute(
        "SELECT fingerprint, stage, reject_reason FROM jobs WHERE fingerprint=?",
        (fingerprint,),
    ).fetchone()
    templates = request.app.state.templates
    return templates.TemplateResponse(
        request=request,
        name="board/_change_reject_reason_cell.html",
        context={"row": updated},
    )


@router.post("/board/jobs/{fingerprint}/reject", response_class=HTMLResponse, dependencies=_HTMX)
def reject(
    fingerprint: str,
    request: Request,  # noqa: ARG001
    reason: str = Form(""),
    db: sqlite3.Connection = Depends(get_db),  # noqa: B008
) -> HTMLResponse:
    """Reject a job. Writes feedback_log, moves prep folder to _rejected/, fires
    notify_waitlist_resurface. Returns empty — row drops off its source tab."""
    result = actions_module.request_reject(db, fingerprint, reason)
    _raise_for(
        result,
        wrong_stage=WRONG_STAGE_TOAST,
        prep_running=NOTICES["prep_running"],
        toast=("wrong_stage", "prep_running"),
    )
    if result.outcome == "already":
        return HTMLResponse("")
    return _row_leaves("rejected")


@router.post("/board/jobs/{fingerprint}/not-selected", response_class=HTMLResponse, dependencies=_HTMX)
def not_selected(
    fingerprint: str,
    request: Request,
    reason: str = Form(""),
    db: sqlite3.Connection = Depends(get_db),  # noqa: B008
) -> HTMLResponse:
    """Mark that the company rejected the application. Drops a marker file in
    the existing _applied/ folder. Never writes feedback_log; the shadow loop
    reads a company rejection only through ``findajob.outcomes`` (#1338).
    Fires notify_waitlist_resurface.
    Row drops off the source tab; OOB stage-change toast confirms (#830)."""
    result = actions_module.request_not_selected(db, fingerprint, reason)
    _raise_for(result, wrong_stage="Not Selected only valid for applied/interview/offer stages")
    if result.outcome == "already":
        return HTMLResponse("")
    return HTMLResponse(_stage_change_toast_html(request, "not_selected"))


@router.post("/board/jobs/{fingerprint}/un-not-selected", response_class=HTMLResponse, dependencies=_HTMX)
def un_not_selected(
    fingerprint: str,
    request: Request,
    db: sqlite3.Connection = Depends(get_db),  # noqa: B008
) -> HTMLResponse:
    """Reverse a company-not-selected stage. Restores the prior stage from
    audit_log (fallback 'applied'), deletes NOT_SELECTED_*.txt markers from
    the job's _applied/ folder. Row drops off Not Selected tab; OOB
    stage-change toast names the restored stage (#830).
    """
    result = actions_module.request_un_not_selected(db, fingerprint)
    _raise_for(result, wrong_stage="Only not_selected jobs can be un-not-selected")
    assert result.stage is not None
    return HTMLResponse(_stage_change_toast_html(request, result.stage))


@router.post("/board/jobs/{fingerprint}/change-not-selected-reason", response_class=HTMLResponse, dependencies=_HTMX)
def change_not_selected_reason(
    fingerprint: str,
    request: Request,
    reason: str = Form(""),
    db: sqlite3.Connection = Depends(get_db),  # noqa: B008
) -> HTMLResponse:
    """Update jobs.reject_reason for a not_selected row. Mirrors
    change-reject-reason from #697: no validation, blank defaults to 'Other',
    writes audit_log with changed_by='user'."""
    _raise_for(
        actions_module.request_change_not_selected_reason(db, fingerprint, reason),
        wrong_stage="Only not_selected jobs can have their reason changed via this route",
    )

    updated = db.execute(
        "SELECT fingerprint, stage, reject_reason FROM jobs WHERE fingerprint=?",
        (fingerprint,),
    ).fetchone()
    templates = request.app.state.templates
    return templates.TemplateResponse(
        request=request,
        name="board/_change_not_selected_reason_cell.html",
        context={"row": updated},
    )


@router.post("/board/jobs/{fingerprint}/notes", response_class=HTMLResponse, dependencies=_HTMX)
def notes(
    fingerprint: str,
    request: Request,
    notes: str = Form(""),
    event_type: str = Form(""),
    db: sqlite3.Connection = Depends(get_db),  # noqa: B008
) -> HTMLResponse:
    """Write free-text user notes. Tab-agnostic — fires from any board tab
    where the user_notes column is visible.

    The handler always overwrites jobs.user_notes (live experience preserved
    on both blur and keyup-debounce triggers). A row is appended to
    notes_history ONLY when event_type == 'blur' — keyup writes would flood
    the table with mid-edit keystrokes. The event_type form param is
    injected client-side by hx-on::config-request reading event.type from
    the DOM event; HTMX request headers don't carry event type.
    """
    if actions_module.save_notes(db, fingerprint, notes, history=event_type == "blur") == "not_found":
        raise HTTPException(status_code=404, detail="Job not found")
    updated = db.execute(
        "SELECT fingerprint, user_notes FROM jobs WHERE fingerprint=?",
        (fingerprint,),
    ).fetchone()
    assert updated is not None
    templates = request.app.state.templates
    return templates.TemplateResponse(
        request=request,
        name="board/_notes_cell.html",
        context={"row": updated},
    )


@router.get("/board/jobs/{fingerprint}/notes/history", response_class=HTMLResponse)
def notes_history(
    fingerprint: str,
    request: Request,
    db: sqlite3.Connection = Depends(get_db),  # noqa: B008
) -> HTMLResponse:
    """Render the notes_history disclosure fragment for one job.

    Lazy-loaded on <details> first-open via hx-trigger="toggle once". Local-tz
    rendering happens server-side; the template stays Jinja-pure.
    """
    job = db.execute("SELECT id FROM jobs WHERE fingerprint=?", (fingerprint,)).fetchone()
    if job is None:
        raise HTTPException(status_code=404, detail="Job not found")
    raw_rows = db.execute(
        "SELECT notes, updated_at FROM notes_history WHERE job_id=? ORDER BY updated_at DESC, id DESC",
        (job["id"],),
    ).fetchall()

    local = local_zoneinfo()
    rows = []
    for r in raw_rows:
        # updated_at is stored as 'YYYY-MM-DD HH:MM:SS' (naive UTC, sqlite datetime())
        dt = datetime.fromisoformat(r["updated_at"]).replace(tzinfo=UTC).astimezone(local)
        rows.append(
            {
                "notes": r["notes"],
                "updated_at_local": dt.strftime("%Y-%m-%d %H:%M %Z"),
            }
        )

    templates = request.app.state.templates
    return templates.TemplateResponse(
        request=request,
        name="board/_notes_history.html",
        context={"rows": rows},
    )


# ── Archive actions (#701) ─────────────────────────────────────────────────


@router.post("/board/jobs/{fingerprint}/un-withdraw", response_class=HTMLResponse, dependencies=_HTMX)
def un_withdraw(
    fingerprint: str,
    request: Request,
    db: sqlite3.Connection = Depends(get_db),  # noqa: B008
) -> HTMLResponse:
    """Reverse a withdraw stage transition. Restores prior stage from
    audit_log (fallback 'applied'). Row vanishes from Archive's
    withdraw-filter view; OOB stage-change toast names the restored
    stage (#830)."""
    result = actions_module.request_un_withdraw(db, fingerprint)
    _raise_for(result, wrong_stage="Only withdrawn jobs can be un-withdrawn")
    assert result.stage is not None
    return HTMLResponse(_stage_change_toast_html(request, result.stage))


@router.post("/board/jobs/{fingerprint}/withdraw-as-fallback", response_class=HTMLResponse, dependencies=_HTMX)
def withdraw_as_fallback(
    fingerprint: str,
    request: Request,
    db: sqlite3.Connection = Depends(get_db),  # noqa: B008
) -> HTMLResponse:
    """Withdraw from the application but mark as fallback-eligible.

    Entry point: Applied tab dropdown. Row leaves Applied; OOB stage-change
    toast confirms (#830). Fires notify_waitlist_resurface.
    """
    result = actions_module.request_withdraw_as_fallback(db, fingerprint)
    _raise_for(result, wrong_stage="Withdraw as Fallback only valid for applied/interview/offer stages")
    if result.outcome == "already":
        return HTMLResponse("")
    return HTMLResponse(_stage_change_toast_html(request, "withdrawn_fallback"))


@router.post("/board/jobs/{fingerprint}/mark-as-fallback", response_class=HTMLResponse, dependencies=_HTMX)
def mark_fallback(
    fingerprint: str,
    request: Request,  # noqa: ARG001
    db: sqlite3.Connection = Depends(get_db),  # noqa: B008
) -> HTMLResponse:
    """Convert an existing withdrawn row to fallback-eligible.

    Entry point: Archive tab. Row vanishes from Archive's withdrawn filter.
    """
    _raise_for(
        actions_module.request_mark_as_fallback(db, fingerprint),
        wrong_stage="Mark as Fallback only valid for withdrawn jobs",
    )
    return HTMLResponse("")


@router.post("/board/jobs/{fingerprint}/promote-from-fallback", response_class=HTMLResponse, dependencies=_HTMX)
def promote_fallback(
    fingerprint: str,
    request: Request,
    db: sqlite3.Connection = Depends(get_db),  # noqa: B008
) -> HTMLResponse:
    """Restore a fallback-eligible job to its prior stage.

    Entry point: Fallback tab. Row leaves the Fallback tab; OOB
    stage-change toast names the restored stage.
    """
    result = actions_module.request_promote_from_fallback(db, fingerprint)
    _raise_for(result, wrong_stage="Promote only valid for withdrawn_fallback jobs")
    assert result.stage is not None
    return HTMLResponse(_stage_change_toast_html(request, result.stage))


@router.get("/board/jobs/{fingerprint}/reattribute/modal", response_class=HTMLResponse)
def reattribute_modal(
    fingerprint: str,
    request: Request,
    db: sqlite3.Connection = Depends(get_db),  # noqa: B008
) -> HTMLResponse:
    """Render the reattribute modal partial for a not_selected Archive row.

    404 unknown, 409 if stage != 'not_selected' (reattribute only makes
    sense for company-rejected rows that may have been mis-attributed).
    """
    row = db.execute(
        "SELECT fingerprint, title, company, stage FROM jobs WHERE fingerprint=?",
        (fingerprint,),
    ).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="Job not found")
    if row["stage"] != "not_selected":
        raise HTTPException(status_code=409, detail="Reattribute is only valid for not_selected jobs")
    templates = request.app.state.templates
    return templates.TemplateResponse(
        request=request,
        name="board/_reattribute_modal.html",
        context={"row": row},
    )


@router.get("/board/jobs/{fingerprint}/archive-actions-cell", response_class=HTMLResponse)
def archive_actions_cell(
    fingerprint: str,
    request: Request,
    db: sqlite3.Connection = Depends(get_db),  # noqa: B008
) -> HTMLResponse:
    """Cancel-restore endpoint for the reattribute modal. Renders the
    original 4-stage actions cell for the row.
    """
    row = db.execute(
        "SELECT fingerprint, stage FROM jobs WHERE fingerprint=?",
        (fingerprint,),
    ).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="Job not found")
    templates = request.app.state.templates
    return templates.TemplateResponse(
        request=request,
        name="board/_archive_actions_cell.html",
        context={"row": row},
    )


@router.get("/board/jobs/search", response_class=HTMLResponse)
def jobs_search(
    request: Request,
    search: str = Query(default=""),
    exclude: str = Query(default=""),
    db: sqlite3.Connection = Depends(get_db),  # noqa: B008
) -> HTMLResponse:
    """Autocomplete search for the reattribute modal. Returns up to 10
    title/company LIKE matches in stages where re-attribution makes sense
    (applied, interview, offer, withdrawn, rejected, not_selected),
    excluding the current row's fingerprint.

    Returns empty rows list when query is blank (short-circuit).
    """
    q = (search or "").strip()
    if not q:
        templates = request.app.state.templates
        return templates.TemplateResponse(
            request=request,
            name="board/_reattribute_search_results.html",
            context={"rows": [], "query": ""},
        )
    rows = actions_module.reattribute_candidates(db, q, exclude)
    templates = request.app.state.templates
    return templates.TemplateResponse(
        request=request,
        name="board/_reattribute_search_results.html",
        context={"rows": rows, "query": q},
    )


@router.post("/board/jobs/{fingerprint}/reattribute-from-archive", response_class=HTMLResponse, dependencies=_HTMX)
def reattribute_from_archive(
    fingerprint: str,
    request: Request,  # noqa: ARG001
    target_fingerprint: str = Form(""),
    reason: str = Form(""),
    db: sqlite3.Connection = Depends(get_db),  # noqa: B008
) -> HTMLResponse:
    """Reattribute the rejection from the current not_selected row to a
    different job. Calls un_not_selected_job on current row (restores prior
    stage, queues marker-file deletions), then handle_not_selected on target
    with changed_by='archive_reattribute' (queues marker-file write).

    Both helpers share a ``deferred_fs`` list so source-restore + target-mark
    land atomically: DB writes accumulate, a single trailing ``db.commit()``
    persists them, then the queued filesystem ops execute in order. If
    either helper raises mid-call, neither DB writes nor filesystem changes
    have happened — the operator sees the error rather than a half-applied
    reattribution (#709, supersedes the ``commit=False`` shape from #707).

    Atomic: 404 on unknown source or target; 409 if source stage !=
    'not_selected' or if target_fingerprint missing/blank.
    """
    result = actions_module.request_reattribute(db, fingerprint, target_fingerprint, reason)
    if result.outcome == "bad_target":
        raise HTTPException(status_code=409, detail="target_fingerprint is required")
    if result.outcome == "not_found":
        raise HTTPException(
            status_code=404, detail="Source job not found" if result.missing == "source" else "Target job not found"
        )
    if result.outcome == "wrong_stage":
        raise HTTPException(status_code=409, detail="Reattribute source must be not_selected")
    return HTMLResponse("")


@router.post("/board/trigger-triage")
def trigger_triage(
    request: Request,
    next: str = Form(""),
    db: sqlite3.Connection = Depends(get_db),  # noqa: B008
) -> RedirectResponse:
    """Manually fire ``scripts/triage.py`` from the dashboard first-triage
    banner (#752). Delegates to the shared ``dispatch_cron`` (#650) so the
    launch path stays single-sourced with ``/tools/trigger-cron/triage``.
    Override ``redirect_url`` to preserve the banner's destination.

    With ``next=decide`` (Search now on the decide deck, #1402) every answer is a
    303 back to ``/decide/`` with no count, and a refusal becomes a fixed notice
    code (``_search_refusal_code``) instead of an error page. Any other ``next``
    keeps the banner's answers exactly.

    While the search is paused (#1467) nothing launches: decide gets the
    ``search_paused`` notice, and the banner path gets the dispatcher's refusal.
    """
    base_root = request.app.state.base_root
    if not wants_decide(next):
        return dispatch_cron(
            "triage",
            db,
            base_root,
            source="dashboard_banner",
            redirect_url="/board/dashboard?triage_launched=1",
        )
    if search_pause.is_paused(base_root):
        return RedirectResponse(decide_url(n=None, skip=(), error="search_paused"), status_code=303)
    try:
        dispatch_cron("triage", db, base_root, source="decide", redirect_url=DECIDE_PATH)
    except HTTPException as exc:
        return RedirectResponse(
            decide_url(n=None, skip=(), error=_search_refusal_code(exc, base_root)), status_code=303
        )
    return RedirectResponse(DECIDE_PATH, status_code=303)


def _search_refusal_code(exc: HTTPException, base_root: Path) -> str | None:
    """The decide deck's notice for a refused Search now (Open question 1, A).

    Calls no gate. It reads the refusal itself, and for a 409 re-reads the state that caused it.
    ``dispatch_cron`` checks the tile, then the pause, then a running search, then the budget, then
    free mode.

    - A ``SearchPausedRefusal`` (#1467): ``search_paused``, checked first, so a pause that began
      mid-request still reads as a pause.
    - 402, the budget used up: ``spend_ceiling``.
    - A 409 that carries ``TOAST_DETAIL_HEADER``: ``free_search``. Past the pause check above, only
      ``free_mode_refusal`` sets it on this path, so the refusal itself says free mode refused; the deck reads the live
      sentence. This comes before any re-read, so a state that changed after the refusal cannot
      turn it into another notice.
    - Any other 409: the tile turned off (``search_failed``) or a search already running (no
      code; the deck shows its searching line).
    - Anything else (the launch failing): ``search_failed``.
    """
    if isinstance(exc, SearchPausedRefusal):
        return "search_paused"
    if exc.status_code == 402:
        return "spend_ceiling"
    if exc.status_code == 409:
        if TOAST_DETAIL_HEADER in (exc.headers or {}):
            return "free_search"
        tile = CRON_TILES_BY_SLUG.get("triage")
        if tile is None or not tile.enabled:
            return "search_failed"
        if is_currently_running("triage", base_root):
            return None
    return "search_failed"
