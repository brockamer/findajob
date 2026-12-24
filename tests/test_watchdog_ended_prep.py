"""#1586: the watchdog returns a prep whose process has ended, within one pass, and never a live one.

Real processes and real ``flock``s; see ``prep_run_procs.py``.
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path

import pytest

from findajob import actions, audit, background_tasks, prep_queue
from findajob.prep import run_lock
from tests.prep_run_procs import REPO_ROOT, PrepWorld, wait_until

SCRIPTS = REPO_ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import watchdog  # noqa: E402


@pytest.fixture()
def world(tmp_path, monkeypatch):
    w = PrepWorld(tmp_path)
    monkeypatch.setattr(audit, "LOG_PATH", str(w.log_path))
    monkeypatch.setattr(actions, "BASE", str(tmp_path))
    monkeypatch.setattr(watchdog, "BASE", str(tmp_path))
    monkeypatch.setattr(watchdog, "DB_PATH", w.db_path)
    monkeypatch.setattr(watchdog, "load_env", lambda *a, **k: {})
    yield w
    w.close()


def _pass(world: PrepWorld) -> int:
    return watchdog.reap_ended_prep(world.db)


def _kill(proc) -> None:
    proc.send_signal(signal.SIGKILL)
    proc.wait(timeout=10)


def _leftover(
    world: PrepWorld,
    job_id: str,
    task_id: int,
    /,  # so that ``changed`` can hold a job_id or a task_id
    *,
    pgid: int = 999_999_999,
    **changed: object,
) -> Path:
    """The lock file an ended run leaves. The default group number is one no process can have."""
    boot_id, init_start = run_lock.start_identity()
    record = {
        "task_id": task_id,
        "job_id": job_id,
        "started_at": world.task(task_id)["started_at"],
        "claimed_at": world.db.execute("SELECT stage_updated FROM jobs WHERE id=?", (job_id,)).fetchone()[0],
        "pgid": pgid,
        "boot_id": boot_id,
        "init_start": init_start,
        **changed,
    }
    path = world.lock_file(task_id)
    path.parent.mkdir(exist_ok=True)
    path.write_text(json.dumps(record))
    return path


def _raise_os_error(*_args: object) -> None:
    raise OSError("stopped here")


@pytest.fixture()
def live_group():
    """A process group with a running member, whatever group the tests themselves run in."""
    proc = subprocess.Popen(["sleep", "600"], start_new_session=True)
    yield proc.pid
    proc.kill()
    proc.wait(timeout=10)


def _untouched(world: PrepWorld, job_id: str, task_id: int) -> None:
    assert world.stage(job_id) == "prep_in_progress"
    assert world.task(task_id)["status"] == "running"
    assert os.path.lexists(world.lock_file(task_id))


def _freed(world: PrepWorld, job_id: str, task_id: int, to: str = "scored") -> None:
    assert world.stage(job_id) == to
    assert world.task(task_id)["status"] == "failed"
    assert world.task(task_id)["error_message"] == "watchdog: the prep process ended without a result"
    assert not world.lock_file(task_id).exists()


def test_a_killed_run_is_reset_in_the_next_pass_and_its_place_is_free(world):
    job_id, task_id = world.seed(minutes_ago=3)
    _kill(world.start_prep(job_id, task_id))
    assert actions._prep_in_flight(world.db) == 1

    assert _pass(world) == 1

    _freed(world, job_id, task_id)
    assert actions._prep_in_flight(world.db) == 0
    assert [e["to_stage"] for e in world.events("watchdog_ended_prep")] == ["scored"]
    assert _pass(world) == 0


@pytest.mark.parametrize("pid", [None, 999_999_999])
def test_a_live_run_is_never_reset(world, monkeypatch, pid):
    """Old start time, no process number or a wrong one, no web process: the lock decides."""
    job_id, task_id = world.seed(minutes_ago=600, pid=pid)
    world.start_prep(job_id, task_id)
    # Even with every other doubt removed, a held lock is left alone.
    monkeypatch.setattr(watchdog, "_group_may_be_alive", lambda _pgid: False)
    monkeypatch.setattr(run_lock, "from_earlier_start", lambda _record: True)

    assert _pass(world) == 0

    _untouched(world, job_id, task_id)


def test_main_runs_the_pass_before_the_age_limits_and_counts_it(world):
    job_id, task_id = world.seed(minutes_ago=90)
    _leftover(world, job_id, task_id)

    watchdog.main()

    _freed(world, job_id, task_id)
    [run] = world.events("watchdog_run")
    assert (run["ended_prep_reset"], run["stale_reset"]) == (1, 0)


@pytest.mark.parametrize("kind", ["prep", "prep_phase_b"])
def test_a_briefing_on_disk_is_kept(world, kind):
    job_id, task_id = world.seed(kind=kind)
    folder = world.base / "companies" / "Acme_Sr_Ops_2026-05-13_120000"
    folder.mkdir()
    (folder / "Tester Briefing - Acme - Sr Ops - 20260513-120000.md").write_text("# Briefing\n\nBody.")
    world.db.execute("UPDATE jobs SET prep_folder_path=? WHERE id=?", (str(folder), job_id))
    world.db.commit()
    _leftover(world, job_id, task_id)

    assert _pass(world) == 1

    _freed(world, job_id, task_id, to="briefing_ready")
    assert folder.is_dir()


@pytest.mark.parametrize("start", ["scored", "briefing_ready"])
def test_a_killed_redo_returns_to_the_start(world, start):
    """#1584: a briefing on disk is the old research, so it does not say where the run started."""
    job_id, task_id = world.seed()
    folder = world.base / "companies" / "Acme_Sr_Ops_2026-05-13_120000"
    folder.mkdir()
    (folder / "Tester Briefing - Acme - Sr Ops - 20260513-120000.md").write_text("# Briefing\n\nBody.")
    world.db.execute("UPDATE jobs SET prep_folder_path=? WHERE id=?", (str(folder), job_id))
    audit.write_audit(world.db, job_id, "stage", start, "prep_in_progress", changed_by=actions.RESEARCH_REDO)
    _leftover(world, job_id, task_id)

    assert _pass(world) == 1

    _freed(world, job_id, task_id, to=start)
    path = world.db.execute("SELECT prep_folder_path FROM jobs WHERE id=?", (job_id,)).fetchone()[0]
    assert path == str(folder)


