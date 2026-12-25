"""The decide deck, ``GET /decide/`` (#1402): new matches one at a time.

The page shows the first job of the queue (``new_matches.load_queue``) the user has not
skipped, with its facts and three choices: Research it, Later and Pass (with the reason chips),
plus "Hide jobs like this…". Every choice is a plain form to the job page's own route
(``/jobs/{fp}/research``, ``/later``, ``/pass``, ``/hide-like-this``) with ``next=decide``, the
current ``n`` and every ``skip``; the route answers 303 back here (``return_to.decide_url``). This
module adds no unsafe route and writes nothing.

``n`` (how many cards the user has passed this session) and ``skip`` (the fingerprints skipped)
live in the query string only. Skip is a plain link to ``?n=<n+1>&skip=…&skip=<current>``.
Only the fixed codes in ``decide.NOTICE_CODES``, ``done=hidden`` and ``done=queued`` turn into a notice; any other
value shows nothing and is never echoed.

With no card left the page shows one of five ends (``_end``): the skipped end ("You skipped N
jobs." and "Go back to them"), the searching line while a search runs, the paused end (#1467, no
Search now), the first run (no job at all yet) and the plain end. The first run and the plain end
say when the next search runs and offer Search now, a plain form to ``/board/trigger-triage`` with ``next=decide``.

Next steps (``/next/``) links to the deck with "Start deciding", and the deck's "← Done for now" returns
there. Both pages stay out of the main nav until #1406.
"""

from __future__ import annotations

import logging
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import HTMLResponse

from findajob import actions, config_loader, search_pause
from findajob.config_loader import ConfigError, load_reject_reasons
from findajob.score_basis import is_lowered
from findajob.timeutil import local_zoneinfo
from findajob.web import decide, job_actions, job_story, new_matches, pause_words, posting_view
from findajob.web.cron_registry import CRON_TILES_BY_SLUG, is_currently_running
from findajob.web.return_to import DECIDE, DECIDE_PATH, Origin, decide_url, parse_n, parse_skips
from findajob.web.routes.materials import _free_mode_notice, get_db
from findajob.web.routes.settings_search_pause import skip_label
from findajob.web.title_drafting import draft_title_pattern

router = APIRouter()
logger = logging.getLogger(__name__)

# Where "See all as a list" and "← Done for now" go. "See all as a list" opens the All jobs list
# on its New chip, the same jobs the deck shows (#1403). "← Done for now" goes to the Next steps page, /next/ (#1404).
ALL_JOBS_URL = "/jobs/?view=new"
HOME_URL = "/next/"
# Search now posts here with ``next=decide``; the route answers 303 back to the deck.
SEARCH_NOW_URL = "/board/trigger-triage"

# The card's three choices, in order. Research it is the primary button on every card, a
# Check-this-one card included: the style comes from the route, never from the panel's kind.
_CHOICE_STYLE = {"research": "primary", "later": "", "pass": ""}

_COLUMNS = (
    "id, fingerprint, title, company, location, other_locations, remote_status, raw_jd_text, relevance_score, "
    "llm_relevance_score, scored_by, strengths_alignment, ai_notes, comp_estimate, known_contacts, stage, "
    "created_at, posted_at, synthetic, "
    "dupe_of, score_flag_reason, jd_clean_md, jd_clean_key"
)


def _now() -> datetime:
    """Naive local time in the stack's zone (the zone the scheduler runs in). Tests patch this."""
    return datetime.now(local_zoneinfo()).replace(tzinfo=None)


