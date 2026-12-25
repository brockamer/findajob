"""#1485 migration 0032: the reads behind "Archive them" use an index and not the ``jobs`` table.

A ``jobs`` row holds the long posting text, so reading the rows made Next steps slow with a large
database (#1593). The tests run the app's own functions, so a read that starts to need another
``jobs`` column fails here.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from pathlib import Path

import pytest

from findajob import actions
from findajob.db.migrate import apply_pending
from findajob.web import all_jobs
from tests.fixtures._historical_schema_shapes import _apply_files_through

BATCH = "closed-" + "a" * 32


@pytest.fixture
def conn(tmp_path: Path):
    connection = sqlite3.connect(str(tmp_path / "pipeline.db"))
    yield connection
    connection.close()


def _seed(conn: sqlite3.Connection) -> None:
    conn.executemany(
        "INSERT INTO jobs (id, fingerprint, url, title, company, source, stage, archived_at, archive_batch, "
        "raw_jd_text) VALUES (?, ?, ?, 'Title', 'Company', 'test', 'scored', ?, ?, ?)",
        [
            (
                f"j{i:02}",
                f"fp-{i}",
                f"https://example.test/{i}",
                "2026-01-02T00:00:00+00:00" if i < 5 else None,
                BATCH if i < 5 else None,
                "posting text " * 50,
            )
            for i in range(40)
        ],
    )
    conn.executemany(
        "INSERT INTO posting_checks (job_id, board, first_seen_at, last_seen_at, missed_at, closed_at) "
        "VALUES (?, 'b', '2026-01-01 00:00:00', '2026-01-01 00:00:00', '2026-01-02 00:00:00', '2026-01-03 00:00:00')",
        [(f"j{i:02}",) for i in range(10)],
    )
    conn.commit()


def _jobs_plan(conn: sqlite3.Connection, read: Callable[[], object]) -> list[str]:
    seen: list[str] = []
    conn.set_trace_callback(lambda sql: seen.append(sql) if sql.lstrip().upper().startswith("SELECT") else None)
    try:
        read()
    finally:
        conn.set_trace_callback(None)
    lines = [str(r[3]) for sql in seen for r in conn.execute(f"EXPLAIN QUERY PLAN {sql}")]
    return [line for line in lines if line.startswith(("SCAN jobs", "SEARCH jobs"))]


def test_0032_runs_on_a_database_with_jobs_and_changes_no_row(conn: sqlite3.Connection) -> None:
    _apply_files_through(conn, 31)
    _seed(conn)
    # By name: apply_pending also runs later migrations, and one may add a column (0035, #1637).
    columns = ", ".join(row[1] for row in conn.execute("PRAGMA table_info(jobs)"))
    before = conn.execute(f"SELECT {columns} FROM jobs ORDER BY id").fetchall()
    assert conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'idx_jobs_closed'").fetchone() is None

    apply_pending(conn)

    assert conn.execute(f"SELECT {columns} FROM jobs ORDER BY id").fetchall() == before
    assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"


def test_the_closed_jobs_read_uses_only_the_index(conn: sqlite3.Connection) -> None:
    apply_pending(conn)
    _seed(conn)
    assert actions.closed_job_ids(conn) == [f"j{i:02}" for i in range(5, 10)]
    plan = _jobs_plan(conn, lambda: actions.closed_job_ids(conn))
    assert plan == ["SEARCH jobs USING COVERING INDEX idx_jobs_closed (id=?)"]


@pytest.mark.parametrize("read", [actions.closed_archives, actions.archive_sweeps])
def test_the_archive_lists_read_only_the_archived_batches(
    conn: sqlite3.Connection, read: Callable[[sqlite3.Connection], object]
) -> None:
    apply_pending(conn)
    _seed(conn)
    assert actions.closed_archives(conn) == [(BATCH, 5, "2026-01-02T00:00:00+00:00")]
    plan = _jobs_plan(conn, lambda: read(conn))
    assert plan and all("COVERING INDEX idx_jobs_archive_batch" in line for line in plan), plan


@pytest.mark.parametrize("view", [v.id for v in all_jobs.VIEWS])
def test_the_all_jobs_lists_do_not_walk_the_table_through_the_new_index(conn: sqlite3.Connection, view: str) -> None:
    """A partial ``idx_jobs_closed`` made SQLite fetch every row through it, one by one in id order."""
    apply_pending(conn)
    _seed(conn)
    where, params = all_jobs.view_where(view, frozenset())
    sql = f"SELECT jobs.title, jobs.raw_jd_text FROM jobs WHERE {where} ORDER BY jobs.created_at DESC, jobs.id DESC"
    plan = [str(r[3]) for r in conn.execute(f"EXPLAIN QUERY PLAN {sql}", params)]
    assert any("jobs" in line for line in plan), plan
    assert not any("idx_jobs_closed" in line for line in plan), plan
