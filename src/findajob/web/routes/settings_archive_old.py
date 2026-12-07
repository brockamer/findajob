"""``/settings/archive-old/``: archive every waiting job found N or more days ago, in one sweep (#1466).

A classic Settings page of plain forms (``PLAIN_FORM_ROUTES``). ``GET`` shows how many jobs each list
would give up and writes nothing. ``POST /`` runs :func:`findajob.actions.request_archive_sweep`; the
form carries only ``days``, the ``counted_days`` the preview was counted for and the ticked ``list``
names, never job ids, so the gate selects the jobs again under the write lock. A ``counted_days`` that is
missing, malformed or not ``days`` answers 303 to a fresh preview and sweeps nothing. ``POST /undo/{batch}`` runs
:func:`findajob.actions.request_undo_archive_sweep`. Every POST answers 303 to this page with a
``done`` code from :data:`NOTICES`; the page echoes no request value except the re-parsed ``days``,
and shows a sweep's result only for a ``batch`` that is a sweep id with jobs still archived.
"""

from __future__ import annotations

import re
import sqlite3
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import HTMLResponse, RedirectResponse, Response

from findajob import actions
from findajob.actions import SWEEP_BATCH_RE, SWEEP_DEFAULT_DAYS, SWEEP_DEFAULT_LISTS, SWEEP_LISTS, SWEEP_MAX_DAYS
from findajob.web.routes.materials import get_db

router = APIRouter(prefix="/settings/archive-old", tags=["settings"])

_DAYS_RE = re.compile(r"^[0-9]{1,4}\Z")

# The plain words each list shows: (label, hint). Same keys as ``SWEEP_LISTS``.
LIST_WORDS: dict[str, tuple[str, str]] = {
    "waiting": ("Waiting for you to decide", "New, fair and weak matches, and jobs to check."),
    "ready": (
        "Ready for you",
        "Research or drafts are done but not sent. Their files stay saved, and findajob still learns from them.",
    ),
    "later": ("Later", "Jobs you saved for later. Left alone unless you tick this."),
}

# done code -> (tone, text) for the codes that need no data from the database.
NOTICES: dict[str, tuple[str, str]] = {
    "undone": ("good", "Undone. The jobs from that sweep are back in your lists."),
    "nothing_to_undo": ("warn", "Nothing to undo. Those jobs are already back in your lists."),
    "none_ticked": ("bad", "Tick at least one list to archive."),
    "nothing": ("warn", "Nothing was archived. No jobs in the ticked lists were found that long ago."),
    "busy": ("bad", "findajob is busy right now. Try again in a minute."),
}

BAD_DAYS = f"Enter a number of days from 1 to {SWEEP_MAX_DAYS}."


def _parse_days(raw: str | None) -> int | None:
    """``raw`` as a whole number from 1 to ``SWEEP_MAX_DAYS``, else ``None``."""
    if raw is None or not _DAYS_RE.match(raw):
        return None
    value = int(raw)
    return value if 1 <= value <= SWEEP_MAX_DAYS else None


def _count_text(n: int) -> str:
    return "No jobs" if n == 0 else "1 job" if n == 1 else f"{n} jobs"


def _page_url(**params: str | int) -> str:
    query = urlencode(params)
    return f"/settings/archive-old/?{query}" if query else "/settings/archive-old/"


