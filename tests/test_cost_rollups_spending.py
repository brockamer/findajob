"""Tests for the spending helpers in findajob.cost_rollups (#1405)."""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from findajob.cost_rollups import (
    JobCost,
    OpRow,
    job_breakdowns,
    likely_this_month,
    recent_job_costs,
    spend_this_month,
    typical_job_cost,
    weekly_spend,
)

_FMT = "%Y-%m-%d %H:%M:%S"

# The cost_log DDL from migrations/0001_initial.sql.
_DDL = """
CREATE TABLE cost_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id TEXT,
    operation TEXT NOT NULL,
    model TEXT NOT NULL,
    latency_ms INTEGER,
    success INTEGER DEFAULT 1,
    error_message TEXT,
    input_tokens INTEGER,
    output_tokens INTEGER,
    cost_usd REAL,
    logged_at TEXT DEFAULT (datetime('now'))
);
"""


@pytest.fixture
def conn() -> sqlite3.Connection:
    c = sqlite3.connect(":memory:")
    c.executescript(_DDL)
    yield c
    c.close()


def _add(
    conn: sqlite3.Connection,
    when: datetime,
    cost: float | None,
    *,
    job_id: str | None = "job-1",
    operation: str = "briefing",
) -> None:
    conn.execute(
        "INSERT INTO cost_log (job_id, operation, model, cost_usd, logged_at) VALUES (?, ?, 'm', ?, ?)",
        (job_id, operation, cost, when.astimezone(UTC).strftime(_FMT)),
    )
    conn.commit()


UTC_NOW = datetime(2026, 12, 10, 12, 0, 0, tzinfo=UTC)  # 21.5 days to the next month start


def test_likely_with_spend_only_today(conn: sqlite3.Connection) -> None:
    _add(conn, UTC_NOW - timedelta(hours=1), 7.0)
    # Month so far 7.0; the last 7 days hold 7.0, so 1.0 a day; 21.5 days left.
    assert likely_this_month(conn, "UTC", now=UTC_NOW) == pytest.approx(7.0 + 1.0 * 21.5)


def test_likely_with_no_spend_in_last_7_days(conn: sqlite3.Connection) -> None:
    _add(conn, UTC_NOW - timedelta(days=8), 3.0)
    assert likely_this_month(conn, "UTC", now=UTC_NOW) == pytest.approx(3.0)
    assert spend_this_month(conn, "UTC", now=UTC_NOW) == pytest.approx(3.0)


def test_likely_with_so_far_gives_the_same_figure_with_one_statement_fewer(conn: sqlite3.Connection) -> None:
    _add(conn, UTC_NOW - timedelta(hours=1), 7.0)
    so_far = spend_this_month(conn, "UTC", now=UTC_NOW)
    plain: list[str] = []
    conn.set_trace_callback(plain.append)
    without = likely_this_month(conn, "UTC", now=UTC_NOW)
    conn.set_trace_callback(None)
    given: list[str] = []
    conn.set_trace_callback(given.append)
    with_so_far = likely_this_month(conn, "UTC", now=UTC_NOW, so_far=so_far)
    conn.set_trace_callback(None)
    assert with_so_far == pytest.approx(without)
    assert len(given) == len(plain) - 1


def test_likely_is_never_below_month_so_far(conn: sqlite3.Connection) -> None:
    # Spend in the last 7 days that began in the previous month: the rate counts it,
    # month so far does not. The figure still never reads below month so far.
    now = datetime(2026, 12, 31, 23, 0, 0, tzinfo=UTC)
    _add(conn, now - timedelta(minutes=30), 2.0)
    so_far = spend_this_month(conn, "UTC", now=now)
    assert likely_this_month(conn, "UTC", now=now) >= so_far
    assert likely_this_month(conn, "UTC", now=now) == pytest.approx(so_far + 2.0 / 7.0 * (1 / 24))


