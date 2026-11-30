"""#554 — Schema-shape tests for ``background_tasks`` table.

Mirrors the pattern in ``test_init_db_schema.py`` and
``test_onboarding_sessions_schema.py``: run the migration runner against
an empty DB, then assert column presence + constraints. Catches schema
drift between ``migrations/0002_background_tasks.sql`` and any code that
reads/writes the table.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from findajob.db.migrate import apply_pending


@pytest.fixture
def db(tmp_path: Path) -> sqlite3.Connection:
    path = tmp_path / "schema.db"
    conn = sqlite3.connect(str(path))
    apply_pending(conn)
    return conn


def _columns(conn: sqlite3.Connection, table: str) -> dict[str, dict[str, object]]:
    return {
        row[1]: {"type": row[2], "notnull": row[3], "default": row[4], "pk": row[5]}
        for row in conn.execute(f"PRAGMA table_info({table})").fetchall()
    }


def _indexes(conn: sqlite3.Connection, table: str) -> set[str]:
    return {row[1] for row in conn.execute(f"PRAGMA index_list({table})").fetchall()}


def test_background_tasks_table_exists(db: sqlite3.Connection) -> None:
    cols = _columns(db, "background_tasks")
    assert cols, "background_tasks table not created"


def test_background_tasks_required_columns(db: sqlite3.Connection) -> None:
    cols = _columns(db, "background_tasks")
    expected = {
        "id",
        "job_id",
        "kind",
        "started_at",
        "finished_at",
        "status",
        "error_message",
        "pid",
    }
    assert expected <= set(cols.keys()), f"missing columns: {expected - set(cols.keys())}"


def test_background_tasks_id_is_primary_key(db: sqlite3.Connection) -> None:
    cols = _columns(db, "background_tasks")
    assert cols["id"]["pk"] == 1


def test_background_tasks_notnull_constraints(db: sqlite3.Connection) -> None:
    cols = _columns(db, "background_tasks")
    assert cols["job_id"]["notnull"] == 1
    assert cols["kind"]["notnull"] == 1
    assert cols["started_at"]["notnull"] == 1
    assert cols["status"]["notnull"] == 1
    # Optional columns
    assert cols["finished_at"]["notnull"] == 0
    assert cols["error_message"]["notnull"] == 0
    assert cols["pid"]["notnull"] == 0


def test_background_tasks_default_status_is_running(db: sqlite3.Connection) -> None:
    """An INSERT that omits status must land at 'running' — the launcher
    helper relies on this."""
    db.execute("INSERT INTO background_tasks (job_id, kind) VALUES ('j', 'prep')")
    row = db.execute("SELECT status FROM background_tasks WHERE job_id='j'").fetchone()
    assert row[0] == "running"


def test_background_tasks_default_started_at_is_now(db: sqlite3.Connection) -> None:
    """An INSERT that omits started_at must populate it — used by every
    launcher path."""
    db.execute("INSERT INTO background_tasks (job_id, kind) VALUES ('j2', 'prep')")
    row = db.execute("SELECT started_at FROM background_tasks WHERE job_id='j2'").fetchone()
    assert row[0] is not None
    assert len(row[0]) > 0


def test_background_tasks_indexes(db: sqlite3.Connection) -> None:
    indexes = _indexes(db, "background_tasks")
    assert "idx_background_tasks_job_id" in indexes
    assert "idx_background_tasks_status_kind" in indexes


def test_background_tasks_in_schema_version_2(db: sqlite3.Connection) -> None:
    """``background_tasks`` ships at version 2 — schema_version is at least 2 once
    the table exists. Later migrations advance the head; this test pins the floor."""
    row = db.execute("SELECT value FROM _meta WHERE key='schema_version'").fetchone()
    assert row is not None
    assert int(row[0]) >= 2


def test_background_tasks_accepts_paused_status(db: sqlite3.Connection) -> None:
    """#1355 migration 0019: work stopped by the free daily limit is recorded as 'paused'."""
    db.execute("INSERT INTO background_tasks (job_id, kind, status) VALUES ('jp', 'prep', 'paused')")
    row = db.execute("SELECT status FROM background_tasks WHERE job_id='jp'").fetchone()
    assert row[0] == "paused"


def test_background_tasks_still_rejects_unknown_status(db: sqlite3.Connection) -> None:
    with pytest.raises(sqlite3.IntegrityError):
        db.execute("INSERT INTO background_tasks (job_id, kind, status) VALUES ('jx', 'prep', 'bogus')")


def test_speculative_requests_accepts_paused_status(db: sqlite3.Connection) -> None:
    """#1355 migration 0019: a speculative request stopped by the free daily limit is 'paused'."""
    db.execute("INSERT INTO speculative_requests (company, status) VALUES ('Acme', 'paused')")
    row = db.execute("SELECT status FROM speculative_requests WHERE company='Acme'").fetchone()
    assert row[0] == "paused"


def test_speculative_requests_still_rejects_unknown_status(db: sqlite3.Connection) -> None:
    with pytest.raises(sqlite3.IntegrityError):
        db.execute("INSERT INTO speculative_requests (company, status) VALUES ('Acme', 'bogus')")


def test_speculative_requests_indexes(db: sqlite3.Connection) -> None:
    indexes = _indexes(db, "speculative_requests")
    assert {"idx_speculative_status", "idx_speculative_company_submitted"} <= indexes


def test_0019_keeps_rows_and_autoincrement_counter(tmp_path: Path) -> None:
    """Rows survive the 0019 rebuild, and ids deleted before it are not reused."""
    from tests.fixtures._historical_schema_shapes import _apply_files_through

    path = tmp_path / "pre0019.db"
    conn = sqlite3.connect(str(path))
    try:
        _apply_files_through(conn, 18)
        conn.execute("INSERT INTO background_tasks (job_id, kind) VALUES ('a', 'prep')")
        conn.execute("INSERT INTO background_tasks (job_id, kind) VALUES ('b', 'prep')")
        conn.execute("DELETE FROM background_tasks WHERE job_id='b'")
        conn.execute("INSERT INTO speculative_requests (company, hint) VALUES ('Acme', 'h')")
        conn.execute("INSERT INTO speculative_requests (company) VALUES ('Gone')")
        conn.execute("DELETE FROM speculative_requests WHERE company='Gone'")
        conn.commit()
        apply_pending(conn)
        assert conn.execute("SELECT job_id FROM background_tasks").fetchall() == [("a",)]
        assert conn.execute("SELECT company, hint FROM speculative_requests").fetchall() == [("Acme", "h")]
        conn.execute("INSERT INTO background_tasks (job_id, kind) VALUES ('c', 'prep')")
        conn.execute("INSERT INTO speculative_requests (company) VALUES ('New')")
        assert conn.execute("SELECT id FROM background_tasks WHERE job_id='c'").fetchone()[0] == 3
        assert conn.execute("SELECT id FROM speculative_requests WHERE company='New'").fetchone()[0] == 3
    finally:
        conn.close()
