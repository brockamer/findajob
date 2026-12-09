"""#1473 migration 0027: the ``dead_boards`` table for dead company job board lines."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from findajob.db.migrate import apply_pending
from tests.conftest import init_test_db
from tests.fixtures._historical_schema_shapes import _apply_files_through

TABLE = "dead_boards"


def _table_names(conn: sqlite3.Connection) -> set[str]:
    return {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}


def test_0026_database_lacks_the_table(tmp_path: Path) -> None:
    """Control: the table is absent before 0027, so the test below is not vacuous."""
    conn = sqlite3.connect(str(tmp_path / "pre0027.db"))
    try:
        _apply_files_through(conn, 26)
        assert TABLE not in _table_names(conn)
    finally:
        conn.close()


def test_0027_adds_the_table_with_its_key(tmp_path: Path) -> None:
    conn = sqlite3.connect(str(tmp_path / "pre0027.db"))
    try:
        _apply_files_through(conn, 26)
        apply_pending(conn)
        pk = [r[1] for r in sorted(conn.execute(f"PRAGMA table_info({TABLE})"), key=lambda r: r[5]) if r[5]]
        assert pk == ["address"]
        cols = [r[1] for r in conn.execute(f"PRAGMA table_info({TABLE})")]
        assert cols == [
            "address",
            "kind",
            "company",
            "first_dead_at",
            "last_dead_at",
            "last_resolve_at",
            "resolve_outcome",
            "alerted_at",
            "repaired_to",
            "repaired_at",
        ]
        assert int(conn.execute("SELECT value FROM _meta WHERE key='schema_version'").fetchone()[0]) >= 27
    finally:
        conn.close()


def test_fresh_database_has_the_table(tmp_path: Path) -> None:
    path = tmp_path / "fresh.db"
    init_test_db(path)
    conn = sqlite3.connect(str(path))
    try:
        assert TABLE in _table_names(conn)
        insert = (
            f"INSERT INTO {TABLE} (address, kind, first_dead_at, last_dead_at) VALUES "
            "('https://jobs.lever.co/acme', 'lever', '2026-12-09 00:00:00', '2026-12-09 00:00:00')"
        )
        conn.execute(insert)
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(insert)
    finally:
        conn.close()
