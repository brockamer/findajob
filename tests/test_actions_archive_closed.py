"""#1485: ``closed_job_ids``, ``request_archive_closed``, its undo and ``closed_archives``.

Archiving the jobs whose posting closed is one batch with a ``closed-`` id. These tests run the
gates on a migrated database and pin which jobs the rule takes, what the click must not do (no
stage change, no ``feedback_log`` row, nothing the page did not show) and that each kind of batch
is undone only through its own gate.
"""

from __future__ import annotations

import itertools
import json
import sqlite3
from pathlib import Path

import pytest

from findajob import actions, audit
from findajob.actions import SweepResult
from findajob.list_digest import list_digest
from findajob.web.posting_state import row_pill
from tests.conftest import init_test_db

_STAMP = "2026-01-02T03:04:05+00:00"
_SEEN = "2026-01-01 00:00:00"
_CLOSED = "2026-01-03 00:00:00"

_STAGES = [
    "discovered",
    "enriched",
    "scored",
    "manual_review",
    "waitlisted",
    "prep_in_progress",
    "briefing_ready",
    "materials_drafted",
    "applied",
    "response_received",
    "interview",
    "offer",
    "rejected",
    "not_selected",
    "withdrawn",
    "withdrawn_fallback",
]


@pytest.fixture()
def root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(audit, "LOG_PATH", str(tmp_path / "events.jsonl"))
    monkeypatch.setattr(actions, "BASE", str(tmp_path))
    return tmp_path


@pytest.fixture()
def db(root: Path) -> sqlite3.Connection:
    path = root / "pipeline.db"
    init_test_db(path)
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    yield conn
    conn.close()


def _posting(db: sqlite3.Connection, job_id: str, *, closed: bool) -> None:
    db.execute(
        "INSERT INTO posting_checks (job_id, board, first_seen_at, last_seen_at, missed_at, closed_at) "
        "VALUES (?, 'board', ?, ?, ?, ?)",
        (job_id, _SEEN, _SEEN, _CLOSED if closed else None, _CLOSED if closed else None),
    )
    db.commit()


def _job(
    db: sqlite3.Connection,
    fp: str,
    stage: str = "scored",
    *,
    closed: bool = True,
    synthetic: int = 0,
    dupe_of: str | None = None,
    archived_at: str | None = None,
    archive_batch: str | None = None,
) -> str:
    db.execute(
        "INSERT INTO jobs (id, fingerprint, url, title, company, source, stage, prep_folder_path, "
        "relevance_score, stage_updated, updated_at, created_at, synthetic, dupe_of, archived_at, archive_batch) "
        "VALUES (?, ?, 'https://x.test', 'Sr Ops', 'Acme', 'test', ?, '/some/folder', 7, ?, ?, ?, ?, ?, ?, ?)",
        (f"id_{fp}", fp, stage, _STAMP, _STAMP, _SEEN, synthetic, dupe_of, archived_at, archive_batch),
    )
    db.commit()
    _posting(db, f"id_{fp}", closed=closed)
    return f"id_{fp}"


def _task(db: sqlite3.Connection, job_id: str, kind: str, status: str) -> None:
    db.execute("INSERT INTO background_tasks (job_id, kind, status) VALUES (?, ?, ?)", (job_id, kind, status))
    db.commit()


def _queue(db: sqlite3.Connection, job_id: str, hold: str | None = None) -> None:
    db.execute("INSERT INTO prep_queue (job_id, action, hold_reason) VALUES (?, 'research', ?)", (job_id, hold))
    db.commit()


def _archived(db: sqlite3.Connection) -> set[str]:
    return {r[0] for r in db.execute("SELECT id FROM jobs WHERE archived_at IS NOT NULL")}


def _events(root: Path, name: str) -> list[dict]:
    path = root / "events.jsonl"
    if not path.exists():
        return []
    return [e for e in (json.loads(line) for line in path.read_text().splitlines()) if e["event"] == name]


