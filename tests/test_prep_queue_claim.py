"""#1523: a prep claimed from a ``prep_queue`` row, and taking a job out of the queue.

One row starts at most one paid run, with or without the ``prep_queue_leave`` trigger, and
a row that is held, taken out or replaced starts nothing. ``subprocess.Popen`` is faked.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable, Iterator
from pathlib import Path
from threading import Barrier, Thread

import pytest

from findajob import actions, audit, prep_queue
from findajob.actions import ActionResult
from findajob.background_tasks import record_succeeded
from tests.conftest import init_test_db

REAL_POSTING = "Coordinate weekly deliveries across two warehouses and lead the operations team."
DRAFT = "Tester Resume - Acme - Sr Ops - 20260513-120000.md"

# action -> (gate, a stage it claims from)
GATES: dict[str, tuple[Callable[..., ActionResult], str]] = {
    "research": (actions.request_prep, "scored"),
    "write": (actions.request_continue_prep, "briefing_ready"),
    "redo": (actions.request_regenerate, "materials_drafted"),
    "bring_back": (actions.request_reactivate_and_prep, "waitlisted"),
}
CLAIM_FROM: dict[str, tuple[str, ...]] = {
    "research": ("scored", "manual_review"),
    "write": ("briefing_ready",),
    "redo": ("materials_drafted",),
    "bring_back": ("waitlisted",),
}


@pytest.fixture()
def popen_calls(monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
    calls: list[list[str]] = []

    class _FakePopen:
        pid = 99999

        def __init__(self, args, **_kw):
            calls.append(args)

    monkeypatch.setattr(actions.subprocess, "Popen", _FakePopen)
    return calls


@pytest.fixture()
def db_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, popen_calls) -> Path:
    monkeypatch.setattr(audit, "LOG_PATH", str(tmp_path / "events.jsonl"))
    monkeypatch.setattr(actions, "BASE", str(tmp_path))
    (tmp_path / "companies").mkdir()
    path = tmp_path / "pipeline.db"
    init_test_db(path)
    return path


def _connect(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(path, check_same_thread=False, timeout=5)
    conn.row_factory = sqlite3.Row
    return conn


@pytest.fixture()
def db(db_path: Path) -> Iterator[sqlite3.Connection]:
    conn = _connect(db_path)
    yield conn
    conn.close()


def _job(
    db: sqlite3.Connection,
    stage: str,
    *,
    job_id: str = "j1",
    folder: Path | None = None,
    briefing: bool = True,
    jd: str | None = REAL_POSTING,
    synthetic: int = 0,
) -> str:
    if folder is not None:
        folder.mkdir(parents=True, exist_ok=True)
    if folder is not None and briefing:
        (folder / "Tester Briefing - Acme - Sr Ops - 20260513-120000.md").write_text("# Briefing\n\nBody.")
    db.execute(
        "INSERT INTO jobs (id, fingerprint, url, title, company, source, stage, prep_folder_path, "
        "raw_jd_text, synthetic) VALUES (?, ?, 'https://x.test', 'Sr Ops', 'Acme', 'test', ?, ?, ?, ?)",
        (job_id, f"fp_{job_id}", stage, str(folder) if folder else None, jd, synthetic),
    )
    db.commit()
    return job_id


def _enqueue(db: sqlite3.Connection, job_id: str, action: str) -> int:
    stage = _stage(db, job_id)
    assert prep_queue.add(db, job_id, action, stage, "all" if action == "redo" else None)
    row = prep_queue.entry(db, job_id)
    assert row is not None
    return row.id


def _stage(db: sqlite3.Connection, job_id: str = "j1") -> str:
    return db.execute("SELECT stage FROM jobs WHERE id=?", (job_id,)).fetchone()[0]


def _running(db: sqlite3.Connection, job_id: str, kind: str = "prep") -> None:
    db.execute("INSERT INTO background_tasks (job_id, kind, status) VALUES (?, ?, 'running')", (job_id, kind))
    db.commit()


def _drop_trigger(db: sqlite3.Connection) -> None:
    db.execute("DROP TRIGGER prep_queue_leave")
    db.commit()


def _claim(db: sqlite3.Connection, job_id: str, action: str, queue_id: int | None) -> str:
    return actions.claim_prep_slot(
        db, job_id, from_stages=CLAIM_FROM[action], audit_old_value=_stage(db, job_id), queue_id=queue_id
    )


def _gate_job(db: sqlite3.Connection, tmp_path: Path, action: str) -> Path:
    """A job at the stage ``action`` claims from, with a folder; research gets no briefing, or it would resurface."""
    parent = tmp_path / "companies" / ("_waitlisted" if action == "bring_back" else "")
    folder = parent / "Acme_1"
    _job(db, GATES[action][1], folder=folder, briefing=action != "research")
    return folder


# ── the claim removes the row ────────────────────────────────────────────────


@pytest.mark.parametrize("from_queue", [False, True], ids=["direct", "queued"])
def test_a_claim_removes_the_row_without_the_trigger(db, from_queue: bool) -> None:
    _drop_trigger(db)
    _job(db, "scored")
    queue_id = _enqueue(db, "j1", "research")

    assert _claim(db, "j1", "research", queue_id if from_queue else None) == "claimed"

    assert prep_queue.rows(db) == []


def test_the_row_and_the_claim_are_one_transaction(db, monkeypatch) -> None:
    """A claim that fails before its commit leaves both the stage and the row as they were."""
    _drop_trigger(db)
    _job(db, "scored")
    queue_id = _enqueue(db, "j1", "research")

    class _FailsOnQueueDelete:
        """The connection, with the claim's own DELETE failing."""

        def execute(self, sql: str, *params):
            if sql.startswith("DELETE FROM prep_queue"):
                raise sqlite3.OperationalError("disk I/O error")
            return db.execute(sql, *params)

        def __getattr__(self, name: str):
            return getattr(db, name)

    with pytest.raises(sqlite3.OperationalError):
        _claim(_FailsOnQueueDelete(), "j1", "research", queue_id)  # type: ignore[arg-type]
    db.rollback()

    assert _stage(db) == "scored"
    assert db.execute("SELECT COUNT(*) FROM audit_log").fetchone()[0] == 0
    assert [r.id for r in prep_queue.rows(db)] == [queue_id]


