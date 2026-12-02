# src/findajob/web/routes/update.py
"""Dashboard 'Update now' button → delegate to Watchtower (#1017).

A single container cannot recreate itself; this proxies to the operator's
opt-in Watchtower HTTP API and redirects back to the dashboard with a result
flag the banner surfaces as a one-line confirmation."""

from __future__ import annotations

from fastapi import APIRouter
from fastapi.responses import RedirectResponse

from findajob.audit import log_event
from findajob.web import watchtower

router = APIRouter()


@router.post("/update/now")
def update_now() -> RedirectResponse:
    if watchtower.watchtower_button_enabled() and not watchtower.watchtower_token_usable():
        # Say why, rather than a bare failure: the token itself is the problem. The page
        # stays plain for whoever opens it; the setting's name goes to the log only.
        log_event("watchtower_token_unusable", env_var="FINDAJOB_WATCHTOWER_HTTP_TOKEN")
        return RedirectResponse(url="/board/dashboard?update_bad_token=1", status_code=303)
    ok = watchtower.trigger_watchtower_update()
    flag = "update_triggered" if ok else "update_failed"
    return RedirectResponse(url=f"/board/dashboard?{flag}=1", status_code=303)
