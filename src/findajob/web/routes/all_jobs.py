"""The All jobs list, ``GET /jobs/`` and ``GET /jobs/rows`` (#1403): every job, one list.

The URL is the whole state (:class:`findajob.web.all_jobs.ListState`): the chip, the search, the
sort, the filters and the row choices. The search box, the Filters sheet and the Show-on-each-row
sheet are plain GET forms and the sort and the chips are links, so no filter input carries an
``hx-*`` attribute (#1218). "Show more" is the page's only HTMX: it fetches ``/jobs/rows`` with the
next offset and swaps itself for the rows. The offset lives on that route only, never in a page URL.

The page writes nothing and adds no unsafe route. It is not linked from any page yet (#1406).
"""

from __future__ import annotations

import logging
import re
import sqlite3
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response

from findajob import config_loader
from findajob.background_tasks import find_active_for_subject
from findajob.config_loader import ConfigError, load_reject_reasons
from findajob.web import all_jobs, job_story
from findajob.web.all_jobs import PAGE_SIZE, ListState, RowView
from findajob.web.company_history import fetch_company_history
from findajob.web.new_matches import kept_briefing_fingerprints
from findajob.web.routes.materials import get_db

router = APIRouter()
logger = logging.getLogger(__name__)

# "Show more" asks for the next page; the first page is ``offset=0``. Five thousand rows is the cap.
MAX_OFFSET = 5000
_MULTI = ("match", "remote", "show")
_OFFSET_RE = re.compile(r"^\d{1,4}$")


def _params(request: Request) -> dict[str, str]:
    """The query as one value per name. A name sent more than once (the sheets' checkboxes) is joined by commas."""
    query = request.query_params
    params = dict(query)
    for key in _MULTI:
        values = query.getlist(key)
        if len(values) > 1:
            params[key] = ",".join(values)
    return params


def _offset(raw: str | None) -> int:
    """The page offset: a whole number, a multiple of the page size, 0 to ``MAX_OFFSET``; else 400."""
    if raw is None:
        return 0
    if not _OFFSET_RE.match(raw):
        raise HTTPException(status_code=400, detail="bad offset")
    value = int(raw)
    if value % PAGE_SIZE or value > MAX_OFFSET:
        raise HTTPException(status_code=400, detail="bad offset")
    return value


def _reasons() -> list[str]:
    """The user's current reject reasons, so a renamed reason shows in its new words."""
    try:
        return list(load_reject_reasons()[0])
    except ConfigError:
        # A broken reasons file must not take the page down; the log line names no file content.
        logger.warning("all_jobs_reject_reasons_unreadable: using the built-in reasons")
        return list(config_loader.DEFAULT_REJECT_REASONS)


def _page_rows(
    db: sqlite3.Connection, state: ListState, kept: frozenset[str], offset: int
) -> tuple[list[RowView], bool]:
    """One page of rows as the page shows them, and whether another follows."""
    rows, has_more = all_jobs.list_query(db, state, kept, offset)
    show = state.show or ()
    # One history read for the request, only when the "Applied here before" extra is chosen.
    history = fetch_company_history(db) if "history" in show else None
    reasons = _reasons()
    today = job_story.today_local()
    views = [
        all_jobs.row_view(
            row,
            db=db,
            kept=kept,
            today=today,
            show=show,
            company_history=history,
            drafting=row["stage"] == "prep_in_progress"
            and find_active_for_subject(db, row["id"], "prep_phase_b") is not None,
            reasons=reasons,
        )
        for row in rows
    ]
    return views, has_more


def _more_url(state: ListState, offset: int) -> str:
    """The "Show more" request: the list's own state plus the next offset."""
    return state.url().replace("/jobs/?", "/jobs/rows?", 1) + f"&offset={offset + PAGE_SIZE}"


@router.get("/jobs/", response_class=HTMLResponse)
def jobs_list(request: Request, db: sqlite3.Connection = Depends(get_db)) -> Response:  # noqa: B008
    state = ListState.parse(_params(request))
    kept = kept_briefing_fingerprints(db)
    counts = all_jobs.counts(db, state, kept)
    rows, has_more = _page_rows(db, state, kept, 0)
    today = job_story.today_local()
    # A chip with no jobs is hidden, except All and the one the page is on (Open question 8).
    chips = [
        {
            "label": view.label,
            "count": counts[view.id],
            "on": view.id == state.view,
            "href": state.with_(view=view.id).url(),
        }
        for view in all_jobs.VIEWS
        if counts[view.id] or view.id in ("all", state.view)
    ]
    active = all_jobs.active_filters(state, today=today)
    context: dict[str, Any] = {
        "state": state,
        "chips": chips,
        "sorts": [
            {"label": s.label, "href": state.with_(sort=s.id).url(), "on": s.id == state.effective_sort}
            for s in all_jobs.SORTS.values()
        ],
        "active": [(label, without.url()) for label, without in active],
        "clear_all_url": state.cleared().url(),
        "rows": rows,
        "compact": state.rows == "compact",
        "more_url": _more_url(state, 0) if has_more else "",
        "match_choices": list(all_jobs.MATCH_LABELS.items()),
        "remote_choices": all_jobs.REMOTE_CHOICES,
        "show_choices": list(all_jobs.SHOW_LABELS.items()),
        "shown": state.show or (),
    }
    return request.app.state.templates.TemplateResponse(request=request, name="all_jobs/list.html", context=context)


@router.get("/jobs/rows", response_class=HTMLResponse)
def jobs_rows(request: Request, db: sqlite3.Connection = Depends(get_db)) -> Response:  # noqa: B008
    """The next page of rows for "Show more". Without HTMX it goes to the page itself (no offset in a page URL)."""
    params = _params(request)
    offset = _offset(params.get("offset"))
    state = ListState.parse(params)
    if request.headers.get("HX-Request") != "true":
        return RedirectResponse(state.url(), status_code=303)
    rows, has_more = _page_rows(db, state, kept_briefing_fingerprints(db), offset)
    context: dict[str, Any] = {
        "state": state,
        "rows": rows,
        "compact": state.rows == "compact",
        "more_url": _more_url(state, offset) if has_more else "",
    }
    return request.app.state.templates.TemplateResponse(request=request, name="all_jobs/_rows.html", context=context)
