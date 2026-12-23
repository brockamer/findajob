"""HTTP Basic Auth middleware for internet-exposed findajob instances (#327).

The pair is ``FINDAJOB_AUTH_USER`` / ``FINDAJOB_AUTH_PASS``, read at start-up by
:func:`findajob.web.auth_env.resolve_auth_pair`: a complete pair in ``data/.env``
first, then the process environment. With a pair, every request to a
non-allowlisted path must present matching HTTP Basic Auth credentials or gets
401. With no pair, every request passes through. When ``data/.env`` exists but
cannot be read and the environment holds no pair, every non-allowlisted request
gets 503, because the file may hold a pair that is not known.

Threat model: drive-by scanning of internet-exposed instances. Defense
layers upstream are TLS termination + geo-IP restriction. This is
shared-secret auth, not identity.

One path is conditionally exempt (#1077): exactly ``/gmail-link/<token>``, a single
segment of ``[A-Za-z0-9_-]{1,64}``, on GET and POST. It skips sign-in only while a
complete pair is in force and readable (:func:`pair_in_force`), because the page there
lets a mailbox owner enter their own Gmail app password without the instance login. In
every other state (no pair, half a pair, ``data/.env`` unreadable with no pair in the
environment) that path gets a bare 503 and is never passed on, so a link cannot open an
instance that is not behind a login. Every other path shape under ``/gmail-link/`` keeps
the normal gate. While the pair is in force, a POST there is also refused before its body
is read unless it has no ``Transfer-Encoding`` header, declares a ``Content-Length`` of at
most ``LINK_MAX_BODY`` (16 KiB; 411 when a ``Transfer-Encoding`` is present or the length
is missing or malformed, 413 when over) and is ``application/x-www-form-urlencoded`` (415
otherwise). The refusal is the
same plain text as the 503, with ``Cache-Control: no-store``, and logs nothing.

A request whose credentials were verified here carries ``scope["findajob.signed_in"]``.
Code further in reads that flag to tell a signed-in request from one that passed through
because no pair was set.
"""

from __future__ import annotations

import base64
import hmac
import logging
import re
import secrets
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import Response
from starlette.types import ASGIApp

from findajob.env_file import set_vars
from findajob.web.auth_env import resolve_auth_pair
from findajob.web.restore_proof import SIGNED_IN_KEY

logger = logging.getLogger(__name__)

_ALLOWLIST_PREFIXES: tuple[str, ...] = ("/static/",)
_ALLOWLIST_EXACT: frozenset[str] = frozenset({"/healthz", "/favicon.ico"})

# Matched with ``fullmatch`` against the decoded request path, so a trailing dot, a second
# segment or a percent-decoded non-ASCII character falls out of the class.
_LINK_PATH_RE = re.compile(r"/gmail-link/[A-Za-z0-9_-]{1,64}")
LINK_MAX_BODY = 16384
LINK_UNAVAILABLE_TEXT = "This link can't be used right now. Ask the person who sent it to you."


def pair_in_force(state: Any) -> bool:
    """A complete pair is enforced and readable: the only state in which the link path may skip sign-in."""
    return (
        bool(getattr(state, "auth_user", ""))
        and bool(getattr(state, "auth_pass", ""))
        and not getattr(state, "auth_unavailable", False)
    )


def _link_refusal(status: int) -> Response:
    return Response(
        content=LINK_UNAVAILABLE_TEXT,
        status_code=status,
        media_type="text/plain; charset=utf-8",
        headers={"Cache-Control": "no-store"},
    )


def _link_body_refusal(headers: Any, max_body: int = LINK_MAX_BODY) -> int | None:
    """The status that refuses a small-form POST before its body is read, or ``None``.

    411 for any ``Transfer-Encoding`` header (the body would not be framed by the declared
    length, whichever HTTP parser runs) and for a missing or malformed ``Content-Length``,
    413 above ``max_body``, 415 for any media type but urlencoded form data.
    """
    if "transfer-encoding" in headers:
        return 411
    length = headers.get("content-length")
    if length is None or not (length.isascii() and length.isdigit()):
        return 411
    if int(length) > max_body:
        return 413
    media_type = headers.get("content-type", "").split(";", 1)[0].strip().lower()
    if media_type != "application/x-www-form-urlencoded":
        return 415
    return None


