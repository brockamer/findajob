"""The All jobs list, ``GET /jobs/`` and ``GET /jobs/rows`` (#1403): every job, one list.

The URL is the whole state (:class:`findajob.web.all_jobs.ListState`): the chip, the search, the
sort, the filters and the row choices. The search box, the Filters sheet and the Show-on-each-row
sheet are plain GET forms and the sort and the chips are links, so no filter input carries an
``hx-*`` attribute (#1218). "Show more" fetches ``/jobs/rows`` with the next offset and swaps itself for
the rows. The offset lives on that route only, never in a page URL. The only other HTMX is one hidden
poller for all the rows in flight, ``GET /jobs/live-rows`` (#1138).

``GET`` writes nothing. The three unsafe routes are ``POST /jobs/view-prefs``, which saves or resets the
row choices (``show``, ``rows``) of one chip in ``view_prefs`` and never touches a job, ``POST
/jobs/bulk`` (#1463), which applies one action to many jobs through ``actions.request_bulk``, and
``POST /jobs/start-waiting`` (#1523), which puts the held jobs of the prep queue back in line. A cold load of
a chip whose URL names neither ``show`` nor ``rows`` answers 303 to the same state plus the saved
choices, so the address bar holds the whole view. The top bar links to the page (All jobs).

On the Archived chip, each archive sweep and each closed-jobs archive (#1485) that still holds jobs has a
line with its undo (:func:`_sweep_lines`).
"""

from __future__ import annotations

import logging
import re
import sqlite3
from datetime import UTC, date, datetime
from typing import Any
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import HTMLResponse, RedirectResponse, Response

from findajob import actions, config_loader, prep_queue, prep_queue_worker
from findajob.background_tasks import find_active_for_subject, running_prep_sql
from findajob.config_loader import ConfigError, load_reject_reasons
from findajob.timeutil import parse_utc
from findajob.web import all_jobs, all_jobs_bulk, decide, job_actions, job_story, queue_words
from findajob.web.all_jobs import PAGE_SIZE, ListState, RowView
from findajob.web.company_history import fetch_company_history
from findajob.web.new_matches import kept_briefing_fingerprints
from findajob.web.return_to import FROM_ALL_JOBS, Origin, job_page_url, parse_fingerprint, result_pairs
from findajob.web.routes.materials import get_db

router = APIRouter()
logger = logging.getLogger(__name__)

# "Show more" asks for the next page; the first page is ``offset=0``. Five thousand rows is the cap.
MAX_OFFSET = 5000
_MULTI = ("match", "remote", "show", "skip")
# One poll names at most this many rows in flight (#1138); ``static/all_jobs.js`` sends the nearest ones.
MAX_LIVE_ROWS = 50
_OFFSET_RE = re.compile(r"^\d{1,4}$")
# The bulk form carries the list's own fields plus one ``fp`` per ticked row. "Show more" can load
# MAX_OFFSET + PAGE_SIZE = 5,050 rows, so this admits a full page of ticks and leaves 100 for the rest.
_BULK_MAX_FIELDS = MAX_OFFSET + PAGE_SIZE + 100
# The one error a list shows from its own address (#1523): a start that found the database locked.
_BUSY_CODE = "save_busy"
# The buttons of the lines on the Archived chip (#1466, #1485).
_UNDO_SWEEP = "Undo this sweep"
_UNDO_CLOSED = "Undo"
# The stages a bulk "I applied" tries with no further test (:func:`_split_appliable`).
_APPLIABLE_STAGES = frozenset({"applied", "briefing_ready", "materials_drafted"})
# Pass arrives only as a ``reason=`` submit button, so ``do`` never names it.
_DO_CODES = frozenset({"applied", "later", "withdrew", "archive", "unarchive"})


def _collapse(items: list[tuple[str, str]]) -> dict[str, str]:
    """Name/value pairs as one value per name; a name sent more than once (checkboxes) is joined by commas."""
    params = dict(items)
    for key in _MULTI:
        values = [v for k, v in items if k == key]
        if len(values) > 1:
            params[key] = ",".join(values)
    return params


def collapse_params(request: Request) -> dict[str, str]:
    """The query string as one value per name (:func:`_collapse`); the job page reads its origin through it."""
    return _collapse(list(request.query_params.multi_items()))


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
    db: sqlite3.Connection,
    state: ListState,
    kept: frozenset[str],
    offset: int,
    queued: list[prep_queue.QueueEntry],
) -> tuple[list[RowView], bool]:
    """One page of rows as the page shows them, and whether another follows."""
    rows, has_more = all_jobs.list_query(db, state, kept, offset)
    return _row_views(db, state, kept, rows, queued), has_more


