"""The Learned page, ``GET /learned/`` (#1405): what findajob has learned, as five cards.

One GET route that only reads: no cookie, no write, no unsafe route. The rules behind each card, and
nearly every word, are in :mod:`findajob.web.learned`. The page is not linked from any page yet (#1406).

Undo on the Rules card is a plain form to the existing ``POST /board/filter-proposals/{id}/revert`` with
``next=learned``; that route answers a non-HTMX request with a 303 back here and a fixed notice code
(``?done=rule_undone`` or ``?action_error=rule_gone``). Only those two codes show a sentence, and any other
value shows nothing and is never echoed.

The file read for the companies card runs before the database snapshot, so the page stays correct when it
lands mid-request. The snapshot covers the database only.
"""

from __future__ import annotations

import sqlite3
import sys
from datetime import datetime

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import HTMLResponse, Response

from findajob.db import read_snapshot
from findajob.timeutil import local_tz, local_zoneinfo, today_local
from findajob.web import learned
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

# Where each card's button goes: pages that already exist.
SCORE_CHECK_URL = "/board/score-check/"
PASSED_URL = "/board/filter-proposals/#passed"
EMAILS_URL = "/board/rejections-review/"
REVERT_URL = "/board/filter-proposals/{id}/revert"

_DONE_CODE = "rule_undone"
_ERROR_CODE = "rule_gone"


def _now() -> datetime:
    """Timezone-aware now in the stack's zone. Tests patch this."""
    return datetime.now(local_zoneinfo())


def page_notice(done: str, error: str) -> str:
    """The sentence for the one code each query value may carry; anything else gives "" and is not echoed."""
    if error == _ERROR_CODE:
        return learned.notice(error)
    if done == _DONE_CODE:
        return learned.notice(done)
    return ""


@router.get("/learned/", response_class=HTMLResponse)
def learned_page(
    request: Request,
    done: str = Query(""),
    action_error: str = Query(""),
    db: sqlite3.Connection = Depends(get_db),  # noqa: B008
) -> Response:
    now = _now()
    tz = local_tz()
    today = today_local(tz, now)
    companies = learned.companies(request.app.state.base_root, today=today, tz=tz)
    with read_snapshot(db):
        match = learned.match_summary(db)
        reasons = learned.passed_reasons(db)
        rules = learned.rules_in_use(db, today=today, tz=tz)
        emails = learned.emails_confirmed(db, now=now, tz=tz)
    return request.app.state.templates.TemplateResponse(
        request=request,
        name="learned/learned.html",
        context={
            "w": learned,
            "t": sys.modules[__name__],
            "notice": page_notice(done, action_error),
            "match": match,
            "passed_line": learned.why_passed_line(reasons),
            "passed_more": learned.has_more_reasons(reasons),
            "rules": rules,
            "rules_line": learned.rules_line(len(rules)),
            "companies": companies,
            "emails": emails,
        },
    )
