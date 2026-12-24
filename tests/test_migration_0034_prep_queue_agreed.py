"""#1584 migration 0034: ``prep_queue.agreed``, what the user was told a queued Redo does."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from pathlib import Path

import pytest

from findajob.db.migrate import apply_pending
from tests.fixtures._historical_schema_shapes import _apply_files_through


@pytest.fixture()
def conn(tmp_path: Path) -> Iterator[sqlite3.Connection]:
    """A database from before 0034 with two waiting jobs, migrated."""
    c = sqlite3.connect(str(tmp_path / "pre0034.db"))
    _apply_files_through(c, 33)
    for job_id, action, hold in (("a", "redo", None), ("b", "write", "budget")):
        c.execute(
            "INSERT INTO jobs (id, fingerprint, url, title, company, source, stage) "
            "VALUES (?, ?, 'https://example.com/x', 'Coordinator', 'Acme', 'manual', 'materials_drafted')",
            (job_id, f"fp_{job_id}"),
        )
        c.execute("INSERT INTO prep_queue (job_id, action, hold_reason) VALUES (?, ?, ?)", (job_id, action, hold))
    c.commit()
    apply_pending(c)
    yield c
    c.close()


def test_0034_keeps_the_rows_and_gives_them_no_value(conn: sqlite3.Connection) -> None:
    rows = conn.execute("SELECT id, job_id, action, hold_reason, agreed FROM prep_queue ORDER BY id").fetchall()
    assert rows == [(1, "a", "redo", None, None), (2, "b", "write", "budget", None)]


def test_only_the_two_values_are_allowed(conn: sqlite3.Connection) -> None:
    for value in ("research", "all", None):
        conn.execute("UPDATE prep_queue SET agreed=? WHERE job_id='a'", (value,))
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("UPDATE prep_queue SET agreed='other' WHERE job_id='a'")


def test_a_stage_change_still_removes_the_row(conn: sqlite3.Connection) -> None:
    conn.execute("UPDATE prep_queue SET agreed='research' WHERE job_id='a'")
    conn.execute("UPDATE jobs SET stage='prep_in_progress' WHERE id='a'")
    assert conn.execute("SELECT job_id FROM prep_queue").fetchall() == [("b",)]


def test_a_version_without_the_column_can_still_add_and_read_a_row(conn: sqlite3.Connection) -> None:
    """After a downgrade the older queue code names its columns, so the extra one is not in its way."""
    conn.execute("DELETE FROM prep_queue")
    conn.execute("INSERT INTO prep_queue (job_id, action) SELECT id, 'redo' FROM jobs WHERE id = 'a'")
    row = conn.execute("SELECT job_id, action, hold_reason, agreed FROM prep_queue").fetchone()
    assert row == ("a", "redo", None, None)
