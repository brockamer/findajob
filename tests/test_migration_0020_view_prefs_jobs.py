"""#1403 migration 0020: ``view_prefs`` accepts the ``jobs`` key.

The All jobs list keeps its row choices in one ``view_prefs`` row keyed
``jobs``. The CHECK list gains that key through a table rebuild, and every
existing row must survive it unchanged.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from findajob.db.migrate import apply_pending
from tests.fixtures._historical_schema_shapes import _apply_files_through

_COLS = "tab, query_string, updated_at, cols_ordered"
_EIGHT_TABS = ("dashboard", "applied", "review", "waitlist", "fallback", "rejected", "not_selected", "archive")


def _at_0019(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(path))
    _apply_files_through(conn, 19)
    return conn


def _sql(conn: sqlite3.Connection) -> str:
    return conn.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='view_prefs'").fetchone()[0]


def test_0019_database_does_not_take_jobs_yet(tmp_path: Path) -> None:
    """Control: the table 0020 replaces really lacks the key, so the tests below are not vacuous."""
    conn = _at_0019(tmp_path / "pre0020.db")
    try:
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("INSERT INTO view_prefs (tab, query_string) VALUES ('jobs', 'x')")
    finally:
        conn.close()


def test_fresh_database_takes_jobs_and_refuses_bogus(tmp_path: Path) -> None:
    conn = sqlite3.connect(str(tmp_path / "fresh.db"))
    try:
        apply_pending(conn)
        conn.execute("INSERT INTO view_prefs (tab, query_string) VALUES ('jobs', 'new.show=pay')")
        assert conn.execute("SELECT query_string, cols_ordered FROM view_prefs WHERE tab='jobs'").fetchone() == (
            "new.show=pay",
            0,
        )
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("INSERT INTO view_prefs (tab, query_string) VALUES ('bogus', 'x')")
    finally:
        conn.close()


def test_0019_database_with_a_dashboard_row_upgrades(tmp_path: Path) -> None:
    conn = _at_0019(tmp_path / "pre0020.db")
    try:
        conn.execute(
            "INSERT INTO view_prefs (tab, query_string, updated_at, cols_ordered) "
            "VALUES ('dashboard', 'sort=title', '2026-01-02 03:04:05', 1)"
        )
        conn.commit()
        apply_pending(conn)
        assert conn.execute(f"SELECT {_COLS} FROM view_prefs").fetchall() == [
            ("dashboard", "sort=title", "2026-01-02 03:04:05", 1)
        ]
        conn.execute("INSERT INTO view_prefs (tab, query_string) VALUES ('jobs', 'applied.rows=compact')")
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("INSERT INTO view_prefs (tab, query_string) VALUES ('bogus', 'x')")
    finally:
        conn.close()


def test_every_existing_tab_row_survives_the_rebuild_unchanged(tmp_path: Path) -> None:
    """One row per existing tab, each column distinct and non-default, mixing both ``cols_ordered`` values."""
    conn = _at_0019(tmp_path / "pre0020.db")
    try:
        seeded = [
            (tab, f"sort=col{i}&company=Co{i}", f"2026-02-{i + 1:02d} 0{i}:1{i}:2{i}", i % 2)
            for i, tab in enumerate(_EIGHT_TABS)
        ]
        assert {r[3] for r in seeded} == {0, 1}
        conn.executemany(f"INSERT INTO view_prefs ({_COLS}) VALUES (?, ?, ?, ?)", seeded)
        conn.commit()
        before = conn.execute(f"SELECT {_COLS} FROM view_prefs ORDER BY tab").fetchall()
        assert len(before) == 8
        apply_pending(conn)
        after = conn.execute(f"SELECT {_COLS} FROM view_prefs ORDER BY tab").fetchall()
        assert len(after) == 8
        assert after == before
        assert after == sorted(seeded)
    finally:
        conn.close()


def test_rebuilt_table_keeps_its_shape(tmp_path: Path) -> None:
    """Primary key on ``tab``, the same four columns, both defaults, and no stray ``_new`` table."""
    conn = sqlite3.connect(str(tmp_path / "fresh.db"))
    try:
        apply_pending(conn)
        info = {r[1]: r for r in conn.execute("PRAGMA table_info(view_prefs)")}
        assert list(info) == ["tab", "query_string", "updated_at", "cols_ordered"]
        assert info["tab"][5] == 1  # primary key
        assert info["query_string"][3] == 1 and info["updated_at"][3] == 1 and info["cols_ordered"][3] == 1  # NOT NULL
        assert info["updated_at"][4] == "datetime('now')"
        assert info["cols_ordered"][4] == "0"
        assert "'jobs'" in _sql(conn)
        names = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE tbl_name LIKE 'view_prefs%'")}
        assert not any(n.endswith("_new") for n in names)
        # Defaults still apply to an insert that names only the required columns.
        conn.execute("INSERT INTO view_prefs (tab, query_string) VALUES ('archive', 'x')")
        row = conn.execute("SELECT updated_at, cols_ordered FROM view_prefs WHERE tab='archive'").fetchone()
        assert row[0] and row[1] == 0
    finally:
        conn.close()