def test_likely_floor_takes_effect_when_the_week_is_a_net_refund(conn: sqlite3.Connection) -> None:
    # A refund makes the last 7 days net negative, so the extrapolation alone would
    # land below month so far. The floor holds the figure at month so far.
    now = datetime(2026, 12, 31, 23, 0, 0, tzinfo=UTC)
    _add(conn, now - timedelta(minutes=30), -2.0)
    so_far = spend_this_month(conn, "UTC", now=now)
    assert so_far == pytest.approx(-2.0)
    assert likely_this_month(conn, "UTC", now=now) == pytest.approx(so_far)


def test_likely_week_window_is_24_hour_days_across_a_dst_change(conn: sqlite3.Connection) -> None:
    tz = ZoneInfo("America/Los_Angeles")
    now = datetime(2026, 11, 5, 12, 0, 0, tzinfo=tz)  # US daylight time ended 2026-11-01
    end_utc = now.astimezone(UTC)
    # Both rows fall in October, so month so far is 0 and only the rate is tested.
    # 30 minutes outside 7 x 24 hours: wall-clock arithmetic would count it.
    _add(conn, end_utc - timedelta(days=7, minutes=30), 100.0)
    # 30 minutes inside 7 x 24 hours.
    _add(conn, end_utc - timedelta(days=7) + timedelta(minutes=30), 7.0)
    assert spend_this_month(conn, "America/Los_Angeles", now=now) == 0.0
    # Rate 1.0 a day; 25.5 days from 2026-11-05 12:00 PST to 2026-12-01 00:00 PST.
    assert likely_this_month(conn, "America/Los_Angeles", now=now) == pytest.approx(25.5)


def test_likely_week_window_edges(conn: sqlite3.Connection) -> None:
    # The window is (now - 7 days, now]: the start is excluded, a second later is in.
    _add(conn, UTC_NOW - timedelta(days=7), 100.0)  # excluded
    _add(conn, UTC_NOW - timedelta(days=7) + timedelta(seconds=1), 7.0)  # included
    _add(conn, UTC_NOW - timedelta(days=6, hours=23), 14.0)  # included
    so_far = 121.0
    assert spend_this_month(conn, "UTC", now=UTC_NOW) == pytest.approx(so_far)
    # Rate (7 + 14) / 7 = 3.0 a day over 21.5 days left.
    assert likely_this_month(conn, "UTC", now=UTC_NOW) == pytest.approx(so_far + 3.0 * 21.5)


def test_likely_month_boundaries_follow_local_zone(conn: sqlite3.Connection) -> None:
    tz = ZoneInfo("America/Los_Angeles")
    now = datetime(2026, 12, 10, 12, 0, 0, tzinfo=tz)
    # 2026-12-01 07:30 UTC is still 2026-11-30 in Los Angeles: November's money.
    _add(conn, datetime(2026, 12, 1, 7, 30, 0, tzinfo=UTC), 4.0)
    # 2026-12-01 08:30 UTC is 2026-12-01 00:30 in Los Angeles: December's money.
    _add(conn, datetime(2026, 12, 1, 8, 30, 0, tzinfo=UTC), 5.0)
    assert spend_this_month(conn, "America/Los_Angeles", now=now) == pytest.approx(5.0)
    # Neither row is in the last 7 days, so the rate adds nothing.
    assert likely_this_month(conn, "America/Los_Angeles", now=now) == pytest.approx(5.0)


def test_likely_days_left_use_the_local_month_end(conn: sqlite3.Connection) -> None:
    tz = ZoneInfo("America/Los_Angeles")
    now = datetime(2026, 12, 30, 12, 0, 0, tzinfo=tz)  # 1.5 days to local midnight on 2027-01-01
    _add(conn, now - timedelta(hours=2), 7.0)
    assert likely_this_month(conn, "America/Los_Angeles", now=now) == pytest.approx(7.0 + 1.0 * 1.5)


def test_likely_ignores_null_cost(conn: sqlite3.Connection) -> None:
    _add(conn, UTC_NOW - timedelta(hours=1), None)
    _add(conn, UTC_NOW - timedelta(hours=2), 7.0)
    assert likely_this_month(conn, "UTC", now=UTC_NOW) == pytest.approx(7.0 + 1.0 * 21.5)


def test_likely_with_empty_log_is_zero(conn: sqlite3.Connection) -> None:
    assert likely_this_month(conn, "UTC", now=UTC_NOW) == 0.0