def test_a_full_run_killed_in_phase_b_frees_its_task_and_leaves_the_job(world):
    job_id, task_id = world.seed(stage="briefing_ready")
    _leftover(world, job_id, task_id)

    assert _pass(world) == 0

    _freed(world, job_id, task_id, to="briefing_ready")


def test_after_a_restart_the_next_waiting_job_starts_once(world, monkeypatch):
    launched: list[str] = []

    def _launch(db, job, *, kind="prep", extra_args=()):
        launched.append(job["id"])
        return background_tasks.record_start(db, job_id=job["id"], kind=kind)

    monkeypatch.setattr(actions, "_launch_prep_subprocess", _launch)
    monkeypatch.setattr(actions, "_spend_refusal", lambda _db: None)
    monkeypatch.setattr(actions, "_kinds_without_credit", lambda _line: set())
    monkeypatch.setattr(actions, "_start_from_row", _start_research)
    killed_job, killed_task = world.seed()
    _kill(world.start_prep(killed_job, killed_task))
    for _ in range(2):
        world.seed()  # two more places taken, by runs with no lock
    world.db.execute(
        "INSERT INTO jobs (id, fingerprint, url, title, company, source, stage) "
        "VALUES ('next', 'fp_next', 'https://x.test', 'Sr Ops', 'Acme', 'test', 'scored')"
    )
    world.db.commit()
    assert prep_queue.add(world.db, "next", "research", "scored")
    world.db.commit()
    assert actions.start_queued_preps(world.db).started == ()

    assert _pass(world) == 1
    assert actions.start_queued_preps(world.db).started == ("next",)
    assert actions.start_queued_preps(world.db).started == ()

    assert launched == ["next"]
    assert world.stage(killed_job) == "scored"


def _start_research(db, _fingerprint, row):
    """The claim and the launch of a queued research start, without the web checks before them."""
    outcome = actions.claim_prep_slot(
        db, row.job_id, from_stages=("scored",), audit_old_value="scored", queue_id=row.id
    )
    if outcome != "claimed":
        return actions.ActionResult(outcome)
    job = db.execute("SELECT * FROM jobs WHERE id=?", (row.job_id,)).fetchone()
    actions._launch_prep_subprocess(db, job)
    return actions.ActionResult("done")


