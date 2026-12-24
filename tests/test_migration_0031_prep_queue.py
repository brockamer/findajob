"""#1523 migration 0031: the ``prep_queue`` table and its ``prep_queue_leave`` trigger."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from pathlib import Path

import pytest

from findajob.db.migrate import apply_pending
from tests.conftest import init_test_db
from tests.fixtures._historical_schema_shapes import _apply_files_through


@pytest.fixture()
def conn(tmp_path: Path) -> Iterator[sqlite3.Connection]:
    path = tmp_path / "head.db"
    init_test_db(path)
    c = sqlite3.connect(str(path))
    yield c
    c.close()


def _queued_job(conn: sqlite3.Connection, *, stage: str = "scored", job_id: str = "j1") -> str:
    conn.execute(
        "INSERT INTO jobs (id, fingerprint, url, title, company, source, stage) "
        "VALUES (?, ?, 'https://example.com/x', 'Coordinator', 'Acme', 'manual', ?)",
        (job_id, f"fp_{job_id}", stage),
    )
    conn.execute("INSERT INTO prep_queue (job_id, action) VALUES (?, 'research')", (job_id,))
    conn.commit()
    return job_id


def _queued(conn: sqlite3.Connection) -> list[str]:
    return [r[0] for r in conn.execute("SELECT job_id FROM prep_queue ORDER BY id")]


def _trigger_names(conn: sqlite3.Connection) -> set[str]:
    return {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'trigger'")}


def test_0028_database_gains_the_table_and_the_trigger(tmp_path: Path) -> None:
    conn = sqlite3.connect(str(tmp_path / "pre0031.db"))
    try:
        _apply_files_through(conn, 30)
        assert conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'prep_queue'").fetchone() is None
        apply_pending(conn)
        assert [r[1] for r in conn.execute("PRAGMA table_info(prep_queue)")] == [
            "id",
            "job_id",
            "action",
            "queued_at",
            "hold_reason",
            "agreed",  # 0034
        ]
        assert "prep_queue_leave" in _trigger_names(conn)
        assert int(conn.execute("SELECT value FROM _meta WHERE key='schema_version'").fetchone()[0]) >= 31
    finally:
        conn.close()


def test_the_trigger_exists_at_the_head_version(conn: sqlite3.Connection) -> None:
    assert "prep_queue_leave" in _trigger_names(conn)


def test_action_hold_reason_and_job_are_constrained(conn: sqlite3.Connection) -> None:
    conn.execute("INSERT INTO prep_queue (job_id, action, hold_reason) VALUES ('a', 'write', 'budget')")
    for sql in (
        "INSERT INTO prep_queue (job_id, action) VALUES ('b', 'other')",
        "INSERT INTO prep_queue (job_id, action, hold_reason) VALUES ('c', 'redo', 'other')",
        "INSERT INTO prep_queue (job_id, action) VALUES ('a', 'redo')",
    ):
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(sql)


def test_a_stage_change_removes_only_that_jobs_row_and_reports_one_row(conn: sqlite3.Connection) -> None:
    _queued_job(conn)
    _queued_job(conn, job_id="j2")
    cur = conn.execute("UPDATE jobs SET stage = 'rejected' WHERE id = 'j1'")
    assert cur.rowcount == 1
    assert _queued(conn) == ["j2"]


def test_an_archive_removes_the_row(conn: sqlite3.Connection) -> None:
    _queued_job(conn)
    cur = conn.execute("UPDATE jobs SET archived_at = datetime('now') WHERE id = 'j1'")
    assert cur.rowcount == 1
    assert _queued(conn) == []


def test_manual_review_to_scored_keeps_the_row(conn: sqlite3.Connection) -> None:
    _queued_job(conn, stage="manual_review")
    conn.execute("UPDATE jobs SET stage = 'scored' WHERE id = 'j1'")
    assert _queued(conn) == ["j1"]


def test_scored_to_manual_review_removes_the_row(conn: sqlite3.Connection) -> None:
    _queued_job(conn)
    conn.execute("UPDATE jobs SET stage = 'manual_review' WHERE id = 'j1'")
    assert _queued(conn) == []


@pytest.mark.parametrize(
    "assignment",
    ["title = 'Planner'", "stage = stage", "archived_at = NULL", "stage_updated = datetime('now')"],
)
def test_an_update_that_moves_nothing_keeps_the_row(conn: sqlite3.Connection, assignment: str) -> None:
    _queued_job(conn)
    conn.execute(f"UPDATE jobs SET {assignment} WHERE id = 'j1'")
    assert _queued(conn) == ["j1"]


def test_a_rolled_back_stage_change_keeps_the_row(conn: sqlite3.Connection) -> None:
    _queued_job(conn)
    conn.execute("UPDATE jobs SET stage = 'rejected' WHERE id = 'j1'")
    conn.rollback()
    assert _queued(conn) == ["j1"]