class BasicAuthMiddleware(BaseHTTPMiddleware):
    """Always-installed middleware that reads credentials from ``app.state``.

    When ``app.state.auth_user`` and ``app.state.auth_pass`` are both
    non-empty, every non-allowlisted request must present matching HTTP
    Basic Auth credentials.  When either is falsy the middleware passes
    through — identical to not having auth installed at all.

    This dynamic approach lets the onboarding flow set credentials at
    runtime (writing to ``app.state`` + ``data/.env``) without a
    container restart (#895).
    """

    def __init__(
        self,
        app: ASGIApp,
        *,
        realm: str = "findajob",
    ) -> None:
        super().__init__(app)
        self._challenge = f'Basic realm="{realm}"'

    async def dispatch(
        self,
        request: Request,
        call_next: Callable[[Request], Awaitable[Response]],
    ) -> Response:
        if _is_allowlisted(request.url.path):
            return await call_next(request)
        if request.method in ("GET", "POST") and _LINK_PATH_RE.fullmatch(request.url.path):
            if not pair_in_force(request.app.state):
                return _link_refusal(503)
            if request.method == "POST":
                refused = _link_body_refusal(request.headers)
                if refused:
                    return _link_refusal(refused)
            return await call_next(request)
        if getattr(request.app.state, "auth_unavailable", False):
            return Response(
                content="Service unavailable: the sign-in settings could not be read. See the server log.",
                status_code=503,
                media_type="text/plain",
            )
        user = getattr(request.app.state, "auth_user", "")
        pw = getattr(request.app.state, "auth_pass", "")
        if not user or not pw:
            return await call_next(request)
        if not self._authorized(request, user.encode("utf-8"), pw.encode("utf-8")):
            return Response(
                content="Unauthorized",
                status_code=401,
                headers={"WWW-Authenticate": self._challenge},
                media_type="text/plain",
            )
        request.scope[SIGNED_IN_KEY] = True
        return await call_next(request)

    def _authorized(self, request: Request, expected_user: bytes, expected_pw: bytes) -> bool:
        header = request.headers.get("authorization", "")
        if not header.lower().startswith("basic "):
            return False
        try:
            decoded = base64.b64decode(header[6:].strip(), validate=True)
        except ValueError:
            return False
        if b":" not in decoded:
            return False
        user, _, pw = decoded.partition(b":")
        # Constant time over both fields: run both comparisons, combine without
        # short-circuit.
        user_ok = hmac.compare_digest(user, expected_user)
        pw_ok = hmac.compare_digest(pw, expected_pw)
        return user_ok & pw_ok


def _is_allowlisted(path: str) -> bool:
    if path in _ALLOWLIST_EXACT:
        return True
    return any(path.startswith(p) for p in _ALLOWLIST_PREFIXES)


def refresh_auth_from_state(state: Any, base_root: Path) -> None:
    """Re-read the pair after something replaced ``data/.env`` in a running process.

    Called at the end of a successful restore. A complete pair (resolved as at
    start-up) is enforced at once and any setup token is cleared. An unreadable
    ``data/.env`` with no pair in force turns on the 503 state. A gate that is
    already on is never turned off: when the restored file holds no complete pair,
    the pair in force is written back to it, so the next start enforces it too.
    """
    pair = resolve_auth_pair(base_root)
    if pair.complete:
        state.auth_user = pair.user
        state.auth_pass = pair.password
        state.setup_token = ""
        state.auth_unavailable = False
        logger.info("basic auth: ENABLED (pair re-read from %s)", pair.source)
        return
    live_user = getattr(state, "auth_user", "")
    live_pw = getattr(state, "auth_pass", "")
    if live_user and live_pw and not pair.env_file_unreadable:
        try:
            # The file only: the process already enforces this pair from app.state.
            set_vars(base_root / "data" / ".env", {"FINDAJOB_AUTH_USER": live_user, "FINDAJOB_AUTH_PASS": live_pw})
        except (OSError, ValueError):
            logger.exception("basic auth: could not write the pair in force back to %s", base_root / "data" / ".env")
        else:
            logger.info("basic auth: the restored data/.env held no complete pair; the pair in force was kept")
        return
    if pair.env_file_unreadable and not (getattr(state, "auth_user", "") and getattr(state, "auth_pass", "")):
        state.setup_token = ""
        state.auth_unavailable = True
        logger.error(
            "basic auth: %s could not be read; refusing requests with 503; make the file readable, then restart",
            base_root / "data" / ".env",
        )


