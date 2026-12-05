# src/findajob/web/routes/update.py
"""Next steps "Update now" button → delegate to Watchtower (#1017).

A single container cannot recreate itself; this proxies to the operator's
opt-in Watchtower HTTP API and answers 303 to Next steps, where the result
shows as a one-line notice: ``done=update_started`` when the request went
through, ``action_error=update_failed`` when it did not (a token that cannot
be sent counts as a failure). Whatever a form sends as ``next``, and an HTMX
request alike, gets the same answer: the old dashboard banner that read the
result is gone."""

from __future__ import annotations

from fastapi import APIRouter
from fastapi.responses import RedirectResponse

from findajob.audit import log_event
from findajob.web import watchtower
from findajob.web.return_to import next_url

router = APIRouter()


@router.post("/update/now")
def update_now() -> RedirectResponse:
    if watchtower.watchtower_button_enabled() and not watchtower.watchtower_token_usable():
        # Say why, rather than a bare failure: the token itself is the problem. The page
        # stays plain for whoever opens it; the setting's name goes to the log only.
        log_event("watchtower_token_unusable", env_var="FINDAJOB_WATCHTOWER_HTTP_TOKEN")
        return RedirectResponse(url=next_url(error="update_failed"), status_code=303)
    ok = watchtower.trigger_watchtower_update()
    return RedirectResponse(
        url=next_url(done="update_started") if ok else next_url(error="update_failed"), status_code=303
    )