def test_a_run_that_finishes_during_the_pass_keeps_its_result(world, monkeypatch):
    job_id, task_id = world.seed()
    _leftover(world, job_id, task_id)

    def _finish_then_say_gone(_pgid: int) -> bool:
        background_tasks.record_succeeded(world.db, task_id)
        return False

    monkeypatch.setattr(watchdog, "_group_may_be_alive", _finish_then_say_gone)

    assert _pass(world) == 0

    assert world.task(task_id)["status"] == "succeeded"
    assert world.stage(job_id) == "prep_in_progress"
    assert not world.lock_file(task_id).exists()


@pytest.mark.parametrize("status", ["succeeded", "paused"])
def test_a_finished_task_only_loses_its_file(world, live_group, status):
    job_id, task_id = world.seed()
    _leftover(world, job_id, task_id, pgid=live_group)
    world.db.execute("UPDATE background_tasks SET status=? WHERE id=?", (status, task_id))
    world.db.commit()

    assert _pass(world) == 0

    assert world.stage(job_id) == "prep_in_progress"
    assert not world.lock_file(task_id).exists()


def test_a_run_that_failed_and_reset_its_job_only_loses_its_file(world):
    job_id, task_id = world.seed(stage="scored")
    _leftover(world, job_id, task_id)
    background_tasks.record_failed(world.db, task_id, "its own words")

    assert _pass(world) == 0

    assert world.stage(job_id) == "scored"
    assert world.task(task_id)["error_message"] == "its own words"
    assert not world.lock_file(task_id).exists()


@pytest.mark.parametrize("newer_task", [False, True])
def test_a_newer_claim_is_not_reset_by_an_older_runs_file(world, newer_task):
    """With and without the new claim's task row."""
    job_id, task_id = world.seed()
    _leftover(world, job_id, task_id)
    if newer_task:
        # The newer run has failed and its own reset is still to come: only the task number tells.
        background_tasks.record_failed(world.db, task_id, watchdog._ENDED_PREP_ERROR)
        newer = background_tasks.record_start(world.db, job_id=job_id, kind="prep")
        background_tasks.record_failed(world.db, newer, "failed")
    else:
        world.db.execute("UPDATE jobs SET stage_updated=? WHERE id=?", (datetime.now(UTC).isoformat(), job_id))
        world.db.commit()

    assert _pass(world) == 0

    assert world.stage(job_id) == "prep_in_progress"
    assert not world.lock_file(task_id).exists()


@pytest.mark.parametrize("stage_updated", ["not a time", "2999-01-01T00:00:00+00:00"])
def test_the_claim_is_compared_as_written_not_as_a_time(world, stage_updated):
    job_id, task_id = world.seed()
    world.db.execute("UPDATE jobs SET stage_updated=? WHERE id=?", (stage_updated, job_id))
    world.db.commit()
    _leftover(world, job_id, task_id)

    assert _pass(world) == 1

    _freed(world, job_id, task_id)


def test_a_new_claim_after_a_clock_change_survives_a_pass_that_stopped_before_the_delete(world, monkeypatch):
    """The job was reset, the file stayed, the clock went back, and the user clicked again."""
    job_id, task_id = world.seed()
    _leftover(world, job_id, task_id)
    with monkeypatch.context() as patch:
        patch.setattr(run_lock, "delete_claimed", _raise_os_error)
        assert _pass(world) == 1
    assert world.lock_file(task_id).exists()
    world.db.execute(
        "UPDATE jobs SET stage='prep_in_progress', stage_updated='2020-01-01T00:00:00+00:00' WHERE id=?", (job_id,)
    )
    world.db.commit()

    assert _pass(world) == 0

    assert world.stage(job_id) == "prep_in_progress"
    assert not world.lock_file(task_id).exists()


