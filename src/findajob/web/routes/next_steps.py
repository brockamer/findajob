"""The Next steps home, ``GET /next/`` and ``GET /next/steps`` (#1404): what needs the user, most important first.

``GET /next/`` renders the page. ``GET /next/steps?v=<digest>`` renders the ``#next-body`` fragment
the page polls (``hx-trigger`` every 10 seconds, only while the tab is visible) and only while work is
in flight: a research or a set of interview notes is being written. The fragment answers:

- 303 to ``/next/`` without ``HX-Request: true``;
- 204 when ``v`` is 16 lowercase hex characters, equals the current digest and work is still in flight:
  htmx swaps nothing, so the trigger and the user's focus stay;
- 200 with the fresh wrapper otherwise. The wrapper carries the poll only while work is in flight,
  so a poll whose digest did not move but whose work has ended still stops. ``v`` is never echoed.

``GET /next/`` also reads ``?done=`` and ``?action_error=``, the fixed codes an action answers with
(``return_to.next_url``); :func:`findajob.web.next_steps.page_notice` turns only the known ones into a
sentence, above the polled body so the poll does not replace it. ``?done=<list code>&job=<fingerprint>`` (#1461,
after Later, Pass, They passed or Withdrew on a job page opened from here) shows ``job_actions.list_result``'s
one-line result with its Undo, above the polled body too, and only while the job is still in that status.

``?done=closed_archived&batch=<id>`` and ``?done=closed_undone&n=<n>`` answer the closed-jobs card's two
posts, which go to ``routes.archive_closed`` (#1485).

Both routes only read: no cookie, no write, no unsafe route. A title rule's third button posts to
``/learned/title-rules/{id}/narrow`` (#1537), which is in ``PLAIN_FORM_ROUTES`` too.
A step button is a link to the page that already does the job, or (#1406c) a plain form post to an
existing route with a hidden ``next=next`` (Pass, They passed, the three answers to a rejection email,
Update now), which answers 303 back to ``/next/`` for a request that is not HTMX. Search now is a plain
form to ``POST /board/trigger-triage`` with ``next=decide``. Every one of those routes is already in
``PLAIN_FORM_ROUTES``; none is added. The rules are
in :mod:`findajob.web.next_steps`.
The top bar links to the page (Next steps), and so does decide's "Done for now". Its one link
to Spending is the "See spending" button of a money card (budget nearly used or used up, credit low),
never shown in the default state (#1405).
"""

from __future__ import annotations

import re
import sqlite3
from datetime import datetime
from typing import Any, Literal

from fastapi import APIRouter, BackgroundTasks, Depends, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response

from findajob import actions, openrouter_credits, prep_queue, rule_files, search_pause
from findajob.config_loader import load_spend_ceiling
from findajob.db import read_snapshot
from findajob.timeutil import local_zoneinfo
from findajob.web import decide, job_actions, new_matches, next_steps, setup_reminders, update_check, watchtower
from findajob.web.cron_registry import CRON_TILES_BY_SLUG, is_currently_running
from findajob.web.return_to import NEXT_ORIGIN, NEXT_PATH, parse_n
from findajob.web.routes.decide import SEARCH_NOW_URL, reject_reasons
from findajob.web.routes.learned import title_rules_and_exceptions
from findajob.web.routes.materials import get_db
from findajob.web.routes.rejections_review import legal_reattribute_targets
from findajob.web.routes.settings_search_pause import pause_banner, skip_label

router = APIRouter()

_DIGEST_RE = re.compile(r"[0-9a-f]{16}")


def _now() -> datetime:
    """Naive local time in the stack's zone (the zone the scheduler runs in). Tests patch this."""
    return datetime.now(local_zoneinfo()).replace(tzinfo=None)


def _any_held(db: sqlite3.Connection) -> bool:
    return any(entry.hold_reason for entry in prep_queue.rows(db))


