"""#1485 migration 0029: the ``posting_checks`` table for what company boards still list."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from findajob.db.migrate import apply_pending
from tests.conftest import init_test_db
from tests.fixtures._historical_schema_shapes import _apply_files_through

TABLE = "posting_checks"


def _table_names(conn: sqlite3.Connection) -> set[str]:
    return {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}


def test_0028_database_lacks_the_table(tmp_path: Path) -> None:
    """Control: the table is absent before 0029, so the test below is not vacuous."""
    conn = sqlite3.connect(str(tmp_path / "pre0029.db"))
    try:
        _apply_files_through(conn, 28)
        assert TABLE not in _table_names(conn)
    finally:
        conn.close()


def test_0029_adds_the_table_with_its_columns(tmp_path: Path) -> None:
    conn = sqlite3.connect(str(tmp_path / "pre0029.db"))
    try:
        _apply_files_through(conn, 28)
        apply_pending(conn)
        pk = [r[1] for r in sorted(conn.execute(f"PRAGMA table_info({TABLE})"), key=lambda r: r[5]) if r[5]]
        assert pk == ["job_id"]
        cols = [r[1] for r in conn.execute(f"PRAGMA table_info({TABLE})")]
        assert cols[:6] == ["job_id", "board", "first_seen_at", "last_seen_at", "missed_at", "closed_at"]
        assert int(conn.execute("SELECT value FROM _meta WHERE key='schema_version'").fetchone()[0]) >= 29
    finally:
        conn.close()


def test_one_row_per_job(tmp_path: Path) -> None:
    path = tmp_path / "fresh.db"
    init_test_db(path)
    conn = sqlite3.connect(str(path))
    try:
        insert = (
            f"INSERT INTO {TABLE} (job_id, board, first_seen_at, last_seen_at)"
            " VALUES ('fp-1', 'lever_json/acme', '2026-12-09 00:00:00', ?)"
        )
        conn.execute(insert, ("2026-12-09 00:00:00",))
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(insert, ("2026-12-10 00:00:00",))
    finally:
        conn.close()


def test_closed_needs_a_first_miss(tmp_path: Path) -> None:
    path = tmp_path / "fresh.db"
    init_test_db(path)
    conn = sqlite3.connect(str(path))
    try:
        insert = (
            f"INSERT INTO {TABLE} (job_id, board, first_seen_at, last_seen_at, missed_at, closed_at)"
            " VALUES (?, ?, '2026-12-09 00:00:00', ?, ?, ?)"
        )
        seen, missed, closed = "2026-12-09 00:00:00", "2026-12-10 00:00:00", "2026-12-11 00:00:00"
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(insert, ("fp-1", "lever_json/acme", seen, None, closed))
        conn.execute(insert, ("fp-2", "lever_json/acme", seen, missed, closed))
    finally:
        conn.close()