def install_basic_auth(
    app: ASGIApp,
    *,
    username: str | None = None,
    password: str | None = None,
    base_root: Path | None = None,
) -> bool:
    """Always add ``BasicAuthMiddleware`` and seed ``app.state`` credentials.

    With no ``username`` / ``password`` kwargs, the pair comes from
    :func:`findajob.web.auth_env.resolve_auth_pair`: ``<base_root>/data/.env``
    first, then ``FINDAJOB_AUTH_USER`` / ``FINDAJOB_AUTH_PASS`` in the
    environment.  Returns True when a pair was found at startup, False
    otherwise.

    The middleware is installed unconditionally — when both
    ``app.state.auth_user`` and ``app.state.auth_pass`` are falsy it
    passes through (no auth enforced).  This lets the onboarding flow
    set credentials at runtime without a container restart (#895).
    """
    app.state.auth_unavailable = False  # type: ignore[attr-defined]
    if username is not None or password is not None:
        user = (username or "").strip()
        pw = (password or "").strip()
        source = "arguments"
    else:
        pair = resolve_auth_pair(base_root)
        user, pw, source = pair.user, pair.password, pair.source
        if pair.env_file_unreadable:
            env_path = (base_root or Path(".")) / "data" / ".env"
            if pair.complete:
                logger.error(
                    "basic auth: %s could not be read; using the pair from the environment",
                    env_path,
                )
            else:
                logger.error(
                    "basic auth: %s could not be read and the environment holds no pair; "
                    "refusing every request but /healthz with 503; make the file readable, then restart",
                    env_path,
                )
                app.state.auth_user = ""  # type: ignore[attr-defined]
                app.state.auth_pass = ""  # type: ignore[attr-defined]
                app.state.setup_token = ""  # type: ignore[attr-defined]
                app.state.auth_unavailable = True  # type: ignore[attr-defined]
                app.add_middleware(BasicAuthMiddleware)  # type: ignore[attr-defined]
                return False

    app.state.auth_user = user  # type: ignore[attr-defined]
    app.state.auth_pass = pw  # type: ignore[attr-defined]
    app.state.setup_token = ""  # type: ignore[attr-defined]
    app.add_middleware(BasicAuthMiddleware)  # type: ignore[attr-defined]

    if user and pw:
        logger.info("basic auth: ENABLED (FINDAJOB_AUTH_USER + FINDAJOB_AUTH_PASS both set, from %s)", source)
        if ":" in user:
            logger.warning(
                "basic auth: FINDAJOB_AUTH_USER contains ':', which HTTP Basic Auth cannot carry; "
                "no login can succeed until it is changed"
            )
        return True

    # Middleware is fail-open below this point — generate a one-time setup
    # token (#895 advisor finding) so /onboarding/auth requires log-level
    # access to complete.  Covers both no-creds and partial-creds branches
    # — a typo'd compose.yaml leaving only USER or PASS set was previously
    # a drive-by squat window, since the middleware passed through but no
    # token gate was active.
    token = secrets.token_urlsafe(24)
    app.state.setup_token = token  # type: ignore[attr-defined]

    if user or pw:
        which_set = "FINDAJOB_AUTH_USER" if user else "FINDAJOB_AUTH_PASS"
        which_missing = "FINDAJOB_AUTH_PASS" if user else "FINDAJOB_AUTH_USER"
        logger.warning(
            "basic auth: DISABLED — %s is set but %s is empty. Set both to enable, "
            "or unset both to silence this warning.",
            which_set,
            which_missing,
        )
        logger.info(
            "FINDAJOB_SETUP_TOKEN=%s — paste this into the onboarding auth form to set your password",
            token,
        )
        return False

    logger.info("basic auth: DISABLED (no env vars set — set via onboarding or data/.env)")
    logger.info(
        "FINDAJOB_SETUP_TOKEN=%s — paste this into the onboarding auth form to set your password",
        token,
    )
    return False
