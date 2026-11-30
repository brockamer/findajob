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
import shutil
import sqlite3
import subprocess
import sys
from collections.abc import Callable
from datetime import UTC, datetime
from urllib.parse import parse_qsl

from fastapi import APIRouter, Depends, Form, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from findajob.actions import (
    change_reject_reason as change_reject_reason_action,
)
from findajob.actions import (
    handle_not_selected,
    handle_reactivate,
    handle_rejection,
    handle_waitlist,
    handle_withdraw_as_fallback,
    mark_as_fallback,
    notify_waitlist_resurface,
    promote_from_fallback,
    promote_to_scored,
    resurface_briefing,
    snapshot_applied_md_files,
    un_apply_job,
    un_interview_job,
    un_not_selected_job,
    un_reject_job,
    un_withdraw_job,
)
from findajob.audit import log_event, write_audit
from findajob.background_tasks import (
    PREP_TASK_KINDS,
    TASK_ID_ENV_VAR,
    record_failed,
    record_start,
    record_start_if_idle,
)
from findajob.classification import is_synthetic_job
from findajob.llm.free_mode import launch_refusal
from findajob.paths import BASE, IMAGE_ROOT, resolve_prep_folder
from findajob.spend_ceiling import check_launch_gate
from findajob.timeutil import local_zoneinfo
from findajob.web import view_prefs
from findajob.web.company_history import build_history_by_fp, fetch_company_history
from findajob.web.cron_dispatch import dispatch_cron
from findajob.web.filters import ColumnSpec, ordered_specs, parse_filter_params
from findajob.web.filters import registry as filter_registry
from findajob.web.htmx_guard import require_htmx
from findajob.web.launch_refusal import free_mode_refusal
from findajob.web.routes.materials import get_db

router = APIRouter()
# HX-Request gate for the HTMX-only POST routes in this module; see
# findajob.web.htmx_guard and tests/test_web_htmx_guard.py.
_HTMX = [Depends(require_htmx)]

MAX_CONCURRENT_PREPS = 3
"""Upper bound on simultaneously-running prep subprocesses.

Keeps LLM-API spending bounded when the operator mass-flags a morning's worth
of jobs. When the cap is reached, /prep and /regenerate return 429; the
dashboard row stays actionable so the operator can retry in a few minutes.
"""

ROW_OUTCOME_HEADER = "X-Row-Outcome"
"""Names why a response removes its row ("rejected", "waitlisted", "applied",
"flagged"). /static/row_fade.js tints the row for that outcome and delays the
swap so it fades out first (#1219). Only success paths set it; idempotent
no-ops and errors keep the instant removal."""


def _row_leaves(outcome: str) -> HTMLResponse:
    return HTMLResponse("", headers={ROW_OUTCOME_HEADER: outcome})


def _prep_in_flight(db: sqlite3.Connection) -> int:
    return db.execute("SELECT COUNT(*) FROM jobs WHERE stage='prep_in_progress'").fetchone()[0]


def _prep_queue_full_response() -> HTMLResponse:
    return HTMLResponse(
        f"Prep queue full ({MAX_CONCURRENT_PREPS} in flight). Try again in a few minutes.",
        status_code=429,
    )


def _claim_prep_slot(
    db: sqlite3.Connection,
    job_id: str,
    *,
    from_stages: tuple[str, ...],
    audit_old_value: str,
    exclude: bool = False,
    changed_by: str | None = None,
) -> str:
    """Atomically claim a job for prep by flipping its stage to prep_in_progress.

    A single conditional ``UPDATE`` collapses the stage check, the concurrency-cap
    check, and the write into one statement, so a concurrent double-click or burst
    wins at most one slot (#957). The claim is the FIRST state mutation in every
    prep-launching handler — folder ops and subprocess launches run only for the
    ``"claimed"`` winner — which is why two simultaneous ``/prep`` POSTs can no
    longer both reach ``_launch_prep_subprocess``.

    ``from_stages`` is the set of stages a job may be claimed from. With
    ``exclude=False`` (default) the claim requires ``stage IN from_stages``
    (continue_prep: only ``briefing_ready``; reactivate_and_prep: only
    ``waitlisted``). With ``exclude=True`` it requires ``stage NOT IN from_stages``
    (prep / regenerate, which proceed from any non-idempotent stage).

    The cap predicate is byte-identical to :func:`_prep_in_flight`; the claimed job
    self-excludes because it is not yet ``prep_in_progress``, so ``< MAX`` holds the
    cap at exactly ``MAX_CONCURRENT_PREPS``.

    On a successful claim the stage audit row is written *inside the claim's
    transaction* (``audit_old_value`` → ``prep_in_progress``, attributed to
    ``changed_by``) and committed together with the ``UPDATE`` — so there is no
    window where the stage changed without its audit row (#958). This is
    concurrency-safe: the conditional ``UPDATE`` holds the RESERVED lock across the
    audit INSERT to the single commit, so a concurrent caller blocks on its own
    ``UPDATE`` until both land, then re-evaluates to 0 rows. Callers must therefore
    NOT write their own stage audit row — doing so would double it.

    Returns one of:
      ``"claimed"``       — this caller won; stage is now ``prep_in_progress`` and
                            its audit row is written.
      ``"queue_full"``    — claim missed and the concurrency cap is saturated.
      ``"invalid_stage"`` — claim missed because the stage was not claimable
                            (e.g. a concurrent caller already claimed it).

    The miss disambiguation re-reads the in-flight count purely to pick the right
    response (429 vs an idempotent row); the claim itself is authoritative, so a
    TOCTOU on that re-read is harmless.
    """
    op = "NOT IN" if exclude else "IN"
    placeholders = ",".join("?" * len(from_stages))
    now = datetime.now(UTC).isoformat()
    cur = db.execute(
        f"UPDATE jobs SET stage='prep_in_progress', stage_updated=?, updated_at=? "
        f"WHERE id=? AND stage {op} ({placeholders}) "
        f"AND (SELECT COUNT(*) FROM jobs WHERE stage='prep_in_progress') < ?",
        (now, now, job_id, *from_stages, MAX_CONCURRENT_PREPS),
    )
    if cur.rowcount == 1:
        # Fold the audit row into the claim's transaction (one commit) — see #958.
        write_audit(db, job_id, "stage", audit_old_value, "prep_in_progress", changed_by=changed_by, commit=False)
        db.commit()
        return "claimed"
    db.commit()  # release the (no-op) transaction before disambiguating
    if _prep_in_flight(db) >= MAX_CONCURRENT_PREPS:
        return "queue_full"
    return "invalid_stage"