def test_recent_job_costs_leaves_out_scoring_only_jobs(conn: sqlite3.Connection) -> None:
    _add(conn, UTC_NOW, 0.5, job_id="only-scored", operation="score")
    _add(conn, UTC_NOW, 0.5, job_id="only-rescored", operation="rescore")
    _add(conn, UTC_NOW - timedelta(hours=3), 0.1, job_id="prepped", operation="score")
    _add(conn, UTC_NOW - timedelta(hours=2), 0.4, job_id="prepped", operation="resume_tailor")
    rows = recent_job_costs(conn, limit=20)
    assert [r.job_id for r in rows] == ["prepped"]
    assert "only-scored" not in {r.job_id for r in rows}
    assert "only-rescored" not in {r.job_id for r in rows}
    # The total is the job's whole spend, scoring included.
    assert rows[0].total_usd == pytest.approx(0.5)
    assert rows[0].last_at == (UTC_NOW - timedelta(hours=2)).strftime(_FMT)
    assert isinstance(rows[0], JobCost)


def test_recent_job_costs_order_limit_and_null_job(conn: sqlite3.Connection) -> None:
    _add(conn, UTC_NOW - timedelta(days=3), 0.1, job_id="old")
    _add(conn, UTC_NOW - timedelta(days=1), 0.1, job_id="b-tie")
    _add(conn, UTC_NOW - timedelta(days=1), 0.1, job_id="a-tie")
    _add(conn, UTC_NOW, 9.0, job_id=None)
    _add(conn, UTC_NOW - timedelta(days=2), 0.1, job_id="mid")
    rows = recent_job_costs(conn, limit=20)
    assert [r.job_id for r in rows] == ["a-tie", "b-tie", "mid", "old"]
    assert [r.job_id for r in recent_job_costs(conn, limit=2)] == ["a-tie", "b-tie"]


def test_recent_job_costs_orders_by_the_latest_non_scoring_row(conn: sqlite3.Connection) -> None:
    _add(conn, UTC_NOW - timedelta(hours=5), 0.3, job_id="a", operation="briefing")
    _add(conn, UTC_NOW - timedelta(hours=2), 0.3, job_id="b", operation="briefing")
    # A rescore of job a after job b's prep must not move a to the front.
    _add(conn, UTC_NOW - timedelta(hours=1), 0.1, job_id="a", operation="rescore")
    rows = recent_job_costs(conn)
    assert [r.job_id for r in rows] == ["b", "a"]
    by_id = {r.job_id: r for r in rows}
    assert by_id["a"].last_at == (UTC_NOW - timedelta(hours=5)).strftime(_FMT)
    # The total is still the job's whole priced spend.
    assert by_id["a"].total_usd == pytest.approx(0.4)


def test_recent_job_costs_leaves_out_jobs_with_only_zero_dollar_runs(conn: sqlite3.Connection) -> None:
    # A free-model prep logs 0.0; a priced score beside it does not make the job qualify.
    _add(conn, UTC_NOW, 0.0, job_id="free", operation="briefing")
    _add(conn, UTC_NOW, 0.2, job_id="free", operation="score")
    _add(conn, UTC_NOW, 0.0, job_id="free-only", operation="resume_tailor")
    _add(conn, UTC_NOW, 0.0, job_id="mixed", operation="briefing")
    _add(conn, UTC_NOW - timedelta(hours=1), 0.5, job_id="mixed", operation="resume_tailor")
    rows = recent_job_costs(conn)
    assert [r.job_id for r in rows] == ["mixed"]
    assert rows[0].total_usd == pytest.approx(0.5)
    assert rows[0].last_at == UTC_NOW.strftime(_FMT)


def test_recent_job_costs_ignores_null_cost(conn: sqlite3.Connection) -> None:
    _add(conn, UTC_NOW, None, job_id="free")
    _add(conn, UTC_NOW, 0.2, job_id="paid")
    assert [r.job_id for r in recent_job_costs(conn)] == ["paid"]


