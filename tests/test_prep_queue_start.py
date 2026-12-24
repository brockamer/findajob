# ruff: noqa: F811 - the ``world`` fixture is imported and used by name
"""#1523: one pass over the prep queue starts the jobs in line, in order, and settles each outcome.

The holds and the start click are in ``test_prep_queue_holds.py``.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from findajob import actions, prep_queue
from findajob.actions import ActionResult, QueuePass, start_queued_preps
from findajob.llm import free_mode
from findajob.prep.failure_words import _drafts_failed_body, _redo_failed_body, _research_failed_body
from tests.prep_queue_seed import World, connect, world  # noqa: F401  # the fixture is used by name

RESEARCH_FAILED = _research_failed_body("subprocess_failed")
DRAFTS_FAILED = _drafts_failed_body("subprocess_failed")
LOCKED = "database is locked"
DRAFT = "Tester Resume - Acme - Sr Ops - 1.md"
GUIDE = "Tester Study Guide - Acme - Sr Ops - 1.md"


def _failed_notice(body: str) -> tuple[str, str, str]:
    return ("prep_failure", "Prep failed: Acme — Sr Ops", body)


# ── order and slots ──────────────────────────────────────────────────────────


def test_an_empty_line_asks_nothing(world: World) -> None:
    world.waiting("held", hold="budget")
    world.credit(True)

    assert start_queued_preps(world.db) == QueuePass()

    assert world.credit_checks == 0
    assert world.queue() == {"held": "budget"}


def test_one_free_slot_starts_only_the_first(world: World) -> None:
    world.running("r1", "r2")
    world.waiting("a", "b", "c")

    assert start_queued_preps(world.db) == QueuePass(started=("a",))

    assert world.launched == ["a"]
    assert world.queue() == {"b": None, "c": None}


def test_three_free_slots_start_three_in_order(world: World) -> None:
    world.waiting("d", "b", "c", "a")

    assert start_queued_preps(world.db).started == ("d", "b", "c")

    assert world.launched == ["d", "b", "c"]
    assert world.queue() == {"a": None}


def test_a_full_cap_starts_and_removes_nothing(world: World) -> None:
    world.running("r1", "r2", "r3")
    world.waiting("a", "b")

    assert start_queued_preps(world.db) == QueuePass()

    assert world.launched == []
    assert world.queue() == {"a": None, "b": None}


def test_a_freed_slot_is_filled_by_the_next_pass(world: World) -> None:
    world.running("r1", "r2", "r3")
    world.waiting("a")
    start_queued_preps(world.db)
    world.finish_all()

    assert start_queued_preps(world.db).started == ("a",)
    assert start_queued_preps(world.db) == QueuePass()
    assert world.launched == ["a"]


@pytest.mark.parametrize("action", ["research", "write", "redo", "bring_back"])
def test_each_action_goes_through_its_own_gate(world: World, action: str) -> None:
    world.waiting("a", action=action)

    assert start_queued_preps(world.db).started == ("a",)

    assert world.stage("a") == "prep_in_progress"
    kind = world.db.execute("SELECT kind FROM background_tasks").fetchone()[0]
    assert kind == ("prep_phase_b" if action == "write" else "prep")


def test_an_open_transaction_is_refused(world: World) -> None:
    world.waiting("a")
    world.db.execute("UPDATE jobs SET apply_flag=1")
    with pytest.raises(RuntimeError):
        start_queued_preps(world.db)


# ── the D6 table ─────────────────────────────────────────────────────────────


def test_budget_used_up_by_the_first_start_holds_the_rest(world: World) -> None:
    world.budget(10)
    world.cost_per_launch = 10
    world.waiting("a", "b", "c")

    assert start_queued_preps(world.db).started == ("a",)

    assert world.launched == ["a"]
    assert world.queue() == {"b": "budget", "c": "budget"}


def test_credit_used_up_at_a_gate_holds_the_rest(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    """The first check knew nothing; the gate's own refusal is what finds out."""
    world.waiting("a", "b")
    answers = iter([False, True])
    monkeypatch.setattr(free_mode, "credit_used_up", lambda _kinds: next(answers))
    monkeypatch.setattr(free_mode, "launch_refusal", lambda _kind: free_mode.D6_SENTENCE)

    assert start_queued_preps(world.db) == QueuePass()

    assert world.queue() == {"a": "credit", "b": "credit"}