def test_a_missed_claim_keeps_the_row(db) -> None:
    _job(db, "scored")
    _running(db, "j1")
    queue_id = 1
    db.execute("INSERT INTO prep_queue (job_id, action) VALUES ('j1', 'research')")
    db.commit()

    assert _claim(db, "j1", "research", queue_id) == "prep_running"

    assert [r.job_id for r in prep_queue.rows(db)] == ["j1"]


def test_a_finished_redo_is_not_started_again_without_the_trigger(db, tmp_path, popen_calls) -> None:
    _drop_trigger(db)
    _job(db, "materials_drafted", folder=tmp_path / "companies" / "Acme_1")
    queue_id = _enqueue(db, "j1", "redo")
    assert actions.request_regenerate(db, "fp_j1", queue_id=queue_id).outcome == "done"

    # The run finishes: new drafts, back at materials_drafted, its task closed.
    new_folder = tmp_path / "companies" / "Acme_2"
    new_folder.mkdir()
    record_succeeded(db, db.execute("SELECT id FROM background_tasks").fetchone()[0])
    db.execute("UPDATE jobs SET stage='materials_drafted', prep_folder_path=? WHERE id='j1'", (str(new_folder),))
    db.commit()

    assert actions.request_regenerate(db, "fp_j1", queue_id=queue_id).outcome == "lost_race"
    assert new_folder.is_dir()
    assert len(popen_calls) == 1


@pytest.mark.parametrize("action", sorted(GATES))
def test_each_gate_starts_its_queued_job(db, tmp_path, popen_calls, action: str) -> None:
    _gate_job(db, tmp_path, action)
    queue_id = _enqueue(db, "j1", action)

    assert GATES[action][0](db, "fp_j1", queue_id=queue_id).outcome == "done"

    assert _stage(db) == "prep_in_progress"
    assert len(popen_calls) == 1
    assert prep_queue.rows(db) == []


