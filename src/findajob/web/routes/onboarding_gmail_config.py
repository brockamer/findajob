"""GET + POST /onboarding/gmail-config/{session_id} — Gmail-config gate (#407).

After the chat interview emits its config blocks (and the optional feed-config
gate runs), every flow passes through here. The user either saves an IMAP
credential pair (``/config/gmail/save`` runs the IMAP test when the credentials
change; ``/config/gmail/test`` re-runs it), or skips. Either way the flow then
continues to the connections gate (#571), which is the terminal step that
writes the sentinel.

The IMAP-test-before-sentinel guarantee from #407 still holds — /finish here
rejects with a 400 until a successful test has run, and the connections gate
downstream only writes the sentinel after either an upload or an explicit skip.

Save/test mechanics are reused from :mod:`findajob.web.routes.gmail_config`
via HTMX — the existing ``_card.html`` partial is included unchanged in the
onboarding template.
"""

from __future__ import annotations

import sqlite3

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response

from findajob import gmail_imap
from findajob.web import constants, voice_redact_flag
from findajob.web.routes.gmail_config import link_panel_context
from findajob.web.routes.materials import get_db

router = APIRouter(prefix="/onboarding/gmail-config", tags=["onboarding"])


def _derive_status() -> str:
    config = gmail_imap.load_config()
    if config is None:
        return "off"
    state = gmail_imap.load_state()
    if state.last_error == "auth_failed":
        return "login_failed"
    if state.last_login_at:
        return "authorized"
    return "saved_untested"


def _ctx(
    request: Request,
    *,
    session_id: str,
    status: str,
    validation_error: str | None = None,
    voice_redact_failed: int = 0,
) -> dict:
    return {
        "session_id": session_id,
        "config": gmail_imap.load_config(),
        "state": gmail_imap.load_state(),
        "status": status,
        "validation_error": validation_error,
        "voice_redact_failed": voice_redact_failed,
        "github_blob_url": constants.github_blob_url,
    }


@router.get("/{session_id}/", response_class=HTMLResponse)
def get_gmail_gate(
    session_id: str,
    request: Request,
    voice_redact_failed: int = 0,
    db: sqlite3.Connection = Depends(get_db),  # noqa: B008
) -> HTMLResponse:
    templates = request.app.state.templates
    return templates.TemplateResponse(
        request=request,
        name="onboarding_gmail_config/index.html",
        context={
            **_ctx(
                request,
                session_id=session_id,
                status=_derive_status(),
                voice_redact_failed=voice_redact_flag.level(voice_redact_failed),
            ),
            **link_panel_context(request, db),
        },
    )


@router.post("/{session_id}/skip")
def post_skip(session_id: str, request: Request) -> Response:
    """Skip Gmail setup; redirect to the connections gate.

    Skipping is always allowed — Gmail IMAP ingestion is optional. The user
    can come back later via ``/onboarding/?mode=rerun`` or directly at
    ``/config/gmail/``. The sentinel is not written here; the connections
    gate downstream writes it after upload or explicit skip.
    """
    return RedirectResponse(f"/onboarding/connections/{session_id}/", status_code=303)


_NOT_SAVED = "Enter your Gmail address and app password and click Save, or click Skip for now."
_NOT_SIGNED_IN = (
    "findajob needs a working sign-in to your Gmail before you continue. Click Test connection to try again. "
    "If you change the address or app password, click Save. Or click Skip for now."
)


@router.post("/{session_id}/finish", response_model=None)
def post_finish(session_id: str, request: Request) -> HTMLResponse | Response:
    """Verify Gmail config + test passed, then advance to the connections gate.

    The user must have (a) saved a credential pair and (b) run a successful
    IMAP test (``state.last_login_at`` is set and ``state.last_error`` is
    not ``auth_failed``). Otherwise the reason is shown (#1628).

    HTMX sends Continue and gets only the reason, for the slot above the button:
    a new page would clear a typed app password, which Google shows once.
    Without HTMX the answer is the whole page, or a plain redirect.

    On success this redirects to the connections gate; the sentinel is not
    written here — that responsibility moved to the connections gate (#571).
    """
    templates = request.app.state.templates
    htmx = bool(request.headers.get("HX-Request"))
    reason = None
    if gmail_imap.load_config() is None:
        reason = _NOT_SAVED
    else:
        state = gmail_imap.load_state()
        if not state.last_login_at or state.last_error == "auth_failed":
            reason = _NOT_SIGNED_IN

    if reason is None:
        location = f"/onboarding/connections/{session_id}/"
        if htmx:
            return Response(status_code=200, headers={"HX-Redirect": location})
        return RedirectResponse(location, status_code=303)
    if htmx:
        return templates.TemplateResponse(
            request=request, name="gmail_config/_validation_error.html", context={"validation_error": reason}
        )
    return templates.TemplateResponse(
        request=request,
        name="onboarding_gmail_config/index.html",
        context=_ctx(request, session_id=session_id, status=_derive_status(), validation_error=reason),
        status_code=400,
    )
