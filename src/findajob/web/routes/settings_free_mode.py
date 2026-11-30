"""GET + POST /settings/free-mode/ — the free-mode switch (#1355).

``GET`` shows the privacy label and a confirm button (or, when free mode is already
on, the switch-back button); it writes nothing.
``POST /on`` writes the flag through :func:`findajob.llm.model_resolver.set_free_mode`
only when the form carries ``confirm=1``; any other POST shows the label again.
``POST /off`` ("Switch back to paid models") turns the flag off and clears any
daily-cap pause at once.

Rules the handlers keep:

- The label is shown before anything is written: no free model id resolves until
  the operator has confirmed it.
- Free mode never touches ``config/model_overrides.yaml``.
- ``next`` is a name, not a URL: it is looked up in :data:`NEXT_TARGETS`, and
  anything else goes to the Models page. Nothing is redirected to as given.
- The router is mounted without the onboarding guard (the switch is offered
  during onboarding) and without the HTMX gate (plain ``<form>`` posts).
- Every change adds one ``config_changes`` row; a failure to write it emits
  ``config_change_record_failed`` and does not fail the switch.
"""

from __future__ import annotations

from contextlib import closing
from pathlib import Path

from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response

from findajob.audit import log_event
from findajob.db import connect
from findajob.llm import free_mode
from findajob.llm.model_resolver import free_mode_enabled, set_free_mode
from findajob.metrics.config_changes import record_lever

router = APIRouter(prefix="/settings/free-mode", tags=["settings"])

CHANGED_BY = "free_mode_switch"

# ``next`` form value -> the page the operator returns to. Anything else: the default.
NEXT_TARGETS = {"onboarding": "/onboarding/", "models": "/settings/models/"}
DEFAULT_NEXT = "models"


def _next_name(raw: str | None) -> str:
    return raw if raw in NEXT_TARGETS else DEFAULT_NEXT


def _render(request: Request, next_name: str) -> HTMLResponse:
    return request.app.state.templates.TemplateResponse(
        request=request,
        name="settings/free_mode.html",
        context={"next_name": next_name, "is_on": free_mode_enabled(Path(request.app.state.base_root) / "config")},
    )


def _record(request: Request, summary: str) -> None:
    try:
        with closing(connect(request.app.state.db_path, timeout=30)) as conn:
            record_lever(
                conn,
                "free_mode",
                changed_by=CHANGED_BY,
                change_summary=summary,
                base=Path(request.app.state.base_root),
            )
    except Exception as exc:  # provenance must never fail the switch
        log_event("config_change_record_failed", lever="free_mode", error=type(exc).__name__)


def _redirect(next_name: str) -> RedirectResponse:
    return RedirectResponse(NEXT_TARGETS[next_name], status_code=303)


@router.get("/", response_class=HTMLResponse)
def get_free_mode(request: Request, next: str = DEFAULT_NEXT) -> HTMLResponse:
    return _render(request, _next_name(next))


@router.post("/on", response_class=HTMLResponse)
def post_on(request: Request, confirm: str = Form(default=""), next: str = Form(default=DEFAULT_NEXT)) -> Response:
    next_name = _next_name(next)
    if confirm != "1":
        return _render(request, next_name)
    set_free_mode(True, config_dir=Path(request.app.state.base_root) / "config")
    _record(request, "free mode: on")
    return _redirect(next_name)


@router.post("/off")
def post_off(request: Request, next: str = Form(default=DEFAULT_NEXT)) -> Response:
    base = Path(request.app.state.base_root)
    set_free_mode(False, config_dir=base / "config")
    free_mode.clear_pause(base=base)
    _record(request, "free mode: off")
    return _redirect(_next_name(next))
