"""Review queue for rejection-driven prefilter proposals (/board/filter-proposals).

Mirrors rejections_review.py. Operator approves (with provenance + preview +
editable regex), skips, or reverts. PATH A panel surfaces the scorer's existing
auto-learning read-only.

The page, the suggestion card and the confirm fragment render on the new shell
(``learned/rules.html``, ``_rule_card.html``, ``_rule_confirm.html``, #1405). The gates in
``findajob.filter_proposals`` are unchanged and every HTMX id, target and ``hx-post`` is as it was.
The pattern is shown only inside the card's Advanced disclosure; everywhere else a rule is its plain
words (``learned.rule_words``). The old templates stay in the tree for rollback.
"""

from __future__ import annotations

import json
import sqlite3
import sys

from fastapi import APIRouter, Depends, Form, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from findajob import filter_proposals, rule_files, search_pause
from findajob.audit import log_event
from findajob.config_loader import ConfigError
from findajob.db import read_snapshot
from findajob.timeutil import local_tz, today_local
from findajob.web import learned, pause_words, rule_button_words
from findajob.web.return_to import (
    RULES_PATH,
    learned_url,
    next_url,
    parse_n,
    rules_page_url,
    rules_url,
    wants_learned,
    wants_next,
    wants_rules,
)
from findajob.web.routes import learned as learned_route
from findajob.web.routes.materials import get_db

router = APIRouter()

# Visible words of the restyled page (plan strings 17 to 21, 33 to 42; 13 for an empty passed list).
# The undo words are the Learned page's, so the two pages say the same thing (the undo sheet reads them off ``t``).
UNDO = learned_route.UNDO
UNDO_TITLE = learned_route.UNDO_TITLE
UNDO_BODY = learned_route.UNDO_BODY
UNDO_SUBMIT = learned_route.UNDO_SUBMIT
REVERT_URL = learned_route.REVERT_URL
MY_UNDO_URL = learned_route.MY_UNDO_URL
MY_UNDO_BODY = learned_route.MY_UNDO_BODY
USER_RULE_TAG = learned_route.USER_RULE_TAG
SHOW_URL = learned_route.SHOW_URL
KEEP_URL = learned_route.KEEP_URL
SHOW_AGAIN = learned_route.SHOW_AGAIN
KEEP_HIDING = learned_route.KEEP_HIDING
NARROW_URL = learned_route.NARROW_URL
HIDE_ALL_URL = learned_route.HIDE_ALL_URL
NARROW = learned_route.NARROW
HIDE_THOSE = learned_route.HIDE_THOSE
TITLE = "Rules - findajob"
HEADING = "Rules that hide jobs"
SUBLINE = (
    "findajob suggests a rule when it sees a pattern in the jobs you pass on. Nothing is hidden until you say yes."
)
SUGGESTED = "Suggested"
IN_USE = "In use"
PASSED = "Jobs you passed on"
NO_SUGGESTIONS = "No suggestions right now. findajob looks for new ones once a week."
NO_RULES_IN_USE = "No rules hide jobs yet."
PASSED_NOTE = "Grouped by reason. Nothing here hides a job on its own."
ADVANCED = "Advanced"
PATTERN_LABEL = "The rule's pattern. Edit with care."
HIDE_THEM = rule_button_words.HIDE_THEM
SKIP = rule_button_words.SKIP
CONFIRM_ALSO_HIDE = "This would also hide {d} good or strong matches"
CONFIRM_ALSO_HIDE_ONE = "This would also hide 1 good or strong match"
CONFIRM_NOT_ACTED = "You haven't acted on them yet:"
CONFIRM_LEAVE = "They will leave your list. Hide them only if that's what you want."
HIDE_ANYWAY = "Hide them anyway"
CANCEL = "Cancel"
# The notice on the rules page after Hide them on a Next steps card hit the confirm (``?action_error=needs_confirm``).
# Only this page reads the code: Learned shows nothing for it.
NEEDS_CONFIRM_CODE = "needs_confirm"
NEEDS_CONFIRM = (
    "This rule would also hide some good matches you haven't looked at yet. "
    "Choose Hide them to see them first; nothing is hidden until you confirm."
)
PATTERN_ERROR = "findajob couldn't use that pattern. Check it under Advanced, or skip this rule."
# The passed-on rows name this many example titles.
PASSED_TITLES = 3


