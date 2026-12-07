"""#1461 migration 0023: an expression index on ``jobs`` for the sibling rule.

``DASHBOARD_BASE_WHERE`` compares ``LOWER(TRIM(company))`` and ``LOWER(TRIM(title))`` of a candidate
with its siblings. Without an index SQLite scans the stage list per candidate row (1 to 3.5 s on the
job lists at 4000 jobs). The index must use the query's own expressions, or the planner ignores it.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

from findajob.db.migrate import apply_pending
from findajob.web.new_matches import DASHBOARD_BASE_WHERE, MATCH_WHERE
from tests.fixtures._historical_schema_shapes import _apply_files_through

INDEX = "idx_jobs_company_title_norm"


def _plan(conn: sqlite3.Connection, sql: str, params: tuple = ()) -> list[str]:
    return [str(r[3]) for r in conn.execute(f"EXPLAIN QUERY PLAN {sql}", params)]


def _index_names(conn: sqlite3.Connection) -> set[str]:
    return {r[1] for r in conn.execute("PRAGMA index_list(jobs)")}


def test_0022_database_lacks_the_index(tmp_path: Path) -> None:
    """Control: the index is absent before 0023, so the tests below are not vacuous."""
    conn = sqlite3.connect(str(tmp_path / "pre0023.db"))
    try:
        _apply_files_through(conn, 22)
        assert INDEX not in _index_names(conn)
    finally:
        conn.close()


def test_0023_adds_the_index_and_keeps_every_row(tmp_path: Path) -> None:
    conn = sqlite3.connect(str(tmp_path / "pre0023.db"))
    try:
        _apply_files_through(conn, 22)
        conn.execute(
            "INSERT INTO jobs (id, fingerprint, url, title, company, source, stage, relevance_score) "
            "VALUES ('j1', 'fp-1', 'https://example.test/1', 'Title One', 'Co One', 'test', 'scored', 8)"
        )
        conn.commit()
        # Compare the columns that existed before: later migrations may add columns of their own.
        cols = ", ".join(r[1] for r in conn.execute("PRAGMA table_info(jobs)").fetchall())
        before = conn.execute(f"SELECT {cols} FROM jobs").fetchall()
        apply_pending(conn)
        assert INDEX in _index_names(conn)
        assert conn.execute(f"SELECT {cols} FROM jobs").fetchall() == before
        assert int(conn.execute("SELECT value FROM _meta WHERE key='schema_version'").fetchone()[0]) >= 23
    finally:
        conn.close()


def test_fresh_database_has_the_index(tmp_path: Path) -> None:
    conn = sqlite3.connect(str(tmp_path / "fresh.db"))
    try:
        apply_pending(conn)
        assert INDEX in _index_names(conn)
        (sql,) = conn.execute("SELECT sql FROM sqlite_master WHERE name = ?", (INDEX,)).fetchone()
        assert "LOWER(TRIM(company)), LOWER(TRIM(title))" in sql
    finally:
        conn.close()


def test_sibling_subquery_searches_the_index(tmp_path: Path) -> None:
    """The correlated subquery in ``DASHBOARD_BASE_WHERE`` looks siblings up by the index, not by stage."""
    conn = sqlite3.connect(str(tmp_path / "fresh.db"))
    try:
        apply_pending(conn)
        plan = _plan(conn, f"SELECT 1 FROM jobs WHERE {DASHBOARD_BASE_WHERE}")
        sib = [line for line in plan if line.startswith("SEARCH sib")]
        assert sib, plan
        assert all(INDEX in line for line in sib), plan
    finally:
        conn.close()


def test_new_chip_query_uses_the_index(tmp_path: Path) -> None:
    """``MATCH_WHERE`` (the New chip and the deck's match group) reaches the sibling rule through the index."""
    conn = sqlite3.connect(str(tmp_path / "fresh.db"))
    try:
        apply_pending(conn)
        plan = _plan(conn, f"SELECT 1 FROM jobs WHERE {MATCH_WHERE}", (7,))
        assert any(line.startswith("SEARCH sib") and INDEX in line for line in plan), plan
    finally:
        conn.close()


def test_the_rule_still_hides_a_sibling_of_an_applied_job(tmp_path: Path) -> None:
    """The index changes speed, not membership: same company and title (any case, any padding) still hides."""
    conn = sqlite3.connect(str(tmp_path / "fresh.db"))
    try:
        apply_pending(conn)
        conn.executemany(
            "INSERT INTO jobs (id, fingerprint, url, title, company, source, stage, relevance_score) "
            "VALUES (?, ?, ?, ?, ?, 'test', ?, 8)",
            [
                ("a", "fp-a", "https://e.test/a", "Role", "Acme", "applied"),
                ("b", "fp-b", "https://e.test/b", "  role ", "ACME ", "scored"),
                ("c", "fp-c", "https://e.test/c", "Other", "Acme", "scored"),
            ],
        )
        ids = [r[0] for r in conn.execute(f"SELECT id FROM jobs WHERE {DASHBOARD_BASE_WHERE} ORDER BY id")]
        assert ids == ["c"]
    finally:
        conn.close()
