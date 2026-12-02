"""The Spending page, ``GET /spending/`` (#1405).

One GET route that only reads: no cookie, no write, no unsafe route. What it shows, and every word of
it, is in :mod:`findajob.web.spending`. The page is not linked from any page yet (#1406).

The slow reads run before the database snapshot, so the page stays correct when one of them lands
mid-request: the credit lookup (an HTTP call, cached for five minutes), the budget file and the role
files that name the groups of work. The snapshot covers the database only.
"""

from __future__ import annotations

import sqlite3
from datetime import datetime

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse, Response

from findajob import openrouter_credits
from findajob.config_loader import load_spend_ceiling
from findajob.db import read_snapshot
from findajob.timeutil import local_tz, local_zoneinfo
from findajob.web import spending
from findajob.web.routes.materials import get_db

router = APIRouter()


def _now() -> datetime:
    """Timezone-aware now in the stack's zone. Tests patch this."""
    return datetime.now(local_zoneinfo())


@router.get("/spending/", response_class=HTMLResponse)
def spending_page(
    request: Request,
    db: sqlite3.Connection = Depends(get_db),  # noqa: B008
) -> Response:
    credit = openrouter_credits.credit_lookup()
    ceiling = load_spend_ceiling()
    groups = spending.operation_groups()
    now = _now()
    with read_snapshot(db):
        page = spending.build(db, now=now, tz=local_tz(), ceiling=ceiling, credit=credit, groups=groups)
    return request.app.state.templates.TemplateResponse(
        request=request,
        name="spending/spending.html",
        context={"page": page, "w": spending},
    )