def test_the_daily_free_limit_keeps_the_row_and_starts_it_afterwards(world: World) -> None:
    world.free_mode(free_mode.KIND_ROLES["prep"])
    free_mode.record_pause(datetime.now(UTC) + timedelta(hours=3), "job_scorer")
    world.waiting("a", "b")

    assert start_queued_preps(world.db) == QueuePass()
    assert world.queue() == {"a": None, "b": None}

    free_mode.clear_pause()
    assert start_queued_preps(world.db).started == ("a", "b")


def test_the_daily_free_limit_passes_over_only_that_kind(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    asked: list[str] = []

    def _refusal(kind: str) -> str | None:
        asked.append(kind)
        return "The free limit is used up for today." if kind == "prep" else None

    monkeypatch.setattr(free_mode, "launch_refusal", _refusal)
    world.waiting("a", "b")
    world.waiting("w", action="write")

    assert start_queued_preps(world.db).started == ("w",)

    assert asked == ["prep", "prep_phase_b"]
    assert world.queue() == {"a": None, "b": None}


def test_a_job_with_a_running_prep_keeps_its_row(world: World) -> None:
    world.waiting("a", "b", action="write")
    world.task("a", "running")

    assert start_queued_preps(world.db).started == ("b",)

    assert world.queue() == {"a": None}


def _hold(w: World) -> None:
    w.db.execute("UPDATE prep_queue SET hold_reason='budget' WHERE job_id='a'")
    w.db.commit()


def _take_out(w: World) -> None:
    prep_queue.remove(w.db, "a")


def _replace(w: World) -> None:
    prep_queue.remove(w.db, "a")
    w.enqueue("a", "redo")


@pytest.mark.parametrize(
    ("spoil", "left"),
    [(_hold, {"a": "budget"}), (_take_out, {}), (_replace, {"a": None})],
    ids=["held", "removed", "replaced"],
)
def test_a_row_that_changed_since_the_read_starts_nothing_and_the_next_goes_on(
    world: World, monkeypatch: pytest.MonkeyPatch, spoil: Callable[[World], None], left: dict[str, str | None]
) -> None:
    world.waiting("a", "b")
    real_claim = actions.claim_prep_slot

    def _claim(db: sqlite3.Connection, job_id: str, **kw) -> str:
        if job_id == "a":
            spoil(world)
        return real_claim(db, job_id, **kw)

    monkeypatch.setattr(actions, "claim_prep_slot", _claim)

    assert start_queued_preps(world.db) == QueuePass(started=("b",))

    assert world.queue() == left
    assert world.stage("a") == "scored"


def _already(w: World) -> None:
    w.db.execute("UPDATE jobs SET stage='prep_in_progress' WHERE id='a'")


def _wrong_stage(w: World) -> None:
    w.db.execute("UPDATE jobs SET stage='applied' WHERE id='a'")


def _sent_kept(w: World) -> None:
    folder = w.base / "companies" / "Acme_sent"
    folder.mkdir()
    (folder / "Resume.applied-2026-05-13.md").write_text("sent")
    w.db.execute("UPDATE jobs SET prep_folder_path=? WHERE id='a'", (str(folder),))


def _no_posting(w: World) -> None:
    w.db.execute("UPDATE jobs SET raw_jd_text=NULL WHERE id='a'")


def _research_folder(w: World, *names: str) -> None:
    folder = w.base / "companies" / "Acme_research"
    folder.mkdir()
    for name in ("briefing.md", *names):
        (folder / name).write_text("x")
    w.db.execute("UPDATE jobs SET prep_folder_path=? WHERE id='a'", (str(folder),))


def _research_no_posting(w: World) -> None:
    _research_folder(w)
    _no_posting(w)


def _interview_files(w: World) -> None:
    _research_folder(w, GUIDE)


def _unreadable(w: World) -> None:
    """A file where the folder should be: it cannot be listed, for root either."""
    path = w.base / "companies" / "Acme_file"
    path.write_text("x")
    w.db.execute("UPDATE jobs SET prep_folder_path=? WHERE id='a'", (str(path),))


def _not_found(w: World) -> None:
    w.db.execute("DELETE FROM jobs WHERE id='a'")


@pytest.mark.parametrize(
    ("reason", "spoil"),
    [
        ("already", _already),
        ("wrong_stage", _wrong_stage),
        ("sent_kept", _sent_kept),
        ("redo_no_posting", _no_posting),
        ("redo_research_no_posting", _research_no_posting),
        ("redo_interview_files", _interview_files),
        ("redo_unreadable", _unreadable),
        ("not_found", _not_found),
    ],
)
def test_a_job_that_can_no_longer_start_leaves_and_the_next_goes_on(
    world: World, reason: str, spoil: Callable[[World], None]
) -> None:
    world.drop_trigger()  # the trigger would remove the row of a moved job by itself
    world.waiting("a", action="redo")
    world.waiting("b")
    spoil(world)
    world.db.commit()

    assert start_queued_preps(world.db) == QueuePass(started=("b",), dropped=(("a", reason),))

    assert world.launched == ["b"]
    assert world.queue() == {}
    dropped = [(e["job_id"], e["action"], e["reason"]) for e in world.events("prep_queue_dropped")]
    assert dropped == [("a", "redo", reason)]
    assert world.notices == []


def test_a_stale_refusal_leaves_the_row_the_user_queued_instead(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    world.waiting("a", action="redo")
    old = world.queue_id("a")

    def _refuse(_db: sqlite3.Connection, _fp: str, **_kw: object) -> ActionResult:
        prep_queue.remove(world.db, "a")
        world.enqueue("a", "write")
        return ActionResult("redo_no_posting")

    monkeypatch.setattr(actions, "request_regenerate", _refuse)

    assert start_queued_preps(world.db) == QueuePass()

    assert world.queue_id("a") != old
    assert world.events("prep_queue_dropped") == []


# ── waiting after pauses and failures ────────────────────────────────────────


def test_a_recent_pause_waits(world: World) -> None:
    world.job("x")
    world.task("x", "paused")
    world.waiting("a")

    assert start_queued_preps(world.db) == QueuePass()
    assert world.queue() == {"a": None}

    world.forget_tasks()
    assert start_queued_preps(world.db).started == ("a",)


def test_two_recent_failures_wait(world: World) -> None:
    world.job("x")
    world.task("x", "failed", minutes_ago=5)
    world.task("x", "failed", minutes_ago=1, kind="prep_phase_b")
    world.waiting("a")

    assert start_queued_preps(world.db) == QueuePass()

    world.forget_tasks()
    assert start_queued_preps(world.db).started == ("a",)


@pytest.mark.parametrize(
    "tasks",
    [
        [("failed", 1, "prep")],
        [("failed", 20, "prep"), ("failed", 1, "prep")],
        [("failed", 5, "prep"), ("succeeded", 3, "prep"), ("failed", 1, "prep")],
        [("failed", 5, "interview_prep"), ("failed", 1, "prep")],
        [("paused", 1, "interview_prep")],
    ],
    ids=["one", "one old", "a success between", "another kind failed", "another kind paused"],
)
def test_one_failure_does_not_stop_the_line(world: World, tasks: list[tuple[str, float, str]]) -> None:
    world.job("x")
    for status, minutes_ago, kind in tasks:
        world.task("x", status, minutes_ago=minutes_ago, kind=kind)
    world.waiting("a")

    assert start_queued_preps(world.db).started == ("a",)


# ── exceptions ───────────────────────────────────────────────────────────────


def test_a_launch_failure_stops_the_pass(world: World) -> None:
    world.waiting("a", "b")
    world.popen_error = OSError("no more processes")

    assert start_queued_preps(world.db) == QueuePass(failed=True)

    assert world.notices == [_failed_notice(RESEARCH_FAILED)]
    assert world.stage("a") == "scored"
    assert world.queue() == {"b": None}
    assert len(world.events("prep_queue_start_failed")) == 1

    world.popen_error = None
    assert start_queued_preps(world.db).started == ("b",)


def test_a_failed_launch_of_the_drafts_gets_the_drafts_text(world: World) -> None:
    world.waiting("a", action="write")
    world.popen_error = OSError("no more processes")

    start_queued_preps(world.db)

    assert world.stage("a") == "briefing_ready"
    assert world.notices == [_failed_notice(DRAFTS_FAILED)]


def test_an_error_before_the_claim_removes_that_row(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    world.waiting("a", "b")
    real_prep = actions.request_prep

    def _broken(db: sqlite3.Connection, fp: str, **kw) -> ActionResult:
        if fp == "fp_a":
            raise ValueError("broken job")
        return real_prep(db, fp, **kw)

    monkeypatch.setattr(actions, "request_prep", _broken)

    assert start_queued_preps(world.db) == QueuePass(dropped=(("a", "error"),), failed=True)

    assert world.queue() == {"b": None}
    assert world.stage("a") == "scored"
    assert [e["reason"] for e in world.events("prep_queue_dropped")] == ["error"]
    assert world.notices == []
    assert start_queued_preps(world.db).started == ("b",)


def test_an_error_while_the_user_takes_the_job_out_sends_nothing(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    world.waiting("a")

    def _broken(_db: sqlite3.Connection, _fp: str, **_kw: object) -> ActionResult:
        prep_queue.remove(world.db, "a")
        raise ValueError("broken job")

    monkeypatch.setattr(actions, "request_prep", _broken)

    assert start_queued_preps(world.db) == QueuePass(failed=True)

    assert world.notices == []
    assert world.stage("a") == "scored"


def test_a_locked_database_keeps_the_row(world: World) -> None:
    world.waiting("a", "b")
    world.warm_credit()
    world.db.execute("PRAGMA busy_timeout = 0")
    other = connect(world.path)
    other.execute("BEGIN IMMEDIATE")
    try:
        assert start_queued_preps(world.db) == QueuePass()
    finally:
        other.rollback()
        other.close()

    assert not world.db.in_transaction
    assert world.notices == []
    assert world.queue() == {"a": None, "b": None}
    assert world.events("prep_queue_start_failed") == []
    assert start_queued_preps(world.db).started == ("a", "b")


def test_a_lock_that_has_passed_keeps_the_row_too(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    """The database can be written again by the time the error is settled, and a lock is still no reason to drop."""
    world.waiting("a")
    real_prep = actions.request_prep

    def _locked(*_a: object, **_kw: object) -> ActionResult:
        raise sqlite3.OperationalError(LOCKED)

    monkeypatch.setattr(actions, "request_prep", _locked)
    assert start_queued_preps(world.db) == QueuePass()
    assert world.queue() == {"a": None}

    monkeypatch.setattr(actions, "request_prep", real_prep)
    assert start_queued_preps(world.db).started == ("a",)


@pytest.mark.parametrize("folder", [None, "Acme_1"])
def test_a_lock_after_the_claim_resets_the_job_and_says_so(
    world: World, monkeypatch: pytest.MonkeyPatch, folder: str | None
) -> None:
    """The row went with the claim, so the next pass could not try again."""
    world.job("a", "waitlisted", folder=folder)
    world.enqueue("a", "bring_back")
    world.waiting("b")
    real_start = actions.record_start

    def _locked(*_a: object, **_kw: object) -> int:
        raise sqlite3.OperationalError(LOCKED)

    monkeypatch.setattr(actions, "record_start", _locked)

    assert start_queued_preps(world.db) == QueuePass()

    assert world.stage("a") == ("briefing_ready" if folder else "scored")
    assert world.notices == [_failed_notice(DRAFTS_FAILED if folder else RESEARCH_FAILED)]
    assert world.queue() == {"b": None}
    monkeypatch.setattr(actions, "record_start", real_start)
    assert start_queued_preps(world.db).started == ("b",)


def test_a_redo_whose_folder_cannot_be_deleted_is_reset(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    world.job("a", "materials_drafted", folder="Acme_1")
    (world.base / "companies" / "Acme_1" / DRAFT).write_text("draft")
    world.enqueue("a", "redo")

    def _denied(_path: str) -> None:
        raise PermissionError("not yours")

    monkeypatch.setattr(actions.shutil, "rmtree", _denied)

    assert start_queued_preps(world.db) == QueuePass(failed=True)

    assert world.launched == []
    assert world.stage("a") == "briefing_ready"
    assert (world.base / "companies" / "Acme_1").is_dir()
    assert world.notices == [_failed_notice(DRAFTS_FAILED)]


def test_an_unwritable_log_stops_no_start(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    world.waiting("a", "b")
    world.job("c", "materials_drafted", folder="Acme_1")
    world.enqueue("c", "redo")
    world.unwritable_log(monkeypatch)

    assert start_queued_preps(world.db) == QueuePass(started=("a", "b", "c"))

    assert world.launched == ["a", "b", "c"]
    assert world.notices == []


def test_an_error_after_the_claim_that_repeats_makes_the_line_wait(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No task row was written, so without one the failures would not count and the line would empty."""
    world.waiting("a", "b")
    world.job("c", "materials_drafted", folder="Acme_1")
    world.enqueue("c", "redo")
    world.unwritable_log(monkeypatch)

    def _broken(*_a: object, **_kw: object) -> int:
        raise ValueError("cannot launch")

    monkeypatch.setattr(actions, "record_start", _broken)

    for _ in range(5):
        start_queued_preps(world.db)

    assert world.queue() == {"c": None}
    assert (world.base / "companies" / "Acme_1").is_dir()
    assert [world.stage(j) for j in ("a", "b", "c")] == ["scored", "scored", "materials_drafted"]
    tasks = world.db.execute("SELECT job_id, kind, status FROM background_tasks ORDER BY id").fetchall()
    assert [tuple(t) for t in tasks] == [("a", "prep", "failed"), ("b", "prep", "failed")]
    assert world.notices == [_failed_notice(RESEARCH_FAILED)] * 2


def test_a_click_right_after_the_reset_keeps_the_newest_task(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    """A failed row written after it would make ``prep_run_guard`` throw away the new run's paid result."""
    world.waiting("a")
    real_start, real_reset = actions.record_start, actions.reset_stranded_prep

    def _broken(*_a: object, **_kw: object) -> int:
        raise ValueError("cannot launch")

    def _reset_then_click(*a, **kw) -> str | None:
        stage = real_reset(*a, **kw)
        monkeypatch.setattr(actions, "record_start", real_start)
        assert actions.request_prep(world.db, "fp_a").outcome == "done"
        return stage

    monkeypatch.setattr(actions, "record_start", _broken)
    monkeypatch.setattr(actions, "reset_stranded_prep", _reset_then_click)

    start_queued_preps(world.db)

    tasks = world.db.execute("SELECT status FROM background_tasks WHERE job_id='a' ORDER BY id").fetchall()
    assert [t[0] for t in tasks] == ["failed", "running"]
    assert world.launched == ["a"]
    assert world.stage("a") == "prep_in_progress"


def test_a_failed_launch_whose_task_cannot_be_closed_is_settled(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    world.waiting("a")
    world.popen_error = OSError("no more processes")
    real_failed = actions.record_failed
    tries: list[int] = []

    def _locked_once(*a, **kw) -> bool:
        tries.append(1)
        if len(tries) == 1:
            raise sqlite3.OperationalError(LOCKED)
        return real_failed(*a, **kw)

    monkeypatch.setattr(actions, "record_failed", _locked_once)

    assert start_queued_preps(world.db) == QueuePass(failed=True)

    assert world.stage("a") == "scored"
    assert [r[0] for r in world.db.execute("SELECT status FROM background_tasks")] == ["failed"]
    assert world.notices == [_failed_notice(RESEARCH_FAILED)]


def test_a_direct_launch_failure_keeps_its_own_error_when_the_task_cannot_be_closed(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.job("a")
    world.popen_error = OSError("no more processes")

    def _locked(*_a: object, **_kw: object) -> bool:
        raise sqlite3.OperationalError(LOCKED)

    monkeypatch.setattr(actions, "record_failed", _locked)

    with pytest.raises(OSError, match="no more processes"):
        actions.request_prep(world.db, "fp_a")

    assert world.stage("a") == "scored"


def test_a_locked_pid_backfill_leaves_no_open_transaction(world: World) -> None:
    """The next row's gate would otherwise start inside it."""

    class _LockedBackfill:
        def __init__(self, db: sqlite3.Connection) -> None:
            self._db = db

        def execute(self, sql: str, *params):
            if sql.startswith("UPDATE background_tasks SET pid"):
                self._db.execute("UPDATE jobs SET apply_flag=apply_flag")  # opens a transaction, as the real one did
                raise sqlite3.OperationalError(LOCKED)
            return self._db.execute(sql, *params)

        def __getattr__(self, name: str):
            return getattr(self._db, name)

    world.job("a")

    assert actions.request_prep(_LockedBackfill(world.db), "fp_a").outcome == "done"  # type: ignore[arg-type]

    assert not world.db.in_transaction


def test_a_reset_that_fails_is_left_to_the_watchdog(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    world.waiting("a")

    def _locked(*_a: object, **_kw: object) -> int:
        raise sqlite3.OperationalError(LOCKED)

    monkeypatch.setattr(actions, "record_start", _locked)
    monkeypatch.setattr(actions, "reset_stranded_prep", _locked)

    start_queued_preps(world.db)

    assert world.stage("a") == "prep_in_progress"
    assert world.notices == []
    assert [e["job_id"] for e in world.events("prep_reset_failed")] == ["a"]


def test_an_error_after_the_launch_leaves_the_run_alone(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    world.waiting("a")
    real_launch = actions._launch_prep_subprocess

    def _launch(*a, **kw) -> int:
        real_launch(*a, **kw)
        raise OSError("log file is not writable")

    monkeypatch.setattr(actions, "_launch_prep_subprocess", _launch)

    assert start_queued_preps(world.db) == QueuePass(started=("a",), failed=True)

    assert world.stage("a") == "prep_in_progress"
    assert world.launched == ["a"]
    assert world.notices == []


def test_an_error_outside_a_gate_removes_no_row(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    world.waiting("a")

    def _broken(_db: sqlite3.Connection) -> None:
        raise PermissionError("budget file")

    monkeypatch.setattr("findajob.spend_ceiling.check_launch_gate", _broken)

    assert start_queued_preps(world.db) == QueuePass(failed=True)

    assert world.launched == []
    assert world.queue() == {"a": None}
    assert len(world.events("prep_queue_start_failed")) == 1


def test_an_unwritable_log_does_not_lose_the_line(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    world.waiting("a", action="redo")
    world.waiting("b")
    _no_posting(world)
    world.db.commit()
    real_log = actions.log_event

    def _log(event: str, **kw: object) -> None:
        if event == "prep_queue_dropped":
            raise OSError("disk full")
        real_log(event, **kw)

    monkeypatch.setattr(actions, "log_event", _log)

    assert start_queued_preps(world.db) == QueuePass(started=("b",), dropped=(("a", "redo_no_posting"),))


# ── a queued Redo on a job without drafts (#1584) ────────────────────────────


def _redo_waits(w: World, stage: str = "briefing_ready") -> str:
    """A job with research only and its Redo in line. Returns its folder."""
    w.job("a", stage, folder="Acme_1")
    w.enqueue("a", "redo")
    return str(w.base / "companies" / "Acme_1")


def _path(w: World) -> str | None:
    return w.db.execute("SELECT prep_folder_path FROM jobs WHERE id='a'").fetchone()[0]


@pytest.mark.parametrize("stage", ["scored", "briefing_ready", "materials_drafted"])
def test_a_queued_redo_without_drafts_does_research_only(world: World, stage: str) -> None:
    folder = _redo_waits(world, stage)

    assert start_queued_preps(world.db) == QueuePass(started=("a",))

    assert actions.research_redo_origin(world.db, "a") == stage
    assert _path(world) == folder
    assert (world.base / "companies" / "Acme_1").is_dir()


@pytest.mark.parametrize(
    ("lands", "reason"),
    [(DRAFT, "redo_changed"), (GUIDE, "redo_interview_files"), ("Resume.applied-2026-05-13.md", "sent_kept")],
)
@pytest.mark.parametrize("trigger", [True, False])
def test_a_queued_redo_that_hands_its_claim_back_is_reported_once(
    world: World, monkeypatch: pytest.MonkeyPatch, lands: str, reason: str, trigger: bool
) -> None:
    """The claim deleted the row, so the row alone no longer says that the job left the line."""
    if not trigger:
        world.drop_trigger()
    folder = _redo_waits(world)
    world.waiting("b")
    real_claim = actions.claim_prep_slot

    def _claim(db: sqlite3.Connection, job_id: str, **kw) -> str:
        if job_id == "a":
            (world.base / "companies" / "Acme_1" / lands).write_text("x")
        return real_claim(db, job_id, **kw)

    monkeypatch.setattr(actions, "claim_prep_slot", _claim)

    assert start_queued_preps(world.db) == QueuePass(started=("b",), dropped=(("a", reason),))

    assert (world.stage("a"), _path(world)) == ("briefing_ready", folder)
    assert world.launched == ["b"]
    assert world.queue() == {}
    assert start_queued_preps(world.db) == QueuePass()


def _bytes(folder: Path) -> dict[str, bytes]:
    return {p.name: p.read_bytes() for p in folder.iterdir()}


def _agreed_in_the_row(w: World, value: object) -> None:
    """What ``prep_queue.add`` cannot write, with the column's CHECK off."""
    w.db.execute("PRAGMA ignore_check_constraints = ON")
    w.db.execute("UPDATE prep_queue SET agreed=? WHERE job_id='a'", (value,))
    w.db.commit()
    w.db.execute("PRAGMA ignore_check_constraints = OFF")


@pytest.mark.parametrize("agreed", ["all", None], ids=["agreed", "queued before the update"])
def test_a_row_queued_as_a_full_redo_still_runs_as_one(world: World, agreed: str | None) -> None:
    folder = Path(_redo_waits(world, "materials_drafted"))
    (folder / DRAFT).write_text("draft")
    _agreed_in_the_row(world, agreed)

    assert start_queued_preps(world.db) == QueuePass(started=("a",))

    assert not folder.exists() and _path(world) is None
    assert actions.research_redo_origin(world.db, "a") is None


@pytest.mark.parametrize("value", ["research", "RESEARCH", "", "yes", b"all", 0])
def test_a_row_that_does_not_say_all_deletes_no_drafts(world: World, value: object) -> None:
    """``research``, and any value this version does not know."""
    folder = Path(_redo_waits(world, "materials_drafted"))
    (folder / DRAFT).write_bytes(b"draft \xff")
    _agreed_in_the_row(world, value)
    files = _bytes(folder)

    assert start_queued_preps(world.db) == QueuePass(dropped=(("a", "redo_changed"),))

    assert _bytes(folder) == files
    assert (world.stage("a"), _path(world)) == ("materials_drafted", str(folder))
    assert world.launched == [] and world.queue() == {}


@pytest.mark.parametrize("stage", ["scored", "briefing_ready", "materials_drafted"])
@pytest.mark.parametrize("fails", ["launch", "before the launch"])
def test_a_failed_queued_redo_does_not_speak_of_drafts(
    world: World, monkeypatch: pytest.MonkeyPatch, stage: str, fails: str
) -> None:
    folder = _redo_waits(world, stage)
    if fails == "launch":
        world.popen_error = OSError("no more processes")
    else:

        def _broken(*_a: object, **_kw: object) -> int:
            raise ValueError("cannot launch")

        monkeypatch.setattr(actions, "record_start", _broken)

    assert start_queued_preps(world.db) == QueuePass(failed=True)

    assert (world.stage("a"), _path(world)) == (stage, folder)
    assert world.notices == [_failed_notice(_redo_failed_body("subprocess_failed", "offered"))]
    assert "drafts" not in world.notices[0][2]


# ── a Redo while something is written into the folder it deletes ─────────────

FOLDER_KINDS = ["podcast", "study_guide", "flashcards", "interview_prep"]


def _files(w: World) -> list[str]:
    return sorted(p.name for p in (w.base / "companies" / "a").glob("*"))


@pytest.mark.parametrize("kind", FOLDER_KINDS)
def test_a_redo_waits_while_something_is_made_for_the_job(world: World, kind: str) -> None:
    world.job("a", "materials_drafted", folder="a")
    world.enqueue("a", "redo")
    world.task("a", "running", kind=kind)
    before = _files(world)

    assert start_queued_preps(world.db) == QueuePass()
    assert actions.request_regenerate(world.db, "fp_a").outcome == "prep_running"
    assert (world.launched, world.queue(), _files(world)) == ([], {"a": None}, before)

    world.finish_all()
    assert start_queued_preps(world.db).started == ("a",)


def test_a_redo_is_not_queued_when_a_podcast_starts_after_the_gate(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Another job is in line, so the click would queue: only the insert's own check can see the podcast."""
    world.job("first", "scored")
    world.enqueue("first", "research")
    world.job("a", "materials_drafted", folder="a")

    def _starts_now(_db: sqlite3.Connection) -> None:
        world.task("a", "running", kind="podcast")

    monkeypatch.setattr(actions, "_spend_refusal", _starts_now)

    assert actions.request_regenerate(world.db, "fp_a").outcome == "prep_running"
    assert world.queue() == {"first": None}


def test_another_jobs_podcast_does_not_stop_a_redo(world: World) -> None:
    world.job("a", "materials_drafted", folder="a")
    world.job("b", "interview")
    world.task("b", "running", kind="podcast")

    assert actions.request_regenerate(world.db, "fp_a").outcome == "done"


def test_a_podcast_that_starts_after_the_gate_stops_the_claim(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    """The gate saw nothing running; only the claim's own check can."""
    world.job("a", "materials_drafted", folder="a")
    before = _files(world)

    def _starts_now(_db: sqlite3.Connection) -> None:
        world.task("a", "running", kind="podcast")

    monkeypatch.setattr(actions, "_spend_refusal", _starts_now)

    assert actions.request_regenerate(world.db, "fp_a").outcome == "prep_running"
    assert (world.launched, world.stage("a"), _files(world)) == ([], "materials_drafted", before)