def _home(request: Request, background_tasks: BackgroundTasks, db: sqlite3.Connection) -> next_steps.Home:
    """Everything the page shows, with each input read once.

    ``now`` is the one clock: the greeting and ``today`` both come from it, and ``tz`` is ``None`` for
    the stack's own zone, the zone ``_now`` reads. The setup reminders read the board banners' dismissal
    cookies and write none. The search facts are passed as callables, so a page with steps and every
    poll of it read none of them.

    The budget file and the credit lookup are read before the snapshot, once each, and handed to
    ``build``. Every database read of the page, the kept-briefing set and ``build``'s own, runs inside one
    ``read_snapshot``, so the counts, the cards and the poll flag agree even when a prep task finishes
    mid-request.

    ``actions.waiting_block`` (#1523) is one more slow read before the snapshot, asked only when a job is
    held. A job held between that look and the snapshot has the page built a second time, with the answer.
    The snapshot covers the database only. Three other reads run inside the block and it
    does not cover them: the filesystem reads (briefing files, interview folders), and the two search
    facts read only for the empty state, whether a search is running (the events log) and when the
    next search runs (the schedule).
    """
    base_root = request.app.state.base_root
    now = _now()

    def search_enabled() -> bool:
        tile = CRON_TILES_BY_SLUG.get("triage")
        return tile is not None and tile.enabled

    update = update_check.update_banner_state(request, background_tasks)
    timezone = setup_reminders.timezone_reminder(request.cookies, base_root)
    sources = setup_reminders.sources_reminder(request.cookies)
    sources_empty = setup_reminders.sources_empty()
    # The slow reads come before the snapshot: the credit lookup is an HTTP call, cached for five
    # minutes, so a poll every ten seconds does not call out. The budget is a file.
    credit = openrouter_credits.credit_lookup()
    ceiling = load_spend_ceiling()
    # The setup card and the money cards read the one value, so they cannot disagree about a budget.
    budget = setup_reminders.budget_reminder(request.cookies, ceiling_set=ceiling is not None)
    reasons = reject_reasons()
    title_rules, exceptions = title_rules_and_exceptions()
    unusable = rule_files.broken()  # two file reads, before the snapshot
    paused = search_pause.is_paused(base_root)  # a file read, before the snapshot
    # Configured and sendable: a token that cannot go in a header would only make the button fail.
    can_update = watchtower.watchtower_token_usable()
    checked = _any_held(db)
    block = actions.waiting_block(db) if checked else None

    def page(block: Literal["budget", "credit"] | None) -> next_steps.Home:
        with read_snapshot(db):
            return next_steps.build(
                db,
                kept=new_matches.kept_briefing_fingerprints(db),
                today=now.date(),
                tz=None,
                now=now,
                companies_root=request.app.state.companies_root,
                update=update,
                timezone=timezone,
                budget=budget,
                sources=sources,
                when=lambda: decide.next_search_words(now),
                search_enabled=search_enabled,
                searching=lambda: is_currently_running("triage", base_root),
                ceiling=ceiling,
                credit=credit,
                reasons=reasons,
                email_targets=lambda: legal_reattribute_targets(db),
                can_update=can_update,
                sources_empty=sources_empty,
                title_rules=title_rules,
                exceptions=exceptions,
                paused=paused,
                block=block,
                unusable=unusable,
            )

    home = page(block)
    if home.held and not checked:
        home = page(actions.waiting_block(db))
    return home


def _context(home: next_steps.Home) -> dict[str, Any]:
    return {"home": home, "labels": decide, "search_url": SEARCH_NOW_URL}


@router.get("/next/", response_class=HTMLResponse)
def next_page(
    request: Request,
    background_tasks: BackgroundTasks,
    done: str = Query(""),
    action_error: str = Query(""),
    job: str = Query(""),
    n: str = Query(""),
    rule: str = Query(""),
    batch: str = Query(""),
    db: sqlite3.Connection = Depends(get_db),  # noqa: B008
) -> Response:
    """The page. ``done`` and ``action_error`` are fixed codes: only a known one shows its sentence.

    ``done=rule_hidden&rule=<id>`` shows the confirmation after Hide them with its Undo, while that rule
    is still applied (#1559). ``done=closed_archived&batch=<id>`` shows the same kind of line after closed
    jobs were archived, while any of them still is (#1485).
    """
    home = _home(request, background_tasks, db)
    context = {
        **_context(home),
        "pause_banner": pause_banner(request.app.state.base_root),
        "skip_label": skip_label(request.app.state.base_root),
        "notice": next_steps.page_notice(
            done,
            action_error,
            parse_n(n),
            decide.next_search_words(_now()) if done == "search_resumed" else None,
            paused=search_pause.is_paused(request.app.state.base_root),
        ),
        "result": job_actions.list_result(db, done, job, NEXT_ORIGIN),
        "undo_result": next_steps.rule_result(db, done, rule) or next_steps.closed_result(db, done, batch),
    }
    return request.app.state.templates.TemplateResponse(request=request, name="next_steps/next.html", context=context)


@router.get("/next/steps", response_class=HTMLResponse)
def next_steps_fragment(
    request: Request,
    background_tasks: BackgroundTasks,
    v: str = Query(""),
    db: sqlite3.Connection = Depends(get_db),  # noqa: B008
) -> Response:
    """The ``#next-body`` wrapper for the poll. ``v`` is compared, never rendered."""
    if request.headers.get("HX-Request") != "true":
        return RedirectResponse(NEXT_PATH, status_code=303)
    home = _home(request, background_tasks, db)
    if home.in_flight and _DIGEST_RE.fullmatch(v) and v == home.digest:
        return Response(status_code=204)
    return request.app.state.templates.TemplateResponse(
        request=request, name="next_steps/_body.html", context=_context(home)
    )
