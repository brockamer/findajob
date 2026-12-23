"""The setup-token proof that lets a browser upload a restore without signing in.

An instance with no sign-in pair in force asks for its setup token before it
accepts a restore upload.  The token is entered in a small form of its own, and
the answer is a cookie holding a proof: ``<expiry>.<hex HMAC-SHA256>``, keyed
with the current setup token.  The cookie travels in the request headers, so the
restore gate can decide before it reads any of the upload.

Nothing is stored.  A restart or a new sign-in pair changes the token, which
ends every proof issued under the old one.
"""

from __future__ import annotations

import hashlib
import hmac
import time
from collections.abc import Iterable

from starlette.responses import Response

LIFETIME_SECONDS = 30 * 60
COOKIE_PATH = "/onboarding/restore"
_PLAIN_NAME = "findajob_restore"
# The browser accepts this name only on a Secure cookie, so it is used on https.
_SECURE_NAME = "__Secure-findajob_restore"
_PURPOSE = "findajob restore upload:"
_MAX_EXPIRY_CHARS = 12
# Set in the request scope by BasicAuthMiddleware when it has verified credentials.
SIGNED_IN_KEY = "findajob.signed_in"
# Set in the request scope by RestoreGateMiddleware when it lets an upload in.
ADMITTED_KEY = "findajob.restore_admitted"


def _now() -> float:
    return time.time()


def _mac(token: str, expiry: str) -> str:
    return hmac.new(token.encode(), (_PURPOSE + expiry).encode(), hashlib.sha256).hexdigest()


def issue(token: str, *, now: float | None = None) -> str:
    """A proof for ``token``, good for ``LIFETIME_SECONDS`` from ``now``."""
    expiry = str(int(_now() if now is None else now) + LIFETIME_SECONDS)
    return f"{expiry}.{_mac(token, expiry)}"


def verify(token: str, value: str, *, check_time: bool = True, now: float | None = None) -> bool:
    """Whether ``value`` is a proof for ``token``; ``check_time=False`` skips only the lifetime."""
    if not token:
        return False
    expiry, _, mac = value.partition(".")
    if not (expiry.isascii() and expiry.isdigit() and len(expiry) <= _MAX_EXPIRY_CHARS):
        return False
    # Compare as bytes: compare_digest raises TypeError on non-ASCII str.
    if not hmac.compare_digest(mac.encode(), _mac(token, expiry).encode()):
        return False
    if not check_time:
        return True
    current = _now() if now is None else now
    return current < int(expiry) <= current + LIFETIME_SECONDS


def has_proof(
    headers: Iterable[tuple[bytes, bytes]], token: str, *, check_time: bool = True, now: float | None = None
) -> bool:
    """Whether any proof cookie in the raw ASGI ``headers`` verifies.

    Every ``cookie`` header and every pair is tried: a browser can send several
    cookies of one name, and a parsed mapping would keep only one of them.
    """
    for key, raw in headers:
        if key.lower() != b"cookie":
            continue
        for pair in raw.decode("latin-1").split(";"):
            name, _, value = pair.strip().partition("=")
            if name in (_PLAIN_NAME, _SECURE_NAME) and verify(token, value, check_time=check_time, now=now):
                return True
    return False


def set_cookie(response: Response, token: str, *, secure: bool) -> None:
    response.set_cookie(
        _SECURE_NAME if secure else _PLAIN_NAME,
        issue(token),
        max_age=LIFETIME_SECONDS,
        path=COOKIE_PATH,
        secure=secure,
        httponly=True,
        samesite="strict",
    )


def clear_cookie(response: Response, *, secure: bool) -> None:
    response.delete_cookie(
        _SECURE_NAME if secure else _PLAIN_NAME,
        path=COOKIE_PATH,
        secure=secure,
        httponly=True,
        samesite="strict",
    )