@pytest.mark.parametrize("stop_at", ["record_failed", "reset_stranded_prep", "unlink"])
def test_a_pass_stopped_after_a_step_is_finished_by_the_next_one(world, monkeypatch, stop_at):
    job_id, task_id = world.seed()
    _leftover(world, job_id, task_id)
    owner = watchdog.os if stop_at == "unlink" else watchdog
    real = getattr(owner, stop_at)

    def _then_stop(*args, **kwargs):
        if stop_at != "unlink":
            real(*args, **kwargs)
        raise OSError("stopped here")

    with monkeypatch.context() as patch:
        patch.setattr(owner, stop_at, _then_stop)
        _pass(world)
    assert world.lock_file(task_id).exists()
    assert len(world.events("watchdog_prep_row_error")) == 1

    _pass(world)

    _freed(world, job_id, task_id)


def test_one_broken_row_does_not_stop_the_others(world, monkeypatch):
    first, first_task = world.seed()
    second, second_task = world.seed()
    _leftover(world, first, first_task)
    _leftover(world, second, second_task)
    real = watchdog.reset_stranded_prep

    def _fail_first(conn, job_id, **kwargs):
        if job_id == first:
            raise KeyError("boom")
        return real(conn, job_id, **kwargs)

    monkeypatch.setattr(watchdog, "reset_stranded_prep", _fail_first)

    assert _pass(world) == 1

    assert world.stage(first) == "prep_in_progress"
    assert world.lock_file(first_task).exists()
    _freed(world, second, second_task)


def test_a_prep_killed_alone_is_left_until_its_program_has_ended(world):
    job_id, task_id = world.seed()
    proc = world.start_prep(job_id, task_id, child=True)
    child = world.child_pid(task_id)
    _kill(proc)

    assert _pass(world) == 0
    _untouched(world, job_id, task_id)

    os.kill(child, signal.SIGKILL)
    wait_until(lambda: _pass(world) == 1)
    _freed(world, job_id, task_id)


@pytest.mark.parametrize("child", [False, True])
def test_a_killed_prep_that_nobody_has_collected(world, child):
    """The web app never waits for its preps, so a killed one stays as a zombie that leads its group."""
    job_id, task_id = world.seed()
    proc = world.start_prep(job_id, task_id, child=child)
    proc.send_signal(signal.SIGKILL)
    stat = Path(f"/proc/{proc.pid}/stat")
    wait_until(lambda: stat.read_text().rpartition(")")[2].split()[0] == "Z")

    if child:
        assert _pass(world) == 0
        _untouched(world, job_id, task_id)
        os.kill(world.child_pid(task_id), signal.SIGKILL)

    wait_until(lambda: _pass(world) == 1)
    assert stat.exists()
    _freed(world, job_id, task_id)


def test_a_task_that_failed_by_itself_does_not_reset_its_job(world):
    job_id, task_id = world.seed()
    background_tasks.record_failed(world.db, task_id, "RuntimeError: no result")
    _leftover(world, job_id, task_id)

    assert _pass(world) == 0

    assert world.stage(job_id) == "prep_in_progress"
    assert not world.lock_file(task_id).exists()


def test_a_database_error_in_the_pass_does_not_stop_the_watchdog(world):
    world.db.close()

    assert _pass(world) == 0

    assert len(world.events("watchdog_ended_prep_unproven")) == 1


def test_the_same_group_number_after_a_new_start_does_not_hold_the_job(world, live_group):
    job_id, task_id = world.seed()
    # The live group stands for a number that something else has now.
    _leftover(world, job_id, task_id, pgid=live_group, init_start="0")

    assert _pass(world) == 1

    _freed(world, job_id, task_id)


@pytest.mark.parametrize("unknown", ["boot_id", "init_start"])
def test_a_start_that_cannot_be_told_apart_keeps_the_group_check(world, live_group, unknown):
    job_id, task_id = world.seed()
    _leftover(world, job_id, task_id, pgid=live_group, **{unknown: None})

    assert _pass(world) == 0

    _untouched(world, job_id, task_id)


@pytest.mark.parametrize("unreadable", ["one entry", "the list"])
def test_a_proc_that_cannot_be_read_counts_as_alive(world, monkeypatch, unreadable):
    """The prep is gone and its program lives, but the program's entry cannot be read."""
    job_id, task_id = world.seed()
    proc = world.start_prep(job_id, task_id, child=True)
    child = world.child_pid(task_id)
    _kill(proc)
    real_read, real_iterdir = Path.read_text, Path.iterdir

    def read_text(path, *args, **kwargs):
        if str(path) == f"/proc/{child}/stat":
            raise PermissionError("hidden")
        return real_read(path, *args, **kwargs)

    def iterdir(path):
        if str(path) == "/proc":
            raise OSError("no /proc")
        return real_iterdir(path)

    with monkeypatch.context() as patched:
        if unreadable == "one entry":
            patched.setattr(Path, "read_text", read_text)
        else:
            patched.setattr(Path, "iterdir", iterdir)
        assert _pass(world) == 0

    _untouched(world, job_id, task_id)


