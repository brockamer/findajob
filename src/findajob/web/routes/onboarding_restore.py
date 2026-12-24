"""#841: /onboarding/restore/ — restore from a backup tarball as an alternative
to the chat-interview onboarding flow.

Reachable on factory-clean stacks (no sentinel) via a link on the onboarding
splash page. Upload a tarball, validate it, extract atomically, redirect to
Next steps.

Already-onboarded stacks require an explicit confirm-overwrite step (mirrors
the #700 confirm-modal pattern).

While a request is not signed in, the page first asks for the setup token
(``POST /onboarding/restore/token``) and shows the upload form once the browser
holds the proof cookie (``findajob.web.restore_proof``).
"""

from __future__ import annotations

import asyncio
import hmac
import time
from contextlib import ExitStack
from pathlib import Path
from typing import BinaryIO

from fastapi import APIRouter, Form, Request, UploadFile
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from starlette.concurrency import run_in_threadpool

from findajob import restore_lock
from findajob.onboarding import is_complete
from findajob.web import restore_proof
from findajob.web.auth import refresh_auth_from_state
from findajob.web.restore import MAX_UPLOAD_BYTES, RestoreResult, restore_from_tarball, validate_tarball
from findajob.web.return_to import next_url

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
_WRONG_TOKEN = (
    "That setup token is missing or incorrect. Find it in the container logs: search for FINDAJOB_SETUP_TOKEN."
)
# How long the restore waits for requests already in flight to finish.
_DRAIN_TIMEOUT_SECONDS = 15.0
# How long it then tries to take the restore lock. The prep queue's worker holds the lock for
# a moment every few seconds; a job or a prep run holds it for minutes and is still refused.
_LOCK_WAIT_SECONDS = 2.0
_LOCK_RETRY_SECONDS = 0.1


async def _take_restore_lock(held: ExitStack, base: Path) -> bool:
    """Take the restore lock into ``held``, trying for ``_LOCK_WAIT_SECONDS``. False when it stays busy."""
    give_up = time.monotonic() + _LOCK_WAIT_SECONDS
    while True:
        try:
            held.enter_context(restore_lock.restoring(base))
            return True
        except restore_lock.StateBusy:
            if time.monotonic() >= give_up:
                return False
        await asyncio.sleep(_LOCK_RETRY_SECONDS)


def _validate_and_restore(fileobj: BinaryIO, base: Path) -> str | RestoreResult:
    """Blocking: validate, then restore.  Runs in a worker thread.

    Returns the validation error, or the restore's result once it passes.
    """
    error = validate_tarball(fileobj)
    if error is not None:
        return error
    return restore_from_tarball(fileobj, base)


def _signed_in(request: Request) -> bool:
    """True when BasicAuthMiddleware verified credentials on this request."""
    return request.scope.get(restore_proof.SIGNED_IN_KEY) is True


def _has_proof(request: Request, *, check_time: bool = True) -> bool:
    token = getattr(request.app.state, "setup_token", "")
    return restore_proof.has_proof(request.scope["headers"], token, check_time=check_time)


def _secure(request: Request) -> bool:
    return request.url.scheme == "https"


def _restore_page(
    request: Request,
    already_onboarded: bool,
    status: int = 200,
    *,
    needs_token: bool = False,
    needs_confirm: bool = False,
    validation_error: str | None = None,
    restore_error: str | None = None,
) -> HTMLResponse:
    """The restore page: the token form when ``needs_token``, else the upload form."""
    return request.app.state.templates.TemplateResponse(
        request=request,
        name="onboarding/restore.html",
        context={
            "already_onboarded": already_onboarded,
            "max_upload_mb": MAX_UPLOAD_BYTES // (1024 * 1024),
            "needs_setup_token": needs_token,
            "proof_in_use": not needs_token and not _signed_in(request),
            "needs_confirm": needs_confirm,
            "validation_error": validation_error,
            "restore_error": restore_error,
        },
        status_code=status,
    )


def _upload_form_again(
    request: Request,
    already_onboarded: bool,
    status: int,
    *,
    needs_confirm: bool = False,
    validation_error: str | None = None,
    restore_error: str | None = None,
) -> HTMLResponse:
    """The upload form again, in answer to an upload.

    For a request that is not signed in this starts the proof's lifetime over,
    so a slow upload does not end at a form that no longer works.
    """
    response = _restore_page(
        request,
        already_onboarded,
        status,
        needs_confirm=needs_confirm,
        validation_error=validation_error,
        restore_error=restore_error,
    )
    token = getattr(request.app.state, "setup_token", "")
    if not _signed_in(request) and token:
        restore_proof.set_cookie(response, token, secure=_secure(request))
    return response


