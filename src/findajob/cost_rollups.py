"""SQL helpers for cost-visibility surfaces.

Pure functions over a sqlite3.Connection. No HTTP, no env reads, no
side effects beyond the SELECTs they execute. UI routes and notify.py
both consume this module so the cost math lives in one place.

Cost numbers come from ``cost_log.cost_usd``, written natively by
``findajob.llm.openrouter`` from ``response.usage.cost``. No calibration,
no multiplier — the OpenRouter API is the authoritative source.
"""

from __future__ import annotations

import sqlite3
import statistics
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Literal
from zoneinfo import ZoneInfo

if TYPE_CHECKING:
    from findajob.openrouter_models import ModelList


# The role that tidies a posting the first time it is opened (#1512). It is spend on a job, but not
# prep: a job it touched is not a prepped job.
POSTING_FORMATTER = "posting_formatter"
# The scorer's spot check of a title-rule reject (#1474): spend on a job, but not prep.
TITLE_RULE_AUDIT = "title_rule_audit"
# Operations that do not make a job look prepped: Spending's "Cost per job" and the typical job cost
# leave a job out when these are its only paid rows.
NON_PREP_OPERATIONS = ("score", "rescore", POSTING_FORMATTER, TITLE_RULE_AUDIT)
_NON_PREP_SQL = ", ".join(f"'{op}'" for op in NON_PREP_OPERATIONS)
# The weekly and monthly split puts the tidier and the rule check with scoring. ``rescore`` stays on the
# prep side there, as it always has.
_SCORING_SIDE_SQL = f"'score', '{POSTING_FORMATTER}', '{TITLE_RULE_AUDIT}'"


def _get(row: sqlite3.Row | tuple, idx: int, name: str):
    """Defensive accessor for both sqlite3.Row and plain tuple connections."""
    return row[name] if isinstance(row, sqlite3.Row) else row[idx]


@dataclass(frozen=True)
class OpRow:
    operation: str
    cost_usd: float
    n_calls: int


def per_job_breakdown(conn: sqlite3.Connection, job_id: str) -> list[OpRow]:
    """Per-operation cost breakdown for one job."""
    rows = conn.execute(
        """SELECT operation, SUM(cost_usd) AS total, COUNT(*) AS n
           FROM cost_log
           WHERE job_id = ? AND cost_usd IS NOT NULL
           GROUP BY operation
           ORDER BY total DESC""",
        (job_id,),
    ).fetchall()
    return [
        OpRow(
            operation=_get(r, 0, "operation"),
            cost_usd=float(_get(r, 1, "total")),
            n_calls=int(_get(r, 2, "n")),
        )
        for r in rows
    ]


@dataclass(frozen=True)
class WeekRow:
    week_start: str  # YYYY-MM-DD, local-tz Sunday-anchored
    prep_usd: float
    scoring_usd: float


def _week_anchors_utc(tz: str, weeks: int, now: datetime | None = None) -> list[tuple[str, str, str]]:
    """Return [(week_start_local_iso, start_utc, end_utc), ...] oldest-first.

    Boundaries are Sunday 00:00 in the given IANA tz, converted to UTC for
    filtering ``cost_log.logged_at`` (which is stored as UTC).
    ``astimezone(UTC)`` is DST-correct: each anchor's offset is resolved
    against the local datetime it represents, so a week straddling a DST
    transition gets the correct UTC bounds for that week's local
    interpretation.

    ``now`` is a test seam: a tz-aware datetime used in place of the clock
    (converted to ``tz``).
    """
    tz_info = ZoneInfo(tz)
    now_local = now.astimezone(tz_info) if now is not None else datetime.now(tz_info)
    # Python weekday(): Mon=0..Sun=6. We want Sunday-anchored weeks,
    # so days since the most recent Sunday = (weekday + 1) % 7.
    days_since_sunday = (now_local.weekday() + 1) % 7
    this_sunday_local = (now_local - timedelta(days=days_since_sunday)).replace(
        hour=0, minute=0, second=0, microsecond=0
    )
    anchors: list[tuple[str, str, str]] = []
    for i in range(weeks):
        offset_weeks_back = weeks - 1 - i  # oldest first
        start_local = this_sunday_local - timedelta(weeks=offset_weeks_back)
        end_local = start_local + timedelta(weeks=1)
        start_utc = start_local.astimezone(UTC).strftime("%Y-%m-%d %H:%M:%S")
        end_utc = end_local.astimezone(UTC).strftime("%Y-%m-%d %H:%M:%S")
        anchors.append((start_local.date().isoformat(), start_utc, end_utc))
    return anchors