def _archive(db: sqlite3.Connection) -> SweepResult:
    return actions.request_archive_closed(db, list_digest(actions.closed_job_ids(db)))


def _snapshot(db: sqlite3.Connection) -> dict[str, list[tuple]]:
    """Everything the click and its undo must leave alone."""
    return {
        "jobs": [
            tuple(r)
            for r in db.execute(
                "SELECT id, stage, stage_updated, updated_at, created_at, prep_folder_path, relevance_score "
                "FROM jobs ORDER BY id"
            )
        ],
        "feedback_log": [tuple(r) for r in db.execute("SELECT * FROM feedback_log")],
        "stage_audit": [tuple(r) for r in db.execute("SELECT * FROM audit_log WHERE field_changed='stage'")],
        "posting_checks": [tuple(r) for r in db.execute("SELECT * FROM posting_checks ORDER BY job_id")],
    }


# ── the rule ─────────────────────────────────────────────────────────────────


def test_the_shared_stage_set() -> None:
    assert set(actions.NOT_YET_APPLIED_STAGES) == set(_STAGES[:8])


def test_the_rule_agrees_with_the_closed_pill(db: sqlite3.Connection) -> None:
    """Every stage, crossed with synthetic, duplicate, archived and closed or not, on one database."""
    expected: set[str] = set()
    for n, (stage, synthetic, dupe, archived, closed) in enumerate(
        itertools.product(_STAGES, (True, False), (True, False), (True, False), (True, False))
    ):
        job_id = _job(
            db,
            f"x{n}",
            stage,
            closed=closed,
            synthetic=int(synthetic),
            dupe_of="other" if dupe else None,
            archived_at=_STAMP if archived else None,
        )
        closed_at = _CLOSED if closed else None
        pill = row_pill(stage, synthetic=synthetic, dupe=dupe, archived=archived, closed_at=closed_at)
        # The one difference: a job at prep_in_progress wears the pill and is not listed.
        if pill and stage != "prep_in_progress":
            expected.add(job_id)

    assert expected  # the grid holds jobs that match
    assert set(actions.closed_job_ids(db)) == expected


def test_a_job_with_no_board_row_and_an_empty_duplicate_mark(db: sqlite3.Connection) -> None:
    kept = _job(db, "a", dupe_of="")
    unknown = _job(db, "b")
    db.execute("DELETE FROM posting_checks WHERE job_id=?", (unknown,))
    db.commit()
    assert actions.closed_job_ids(db) == [kept]


@pytest.mark.parametrize("kind", ["prep", "prep_phase_b"])
def test_a_running_prep_leaves_the_job_out_and_a_finished_one_does_not(db: sqlite3.Connection, kind: str) -> None:
    running = _job(db, "a", "briefing_ready")
    done = _job(db, "b", "briefing_ready")
    _task(db, running, kind, "running")
    _task(db, done, kind, "succeeded")

    assert actions.closed_job_ids(db) == [done]
    assert _archive(db).count == 1
    assert _archived(db) == {done}


@pytest.mark.parametrize("hold", [None, "budget", "credit"])
def test_a_waiting_job_is_not_counted_listed_or_archived_until_it_leaves_the_queue(
    db: sqlite3.Connection, hold: str | None
) -> None:
    waiting = _job(db, "a")
    other = _job(db, "b")
    _queue(db, waiting, hold)

    assert actions.closed_job_ids(db) == [other]
    assert _archive(db).count == 1
    assert _archived(db) == {other}
    assert db.execute("SELECT COUNT(*) FROM prep_queue WHERE job_id=?", (waiting,)).fetchone()[0] == 1

    db.execute("DELETE FROM prep_queue WHERE job_id=?", (waiting,))
    db.commit()
    assert actions.closed_job_ids(db) == [waiting]


# ── the click ────────────────────────────────────────────────────────────────


