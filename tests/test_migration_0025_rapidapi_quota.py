"""#1094 migration 0025: the ``rapidapi_quota`` table for the RapidAPI request quota guard."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from findajob.db.migrate import apply_pending
from tests.conftest import init_test_db
from tests.fixtures._historical_schema_shapes import _apply_files_through

TABLE = "rapidapi_quota"


def _table_names(conn: sqlite3.Connection) -> set[str]:
    return {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}


def test_0024_database_lacks_the_table(tmp_path: Path) -> None:
    """Control: the table is absent before 0025, so the test below is not vacuous."""
    conn = sqlite3.connect(str(tmp_path / "pre0025.db"))
    try:
        _apply_files_through(conn, 24)
        assert TABLE not in _table_names(conn)
    finally:
        conn.close()


def test_0025_adds_the_table_with_its_key(tmp_path: Path) -> None:
    conn = sqlite3.connect(str(tmp_path / "pre0025.db"))
    try:
        _apply_files_through(conn, 24)
        apply_pending(conn)
        pk = [r[1] for r in sorted(conn.execute(f"PRAGMA table_info({TABLE})"), key=lambda r: r[5]) if r[5]]
        assert pk == ["host", "key_fp"]
        assert int(conn.execute("SELECT value FROM _meta WHERE key='schema_version'").fetchone()[0]) >= 25
    finally:
        conn.close()


def test_fresh_database_has_the_table(tmp_path: Path) -> None:
    path = tmp_path / "fresh.db"
    init_test_db(path)
    conn = sqlite3.connect(str(path))
    try:
        assert TABLE in _table_names(conn)
        conn.execute(f"INSERT INTO {TABLE} (host, key_fp) VALUES ('h.example', 'fp')")
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(f"INSERT INTO {TABLE} (host, key_fp) VALUES ('h.example', 'fp')")
    finally:
        conn.close()
