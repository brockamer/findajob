"""``/settings/pause/``: pause and resume the search from the web (#1467).

A classic Settings page of two plain forms (``PLAIN_FORM_ROUTES``; mounted with the onboarding guard and
without ``require_htmx``). ``GET /`` shows the state: how to pause, or since when it is paused and when
the next search runs. ``POST /pause`` calls :func:`findajob.search_pause.pause` and answers 303 to the page.
``POST /resume`` calls :func:`findajob.search_pause.resume` and answers 303 to the place the button was
pressed: the form field ``next`` is a name looked up in :data:`NEXT_TARGETS`, never a URL, and anything
else goes to this page. A failed Resume answers with ``action_error=resume_failed`` and the search stays
paused; a failed Pause (an ``OSError``, logged as ``search_pause_failed``) answers with
``action_error=pause_failed`` to this page. Neither POST echoes request input.

The seam for #1469: :func:`post_resume` is the one place that will ask its skip-alerts question before
calling ``search_pause.resume()``. The pause window is ``[result.since, now]``.
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path

from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response

from findajob import search_pause
from findajob.audit import log_event
from findajob.timeutil import local_zoneinfo
from findajob.web import decide, job_story, pause_words
from findajob.web.return_to import decide_url, next_url

router = APIRouter(prefix="/settings/pause", tags=["settings"])

PAGE_URL = "/settings/pause/"
# The pages a Resume button can sit on. The form sends one of these names, never an address.
NEXT_TARGETS = frozenset({"settings", "next", "decide"})


def _now() -> datetime:
    """Naive local time in the stack's zone (the zone the scheduler runs in). Tests patch this."""
    return datetime.now(local_zoneinfo()).replace(tzinfo=None)


def pause_banner(base_root: Path) -> str | None:
    """The Next steps banner's sentence, or ``None`` while the search runs."""
    state = search_pause.state(base_root)
    if not state.paused:
        return None
    return pause_words.banner(job_story.format_day(state.since) if state.since else None)


def _target(next_name: str, *, done: str | None = None, error: str | None = None) -> str:
    if next_name == "next":
        return next_url(done=done, error=error)
    if next_name == "decide":
        return decide_url(n=None, skip=(), done=done, error=error)
    if error:
        return f"{PAGE_URL}?action_error={error}"
    return PAGE_URL


@router.get("/", response_class=HTMLResponse)
def page(request: Request) -> Response:
    base_root: Path = request.app.state.base_root
    state = search_pause.state(base_root)
    date = job_story.format_day(state.since) if state.since else None
    context = {
        "paused": state.paused,
        "words": pause_words,
        "status": pause_words.page_status(date) if state.paused else "",
        "second_line": pause_words.page_second_line(decide.next_search_words(_now())) if state.paused else "",
        # Each failure sentence shows only while it is still true: a reload after the state changed shows nothing.
        "failed": request.query_params.get("action_error") == "resume_failed" and state.paused,
        "pause_failed": request.query_params.get("action_error") == "pause_failed" and not state.paused,
    }
    return request.app.state.templates.TemplateResponse(
        request=request, name="settings/search_pause.html", context=context
    )


@router.post("/pause")
def post_pause(request: Request) -> RedirectResponse:
    try:
        search_pause.pause(request.app.state.base_root)
    except OSError as exc:
        try:
            # ``reason`` only: the health check counts log lines with an error, exception or failed key.
            log_event("search_pause_failed", reason=type(exc).__name__)
        except Exception:  # noqa: BLE001 - a log that cannot be written must not turn this into a 500
            pass
        return RedirectResponse(f"{PAGE_URL}?action_error=pause_failed", status_code=303)
    return RedirectResponse(PAGE_URL, status_code=303)


@router.post("/resume")
def post_resume(request: Request, next: str = Form("settings")) -> RedirectResponse:  # noqa: A002
    """Resume the search, then go back to the page the button was on.

    This is the #1469 seam: ask the skip-alerts question here, before ``resume()``.
    """
    where = next if next in NEXT_TARGETS else "settings"
    result = search_pause.resume(request.app.state.base_root)
    if result.outcome == "failed":
        return RedirectResponse(_target(where, error="resume_failed"), status_code=303)
    # "resumed" and "not_paused" read alike: the search is running either way.
    done = None if where == "settings" else "search_resumed"
    return RedirectResponse(_target(where, done=done), status_code=303)
