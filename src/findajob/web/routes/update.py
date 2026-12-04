# src/findajob/web/routes/update.py
"""Dashboard 'Update now' button → delegate to Watchtower (#1017).

A single container cannot recreate itself; this proxies to the operator's
opt-in Watchtower HTTP API and redirects back to the dashboard with a result
flag the banner surfaces as a one-line confirmation.

``next=next`` (the Update now button of the Next steps card, #1406) changes the answer of a non-HTMX
request only: 303 to ``/next/`` with ``done=update_started`` or ``action_error=update_failed``. ``next``
is a name, never a URL; any other value, and every HTMX request, is answered as before."""

from __future__ import annotations

from fastapi import APIRouter, Form, Request
from fastapi.responses import RedirectResponse

from findajob.audit import log_event
from findajob.web import watchtower
from findajob.web.return_to import next_url, wants_next

router = APIRouter()


@router.post("/update/now")
def update_now(request: Request, next: str = Form("")) -> RedirectResponse:
    in_place = wants_next(next) and not request.headers.get("HX-Request")
    if watchtower.watchtower_button_enabled() and not watchtower.watchtower_token_usable():
        # Say why, rather than a bare failure: the token itself is the problem. The page
        # stays plain for whoever opens it; the setting's name goes to the log only.
        log_event("watchtower_token_unusable", env_var="FINDAJOB_WATCHTOWER_HTTP_TOKEN")
        if in_place:
            return RedirectResponse(url=next_url(error="update_failed"), status_code=303)
        return RedirectResponse(url="/board/dashboard?update_bad_token=1", status_code=303)
    ok = watchtower.trigger_watchtower_update()
    if in_place:
        return RedirectResponse(
            url=next_url(done="update_started") if ok else next_url(error="update_failed"), status_code=303
        )
    flag = "update_triggered" if ok else "update_failed"
    return RedirectResponse(url=f"/board/dashboard?{flag}=1", status_code=303)