# ── a row that is not live cannot be claimed ─────────────────────────────────


def _hold(db: sqlite3.Connection, action: str) -> None:
    db.execute("UPDATE prep_queue SET hold_reason='budget'")
    db.commit()


def _take_out(db: sqlite3.Connection, action: str) -> None:
    assert prep_queue.remove(db, "j1")


def _replace(db: sqlite3.Connection, action: str) -> None:
    assert prep_queue.remove(db, "j1")
    _enqueue(db, "j1", "write" if action == "redo" else "redo")


@pytest.mark.parametrize("spoil", [_hold, _take_out, _replace], ids=["held", "removed", "replaced"])
@pytest.mark.parametrize("action", sorted(GATES))
def test_a_held_removed_or_replaced_row_cannot_be_claimed(
    db, tmp_path, popen_calls, action: str, spoil: Callable[[sqlite3.Connection, str], None]
) -> None:
    folder = _gate_job(db, tmp_path, action)
    queue_id = _enqueue(db, "j1", action)
    spoil(db, action)
    stage = _stage(db)

    assert GATES[action][0](db, "fp_j1", queue_id=queue_id).outcome == "lost_race"

    assert _stage(db) == stage
    assert popen_calls == []
    assert folder.is_dir()


def test_another_jobs_row_cannot_be_claimed(db) -> None:
    _job(db, "scored")
    _job(db, "scored", job_id="j2")
    other = _enqueue(db, "j2", "research")

    assert _claim(db, "j1", "research", other) == "invalid_stage"

    assert [r.job_id for r in prep_queue.rows(db)] == ["j2"]


def test_a_queued_write_never_resurfaces_a_briefing(db, tmp_path, popen_calls) -> None:
    """The resurface writes a stage change, which a row taken out must not cause."""
    _job(db, "scored", folder=tmp_path / "companies" / "Acme_1")

    result = actions.request_continue_prep(db, "fp_j1", resurface_kept_briefing=True, queue_id=1)

    assert (result.outcome, result.stage) == ("wrong_stage", "scored")
    assert _stage(db) == "scored"
    assert popen_calls == []


def test_queued_research_with_a_kept_briefing_goes_through_the_claim(db, tmp_path, popen_calls) -> None:
    """The run's own Phase A resurfaces the briefing before any LLM call."""
    folder = tmp_path / "companies" / "Acme_1"
    _job(db, "scored", folder=folder)
    queue_id = _enqueue(db, "j1", "research")

    result = actions.request_prep(db, "fp_j1", queue_id=queue_id)

    assert (result.outcome, result.stage) == ("done", "prep_in_progress")
    assert _stage(db) == "prep_in_progress"
    assert db.execute("SELECT prep_folder_path FROM jobs").fetchone()[0] == str(folder)
    assert len(popen_calls) == 1
    assert prep_queue.rows(db) == []


def test_research_taken_out_first_does_not_resurface_its_briefing(db, tmp_path, popen_calls) -> None:
    _job(db, "scored", folder=tmp_path / "companies" / "Acme_1")
    queue_id = _enqueue(db, "j1", "research")
    assert prep_queue.remove(db, "j1")

    assert actions.request_prep(db, "fp_j1", queue_id=queue_id).outcome == "lost_race"

    assert _stage(db) == "scored"
    assert popen_calls == []


def test_an_archived_job_is_not_claimed_from_the_queue_without_the_trigger(db) -> None:
    _drop_trigger(db)
    _job(db, "scored")
    queue_id = _enqueue(db, "j1", "research")
    db.execute("UPDATE jobs SET archived_at=datetime('now')")
    db.commit()

    assert _claim(db, "j1", "research", queue_id) == "invalid_stage"

    assert _stage(db) == "scored"


