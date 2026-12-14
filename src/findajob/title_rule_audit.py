"""Storage for the scorer's spot checks of title-rule rejects (#1474).

The only reader and writer of ``title_rule_checks`` and ``title_rule_decisions`` (migration 0028).
Nothing in scoring, the shadow loop or ``feedback_log`` reads them. The record helpers do not commit.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from fractions import Fraction
from typing import Final, Literal

from findajob.actions import DASHBOARD_SCORE_MIN
from findajob.llm.free_mode import next_utc_midnight

PAID_CHECKS_PER_RUN: Final = 5
FREE_CHECKS_PER_UTC_DAY: Final = 5
WINDOW_DAYS: Final = 90
FLAG_MIN_GOOD: Final = 2
FLAG_MIN_SHARE: Final = Fraction(1, 3)
REST_AFTER_CHECKS: Final = 6
OPERATION: Final = "title_rule_audit"
RESTORED_BY: Final = "title_rule_restore"

Rule = tuple[str, str]
Decision = Literal["kept", "removed"]


@dataclass(frozen=True)
class RuleCounts:
    checks: int
    good: int


def stamp(moment: datetime) -> str:
    """A naive or aware datetime as naive UTC ``YYYY-MM-DD HH:MM:SS`` (a naive one is taken as UTC)."""
    if moment.tzinfo is not None:
        moment = moment.astimezone(UTC)
    return moment.strftime("%Y-%m-%d %H:%M:%S")


def rule_key(category: str, pattern: str) -> Rule:
    return (category, pattern.strip())


def record_check(
    conn: sqlite3.Connection,
    *,
    job_id: str,
    rule: Rule,
    audit_score: int,
    model: str,
    audit_result: Mapping[str, object],
    now: datetime,
) -> None:
    conn.execute(
        "INSERT INTO title_rule_checks (job_id, category, pattern, audit_score, checked_at, model, audit_result) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        (job_id, rule[0], rule[1], audit_score, stamp(now), model, json.dumps(audit_result)),
    )


def record_decision(conn: sqlite3.Connection, rule: Rule, decision: Decision, *, now: datetime) -> None:
    conn.execute(
        "INSERT INTO title_rule_decisions (category, pattern, decision, decided_at) VALUES (?, ?, ?, ?)",
        (rule[0], rule[1], decision, stamp(now)),
    )


def rule_counts(conn: sqlite3.Connection, *, now: datetime) -> dict[Rule, RuleCounts]:
    """Checks per rule in the window that are newer than the rule's latest decision."""
    rows = conn.execute(
        "WITH last AS ("
        " SELECT category, pattern, MAX(decided_at) AS at FROM title_rule_decisions GROUP BY category, pattern) "
        "SELECT c.category, c.pattern, COUNT(*), SUM(c.audit_score >= ?) "
        "FROM title_rule_checks c "
        "LEFT JOIN last l ON l.category = c.category AND l.pattern = c.pattern "
        "WHERE c.checked_at >= ? AND (l.at IS NULL OR c.checked_at > l.at) "
        "GROUP BY c.category, c.pattern",
        (DASHBOARD_SCORE_MIN, stamp(now - timedelta(days=WINDOW_DAYS))),
    ).fetchall()
    return {(r[0], r[1]): RuleCounts(checks=int(r[2]), good=int(r[3])) for r in rows}


def free_calls_today(conn: sqlite3.Connection, *, now: datetime) -> int:
    """Free-model audit calls since 00:00 UTC. Every call counts, usable answer or not."""
    since = stamp(next_utc_midnight(now) - timedelta(days=1))
    row = conn.execute(
        "SELECT COUNT(*) FROM cost_log WHERE operation = ? AND model LIKE '%:free' AND logged_at >= ?",
        (OPERATION, since),
    ).fetchone()
    return int(row[0])