def weekly_spend(
    conn: sqlite3.Connection,
    weeks: int = 4,
    tz: str = "UTC",
    *,
    now: datetime | None = None,
) -> list[WeekRow]:
    """Weekly spend per week (prep + scoring breakdown), oldest-first.

    Always returns exactly ``weeks`` rows, oldest first, with zero-filled
    entries for weeks that have no spend. Anchored at Sunday 00:00 in the
    given IANA timezone (default UTC; pass e.g. ``"America/Los_Angeles"``
    to match operator local time). The producer (``cost_tracking.log_call``
    writes ``datetime('now')``) stores UTC; boundary conversion happens in
    Python before the SQL filter, so DST transitions resolve correctly.

    Splits the per-week total into ``scoring_usd`` (operation ``score`` or
    ``posting_formatter``) and ``prep_usd`` (everything else) so the dashboard widget can
    surface both — a widget that only counts prep reads $0.00 during
    low-prep stretches even when scoring spent tens of dollars. Excludes
    NULL ``cost_usd`` rows.

    ``now`` is a test seam: a tz-aware datetime used in place of the clock.
    """
    if weeks < 1:
        raise ValueError("weeks must be >= 1")
    anchors = _week_anchors_utc(tz, weeks, now)
    placeholders = ", ".join(["(?, ?, ?, ?)"] * weeks)
    params: list[object] = []
    for idx, (week_start, start_utc, end_utc) in enumerate(anchors):
        params.extend([idx, week_start, start_utc, end_utc])
    rows = conn.execute(
        f"""WITH weeks(idx, week_start, start_utc, end_utc) AS (
               VALUES {placeholders}
           )
           SELECT w.week_start,
                  COALESCE(SUM(CASE WHEN c.operation NOT IN ({_SCORING_SIDE_SQL})
                                    THEN c.cost_usd END), 0.0) AS prep,
                  COALESCE(SUM(CASE WHEN c.operation IN ({_SCORING_SIDE_SQL})
                                    THEN c.cost_usd END), 0.0) AS scoring
           FROM weeks w
           LEFT JOIN cost_log c
             ON c.logged_at >= w.start_utc
            AND c.logged_at <  w.end_utc
            AND c.cost_usd IS NOT NULL
            AND c.logged_at IS NOT NULL
           GROUP BY w.idx, w.week_start
           ORDER BY w.idx ASC""",
        params,
    ).fetchall()
    return [
        WeekRow(
            week_start=_get(r, 0, "week_start"),
            prep_usd=float(_get(r, 1, "prep")),
            scoring_usd=float(_get(r, 2, "scoring")),
        )
        for r in rows
    ]


@dataclass(frozen=True)
class ProjectedMonthly:
    prep_usd: float | None
    scoring_usd: float | None


def projected_monthly(conn: sqlite3.Connection) -> ProjectedMonthly:
    """7-day spend extrapolated to 30 days, split prep vs scoring.

    Each field is ``None`` when no rows of that flavor exist in the last
    7 days, ``float`` otherwise. Split exists for the same reason as
    ``weekly_spend``: a prep-only projection reads $0.00 during low-prep
    stretches even when scoring is actively spending.
    """
    row = conn.execute(
        f"""SELECT
              SUM(CASE WHEN operation NOT IN ({_SCORING_SIDE_SQL}) THEN cost_usd END) AS prep,
              SUM(CASE WHEN operation IN ({_SCORING_SIDE_SQL}) THEN cost_usd END) AS scoring
           FROM cost_log
           WHERE cost_usd IS NOT NULL
             AND logged_at IS NOT NULL
             AND logged_at >= datetime('now', '-7 days')"""
    ).fetchone()
    prep = _get(row, 0, "prep")
    scoring = _get(row, 1, "scoring")
    return ProjectedMonthly(
        prep_usd=float(prep) * 30.0 / 7.0 if prep is not None else None,
        scoring_usd=float(scoring) * 30.0 / 7.0 if scoring is not None else None,
    )


