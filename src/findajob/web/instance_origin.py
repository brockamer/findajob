"""The address this instance is reached at, from one rule (#1077).

Connect OpenRouter builds its return address from it, and the Gmail setup link a
mailbox owner opens is built from it too. Both go to a person or to another site and
come back to the browser, so neither may take an address from a header a client can
forge beyond the validated rule below.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

from fastapi import Request

from findajob.paths import configured_web_url

_HOST_RE = re.compile(r"^(?:[A-Za-z0-9.-]+|\[[0-9A-Fa-f:.]+\])(?::[0-9]{1,5})?$")


@dataclass(frozen=True)
class InstanceOrigin:
    """``origin`` has no trailing ``/``; ``configured`` is True when it came from ``FINDAJOB_WEB_URL``."""

    origin: str
    configured: bool


def instance_origin(request: Request) -> InstanceOrigin:
    # The configured address wins: it does not depend on headers a client can send.
    configured = configured_web_url(Path(request.app.state.base_root) / "data" / ".env")
    if configured:
        return InstanceOrigin(origin=configured, configured=True)
    # Otherwise the scheme follows X-Forwarded-Proto (uvicorn runs with --proxy-headers).
    # The host is the first X-Forwarded-Host when a proxy rewrote Host, the same
    # rule the cross-site check uses; a value that is not a plain host[:port] is
    # ignored, because the address goes to another site and back to the browser.
    host = request.url.netloc
    forwarded = request.headers.get("x-forwarded-host")
    if forwarded:
        first = forwarded.split(",", 1)[0].strip()
        if _HOST_RE.fullmatch(first):
            host = first
    return InstanceOrigin(origin=f"{request.url.scheme}://{host}", configured=False)
