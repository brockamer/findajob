"""``/archive-closed/``: archive the jobs whose posting closed, and undo that (#1485).

Two plain forms (``PLAIN_FORM_ROUTES``), no page of their own. ``POST /`` runs
:func:`findajob.actions.request_archive_closed`; the form carries only ``seen``, the digest of the
job ids the Next steps card was built from, so the gate selects the jobs again under the write lock
and archives nothing when the set differs. ``POST /undo/{batch}`` runs
:func:`findajob.actions.request_undo_archive_closed`, from the notice and from the Archived chip of
All jobs. Both answer 303 to ``/next/`` with a fixed code; no request value reaches ``Location``
beyond a batch id the gate made or a count.
"""

from __future__ import annotations

import sqlite3

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import RedirectResponse

from findajob import actions
from findajob.actions import CLOSED_BATCH_RE
from findajob.web.return_to import next_url
from findajob.web.routes.materials import get_db

router = APIRouter(prefix="/archive-closed", tags=["jobs"])

_BUSY = "save_busy"


@router.post("/", response_class=RedirectResponse)
async def archive_closed(request: Request, db: sqlite3.Connection = Depends(get_db)) -> RedirectResponse:  # noqa: B008
    form = await request.form()
    raw = form.get("seen")
    result = await run_in_threadpool(actions.request_archive_closed, db, raw if isinstance(raw, str) else "")
    if result.outcome == "done":
        return RedirectResponse(next_url(done="closed_archived", batch=result.batch), status_code=303)
    code = {"busy": _BUSY, "changed": "closed_changed"}.get(result.outcome, "closed_none")
    return RedirectResponse(next_url(error=code), status_code=303)


@router.post("/undo/{batch}", response_class=RedirectResponse)
async def archive_closed_undo(batch: str, db: sqlite3.Connection = Depends(get_db)) -> RedirectResponse:  # noqa: B008
    if not CLOSED_BATCH_RE.match(batch):
        raise HTTPException(status_code=404, detail="not found")
    result = await run_in_threadpool(actions.request_undo_archive_closed, db, batch)
    if result.outcome == "done":
        return RedirectResponse(next_url(done="closed_undone", n=result.count), status_code=303)
    code = _BUSY if result.outcome == "busy" else "closed_undo_none"
    return RedirectResponse(next_url(error=code), status_code=303)
