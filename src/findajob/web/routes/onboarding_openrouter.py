"""Connect OpenRouter: sign-in start, callback and the paste-the-code fallback (#1355).

``POST /onboarding/openrouter/start`` sends the browser to OpenRouter with a
one-time ``state``. OpenRouter returns to ``GET /onboarding/openrouter/callback``,
or, for an instance whose address it will not return to, the person copies a
code from OpenRouter and submits it at ``/onboarding/openrouter/paste``.

These routes are a security gate and are reachable before the app's auth is
configured (the same exposure as ``POST /onboarding/keys``). The rules:

- A refused state (unknown, used, expired, mismatched) saves nothing and never
  reaches the code exchange.
- A key is saved only when OpenRouter accepts it, through :func:`save_keys`, the
  same path a pasted key takes.
- Every answer to the code-bearing request is a ``303`` to
  ``/onboarding/?connect=<outcome>``, a fixed string. The code never stays in
  the address bar, and no input is ever reflected.
- Logs carry only an outcome, a refusal reason or an exchange kind, never the
  code, the verifier, the state or the key.
"""

from __future__ import annotations

import re
from pathlib import Path

from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from findajob import openrouter_credits
from findajob.audit import log_event
from findajob.onboarding import openrouter_connect
from findajob.onboarding.keys import save_keys
from findajob.paths import configured_web_url

router = APIRouter()

_CALLBACK_PATH = "/onboarding/openrouter/callback"


def _redirect(outcome: str) -> RedirectResponse:
    # ``outcome`` is always one of four literals from this module, never input.
    return RedirectResponse(url=f"/onboarding/?connect={outcome}", status_code=303)


def _log(event: str, **fields: object) -> None:
    """Best-effort event log: a full or read-only log volume must not turn a saved key into a 500."""
    try:
        log_event(event, **fields)
    except OSError:
        pass


_HOST_RE = re.compile(r"^(?:[A-Za-z0-9.-]+|\[[0-9A-Fa-f:.]+\])(?::[0-9]{1,5})?$")


def _callback_url(request: Request) -> str:
    # The configured address wins: it does not depend on headers a client can send.
    configured = configured_web_url(Path(request.app.state.base_root) / "data" / ".env")
    if configured:
        return f"{configured}{_CALLBACK_PATH}"
    # Otherwise the scheme follows X-Forwarded-Proto (uvicorn runs with --proxy-headers).
    # The host is the first X-Forwarded-Host when a proxy rewrote Host, the same
    # rule the cross-site check uses; a value that is not a plain host[:port] is
    # ignored, because the URL goes to OpenRouter and back to the browser.
    host = request.url.netloc
    forwarded = request.headers.get("x-forwarded-host")
    if forwarded:
        first = forwarded.split(",", 1)[0].strip()
        if _HOST_RE.fullmatch(first):
            host = first
    return f"{request.url.scheme}://{host}{_CALLBACK_PATH}"


def _finish(
    base_root: Path,
    *,
    state: str,
    code: str,
    mode: openrouter_connect.Mode,
    callback_url: str | None,
) -> RedirectResponse:
    """Claim the state, trade the code for a key, check it, save it; always redirect."""
    try:
        claimed = openrouter_connect.claim(base_root, state, mode=mode, callback_url=callback_url)
    except OSError:
        # The store could not be written (disk full, read-only data/). Nothing was
        # exchanged. Neither the error text nor a traceback is logged.
        _log("openrouter_connect_failed", stage="claim", kind="io", mode=mode)
        return _redirect("failed")
    if isinstance(claimed, openrouter_connect.ClaimRefused):
        _log("openrouter_connect_refused", reason=claimed.reason, mode=mode)
        return _redirect("refused")

    try:
        key = openrouter_connect.exchange(code.strip(), claimed)
    except openrouter_connect.ExchangeFailed as exc:
        _log("openrouter_connect_failed", stage="exchange", kind=exc.kind, mode=mode)
        return _redirect("failed")

    check = openrouter_credits.check_key(key)
    if check.status == "rejected":
        _log("openrouter_connect_failed", stage="key_check", kind="rejected", mode=mode)
        return _redirect("failed")

    try:
        save_keys(base_root, openrouter_api_key=key)
    except ValueError:
        # A value that cannot be stored as one env line. The text of the error is
        # not logged: it is not needed and must never be able to carry the key.
        _log("openrouter_connect_failed", stage="save", kind="unstorable", mode=mode)
        return _redirect("failed")
    except OSError:
        # data/.env could not be written. As above, no error text is logged.
        _log("openrouter_connect_failed", stage="save", kind="io", mode=mode)
        return _redirect("failed")

    no_credit = openrouter_credits.has_no_credit(key, check.info) is True
    _log("openrouter_connect_saved", no_credit=no_credit, mode=mode)
    return _redirect("no_credit" if no_credit else "ok")


@router.post("/onboarding/openrouter/start", response_model=None)
def openrouter_start(request: Request) -> RedirectResponse:
    """Begin the sign-in and send the browser to OpenRouter."""
    callback_url = _callback_url(request)
    try:
        pending = openrouter_connect.begin(request.app.state.base_root, mode="callback", callback_url=callback_url)
    except OSError:
        _log("openrouter_connect_failed", stage="begin", kind="io", mode="callback")
        return _redirect("failed")
    _log("openrouter_connect_started", mode="callback")
    return RedirectResponse(url=openrouter_connect.auth_url(pending, callback_url), status_code=303)


@router.get("/onboarding/openrouter/callback", response_model=None)
def openrouter_callback(request: Request, code: str = "", state: str = "") -> RedirectResponse:
    """OpenRouter's return: finish the sign-in, then redirect so the code leaves the address bar."""
    return _finish(
        request.app.state.base_root,
        state=state,
        code=code,
        mode="callback",
        callback_url=_callback_url(request),
    )


@router.get("/onboarding/openrouter/paste", response_model=None)
def openrouter_paste_page(request: Request) -> HTMLResponse | RedirectResponse:
    """The paste-the-code page: a link to OpenRouter's sign-in and a field for its code."""
    try:
        pending = openrouter_connect.begin(request.app.state.base_root, mode="paste")
    except OSError:
        _log("openrouter_connect_failed", stage="begin", kind="io", mode="paste")
        return _redirect("failed")
    _log("openrouter_connect_started", mode="paste")
    response = request.app.state.templates.TemplateResponse(
        request=request,
        name="onboarding/openrouter_paste.html",
        context={
            "auth_url": openrouter_connect.auth_url(pending, None),
            "state": pending.state,
        },
    )
    # The page carries a live single-use state; keep it out of caches.
    response.headers["Cache-Control"] = "no-store"
    return response


@router.post("/onboarding/openrouter/paste", response_model=None)
def openrouter_paste(request: Request, state: str = Form(default=""), code: str = Form(default="")) -> RedirectResponse:
    """Finish a paste-mode sign-in with the code the person copied."""
    return _finish(request.app.state.base_root, state=state, code=code, mode="paste", callback_url=None)
