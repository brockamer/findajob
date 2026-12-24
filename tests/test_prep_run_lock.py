"""#1586: the lock a prep run holds for its whole life.

Real processes and real ``flock``s. The run's side under a real ``prep_application.py`` and
``interview_prep.py`` are tested here too; the watchdog's side is in ``test_watchdog_ended_prep.py``.
"""

from __future__ import annotations

import json
import os
import signal
import stat

import pytest

from findajob import audit
from findajob.prep import run_lock
from findajob.web.backup import _should_exclude
from tests.prep_run_procs import PrepWorld, wait_until


@pytest.fixture()
def world(tmp_path, monkeypatch):
    w = PrepWorld(tmp_path)
    monkeypatch.setattr(audit, "LOG_PATH", str(w.log_path))
    yield w
    w.close()


def _locked(world: PrepWorld, task_id: int) -> bool:
    """True when the task's lock file is held by somebody."""
    dir_fd = run_lock.open_lock_dir(world.db_path)
    try:
        fd = run_lock.claim_ended(dir_fd, run_lock.lock_name(task_id))
    finally:
        os.close(dir_fd)
    if fd is None:
        return True
    os.close(fd)
    return False


def _hold_here(world: PrepWorld, monkeypatch, task_id: int) -> int | None:
    monkeypatch.setenv("FINDAJOB_BG_TASK_ID", str(task_id))
    return run_lock.hold(world.db_path)


def test_the_lock_holds_what_the_watchdog_needs(world, monkeypatch):
    job_id, task_id = world.seed()
    monkeypatch.setattr(run_lock.os, "getpgid", lambda _pid: 4242)

    fd = _hold_here(world, monkeypatch, task_id)
    assert fd is not None
    try:
        record = run_lock.read_record(fd)
        assert record is not None
        assert (record.task_id, record.job_id, record.pgid) == (task_id, job_id, 4242)
        assert record.started_at == world.task(task_id)["started_at"]
        assert record.claimed_at == world.db.execute("SELECT stage_updated FROM jobs").fetchone()[0]
        assert (record.boot_id, record.init_start) == run_lock.start_identity()
        assert not run_lock.from_earlier_start(record)
        assert _locked(world, task_id)
        assert not os.get_inheritable(fd)
        folder = run_lock.lock_dir(world.db_path)
        assert stat.S_IMODE(folder.stat().st_mode) == 0o700
        assert stat.S_IMODE(world.lock_file(task_id).stat().st_mode) == 0o600
        assert os.listdir(folder) == [f"{task_id}.lock"]
    finally:
        os.close(fd)


@pytest.mark.parametrize("missing", ["env", "row", "data", "flock"])
def test_no_lock_possible_is_logged_and_never_raises(world, monkeypatch, missing):
    _, task_id = world.seed()
    db_path = world.db_path
    monkeypatch.setenv("FINDAJOB_BG_TASK_ID", str(task_id))
    if missing == "env":
        monkeypatch.delenv("FINDAJOB_BG_TASK_ID")
    elif missing == "row":
        monkeypatch.setenv("FINDAJOB_BG_TASK_ID", str(task_id + 100))
    elif missing == "data":
        db_path = str(world.base / "nowhere" / "pipeline.db")
    else:
        # Storage that grants every lock proves nothing.
        monkeypatch.setattr(run_lock.fcntl, "flock", lambda *_: None)

    assert run_lock.hold(db_path) is None

    events = world.events("prep_run_lock_unavailable")
    assert len(events) == 1
    assert "error" not in events[0]
    folder = run_lock.lock_dir(world.db_path)
    assert not folder.exists() or os.listdir(folder) == []


def test_a_folder_in_the_place_of_the_lock_file_leaves_no_temp_file(world, monkeypatch):
    _, task_id = world.seed()
    world.lock_file(task_id).mkdir(parents=True)

    assert _hold_here(world, monkeypatch, task_id) is None

    assert os.listdir(run_lock.lock_dir(world.db_path)) == [f"{task_id}.lock"]


def test_a_link_in_the_place_of_the_folder_is_not_followed(world, monkeypatch, tmp_path):
    _, task_id = world.seed()
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    run_lock.lock_dir(world.db_path).symlink_to(elsewhere)

    assert _hold_here(world, monkeypatch, task_id) is None

    assert os.listdir(elsewhere) == []


@pytest.mark.parametrize("content", [b"", b'{"task_id": 1', b"[1]", b"{}", b"\xff\xfe"])
def test_a_half_written_record_reads_as_none(tmp_path, content):
    path = tmp_path / "1.lock"
    path.write_bytes(content)
    with path.open("rb") as f:
        assert run_lock.read_record(f.fileno()) is None


