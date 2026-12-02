"""Public ``/gmail-link/{token}``: where a mailbox owner enters their own Gmail app password (#1077).

The person who runs this findajob sends the owner a single-use link. The owner opens it
WITHOUT the sign-in (``findajob.web.auth`` lets exactly this path shape through while a
sign-in pair is in force), reads what findajob will do with their mail, and enters their
address and app password. findajob checks the password with Google, then saves it.

This is a credential page. The rules, each pinned by ``tests/test_gmail_link_routes.py``:

- Over plain http the page refuses before it looks at the token (no revoke, no counter),
  unless the operator turned on the private-network opt-out.
- Every token that is not usable gets one byte-identical 404 page, so the page does not
  say whether a token ever existed, expired, was used or was cancelled.
- A GET never changes a counter (link scanners prefetch). A POST claims an attempt
  BEFORE it talks to Google, so parallel posts cannot exceed the attempt cap.
- The app password is never rendered, never logged and never put in an event. Neither
  is the address or the token: an event carries only ``link_id`` and booleans.
- The route never raises ``HTTPException``; a missing form field renders the form again.
- No script, no stylesheet link and no instance data on the page, and the page sets its
  own strict Content-Security-Policy, which ``SecurityHeadersMiddleware`` leaves alone.
"""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import HTMLResponse

from findajob import gmail_credential_links as links
from findajob import gmail_imap, gmail_setup
from findajob.audit import log_event
from findajob.web import constants
from findajob.web.routes.materials import get_db

router = APIRouter()

# Every response carries these. ``same-origin`` (not ``no-referrer``): under ``no-referrer``
# a browser sends ``Origin: null`` on the page's own form post, and one without
# ``Sec-Fetch-Site`` then fails the cross-site check. No Referer ever leaves this origin.
# The CSP is the page's own and is deliberately stricter than
# the app-wide one: no script of any kind, forms post only to this origin.
SECURITY_HEADERS = {
    "Referrer-Policy": "same-origin",
    "Cache-Control": "no-store",
    "X-Robots-Tag": "noindex, nofollow",
    "X-Frame-Options": "DENY",
    "Content-Security-Policy": (
        "default-src 'none'; style-src 'unsafe-inline'; img-src 'self'; "
        "form-action 'self'; base-uri 'none'; frame-ancestors 'none'"
    ),
}

_REJECTED_MSG = (
    "Google did not accept that address and app password. Check both and try again, or create a new "
    "app password at myaccount.google.com/apppasswords. After a few more wrong tries this link stops working."
)
_UNREACHABLE_MSG = "findajob could not reach Gmail just now. Wait a few minutes and try again."

_TWO_DAYS_SECONDS = 48 * 3600


def expires_in_text(expires_at: str, *, now: datetime | None = None) -> str:
    """How long the link still works, for the owner: ``"3 days"`` or ``"5 hours"``.

    ``expires_at`` is SQLite ``datetime('now')`` text (naive UTC). From 48 hours up the
    answer is whole days, below that whole hours, never less than ``"1 hour"``. Both round
    to the nearest unit, so a link made for 3 days still reads ``"3 days"`` a moment later.
    The text carries no date, no zone and no "UTC".
    """
    current = now if now is not None else datetime.now(UTC)
    expiry = datetime.strptime(expires_at, "%Y-%m-%d %H:%M:%S").replace(tzinfo=UTC)
    seconds = (expiry - current).total_seconds()
    if seconds >= _TWO_DAYS_SECONDS:
        days = int(seconds / 86400 + 0.5)
        return f"{days} days"
    hours = max(1, int(seconds / 3600 + 0.5))
    return "1 hour" if hours == 1 else f"{hours} hours"


def _log(event: str, **fields: object) -> None:
    """Best-effort event log: a full log volume must not turn a saved password into a 500.

    Callers pass only ``link_id`` and booleans, never an address, password or token.
    """
    try:
        log_event(event, **fields)
    except OSError:
        pass


def _render(request: Request, name: str, context: dict[str, Any], status_code: int = 200) -> HTMLResponse:
    return request.app.state.templates.TemplateResponse(
        request=request,
        name=name,
        context=context,
        status_code=status_code,
        headers=SECURITY_HEADERS,
    )


def _invalid(request: Request) -> HTMLResponse:
    """The one page for every unusable token. Takes nothing about the link, on purpose."""
    return _render(request, "gmail_link/invalid.html", {}, status_code=404)


def _form(request: Request, link: links.Link, *, error: str | None = None, status_code: int = 200) -> HTMLResponse:
    return _render(
        request,
        "gmail_link/form.html",
        {
            "senders": link.sender_allowlist,
            "expires_in": expires_in_text(link.expires_at),
            "error": error,
            "github_blob_url": constants.github_blob_url,
        },
        status_code=status_code,
    )


def _https_required(request: Request) -> HTMLResponse:
    return _render(request, "gmail_link/https_required.html", {}, status_code=403)


def _secure(request: Request) -> bool:
    # uvicorn runs with --proxy-headers, so behind a TLS proxy the scheme already follows
    # X-Forwarded-Proto. This stops accidental plain-http use, not a client that spoofs it.
    return request.url.scheme == "https" or links.http_override_on()


@router.get("/gmail-link/{token}", response_class=HTMLResponse)
def get_gmail_link(
    token: str,
    request: Request,
    db: sqlite3.Connection = Depends(get_db),  # noqa: B008
) -> HTMLResponse:
    if not _secure(request):
        return _https_required(request)
    link = links.check(db, token)
    if link is None:
        return _invalid(request)
    return _form(request, link)


@router.post("/gmail-link/{token}", response_class=HTMLResponse)
def post_gmail_link(
    token: str,
    request: Request,
    address: str = Form(""),
    app_password: str = Form(""),
    db: sqlite3.Connection = Depends(get_db),  # noqa: B008
) -> HTMLResponse:
    if not _secure(request):
        return _https_required(request)
    link = links.check(db, token)
    if link is None:
        return _invalid(request)

    err = gmail_setup.validate_credentials(address, app_password, allow_blank_password=False, owner=True)
    if err:
        return _form(request, link, error=err, status_code=400)

    # Claim the attempt before talking to Google: parallel posts cannot exceed the cap.
    if not links.claim_attempt(db, token):
        return _invalid(request)
    password = gmail_setup.normalize_password(app_password)
    result = gmail_setup.check_login_only(address, password, link.sender_allowlist)

    if result == gmail_imap.TestResult.AUTH_FAILED:
        revoked = links.end_failed_attempt(db, token, password_rejected=True)
        _log("gmail_credential_link_password_rejected", link_id=link.id, revoked=revoked)
        if revoked:
            return _invalid(request)
        return _form(request, link, error=_REJECTED_MSG, status_code=400)

    if result != gmail_imap.TestResult.SUCCESS:
        revoked = links.end_failed_attempt(db, token, password_rejected=False)
        _log("gmail_credential_link_unreachable", link_id=link.id, revoked=revoked)
        if revoked:
            return _invalid(request)
        return _form(request, link, error=_UNREACHABLE_MSG, status_code=503)

    if not links.consume(db, token):
        return _invalid(request)
    try:
        gmail_setup.write_verified(address, password, link.sender_allowlist)
    except OSError:
        # The link is used up and Google accepted the password, but nothing was saved.
        # Say so, never the error text, which may carry a path.
        _log("gmail_credential_link_save_failed", link_id=link.id)
        return _render(request, "gmail_link/save_failed.html", {}, status_code=500)
    _log("gmail_credential_link_used", link_id=link.id)
    return _render(request, "gmail_link/done.html", {})