def test_the_click_writes_the_flag_the_reason_and_one_audit_row_per_job(db: sqlite3.Connection, root: Path) -> None:
    ids = [_job(db, "a"), _job(db, "b", "waitlisted"), _job(db, "c", "materials_drafted")]
    open_job = _job(db, "open", closed=False)
    before = _snapshot(db)

    result = _archive(db)

    assert (result.outcome, result.count) == ("done", 3)
    assert result.batch is not None
    assert actions.CLOSED_BATCH_RE.match(result.batch)
    assert not actions.SWEEP_BATCH_RE.match(result.batch)
    assert not result.batch.startswith("sweep-")
    assert _archived(db) == set(ids)
    assert open_job not in _archived(db)
    assert {r[0] for r in db.execute("SELECT archive_batch FROM jobs WHERE archived_at IS NOT NULL")} == {result.batch}
    rows = db.execute(
        "SELECT job_id, old_value, new_value, changed_by FROM audit_log WHERE field_changed='archived' ORDER BY job_id"
    ).fetchall()
    assert [tuple(r) for r in rows] == [(i, "0", "1", "archive_closed") for i in sorted(ids)]
    assert _snapshot(db) == before
    assert not db.in_transaction
    (event,) = _events(root, "archive_closed")
    assert (event["batch"], event["count"]) == (result.batch, 3)


def test_the_batch_pattern() -> None:
    assert actions.CLOSED_BATCH_RE.match("closed-" + "a" * 32)
    for bad in ("closed-" + "a" * 32 + "\n", "closed-" + "A" * 32, "closed-" + "a" * 31, "sweep-" + "a" * 32):
        assert not actions.CLOSED_BATCH_RE.match(bad), bad


def _nothing_written(db: sqlite3.Connection, root: Path, archived_before: set[str]) -> None:
    assert _archived(db) == archived_before
    assert not db.in_transaction
    assert _events(root, "archive_closed") == []
    assert db.execute("SELECT COUNT(*) FROM audit_log WHERE changed_by='archive_closed'").fetchone()[0] == 0


@pytest.mark.parametrize("change", ["applied", "reopened", "archived", "another_closed"])
def test_a_changed_set_archives_nothing(db: sqlite3.Connection, root: Path, change: str) -> None:
    first = _job(db, "a")
    _job(db, "b")
    late = _job(db, "late", closed=False)
    seen = list_digest(actions.closed_job_ids(db))
    if change == "applied":
        db.execute("UPDATE jobs SET stage='applied' WHERE id=?", (first,))
    elif change == "reopened":
        db.execute("UPDATE posting_checks SET missed_at=NULL, closed_at=NULL WHERE job_id=?", (first,))
    elif change == "archived":
        db.execute("UPDATE jobs SET archived_at=? WHERE id=?", (_STAMP, first))
    else:
        db.execute("UPDATE posting_checks SET missed_at=?, closed_at=? WHERE job_id=?", (_CLOSED, _CLOSED, late))
    db.commit()
    before = _archived(db)

    assert actions.request_archive_closed(db, seen) == SweepResult("changed")

    _nothing_written(db, root, before)


@pytest.mark.parametrize("seen", ["", "0" * 16, "not a digest"])
def test_a_wrong_or_empty_digest_is_changed_and_leaves_the_lock_free(
    db: sqlite3.Connection, root: Path, seen: str
) -> None:
    _job(db, "a")

    assert actions.request_archive_closed(db, seen) == SweepResult("changed")

    _nothing_written(db, root, set())
    other = sqlite3.connect(root / "pipeline.db", timeout=0.05)
    try:
        other.execute("BEGIN IMMEDIATE")  # would raise if the gate still held the lock
        other.rollback()
    finally:
        other.close()


def test_no_closed_job_is_nothing_whatever_was_seen(db: sqlite3.Connection, root: Path) -> None:
    _job(db, "open", closed=False)
    for seen in ("", list_digest([]), "0" * 16):
        assert actions.request_archive_closed(db, seen) == SweepResult("nothing")
    _nothing_written(db, root, set())


