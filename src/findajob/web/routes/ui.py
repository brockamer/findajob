"""Sample page for the redesign's components (#1395, #1399).

``GET /ui/`` draws every macro in ``templates/ui/_components.html`` in every
state, for review. Nothing links to it. It is a GET only, behind the same
onboarding guard as the other pages, so it adds no state-changing route.
"""

from __future__ import annotations

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse

router = APIRouter()


@router.get("/ui/", response_class=HTMLResponse)
def ui_sample(request: Request) -> HTMLResponse:
    templates = request.app.state.templates
    return templates.TemplateResponse(request=request, name="ui/sample.html", context={})