def test_job_breakdowns_groups_by_job_and_operation(conn: sqlite3.Connection) -> None:
    _add(conn, UTC_NOW, 0.2, job_id="j1", operation="briefing")
    _add(conn, UTC_NOW, 0.05, job_id="j1", operation="briefing")
    _add(conn, UTC_NOW, 0.3, job_id="j1", operation="resume_tailor")
    _add(conn, UTC_NOW, None, job_id="j1", operation="cover_letter")
    _add(conn, UTC_NOW, 0.7, job_id="j2", operation="briefing")
    out = job_breakdowns(conn, ["j1", "j2", "missing"])
    assert set(out) == {"j1", "j2"}
    assert "missing" not in out
    assert [r.operation for r in out["j1"]] == ["resume_tailor", "briefing"]
    by_op = {r.operation: r for r in out["j1"]}
    assert by_op["briefing"] == OpRow("briefing", pytest.approx(0.25), 2)
    assert by_op["resume_tailor"].n_calls == 1
    assert "cover_letter" not in by_op
    assert [r.operation for r in out["j2"]] == ["briefing"]


def test_job_breakdowns_empty_ids(conn: sqlite3.Connection) -> None:
    statements: list[str] = []
    conn.set_trace_callback(statements.append)
    assert job_breakdowns(conn, []) == {}
    assert statements == []


def test_job_breakdowns_is_one_statement(conn: sqlite3.Connection) -> None:
    ids = [f"j{i}" for i in range(10)]
    for i in ids:
        _add(conn, UTC_NOW, 0.1, job_id=i)
    statements: list[str] = []
    conn.set_trace_callback(statements.append)
    out = job_breakdowns(conn, ids)
    assert len(out) == 10
    assert len(statements) == 1


def test_typical_job_cost_is_the_median_of_qualifying_totals(conn: sqlite3.Connection) -> None:
    since = (UTC_NOW - timedelta(days=90)).strftime(_FMT)
    # Totals 1.0, 3.0, 9.0 -> median 3.0.
    _add(conn, UTC_NOW, 0.4, job_id="a", operation="briefing")
    _add(conn, UTC_NOW, 0.6, job_id="a", operation="score")
    _add(conn, UTC_NOW, 3.0, job_id="b", operation="resume_tailor")
    _add(conn, UTC_NOW, 9.0, job_id="c", operation="briefing")
    # Scoring-only job, a NULL job and a job whose prep is before the window do not count.
    _add(conn, UTC_NOW, 50.0, job_id="d", operation="score")
    _add(conn, UTC_NOW, 50.0, job_id=None, operation="briefing")
    _add(conn, UTC_NOW - timedelta(days=200), 50.0, job_id="e", operation="briefing")
    assert typical_job_cost(conn, since_utc=since) == pytest.approx(3.0)


def test_typical_job_cost_none_without_qualifying_jobs(conn: sqlite3.Connection) -> None:
    since = (UTC_NOW - timedelta(days=90)).strftime(_FMT)
    assert typical_job_cost(conn, since_utc=since) is None
    _add(conn, UTC_NOW, 1.0, job_id="only-scored", operation="score")
    assert typical_job_cost(conn, since_utc=since) is None


def test_typical_job_cost_median_of_an_even_count_averages_the_middle_two(
    conn: sqlite3.Connection,
) -> None:
    since = (UTC_NOW - timedelta(days=90)).strftime(_FMT)
    for job_id, cost in (("a", 1.0), ("b", 2.0), ("c", 3.0), ("d", 10.0)):
        _add(conn, UTC_NOW, cost, job_id=job_id, operation="briefing")
    assert typical_job_cost(conn, since_utc=since) == pytest.approx(2.5)


def test_typical_job_cost_score_row_in_the_window_does_not_qualify_an_older_prep(
    conn: sqlite3.Connection,
) -> None:
    since = (UTC_NOW - timedelta(days=90)).strftime(_FMT)
    # Prep before the window, only a score inside it.
    _add(conn, UTC_NOW - timedelta(days=100), 5.0, job_id="old-prep", operation="briefing")
    _add(conn, UTC_NOW - timedelta(days=1), 1.0, job_id="old-prep", operation="score")
    assert typical_job_cost(conn, since_utc=since) is None
    # A job prepped inside the window does count, and the old one still does not.
    _add(conn, UTC_NOW - timedelta(days=1), 4.0, job_id="new-prep", operation="briefing")
    assert typical_job_cost(conn, since_utc=since) == pytest.approx(4.0)


