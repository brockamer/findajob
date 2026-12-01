"""The decide deck, ``GET /decide/`` (#1402): new matches one at a time.

The page shows the first job of the queue (``new_matches.load_queue``) the user has not
skipped, with its facts and three choices: Research it, Later and Pass (with the reason chips),
plus "Hide jobs like this…". Every choice is a plain form to the job page's own route
(``/jobs/{fp}/research``, ``/later``, ``/pass``, ``/hide-like-this``) with ``next=decide``, the
current ``n`` and every ``skip``; the route answers 303 back here (``return_to.decide_url``). This
module adds no unsafe route and writes nothing.

``n`` (how many cards the user has passed this session) and ``skip`` (the fingerprints skipped)
live in the query string only. Skip is a plain link to ``?n=<n+1>&skip=…&skip=<current>``.
Only the fixed codes in ``decide.NOTICE_CODES`` and ``done=hidden`` turn into a notice; any other
value shows nothing and is never echoed.

The page is not linked from any page yet (#1404 adds "Start deciding", #1406 the nav).
"""

from __future__ import annotations

import logging
import sqlite3
from typing import Any

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import HTMLResponse

from findajob import actions, config_loader
from findajob.config_loader import ConfigError, load_reject_reasons
from findajob.web import decide, job_actions, job_story, new_matches
from findajob.web.return_to import DECIDE, decide_url, parse_n, parse_skips
from findajob.web.routes.materials import _free_mode_notice, get_db
from findajob.web.title_drafting import draft_title_pattern

router = APIRouter()
logger = logging.getLogger(__name__)

# Where "See all as a list" and "← Done for now" go. Today's pages until #1403 (All jobs) and
# #1404 (Next steps) land; those PRs repoint these two constants.
ALL_JOBS_URL = "/board/dashboard"
HOME_URL = "/"

# The card's three choices, in order. Research it is the primary button on every card, a
# Check-this-one card included: the style comes from the route, never from the panel's kind.
_CHOICE_STYLE = {"research": "primary", "later": "", "pass": ""}

_COLUMNS = (
    "id, fingerprint, title, company, location, remote_status, raw_jd_text, relevance_score, "
    "strengths_alignment, ai_notes, comp_estimate, known_contacts, stage, created_at, synthetic, "
    "dupe_of, score_flag_reason"
)


def _notice(error: str, done: str) -> str:
    """The sentence for a fixed ``action_error`` or ``done`` code, or "" for anything else."""
    if error in decide.FREE_KINDS:
        # The live sentence, read now: it is "" once the refusal has lifted.
        return _free_mode_notice("free_mode_refused", decide.FREE_KINDS[error])
    return decide.error_notice(error) or decide.done_notice(done)


def _reasons() -> list[str]:
    try:
        return list(load_reject_reasons()[0])
    except ConfigError:
        # A broken reasons file must not take the page down; the log line names no file content.
        logger.warning("decide_reject_reasons_unreadable: using the built-in reasons")
        return list(config_loader.DEFAULT_REJECT_REASONS)


def _card(db: sqlite3.Connection, item: new_matches.QueueItem) -> dict[str, Any] | None:
    """Everything the card shows for one queue item, or ``None`` when the row has gone."""
    row = db.execute(f"SELECT {_COLUMNS} FROM jobs WHERE fingerprint = ?", (item.fingerprint,)).fetchone()
    if row is None:
        return None
    stage = row["stage"] or ""
    synthetic = bool(row["synthetic"])
    panel = job_actions.build_panel(
        stage=stage,
        synthetic=synthetic,
        dupe=bool(row["dupe_of"]),
        has_briefing=False,  # the queue holds no job with a kept briefing (D1)
        interrupted=job_actions.interrupted_prep(db, row["id"], stage, False),
        set_aside=False,
        prep_running=False,  # the queue holds no job with a running prep task (D1)
        reasons=_reasons(),
        short_posting=job_actions.is_short_posting(row["raw_jd_text"]),
        weak_match=actions.is_weak_match(row["relevance_score"]),
    )
    check = item.group == "check"
    title = job_story.display_title(row["title"], synthetic)
    return {
        "fp": item.fingerprint,
        "title": title,
        "company": row["company"] or "",
        "check": check,
        "score": row["relevance_score"],
        # A check card says why it needs a look; a match card says only that research stopped.
        "line": decide.check_reason(row["score_flag_reason"], row["raw_jd_text"], row["relevance_score"])
        if check
        else panel.line,
        "facts": decide.card_facts(db, row, today=job_story.today_local()),
        "buttons": [(b, _CHOICE_STYLE.get(b.route, "")) for b in decide.card_buttons(panel)],
        "pass_reasons": panel.pass_reasons,
        "hide_like_this": panel.hide_like_this,
        "hide_phrase": job_actions.hide_phrase(title),
        "hide_pattern": draft_title_pattern(title),
    }


@router.get("/decide/", response_class=HTMLResponse)
def decide_page(
    request: Request,
    n: str = Query(""),
    skip: list[str] = Query([]),  # noqa: B008
    db: sqlite3.Connection = Depends(get_db),  # noqa: B008
) -> HTMLResponse:
    passed = parse_n(n)
    skips = parse_skips(skip)
    skipped = set(skips)
    items = new_matches.load_queue(db)
    unskipped = [i for i in items if i.fingerprint not in skipped]

    card = _card(db, unskipped[0]) if unskipped else None
    following = unskipped[1] if len(unskipped) > 1 else None
    position, total = decide.progress(passed, len(unskipped))
    current_n = passed or 0
    query = request.query_params
    context: dict[str, Any] = {
        "labels": decide,
        "job_labels": job_actions,
        "home_url": HOME_URL,
        "all_jobs_url": ALL_JOBS_URL,
        "notice": _notice(query.get("action_error", ""), query.get("done", "")),
        "card": card,
        "progress": decide.progress_text(position, total) if card else "",
        "position": position,
        "total": total,
        # Every form on the card posts these back, so the route can return here with the same count.
        "return_fields": [("next", DECIDE), ("n", str(current_n)), *(("skip", s) for s in skips)],
        "skip_url": decide_url(n=current_n + 1, skip=[*skips, card["fp"]]) if card else "",
        "next_item": (
            (job_story.display_title(following.title, following.synthetic), following.company)
            if following and card
            else None
        ),
    }
    return request.app.state.templates.TemplateResponse(request=request, name="decide/decide.html", context=context)
