"""#1523: the ``prep_queue`` module — SQL only."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from pathlib import Path

import pytest

from findajob import prep_queue
from findajob.background_tasks import PREP_TASK_KINDS, record_start
from tests.conftest import init_test_db


@pytest.fixture()
def db_path(tmp_path: Path) -> Path:
    path = tmp_path / "queue.db"
    init_test_db(path)
    return path


@pytest.fixture()
def db(db_path: Path) -> Iterator[sqlite3.Connection]:
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    yield conn
    conn.close()


def _job(db: sqlite3.Connection, job_id: str, *, stage: str = "scored") -> str:
    db.execute(
        "INSERT INTO jobs (id, fingerprint, url, title, company, source, stage) "
        "VALUES (?, ?, 'https://example.com/x', 'Coordinator', 'Acme', 'manual', ?)",
        (job_id, f"fp_{job_id}", stage),
    )
    db.commit()
    return job_id


def _add(db: sqlite3.Connection, job_id: str, action: str = "research") -> str:
    _job(db, job_id)
    assert prep_queue.add(db, job_id, action, "scored")
    return job_id


def _hold(db: sqlite3.Connection, job_id: str) -> None:
    db.execute("UPDATE prep_queue SET hold_reason = 'budget' WHERE job_id = ?", (job_id,))
    db.commit()


def _count(db_path: Path) -> int:
    """Read through a new connection, so only committed rows count."""
    conn = sqlite3.connect(str(db_path))
    try:
        return conn.execute("SELECT COUNT(*) FROM prep_queue").fetchone()[0]
    finally:
        conn.close()


@pytest.mark.parametrize("second", ["research", "write"])
def test_adding_twice_keeps_the_first_action_and_place(db: sqlite3.Connection, second: str) -> None:
    _add(db, "a")
    _add(db, "b")
    first = prep_queue.entry(db, "a")

    assert prep_queue.add(db, "a", second, "scored") is False

    assert prep_queue.entry(db, "a") == first
    assert [r.job_id for r in prep_queue.rows(db)] == ["a", "b"]


def test_add_raises_on_an_unknown_action(db: sqlite3.Connection) -> None:
    _job(db, "a")
    with pytest.raises(sqlite3.IntegrityError):
        prep_queue.add(db, "a", "no_such_action", "scored")
    db.rollback()


@pytest.mark.parametrize("agreed", ["research", "all"])
def test_a_redo_is_added_with_what_was_agreed(db: sqlite3.Connection, agreed: prep_queue.Agreed) -> None:
    _job(db, "a")
    assert prep_queue.add(db, "a", "redo", "scored", agreed)
    entry = prep_queue.entry(db, "a")
    assert entry is not None and entry.agreed == agreed


@pytest.mark.parametrize(("action", "agreed"), [("redo", None), ("research", "all"), ("write", "research")])
def test_a_redo_without_a_value_raises_and_so_does_a_value_elsewhere(
    db: sqlite3.Connection, action: str, agreed: prep_queue.Agreed | None
) -> None:
    _job(db, "a")
    with pytest.raises(ValueError, match="agreed"):
        prep_queue.add(db, "a", action, "scored", agreed)
    assert prep_queue.rows(db) == [] and not db.in_transaction


def test_add_commits(db: sqlite3.Connection, db_path: Path) -> None:
    _add(db, "a")
    assert _count(db_path) == 1
    entry = prep_queue.entry(db, "a")
    assert entry is not None
    assert (entry.action, entry.hold_reason) == ("research", None)
    assert entry.queued_at


def test_add_needs_the_stage_the_caller_read(db: sqlite3.Connection) -> None:
    _job(db, "a", stage="rejected")
    assert prep_queue.add(db, "a", "research", "scored") is False
    assert prep_queue.entry(db, "a") is None


def test_add_refuses_an_archived_job_and_an_unknown_job(db: sqlite3.Connection) -> None:
    _job(db, "a")
    db.execute("UPDATE jobs SET archived_at = datetime('now') WHERE id = 'a'")
    db.commit()
    assert prep_queue.add(db, "a", "research", "scored") is False
    assert prep_queue.add(db, "nope", "research", "scored") is False
    assert prep_queue.rows(db) == []


@pytest.mark.parametrize("kind", PREP_TASK_KINDS)
def test_add_refuses_a_job_with_a_running_prep(db: sqlite3.Connection, kind: str) -> None:
    _job(db, "a")
    record_start(db, job_id="a", kind=kind, pid=1)
    assert prep_queue.add(db, "a", "research", "scored") is False
    assert prep_queue.rows(db) == []


def test_remove(db: sqlite3.Connection, db_path: Path) -> None:
    _add(db, "a")
    assert prep_queue.remove(db, "a") is True
    assert _count(db_path) == 0
    assert prep_queue.remove(db, "a") is False


def test_remove_with_an_action_leaves_another_action(db: sqlite3.Connection) -> None:
    _add(db, "a", "write")
    assert prep_queue.remove(db, "a", action="redo") is False
    assert prep_queue.entry(db, "a") is not None
    assert prep_queue.remove(db, "a", action="write") is True
    assert prep_queue.entry(db, "a") is None


def test_clear_empties_held_rows_too_and_leaves_the_commit_to_the_caller(db: sqlite3.Connection, db_path: Path) -> None:
    _add(db, "a")
    _add(db, "b")
    _hold(db, "b")

    assert prep_queue.clear(db) == 2
    assert _count(db_path) == 2
    db.commit()
    assert _count(db_path) == 0


def test_places_count_only_rows_in_line_and_close_up(db: sqlite3.Connection) -> None:
    for job_id in ("a", "b", "c", "d"):
        _add(db, job_id)
    _hold(db, "b")
    assert prep_queue.places(db) == {"a": 0, "c": 1, "d": 2}

    prep_queue.remove(db, "a")

    assert prep_queue.places(db) == {"c": 0, "d": 1}


def test_anyone_in_line(db: sqlite3.Connection) -> None:
    assert prep_queue.anyone_in_line(db) is False
    _add(db, "a")
    assert prep_queue.anyone_in_line(db) is True
    assert prep_queue.anyone_in_line(db, but="a") is False
    _add(db, "b")
    assert prep_queue.anyone_in_line(db, but="a") is True
    _hold(db, "b")
    assert prep_queue.anyone_in_line(db, but="a") is False


def test_queued_sql_matches_any_row_and_in_line_sql_skips_held(db: sqlite3.Connection) -> None:
    _add(db, "a")
    _add(db, "b")
    _job(db, "c")
    _hold(db, "b")

    def matching(sql: str) -> list[str]:
        return [r[0] for r in db.execute(f"SELECT id FROM jobs WHERE {sql} ORDER BY id")]

    assert matching(prep_queue.queued_sql("jobs.id")) == ["a", "b"]
    assert matching(prep_queue.in_line_sql("jobs.id")) == ["a"]
    assert db.execute(f"SELECT {prep_queue.queued_sql('?')}", ("b",)).fetchone()[0] == 1
    assert db.execute(f"SELECT {prep_queue.in_line_sql('?')}", ("b",)).fetchone()[0] == 0