def _month_anchors_utc(now_local: datetime) -> tuple[str, str]:
    """Return ``(this_month_start_utc, next_month_start_utc)`` as
    ``"%Y-%m-%d %H:%M:%S"`` strings matching ``cost_log.logged_at`` storage.

    Boundaries are local-month-start (taken from ``now_local.tzinfo``),
    converted to UTC via ``astimezone(UTC)`` — DST-correct since each anchor's
    offset is resolved against the local datetime it represents. Mirrors
    :func:`_week_anchors_utc`'s pattern for monthly cadence.

    ``now_local`` must be a tz-aware datetime. Production callers pass
    ``datetime.now(ZoneInfo(tz))``; tests pass frozen tz-aware datetimes.
    """
    if now_local.tzinfo is None:
        raise ValueError("now_local must be tz-aware")
    this_month_local = now_local.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    if this_month_local.month == 12:
        next_month_local = this_month_local.replace(year=this_month_local.year + 1, month=1)
    else:
        next_month_local = this_month_local.replace(month=this_month_local.month + 1)
    return (
        this_month_local.astimezone(UTC).strftime("%Y-%m-%d %H:%M:%S"),
        next_month_local.astimezone(UTC).strftime("%Y-%m-%d %H:%M:%S"),
    )


def spend_this_month(
    conn: sqlite3.Connection,
    tz: str = "UTC",
    *,
    now: datetime | None = None,
) -> float:
    """Current calendar-month spend in USD. Returns 0.0 if no rows.

    Used by the nav chip and the spend-ceiling gates. The month boundary is
    resolved in the given IANA timezone — operators in PT, JST, etc. see
    the counter reset at their local month boundary rather than UTC's
    (the difference can be up to 14h depending on offset). Default ``"UTC"``
    preserves pre-#823 behavior for callers that don't pass a tz.

    Callers pass the stack timezone via :func:`findajob.timeutil.local_tz`,
    matching :func:`weekly_spend`. This function stays pure (no env read);
    the ``tz`` arg is the single point where the local zone enters.

    Args:
        conn: SQLite connection.
        tz: IANA timezone name (default ``"UTC"``).
        now: Test seam — a tz-aware datetime used in place of
            ``datetime.now(ZoneInfo(tz))``. If passed, its tzinfo wins
            (tests should pass datetimes whose tz matches the ``tz`` arg).
    """
    now_local = now if now is not None else datetime.now(ZoneInfo(tz))
    start_utc, end_utc = _month_anchors_utc(now_local)
    row = conn.execute(
        """SELECT SUM(cost_usd) AS total
           FROM cost_log
           WHERE cost_usd IS NOT NULL
             AND logged_at IS NOT NULL
             AND logged_at >= ?
             AND logged_at <  ?""",
        (start_utc, end_utc),
    ).fetchone()
    total = _get(row, 0, "total")
    return float(total) if total is not None else 0.0


def _last_7_days_total(conn: sqlite3.Connection, now: datetime) -> float:
    """Spend over the 7 x 24 hours ending at ``now`` (tz-aware), in USD.

    The window is the half-open ``(now - 168 h, now]``. It is computed in UTC:
    subtracting days from a zoned datetime moves the wall clock, which makes the
    window 167 or 169 hours long across a daylight-saving change.
    """
    end = now.astimezone(UTC)
    start = end - timedelta(days=7)
    start_utc = start.strftime("%Y-%m-%d %H:%M:%S")
    end_utc = end.strftime("%Y-%m-%d %H:%M:%S")
    row = conn.execute(
        """SELECT SUM(cost_usd) AS total
           FROM cost_log
           WHERE cost_usd IS NOT NULL
             AND logged_at IS NOT NULL
             AND logged_at >  ?
             AND logged_at <= ?""",
        (start_utc, end_utc),
    ).fetchone()
    total = _get(row, 0, "total")
    return float(total) if total is not None else 0.0


