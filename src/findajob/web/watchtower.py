# src/findajob/web/watchtower.py
"""Opt-in Watchtower HTTP-API trigger for the dashboard 'Update now' button (#1017).

Enabled only when both ``FINDAJOB_WATCHTOWER_HTTP_URL`` and
``FINDAJOB_WATCHTOWER_HTTP_TOKEN`` are set. Watchtower runs OUTSIDE this
container and pulls + recreates the findajob image — a single container cannot
recreate itself, so the button delegates to Watchtower's documented HTTP API
scoped to the findajob image only."""

from __future__ import annotations

import http.client
import os
import urllib.error
import urllib.request

from findajob.secret_header import is_sendable_secret

_IMAGE = "ghcr.io/brockamer/findajob"
_HTTP_TIMEOUT_S = 10


def _config() -> tuple[str, str] | None:
    url = os.environ.get("FINDAJOB_WATCHTOWER_HTTP_URL", "").strip()
    token = os.environ.get("FINDAJOB_WATCHTOWER_HTTP_TOKEN", "").strip()
    if url and token:
        return url, token
    return None


def watchtower_button_enabled() -> bool:
    """True when both the Watchtower HTTP URL and token are configured."""
    return _config() is not None


def watchtower_token_usable() -> bool:
    """True when the token is configured and can go in a header (no space, line break or curly quote)."""
    cfg = _config()
    return cfg is not None and is_sendable_secret(cfg[1])


def trigger_watchtower_update() -> bool:
    """POST to Watchtower's ``/v1/update`` scoped to the findajob image. Returns
    True on a 2xx response, False on any error/misconfig — never raises.

    A token that cannot go in a header is refused before any request."""
    cfg = _config()
    if cfg is None or not is_sendable_secret(cfg[1]):
        return False
    base, token = cfg
    url = f"{base.rstrip('/')}/v1/update?image={_IMAGE}"
    try:
        # Built inside the try: Request() raises ValueError on a URL with no scheme or a bad host.
        req = urllib.request.Request(  # noqa: S310 — operator-configured Watchtower URL
            url,
            method="POST",
            headers={"Authorization": f"Bearer {token}", "User-Agent": "findajob-update"},
        )
        with urllib.request.urlopen(req, timeout=_HTTP_TIMEOUT_S) as resp:  # noqa: S310
            # A non-HTTP URL (data:, file:) gives a response with no status.
            return resp.status is not None and 200 <= resp.status < 300
    # ValueError (UnicodeEncodeError is one) and HTTPException cover a bad URL or
    # header; their text can hold the token, so it is never read.
    except (
        urllib.error.HTTPError,
        urllib.error.URLError,
        TimeoutError,
        OSError,
        http.client.HTTPException,
        ValueError,
    ):
        return False
