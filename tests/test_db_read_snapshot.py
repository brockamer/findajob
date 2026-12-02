"""``findajob.db.read_snapshot``: one read transaction around several SELECTs (#1404).

The web request connection autocommits, so every SELECT sees whatever was committed just before it.
``read_snapshot`` makes the SELECTs inside it agree with each other.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from findajob.db import connect, read_snapshot
from tests.conftest import init_test_db
from tests.job_page_seed import seed_job


def _wal_db(tmp_path: Path) -> Path:
    path = tmp_path / "pipeline.db"
    init_test_db(path)
    conn = connect(path)
    try:
        assert conn.execute("PRAGMA journal_mode=WAL").fetchone()[0] == "wal"
    finally:
        conn.close()
    return path


def test_the_snapshot_is_one_transaction_and_ends_with_the_block(tmp_path: Path) -> None:
    db = connect(_wal_db(tmp_path))
    try:
        assert not db.in_transaction
        with read_snapshot(db):
            assert db.in_transaction
        assert not db.in_transaction
    finally:
        db.close()


def test_the_snapshot_ends_when_the_block_raises_and_the_error_propagates(tmp_path: Path) -> None:
    db = connect(_wal_db(tmp_path))
    try:
        with pytest.raises(ZeroDivisionError):
            with read_snapshot(db):
                assert db.in_transaction
                raise ZeroDivisionError
        assert not db.in_transaction
    finally:
        db.close()


def test_inside_an_open_transaction_it_does_nothing_and_leaves_the_callers_work_uncommitted(tmp_path: Path) -> None:
    path = _wal_db(tmp_path)
    job_id = seed_job(tmp_path, fingerprint="a", stage="scored")
    db = connect(path)
    other = connect(path)
    stage = "SELECT stage FROM jobs WHERE id = ?"
    try:
        db.execute("BEGIN")
        db.execute("UPDATE jobs SET stage = 'rejected' WHERE id = ?", (job_id,))
        with read_snapshot(db):
            assert db.in_transaction
        assert db.in_transaction  # the caller's transaction is still the caller's
        assert other.execute(stage, (job_id,)).fetchone()[0] == "scored"  # not committed
        db.commit()
        assert other.execute(stage, (job_id,)).fetchone()[0] == "rejected"
    finally:
        other.close()
        db.close()


def test_the_selects_inside_see_one_state_while_a_second_connection_commits(tmp_path: Path) -> None:
    path = _wal_db(tmp_path)
    job_id = seed_job(tmp_path, fingerprint="a", stage="prep_in_progress")
    reader = connect(path)
    writer = connect(path)
    stage = "SELECT stage FROM jobs WHERE id = ?"
    try:
        with read_snapshot(reader):
            assert reader.execute(stage, (job_id,)).fetchone()[0] == "prep_in_progress"
            writer.execute("UPDATE jobs SET stage = 'briefing_ready' WHERE id = ?", (job_id,))
            writer.commit()  # a writer is not blocked by the open snapshot
            assert reader.execute(stage, (job_id,)).fetchone()[0] == "prep_in_progress"
            assert reader.execute("SELECT COUNT(*) FROM jobs WHERE stage = 'briefing_ready'").fetchone()[0] == 0
        assert reader.execute(stage, (job_id,)).fetchone()[0] == "briefing_ready"
    finally:
        writer.close()
        reader.close()


def test_a_snapshot_over_a_row_factory_connection_is_unchanged(tmp_path: Path) -> None:
    db = connect(_wal_db(tmp_path))
    db.row_factory = sqlite3.Row
    try:
        with read_snapshot(db):
            assert db.execute("SELECT 1 AS one").fetchone()["one"] == 1
        assert db.row_factory is sqlite3.Row
    finally:
        db.close()