def likely_this_month(
    conn: sqlite3.Connection,
    tz: str = "UTC",
    *,
    now: datetime | None = None,
    so_far: float | None = None,
) -> float:
    """What the current calendar month will probably cost, in USD.

    Month so far (:func:`spend_this_month`) plus the last 7 x 24 hours of spend
    divided by 7 (a daily rate), times the time left in the local month, counted
    in days and fractions of a day up to the next local month start. The month
    boundary follows ``tz`` exactly as :func:`spend_this_month` does, and the
    result is never below month so far. On an install with fewer than 7 days of
    history the rate reads low; that is the honest figure, not an extrapolation.

    ``now`` is a test seam: a tz-aware datetime used in place of
    ``datetime.now(ZoneInfo(tz))``. ``so_far`` is the caller's own
    :func:`spend_this_month` figure for the same ``tz`` and ``now``; passing it
    saves one query.
    """
    now_local = now if now is not None else datetime.now(ZoneInfo(tz))
    if so_far is None:
        so_far = spend_this_month(conn, tz, now=now_local)
    _, next_start_utc = _month_anchors_utc(now_local)
    next_start = datetime.strptime(next_start_utc, "%Y-%m-%d %H:%M:%S").replace(tzinfo=UTC)
    days_left = max((next_start - now_local.astimezone(UTC)).total_seconds() / 86400.0, 0.0)
    daily = _last_7_days_total(conn, now_local) / 7.0
    return max(so_far, so_far + daily * days_left)


@dataclass(frozen=True)
class JobCost:
    job_id: str
    total_usd: float
    last_at: str  # UTC "%Y-%m-%d %H:%M:%S" of the job's latest cost row


def recent_job_costs(conn: sqlite3.Connection, limit: int = 20) -> list[JobCost]:
    """Jobs with paid non-scoring spend, most recent prep first.

    A job qualifies when it has at least one row whose operation is not in
    :data:`NON_PREP_OPERATIONS` (``score``, ``rescore``, ``posting_formatter``, ``title_rule_audit``) and whose
    ``cost_usd`` is above zero; a run on a free model logs 0.0 and does not qualify a job. ``total_usd`` is the job's
    whole priced spend, scoring included. ``last_at`` is the latest non-scoring
    ``logged_at``, and the order is that time, newest first, ties by ``job_id``,
    so a later rescore does not move a job up the list. Rows with no job, no
    cost or no timestamp are ignored.
    """
    rows = conn.execute(
        f"""SELECT job_id,
                  SUM(cost_usd) AS total,
                  MAX(CASE WHEN operation NOT IN ({_NON_PREP_SQL})
                           THEN logged_at END) AS last_at
           FROM cost_log
           WHERE job_id IS NOT NULL
             AND cost_usd IS NOT NULL
             AND logged_at IS NOT NULL
           GROUP BY job_id
           HAVING SUM(CASE WHEN operation NOT IN ({_NON_PREP_SQL})
                                AND cost_usd > 0 THEN 1 ELSE 0 END) > 0
           ORDER BY last_at DESC, job_id ASC
           LIMIT ?""",
        (limit,),
    ).fetchall()
    return [
        JobCost(
            job_id=_get(r, 0, "job_id"),
            total_usd=float(_get(r, 1, "total")),
            last_at=_get(r, 2, "last_at"),
        )
        for r in rows
    ]


