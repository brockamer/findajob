"""#841: /onboarding/restore/ — restore from a backup tarball as an alternative
to the chat-interview onboarding flow.

Reachable on factory-clean stacks (no sentinel) via a link on the onboarding
splash page. Upload a tarball, validate it, extract atomically, redirect to
Next steps.

Already-onboarded stacks require an explicit confirm-overwrite step (mirrors
the #700 confirm-modal pattern).
"""

from __future__ import annotations

import hmac
from pathlib import Path
from typing import BinaryIO

from fastapi import APIRouter, Form, Request, UploadFile
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from starlette.concurrency import run_in_threadpool

from findajob import restore_lock
from findajob.onboarding import is_complete
from findajob.web.auth import refresh_auth_from_state
from findajob.web.restore import MAX_UPLOAD_BYTES, RestoreResult, restore_from_tarball, validate_tarball

router = APIRouter(prefix="/onboarding/restore", tags=["onboarding"])

_IN_PROGRESS = "A restore is already in progress. Wait for it to finish before you start another."
_BUSY_REQUESTS = (
    "Other requests to this instance did not finish in time, so nothing was changed. "
    "Close other findajob tabs (an onboarding chat keeps a request open) and try again."
)
_BUSY_JOBS = (
    "A scheduled job, a prep run or a score update is running, so nothing was changed. "
    "Try again later; most finish within a few minutes, the nightly job search can take up to two hours."
)
# How long the restore waits for requests already in flight to finish.
_DRAIN_TIMEOUT_SECONDS = 15.0


def _validate_and_restore(fileobj: BinaryIO, base: Path) -> str | RestoreResult:
    """Blocking: validate, then restore.  Runs in a worker thread.

    Returns the validation error, or the restore's result once it passes.
    """
    error = validate_tarball(fileobj)
    if error is not None:
        return error
    return restore_from_tarball(fileobj, base)


def _restore_page(request: Request, already_onboarded: bool, status: int, *, validation_error: str) -> HTMLResponse:
    return request.app.state.templates.TemplateResponse(
        request=request,
        name="onboarding/restore.html",
        context={
            "already_onboarded": already_onboarded,
            "validation_error": validation_error,
            "max_upload_mb": MAX_UPLOAD_BYTES // (1024 * 1024),
            "needs_setup_token": not _auth_active(request),
        },
        status_code=status,
    )


def _auth_active(request: Request) -> bool:
    """True when BasicAuthMiddleware is enforcing auth on every request."""
    return bool(getattr(request.app.state, "auth_user", "")) and bool(getattr(request.app.state, "auth_pass", ""))


@router.get("/", response_class=HTMLResponse)
def get_restore_page(request: Request) -> HTMLResponse:
    base = Path(request.app.state.base_root)
    templates = request.app.state.templates
    already_onboarded = is_complete(base)
    return templates.TemplateResponse(
        request=request,
        name="onboarding/restore.html",
        context={
            "already_onboarded": already_onboarded,
            "max_upload_mb": MAX_UPLOAD_BYTES // (1024 * 1024),
            "needs_setup_token": not _auth_active(request),
        },
    )


@router.post("/upload", response_model=None)
async def post_restore(
    request: Request,
    backup_tarball: UploadFile,
    confirm_overwrite: str | None = Form(None),
    setup_token: str = Form(default=""),
) -> HTMLResponse | Response:
    base = Path(request.app.state.base_root)
    templates = request.app.state.templates
    already_onboarded = is_complete(base)

    # Restore replaces data/, config/, candidate_context/, companies/ and
    # logs/ wholesale, so it is at least as sensitive as POST
    # /onboarding/auth and carries the same gate.  While the Basic-Auth
    # middleware is inactive (the bootstrap window, or a perimeter-only
    # deployment) the setup token is the only thing standing in front of
    # it.  Fail closed when no token was generated.
    if not _auth_active(request):
        expected_token = getattr(request.app.state, "setup_token", "")
        submitted = setup_token.strip()
        # Compare as bytes: compare_digest raises TypeError on non-ASCII str.
        if not expected_token or not hmac.compare_digest(submitted.encode(), expected_token.encode()):
            return templates.TemplateResponse(
                request=request,
                name="onboarding/restore.html",
                context={
                    "already_onboarded": already_onboarded,
                    "needs_setup_token": True,
                    "validation_error": (
                        "Setup token is missing or incorrect. Find it in your "
                        "container logs (`docker logs findajob-<stack>-scheduler-1`) "
                        "— search for FINDAJOB_SETUP_TOKEN."
                    ),
                    "max_upload_mb": MAX_UPLOAD_BYTES // (1024 * 1024),
                },
                status_code=401,
            )

    if already_onboarded and confirm_overwrite != "yes":
        return templates.TemplateResponse(
            request=request,
            name="onboarding/restore.html",
            context={
                "already_onboarded": True,
                "needs_confirm": True,
                "max_upload_mb": MAX_UPLOAD_BYTES // (1024 * 1024),
                "needs_setup_token": not _auth_active(request),
            },
            status_code=409,
        )

    # No await may sit between the is_complete() check above and raising the
    # gate: a second upload could otherwise pass the fresh-instance branch and
    # overwrite a restore that has just finished, without the confirm step.
    # (The gate middleware already admits one upload request at a time; this
    # check is the handler's own guard.)
    gate = request.app.state.restore_gate
    if gate.active:
        return _restore_page(request, already_onboarded, 409, validation_error=_IN_PROGRESS)
    gate.active = True
    try:
        # From here every new request gets 503.  Wait for the ones already in
        # flight, then for the scheduled jobs and prep runs (restore_lock),
        # before anything is changed.
        if not await gate.drain(_DRAIN_TIMEOUT_SECONDS):
            return _restore_page(request, already_onboarded, 409, validation_error=_BUSY_REQUESTS)
        try:
            with restore_lock.restoring(base):
                # The multipart parser has already spooled the upload to a
                # temporary file; read it from there instead of copying it into
                # memory.  The work is blocking, so it runs off the event loop.
                outcome = await run_in_threadpool(_validate_and_restore, backup_tarball.file, base)
        except restore_lock.StateBusy:
            return _restore_page(request, already_onboarded, 409, validation_error=_BUSY_JOBS)
    finally:
        gate.active = False

    if isinstance(outcome, str):
        return templates.TemplateResponse(
            request=request,
            name="onboarding/restore.html",
            context={
                "already_onboarded": already_onboarded,
                "validation_error": outcome,
                "max_upload_mb": MAX_UPLOAD_BYTES // (1024 * 1024),
                "needs_setup_token": not _auth_active(request),
            },
            status_code=400,
        )

    result = outcome
    if not result.success:
        return templates.TemplateResponse(
            request=request,
            name="onboarding/restore.html",
            context={
                "already_onboarded": already_onboarded,
                "restore_error": result.error,
                "max_upload_mb": MAX_UPLOAD_BYTES // (1024 * 1024),
                "needs_setup_token": not _auth_active(request),
            },
            status_code=500,
        )

    if hasattr(request.app.state, "onboarding_complete"):
        request.app.state.onboarding_complete = True
    # The archive may carry a data/.env with a sign-in pair; enforce it now.
    refresh_auth_from_state(request.app.state, base)

    if result.pause_note:
        return templates.TemplateResponse(
            request=request, name="onboarding/restore.html", context={"restored_pause_note": result.pause_note}
        )
    return RedirectResponse("/next/", status_code=303)