def test_a_group_that_exists_but_shows_no_member_counts_as_alive(live_group, monkeypatch):
    """``/proc`` can hide the processes of another user."""
    monkeypatch.setattr(watchdog.Path, "iterdir", lambda _path: iter(()))

    assert watchdog._group_may_be_alive(live_group) is True


def test_a_group_that_is_not_ours_to_signal_counts_as_alive(monkeypatch):
    def refuse(_pgid, _signal):
        raise PermissionError

    monkeypatch.setattr(watchdog.os, "killpg", refuse)

    assert watchdog._group_may_be_alive(999_999_999) is True


def test_a_new_runs_file_with_the_same_number_is_not_deleted(world, monkeypatch):
    job_id, task_id = world.seed()
    path = _leftover(world, job_id, task_id, job_id="another")
    real_settle = watchdog._reap_ended_run

    def settle_then_replace(*args):
        result = real_settle(*args)
        (path.parent / "new").write_text("a new run's file")
        (path.parent / "new").rename(path)
        return result

    monkeypatch.setattr(watchdog, "_reap_ended_run", settle_then_replace)

    assert _pass(world) == 0

    assert path.read_text() == "a new run's file"


def test_a_file_replaced_before_the_lock_was_taken_proves_nothing(world, monkeypatch):
    job_id, task_id = world.seed()
    path = _leftover(world, job_id, task_id)
    real_open = run_lock._open_plain

    def open_then_replace(dir_fd, name):
        fd = real_open(dir_fd, name)
        (path.parent / "new").write_text(path.read_text())
        (path.parent / "new").rename(path)
        return fd

    monkeypatch.setattr(run_lock, "_open_plain", open_then_replace)

    assert _pass(world) == 0

    _untouched(world, job_id, task_id)


def test_an_unreadable_file_goes_after_a_day(world):
    job_id, task_id = world.seed()
    path = _leftover(world, job_id, task_id)
    path.write_text("{")
    old = path.stat().st_mtime - watchdog.UNREADABLE_LOCK_MAX_AGE_SECONDS - 60
    os.utime(path, (old, old))

    assert _pass(world) == 0

    assert not path.exists()
    assert world.stage(job_id) == "prep_in_progress"
    assert world.task(task_id)["status"] == "running"


def test_a_task_of_another_kind_is_not_touched(world):
    job_id, task_id = world.seed(kind="podcast")
    _leftover(world, job_id, task_id)

    assert _pass(world) == 0

    assert world.stage(job_id) == "prep_in_progress"
    assert world.task(task_id)["status"] == "running"


@pytest.mark.parametrize(
    "changed",
    [{"job_id": "another"}, {"started_at": "2020-01-01 00:00:00"}, {"task_id": 4242}],
)
def test_a_leftover_file_of_another_run_resets_nothing(world, changed):
    job_id, task_id = world.seed()
    _leftover(world, job_id, task_id, **changed)

    assert _pass(world) == 0

    assert world.stage(job_id) == "prep_in_progress"
    assert world.task(task_id)["status"] == "running"
    assert not world.lock_file(task_id).exists()


def test_a_file_with_no_task_row_is_deleted(world):
    job_id, task_id = world.seed()
    path = _leftover(world, job_id, task_id)
    world.db.execute("DELETE FROM background_tasks")
    world.db.commit()

    assert _pass(world) == 0

    assert not path.exists()


@pytest.mark.parametrize("in_place", ["link", "folder", "half", "linked_folder"])
def test_anything_but_a_whole_plain_file_resets_nothing(world, tmp_path, in_place):
    job_id, task_id = world.seed()
    real = _leftover(world, job_id, task_id)
    if in_place == "link":
        real.rename(tmp_path / "moved")
        real.symlink_to(tmp_path / "moved")
    elif in_place == "folder":
        real.unlink()
        real.mkdir()
    elif in_place == "half":
        real.write_text(real.read_text()[:20])
    else:
        real.parent.rename(tmp_path / "moved")
        real.parent.symlink_to(tmp_path / "moved")

    assert _pass(world) == 0

    _untouched(world, job_id, task_id)
    assert len(world.events("watchdog_ended_prep_unproven")) == 1