def _row_views(
    db: sqlite3.Connection,
    state: ListState,
    kept: frozenset[str],
    rows: list[sqlite3.Row],
    queued: list[prep_queue.QueueEntry],
) -> list[RowView]:
    """These rows as the page shows them, with the state's row choices."""
    show = state.show or ()
    # One history read for the request, only when the "Applied here before" extra is chosen.
    history = fetch_company_history(db) if "history" in show else None
    applied_days = decide.applied_days(db) if "history" in show else None
    reasons = _reasons()
    today = job_story.today_local()
    waiting = queue_words.waiting_rows(queued)
    return [
        all_jobs.row_view(
            row,
            db=db,
            kept=kept,
            today=today,
            show=show,
            company_history=history,
            applied_days=applied_days,
            drafting=_drafting(db, row["id"], row["stage"], bool(row["prep_running"])),
            reasons=reasons,
            waiting=waiting.get(row["id"]),
        )
        for row in rows
    ]


def _drafting(db: sqlite3.Connection, job_id: str, stage: str, prep_running: bool) -> bool:
    """True while the drafts of a job are being written. Only a ``prep_in_progress`` row asks the database.

    A full Redo writes them at ``briefing_ready``, where a running prep task (``prep_running``) says so.
    """
    if stage == "briefing_ready":
        return prep_running
    return stage == "prep_in_progress" and find_active_for_subject(db, job_id, "prep_phase_b") is not None


def _parse_live(raw: str) -> dict[str, str]:
    """``<fingerprint>~<mark>`` pairs, comma separated, as the page's poll sends them (#1138).

    A malformed fingerprint is dropped, and so is every row past ``MAX_LIVE_ROWS``. The mark is only
    compared, never shown.
    """
    out: dict[str, str] = {}
    for item in raw.split(",", MAX_LIVE_ROWS)[:MAX_LIVE_ROWS]:
        fp, _, mark = item.partition("~")
        if parse_fingerprint(fp) is not None:
            out[fp] = mark
    return out


def _held_lines(db: sqlite3.Connection, state: ListState, queued: list[prep_queue.QueueEntry]) -> tuple[list[str], str]:
    """The lines above the Researching list for the held jobs, and the start button's words or "".

    ``waiting_block`` can make a web request, so it is asked only here: on Researching, with a job held.
    """
    held = [e.hold_reason for e in queued if e.hold_reason]
    if state.view != "researching" or not held:
        return [], ""
    block = actions.waiting_block(db)
    return queue_words.above_list(held, block), "" if block else queue_words.start_button(len(held))


def _origin_query(state: ListState) -> str:
    """The list's own state as a job page's origin (``?from=jobs&view=…``), so the page links back here (#1461)."""
    return Origin(FROM_ALL_JOBS, tuple(state.pairs())).query()


def _more_url(state: ListState, offset: int, has_more: bool) -> str:
    """The "Show more" request: the list's own state plus the next offset, or "" for no button.

    No button when nothing follows, and none when the next offset is past ``MAX_OFFSET``: that request
    would be refused, so the last allowed page ends the list.
    """
    next_offset = offset + PAGE_SIZE
    if not has_more or next_offset > MAX_OFFSET:
        return ""
    return state.url().replace("/jobs/?", "/jobs/rows?", 1) + f"&offset={next_offset}"


def _sweep_lines(db: sqlite3.Connection, today: date) -> list[tuple[str, str, str]]:
    """One ``(text, button, undo_action)`` per batch that still has archived jobs, newest first.

    The batches are the archive sweeps (#1466) and the closed-jobs archives (#1485). The day is the
    batch's earliest stamp read in the stack's time zone ("Mar 10"), never taken from the batch id or
    the request. The undo is a plain post to that kind's undo route.
    """
    batches = [(at, batch, count, False) for batch, count, at in actions.archive_sweeps(db)]
    batches += [(at, batch, count, True) for batch, count, at in actions.closed_archives(db)]
    oldest = datetime.min.replace(tzinfo=UTC)
    batches.sort(key=lambda b: (parse_utc(b[0]) or oldest, b[1]), reverse=True)
    lines: list[tuple[str, str, str]] = []
    for archived_at, batch, count, closed in batches:
        day = job_story.format_day(parse_utc(archived_at), today=today)
        if closed:
            noun = "1 closed job" if count == 1 else f"{count} closed jobs"
            button, action = _UNDO_CLOSED, f"/archive-closed/undo/{batch}"
        else:
            noun = "1 job" if count == 1 else f"{count} jobs"
            button, action = _UNDO_SWEEP, f"/settings/archive-old/undo/{batch}"
        lines.append((f"{noun} archived on {day}", button, action))
    return lines


