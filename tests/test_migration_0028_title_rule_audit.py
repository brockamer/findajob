"""#1474 migration 0028: the ``title_rule_checks`` and ``title_rule_decisions`` tables."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from findajob.db.migrate import apply_pending
from tests.conftest import init_test_db
from tests.fixtures._historical_schema_shapes import _apply_files_through

TABLES = ("title_rule_checks", "title_rule_decisions")


def _table_names(conn: sqlite3.Connection) -> set[str]:
    return {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}


def _cols(conn: sqlite3.Connection, table: str) -> list[str]:
    return [r[1] for r in conn.execute(f"PRAGMA table_info({table})")]


def test_0027_database_lacks_the_tables(tmp_path: Path) -> None:
    conn = sqlite3.connect(str(tmp_path / "pre0028.db"))
    try:
        _apply_files_through(conn, 27)
        assert not set(TABLES) & _table_names(conn)
    finally:
        conn.close()


def test_0028_adds_both_tables(tmp_path: Path) -> None:
    conn = sqlite3.connect(str(tmp_path / "pre0028.db"))
    try:
        _apply_files_through(conn, 27)
        apply_pending(conn)
        assert _cols(conn, "title_rule_checks") == [
            "id",
            "job_id",
            "category",
            "pattern",
            "audit_score",
            "checked_at",
            "model",
            "audit_result",
        ]
        assert _cols(conn, "title_rule_decisions") == ["id", "category", "pattern", "decision", "decided_at"]
        assert int(conn.execute("SELECT value FROM _meta WHERE key='schema_version'").fetchone()[0]) >= 28
    finally:
        conn.close()


def test_audit_score_and_decision_are_checked(tmp_path: Path) -> None:
    path = tmp_path / "fresh.db"
    init_test_db(path)
    conn = sqlite3.connect(str(path))
    try:
        for bad in (0, 11):
            with pytest.raises(sqlite3.IntegrityError):
                conn.execute(
                    "INSERT INTO title_rule_checks (job_id, category, pattern, audit_score, checked_at, model, "
                    "audit_result) VALUES ('j', 'c', 'p', ?, '2026-03-18 12:00:00', 'm', '{}')",
                    (bad,),
                )
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO title_rule_decisions (category, pattern, decision, decided_at) "
                "VALUES ('c', 'p', 'maybe', '2026-03-18 12:00:00')"
            )
    finally:
        conn.close()


def test_fresh_database_has_the_tables(tmp_path: Path) -> None:
    path = tmp_path / "fresh.db"
    init_test_db(path)
    conn = sqlite3.connect(str(path))
    try:
        assert set(TABLES) <= _table_names(conn)
    finally:
        conn.close()