def _launch_prep_subprocess(
    db: sqlite3.Connection,
    job: sqlite3.Row,
    *,
    kind: str = "prep",
    extra_args: tuple[str, ...] = (),
) -> int:
    """Insert a ``background_tasks`` row, then spawn prep_application.

    Returns the new task_id so a caller (e.g. status page) can poll.
    The subprocess reads ``FINDAJOB_BG_TASK_ID`` from env and writes
    back ``status='succeeded'``/``'failed'`` on exit. Watchdog reaps
    stuck rows after the kind-specific timeout in
    :data:`KIND_TIMEOUT_MINUTES`.

    ``kind`` and ``extra_args`` are how the Phase B route (#691)
    re-uses this launcher: ``kind='prep_phase_b'`` gives the watchdog
    a distinct row class to reap into ``briefing_ready`` (not
    ``scored``), and ``extra_args=('--phase=b',)`` tells the
    orchestrator to skip Phase A re-runs.
    """
    task_id = record_start(db, job_id=job["id"], kind=kind)
    try:
        proc = subprocess.Popen(
            [
                sys.executable,
                f"{IMAGE_ROOT}/scripts/prep_application.py",
                *extra_args,
                "--",
                job["company"],
                job["title"],
                job["url"],
                job["id"],
            ],
            start_new_session=True,
            env={**os.environ, TASK_ID_ENV_VAR: str(task_id)},
        )
    except Exception as e:
        record_failed(db, task_id, error_message=f"Popen failed: {e}")
        raise
    # Backfill the PID once we have it. Best-effort, and outside the Popen try:
    # the child is already running, so a failed backfill (a locked database)
    # must not mark its task failed. With the run token (#1319) that would make
    # the orchestrator refuse every one of its writes and strand the job.
    try:
        db.execute("UPDATE background_tasks SET pid=? WHERE id=?", (proc.pid, task_id))
        db.commit()
    except Exception as e:  # noqa: BLE001 — the pid is forensic and the watchdog's signal path only
        log_event("prep_pid_backfill_failed", job_id=job["id"], task_id=task_id, error=f"{type(e).__name__}: {e}")
    return task_id


def _launch_interview_prep_subprocess(db: sqlite3.Connection, job: sqlite3.Row) -> int | None:
    """Spawn the interview_prep generator unless one is already running.

    The in-flight gate lives here so every entry point shares it: the
    ``background_tasks`` row is inserted only when no ``running`` interview_prep
    row exists for the job (one atomic statement, #1171). Returns the new
    task_id, or ``None`` when a run is already in flight and nothing was
    launched — a re-click or double click is a no-op. The gate keys on the
    ``running`` row, not the process: a run whose process died keeps blocking
    until the watchdog reaps the row (30-minute ceiling, swept every 10
    minutes), and a run still alive past that ceiling no longer blocks. The row
    also provides the operator-visible status surface that the prior
    sentinel-file approach lacked."""
    task_id = record_start_if_idle(db, job_id=job["id"], kind="interview_prep")
    if task_id is None:
        log_event("interview_prep_already_running", job_id=job["id"])
        return None
    try:
        proc = subprocess.Popen(
            [
                sys.executable,
                f"{IMAGE_ROOT}/scripts/interview_prep.py",
                "--",
                job["company"],
                job["title"],
                job["id"],
            ],
            start_new_session=True,
            env={**os.environ, TASK_ID_ENV_VAR: str(task_id)},
        )
    except Exception as e:
        record_failed(db, task_id, error_message=f"Popen failed: {e}")
        raise
    # Backfill the PID once we have it. Best-effort, and outside the Popen try:
    # the child is already running, so a failed backfill must not mark its task
    # failed — that would reopen the in-flight gate while the run spends (#1171).
    try:
        db.execute("UPDATE background_tasks SET pid=? WHERE id=?", (proc.pid, task_id))
        db.commit()
    except Exception as e:  # noqa: BLE001 — the pid is forensic only
        log_event(
            "interview_prep_pid_backfill_failed", job_id=job["id"], task_id=task_id, error=f"{type(e).__name__}: {e}"
        )
    return task_id