def _plural(n: int, one: str, many: str) -> str:
    return one if n == 1 else many


def _also_hide(danger: int) -> str:
    return CONFIRM_ALSO_HIDE_ONE if danger == 1 else CONFIRM_ALSO_HIDE.format(d=danger)


def _basis_line(count: int, reason: str, example: str) -> str:
    line = f"Based on {count} jobs you passed on as “{reason}”"
    return f"{line}, such as “{example}”." if example else f"{line}."


def _preview_line(count: int, danger: int) -> str:
    matched = "no jobs" if count == 0 else f"{count} {_plural(count, 'job', 'jobs')}"
    line = f"When findajob suggested it, it matched {matched} in your list."
    if danger > 0:
        line += f" {danger} of them are good or strong matches you haven't acted on."
    return line


def _words() -> object:
    """This module, as the ``t`` the templates read their words from."""
    return sys.modules[__name__]


def _in_place(request: Request, next_name: str) -> bool:
    """True for ``next=next`` on a request that is not HTMX: the answer goes back to Next steps."""
    return wants_next(next_name) and not request.headers.get("HX-Request")


def _hx_or_redirect(request: Request, next_name: str = "", status: int = 200) -> HTMLResponse | RedirectResponse:
    if request.headers.get("HX-Request"):
        return HTMLResponse("", status_code=status)
    if wants_next(next_name):
        return RedirectResponse(url=next_url(), status_code=303)
    return RedirectResponse(url=RULES_PATH, status_code=303)


def _item(r: sqlite3.Row) -> dict:
    support_sample = json.loads(r["support_sample"] or "[]")
    if not isinstance(support_sample, list):
        support_sample = []
    example = next((t.strip() for t in support_sample if isinstance(t, str) and t.strip()), "")
    return {
        "id": r["id"],
        "pattern": r["pattern"],
        "source_reason": r["source_reason"],
        "support_count": r["support_count"],
        "support_sample": support_sample,
        "preview_count": r["preview_count"],
        "preview_danger_count": r["preview_danger_count"],
        "preview_sample": json.loads(r["preview_sample"] or "[]"),
        # The card's words: the pattern itself is shown only under Advanced.
        "words": learned.rule_words(r["pattern"], support_sample),
        "basis": _basis_line(r["support_count"] or 0, r["source_reason"] or "", example),
        "preview": _preview_line(r["preview_count"] or 0, r["preview_danger_count"] or 0),
    }


def _path_a(db: sqlite3.Connection) -> list[dict]:
    return learned.passed_reasons(db)


@router.get("/board/filter-proposals/", response_class=HTMLResponse)
def index(
    request: Request,
    done: str = Query(""),
    action_error: str = Query(""),
    n: str = Query(""),
    db: sqlite3.Connection = Depends(get_db),  # noqa: B008
) -> HTMLResponse:
    tz = local_tz()
    patterns, exceptions = learned_route.title_rules_and_exceptions()
    mine = learned_route.user_rules_for_card()
    with read_snapshot(db):
        rows = db.execute(
            "SELECT * FROM filter_proposals WHERE status='pending' ORDER BY created_at DESC, id DESC"
        ).fetchall()
        card = learned.rules_card(db, mine, title_rules=patterns, exceptions=exceptions, today=today_local(tz), tz=tz)
        passed = _path_a(db)
    items = [_item(r) for r in rows]
    templates = request.app.state.templates
    return templates.TemplateResponse(
        request=request,
        name="learned/rules.html",
        context={
            "t": _words(),
            # The empty suggestions line promises a weekly run; a paused search gives no such promise (#1467).
            "no_suggestions": pause_words.NO_SUGGESTIONS_PAUSED
            if search_pause.is_paused(request.app.state.base_root)
            else NO_SUGGESTIONS,
            "items": items,
            "pending_count": len(items),
            "rules": card.rules,
            "my_rules": card.mine,
            "setup_rules": card.setup,
            "rules_unreadable": rule_files.TITLE_RULES_UNREADABLE if rule_files.title_rules_broken() else "",
            "notice": learned.page_notice(done, action_error, parse_n(n)),
            "top_notice": NEEDS_CONFIRM if action_error == NEEDS_CONFIRM_CODE else "",
            "passed": [{"line": learned.reason_item(c), "titles": c["sample"][:PASSED_TITLES]} for c in passed],
            "no_passed": learned.NO_PASSED_JOBS,
        },
    )


