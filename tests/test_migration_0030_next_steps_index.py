"""#1593 migration 0030: one index that holds what the slow Next steps reads need from each job.

Without it, the chip counts and the kept-briefing read fetch each job's row, which also holds the
long posting text, so the first load with a large database took many seconds. The tests run the
app's own functions, so a scan that starts to read another ``jobs`` column fails here.

The chip counts still read table rows for the same-company, same-title check of a good match
(``SEARCH sib``, through 0023's index). SQLite also picks the new index for other queries on
``stage``, so the queries whose row order matters now sort, and two of them are checked here.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path

import pytest

from findajob.db.migrate import apply_pending
from findajob.triage import null_score_retry
from findajob.web import all_jobs, company_history, new_matches, next_steps
from tests.fixtures._historical_schema_shapes import _apply_files_through

INDEX = "idx_jobs_next_steps"


def _seed(conn: sqlite3.Connection, folder: str = "/nowhere/folder") -> None:
    stages = ("scored", "scored", "scored", "manual_review", "applied", "rejected")
    conn.executemany(
        "INSERT INTO jobs (id, fingerprint, url, title, company, source, stage, relevance_score, "
        "prep_folder_path, dupe_of, raw_jd_text) VALUES (?, ?, ?, ?, ?, 'test', ?, ?, ?, ?, ?)",
        [
            (
                f"j{i}",
                f"fp-{i}",
                f"https://example.test/{i}",
                f"Title {i % 7}",
                f"Company {i % 5}",
                stages[i % 6],
                i % 10 + 1,
                folder if i % 12 == 0 else None,
                "j1" if i % 11 == 0 else None,
                "posting text " * 50,
            )
            for i in range(60)
        ],
    )
    conn.commit()


def _answers(conn: sqlite3.Connection) -> tuple[object, ...]:
    kept = frozenset({"fp-7"})
    return (
        new_matches.kept_briefing_fingerprints(conn),
        all_jobs.counts(conn, kept=kept),
        new_matches.load_queue(conn, kept),
        company_history.fetch_company_history(conn),
    )


def _jobs_plan(conn: sqlite3.Connection, read: Callable[[], object]) -> list[str]:
    """The plan lines for the ``jobs`` table itself, for each SELECT that ``read`` runs."""
    seen: list[str] = []
    conn.set_trace_callback(lambda sql: seen.append(sql) if sql.lstrip().upper().startswith("SELECT") else None)
    try:
        read()
    finally:
        conn.set_trace_callback(None)
    lines = [str(r[3]) for sql in seen for r in conn.execute(f"EXPLAIN QUERY PLAN {sql}")]
    return [line for line in lines if line.startswith(("SCAN jobs", "SEARCH jobs"))]


@pytest.fixture
def conn(tmp_path: Path):
    connection = sqlite3.connect(str(tmp_path / "pipeline.db"))
    connection.row_factory = sqlite3.Row
    yield connection
    connection.close()


def test_0030_runs_on_a_database_with_jobs_and_changes_no_answer(conn: sqlite3.Connection, tmp_path: Path) -> None:
    folder = tmp_path / "kept"
    folder.mkdir()
    (folder / "briefing.md").write_text("# Briefing\n")
    _apply_files_through(conn, 29)
    _seed(conn, str(folder))
    assert INDEX not in {r[1] for r in conn.execute("PRAGMA index_list(jobs)")}
    cols = ", ".join(r[1] for r in conn.execute("PRAGMA table_info(jobs)").fetchall())
    rows = [tuple(r) for r in conn.execute(f"SELECT {cols} FROM jobs ORDER BY id")]
    # The reads also ask who waits in the prep queue, which 0031 adds: an empty stand-in, for this one read.
    conn.execute("CREATE TABLE prep_queue (id INTEGER PRIMARY KEY, job_id TEXT, hold_reason TEXT)")
    before = _answers(conn)
    conn.execute("DROP TABLE prep_queue")
    conn.commit()
    assert before[0], "the seed must keep a briefing"
    assert before[2], "the seed must give the queue something to order"
    assert any(len(b["entries"]) > 1 for b in before[3].values()), "the seed must give one company two applications"

    apply_pending(conn)

    assert INDEX in {r[1] for r in conn.execute("PRAGMA index_list(jobs)")}
    assert [tuple(r) for r in conn.execute(f"SELECT {cols} FROM jobs ORDER BY id")] == rows
    assert _answers(conn) == before
    assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"


def test_the_three_next_steps_reads_use_the_index(conn: sqlite3.Connection) -> None:
    apply_pending(conn)
    _seed(conn)

    briefings = _jobs_plan(conn, lambda: new_matches.kept_briefing_fingerprints(conn))
    assert briefings and all(f"COVERING INDEX {INDEX}" in line for line in briefings), briefings

    counts = _jobs_plan(conn, lambda: all_jobs.counts(conn, kept=frozenset({"x"})))
    assert counts and all(f"COVERING INDEX {INDEX}" in line for line in counts), counts

    queue = _jobs_plan(conn, lambda: new_matches.load_queue(conn, frozenset()))
    assert any(f"INDEX {INDEX} (stage=? AND relevance_score>?)" in line for line in queue), queue


@pytest.mark.parametrize("kept_ids", [(), (7,), (7, 13, 14, 19)], ids=["none kept", "one kept", "four kept"])
def test_the_ready_read_looks_up_only_its_own_jobs(conn: sqlite3.Connection, kept_ids: tuple[int, ...]) -> None:
    """Neither the whole table nor every scored job: SQLite chose the first with none kept, the second from three."""
    apply_pending(conn)
    _seed(conn)
    conn.execute("UPDATE jobs SET stage = 'briefing_ready' WHERE id = 'j8'")
    kept = frozenset(f"fp-{i}" for i in kept_ids)

    plan = _jobs_plan(conn, lambda: next_steps.ready_steps(conn, kept))
    assert len(plan) == (2 if kept else 1), plan
    assert "(stage=?)" in plan[0], plan
    assert all("(fingerprint=?)" in line for line in plan[1:]), plan

    where, params = all_jobs.view_where("ready", kept)
    ids = {r["id"] for r in conn.execute(f"SELECT id FROM jobs WHERE {where}", params)}
    assert ids == {"j8", *(f"j{i}" for i in kept_ids)}


def test_the_null_score_retry_still_takes_the_oldest_rows_first(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Its LIMIT picks which jobs are scored again, so the order must not follow the index (fingerprint)."""
    apply_pending(conn)
    now = datetime.now(UTC).isoformat()
    conn.executemany(
        "INSERT INTO jobs (id, fingerprint, url, title, company, source, stage, stage_updated) "
        "VALUES (?, ?, ?, ?, 'Acme', 'test', 'manual_review', ?)",
        [
            (f"j-{fp}", fp, f"https://example.test/{fp}", title, now)
            for fp, title in (("z", "1"), ("y", "2"), ("x", "3"))
        ],
    )
    tried: list[str] = []

    def fake_score(title: str, *_args: object, **_kwargs: object) -> None:
        tried.append(title)
        raise RuntimeError("stop before any write")

    monkeypatch.setattr(null_score_retry, "score_job", fake_score)
    monkeypatch.setattr(null_score_retry, "log_event", lambda *_a, **_k: None)
    assert null_score_retry.score_null_manual_review_rows(conn, "", limit=2) == 0
    assert tried == ["1", "2"]