@pytest.mark.parametrize("action", GATES)
def test_a_job_archived_after_the_clicks_checks_starts_nothing(db, popen_calls, monkeypatch, action) -> None:
    """#1621: the run would be paid for on a job the user has just put away."""
    gate, stage = GATES[action]
    _job(db, stage)

    def archive_meanwhile(_db):
        assert actions.archive_jobs(db, ["j1"]) == ["j1"]

    monkeypatch.setattr(actions, "_spend_refusal", archive_meanwhile)

    assert gate(db, "fp_j1").outcome == "lost_race"

    assert _stage(db) == stage
    assert popen_calls == []
    assert prep_queue.rows(db) == []


def test_a_job_that_was_brought_back_can_start(db, popen_calls) -> None:
    _job(db, "scored")
    actions.archive_jobs(db, ["j1"])
    actions.unarchive_jobs(db, ["j1"])

    assert actions.request_prep(db, "fp_j1").outcome == "done"

    assert len(popen_calls) == 1


# ── the cap ──────────────────────────────────────────────────────────────────


def _three_processes_one_past_prep_in_progress(db: sqlite3.Connection) -> None:
    for n in range(actions.MAX_CONCURRENT_PREPS - 1):
        _job(db, "prep_in_progress", job_id=f"busy{n}")
        _running(db, f"busy{n}")
    # Redo and "bring back" go on writing drafts after research moves the job on.
    _job(db, "briefing_ready", job_id="writing")
    _running(db, "writing")


def test_three_running_processes_block_a_queue_claim(db) -> None:
    _three_processes_one_past_prep_in_progress(db)
    _job(db, "scored")
    queue_id = _enqueue(db, "j1", "research")

    assert _claim(db, "j1", "research", queue_id) == "queue_full"

    assert _stage(db) == "scored"
    assert prep_queue.entry(db, "j1") is not None


def test_a_direct_click_keeps_its_cap(db) -> None:
    _three_processes_one_past_prep_in_progress(db)
    _job(db, "scored")

    assert _claim(db, "j1", "research", None) == "claimed"


def test_a_job_in_progress_with_its_task_counts_once(db) -> None:
    for n in range(actions.MAX_CONCURRENT_PREPS - 1):
        _job(db, "prep_in_progress", job_id=f"busy{n}")
        _running(db, f"busy{n}", "prep_phase_b")
    _job(db, "scored")
    queue_id = _enqueue(db, "j1", "research")

    assert _claim(db, "j1", "research", queue_id) == "claimed"


def test_a_job_in_progress_without_a_task_still_counts(db) -> None:
    for n in range(actions.MAX_CONCURRENT_PREPS):
        _job(db, "prep_in_progress", job_id=f"busy{n}")
    _job(db, "scored")
    queue_id = _enqueue(db, "j1", "research")

    assert _claim(db, "j1", "research", queue_id) == "queue_full"


# ── races ────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("action", sorted(GATES))
def test_taking_out_between_the_read_and_the_claim_starts_nothing(
    db, db_path, tmp_path, monkeypatch, popen_calls, action: str
) -> None:
    folder = _gate_job(db, tmp_path, action)
    queue_id = _enqueue(db, "j1", action)
    stage = _stage(db)
    real_claim = actions.claim_prep_slot
    taken_out: list[str] = []

    def _take_out_then_claim(*args, **kwargs) -> str:
        other = _connect(db_path)
        try:
            taken_out.append(actions.request_leave_prep_queue(other, "fp_j1").outcome)
        finally:
            other.close()
        return real_claim(*args, **kwargs)

    monkeypatch.setattr(actions, "claim_prep_slot", _take_out_then_claim)

    assert GATES[action][0](db, "fp_j1", queue_id=queue_id).outcome == "lost_race"

    assert taken_out == ["done"]
    assert _stage(db) == stage
    assert popen_calls == []
    assert folder.is_dir()


