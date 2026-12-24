"""Routes for /config/gmail/{,save,test,disconnect}.

The disclosure banner rendered on this page is the single source of truth
for findajob's user-facing Gmail-access claims. The transparency contract
(#330) is pinned as executable assertions in
tests/test_transparency_invariants.py.
"""

from __future__ import annotations

import sqlite3
from dataclasses import replace
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import HTMLResponse

from findajob import gmail_credential_links as links
from findajob import gmail_imap, gmail_setup
from findajob.audit import log_event
from findajob.timeutil import local_zoneinfo, parse_utc
from findajob.web import constants
from findajob.web.auth import pair_in_force
from findajob.web.instance_origin import instance_origin
from findajob.web.routes.materials import get_db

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


# Operator panel for the single-use setup link (#1077). The form posts the hours value.
_TTL_CHOICES: tuple[tuple[int, str], ...] = ((24, "1 day"), (72, "3 days"), (168, "7 days"))
_TTL_ERROR = "Choose how long the link lasts."
_REVOKE_REASON_TEXT = {
    "operator": "You cancelled it.",
    "replaced": "A newer link replaced it.",
    "failed_passwords": "Too many wrong passwords were tried.",
    "attempt_limit": "It reached the limit on tries.",
    "restore": "A restore from backup cancelled it.",
}


def _local_time(value: str | None) -> str:
    """A stored UTC stamp in the instance's own zone, as ``2026-12-31 12:30 PST``."""
    moment = parse_utc(value)
    if moment is None:
        return value or ""
    try:
        zone = local_zoneinfo()
    except (ZoneInfoNotFoundError, ValueError):
        zone = ZoneInfo("UTC")
    return moment.astimezone(zone).strftime("%Y-%m-%d %H:%M %Z")


def _log(event: str, **fields: object) -> None:
    """Best-effort: a full log volume must not turn a created link into a 500. No token, no URL."""
    try:
        log_event(event, **fields)
    except OSError:
        pass


def _link_view(link: links.Link | None) -> dict[str, Any] | None:
    if link is None:
        return None
    if link.state == "used":
        when = link.used_at
    elif link.state == "revoked":
        when = link.revoked_at
    else:
        when = link.expires_at
    return {
        "state": link.state,
        "when": _local_time(when),
        "reason_text": _REVOKE_REASON_TEXT.get(link.revoked_reason or "", "") if link.state == "revoked" else "",
    }


def _http_blocked(origin: str) -> bool:
    return not origin.startswith("https://") and not links.http_override_on()


def link_panel_context(
    request: Request,
    db: sqlite3.Connection,
    *,
    new_link_url: str | None = None,
    error: str | None = None,
    senders_text: str | None = None,
    ttl_selected: int = links.DEFAULT_TTL_HOURS,
) -> dict[str, Any]:
    """Everything ``_link_panel.html`` needs, under the single key ``link_panel``."""
    origin = instance_origin(request)
    config = gmail_imap.load_config()
    if senders_text is None:
        senders = (config.sender_allowlist if config else None) or [gmail_setup.DEFAULT_SENDER]
        senders_text = "\n".join(senders)
    return {
        "link_panel": {
            "in_force": pair_in_force(request.app.state),
            "origin": origin.origin,
            "origin_configured": origin.configured,
            "http_blocked": _http_blocked(origin.origin),
            "override_on": links.http_override_on(),
            "connected": config is not None,
            "link": _link_view(links.latest(db)),
            "senders_text": senders_text,
            "ttl_choices": _TTL_CHOICES,
            "ttl_selected": ttl_selected,
            "new_link_url": new_link_url,
            "error": error,
        }
    }


def _panel_response(request: Request, context: dict[str, Any]) -> HTMLResponse:
    # no-store: the response may carry the one-time link, and neither it nor the status may be cached.
    return request.app.state.templates.TemplateResponse(
        request=request,
        name="gmail_config/_link_panel.html",
        context=context,
        headers={"Cache-Control": "no-store"},
    )


@router.get("/config/gmail/", response_class=HTMLResponse)
def get_gmail_config(
    request: Request,
    db: sqlite3.Connection = Depends(get_db),  # noqa: B008
) -> HTMLResponse:
    templates = request.app.state.templates
    return templates.TemplateResponse(
        request=request,
        name="gmail_config/index.html",
        context={**_ctx(request, status=_derive_status()), **link_panel_context(request, db)},
    )


@router.post("/config/gmail/link", response_class=HTMLResponse)
def create_gmail_link(
    request: Request,
    db: sqlite3.Connection = Depends(get_db),  # noqa: B008
    sender_allowlist: str = Form(""),
    ttl_hours: str = Form(""),
) -> HTMLResponse:
    # Nothing is created without a sign-in pair or over plain http. The panel already says why,
    # so these refusals add no error line of their own.
    origin = instance_origin(request)
    if not pair_in_force(request.app.state) or _http_blocked(origin.origin):
        return _panel_response(request, link_panel_context(request, db))
    chosen = next((hours for hours, _ in _TTL_CHOICES if str(hours) == ttl_hours.strip()), None)
    senders, sender_error = gmail_setup.parse_senders(sender_allowlist)
    error = sender_error or (None if chosen is not None else _TTL_ERROR)
    if error:
        return _panel_response(
            request,
            link_panel_context(
                request,
                db,
                error=error,
                senders_text=sender_allowlist,
                ttl_selected=chosen or links.DEFAULT_TTL_HOURS,
            ),
        )
    assert chosen is not None
    link_id, token = links.create_link(db, sender_allowlist=senders, ttl_hours=chosen)
    _log("gmail_credential_link_created", link_id=link_id, ttl_hours=chosen)
    # The origin rule, never request.base_url: that follows a client-sent Host header.
    url = f"{origin.origin}/gmail-link/{token}"
    return _panel_response(request, link_panel_context(request, db, new_link_url=url, ttl_selected=chosen))


@router.post("/config/gmail/link/revoke", response_class=HTMLResponse)
def revoke_gmail_link(
    request: Request,
    db: sqlite3.Connection = Depends(get_db),  # noqa: B008
) -> HTMLResponse:
    count = links.revoke_outstanding(db, reason="operator")
    _log("gmail_credential_link_revoked", count=count, reason="operator")
    return _panel_response(request, link_panel_context(request, db))


@router.post("/config/gmail/save", response_class=HTMLResponse)
def save_gmail_config(
    request: Request,
    # Not required: FastAPI answers 422 to a blank required field, and the messages below never show.
    address: str = Form(""),
    app_password: str = Form(""),
    sender_allowlist: str = Form(""),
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
        rejection_sender_allowlist=gmail_setup.rejection_senders(old),
    )
    changed = gmail_setup.creds_changed(old, cfg)
    if old is None or old.address.lower() != cfg.address.lower():
        # A different mailbox (#1435): the saved read position belongs to the old one.
        # Start fresh before the config points at the new mailbox, as the setup link
        # does (gmail_setup.write_verified); the login test below sets last_login_at.
        gmail_imap.save_state(gmail_imap.GmailState())
    elif changed:
        # Same mailbox, new password (#1206): the saved login result is the old password's. Every
        # page derives its status from it, and the test below saves none when Gmail can't be reached.
        gmail_imap.save_state(replace(gmail_imap.load_state(), last_login_at=None, last_error=None))
    gmail_imap.save_config(cfg)
    status = gmail_setup.run_login_test(cfg) if changed else _derive_status()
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