@router.get("/", response_class=HTMLResponse)
def archive_old(request: Request, db: sqlite3.Connection = Depends(get_db)) -> Response:  # noqa: B008
    query = request.query_params
    has_days = "days" in query
    days = _parse_days(query.get("days")) if has_days else SWEEP_DEFAULT_DAYS
    carried = {v for v in query.getlist("list") if v in SWEEP_LISTS}
    # A page with no ``days`` is a first visit: the defaults are ticked. With ``days`` (Count again, or a
    # redirect from a post) exactly the carried lists are ticked. A bad ``days`` shows no counts, and the defaults
    # are kept as hidden fields when nothing was carried.
    ticked = set(SWEEP_DEFAULT_LISTS) if not has_days else carried

    notice: tuple[str, str] | None = None
    done = query.get("done")
    if done in NOTICES:
        notice = NOTICES[done]
    swept: tuple[str, int] | None = None  # (batch, jobs still archived under it)
    if done == "swept":
        batch = query.get("batch", "")
        if SWEEP_BATCH_RE.match(batch):
            for sweep_batch, count, _at in actions.archive_sweeps(db):
                if sweep_batch == batch:
                    swept = (batch, count)

    lists = []
    counts: dict[str, int] | None = None
    if days is not None:
        counts = actions.archive_sweep_counts(db, days)
        lists = [
            {
                "id": name,
                "label": LIST_WORDS[name][0],
                "hint": LIST_WORDS[name][1],
                "count_text": _count_text(counts[name]),
                "checked": name in ticked,
            }
            for name in SWEEP_LISTS
        ]
    return request.app.state.templates.TemplateResponse(
        request=request,
        name="settings/archive_old.html",
        context={
            "days": days if days is not None else SWEEP_DEFAULT_DAYS,
            "days_error": BAD_DAYS if days is None else None,
            "lists": lists,
            "hidden_ticks": [name for name in SWEEP_LISTS if name in (ticked or SWEEP_DEFAULT_LISTS)]
            if days is None
            else [],
            "nothing_old": counts is not None and not any(counts.values()),
            "notice": notice,
            "swept_text": None
            if swept is None
            else (
                "Archived 1 job. It's in the Archived list on All jobs."
                if swept[1] == 1
                else f"Archived {swept[1]} jobs. They're in the Archived list on All jobs."
            ),
            "undo_action": f"/settings/archive-old/undo/{swept[0]}" if swept else None,
        },
    )


@router.post("/", response_class=RedirectResponse)
async def archive_old_confirm(request: Request, db: sqlite3.Connection = Depends(get_db)) -> RedirectResponse:  # noqa: B008
    form = await request.form()
    raw_days = form.get("days")
    days = _parse_days(raw_days if isinstance(raw_days, str) else None)
    if days is None:
        raise HTTPException(status_code=400, detail=BAD_DAYS)
    lists = [v for v in form.getlist("list") if isinstance(v, str) and v in SWEEP_LISTS]
    lists = [name for name in SWEEP_LISTS if name in lists]
    carried: list[tuple[str, str | int]] = [("days", days), *[("list", name) for name in lists]]
    raw_counted = form.get("counted_days")
    counted = _parse_days(raw_counted if isinstance(raw_counted, str) else None)
    if counted != days:
        # These days were never counted for the user: show a fresh count and sweep nothing.
        return RedirectResponse(f"/settings/archive-old/?{urlencode(carried)}", status_code=303)
    if not lists:
        return RedirectResponse(f"/settings/archive-old/?{urlencode([*carried, ('done', 'none_ticked')])}", 303)
    result = await run_in_threadpool(actions.request_archive_sweep, db, days, lists)
    if result.outcome == "done" and result.batch:
        return RedirectResponse(_page_url(done="swept", batch=result.batch), status_code=303)
    code = "busy" if result.outcome == "busy" else "nothing"
    return RedirectResponse(f"/settings/archive-old/?{urlencode([*carried, ('done', code)])}", status_code=303)


@router.post("/undo/{batch}", response_class=RedirectResponse)
async def archive_old_undo(batch: str, db: sqlite3.Connection = Depends(get_db)) -> RedirectResponse:  # noqa: B008
    if not SWEEP_BATCH_RE.match(batch):
        raise HTTPException(status_code=404, detail="not found")
    result = await run_in_threadpool(actions.request_undo_archive_sweep, db, batch)
    code = {"done": "undone", "busy": "busy"}.get(result.outcome, "nothing_to_undo")
    return RedirectResponse(_page_url(done=code), status_code=303)