def job_breakdowns(conn: sqlite3.Connection, job_ids: Sequence[str]) -> dict[str, list[OpRow]]:
    """Per-operation cost for many jobs in one statement.

    Same rows as :func:`per_job_breakdown` for each id (largest first); an id
    with no priced rows is absent from the result. Empty ``job_ids`` runs no
    query.
    """
    if not job_ids:
        return {}
    rows = conn.execute(
        f"""SELECT job_id, operation, SUM(cost_usd) AS total, COUNT(*) AS n
            FROM cost_log
            WHERE job_id IN ({_placeholders(job_ids)}) AND cost_usd IS NOT NULL
            GROUP BY job_id, operation
            ORDER BY job_id ASC, total DESC, operation ASC""",
        tuple(job_ids),
    ).fetchall()
    out: dict[str, list[OpRow]] = {}
    for r in rows:
        out.setdefault(_get(r, 0, "job_id"), []).append(
            OpRow(
                operation=_get(r, 1, "operation"),
                cost_usd=float(_get(r, 2, "total")),
                n_calls=int(_get(r, 3, "n")),
            )
        )
    return out


def typical_job_cost(conn: sqlite3.Connection, *, since_utc: str) -> float | None:
    """Median whole-job spend over jobs with paid non-scoring spend at or after ``since_utc``.

    ``since_utc`` is a UTC ``"%Y-%m-%d %H:%M:%S"`` string. A job qualifies when
    it has a non-scoring row with ``cost_usd`` above zero logged at or after it
    (a scoring row in the window does not count, and neither does a free-model
    run at 0.0); its total is all of its priced spend, as in
    :func:`recent_job_costs`. ``None`` when no job qualifies.
    """
    rows = conn.execute(
        f"""SELECT SUM(cost_usd) AS total
           FROM cost_log
           WHERE job_id IS NOT NULL
             AND cost_usd IS NOT NULL
             AND logged_at IS NOT NULL
           GROUP BY job_id
           HAVING SUM(CASE WHEN operation NOT IN ({_NON_PREP_SQL})
                                AND cost_usd > 0
                                AND logged_at >= ? THEN 1 ELSE 0 END) > 0""",
        (since_utc,),
    ).fetchall()
    if not rows:
        return None
    return float(statistics.median(float(_get(r, 0, "total")) for r in rows))


@dataclass(frozen=True)
class UseEstimate:
    """What one call of a role costs on one model, and how that figure was reached.

    ``basis`` is ``history`` (the median ``cost_usd`` of that model's own recent
    calls), ``rates`` (typical token counts from the role's recent calls on any
    model, priced at the model's live per-million-token rates), or ``none``
    (no figure: ``usd`` is ``None``). ``n_samples`` is the number of
    ``cost_log`` rows the figure rests on (0 for ``none``).
    """

    usd: float | None
    basis: Literal["history", "rates", "none"]
    n_samples: int = 0


def _placeholders(operations: Sequence[str]) -> str:
    return ",".join("?" for _ in operations)


# A row for a use that made no call (a prefilter reject is logged as a zero "score" row)
# has zero input tokens; it says nothing about what a call costs. Rows with no token
# count at all (older rows) stay in the cost history. A call that failed but was billed
# carries tokens and stays too: that money was spent.
_MADE_A_CALL = "(input_tokens IS NULL OR input_tokens > 0)"