_DASHBOARD_ROW_SQL = (
    "SELECT fingerprint, title, company, location, remote_status, known_contacts, "
    "comp_estimate, ai_notes, relevance_score, fit_score, probability_score, "
    "interview_likelihood, stage, created_at, stage_updated, url, prep_folder_path "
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


def _transition_stage(
    db: sqlite3.Connection,
    job: sqlite3.Row,
    new_stage: str,
    event_name: str,
    *,
    changed_by: str | None = None,
) -> None:
    """Apply a plain stage transition: UPDATE, audit, log. No folder work."""
    now = datetime.now(UTC).isoformat()
    db.execute(
        "UPDATE jobs SET stage=?, stage_updated=?, updated_at=? WHERE id=?",
        (new_stage, now, now, job["id"]),
    )
    # Stage UPDATE + audit row commit as one transaction (#958): write_audit's
    # default commit flushes both, so the stage never lands without its audit row.
    write_audit(db, job["id"], "stage", job["stage"], new_stage, changed_by=changed_by)
    log_event(
        event_name,
        job_id=job["id"],
        company=job["company"],
        title=job["title"],
        stage=new_stage,
    )


def _move_folder_to_applied(db: sqlite3.Connection, job: sqlite3.Row) -> bool:
    """Move a prep folder from companies/ to companies/_applied/ + snapshot *.md.

    Snapshots every ``*.md`` in the moved folder to ``{name}.applied-{date}.md``
    siblings (#210) so later in-browser edits don't overwrite the as-sent state.

    Returns True if a folder was actually moved.
    """
    jd = db.execute("SELECT prep_folder_path FROM jobs WHERE id=?", (job["id"],)).fetchone()
    folder = resolve_prep_folder(jd["prep_folder_path"] if jd else None, os.path.join(BASE, "companies"))
    if not folder or not os.path.isdir(folder):
        return False
    applied_dir = os.path.join(BASE, "companies", "_applied")
    os.makedirs(applied_dir, exist_ok=True)
    dest = os.path.join(applied_dir, os.path.basename(folder))
    shutil.move(folder, dest)
    db.execute("UPDATE jobs SET prep_folder_path=? WHERE id=?", (dest, job["id"]))
    db.commit()
    snapshot_applied_md_files(dest)
    log_event("folder_moved_to_applied", job_id=job["id"], folder=os.path.basename(folder))
    return True


def _fetch_job(db: sqlite3.Connection, fingerprint: str) -> sqlite3.Row | None:
    return db.execute(
        "SELECT id, fingerprint, title, company, url, stage, synthetic FROM jobs WHERE fingerprint=?",
        (fingerprint,),
    ).fetchone()


@router.post("/board/jobs/{fingerprint}/prep", response_class=HTMLResponse, dependencies=_HTMX)
def prep(
    fingerprint: str,
    request: Request,
    db: sqlite3.Connection = Depends(get_db),  # noqa: B008
) -> HTMLResponse:
    row = _fetch_dashboard_row(db, fingerprint)
    if row is None:
        raise HTTPException(status_code=404, detail="Job not found")

    # Idempotency: already in flight or already prepped — return current row unchanged.
    if row["stage"] in ("prep_in_progress", "materials_drafted"):
        return _render_dashboard_row(request, row, db)

    job = db.execute(
        "SELECT id, title, company, url, stage FROM jobs WHERE fingerprint=?",
        (fingerprint,),
    ).fetchone()

    # #1222: a scored row whose prep folder still holds a briefing (the
    # decision-window reaper reset it) goes straight back to briefing_ready.
    # Phase A's work is on disk, so no subprocess and no spend — which is why
    # this runs before the spend-ceiling gate.
    if resurface_briefing(db, job["id"]):
        db.execute("UPDATE jobs SET apply_flag=1 WHERE id=?", (job["id"],))
        db.commit()
        updated = _fetch_dashboard_row(db, fingerprint)
        assert updated is not None  # we just updated this row
        return _render_dashboard_row(request, updated, db)

    refusal = check_launch_gate(db)
    if refusal is not None:
        raise HTTPException(
            status_code=402,
            detail=(
                f"Monthly LLM spend ceiling reached: ${refusal.current_sum_usd:.2f} / "
                f"${refusal.ceiling_usd:.2f}. Raise or disable the ceiling in /settings/."
            ),
        )

    free_refusal = launch_refusal("prep")
    if free_refusal is not None:
        raise free_mode_refusal(free_refusal)

    # Atomic claim: a single conditional UPDATE flips stage to prep_in_progress
    # only if the job is still claimable and the cap has room, so a double-click /
    # HTMX retry can win at most one slot (#957). Replaces the old non-atomic
    # check-then-act (_prep_in_flight read, then a separate UPDATE).
    claim = _claim_prep_slot(
        db,
        job["id"],
        from_stages=("prep_in_progress", "materials_drafted"),
        exclude=True,
        audit_old_value=job["stage"],
    )
    if claim == "queue_full":
        return _prep_queue_full_response()
    if claim == "invalid_stage":
        # Lost the race to a concurrent claim — render the current row unchanged.
        current = _fetch_dashboard_row(db, fingerprint)
        assert current is not None
        return _render_dashboard_row(request, current, db)

    # Stage change + its audit row were committed atomically inside the claim (#958).
    db.execute("UPDATE jobs SET apply_flag=1 WHERE id=?", (job["id"],))
    db.commit()
    log_event(
        "web_prep_dispatched",
        job_id=job["id"],
        company=job["company"],
        title=job["title"],
    )

    # Phase A only — operator continues from the briefing-first gate at
    # /materials/{fp}/ by POSTing to /continue-prep (or rejects with a
    # substantive reason). Spec: the #622 design notes (maintainer-private).
    _launch_prep_subprocess(db, job, extra_args=("--phase=a",))

    updated = _fetch_dashboard_row(db, fingerprint)
    assert updated is not None  # we just updated this row
    return _render_dashboard_row(request, updated, db)


@router.post("/board/jobs/{fingerprint}/regenerate", response_class=HTMLResponse, dependencies=_HTMX)
def regenerate(
    fingerprint: str,
    request: Request,
    db: sqlite3.Connection = Depends(get_db),  # noqa: B008
) -> HTMLResponse:
    """Delete the existing prep folder and re-run prep from scratch."""
    refusal = check_launch_gate(db)
    if refusal is not None:
        raise HTTPException(
            status_code=402,
            detail=(
                f"Monthly LLM spend ceiling reached: ${refusal.current_sum_usd:.2f} / "
                f"${refusal.ceiling_usd:.2f}. Raise or disable the ceiling in /settings/."
            ),
        )

    free_refusal = launch_refusal("prep")
    if free_refusal is not None:
        raise free_mode_refusal(free_refusal)

    row = _fetch_dashboard_row(db, fingerprint)
    if row is None:
        raise HTTPException(status_code=404, detail="Job not found")

    # Idempotency: already running — don't clobber a live prep subprocess.
    if row["stage"] == "prep_in_progress":
        return _render_dashboard_row(request, row, db)

    job = db.execute(
        "SELECT id, title, company, url, stage, prep_folder_path FROM jobs WHERE fingerprint=?",
        (fingerprint,),
    ).fetchone()

    # Atomic claim lives inside _execute_regenerate (#957); the cap is enforced
    # there, so no separate _prep_in_flight pre-check.
    outcome = _execute_regenerate(db, job, source_event="web_regen_dispatched")
    if outcome == "queue_full":
        return _prep_queue_full_response()

    # claimed, or invalid_stage (a concurrent claim already grabbed it) — either
    # way render the current row.
    updated = _fetch_dashboard_row(db, fingerprint)
    assert updated is not None
    return _render_dashboard_row(request, updated, db)


def _execute_regenerate(db: sqlite3.Connection, job: sqlite3.Row, *, source_event: str) -> str:
    """Claim a job for regeneration, then (on success) delete the old prep folder
    and launch a fresh prep run.

    The atomic claim is the FIRST mutation (#957): the destructive ``rmtree`` and
    the subprocess launch run only for the ``"claimed"`` winner, so two concurrent
    regenerates can't both delete the folder and both launch. regenerate proceeds
    from any stage except ``prep_in_progress`` (the caller's idempotency fast-path
    already returned for live runs).

    Returns the claim outcome (``"claimed" | "queue_full" | "invalid_stage"``) so
    the dashboard handler (HTMX row) and the materials-page handler (redirect) can
    render their own response shapes. Shared by both so the side-effect sequence —
    and now the claim — lives in one place.
    """
    claim = _claim_prep_slot(
        db, job["id"], from_stages=("prep_in_progress",), exclude=True, audit_old_value=job["stage"]
    )
    if claim != "claimed":
        return claim

    # Stage change + its audit row were committed atomically inside the claim (#958).
    folder = resolve_prep_folder(job["prep_folder_path"], os.path.join(BASE, "companies"))
    if folder and os.path.isdir(folder):
        shutil.rmtree(folder)
        log_event("folder_removed_for_regen", job_id=job["id"], folder=os.path.basename(folder))

    db.execute(
        "UPDATE jobs SET prep_folder_path=NULL, apply_flag=1 WHERE id=?",
        (job["id"],),
    )
    db.commit()
    log_event(
        source_event,
        job_id=job["id"],
        company=job["company"],
        title=job["title"],
    )

    _launch_prep_subprocess(db, job)
    return "claimed"


@router.get("/board/jobs/{fingerprint}/regenerate/confirm", response_class=HTMLResponse)
def regenerate_confirm(
    fingerprint: str,
    request: Request,
    db: sqlite3.Connection = Depends(get_db),  # noqa: B008
) -> HTMLResponse:
    """Render the regenerate confirm modal into the row's status cell.

    Triggered by the Dashboard dropdown's Regenerate option (#700). Confirm
    posts to /regenerate; Cancel restores the status cell via /regenerate/cell.
    Returns 404 for unknown fingerprint, 409 for stages outside the dropdown's
    Regenerate-visible set (matches _status_cell.html's `{% if stage in
    ('prep_in_progress', 'materials_drafted') %}` gate).
    """
    row = db.execute(
        "SELECT id, fingerprint, stage FROM jobs WHERE fingerprint=?",
        (fingerprint,),
    ).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="Job not found")
    if row["stage"] not in ("materials_drafted", "prep_in_progress"):
        raise HTTPException(
            status_code=409,
            detail="Regenerate is only valid for prep_in_progress or materials_drafted",
        )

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
            "copy": (
                "Regenerating will delete your tailored materials for this job "
                "(resume, cover letter, recruiter critique, outreach drafts). Continue?"
            ),
            "context_lines": context_lines,
            "confirm_url": f"/board/jobs/{fingerprint}/regenerate",
            "confirm_target": "closest tr",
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

    The briefing-first gate's "continue" half — the operator has read
    the Phase A briefing on ``/materials/{fp}/`` and decided to spend
    the Phase B budget (~$0.63–1.80 for tailor → cover → critique →
    outreach). Gates mirror ``/prep`` exactly: 404 → idempotent on
    already-advanced → 409 → 402 (spend ceiling) → 429 (queue cap).

    Stage transition (``briefing_ready → prep_in_progress``) happens
    BEFORE the subprocess spawn so the watchdog + concurrency cap
    observe a consistent in-flight state — same invariant as
    ``/prep``. Failure paths route to ``_handle_phase_b_failure``
    (inside the orchestrator) which resets to ``briefing_ready`` and
    preserves the prep folder so the operator can retry without
    re-paying Phase A.
    """
    refusal = check_launch_gate(db)
    if refusal is not None:
        raise HTTPException(
            status_code=402,
            detail=(
                f"Monthly LLM spend ceiling reached: ${refusal.current_sum_usd:.2f} / "
                f"${refusal.ceiling_usd:.2f}. Raise or disable the ceiling in /settings/."
            ),
        )

    free_refusal = launch_refusal("prep_phase_b")
    if free_refusal is not None:
        raise free_mode_refusal(free_refusal)

    row = _fetch_dashboard_row(db, fingerprint)
    if row is None:
        raise HTTPException(status_code=404, detail="Job not found")

    # Idempotency: already in flight or already done — return current row.
    if row["stage"] in ("prep_in_progress", "materials_drafted"):
        return _render_dashboard_row(request, row, db)

    if row["stage"] != "briefing_ready":
        raise HTTPException(
            status_code=409,
            detail="Continue-prep only valid for jobs at stage='briefing_ready'",
        )

    job = db.execute(
        "SELECT id, title, company, url, stage FROM jobs WHERE fingerprint=?",
        (fingerprint,),
    ).fetchone()

    # Atomic claim from briefing_ready (#957) — the cap is enforced inside the
    # claim, replacing the old _prep_in_flight read + separate UPDATE.
    claim = _claim_prep_slot(db, job["id"], from_stages=("briefing_ready",), audit_old_value=job["stage"])
    if claim == "queue_full":
        return _prep_queue_full_response()
    if claim == "invalid_stage":
        current = _fetch_dashboard_row(db, fingerprint)
        assert current is not None
        return _render_dashboard_row(request, current, db)

    # Stage change + its audit row were committed atomically inside the claim (#958).
    log_event(
        "web_continue_prep_dispatched",
        job_id=job["id"],
        company=job["company"],
        title=job["title"],
    )

    _launch_prep_subprocess(db, job, kind="prep_phase_b", extra_args=("--phase=b",))

    updated = _fetch_dashboard_row(db, fingerprint)
    assert updated is not None
    return _render_dashboard_row(request, updated, db)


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
    job = _fetch_job(db, fingerprint)
    if job is None:
        raise HTTPException(status_code=404, detail="Job not found")
    if job["stage"] == "applied":
        return HTMLResponse("")
    _refuse_while_prep_runs(db, job, "Apply")
    changed_by = "outreach_button" if is_synthetic_job(job) else "user"
    _transition_stage(db, job, "applied", event_name="web_applied", changed_by=changed_by)
    _move_folder_to_applied(db, job)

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
    job = _fetch_job(db, fingerprint)
    if job is None:
        raise HTTPException(status_code=404, detail="Job not found")
    if job["stage"] != "applied":
        raise HTTPException(status_code=409, detail="Job is not at stage='applied'")

    # SQL-side window check — both /apply's write_audit and this gate use
    # SQLite's datetime('now'), so test seeds and production writes are
    # comparable without Python/DB clock drift.
    recent = db.execute(
        "SELECT 1 FROM audit_log "
        "WHERE job_id=? AND field_changed='stage' AND new_value='applied' "
        "  AND changed_at > datetime('now', '-30 seconds') "
        "LIMIT 1",
        (job["id"],),
    ).fetchone()
    if recent is None:
        raise HTTPException(status_code=409, detail="Undo window expired")

    un_apply_job(db, job)
    return HTMLResponse("")


@router.post("/board/jobs/{fingerprint}/interview", response_class=HTMLResponse, dependencies=_HTMX)
def interview(
    fingerprint: str,
    request: Request,
    db: sqlite3.Connection = Depends(get_db),  # noqa: B008
) -> HTMLResponse:
    refusal = check_launch_gate(db)
    if refusal is not None:
        raise HTTPException(
            status_code=402,
            detail=(
                f"Monthly LLM spend ceiling reached: ${refusal.current_sum_usd:.2f} / "
                f"${refusal.ceiling_usd:.2f}. Raise or disable the ceiling in /settings/."
            ),
        )

    job = _fetch_job(db, fingerprint)
    if job is None:
        raise HTTPException(status_code=404, detail="Job not found")
    stage_changed = job["stage"] != "interview"
    if stage_changed:
        _transition_stage(db, job, "interview", event_name="web_interview")
    # A free-mode refusal (a daily-limit pause, or a step with no free model) stops only the
    # interview-prep launch: the stage change above is a record, not LLM work. The toast says why.
    # Re-clicking "Interviewing" regenerates the interview-prep artifact,
    # unless a run is already in flight (#1171); the toast then says so.
    refused = launch_refusal("interview_prep")
    if refused is None:
        launched = _launch_interview_prep_subprocess(db, job) is not None
        refused = None if launched else "Interview prep is already running; no new run started."
    message = None
    if refused is not None:
        message = f"Stage changed to Interviewing. {refused}" if stage_changed else refused
    updated = _fetch_applied_row(db, fingerprint)
    assert updated is not None
    return _applied_row_with_stage_toast(request, updated, "interview", db, message)


@router.post("/board/jobs/{fingerprint}/offer", response_class=HTMLResponse, dependencies=_HTMX)
def offer(
    fingerprint: str,
    request: Request,
    db: sqlite3.Connection = Depends(get_db),  # noqa: B008
) -> HTMLResponse:
    job = _fetch_job(db, fingerprint)
    if job is None:
        raise HTTPException(status_code=404, detail="Job not found")
    if job["stage"] != "offer":
        _transition_stage(db, job, "offer", event_name="web_offer")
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
    job = _fetch_job(db, fingerprint)
    if job is None:
        raise HTTPException(status_code=404, detail="Job not found")
    if job["stage"] != "interview":
        raise HTTPException(status_code=409, detail="Only interview-stage jobs can be un-interviewed")
    restored_stage = un_interview_job(db, job)
    updated = _fetch_applied_row(db, fingerprint)
    assert updated is not None
    return _applied_row_with_stage_toast(request, updated, restored_stage, db)


@router.post("/board/jobs/{fingerprint}/withdraw", response_class=HTMLResponse, dependencies=_HTMX)
def withdraw(
    fingerprint: str,
    request: Request,
    db: sqlite3.Connection = Depends(get_db),  # noqa: B008
) -> HTMLResponse:
    """Withdraw from the application. Row drops off Applied; OOB stage-change
    toast confirms the transition (#830)."""
    job = _fetch_job(db, fingerprint)
    if job is None:
        raise HTTPException(status_code=404, detail="Job not found")
    if job["stage"] == "withdrawn":
        return HTMLResponse("")
    _transition_stage(db, job, "withdrawn", event_name="web_withdrawn")
    notify_waitlist_resurface(db, job["company"])
    return HTMLResponse(_stage_change_toast_html(request, "withdrawn"))


def _refuse_while_prep_runs(db: sqlite3.Connection, job: sqlite3.Row, action: str) -> None:
    """409 for a row whose prep subprocess is running (#1141, #1409).

    Waitlist, reject and apply move the prep folder. The running prep would keep
    writing into the old path, and its own final write is guarded, so the
    move would leave a half-written folder behind. The status and reject
    cells hide both options for ``prep_in_progress``; this is the server-side gate.

    The stage alone is not enough: under ``--phase=all`` Phase B runs while the row
    sits at ``briefing_ready``. A running prep task for the job says the child is alive.
    """
    running = job["stage"] == "prep_in_progress" or (
        db.execute(
            f"SELECT 1 FROM background_tasks WHERE job_id=? AND status='running' "
            f"AND kind IN ({', '.join('?' * len(PREP_TASK_KINDS))}) LIMIT 1",
            (job["id"], *PREP_TASK_KINDS),
        ).fetchone()
        is not None
    )
    if running:
        raise HTTPException(status_code=409, detail=f"{action} is not available while prep is running")


@router.post("/board/jobs/{fingerprint}/waitlist", response_class=HTMLResponse, dependencies=_HTMX)
def waitlist(
    fingerprint: str,
    request: Request,  # noqa: ARG001
    db: sqlite3.Connection = Depends(get_db),  # noqa: B008
) -> HTMLResponse:
    """Defer a job to the Waitlist tab. Returns empty — row leaves the source tab."""
    job = _fetch_job(db, fingerprint)
    if job is None:
        raise HTTPException(status_code=404, detail="Job not found")
    if job["stage"] == "waitlisted":
        return HTMLResponse("")
    _refuse_while_prep_runs(db, job, "Waitlist")
    handle_waitlist(db, job)
    return _row_leaves("waitlisted")


@router.post("/board/jobs/{fingerprint}/reactivate", response_class=HTMLResponse, dependencies=_HTMX)
def reactivate(
    fingerprint: str,
    request: Request,  # noqa: ARG001
    db: sqlite3.Connection = Depends(get_db),  # noqa: B008
) -> HTMLResponse:
    """Restore a waitlisted job to scored or materials_drafted."""
    job = _fetch_job(db, fingerprint)
    if job is None:
        raise HTTPException(status_code=404, detail="Job not found")
    if job["stage"] != "waitlisted":
        raise HTTPException(status_code=409, detail="Job is not waitlisted")
    handle_reactivate(db, job)
    return HTMLResponse("")


@router.post("/board/jobs/{fingerprint}/reactivate-and-prep", response_class=HTMLResponse, dependencies=_HTMX)
def reactivate_and_prep(
    fingerprint: str,
    request: Request,  # noqa: ARG001
    db: sqlite3.Connection = Depends(get_db),  # noqa: B008
) -> HTMLResponse:
    """Collapse the two-step waitlist→reactivate→prep flow (#702 G9).

    Order of gates: 404 → idempotent-success-on-already-advanced → 409 →
    402 (spend ceiling) → 429 (queue cap). Mutations only run after all
    gates pass, so a tripped gate leaves the row at stage='waitlisted'.

    Writes two audit rows for traceability — handle_reactivate writes
    (waitlisted → scored | materials_drafted), then this route writes
    (* → prep_in_progress).
    """
    job = _fetch_job(db, fingerprint)
    if job is None:
        raise HTTPException(status_code=404, detail="Job not found")

    # Idempotency: match /prep's silent-success on already-in-flight rows so
    # a fast double-click doesn't surface a 409.
    if job["stage"] in ("prep_in_progress", "materials_drafted"):
        return HTMLResponse("")

    if job["stage"] != "waitlisted":
        raise HTTPException(status_code=409, detail="Job is not waitlisted")

    refusal = check_launch_gate(db)
    if refusal is not None:
        raise HTTPException(
            status_code=402,
            detail=(
                f"Monthly LLM spend ceiling reached: ${refusal.current_sum_usd:.2f} / "
                f"${refusal.ceiling_usd:.2f}. Raise or disable the ceiling in /settings/."
            ),
        )

    free_refusal = launch_refusal("prep")
    if free_refusal is not None:
        raise free_mode_refusal(free_refusal)

    # Atomic claim from waitlisted (#957) — the first mutation, so a concurrent
    # double-click can't double-move the folder or double-launch; the cap is
    # enforced in the same statement. Claiming straight from waitlisted (rather than
    # the former handle_reactivate-then-UPDATE flow) collapses the audit trail to a
    # single waitlisted→prep_in_progress row, which the claim now writes atomically
    # with the stage change (#957 / #958).
    claim = _claim_prep_slot(db, job["id"], from_stages=("waitlisted",), audit_old_value="waitlisted")
    if claim == "queue_full":
        return _prep_queue_full_response()
    if claim == "invalid_stage":
        # Lost the race to a concurrent claim — idempotent no-op.
        return HTMLResponse("")

    # Relocate the prep folder back from companies/_waitlisted/ to companies/.
    # Minimal duplication of handle_reactivate's folder move, which stays canonical
    # for the plain /reactivate route (that route still transitions out of
    # waitlisted and must keep its own audit/log semantics).
    folder = resolve_prep_folder(
        db.execute("SELECT prep_folder_path FROM jobs WHERE id=?", (job["id"],)).fetchone()[0],
        os.path.join(BASE, "companies"),
    )
    if folder and os.path.isdir(folder):
        dest = os.path.join(BASE, "companies", os.path.basename(folder))
        shutil.move(folder, dest)
        db.execute("UPDATE jobs SET prep_folder_path=? WHERE id=?", (dest, job["id"]))

    db.execute("UPDATE jobs SET apply_flag=1 WHERE id=?", (job["id"],))
    db.commit()
    log_event(
        "web_reactivate_and_prep_dispatched",
        job_id=job["id"],
        company=job["company"],
        title=job["title"],
    )

    # _launch_prep_subprocess wants the full job row with url
    full_job = db.execute("SELECT id, title, company, url, stage FROM jobs WHERE id=?", (job["id"],)).fetchone()
    _launch_prep_subprocess(db, full_job)

    return _row_leaves("flagged")


_PROMOTABLE_STAGES = ("manual_review", "scored")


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
    job = _fetch_job(db, fingerprint)
    if job is None:
        raise HTTPException(status_code=404, detail="Job not found")
    if job["stage"] not in _PROMOTABLE_STAGES:
        raise HTTPException(status_code=409, detail="Job is not promotable from its current stage")
    promote_to_scored(db, job, reason="Promoted from web UI")
    return HTMLResponse("")


def _fetch_un_reject_job(db: sqlite3.Connection, fingerprint: str) -> sqlite3.Row | None:
    """un_reject_job reads prep_folder_path and reject_reason off the row."""
    return db.execute(
        "SELECT id, fingerprint, title, company, url, stage, prep_folder_path, reject_reason "
        "FROM jobs WHERE fingerprint=?",
        (fingerprint,),
    ).fetchone()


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
    job = _fetch_un_reject_job(db, fingerprint)
    if job is None:
        raise HTTPException(status_code=404, detail="Job not found")
    if job["stage"] != "rejected":
        raise HTTPException(status_code=409, detail="Only user-rejected jobs can be un-rejected")
    un_reject_job(db, job, overwrite_fields={})
    return HTMLResponse("")


def _fetch_un_reject_job_with_date(db: sqlite3.Connection, fingerprint: str) -> sqlite3.Row | None:
    """Like _fetch_un_reject_job but JOINs audit_log for the rejection date.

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
    row = db.execute(
        "SELECT id, fingerprint, stage, reject_reason FROM jobs WHERE fingerprint=?",
        (fingerprint,),
    ).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="Job not found")
    if row["stage"] != "rejected":
        raise HTTPException(status_code=409, detail="Only user-rejected jobs can have their reason changed")

    new_reason = (reason or "").strip() or "Other"
    change_reject_reason_action(db, row, new_reason)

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


_POST_APPLICATION_STAGES = ("applied", "interview", "offer")


def _fetch_rejection_job(db: sqlite3.Connection, fingerprint: str) -> sqlite3.Row | None:
    """handle_rejection needs relevance_score + prep_folder_path from the row."""
    return db.execute(
        "SELECT id, fingerprint, title, company, url, stage, relevance_score, prep_folder_path "
        "FROM jobs WHERE fingerprint=?",
        (fingerprint,),
    ).fetchone()


@router.post("/board/jobs/{fingerprint}/reject", response_class=HTMLResponse, dependencies=_HTMX)
def reject(
    fingerprint: str,
    request: Request,  # noqa: ARG001
    reason: str = Form(""),
    db: sqlite3.Connection = Depends(get_db),  # noqa: B008
) -> HTMLResponse:
    """Reject a job. Writes feedback_log, moves prep folder to _rejected/, fires
    notify_waitlist_resurface. Returns empty — row drops off its source tab."""
    job = _fetch_rejection_job(db, fingerprint)
    if job is None:
        raise HTTPException(status_code=404, detail="Job not found")
    if job["stage"] == "rejected":
        return HTMLResponse("")
    _refuse_while_prep_runs(db, job, "Reject")
    handle_rejection(db, job, (reason or "").strip() or "Other")
    notify_waitlist_resurface(db, job["company"])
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
    job = _fetch_rejection_job(db, fingerprint)
    if job is None:
        raise HTTPException(status_code=404, detail="Job not found")
    if job["stage"] == "not_selected":
        return HTMLResponse("")
    if job["stage"] not in _POST_APPLICATION_STAGES:
        raise HTTPException(
            status_code=409,
            detail="Not Selected only valid for applied/interview/offer stages",
        )
    handle_not_selected(db, job, (reason or "").strip() or "Company passed")
    notify_waitlist_resurface(db, job["company"])
    log_event(
        "board_not_selected",
        fingerprint=fingerprint,
        reason=(reason or "").strip() or "Company passed",
        prior_stage=job["stage"],
    )
    return HTMLResponse(_stage_change_toast_html(request, "not_selected"))


def _fetch_not_selected_row(db: sqlite3.Connection, fingerprint: str) -> sqlite3.Row | None:
    """Row shape needed by un_not_selected_job — id, stage, folder, reason."""
    return db.execute(
        "SELECT id, fingerprint, title, company, url, stage, prep_folder_path, reject_reason "
        "FROM jobs WHERE fingerprint=?",
        (fingerprint,),
    ).fetchone()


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
    job = _fetch_not_selected_row(db, fingerprint)
    if job is None:
        raise HTTPException(status_code=404, detail="Job not found")
    if job["stage"] != "not_selected":
        raise HTTPException(status_code=409, detail="Only not_selected jobs can be un-not-selected")
    restored_stage = un_not_selected_job(db, job)
    return HTMLResponse(_stage_change_toast_html(request, restored_stage))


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
    row = db.execute(
        "SELECT id, fingerprint, stage, reject_reason FROM jobs WHERE fingerprint=?",
        (fingerprint,),
    ).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="Job not found")
    if row["stage"] != "not_selected":
        raise HTTPException(
            status_code=409, detail="Only not_selected jobs can have their reason changed via this route"
        )

    new_reason = (reason or "").strip() or "Other"
    old_reason = row["reject_reason"] or ""

    if new_reason != old_reason:
        db.execute(
            "UPDATE jobs SET reject_reason=?, updated_at=datetime('now') WHERE id=?",
            (new_reason, row["id"]),
        )
        write_audit(db, row["id"], "reject_reason", old_reason, new_reason, changed_by="user")
        db.commit()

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
    row = db.execute(
        "SELECT id, fingerprint, user_notes FROM jobs WHERE fingerprint=?",
        (fingerprint,),
    ).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="Job not found")
    db.execute(
        "UPDATE jobs SET user_notes=?, updated_at=datetime('now') WHERE fingerprint=?",
        (notes, fingerprint),
    )
    if event_type == "blur":
        db.execute(
            "INSERT INTO notes_history (job_id, notes) VALUES (?, ?)",
            (row["id"], notes),
        )
    db.commit()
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
    row = db.execute(
        "SELECT id, fingerprint, title, company, stage FROM jobs WHERE fingerprint=?",
        (fingerprint,),
    ).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="Job not found")
    if row["stage"] != "withdrawn":
        raise HTTPException(status_code=409, detail="Only withdrawn jobs can be un-withdrawn")
    restored_stage = un_withdraw_job(db, row)
    return HTMLResponse(_stage_change_toast_html(request, restored_stage))


_FALLBACK_ENTRY_STAGES = ("applied", "interview", "offer")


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
    job = _fetch_job(db, fingerprint)
    if job is None:
        raise HTTPException(status_code=404, detail="Job not found")
    if job["stage"] == "withdrawn_fallback":
        return HTMLResponse("")
    if job["stage"] not in _FALLBACK_ENTRY_STAGES:
        raise HTTPException(
            status_code=409,
            detail="Withdraw as Fallback only valid for applied/interview/offer stages",
        )
    handle_withdraw_as_fallback(db, job, "Better opportunity")
    notify_waitlist_resurface(db, job["company"])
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
    job = _fetch_job(db, fingerprint)
    if job is None:
        raise HTTPException(status_code=404, detail="Job not found")
    if job["stage"] == "withdrawn_fallback":
        return HTMLResponse("")
    if job["stage"] != "withdrawn":
        raise HTTPException(status_code=409, detail="Mark as Fallback only valid for withdrawn jobs")
    mark_as_fallback(db, job)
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
    job = _fetch_job(db, fingerprint)
    if job is None:
        raise HTTPException(status_code=404, detail="Job not found")
    if job["stage"] != "withdrawn_fallback":
        raise HTTPException(status_code=409, detail="Promote only valid for withdrawn_fallback jobs")
    restored_stage = promote_from_fallback(db, job)
    return HTMLResponse(_stage_change_toast_html(request, restored_stage))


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
    pattern = f"%{q}%"
    rows = db.execute(
        "SELECT fingerprint, title, company, stage FROM jobs "
        "WHERE (title LIKE ? OR company LIKE ?) "
        "  AND stage IN ('applied','interview','offer','withdrawn','rejected','not_selected') "
        "  AND fingerprint != ? "
        "ORDER BY stage_updated DESC, created_at DESC "
        "LIMIT 10",
        (pattern, pattern, exclude),
    ).fetchall()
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
    if not target_fingerprint:
        raise HTTPException(status_code=409, detail="target_fingerprint is required")

    source = db.execute(
        "SELECT id, fingerprint, title, company, url, stage, prep_folder_path, reject_reason "
        "FROM jobs WHERE fingerprint=?",
        (fingerprint,),
    ).fetchone()
    if source is None:
        raise HTTPException(status_code=404, detail="Source job not found")
    if source["stage"] != "not_selected":
        raise HTTPException(status_code=409, detail="Reattribute source must be not_selected")

    target = db.execute(
        "SELECT id, fingerprint, title, company, url, stage, prep_folder_path FROM jobs WHERE fingerprint=?",
        (target_fingerprint,),
    ).fetchone()
    if target is None:
        raise HTTPException(status_code=404, detail="Target job not found")

    final_reason = (reason or "").strip() or "Reattributed"

    deferred_fs: list[Callable[[], None]] = []
    try:
        un_not_selected_job(db, source, deferred_fs=deferred_fs)
        handle_not_selected(db, target, final_reason, changed_by="archive_reattribute", deferred_fs=deferred_fs)
        db.commit()
    except Exception:
        db.rollback()
        raise

    for fs_op in deferred_fs:
        fs_op()

    return HTMLResponse("")


@router.post("/board/trigger-triage")
def trigger_triage(
    request: Request,
    db: sqlite3.Connection = Depends(get_db),  # noqa: B008
) -> RedirectResponse:
    """Manually fire ``scripts/triage.py`` from the dashboard first-triage
    banner (#752). Delegates to the shared ``dispatch_cron`` (#650) so the
    launch path stays single-sourced with ``/tools/trigger-cron/triage``.
    Override ``redirect_url`` to preserve the banner's destination.
    """
    base_root = request.app.state.base_root
    return dispatch_cron(
        "triage",
        db,
        base_root,
        source="dashboard_banner",
        redirect_url="/board/dashboard?triage_launched=1",
    )