def _end(db: sqlite3.Connection, queued: int, base_root: Path) -> dict[str, Any]:
    """What the deck shows with no card left. ``queued`` is how many queue jobs the user skipped.

    The skipped end comes first, so "Go back to them" stays reachable while a search runs. Then the
    searching line, then the paused end (``paused``, no Search now, #1467), then the first run (no
    job at all yet), then the plain end. Search now shows on the last two only, and only while the
    search's tile is turned on (the check ``dispatch_cron`` makes first).
    """
    if queued:
        return {"kind": "skipped", "text": decide.skipped_text(queued), "search_now": False}
    if is_currently_running("triage", base_root):
        return {"kind": "searching", "text": decide.SEARCHING, "search_now": False}
    if search_pause.is_paused(base_root):
        first = db.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 0
        return {
            "kind": "paused",
            "text": pause_words.FIRST_RUN if first else pause_words.DECK_END,
            "search_now": False,
        }
    when = decide.next_search_words(_now())
    first_run = db.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 0
    tile = CRON_TILES_BY_SLUG.get("triage")
    return {
        "kind": "first_run" if first_run else "end",
        "text": decide.first_run_text(when) if first_run else decide.end_text(when),
        "search_now": tile is not None and tile.enabled,
    }


def _notice(error: str, done: str, base_root: Path) -> str:
    """The sentence for a fixed ``action_error`` or ``done`` code, or "" for anything else."""
    if error == decide.SEARCH_PAUSED_CODE:
        # A live sentence, like free mode's: "" once the search is running again.
        return pause_words.REFUSED_DECK if search_pause.is_paused(base_root) else ""
    if error in decide.FREE_KINDS:
        # The live sentence, read now: it is "" once the refusal has lifted.
        return _free_mode_notice("free_mode_refused", decide.FREE_KINDS[error])
    if error == "resume_failed":
        # Live like search_paused: "" once the search is running again.
        return decide.error_notice(error) if search_pause.is_paused(base_root) else ""
    if not error and done == "search_resumed":
        if search_pause.is_paused(base_root):
            return ""
        return pause_words.resumed_notice(decide.next_search_words(_now()))
    if not error and done == "alerts_not_skipped":
        return "" if search_pause.is_paused(base_root) else pause_words.ALERTS_NOT_SKIPPED
    return decide.error_notice(error) or decide.done_notice(done)


def reject_reasons() -> list[str]:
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
        reasons=reject_reasons(),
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
        "lowered": is_lowered(row["relevance_score"], row["llm_relevance_score"], row["scored_by"]),
        # A check card says why it needs a look; a match card says only that research stopped.
        "line": decide.check_reason(row["score_flag_reason"], row["raw_jd_text"], row["relevance_score"])
        if check
        else panel.line,
        "posting": posting_view.from_row(row),
        "facts": decide.card_facts(db, row, group=item.group, today=job_story.today_local()),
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
    notice = _notice(query.get("action_error", ""), query.get("done", ""), request.app.state.base_root)
    context: dict[str, Any] = {
        "labels": decide,
        "job_labels": job_actions,
        "home_url": HOME_URL,
        "all_jobs_url": ALL_JOBS_URL,
        "notice": notice,
        "skip_label": skip_label(request.app.state.base_root),
        # The refusal notice offers Resume, like the budget notice offers Spending (#1467).
        "notice_resume": bool(notice) and query.get("action_error", "") in (decide.SEARCH_PAUSED_CODE, "resume_failed"),
        "card": card,
        "progress": decide.progress_text(position, total) if card else "",
        "position": position,
        "total": total,
        # Every form on the card posts these back, so the route can return here with the same count.
        "return_fields": [("next", DECIDE), ("n", str(current_n)), *(("skip", s) for s in skips)],
        # "Open the job page" carries the deck's place, so Back, Pass and Later return here.
        "read_query": Origin(DECIDE, (("n", str(current_n)), *(("skip", s) for s in skips))).query(),
        "skip_url": decide_url(n=current_n + 1, skip=[*skips, card["fp"]]) if card else "",
        "next_item": (
            (job_story.display_title(following.title, following.synthetic), following.company)
            if following and card
            else None
        ),
        "end": None if card else _end(db, len(items) - len(unskipped), request.app.state.base_root),
        "search_url": SEARCH_NOW_URL,
        "decide_path": DECIDE_PATH,
    }
    return request.app.state.templates.TemplateResponse(request=request, name="decide/decide.html", context=context)