@router.get("/jobs/", response_class=HTMLResponse)
def jobs_list(request: Request, db: sqlite3.Connection = Depends(get_db)) -> Response:  # noqa: B008
    params = collapse_params(request)
    state = ListState.parse(params)
    # Cold load: the URL names neither ``show`` nor ``rows``, so the chip's saved choices join it and the
    # address bar holds the whole view (#277 cascade). Whatever the URL does name, even ``show=`` or
    # ``show=evil`` (parsed to "none"), is the user's choice and is not merged. The redirect is built from
    # the parsed state, so it is also the canonical form (no empty ``q=``, no repeated params), and it
    # always names ``show`` or ``rows``, so the next request is not a cold load: no loop.
    if "show" not in params and "rows" not in params:
        saved_show, saved_rows = all_jobs.load_display(db, state.view)
        if saved_show is not None or saved_rows:
            url = state.with_(show=saved_show, rows=saved_rows).url()
            # The one-line result of an action that brought the user back (#1461) rides the redirect, but only
            # when both values are well formed: a crafted pair is dropped here, not carried.
            result = result_pairs(params.get("done"), params.get("job"))
            result += o.pairs() if (o := all_jobs_bulk.parse_result(params)) else []
            result += [("error", _BUSY_CODE)] if params.get("error") == _BUSY_CODE else []
            return RedirectResponse(f"{url}&{urlencode(result)}" if result else url, status_code=303)
    kept = kept_briefing_fingerprints(db)
    counts = all_jobs.counts(db, state, kept)
    queued = prep_queue.rows(db)
    rows, has_more = _page_rows(db, state, kept, 0, queued)
    queue_lines, start_label = _held_lines(db, state, queued)
    today = job_story.today_local()
    # A chip with no jobs is hidden, except All and the one the page is on (Open question 8). A chip link keeps
    # the search, filters and sort but not ``show`` / ``rows``: each chip opens with its own saved choices
    # (the cold-load merge) or the defaults.
    chips = [
        {
            "label": view.label,
            "count": counts[view.id],
            "on": view.id == state.view,
            "href": state.with_(view=view.id, show=None, rows="").url(),
        }
        for view in all_jobs.VIEWS
        if counts[view.id] or view.id in ("all", state.view)
    ]
    active = all_jobs.active_filters(state, today=today)
    outcome = all_jobs_bulk.parse_result(params)
    context: dict[str, Any] = {
        "state": state,
        "chips": chips,
        "sorts": [
            {
                "label": s.label,
                "href": state.with_(sort=s.id).url(),
                "on": not state.queue_order and s.id == state.effective_sort,
            }
            for s in all_jobs.SORTS.values()
        ],
        "active": [(label, without.url()) for label, without in active],
        "clear_all_url": state.cleared().url(),
        "rows": rows,
        "compact": state.rows == "compact",
        "more_url": _more_url(state, 0, has_more),
        "origin_query": _origin_query(state),
        "archived_view": state.view == "archived",
        "sweeps": _sweep_lines(db, today) if state.view == "archived" else None,
        "bring_back_label": job_actions.BRING_BACK_FROM_ARCHIVE,
        "result": job_actions.list_result(
            db, params.get("done"), params.get("job"), Origin(FROM_ALL_JOBS, tuple(state.pairs()))
        ),
        "bulk_line": all_jobs_bulk.bulk_line(db, outcome) if outcome else None,
        "busy_line": job_actions.notice(_BUSY_CODE) if params.get("error") == _BUSY_CODE else "",
        "queue_lines": queue_lines,
        "start_label": start_label,
        "bulk_actions": all_jobs_bulk.VIEW_ACTIONS[state.view],
        "bulk_labels": all_jobs_bulk.LABELS,
        "bulk_confirm": all_jobs_bulk.CONFIRM,
        "bulk_reasons": job_actions.pass_reason_chips(_reasons()),
        "view_total": counts[state.view],
        "select_all_label": (
            all_jobs_bulk.select_all_in_view(counts[state.view]) if _more_url(state, 0, has_more) else ""
        ),
        "bulk_seen": (
            all_jobs_bulk.list_digest(all_jobs.view_fingerprints(db, state, kept, limit=actions.BULK_CAP + 1))
            if rows and all_jobs_bulk.VIEW_ACTIONS[state.view]
            else ""
        ),
        "bulk_words": all_jobs_bulk,
        "confirm_over": all_jobs_bulk.CONFIRM_OVER,
        "confirm_pass": all_jobs_bulk.CONFIRM_PASS,
        "match_choices": list(all_jobs.MATCH_LABELS.items()),
        "remote_choices": all_jobs.REMOTE_CHOICES,
        "show_choices": list(all_jobs.SHOW_LABELS.items()),
        "shown": state.show or (),
        "live_url": state.url().replace("/jobs/?", "/jobs/live-rows?", 1),
    }
    return request.app.state.templates.TemplateResponse(request=request, name="all_jobs/list.html", context=context)


