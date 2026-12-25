"""GET + POST /settings/timezone/ — change the operator's IANA timezone (#988).

Mirrors the /settings/spend-ceiling/ pattern: GET renders the zone in use; POST validates an IANA zone,
writes ``data/timezone`` atomically via :func:`findajob.timeutil.write_timezone_file` and applies it at once
through ``app.state.live_zone`` (:mod:`findajob.web.live_zone`, #1134). When the schedule could not take the
zone, the page says only what is true, that the dates use it.
"""

from __future__ import annotations

from pathlib import Path
from zoneinfo import available_timezones

from fastapi import APIRouter, Form, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import HTMLResponse

from findajob.timeutil import (
    local_tz,
    read_timezone_file,
    write_timezone_file,
)

router = APIRouter(prefix="/settings/timezone", tags=["settings"])


def _sorted_zones() -> list[str]:
    """All IANA zone names, sorted, for the picker. ``available_timezones`` reads
    the system tzdata; sorting gives a stable, scannable dropdown order."""
    return sorted(available_timezones())


@router.get("/", response_class=HTMLResponse)
def get_timezone_editor(request: Request) -> HTMLResponse:
    """Render the timezone editor: the zone in use and the IANA picker."""
    base = Path(request.app.state.base_root)
    picked = read_timezone_file(base)
    templates = request.app.state.templates
    return templates.TemplateResponse(
        request=request,
        name="settings/timezone.html",
        context={
            "active_tz": local_tz(),
            "picked_tz": picked,
            "schedule_ok": request.app.state.live_zone.schedule_follows(),
            "zones": _sorted_zones(),
        },
    )


@router.post("/", response_class=HTMLResponse)
async def post_timezone_editor(
    request: Request,
    timezone: str = Form(default=""),
) -> HTMLResponse:
    """Validate and persist the submitted IANA zone.

    Invalid or blank input returns an error partial and writes nothing
    (:func:`write_timezone_file` raises before touching disk). A valid pick
    applies before the answer.
    """
    base = Path(request.app.state.base_root)
    templates = request.app.state.templates
    candidate = timezone.strip()

    def _render_result(outcome: str, message: str, schedule_ok: bool = False) -> HTMLResponse:
        return templates.TemplateResponse(
            request=request,
            name="settings/_timezone_save_result.html",
            context={"outcome": outcome, "message": message, "active_tz": local_tz(), "schedule_ok": schedule_ok},
        )

    try:
        write_timezone_file(base, candidate)
    except ValueError:
        return _render_result(
            "error",
            f"{candidate!r} isn't a valid timezone. Pick an IANA zone like America/Los_Angeles from the list.",
        )
    except OSError as e:
        return _render_result("error", f"Could not write timezone file: {e}")

    live_zone = request.app.state.live_zone
    await run_in_threadpool(live_zone.sync)
    return _render_result("success", candidate, schedule_ok=live_zone.schedule_follows())