def role_use_estimate(
    conn: sqlite3.Connection,
    *,
    operations: Sequence[str],
    log_model: str,
    api_id: str,
    models: ModelList | None,
) -> UseEstimate:
    """Estimate the cost of one call of a role on ``log_model``, from the last 30 days.

    ``operations`` are the ``cost_log.operation`` values the role logs under
    (:attr:`findajob.llm.model_resolver.RoleInfo.cost_operations`); ``log_model``
    is the ``openrouter:<id>`` form ``cost_log.model`` holds, ``api_id`` the bare
    id the model list is keyed by.

    1. **history**: rows for these operations on exactly ``log_model`` with a
       non-null ``cost_usd`` give their median.
    2. **rates**: otherwise, when ``models`` lists ``api_id`` and rows for these
       operations on any model have both token counts, the figure is the median
       input tokens at the model's input price plus the median output tokens at
       its output price. This is what lets a model nobody has run yet show a
       price.
    3. **none**: otherwise.

    Rows for a use that made no call (zero input tokens, such as a prefilter
    reject) are left out of both medians.

    The unit is one CALL, the unit the prep projection sums. A role usually runs
    once per prep, so the figure is close to the cost per prep. Not included: the
    per-search charge of web-search models and any long-context surcharge, so a
    ``rates`` figure can read low for those, and a role that runs several times
    per use (a retry, a regenerate) is not multiplied.
    """
    if not operations:
        return UseEstimate(usd=None, basis="none")
    marks = _placeholders(operations)
    rows = conn.execute(
        f"""SELECT cost_usd
            FROM cost_log
            WHERE operation IN ({marks})
              AND model = ?
              AND cost_usd IS NOT NULL
              AND {_MADE_A_CALL}
              AND logged_at IS NOT NULL
              AND logged_at >= datetime('now', '-30 days')""",
        (*operations, log_model),
    ).fetchall()
    if rows:
        return UseEstimate(
            usd=float(statistics.median(float(r[0]) for r in rows)), basis="history", n_samples=len(rows)
        )

    info = models.get(api_id) if models is not None else None
    if info is None:
        return UseEstimate(usd=None, basis="none")
    rows = conn.execute(
        f"""SELECT input_tokens, output_tokens
            FROM cost_log
            WHERE operation IN ({marks})
              AND input_tokens IS NOT NULL
              AND output_tokens IS NOT NULL
              AND {_MADE_A_CALL}
              AND logged_at IS NOT NULL
              AND logged_at >= datetime('now', '-30 days')""",
        tuple(operations),
    ).fetchall()
    if not rows:
        return UseEstimate(usd=None, basis="none")
    tokens_in = statistics.median(float(r[0]) for r in rows)
    tokens_out = statistics.median(float(r[1]) for r in rows)
    usd = tokens_in * info.input_per_mtok / 1e6 + tokens_out * info.output_per_mtok / 1e6
    return UseEstimate(usd=usd, basis="rates", n_samples=len(rows))


def role_use_estimates(
    conn: sqlite3.Connection,
    *,
    operations: Sequence[str],
    models: ModelList,
) -> dict[str, UseEstimate]:
    """:func:`role_use_estimate` for every id in ``models`` in two queries.

    The Models page prices a role on every model OpenRouter lists, which with one
    call per model is hundreds of scans of ``cost_log``. This reads the role's
    last 30 days once and answers each model from memory; each value equals what
    :func:`role_use_estimate` returns for that model (a test pins the equality).
    """
    if not operations:
        return {mid: UseEstimate(usd=None, basis="none") for mid in models}
    marks = _placeholders(operations)
    costs: dict[str, list[float]] = {}
    for model, cost in conn.execute(
        f"""SELECT model, cost_usd
            FROM cost_log
            WHERE operation IN ({marks})
              AND cost_usd IS NOT NULL
              AND {_MADE_A_CALL}
              AND logged_at IS NOT NULL
              AND logged_at >= datetime('now', '-30 days')""",
        tuple(operations),
    ):
        costs.setdefault(model, []).append(float(cost))
    token_rows = conn.execute(
        f"""SELECT input_tokens, output_tokens
            FROM cost_log
            WHERE operation IN ({marks})
              AND input_tokens IS NOT NULL
              AND output_tokens IS NOT NULL
              AND {_MADE_A_CALL}
              AND logged_at IS NOT NULL
              AND logged_at >= datetime('now', '-30 days')""",
        tuple(operations),
    ).fetchall()
    tokens_in = statistics.median(float(r[0]) for r in token_rows) if token_rows else 0.0
    tokens_out = statistics.median(float(r[1]) for r in token_rows) if token_rows else 0.0

    out: dict[str, UseEstimate] = {}
    for mid, info in models.items():
        own = costs.get(f"openrouter:{mid}")
        if own:
            out[mid] = UseEstimate(usd=float(statistics.median(own)), basis="history", n_samples=len(own))
        elif token_rows:
            usd = tokens_in * info.input_per_mtok / 1e6 + tokens_out * info.output_per_mtok / 1e6
            out[mid] = UseEstimate(usd=usd, basis="rates", n_samples=len(token_rows))
        else:
            out[mid] = UseEstimate(usd=None, basis="none")
    return out
