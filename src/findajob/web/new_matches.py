"""The new-match queue: which jobs ``/decide/`` shows, and in what order (#1402, D1).

The queue has two groups, matches first.

**Matches.** Every row that passes all of these:

- the Dashboard's base membership, ``DASHBOARD_BASE_WHERE`` below. It leaves out archived
  jobs (``NOT_ARCHIVED_SQL``, #1465) and includes the sibling exclusion (no same-company,
  same-title job already applied to, in interview, offered or turned down by the company);
- ``stage = 'scored'``;
- ``relevance_score >= actions.DASHBOARD_SCORE_MIN``, the Dashboard's default
  floor. The match mark reads 7 as "Good match" and 8 to 10 as "Strong match", so
  the group is exactly Strong plus Good;
- no running prep task;
- not a duplicate (``dupe_of`` empty);
- not waiting in the prep queue (#1523);
- no kept briefing. This is the predicate ``actions.resurface_briefing`` uses:
  ``prep_folder_path`` is set and ``prep.briefing.find_briefing`` finds a file in
  it. A job with a kept briefing is not a new match, because "Research it" would
  not write one.

Order: ``relevance_score DESC`` (the Dashboard's default sort), then
``created_at DESC``, then ``id DESC``. The last two keys make the order total, so a
skip is stable. They reorder nothing the Dashboard orders.

**Check this one.** Every unarchived ``stage = 'manual_review'`` row, which is the Review tab's
``REVIEW_BASE_WHERE``: no score floor and no sibling exclusion, as on that tab, but a job waiting in the
prep queue is left out (#1523). A duplicate in this
group still gets a card (``tests/test_web_decide.py``); the All jobs "Check this one" chip leaves it out.
Order: ``created_at DESC`` (the Review tab's default sort), then ``id DESC``.

The Dashboard (``routes/board.py``) and the Review tab use the same two base WHERE
clauses, imported from here, and the All jobs chips use ``MATCH_WHERE``.
There is one copy of each, so the surfaces cannot disagree about membership; ``tests/test_new_matches.py`` pins that.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from typing import Literal

from findajob.actions import DASHBOARD_SCORE_MIN
from findajob.background_tasks import running_prep_sql
from findajob.prep.briefing import has_kept_briefing
from findajob.prep_queue import queued_sql

# An archived job (#1465) keeps its stage but leaves every list that waits on the user. This is the one
# shared rule: both base clauses below carry it, so decide, the Dashboard, the Review tab and the All
# jobs chips drop archived jobs together. The sibling rule inside ``DASHBOARD_BASE_WHERE`` is the
# exception: an archived application still means you applied, so it keeps counting.
NOT_ARCHIVED_SQL = "jobs.archived_at IS NULL"

# Stage gate + archived rule + dedup-sibling exclusion. The score floor is not baked in: the
# Dashboard applies it as a ROUTE-LEVEL DEFAULT (see routes/board.py
# ``_dashboard_query``) so that ?relevance_score_min=5 actually surfaces score-5/6
# buried gems instead of being clobbered by the base WHERE. The default keeps
# cold-load behavior unchanged at score >= 7.
DASHBOARD_BASE_WHERE = (
    "stage IN ('scored','manual_review','prep_in_progress','briefing_ready','materials_drafted')"
    f" AND {NOT_ARCHIVED_SQL}"
    " AND NOT EXISTS ("
    "  SELECT 1 FROM jobs sib"
    "  WHERE sib.id != jobs.id"
    "    AND LOWER(TRIM(sib.company)) = LOWER(TRIM(jobs.company))"
    "    AND LOWER(TRIM(sib.title)) = LOWER(TRIM(jobs.title))"
    "    AND sib.stage IN ('applied','interview','offer','not_selected')"
    " )"
)

REVIEW_BASE_WHERE = f"stage = 'manual_review' AND {NOT_ARCHIVED_SQL}"

# A duplicate (``dupe_of`` set) is the same posting found twice. It is not in the match group, and
# it is in no All jobs chip. The check group still deals a duplicate card.
NOT_DUPLICATE_SQL = "(jobs.dupe_of IS NULL OR jobs.dupe_of = '')"

# The match group's membership, with one bound parameter: the score floor. ``load_queue`` and the
# All jobs "New" chip (``web/all_jobs.py``) both use it, so they cannot disagree. The kept-briefing
# exclusion is the one part applied outside SQL (``kept_briefing_fingerprints``).
# The cheap tests come first. The order matters in the All jobs chip counts, where this sits in a
# ``CASE WHEN`` that SQLite evaluates left to right: the sibling rule inside ``DASHBOARD_BASE_WHERE``
# scans the applied and turned-down jobs for every row it reaches, so it must come after the score.
MATCH_WHERE = (
    f"jobs.stage = 'scored' AND jobs.relevance_score >= ? AND {NOT_DUPLICATE_SQL} "
    f"AND ({DASHBOARD_BASE_WHERE}) AND NOT {running_prep_sql('jobs.id')} AND NOT {queued_sql('jobs.id')}"
)

# The stages the queue draws from: the match group is ``scored``, the check group is
# ``manual_review``. The decide card's buttons are tested against these.
QUEUE_STAGES = ("scored", "manual_review")

# A score at or above this reads as "Strong match"; DASHBOARD_SCORE_MIN up to it, "Good match".
# ``tests/test_new_matches.py`` pins it to the ``match_mark`` macro's own boundary.
STRONG_MIN = 8

_COLUMNS = "fingerprint, id, title, company, relevance_score, stage, synthetic"

_MATCH_SQL = f"SELECT {_COLUMNS} FROM jobs WHERE {MATCH_WHERE} ORDER BY relevance_score DESC, created_at DESC, id DESC"

_CHECK_SQL = (
    f"SELECT {_COLUMNS} FROM jobs WHERE ({REVIEW_BASE_WHERE}) AND NOT {queued_sql('jobs.id')} "
    "ORDER BY created_at DESC, id DESC"
)


@dataclass(frozen=True)
class QueueItem:
    """One job in the queue."""

    fingerprint: str
    id: str
    title: str
    company: str
    relevance_score: int | None
    stage: str
    group: Literal["match", "check"]
    synthetic: bool


def _item(row: tuple[object, ...], group: Literal["match", "check"]) -> QueueItem:
    score = row[4]
    return QueueItem(
        fingerprint=str(row[0]),
        id=str(row[1]),
        title=str(row[2] or ""),
        company=str(row[3] or ""),
        relevance_score=int(score) if isinstance(score, int | float) else None,
        stage=str(row[5]),
        group=group,
        synthetic=bool(row[6]),
    )


def kept_briefing_fingerprints(db: sqlite3.Connection) -> frozenset[str]:
    """The fingerprints of ``scored`` jobs that keep a briefing (#1403, D3).

    A job keeps one when ``prep.briefing.has_kept_briefing`` says so: the predicate
    ``actions.resurface_briefing`` uses. The set holds only scored rows that once
    had a prep folder, and costs one disk check per such row. The new-match queue and the All
    jobs chips (``web/all_jobs.py``) both read it, so they cannot disagree.
    """
    rows = db.execute(
        "SELECT fingerprint, prep_folder_path FROM jobs WHERE stage = 'scored' AND COALESCE(prep_folder_path, '') <> ''"
    ).fetchall()
    return frozenset(str(r[0]) for r in rows if has_kept_briefing(r[1]))


def load_queue(db: sqlite3.Connection, kept: frozenset[str] | None = None) -> list[QueueItem]:
    """The new matches, best first, then the jobs flagged for a check.

    A caller that already holds ``kept_briefing_fingerprints(db)`` passes it, so the disk check runs once.
    """
    if kept is None:
        kept = kept_briefing_fingerprints(db)
    items: list[QueueItem] = []
    for row in db.execute(_MATCH_SQL, (DASHBOARD_SCORE_MIN,)).fetchall():
        if row[0] in kept:
            continue  # a kept briefing: not a new match
        items.append(_item(tuple(row), "match"))
    items.extend(_item(tuple(row), "check") for row in db.execute(_CHECK_SQL).fetchall())
    return items


def counts(items: list[QueueItem]) -> tuple[int, int, int]:
    """``(strong, good, check)`` counts of the queue."""
    strong = sum(1 for i in items if i.group == "match" and (i.relevance_score or 0) >= STRONG_MIN)
    good = sum(1 for i in items if i.group == "match") - strong
    check = sum(1 for i in items if i.group == "check")
    return strong, good, check