@router.get("/board/filter-proposals/widget", response_class=HTMLResponse)
def widget(
    request: Request,
    db: sqlite3.Connection = Depends(get_db),  # noqa: B008
) -> HTMLResponse:
    n = db.execute("SELECT COUNT(*) FROM filter_proposals WHERE status='pending'").fetchone()[0]
    return request.app.state.templates.TemplateResponse(
        request=request,
        name="board/_filter_proposals_widget.html",
        context={"filter_proposals_pending": n},
    )


@router.get("/board/filter-proposals/{proposal_id}/card", response_class=HTMLResponse)
def card(
    proposal_id: int,
    request: Request,
    db: sqlite3.Connection = Depends(get_db),  # noqa: B008
) -> HTMLResponse:
    """Cancel-restore: re-render a single pending card."""
    r = db.execute("SELECT * FROM filter_proposals WHERE id=? AND status='pending'", (proposal_id,)).fetchone()
    if r is None:
        return HTMLResponse("", status_code=200)
    return request.app.state.templates.TemplateResponse(
        request=request,
        name="learned/_rule_card.html",
        context={"it": _item(r), "t": _words()},
    )


@router.post("/board/filter-proposals/{proposal_id}/apply", response_model=None)
def apply(
    proposal_id: int,
    request: Request,
    pattern: str = Form(""),
    confirm: str = Form(""),
    next: str = Form(""),
    db: sqlite3.Connection = Depends(get_db),  # noqa: B008
) -> HTMLResponse | RedirectResponse:
    """Apply a rule through the one gate. The danger confirm stays on the rules page.

    ``next=next`` (the Hide them button of a Next steps card, #1406) changes the answer of a non-HTMX
    request only: 303 to ``/next/`` once the rule is applied (or was already decided). A rule that needs the
    danger confirm, or a pattern that cannot be read, goes 303 to the rules page and applies nothing: the
    confirm is never bypassed. The confirm lands with ``action_error=needs_confirm``, which the page says in words.
    ``next`` is a name, never a URL; every other request is answered as before. An applied rule goes to
    ``/next/?done=rule_hidden&rule=<id>``, where the page confirms it with an Undo (#1559).
    """
    in_place = _in_place(request, next)
    try:
        result = filter_proposals.apply_proposal(db, proposal_id, pattern, force=(confirm == "1" and not in_place))
    except (ConfigError, OSError, UnicodeError) as e:
        # The last two are answered only for a rules file that cannot be opened or decoded. A write that
        # failed says nothing about the pattern.
        if not isinstance(e, ConfigError) and not rule_files.title_rules_broken():
            raise
        if in_place:
            return RedirectResponse(url=RULES_PATH, status_code=303)
        # One fixed sentence: the exception text quotes the pattern, so it is never echoed. The card
        # comes back with it (Advanced is there to open); a proposal that is gone gets the sentence alone.
        row = db.execute("SELECT * FROM filter_proposals WHERE id=? AND status='pending'", (proposal_id,)).fetchone()
        return request.app.state.templates.TemplateResponse(
            request=request,
            name="learned/_rule_card.html",
            context={
                "it": _item(row) if row is not None else None,
                "t": _words(),
                "error": rule_files.CANNOT_ADD if rule_files.title_rules_broken() else PATTERN_ERROR,
                # What the operator typed, so "Check it under Advanced" points at it. The template escapes it.
                "pattern_shown": pattern,
            },
        )
    if result.get("result") == "needs_confirm":
        if in_place:
            return RedirectResponse(url=rules_page_url(error=NEEDS_CONFIRM_CODE), status_code=303)
        return request.app.state.templates.TemplateResponse(
            request=request,
            name="learned/_rule_confirm.html",
            context={
                "t": _words(),
                "proposal_id": proposal_id,
                "pattern": pattern,
                "danger_count": result["danger_count"],
                "danger_sample": result["danger_sample"],
                "also_hide": _also_hide(result["danger_count"]),
            },
        )
    if in_place and result.get("result") == "applied":
        return RedirectResponse(url=next_url(done="rule_hidden", rule=proposal_id), status_code=303)
    return _hx_or_redirect(request, next)