@router.get("/jobs/rows", response_class=HTMLResponse)
def jobs_rows(request: Request, db: sqlite3.Connection = Depends(get_db)) -> Response:  # noqa: B008
    """The next page of rows for "Show more". Without HTMX it goes to the page itself (no offset in a page URL)."""
    params = collapse_params(request)
    offset = _offset(params.get("offset"))
    state = ListState.parse(params)
    if request.headers.get("HX-Request") != "true":
        return RedirectResponse(state.url(), status_code=303)
    rows, has_more = _page_rows(db, state, kept_briefing_fingerprints(db), offset, prep_queue.rows(db))
    context: dict[str, Any] = {
        "state": state,
        "rows": rows,
        "compact": state.rows == "compact",
        "more_url": _more_url(state, offset, has_more),
        "origin_query": _origin_query(state),
        "archived_view": state.view == "archived",
        "bring_back_label": job_actions.BRING_BACK_FROM_ARCHIVE,
        "bulk_actions": all_jobs_bulk.VIEW_ACTIONS[state.view],
    }
    return request.app.state.templates.TemplateResponse(request=request, name="all_jobs/_rows.html", context=context)


@router.get("/jobs/live-rows", response_class=HTMLResponse)
def jobs_live_rows(request: Request, db: sqlite3.Connection = Depends(get_db)) -> Response:  # noqa: B008
    """The list's poll (#1138): the rows whose mark changed, or 204 when none did.

    ``live`` holds the page's rows in flight with the mark each one shows. With nothing changed this is one
    read of those jobs, one of the queue and one task lookup per running job. A changed row comes back even
    when its job has left the chip, so a finished job shows its new state in place. A job that is gone is
    taken off the list.
    """
    params = collapse_params(request)
    state = ListState.parse(params)
    if request.headers.get("HX-Request") != "true":
        return RedirectResponse(state.url(), status_code=303)
    shown = _parse_live(params.get("live", ""))
    if not shown:
        return Response(status_code=204)
    # Read before the jobs: a job that starts in between then shows as running, not as out of the queue (#1523).
    queued = prep_queue.rows(db)
    waiting = queue_words.waiting_rows(queued)
    marks = ",".join("?" for _ in shown)
    now = {
        fp: all_jobs.live_mark(
            stage or "",
            archived=archived_at is not None,
            drafting=_drafting(db, job_id, stage, bool(running)),
            waiting=waiting.get(job_id),
        )
        for job_id, fp, stage, archived_at, running in db.execute(
            f"SELECT id, fingerprint, stage, archived_at, {running_prep_sql('jobs.id')} "  # noqa: S608
            f"FROM jobs WHERE fingerprint IN ({marks})",
            tuple(shown),
        ).fetchall()
    }
    changed = [fp for fp, mark in shown.items() if fp in now and now[fp] != mark]
    gone = [fp for fp in shown if fp not in now]
    if not changed and not gone:
        return Response(status_code=204)
    kept = kept_briefing_fingerprints(db)
    context: dict[str, Any] = {
        "rows": _row_views(db, state, kept, all_jobs.rows_by_fingerprint(db, kept, changed), queued),
        "gone": gone,
        "compact": state.rows == "compact",
        "origin_query": _origin_query(state),
        "archived_view": False,
        "bulk_actions": all_jobs_bulk.VIEW_ACTIONS[state.view],
    }
    return request.app.state.templates.TemplateResponse(
        request=request, name="all_jobs/_live_rows.html", context=context
    )


