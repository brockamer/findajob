"""The Learned page, ``GET /learned/`` (#1405): what findajob has learned, as five cards.

``GET /learned/`` only reads: no cookie, no write. The rules behind each card, and nearly every word, are in
:mod:`findajob.web.learned`.

The one unsafe route under ``/learned`` is ``POST /learned/my-rules/{rule_id}/undo`` (#1406): a plain form that
removes a rule the user added, through ``user_rules.request_remove_title_rule``, and answers 303 to this page
(``next=learned``) or to the rules page (``next=rules``). Undo of a suggested rule is a plain form to the
existing ``POST /board/filter-proposals/{id}/revert`` with ``next=learned`` or ``next=rules``. Both routes
answer with a fixed notice code (``?done=rule_undone``, ``?done=my_rule_undone`` or ``?action_error=rule_gone``);
:func:`findajob.web.learned.page_notice` turns only those into a sentence, and any other value shows nothing
and is never echoed.

The file read for the companies card runs before the database snapshot, so the page stays correct when it
lands mid-request. The snapshot covers the database only.
"""

from __future__ import annotations

import re
import sqlite3
import sys
from datetime import datetime

from fastapi import APIRouter, Depends, Form, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response

from findajob import user_rules
from findajob.config_loader import ConfigError, load_hard_reject_patterns
from findajob.db import read_snapshot
from findajob.timeutil import local_tz, local_zoneinfo, today_local
from findajob.web import learned
from findajob.web.return_to import learned_url, next_url, parse_n, rules_url, wants_learned, wants_next
from findajob.web.routes.materials import get_db

router = APIRouter()

# Visible words that are not rules of a card (plan strings 1 to 4, 10, 11, 14, 19 to 21, 23 and 28).
TITLE = "What findajob learned - findajob"
HEADING = "What findajob learned"
SUBLINE = "findajob's questions show up in Next steps. This page keeps the record."
MATCH_TITLE = "Is the match working?"
PASSED_TITLE = "Why you passed"
RULES_TITLE = "Rules in use"
COMPANIES_TITLE = "Companies found for you"
EMAILS_TITLE = "Emails you confirmed"
DETAILS = "Details"
SEE_ALL = "See all"
ANSWER = "Answer"
UNDO = "Undo"
UNDO_TITLE = "Undo this rule?"
UNDO_BODY = "Jobs it hid come back as they were. findajob won't suggest this rule again."
UNDO_SUBMIT = "Undo rule"
USER_RULE_TAG = learned.USER_RULE_TAG
MY_UNDO_BODY = learned.MY_UNDO_BODY

# Where each card's button goes: pages that already exist.
SCORE_CHECK_URL = "/board/score-check/"
PASSED_URL = "/board/filter-proposals/#passed"
EMAILS_URL = "/board/rejections-review/"
REVERT_URL = "/board/filter-proposals/{id}/revert"
MY_UNDO_URL = "/learned/my-rules/{id}/undo"
SHOW_URL = "/learned/title-rules/{id}/show"
KEEP_URL = "/learned/title-rules/{id}/keep"
SHOW_AGAIN = learned.SHOW_AGAIN
KEEP_HIDING = learned.KEEP_HIDING

_RULE_ID = re.compile(r"[0-9a-f]{16}")


def _now() -> datetime:
    """Timezone-aware now in the stack's zone. Tests patch this."""
    return datetime.now(local_zoneinfo())


def user_rules_for_card() -> list[user_rules.UserRule]:
    """The rules the user added. A rules file that cannot be read gives none."""
    try:
        return user_rules.title_rules()
    except ConfigError:
        return []


def my_rules() -> list[learned.UserRuleInUse]:
    """The user's title rules in plain words. A rules file that cannot be read shows none."""
    return learned.user_rules_in_use(user_rules_for_card())


def title_rule_patterns() -> list[tuple[str, str]]:
    """Every title rule as ``(category, pattern)``, in file order. A rules file that cannot be read gives none."""
    try:
        return load_hard_reject_patterns()[0]
    except ConfigError:
        return []