@router.post("/board/filter-proposals/{proposal_id}/skip", response_model=None)
def skip(
    proposal_id: int,
    request: Request,
    next: str = Form(""),
    db: sqlite3.Connection = Depends(get_db),  # noqa: B008
) -> HTMLResponse | RedirectResponse:
    """Skip a rule. ``next=next`` (a Next steps card, #1406) answers a non-HTMX request 303 to ``/next/``,
    with ``done=rule_skipped`` once the suggestion was skipped (#1559)."""
    skipped = filter_proposals.skip_proposal(db, proposal_id)
    if skipped and _in_place(request, next):
        return RedirectResponse(url=next_url(done="rule_skipped"), status_code=303)
    return _hx_or_redirect(request, next)


@router.post("/board/filter-proposals/{proposal_id}/revert", response_model=None)
def revert(
    proposal_id: int,
    request: Request,
    next: str = Form(""),
    db: sqlite3.Connection = Depends(get_db),  # noqa: B008
) -> HTMLResponse | RedirectResponse:
    """Undo an applied rule through the one revert gate.

    ``next=learned`` (Undo on the Learned page, #1405) and ``next=rules`` (Undo on the rules page, #1406)
    change the answer of a non-HTMX request only: 303 to ``/learned/`` or to the rules page's In use section,
    with a fixed notice code. ``next`` is a name, never a URL; any other value, and every HTMX request, is
    answered exactly as before. ``next=next`` (Undo in the Next steps notice after Hide them, #1559) is the
    same: 303 to ``/next/?done=rule_undone``, or ``action_error=rule_gone``.

    A rules file that cannot be read changes nothing and answers ``action_error=rule_not_saved``: on the page
    ``next`` names, else on the rules page, which an HTMX request is sent to with ``HX-Redirect`` so that
    the rule's row is not swapped away.
    """
    try:
        reverted = filter_proposals.revert_proposal(db, proposal_id)
    except (ConfigError, OSError, UnicodeError) as exc:
        log_event("filter_proposal_revert_not_saved", error=type(exc).__name__)
        if request.headers.get("HX-Request"):
            return HTMLResponse("", headers={"HX-Redirect": rules_url(error="rule_not_saved")})
        if wants_next(next):
            target = next_url(error="rule_not_saved")
        elif wants_learned(next):
            target = learned_url(error="rule_not_saved")
        else:
            target = rules_url(error="rule_not_saved")
        return RedirectResponse(url=target, status_code=303)
    if not request.headers.get("HX-Request"):
        done, error = ("rule_undone", None) if reverted else (None, "rule_gone")
        if wants_next(next):
            return RedirectResponse(url=next_url(done=done, error=error), status_code=303)
        if wants_learned(next):
            return RedirectResponse(url=learned_url(done=done, error=error), status_code=303)
        if wants_rules(next):
            return RedirectResponse(url=rules_url(done=done, error=error), status_code=303)
    return _hx_or_redirect(request)