@router.post("/jobs/start-waiting")
async def jobs_start_waiting(request: Request, db: sqlite3.Connection = Depends(get_db)) -> Response:  # noqa: B008
    """Put every held job of the prep queue back in line (#1523), then wake the worker.

    A plain form post (``PLAIN_FORM_ROUTES``). The optional ``job`` field sends the user back to that
    job's page; anything that is not a fingerprint is ignored. A refused start (no budget, no credit)
    needs no notice, because the page it returns to already says why. A locked database does.
    """
    raw = (await request.form()).get("job")
    fingerprint = parse_fingerprint(raw if isinstance(raw, str) else None)
    result = await run_in_threadpool(actions.request_start_waiting_preps, db)
    if result.outcome == "done":
        prep_queue_worker.wake()
    busy = result.outcome == "busy"
    if fingerprint is not None:
        target = job_page_url(fingerprint) + (f"?action_error={_BUSY_CODE}" if busy else "")
    else:
        target = all_jobs.view_url("researching") + (f"&error={_BUSY_CODE}" if busy else "")
    return RedirectResponse(target, status_code=303)


@router.post("/jobs/view-prefs")
async def jobs_view_prefs(request: Request, db: sqlite3.Connection = Depends(get_db)) -> Response:  # noqa: B008
    """Save or reset one chip's row choices (D4), then go back to the list.

    A plain form post (``PLAIN_FORM_ROUTES``). It writes UI preferences only. Every field is read
    through ``ListState.parse``, so the chip, the choices and the rest of the state are allow-listed,
    and the 303 goes to ``ListState.url()``, rebuilt from that state: no request value reaches
    ``Location``. An unknown chip or action is a 400. A busy writer is not an error (the choices are
    in the URL either way).
    """
    form = await request.form()
    params = _collapse([(k, v) for k, v in form.multi_items() if isinstance(v, str)])
    view = params.get("view", "")
    if view not in all_jobs.VIEW_IDS:
        raise HTTPException(status_code=400, detail="unknown view")
    action = params.get("do", "")
    if action not in ("save", "reset"):
        raise HTTPException(status_code=400, detail="unknown action")
    state = ListState.parse(params)
    if action == "save":
        shown = state.show or ()
        await run_in_threadpool(all_jobs.save_display, db, state.view, shown, state.rows)
        # Named even when empty ("none"), so the choice applies now whether or not it was remembered.
        target = state.with_(show=shown)
    else:
        reset = await run_in_threadpool(all_jobs.reset_display, db, state.view)
        # A skipped reset (busy writer) leaves the saved row, which a bare URL would cold-load straight back.
        # Naming ``show`` (empty, "none") makes the defaults apply now, as the save path does.
        target = state.with_(show=None if reset else (), rows="")
    return RedirectResponse(target.url(), status_code=303)


class _NeedsConfirm(Exception):
    """The batch needs the user's confirm and the request did not carry it."""


def _run_bulk(
    db: sqlite3.Connection,
    state: ListState,
    action: str,
    reason: str | None,
    ticked: list[str],
    select_all: bool,
    confirmed: bool,
    seen: str = "",
) -> list[tuple[str, str]]:
    """Resolve the targets from the view's own state, run the batch and return the result pairs.

    Ticked fingerprints count only when the view holds them: one it no longer holds (but whose row
    exists) is skipped and named, an unknown or malformed one is dropped.
    """
    cap = actions.BULK_CAP
    kept = kept_briefing_fingerprints(db)
    gone: list[str] = []
    if select_all:
        targets = all_jobs.view_fingerprints(db, state, kept, limit=cap + 1)
        if len(targets) > cap:
            return all_jobs_bulk.result_pairs("over")
    else:
        fps = list(dict.fromkeys(fp for fp in ticked if parse_fingerprint(fp) is not None))
        if len(fps) > cap:
            return all_jobs_bulk.result_pairs("over")
        targets = all_jobs.view_fingerprints(db, state, kept, limit=cap, only=fps)
        if fps:
            held = set(targets)
            marks = ",".join("?" for _ in fps)
            existing = {
                r[0]
                for r in db.execute(
                    f"SELECT fingerprint FROM jobs WHERE fingerprint IN ({marks})",  # noqa: S608
                    tuple(fps),
                )
            }
            gone = [fp for fp in fps if fp in existing and fp not in held]
    if all_jobs_bulk.needs_confirm(action, len(targets)) and not confirmed:
        raise _NeedsConfirm
    # Select all covers the list the user saw: a job that joined the view since the page loaded is not theirs.
    if select_all and seen != all_jobs_bulk.list_digest(targets):
        return all_jobs_bulk.result_pairs("changed")
    in_view = targets
    unready: list[str] = []
    if action == "applied":
        targets, unready = _split_appliable(db, targets, kept)
    result = actions.request_bulk(db, action, targets, reason=reason) if targets else actions.BulkResult()
    refused = set(result.skipped) | set(unready)
    in_view_order = [fp for fp in in_view if fp in refused] if unready else list(result.skipped)
    return all_jobs_bulk.result_pairs(
        action,
        changed=len(result.changed),
        already=len(result.already),
        skipped=[*in_view_order, *gone],
        busy=len(result.not_tried),
    )


