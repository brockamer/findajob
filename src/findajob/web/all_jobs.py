"""The All jobs chips: one stored condition per chip, and the counts behind them (#1403, D1).

``VIEWS`` is an ordered tuple of :class:`View`. Each view has a stable ``id`` (the URL contract,
``/jobs/?view=<id>``; see :func:`view_url`), a ``label`` and a ``where(kept)`` that returns a SQL
condition on ``jobs`` and its bound params. ``kept`` is
``new_matches.kept_briefing_fingerprints(db)``: the scored jobs that keep a briefing.

The rules (D1):

- Every condition also carries the duplicate rule: a row with ``dupe_of`` set is in no chip and
  is not counted in ``all``.
- The status chips (every view but ``all``) are mutually exclusive by construction. A job is in
  at most one, so the first-match ``CASE`` used by :func:`counts` equals each chip's own WHERE.
- ``new`` and ``check`` are decide's two groups, built from the same ``new_matches`` pieces
  (``DASHBOARD_BASE_WHERE``, ``REVIEW_BASE_WHERE``, the kept briefings). ``new_matches`` is the
  shared rule: change membership there, not here.
- ``applied`` holds ``applied`` and ``response_received`` only. Interviewing and Offer are their
  own chips.
- A set-aside job (triage closed it itself), a job not yet judged (``discovered``, ``enriched``),
  and a 7+ match hidden by the sibling rule or by a running prep task are in no status chip.
  They appear in ``all`` only.

The view ids are frozen: renaming one breaks saved links and #1404.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from dataclasses import dataclass

from findajob.actions import DASHBOARD_SCORE_MIN
from findajob.background_tasks import running_prep_sql
from findajob.web.job_actions import SET_ASIDE_SQL
from findajob.web.new_matches import (
    DASHBOARD_BASE_WHERE,
    REVIEW_BASE_WHERE,
    kept_briefing_fingerprints,
)

Where = tuple[str, tuple[object, ...]]

_DUPE_SQL = "(jobs.dupe_of IS NULL OR jobs.dupe_of = '')"


@dataclass(frozen=True)
class View:
    """One chip: a stable id, its label and the condition behind it."""

    id: str
    label: str
    where: Callable[[frozenset[str]], Where]


def _in_kept(kept: frozenset[str], *, negate: bool) -> Where:
    """``fingerprint [NOT] IN (kept)``. An empty set renders as a constant, never ``IN ()``."""
    if not kept:
        return ("1" if negate else "0"), ()
    marks = ", ".join("?" for _ in kept)
    return f"jobs.fingerprint {'NOT ' if negate else ''}IN ({marks})", tuple(sorted(kept))


def _with_dupe_rule(sql: str, params: tuple[object, ...] = ()) -> Where:
    return f"({sql}) AND {_DUPE_SQL}", params


def _stage(*stages: str) -> Callable[[frozenset[str]], Where]:
    names = ", ".join(f"'{s}'" for s in stages)
    cond = f"jobs.stage IN ({names})" if len(stages) > 1 else f"jobs.stage = '{stages[0]}'"
    return lambda kept: _with_dupe_rule(cond)


def _all(kept: frozenset[str]) -> Where:
    return _DUPE_SQL, ()


def _new(kept: frozenset[str]) -> Where:
    not_kept, kept_params = _in_kept(kept, negate=True)
    sql = (
        f"jobs.stage = 'scored' AND jobs.relevance_score >= ? AND ({DASHBOARD_BASE_WHERE}) "
        f"AND NOT {running_prep_sql('jobs.id')} AND {not_kept}"
    )
    return _with_dupe_rule(sql, (DASHBOARD_SCORE_MIN, *kept_params))


def _ready(kept: frozenset[str]) -> Where:
    is_kept, kept_params = _in_kept(kept, negate=False)
    sql = f"jobs.stage IN ('briefing_ready','materials_drafted') OR (jobs.stage = 'scored' AND {is_kept})"
    return _with_dupe_rule(sql, kept_params)


def _check(kept: frozenset[str]) -> Where:
    return _with_dupe_rule(REVIEW_BASE_WHERE)


def _you_passed(kept: frozenset[str]) -> Where:
    return _with_dupe_rule(f"jobs.stage = 'rejected' AND NOT {SET_ASIDE_SQL}")


def _fair(kept: frozenset[str]) -> Where:
    not_kept, kept_params = _in_kept(kept, negate=True)
    sql = f"jobs.stage = 'scored' AND jobs.relevance_score BETWEEN 5 AND 6 AND {not_kept}"
    return _with_dupe_rule(sql, kept_params)


def _weak(kept: frozenset[str]) -> Where:
    not_kept, kept_params = _in_kept(kept, negate=True)
    sql = f"jobs.stage = 'scored' AND (jobs.relevance_score < 5 OR jobs.relevance_score IS NULL) AND {not_kept}"
    return _with_dupe_rule(sql, kept_params)


VIEWS: tuple[View, ...] = (
    View("all", "All", _all),
    View("new", "New", _new),
    View("ready", "Ready for you", _ready),
    View("researching", "Researching", _stage("prep_in_progress")),
    View("applied", "Applied", _stage("applied", "response_received")),
    View("interviewing", "Interviewing", _stage("interview")),
    View("offer", "Offer", _stage("offer")),
    View("later", "Later", _stage("waitlisted")),
    View("backup", "Backup", _stage("withdrawn_fallback")),
    View("check", "Check this one", _check),
    View("you-passed", "You passed", _you_passed),
    View("they-passed", "They passed", _stage("not_selected")),
    View("withdrew", "Withdrew", _stage("withdrawn")),
    View("fair", "Fair matches", _fair),
    View("weak", "Weak matches", _weak),
)

_IDS = frozenset(v.id for v in VIEWS)


def view_url(view_id: str) -> str:
    """The stable link to one chip. Raises ``KeyError`` on an unknown id."""
    if view_id not in _IDS:
        raise KeyError(view_id)
    return f"/jobs/?view={view_id}"


def counts(db: sqlite3.Connection) -> dict[str, int]:
    """How many jobs each chip holds, in one query. Every id is present, 0 when empty.

    One first-match ``CASE`` over the status chips (``VIEWS[1:]``). They are exclusive, so the
    first match is the only match. ``all`` is the sum of every group, including the rows that
    match no chip.
    """
    kept = kept_briefing_fingerprints(db)
    whens: list[str] = []
    params: list[object] = []
    for view in VIEWS[1:]:
        sql, view_params = view.where(kept)
        whens.append(f"WHEN {sql} THEN '{view.id}'")
        params.extend(view_params)
    query = f"SELECT CASE {' '.join(whens)} ELSE 'other' END AS v, COUNT(*) FROM jobs WHERE {_DUPE_SQL} GROUP BY v"
    result = {v.id: 0 for v in VIEWS}
    total = 0
    for group, n in db.execute(query, params).fetchall():
        total += n
        if group in result:
            result[group] = n
    result["all"] = total
    return result
