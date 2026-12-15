"""Report a refused RapidAPI key (HTTP 401) once per source per run (#1528).

A 401 from RapidAPI means the gateway did not accept ``RAPIDAPI_KEY``. Every
later request with the same key gets the same answer, so a run that hits it
logs one ``rapidapi_key_refused`` event per source, not one per query or row.
The event name and its fields hold no ``error`` key, so the health check's
generic error count leaves it out; ``health_check._source_issues`` reports it
on a line of its own.

Triage resets the per-run state at its start (``reset``). One-shot scripts that
call the LinkedIn get start with an empty set.
"""

from __future__ import annotations

import threading
from typing import Final

import requests

from findajob.audit import log_event

KEY_REFUSED_EVENT: Final = "rapidapi_key_refused"

# Source name the LinkedIn get logs under; the search adapters use their adapter name.
LINKEDIN_GET_SOURCE: Final = "linkedin-get"

_lock = threading.Lock()
_reported: set[str] = set()


def reset() -> None:
    """Forget which sources were reported, at the start of a run."""
    with _lock:
        _reported.clear()


def report_key_refused(source: str, response: requests.Response) -> None:
    """Log ``rapidapi_key_refused`` for ``source`` unless this run already did."""
    with _lock:
        if source in _reported:
            return
        _reported.add(source)
    log_event(
        KEY_REFUSED_EVENT,
        source=source,
        status=401,
        body_excerpt=(response.text or "")[:300],
    )


def reported(source: str) -> bool:
    """Whether this run already logged a refused key for ``source``."""
    with _lock:
        return source in _reported


def http_status(exc: BaseException) -> int | None:
    """The HTTP status a ``requests`` exception carries, or None (timeouts, connection errors)."""
    response = getattr(exc, "response", None)
    status = getattr(response, "status_code", None)
    return status if isinstance(status, int) else None