def _split_appliable(db: sqlite3.Connection, targets: list[str], kept: frozenset[str]) -> tuple[list[str], list[str]]:
    """Split a bulk "I applied" batch into the jobs to try and the jobs to skip (#1560).

    A job is tried when its own page offers "I applied" (a briefing or drafts: ``briefing_ready``,
    ``materials_drafted``, or ``scored`` with a kept briefing), or when it is already applied, so the gate
    counts it as already there. The rest (not researched yet, or past applying) never reach
    :func:`actions.request_apply`, which would accept a ``scored`` job with no briefing. A job waiting in
    the prep queue keeps its "I applied" (#1523), so this reads the stage, not the Ready chip, which
    leaves waiting jobs out. ``targets`` come from the view's own query, which has already dropped
    duplicates and archived jobs. This only filters; every write is still the gate's.
    """
    if not targets:
        return [], []
    marks = ",".join("?" for _ in targets)
    keep = {
        fp
        for fp, stage in db.execute(
            f"SELECT fingerprint, stage FROM jobs WHERE fingerprint IN ({marks})",  # noqa: S608
            tuple(targets),
        )
        if stage in _APPLIABLE_STAGES or (stage == "scored" and fp in kept)
    }
    return [fp for fp in targets if fp in keep], [fp for fp in targets if fp not in keep]


@router.post("/jobs/bulk")
async def jobs_bulk(request: Request, db: sqlite3.Connection = Depends(get_db)) -> Response:  # noqa: B008
    """Apply one action to the ticked jobs, or to every job the view holds (#1463).

    A plain form post (``PLAIN_FORM_ROUTES``). Every request the page cannot send is a 400 with no
    write and no echoed text. The view is checked against ``VIEW_IDS`` before ``ListState.parse``
    (which would turn an unknown one into ``all``); the action must be one the view offers and a Pass
    reason one of the user's current chips. The targets come from the view's own query, so a crafted
    fingerprint never reaches a gate. The 303 is the list's own URL plus fixed result parameters.
    """
    form = await request.form(max_fields=_BULK_MAX_FIELDS)
    items = [(k, v) for k, v in form.multi_items() if isinstance(v, str)]
    if dict(items).get("view", "") not in all_jobs.VIEW_IDS:
        raise HTTPException(status_code=400, detail="unknown view")
    state = ListState.parse(_collapse(items))
    do, reason = form.get("do"), form.get("reason")
    if (do is None) == (reason is None):
        raise HTTPException(status_code=400, detail="bad action")
    if reason is not None:
        action = "pass"
    else:
        action = do if isinstance(do, str) and do in _DO_CODES else ""
    if action not in all_jobs_bulk.VIEW_ACTIONS[state.view]:
        raise HTTPException(status_code=400, detail="bad action")
    if action == "pass" and reason not in job_actions.pass_reason_chips(_reasons()):
        raise HTTPException(status_code=400, detail="bad reason")
    ticked = [v for k, v in items if k == "fp"]
    try:
        pairs = await run_in_threadpool(
            _run_bulk,
            db,
            state,
            action,
            reason if isinstance(reason, str) else None,
            ticked,
            form.get("all") == "1",
            form.get("confirmed") == "1",
            str(form.get("seen") or ""),
        )
    except _NeedsConfirm:
        raise HTTPException(status_code=400, detail="needs confirm") from None
    return RedirectResponse(f"{state.url()}&{urlencode(pairs)}", status_code=303)