@router.get("/", response_class=HTMLResponse)
def get_restore_page(request: Request) -> HTMLResponse:
    already_onboarded = is_complete(Path(request.app.state.base_root))
    needs_token = not _signed_in(request) and not _has_proof(request)
    return _restore_page(request, already_onboarded, needs_token=needs_token)


@router.post("/token", response_model=None)
def post_token(request: Request, setup_token: str = Form(default="")) -> Response:
    """Step one without a sign-in: trade the setup token for a proof cookie."""
    done = RedirectResponse("/onboarding/restore/", status_code=303)
    if _signed_in(request):
        return done
    expected = getattr(request.app.state, "setup_token", "")
    # Compare as bytes: compare_digest raises TypeError on non-ASCII str.
    if not expected or not hmac.compare_digest(setup_token.strip().encode(), expected.encode()):
        already_onboarded = is_complete(Path(request.app.state.base_root))
        return _restore_page(request, already_onboarded, 401, needs_token=True, validation_error=_WRONG_TOKEN)
    restore_proof.set_cookie(done, expected, secure=_secure(request))
    return done


@router.post("/upload", response_model=None)
async def post_restore(
    request: Request,
    backup_tarball: UploadFile,
    confirm_overwrite: str | None = Form(None),
) -> HTMLResponse | Response:
    base = Path(request.app.state.base_root)
    already_onboarded = is_complete(base)

    # A restore replaces data/, config/, candidate_context/, companies/ and
    # logs/ wholesale, so it needs a sign-in or a proof of the setup token.
    # RestoreGateMiddleware has already checked, before reading the body; this
    # is the handler's own guard.  An upload the gate let in is not held to the
    # lifetime again, because a slow one may finish after it.
    admitted = request.scope.get(restore_proof.ADMITTED_KEY) is True
    if not _signed_in(request) and not _has_proof(request, check_time=not admitted):
        if not getattr(request.app.state, "setup_token", ""):
            # A sign-in pair was set during the upload, which ends the token.
            # Loading the page again makes the browser ask for the sign-in.
            return RedirectResponse("/onboarding/restore/", status_code=303)
        return _restore_page(request, already_onboarded, 401, needs_token=True, validation_error=_WRONG_TOKEN)

    if already_onboarded and confirm_overwrite != "yes":
        return _upload_form_again(request, True, 409, needs_confirm=True)

    # No await may sit between the is_complete() check above and raising the
    # gate: a second upload could otherwise pass the fresh-instance branch and
    # overwrite a restore that has just finished, without the confirm step.
    # (The gate middleware already admits one upload request at a time; this
    # check is the handler's own guard.)
    gate = request.app.state.restore_gate
    if gate.active:
        return _upload_form_again(request, already_onboarded, 409, validation_error=_IN_PROGRESS)
    gate.active = True
    try:
        # From here every new request gets 503.  Wait for the ones already in
        # flight, then for the scheduled jobs and prep runs (restore_lock),
        # before anything is changed.
        if not await gate.drain(_DRAIN_TIMEOUT_SECONDS):
            return _upload_form_again(request, already_onboarded, 409, validation_error=_BUSY_REQUESTS)
        with ExitStack() as held:
            # Only taking the lock is tried again, never the restore.
            if not await _take_restore_lock(held, base):
                return _upload_form_again(request, already_onboarded, 409, validation_error=_BUSY_JOBS)
            # The multipart parser has already spooled the upload to a
            # temporary file; read it from there instead of copying it into
            # memory.  The work is blocking, so it runs off the event loop.
            outcome = await run_in_threadpool(_validate_and_restore, backup_tarball.file, base)
    finally:
        gate.active = False

    if isinstance(outcome, str):
        return _upload_form_again(request, already_onboarded, 400, validation_error=outcome)

    result = outcome
    if not result.success:
        return _upload_form_again(request, already_onboarded, 500, restore_error=result.error)

    if hasattr(request.app.state, "onboarding_complete"):
        request.app.state.onboarding_complete = True
    # The archive may carry a data/.env with a sign-in pair; enforce it now.
    refresh_auth_from_state(request.app.state, base)

    response = RedirectResponse(next_url(done=result.pause_done), status_code=303)
    if not _signed_in(request):
        restore_proof.clear_cookie(response, secure=_secure(request))
    return response
