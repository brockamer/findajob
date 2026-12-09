"""#1529 migration 0026: the ``linkedin_company_waits`` table for alert rows waiting on a company."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from findajob.db.migrate import apply_pending
from tests.conftest import init_test_db
from tests.fixtures._historical_schema_shapes import _apply_files_through

TABLE = "linkedin_company_waits"


def _table_names(conn: sqlite3.Connection) -> set[str]:
    return {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}


def test_0025_database_lacks_the_table(tmp_path: Path) -> None:
    """Control: the table is absent before 0026, so the test below is not vacuous."""
    conn = sqlite3.connect(str(tmp_path / "pre0026.db"))
    try:
        _apply_files_through(conn, 25)
        assert TABLE not in _table_names(conn)
    finally:
        conn.close()


def test_0026_adds_the_table_with_its_key(tmp_path: Path) -> None:
    conn = sqlite3.connect(str(tmp_path / "pre0026.db"))
    try:
        _apply_files_through(conn, 25)
        apply_pending(conn)
        pk = [r[1] for r in sorted(conn.execute(f"PRAGMA table_info({TABLE})"), key=lambda r: r[5]) if r[5]]
        assert pk == ["url"]
        cols = [r[1] for r in conn.execute(f"PRAGMA table_info({TABLE})")]
        assert cols == ["url", "title", "location", "api_id", "first_seen_at", "tries", "last_try_at", "last_outcome"]
        assert int(conn.execute("SELECT value FROM _meta WHERE key='schema_version'").fetchone()[0]) >= 26
    finally:
        conn.close()


def test_fresh_database_has_the_table(tmp_path: Path) -> None:
    path = tmp_path / "fresh.db"
    init_test_db(path)
    conn = sqlite3.connect(str(path))
    try:
        assert TABLE in _table_names(conn)
        insert = (
            f"INSERT INTO {TABLE} (url, title, api_id, first_seen_at) VALUES "
            "('https://www.linkedin.com/jobs/view/4000000001/', 'Senior Widget Engineer', "
            "'4000000001', '2026-12-09 00:00:00')"
        )
        conn.execute(insert)
        row = conn.execute(f"SELECT tries, location FROM {TABLE}").fetchone()
        assert row == (0, "")
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(insert)
    finally:
        conn.close()
