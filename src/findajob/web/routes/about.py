"""The About page, ``GET /about/`` (#1406).

One GET route that only reads: the version this stack runs, a link to that version's release notes
and a link to Help. It is the one place the version is shown now that the redesigned layout has no
footer. The words are in ``templates/about/about.html``.
"""

from __future__ import annotations

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, Response

# The module, not the name: next_steps imports the routes package (through spending), so a name
# import here fails when next_steps is the first module a process imports.
from findajob.web import next_steps, update_check

router = APIRouter()


@router.get("/about/", response_class=HTMLResponse)
def about_page(request: Request) -> Response:
    templates = request.app.state.templates
    version = str(templates.env.globals.get("app_version") or "unknown")
    return templates.TemplateResponse(
        request=request,
        name="about/about.html",
        context={
            "version": version,
            "whats_new": next_steps.WHATS_NEW,
            "release_notes_url": update_check.release_notes_url(version),
        },
    )
