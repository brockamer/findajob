"""Routes for /config/gmail/{,save,test,disconnect}.

The disclosure banner rendered on this page is the single source of truth
for findajob's user-facing Gmail-access claims. The transparency contract
(#330) is pinned as executable assertions in
tests/test_transparency_invariants.py.
"""

from __future__ import annotations

from pathlib import Path

from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse

from findajob import gmail_imap, gmail_setup
from findajob.web import constants

router = APIRouter()


def _ctx(request: Request, *, status: str) -> dict:
    return {
        "config": gmail_imap.load_config(),
        "state": gmail_imap.load_state(),
        "status": status,
        "github_blob_url": constants.github_blob_url,
    }


def _error_response(request: Request, message: str) -> HTMLResponse:
    """Swap only the card's error slot, so the form keeps what the user typed.

    Re-rendering the whole card would clear the typed app password, and putting
    it back would send it to the browser in the response HTML.
    """
    return request.app.state.templates.TemplateResponse(
        request=request,
        name="gmail_config/_validation_error.html",
        context={"validation_error": message},
        headers={"HX-Retarget": "#gmail-config-error", "HX-Reswap": "innerHTML"},
    )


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


@router.get("/config/gmail/", response_class=HTMLResponse)
def get_gmail_config(request: Request) -> HTMLResponse:
    templates = request.app.state.templates
    return templates.TemplateResponse(
        request=request,
        name="gmail_config/index.html",
        context=_ctx(request, status=_derive_status()),
    )


@router.post("/config/gmail/save", response_class=HTMLResponse)
def save_gmail_config(
    request: Request,
    address: str = Form(...),
    app_password: str = Form(""),
    sender_allowlist: str = Form(...),
) -> HTMLResponse:
    templates = request.app.state.templates
    old = gmail_imap.load_config()
    # The card never renders the saved password, so a blank field means "keep it".
    if not app_password.strip() and old is not None:
        app_password = old.app_password
    err = gmail_setup.validate_credentials(address, app_password, allow_blank_password=False)
    if err:
        return _error_response(request, err)
    senders, err = gmail_setup.parse_senders(sender_allowlist)
    if err:
        return _error_response(request, err)
    cfg = gmail_imap.GmailConfig(
        address=address,
        app_password=gmail_setup.normalize_password(app_password),
        sender_allowlist=senders,
        configured_at=gmail_setup.now_iso(),
    )
    gmail_imap.save_config(cfg)
    status = gmail_setup.run_login_test(cfg) if gmail_setup.creds_changed(old, cfg) else "saved_untested"
    return templates.TemplateResponse(
        request=request,
        name="gmail_config/_card.html",
        context=_ctx(request, status=status),
    )


@router.post("/config/gmail/test", response_class=HTMLResponse)
def test_gmail_config(request: Request) -> HTMLResponse:
    templates = request.app.state.templates
    cfg = gmail_imap.load_config()
    if cfg is None:
        return _error_response(request, "Save credentials before testing.")
    status = gmail_setup.run_login_test(cfg)
    return templates.TemplateResponse(
        request=request,
        name="gmail_config/_card.html",
        context=_ctx(request, status=status),
    )


@router.post("/config/gmail/disconnect", response_class=HTMLResponse)
def disconnect_gmail_config(request: Request) -> HTMLResponse:
    templates = request.app.state.templates
    for path in (gmail_imap.GMAIL_CONFIG_PATH, gmail_imap.GMAIL_STATE_PATH):
        p = Path(path)
        if p.exists():
            p.unlink()
    return templates.TemplateResponse(
        request=request,
        name="gmail_config/_card.html",
        context=_ctx(request, status="off"),
    )
