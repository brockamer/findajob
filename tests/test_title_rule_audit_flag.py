"""#1474: a title rule is flagged when it keeps hiding good matches. Computed on read, never stored."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from findajob import title_rule_audit as tra
from findajob.actions import DASHBOARD_SCORE_MIN
from tests.conftest import init_test_db
from tests.title_rule_seed import seed_check, seed_decision

NOW = datetime(2026, 3, 18, 12, 0, tzinfo=UTC)
A = ("operator_added", r"\bshift\s+supervisor\b")
B = ("spam", r"\bfront\s+desk\b")
JD = "A long enough job description. " * 10
_counter = {"n": 0}


@pytest.fixture
def conn(tmp_path: Path) -> Iterator[sqlite3.Connection]:
    path = tmp_path / "t.db"
    init_test_db(path)
    c = sqlite3.connect(str(path))
    c.row_factory = sqlite3.Row
    yield c
    c.close()


def seed_job(conn: sqlite3.Connection, job_id: str, title: str) -> str:
    conn.execute(
        "INSERT INTO jobs (id, fingerprint, url, title, company, location, source, raw_jd_text, "
        "relevance_score, stage, scored_by) VALUES (?, ?, ?, ?, 'Example Corp', 'Denver, CO', 'test', ?, 1, "
        "'scored', 'prefilter_stage1')",
        (job_id, f"fp-{job_id}", f"https://example.com/{job_id}", title, JD),
    )
    conn.commit()
    return job_id


def seed_good(
    conn: sqlite3.Connection, rule: tra.Rule, n: int, at: datetime, title: str = "Night Shift Supervisor"
) -> None:
    """N good checks (score at the floor) on N distinct new jobs."""
    for _ in range(n):
        _counter["n"] += 1
        job_id = seed_job(conn, f"g{_counter['n']}", title)
        seed_check(conn, job_id, rule, DASHBOARD_SCORE_MIN, at)


def seed_poor(
    conn: sqlite3.Connection, rule: tra.Rule, n: int, at: datetime, title: str = "Night Shift Supervisor"
) -> None:
    for _ in range(n):
        _counter["n"] += 1
        job_id = seed_job(conn, f"p{_counter['n']}", title)
        seed_check(conn, job_id, rule, DASHBOARD_SCORE_MIN - 1, at)


@pytest.mark.parametrize(
    "checks,good,flagged", [(6, 2, True), (7, 2, False), (1, 1, False), (3, 3, True), (2, 2, True), (9, 3, True)]
)
def test_both_thresholds(checks: int, good: int, flagged: bool) -> None:
    assert tra.is_flagged(tra.RuleCounts(checks, good)) is flagged


def test_a_rule_no_longer_in_the_file_is_not_flagged(conn: sqlite3.Connection) -> None:
    seed_good(conn, A, 2, NOW - timedelta(days=1))
    assert tra.flagged_rules(conn, [A], now=NOW)
    assert tra.flagged_rules(conn, [], now=NOW) == []


def test_a_kept_rule_is_flagged_again_only_by_new_good_matches(conn: sqlite3.Connection) -> None:
    seed_good(conn, A, 2, NOW - timedelta(days=3))
    seed_decision(conn, A, "kept", NOW - timedelta(days=2))
    assert tra.flagged_rules(conn, [A], now=NOW) == []
    seed_good(conn, A, 2, NOW - timedelta(days=1))
    [f] = tra.flagged_rules(conn, [A], now=NOW)
    assert (f.checks, f.good) == (2, 2)


def test_a_removed_rule_that_comes_back_starts_clean(conn: sqlite3.Connection) -> None:
    seed_good(conn, A, 3, NOW - timedelta(days=3))
    seed_decision(conn, A, "removed", NOW - timedelta(days=2))
    assert tra.flagged_rules(conn, [A], now=NOW) == []


def test_titles_are_the_good_matches_newest_first(conn: sqlite3.Connection) -> None:
    seed_good(conn, A, 1, NOW - timedelta(days=5), "Night Shift Supervisor")
    seed_good(conn, A, 1, NOW - timedelta(days=1), "Shift Supervisor, Community Programs")
    seed_poor(conn, A, 1, NOW - timedelta(days=2), "Shift Supervisor, Warehouse Floor")
    [f] = tra.flagged_rules(conn, [A], now=NOW)
    assert "Shift Supervisor, Warehouse Floor" not in f.titles
    assert f.titles == ("Shift Supervisor, Community Programs", "Night Shift Supervisor")
    assert (f.category, f.pattern, f.checks, f.good) == (A[0], A[1], 3, 2)


def test_titles_skip_checks_before_the_decision_and_outside_the_window(conn: sqlite3.Connection) -> None:
    seed_good(conn, A, 1, NOW - timedelta(days=100), "Old One")
    seed_good(conn, A, 1, NOW - timedelta(days=10), "Before Decision")
    seed_decision(conn, A, "kept", NOW - timedelta(days=9))
    seed_good(conn, A, 2, NOW - timedelta(days=1), "Night Shift Supervisor")
    [f] = tra.flagged_rules(conn, [A], now=NOW)
    assert f.titles == ("Night Shift Supervisor",)


def test_a_job_checked_twice_is_listed_once(conn: sqlite3.Connection) -> None:
    job = seed_job(conn, "twice", "Night Shift Supervisor")
    seed_check(conn, job, A, DASHBOARD_SCORE_MIN, NOW - timedelta(days=2))
    seed_check(conn, job, A, DASHBOARD_SCORE_MIN, NOW - timedelta(days=1))
    seed_good(conn, A, 1, NOW - timedelta(days=3), "Shift Supervisor, Community Programs")
    [f] = tra.flagged_rules(conn, [A], now=NOW)
    assert f.titles.count("Night Shift Supervisor") == 1
    assert len(f.titles) == 2


def test_order_is_good_descending_then_category_then_pattern(conn: sqlite3.Connection) -> None:
    seed_good(conn, A, 2, NOW - timedelta(days=1))
    seed_good(conn, B, 3, NOW - timedelta(days=1))
    assert [(f.category, f.good) for f in tra.flagged_rules(conn, [A, B], now=NOW)] == [
        ("spam", 3),
        ("operator_added", 2),
    ]


def test_the_query_count_does_not_grow_with_rules(conn: sqlite3.Connection) -> None:
    def count(rules: list[tra.Rule]) -> int:
        seen: list[str] = []
        conn.set_trace_callback(seen.append)
        tra.flagged_rules(conn, rules, now=NOW)
        conn.set_trace_callback(None)
        return len([s for s in seen if s.lstrip().upper().startswith(("SELECT", "WITH"))])

    few = [(f"cat{i}", f"pat{i}") for i in range(3)]
    many = [(f"cat{i}", f"pat{i}") for i in range(60)]
    for r in many:
        seed_good(conn, r, 2, NOW - timedelta(days=1))
    n_few, n_many = count(few), count(many)
    assert n_few == n_many
    assert n_many <= 2
