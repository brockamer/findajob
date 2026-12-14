"""#1474: the title-rule audit storage helpers."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from findajob import title_rule_audit as tra
from findajob.actions import DASHBOARD_SCORE_MIN
from tests.conftest import init_test_db
from tests.title_rule_seed import seed_check, seed_cost, seed_decision

NOW = datetime(2026, 3, 18, 12, 0, tzinfo=UTC)
A = ("operator_added", r"\bshift\s+supervisor\b")


@pytest.fixture
def conn(tmp_path: Path) -> Iterator[sqlite3.Connection]:
    path = tmp_path / "t.db"
    init_test_db(path)
    c = sqlite3.connect(str(path))
    c.row_factory = sqlite3.Row
    yield c
    c.close()


def test_stamp_is_naive_utc() -> None:
    assert tra.stamp(datetime(2026, 3, 18, 5, 0, tzinfo=ZoneInfo("America/Denver"))) == "2026-03-18 11:00:00"
    assert tra.stamp(datetime(2026, 3, 18, 11, 0)) == "2026-03-18 11:00:00"


def test_rule_key_strips() -> None:
    assert tra.rule_key("operator_added", "  x  ") == ("operator_added", "x")


def test_record_check_stores_the_whole_answer_as_json(conn: sqlite3.Connection) -> None:
    tra.record_check(
        conn,
        job_id="j1",
        rule=A,
        audit_score=8,
        model="openrouter:vendorx/paid-model",
        audit_result={"relevance_score": 8, "scored_by": "llm"},
        now=NOW,
    )
    row = conn.execute("SELECT * FROM title_rule_checks").fetchone()
    assert json.loads(row["audit_result"]) == {"relevance_score": 8, "scored_by": "llm"}
    assert row["checked_at"] == "2026-03-18 12:00:00" and row["pattern"] == A[1]


def test_record_decision(conn: sqlite3.Connection) -> None:
    tra.record_decision(conn, A, "kept", now=NOW)
    row = conn.execute("SELECT * FROM title_rule_decisions").fetchone()
    assert (row["category"], row["pattern"], row["decision"], row["decided_at"]) == (
        A[0],
        A[1],
        "kept",
        "2026-03-18 12:00:00",
    )


def test_rule_counts_window_floor_and_decision_reset(conn: sqlite3.Connection) -> None:
    seed_check(conn, "j1", A, 8, NOW - timedelta(days=90))
    seed_check(conn, "j2", A, 9, NOW - timedelta(days=90, seconds=1))
    seed_check(conn, "j3", A, DASHBOARD_SCORE_MIN - 1, NOW - timedelta(days=1))
    assert tra.rule_counts(conn, now=NOW)[A] == tra.RuleCounts(checks=2, good=1)
    seed_decision(conn, A, "kept", NOW - timedelta(days=1))
    assert A not in tra.rule_counts(conn, now=NOW)
    seed_check(conn, "j4", A, 8, NOW)
    assert tra.rule_counts(conn, now=NOW)[A] == tra.RuleCounts(checks=1, good=1)


def test_a_changed_pattern_is_a_new_rule(conn: sqlite3.Connection) -> None:
    other = ("operator_added", r"\bshift\s+supervisors?\b")
    seed_check(conn, "j1", other, 9, NOW)
    seed_check(conn, "j2", A, 3, NOW)
    counts = tra.rule_counts(conn, now=NOW)
    assert counts[A] == tra.RuleCounts(checks=1, good=0)
    assert counts[other] == tra.RuleCounts(checks=1, good=1)


def test_free_calls_today_counts_free_audit_calls_since_utc_midnight(conn: sqlite3.Connection) -> None:
    free = "openrouter:vendorx/model-a:free"
    seed_cost(conn, "title_rule_audit", free, datetime(2026, 3, 17, 23, 59, 59, tzinfo=UTC))
    seed_cost(conn, "title_rule_audit", free, datetime(2026, 3, 18, 0, 0, 0, tzinfo=UTC))
    seed_cost(conn, "title_rule_audit", "openrouter:vendorx/paid-model", datetime(2026, 3, 18, 1, 0, 0, tzinfo=UTC))
    seed_cost(conn, "score", free, datetime(2026, 3, 18, 1, 0, 0, tzinfo=UTC))
    assert tra.free_calls_today(conn, now=NOW) == 1