def test_a_second_call_is_nothing(db: sqlite3.Connection, root: Path) -> None:
    _job(db, "a")
    seen = list_digest(actions.closed_job_ids(db))
    assert actions.request_archive_closed(db, seen).outcome == "done"
    assert actions.request_archive_closed(db, seen) == SweepResult("nothing")
    assert len(_events(root, "archive_closed")) == 1


def test_an_open_transaction_is_refused(db: sqlite3.Connection) -> None:
    job_id = _job(db, "a")
    db.execute("UPDATE jobs SET title='x' WHERE id=?", (job_id,))
    with pytest.raises(RuntimeError, match="request_archive_closed"):
        actions.request_archive_closed(db, "")
    with pytest.raises(RuntimeError, match="request_undo_archive_closed"):
        actions.request_undo_archive_closed(db, "closed-" + "a" * 32)
    db.rollback()


def test_a_busy_writer_is_busy_for_both_gates(db: sqlite3.Connection, root: Path) -> None:
    job_id = _job(db, "a")
    seen = list_digest([job_id])
    gate = sqlite3.connect(root / "pipeline.db", timeout=0.05)
    holder = sqlite3.connect(root / "pipeline.db")
    holder.execute("BEGIN IMMEDIATE")
    try:
        assert actions.request_archive_closed(gate, seen) == SweepResult("busy")
        batch = "closed-" + "a" * 32
        assert actions.request_undo_archive_closed(gate, batch) == SweepResult("busy", batch)
        assert not gate.in_transaction
    finally:
        holder.rollback()
        holder.close()
        gate.close()
    assert _archived(db) == set()