@router.get("/learned/", response_class=HTMLResponse)
def learned_page(
    request: Request,
    done: str = Query(""),
    action_error: str = Query(""),
    n: str = Query(""),
    db: sqlite3.Connection = Depends(get_db),  # noqa: B008
) -> Response:
    now = _now()
    tz = local_tz()
    today = today_local(tz, now)
    companies = learned.companies(request.app.state.base_root, today=today, tz=tz)
    patterns = title_rule_patterns()
    mine = user_rules_for_card()
    with read_snapshot(db):
        match = learned.match_summary(db)
        reasons = learned.passed_reasons(db)
        card = learned.rules_card(db, mine, title_rules=patterns, today=today, tz=tz)
        emails = learned.emails_confirmed(db, now=now, tz=tz)
    return request.app.state.templates.TemplateResponse(
        request=request,
        name="learned/learned.html",
        context={
            "w": learned,
            "t": sys.modules[__name__],
            "notice": learned.page_notice(done, action_error, parse_n(n)),
            "match": match,
            "passed_line": learned.why_passed_line(reasons),
            "passed_more": learned.has_more_reasons(reasons),
            "rules": card.rules,
            "my_rules": card.mine,
            "setup_rules": card.setup,
            "rules_line": card.line,
            "companies": companies,
            "emails": emails,
        },
    )


@router.post("/learned/my-rules/{rule_id}/undo", response_model=None)
def undo_my_rule(
    rule_id: str,
    next: str = Form(""),
    db: sqlite3.Connection = Depends(get_db),  # noqa: B008
) -> RedirectResponse:
    """Remove one title rule, of any category, through the one gate, then 303 back with a fixed notice code.

    A plain form: there is no HTMX answer. ``next`` is a name, never a URL: ``learned`` goes to the Learned
    page and anything else, the same as the suggested-rule revert, to the rules page. ``rule_id`` is the opaque
    id from ``user_rules.rule_id`` (16 lowercase hex characters); any other shape is a 404.
    """
    if _RULE_ID.fullmatch(rule_id) is None:
        raise HTTPException(status_code=404)
    result = user_rules.request_remove_title_rule(db, rule_id)
    removed = result.status == "done"
    done_n = result.restored or None if removed else None
    if wants_learned(next):
        target = learned_url(done="my_rule_undone", n=done_n) if removed else learned_url(error="rule_gone")
    else:
        target = rules_url(done="my_rule_undone", n=done_n) if removed else rules_url(error="rule_gone")
    return RedirectResponse(url=target, status_code=303)


def _answer(
    next_name: str, *, done: str | None = None, error: str | None = None, n: int | None = None
) -> RedirectResponse:
    """303 to Next steps for ``next=next``, otherwise to Learned. ``next`` is a name, never a URL."""
    if wants_next(next_name):
        return RedirectResponse(url=next_url(done=done, error=error, n=n), status_code=303)
    return RedirectResponse(url=learned_url(done=done, error=error, n=n), status_code=303)


@router.post("/learned/title-rules/{rule_id}/show", response_model=None)
def show_title_rule(
    rule_id: str,
    next: str = Form(""),
    db: sqlite3.Connection = Depends(get_db),  # noqa: B008
) -> RedirectResponse:
    """Show these jobs again: remove the rule through the one gate; the good matches it hid come back.

    A plain form. The answer carries ``done=rule_shown`` and ``n``, the good matches restored, or
    ``action_error=rule_gone`` when the rule is no longer there. ``rule_id`` is 16 lowercase hex characters,
    any other shape is a 404.
    """
    if _RULE_ID.fullmatch(rule_id) is None:
        raise HTTPException(status_code=404)
    result = user_rules.request_remove_title_rule(db, rule_id)
    if result.status != "done":
        return _answer(next, error="rule_gone")
    return _answer(next, done="rule_shown", n=result.restored)


@router.post("/learned/title-rules/{rule_id}/keep", response_model=None)
def keep_title_rule(
    rule_id: str,
    next: str = Form(""),
    db: sqlite3.Connection = Depends(get_db),  # noqa: B008
) -> RedirectResponse:
    """Keep hiding them: record the decision, so the rule is asked about again only when new checks arrive."""
    if _RULE_ID.fullmatch(rule_id) is None:
        raise HTTPException(status_code=404)
    if user_rules.request_keep_title_rule(db, rule_id) != "done":
        return _answer(next, error="rule_gone")
    return _answer(next, done="rule_kept")