def test_two_threads_on_one_row_launch_once(db, db_path, monkeypatch, popen_calls) -> None:
    _job(db, "scored")
    queue_id = _enqueue(db, "j1", "research")
    barrier = Barrier(2)
    real_claim = actions.claim_prep_slot

    def _claim_together(*args, **kwargs) -> str:
        barrier.wait(timeout=10)
        return real_claim(*args, **kwargs)

    monkeypatch.setattr(actions, "claim_prep_slot", _claim_together)
    outcomes: list[str] = []

    def worker() -> None:
        conn = _connect(db_path)
        try:
            outcomes.append(actions.request_prep(conn, "fp_j1", queue_id=queue_id).outcome)
        finally:
            conn.close()

    threads = [Thread(target=worker) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=20)

    assert outcomes.count("done") == 1, outcomes
    assert len(popen_calls) == 1


# ── taking a job out ─────────────────────────────────────────────────────────


@pytest.mark.parametrize("hold", [None, "budget"])
def test_leave_takes_the_job_out(db, hold: str | None) -> None:
    _job(db, "scored")
    _enqueue(db, "j1", "research")
    db.execute("UPDATE prep_queue SET hold_reason=?", (hold,))
    db.commit()

    assert actions.request_leave_prep_queue(db, "fp_j1") == ActionResult("done", stage="scored")

    assert prep_queue.rows(db) == []
    assert _stage(db) == "scored"


@pytest.mark.parametrize("stage", ["prep_in_progress", "briefing_ready"])
def test_leave_on_a_running_job_is_wrong_stage(db, stage: str) -> None:
    _job(db, stage)
    _running(db, "j1", "prep_phase_b")

    assert actions.request_leave_prep_queue(db, "fp_j1") == ActionResult("wrong_stage", stage=stage)


def test_leave_without_a_row_is_already(db) -> None:
    _job(db, "scored")

    assert actions.request_leave_prep_queue(db, "fp_j1") == ActionResult("already", stage="scored")


def test_leave_on_a_locked_database_is_busy_and_keeps_the_row(db, db_path) -> None:
    _job(db, "scored")
    _enqueue(db, "j1", "research")
    db.execute("PRAGMA busy_timeout = 0")
    other = _connect(db_path)
    other.execute("BEGIN IMMEDIATE")
    try:
        assert actions.request_leave_prep_queue(db, "fp_j1") == ActionResult("busy")
    finally:
        other.rollback()
        other.close()

    assert not db.in_transaction
    assert prep_queue.entry(db, "j1") is not None


def test_leave_raises_any_other_database_error(db) -> None:
    _job(db, "scored")
    db.execute("DROP TABLE prep_queue")
    db.commit()

    with pytest.raises(sqlite3.OperationalError, match="no such table"):
        actions.request_leave_prep_queue(db, "fp_j1")


def test_leave_an_unknown_job_is_not_found(db) -> None:
    assert actions.request_leave_prep_queue(db, "nope") == ActionResult("not_found")


# ── a queued Redo needs a posting ────────────────────────────────────────────


@pytest.mark.parametrize("jd", [None, "too short"])
def test_a_queued_redo_with_no_posting_keeps_its_folder(db, tmp_path, popen_calls, jd: str | None) -> None:
    folder = tmp_path / "companies" / "Acme_1"
    _job(db, "materials_drafted", folder=folder, jd=jd)
    (folder / DRAFT).write_text("draft")
    queue_id = _enqueue(db, "j1", "redo")

    assert actions.request_regenerate(db, "fp_j1", queue_id=queue_id) == ActionResult("redo_no_posting")

    assert folder.is_dir()
    assert _stage(db) == "materials_drafted"
    assert popen_calls == []


def test_a_queued_outreach_redo_needs_no_posting(db, tmp_path, popen_calls) -> None:
    _job(db, "materials_drafted", folder=tmp_path / "companies" / "Acme_1", jd=None, synthetic=1)
    queue_id = _enqueue(db, "j1", "redo")

    assert actions.request_regenerate(db, "fp_j1", queue_id=queue_id).outcome == "done"


def test_a_direct_redo_is_checked_for_a_posting_too(db, tmp_path, popen_calls) -> None:
    folder = tmp_path / "companies" / "Acme_1"
    _job(db, "materials_drafted", folder=folder, jd=None)
    (folder / DRAFT).write_text("draft")

    assert actions.request_regenerate(db, "fp_j1") == ActionResult("redo_no_posting")
    assert folder.is_dir()