def test_a_failure_midway_rolls_everything_back(
    db: sqlite3.Connection, root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for i in range(3):
        _job(db, f"s{i}")
    real = actions.write_audit
    calls: list[str] = []

    def flaky(conn, job_id, *args, **kw):
        calls.append(job_id)
        if len(calls) == 2:
            raise RuntimeError("audit write failed")
        return real(conn, job_id, *args, **kw)

    monkeypatch.setattr(actions, "write_audit", flaky)
    with pytest.raises(RuntimeError, match="audit write failed"):
        _archive(db)

    _nothing_written(db, root, set())


# ── undo and the list of batches ─────────────────────────────────────────────


def test_undo_brings_back_exactly_its_batch(db: sqlite3.Connection, root: Path) -> None:
    first_ids = [_job(db, "a"), _job(db, "b")]
    first = _archive(db)
    second_id = _job(db, "c")
    second = _archive(db)
    alone = _job(db, "alone", archived_at=_STAMP)
    assert first.batch and second.batch
    before = _snapshot(db)

    result = actions.request_undo_archive_closed(db, first.batch)

    assert result == SweepResult("done", first.batch, 2)
    assert _archived(db) == {second_id, alone}
    assert _snapshot(db) == before
    rows = db.execute(
        "SELECT job_id, old_value, new_value, changed_by FROM audit_log "
        "WHERE field_changed='archived' AND old_value='1' ORDER BY job_id"
    ).fetchall()
    assert [tuple(r) for r in rows] == [(i, "1", "0", "archive_closed") for i in sorted(first_ids)]
    (event,) = _events(root, "archive_closed_undone")
    assert (event["batch"], event["count"]) == (first.batch, 2)
    assert actions.request_undo_archive_closed(db, first.batch) == SweepResult("nothing", first.batch)


def test_undo_after_one_job_was_brought_back_alone(db: sqlite3.Connection) -> None:
    _job(db, "a")
    _job(db, "b")
    result = _archive(db)
    assert result.batch
    assert actions.request_unarchive(db, "a").outcome == "done"

    assert actions.request_undo_archive_closed(db, result.batch).count == 1
    assert _archived(db) == set()


@pytest.mark.parametrize(
    ("gate", "batch"),
    [
        (actions.request_undo_archive_closed, "sweep-" + "a" * 32),
        (actions.request_undo_archive_sweep, "closed-" + "a" * 32),
        (actions.request_undo_archive_closed, "closed-ZZ"),
        (actions.request_undo_archive_closed, "closed-" + "a" * 32 + "\n"),
        (actions.request_undo_archive_closed, ""),
    ],
)
def test_each_undo_gate_refuses_another_batch_with_no_query(db: sqlite3.Connection, gate, batch: str) -> None:
    job_id = _job(db, "a", archived_at=_STAMP, archive_batch=batch)
    statements: list[str] = []
    db.set_trace_callback(statements.append)

    assert gate(db, batch) == SweepResult("not_found")

    db.set_trace_callback(None)
    assert statements == []
    assert _archived(db) == {job_id}


def test_each_list_holds_only_its_own_kind(db: sqlite3.Connection) -> None:
    sweep = "sweep-" + "a" * 32
    closed = "closed-" + "b" * 32
    newer = "closed-" + "c" * 32
    _job(db, "a", archived_at="2026-03-01T00:00:00+00:00", archive_batch=sweep)
    _job(db, "b", archived_at="2026-03-02T00:00:00+00:00", archive_batch=closed)
    _job(db, "c", archived_at="2026-03-02T00:00:00+00:00", archive_batch=closed)
    _job(db, "d", archived_at="2026-03-03T00:00:00+00:00", archive_batch=newer)
    _job(db, "e", archived_at="2026-03-03T00:00:00+00:00", archive_batch="closed-ZZ")

    assert actions.closed_archives(db) == [
        (newer, 1, "2026-03-03T00:00:00+00:00"),
        (closed, 2, "2026-03-02T00:00:00+00:00"),
    ]
    assert actions.archive_sweeps(db) == [(sweep, 1, "2026-03-01T00:00:00+00:00")]


# ── the cost of the rule on a large database ─────────────────────────────────


def _bulk(db: sqlite3.Connection, start: int, stop: int) -> None:
    """Jobs in every stage with no board row: what grows on a database, around a few closed postings."""
    db.executemany(
        "INSERT INTO jobs (id, fingerprint, url, title, company, source, stage) "
        "VALUES (?, ?, 'https://x.test', 'T', 'C', 'test', ?)",
        ((f"bulk{i}", f"bulkfp{i}", _STAGES[i % len(_STAGES)]) for i in range(start, stop)),
    )
    db.commit()


def _work(db: sqlite3.Connection) -> tuple[list[str], int]:
    """The ids, and how many SQLite virtual machine steps it took to find them."""
    steps = [0]

    def tick() -> int:
        steps[0] += 1
        return 0

    db.set_progress_handler(tick, 1)
    try:
        ids = actions.closed_job_ids(db)
    finally:
        db.set_progress_handler(None, 0)
    return ids, steps[0]


def test_the_rule_looks_jobs_up_by_id_and_does_not_grow_with_the_number_of_jobs(db: sqlite3.Connection) -> None:
    closed = [_job(db, f"c{i}") for i in range(5)]
    _bulk(db, 0, 3000)
    ids, small = _work(db)
    _bulk(db, 3000, 12000)
    again, large = _work(db)

    assert ids == again == sorted(closed)
    # No wall clock: the steps stay the same while the table grows four times.
    assert large <= small + 50, (small, large)

    statements: list[str] = []
    db.set_trace_callback(statements.append)
    actions.closed_job_ids(db)
    db.set_trace_callback(None)
    (query,) = statements
    plan = [r[3] for r in db.execute("EXPLAIN QUERY PLAN " + query)]
    assert any(line.startswith("SEARCH jobs ") and "(id=?)" in line for line in plan), plan
    assert not any(line.startswith("SCAN jobs") for line in plan), plan
