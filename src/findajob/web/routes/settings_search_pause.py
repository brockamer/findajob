"""``/settings/pause/``: pause and resume the search from the web (#1467).

A classic Settings page of two plain forms (``PLAIN_FORM_ROUTES``; mounted with the onboarding guard and
without ``require_htmx``). ``GET /`` shows the state: how to pause, or since when it is paused and when
the next search runs. ``POST /pause`` calls :func:`findajob.search_pause.pause` and answers 303 to the page.
``POST /resume`` calls :func:`findajob.search_pause.resume` and answers 303 to the place the button was
pressed: the form field ``next`` is a name looked up in :data:`NEXT_TARGETS`, never a URL, and anything
else goes to this page. A failed Resume answers with ``action_error=resume_failed`` and the search stays
paused; a failed Pause (an ``OSError``, logged as ``search_pause_failed``) answers with
``action_error=pause_failed`` to this page. Neither POST echoes request input.

#1469: when Gmail is set up, the Resume form offers a tick box, ticked by default, to skip the job-alert
emails that came in during the pause. After a Resume that worked and a ticked box, :func:`post_resume` writes
a pause window to the alert floor (:mod:`findajob.gmail_alert_floor`); the reader skips the alerts dated
inside it. A window that cannot be
written leaves the search resumed and answers with ``done=alerts_not_skipped``, a notice on each page.
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response

from findajob import gmail_alert_floor, gmail_imap, search_pause
from findajob.audit import log_event
from findajob.timeutil import local_zoneinfo
from findajob.web import decide, job_story, pause_words
from findajob.web.return_to import decide_url, next_url

router = APIRouter(prefix="/settings/pause", tags=["settings"])

PAGE_URL = "/settings/pause/"
# The pages a Resume button can sit on. The form sends one of these names, never an address.
NEXT_TARGETS = frozenset({"settings", "next", "decide"})


def _gmail_address() -> str | None:
    """The configured Gmail address, or ``None``. Never raises: a damaged ``gmail.json`` means no box, no skip."""
    try:
        config = gmail_imap.load_config()
    except Exception:  # noqa: BLE001 - load_config raises on some malformed files; never 500 a page for it
        return None
    return config.address if config is not None else None


def skip_label(base_root: Path) -> str:
    """The tick box's label while the search is paused and Gmail is set up, else ``""`` (no box).

    Reads ``gmail.json`` only while paused, so a running search's pages never touch it.
    """
    if not search_pause.is_paused(base_root):
        return ""
    return pause_words.SKIP_ALERTS_LABEL if _gmail_address() is not None else ""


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
    if done:
        return f"{PAGE_URL}?done={done}"
    return PAGE_URL


@router.get("/", response_class=HTMLResponse)
def page(request: Request) -> Response:
    base_root: Path = request.app.state.base_root
    state = search_pause.state(base_root)
    date = job_story.format_day(state.since) if state.since else None
    context = {
        "paused": state.paused,
        "words": pause_words,
        "skip_label": skip_label(base_root),
        "alerts_not_skipped": request.query_params.get("done") == "alerts_not_skipped" and not state.paused,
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
def post_resume(
    request: Request,
    next: str = Form("settings"),  # noqa: A002
    skip_alerts_asked: str = Form(""),
    skip_alerts: str = Form(""),
) -> RedirectResponse:
    """Resume the search, then go back to the page the button was on.

    The floor is written only after a Resume that worked, when the box was shown (``skip_alerts_asked``),
    ticked, and Gmail is set up. An unticked box leaves any older floor alone.
    """
    base_root: Path = request.app.state.base_root
    where = next if next in NEXT_TARGETS else "settings"
    result = search_pause.resume(base_root)
    if result.outcome == "failed":
        return RedirectResponse(_target(where, error="resume_failed"), status_code=303)
    if result.outcome == "resumed" and skip_alerts_asked == "1" and skip_alerts == "1":
        address = _gmail_address()
        if address is not None:
            reason: str | None = None
            if result.since is None:
                reason = "no_pause_date"  # no lower bound for the floor: write nothing
            else:
                try:
                    gmail_alert_floor.write_floor(
                        base_root, now=datetime.now(UTC), address=address, paused_since=result.since
                    )
                except (OSError, ValueError) as exc:
                    reason = type(exc).__name__
            if reason is not None:
                try:
                    # ``reason`` only: the health check counts log lines with an error, exception or failed key.
                    log_event("gmail_alert_floor_failed", reason=reason)
                except Exception:  # noqa: BLE001 - a log that cannot be written must not turn this into a 500
                    pass
                return RedirectResponse(_target(where, done="alerts_not_skipped"), status_code=303)
    # "resumed" and "not_paused" read alike: the search is running either way.
    done = None if where == "settings" else "search_resumed"
    return RedirectResponse(_target(where, done=done), status_code=303)