def test_typical_job_cost_leaves_out_jobs_with_only_zero_dollar_runs(conn: sqlite3.Connection) -> None:
    since = (UTC_NOW - timedelta(days=90)).strftime(_FMT)
    _add(conn, UTC_NOW, 0.0, job_id="free", operation="briefing")
    _add(conn, UTC_NOW, 0.3, job_id="free", operation="score")
    assert typical_job_cost(conn, since_utc=since) is None
    _add(conn, UTC_NOW, 2.0, job_id="paid", operation="briefing")
    assert typical_job_cost(conn, since_utc=since) == pytest.approx(2.0)


def test_weekly_spend_now_anchors_the_week_in_the_local_zone(conn: sqlite3.Connection) -> None:
    tz = ZoneInfo("America/Los_Angeles")
    now = datetime(2026, 3, 15, 1, 0, tzinfo=tz)  # Sunday 01:00 PDT; DST began the Sunday before (2026-03-08)
    _add(conn, datetime(2026, 3, 15, 0, 30, tzinfo=tz), 2.0)  # Sunday 00:30: this week
    _add(conn, datetime(2026, 3, 14, 23, 30, tzinfo=tz), 5.0)  # Saturday 23:30: last week
    this_week = weekly_spend(conn, weeks=2, tz="America/Los_Angeles", now=now)
    assert [w.week_start for w in this_week] == ["2026-03-08", "2026-03-15"]
    assert this_week[-1].prep_usd == pytest.approx(2.0)
    assert this_week[0].prep_usd == pytest.approx(5.0)


# --- #1512: a tidied posting is not prep spend -----------------------------------------------------------------


def test_a_posting_formatter_row_does_not_make_a_job_look_prepped(conn: sqlite3.Connection) -> None:
    since = (UTC_NOW - timedelta(days=90)).strftime(_FMT)
    _add(conn, UTC_NOW, 0.5, job_id="scored-and-tidied", operation="score")
    _add(conn, UTC_NOW, 0.01, job_id="scored-and-tidied", operation="posting_formatter")
    _add(conn, UTC_NOW, 0.01, job_id="tidied-only", operation="posting_formatter")
    assert recent_job_costs(conn, limit=20) == []
    assert typical_job_cost(conn, since_utc=since) is None


def test_a_tidied_posting_adds_to_a_prepped_jobs_total_but_not_its_prep_time(conn: sqlite3.Connection) -> None:
    since = (UTC_NOW - timedelta(days=90)).strftime(_FMT)
    _add(conn, UTC_NOW - timedelta(hours=3), 0.4, job_id="prepped", operation="resume_tailor")
    _add(conn, UTC_NOW - timedelta(hours=1), 0.01, job_id="prepped", operation="posting_formatter")
    [row] = recent_job_costs(conn, limit=20)
    assert row.total_usd == pytest.approx(0.41)
    assert row.last_at == (UTC_NOW - timedelta(hours=3)).strftime(_FMT)
    assert typical_job_cost(conn, since_utc=since) == pytest.approx(0.41)


def test_the_non_prep_operations_are_score_rescore_the_tidier_and_the_rule_check() -> None:
    from findajob.cost_rollups import NON_PREP_OPERATIONS, POSTING_FORMATTER

    assert POSTING_FORMATTER == "posting_formatter"
    assert NON_PREP_OPERATIONS == ("score", "rescore", "posting_formatter", "title_rule_audit")


def test_rule_check_spend_sits_with_scoring_in_the_weekly_split(conn: sqlite3.Connection) -> None:
    _add(conn, UTC_NOW, 0.4, job_id="a", operation="score")
    _add(conn, UTC_NOW, 0.1, job_id="a", operation="title_rule_audit")
    _add(conn, UTC_NOW, 2.0, job_id="a", operation="briefing")
    [week] = weekly_spend(conn, weeks=1, tz="UTC", now=UTC_NOW)
    assert week.scoring_usd == pytest.approx(0.5)
    assert week.prep_usd == pytest.approx(2.0)