def test_old_temporary_files_go_unless_a_process_holds_them(world):
    folder = run_lock.lock_dir(world.db_path)
    folder.mkdir()
    old, young, held = folder / ".1.aa.tmp", folder / ".2.bb.tmp", folder / ".3.cc.tmp"
    for path in (old, young, held):
        path.write_text("")
    for path in (old, held):
        os.utime(path, (0, 0))
    dir_fd = run_lock.open_lock_dir(world.db_path)
    fd = run_lock.claim_ended(dir_fd, held.name)  # holds it, as a run would
    assert fd is not None
    try:
        _pass(world)
    finally:
        os.close(fd)
        os.close(dir_fd)

    assert sorted(os.listdir(folder)) == [young.name, held.name]


def test_a_run_with_no_lock_stays_under_the_age_limit(world):
    job_id, task_id = world.seed(minutes_ago=30)

    watchdog.main()

    assert world.stage(job_id) == "prep_in_progress"
    assert world.task(task_id)["status"] == "running"


@pytest.mark.parametrize(
    ("stage", "recorded"),
    [("interview", {"claimed_at": None}), ("prep_in_progress", {})],
    ids=["no claim", "another runs claim"],
)
def test_an_ended_interview_run_is_failed_and_moves_no_job(world, stage, recorded):
    """``prep_in_progress``: the run started just after a prep claim, so its file records that claim."""
    job_id, task_id = world.seed(stage=stage, kind="interview_prep")
    _leftover(world, job_id, task_id, **recorded)
    before = dict(world.db.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone())

    assert _pass(world) == 0

    assert dict(world.db.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()) == before
    assert world.task(task_id)["status"] == "failed"
    assert world.task(task_id)["error_message"] == "watchdog: the prep process ended without a result"
    assert not world.lock_file(task_id).exists()
    assert [e["to_stage"] for e in world.events("watchdog_ended_prep")] == [None]


@pytest.mark.parametrize(("minutes", "stopped"), [(90, False), (130, True)])
def test_a_slow_interview_run_is_stopped_before_its_task_is_failed(world, minutes, stopped):
    """A task failed while its run goes on would let a second click pay for the same research (#1585)."""
    job_id, task_id = world.seed(stage="interview", kind="interview_prep", minutes_ago=minutes)
    proc = world.start_interview(job_id, task_id)
    assert world.task(task_id)["pid"] == proc.pid  # written by the run itself: nothing else recorded it here

    assert watchdog.reap_interview_prep(world.db) == int(stopped)

    assert world.group_alive(proc.pid) is not stopped
    assert world.task(task_id)["status"] == ("failed" if stopped else "running")
    assert world.stage(job_id) == "interview"


def test_a_run_that_survives_the_stop_is_logged_and_its_task_failed(world, monkeypatch):
    job_id, task_id = world.seed(stage="interview", kind="interview_prep", minutes_ago=130)
    world.start_interview(job_id, task_id)
    monkeypatch.setattr(watchdog, "_stop_group", lambda _pid, _job_id: False)

    assert watchdog.reap_interview_prep(world.db) == 1

    assert world.task(task_id)["status"] == "failed"
    assert [e["task_id"] for e in world.events("watchdog_interview_prep_unstoppable")] == [task_id]


def test_a_live_interview_run_is_left_alone(world, monkeypatch):
    job_id, task_id = world.seed(stage="interview", kind="interview_prep", minutes_ago=600)
    world.start_interview(job_id, task_id)
    # Even with every other doubt removed, a held lock is left alone.
    monkeypatch.setattr(watchdog, "_group_may_be_alive", lambda _pgid: False)
    monkeypatch.setattr(run_lock, "from_earlier_start", lambda _record: True)

    assert _pass(world) == 0

    assert world.stage(job_id) == "interview"
    assert world.task(task_id)["status"] == "running"
    assert world.lock_file(task_id).exists()