@pytest.mark.parametrize("moved", ["stage", "task"])
def test_a_run_whose_claim_is_over_records_no_claim(world, monkeypatch, moved):
    _, task_id = world.seed(stage="scored" if moved == "stage" else "prep_in_progress")
    if moved == "task":
        world.db.execute("UPDATE background_tasks SET status='failed'")
        world.db.commit()
    monkeypatch.setattr(run_lock.os, "getpgid", lambda _pid: 4242)

    fd = _hold_here(world, monkeypatch, task_id)
    assert fd is not None
    try:
        record = run_lock.read_record(fd)
        assert record is not None and record.claimed_at is None
    finally:
        os.close(fd)


def test_a_run_without_a_group_of_its_own_takes_no_lock(world, monkeypatch):
    _, task_id = world.seed()
    monkeypatch.setattr(run_lock.os, "getpgid", lambda _pid: 0)

    assert _hold_here(world, monkeypatch, task_id) is None

    assert not world.lock_file(task_id).exists()


def test_a_group_number_that_cannot_be_checked_reads_as_none(tmp_path):
    record = {"task_id": 1, "job_id": "a", "started_at": "x", "claimed_at": None, "pgid": 0}
    record |= {"boot_id": None, "init_start": None}
    path = tmp_path / "1.lock"
    path.write_text(json.dumps(record))
    with path.open("rb") as f:
        assert run_lock.read_record(f.fileno()) is None


@pytest.mark.parametrize(
    ("then", "now", "earlier"),
    [
        (("b", "1"), ("b", "1"), False),
        (("b", "1"), ("b", "2"), True),
        (("a", "1"), ("b", "1"), True),
        ((None, "1"), ("b", "1"), False),
        (("b", "1"), ("b", None), False),
        ((None, None), ("b", "1"), False),
        ((None, "1"), ("b", "2"), True),
    ],
)
def test_only_a_known_difference_means_an_earlier_start(monkeypatch, then, now, earlier):
    monkeypatch.setattr(run_lock, "start_identity", lambda: now)
    record = run_lock.RunRecord(1, "a", "x", None, 2, *then)

    assert run_lock.from_earlier_start(record) is earlier


def test_only_a_task_numbers_own_name_counts():
    assert run_lock.task_id_of("12.lock") == 12
    for name in ("012.lock", "12.tmp", ".12.ab.tmp", "a.lock", "12", "-1.lock", "١.lock"):
        assert run_lock.task_id_of(name) is None


def test_a_backup_leaves_the_locks_out():
    assert _should_exclude("data/.prep-runs")
    assert _should_exclude("data/.prep-runs/3.lock")


# ── the real prep script ─────────────────────────────────────────────────


def test_the_lock_is_there_before_the_first_paid_call_and_free_after_a_kill(world):
    job_id, task_id = world.seed()

    proc = world.start_prep(job_id, task_id)

    # The stand-in's model call records whether the lock was held when it was reached.
    assert world.parked_note(task_id) == "locked"
    assert _locked(world, task_id)
    proc.send_signal(signal.SIGKILL)
    proc.wait(timeout=10)
    assert world.lock_file(task_id).is_file()
    assert not _locked(world, task_id)


def test_a_program_the_run_started_does_not_keep_the_lock(world):
    job_id, task_id = world.seed()
    proc = world.start_prep(job_id, task_id, child=True)
    child = world.child_pid(task_id)

    proc.send_signal(signal.SIGKILL)
    proc.wait(timeout=10)

    assert os.getpgid(child) == proc.pid
    assert not _locked(world, task_id)
    os.kill(child, signal.SIGKILL)
    wait_until(lambda: not world.group_alive(proc.pid))


def test_a_prep_without_a_task_id_still_runs(world):
    job_id, task_id = world.seed()

    world.start_prep(job_id, task_id, task_env=False)

    assert world.parked_note(task_id="none") == "unlocked"
    assert not run_lock.lock_dir(world.db_path).exists()
    assert len(world.events("prep_run_lock_unavailable")) == 1


def test_the_interview_script_holds_the_lock_before_any_paid_call(world):
    job_id, task_id = world.seed(stage="interview", kind="interview_prep")

    proc = world.start_interview(job_id, task_id)

    assert world.parked_note(task_id) == "locked"
    assert _locked(world, task_id)
    proc.send_signal(signal.SIGKILL)
    proc.wait(timeout=10)
    assert not _locked(world, task_id)
