# ruff: noqa: F811 - the ``world`` fixture is imported and used by name
"""#1523: the background worker that runs the prep queue's passes, and the app that starts it."""

from __future__ import annotations

import asyncio
import sqlite3
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from findajob import actions, prep_queue, restore_lock
from findajob import prep_queue_worker as worker
from findajob.actions import ActionResult, QueuePass
from findajob.web.app import create_app, default_app
from tests.prep_queue_seed import World, connect, world  # noqa: F401  # the fixture is used by name


def _threads() -> list[threading.Thread]:
    return [t for t in threading.enumerate() if t.name == worker.THREAD_NAME and t.is_alive()]


def _until(done: Callable[[], bool], seconds: float = 5.0) -> bool:
    end = time.monotonic() + seconds
    while not done():
        if time.monotonic() > end:
            return False
        time.sleep(0.01)
    return True


@pytest.fixture(autouse=True)
def _stopped() -> Iterator[None]:
    worker.reset_for_tests()
    yield
    worker.reset_for_tests()
    assert _threads() == []


@pytest.fixture()
def passes(monkeypatch: pytest.MonkeyPatch) -> list[tuple[Path, Path]]:
    """Fake passes, each recorded; the thread then waits long enough that only a wake runs another."""
    calls: list[tuple[Path, Path]] = []

    def _run(db_path: Path, base: Path) -> QueuePass:
        calls.append((db_path, base))
        return QueuePass()

    monkeypatch.setattr(worker, "run_once", _run)
    monkeypatch.setattr(worker, "PASS_SECONDS", 30.0)
    monkeypatch.setattr(worker, "FAILED_SECONDS", 30.0)
    return calls


# ── one pass ─────────────────────────────────────────────────────────────────


def test_a_pass_starts_a_waiting_job(world: World) -> None:
    world.waiting("a")

    assert worker.run_once(world.path, world.base).started == ("a",)

    assert world.launched == ["a"]


def test_a_job_waiting_before_a_restart_starts_after_it(world: World) -> None:
    world.waiting("a")
    world.db.close()

    assert worker.run_once(world.path, world.base).started == ("a",)

    world.db = connect(world.path)
    assert world.stage("a") == "prep_in_progress"
    assert world.queue() == {}


def test_a_restore_means_no_database_access_and_no_log_line(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    from findajob import db as dbmod

    world.waiting("a")
    opened: list[object] = []
    monkeypatch.setattr(dbmod, "connect", lambda *a, **_kw: opened.append(a))
    logged: list[str] = []
    monkeypatch.setattr(worker, "log_event", lambda name, **_kw: logged.append(name))

    with restore_lock.restoring(world.base):
        assert worker.run_once(world.path, world.base) == QueuePass()

    assert opened == []
    assert logged == []
    assert world.queue() == {"a": None}


def test_a_restore_cannot_begin_during_a_pass(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    refused: list[bool] = []

    def _pass(_db: sqlite3.Connection) -> QueuePass:
        with pytest.raises(restore_lock.StateBusy), restore_lock.restoring(world.base):
            pass
        refused.append(True)
        return QueuePass()

    monkeypatch.setattr(actions, "start_queued_preps", _pass)

    worker.run_once(world.path, world.base)

    assert refused == [True]
    with restore_lock.restoring(world.base):  # released afterwards
        pass


def test_a_missing_database_is_not_created(tmp_path: Path) -> None:
    path = tmp_path / "data" / "pipeline.db"

    assert worker.run_once(path, tmp_path) == QueuePass()

    assert not path.exists()


def test_an_error_in_a_pass_is_logged_and_reported(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    def _broken(_db: sqlite3.Connection) -> QueuePass:
        raise RuntimeError("boom")

    monkeypatch.setattr(actions, "start_queued_preps", _broken)

    assert worker.run_once(world.path, world.base) == QueuePass(failed=True)

    assert [e["error"] for e in world.events("prep_queue_pass_failed")] == ["RuntimeError: boom"]


# ── a job that left the queue without starting ───────────────────────────────

COULD_NOT_START = (
    "Sr Ops at Acme couldn't start, so findajob took it out of the queue. "
    "Nothing you made was deleted. Open the job to try again."
)
NOTICE = ("prep_failure", "Prep failed: Acme — Sr Ops", COULD_NOT_START)


def test_a_redo_with_no_posting_is_told_once(world: World) -> None:
    world.waiting("a", action="redo")
    world.db.execute("UPDATE jobs SET raw_jd_text=NULL")
    world.db.commit()

    worker.run_once(world.path, world.base)
    worker.run_once(world.path, world.base)

    assert world.notices == [NOTICE]


CANNOT_OPEN = "findajob can't open this job's folder, so it can't tell what a redo would replace. Nothing was changed."
LEFT_QUEUE = " findajob took this job out of the queue."
INTERVIEW_FILES = (
    "findajob can't redo this research because this job also has interview notes, a study guide, flashcards or a "
    "podcast. Nothing was changed."
)
GUIDE = "Tester Study Guide - Acme - Sr Ops - 1.md"


def test_a_queued_redo_refused_for_interview_files_says_so_and_leaves_the_queue(world: World) -> None:
    world.job("a", "briefing_ready", folder="Acme_1")
    world.enqueue("a", "redo")
    (world.base / "companies" / "Acme_1" / GUIDE).write_text("x")

    assert worker.run_once(world.path, world.base).dropped == (("a", "redo_interview_files"),)
    worker.run_once(world.path, world.base)

    assert world.notices == [(*NOTICE[:2], INTERVIEW_FILES + LEFT_QUEUE)]
    assert world.queue() == {} and world.launched == []
    assert world.stage("a") == "briefing_ready"


@pytest.mark.parametrize(
    ("lands", "body"),
    [("Tester Resume - Acme - Sr Ops - 1.md", COULD_NOT_START), (GUIDE, INTERVIEW_FILES + LEFT_QUEUE)],
)
def test_a_handed_back_queued_redo_tells_the_user(
    world: World, monkeypatch: pytest.MonkeyPatch, lands: str, body: str
) -> None:
    """The file lands between the gate's check and its claim, and the claim has already deleted the row."""
    world.job("a", "briefing_ready", folder="Acme_1")
    world.enqueue("a", "redo")
    real_claim = actions.claim_prep_slot

    def _claim(*args, **kwargs) -> str:
        (world.base / "companies" / "Acme_1" / lands).write_text("x")
        return real_claim(*args, **kwargs)

    monkeypatch.setattr(actions, "claim_prep_slot", _claim)

    worker.run_once(world.path, world.base)
    worker.run_once(world.path, world.base)

    assert world.notices == [(*NOTICE[:2], body)]
    assert world.queue() == {} and world.launched == []
    assert world.stage("a") == "briefing_ready"


@pytest.mark.parametrize(
    ("reason", "body"),
    [
        ("redo_unreadable", CANNOT_OPEN + LEFT_QUEUE),
        ("redo_interview_files", INTERVIEW_FILES + LEFT_QUEUE),
        ("redo_changed", COULD_NOT_START),
        (
            "redo_research_no_posting",
            "findajob can't redo this research because the saved job description is missing or too short. "
            "Your research is unchanged. findajob took this job out of the queue.",
        ),
    ],
)
def test_each_refused_redo_is_told_its_reason(
    world: World, monkeypatch: pytest.MonkeyPatch, reason: str, body: str
) -> None:
    world.job("a")
    monkeypatch.setattr(actions, "start_queued_preps", lambda _db: QueuePass(dropped=(("a", reason),)))

    worker.run_once(world.path, world.base)

    assert world.notices == [(*NOTICE[:2], body)]


@pytest.mark.parametrize("asked", [{"research_only": True}, {"agreed": "research"}], ids=["job page", "older pages"])
@pytest.mark.parametrize("change", ["drafts land", "folder goes"])
def test_a_queued_research_redo_never_becomes_a_full_one(world: World, asked: dict[str, object], change: str) -> None:
    world.running("r1", "r2", "r3")
    world.job("a", "materials_drafted", folder="Acme_1")
    folder = world.base / "companies" / "Acme_1"
    assert actions.request_regenerate(world.db, "fp_a", **asked).outcome == "queued"  # type: ignore[arg-type]
    if change == "drafts land":
        (folder / "Tester Resume - Acme - Sr Ops - 1.md").write_bytes(b"my draft \xff")
    else:
        folder = folder.rename(world.base / "elsewhere")
    files = {p.name: p.read_bytes() for p in folder.iterdir()}
    world.finish_all()

    assert worker.run_once(world.path, world.base) == QueuePass(dropped=(("a", "redo_changed"),))
    worker.run_once(world.path, world.base)

    assert {p.name: p.read_bytes() for p in folder.iterdir()} == files
    stored = str(world.base / "companies" / "Acme_1")
    row = world.db.execute("SELECT stage, prep_folder_path FROM jobs WHERE id='a'").fetchone()
    assert tuple(row) == ("materials_drafted", stored)
    assert world.launched == [] and world.queue() == {}
    assert world.notices == [NOTICE]


def test_an_error_before_the_claim_is_told(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    world.waiting("a")

    def _broken(*_a: object, **_kw: object) -> ActionResult:
        raise ValueError("broken job")

    monkeypatch.setattr(actions, "request_prep", _broken)

    assert worker.run_once(world.path, world.base).failed

    assert world.notices == [NOTICE]


@pytest.mark.parametrize("reason", ["already", "wrong_stage", "sent_kept", "not_found"])
def test_any_other_leave_is_not_told(world: World, monkeypatch: pytest.MonkeyPatch, reason: str) -> None:
    world.job("a")
    monkeypatch.setattr(actions, "start_queued_preps", lambda _db: QueuePass(dropped=(("a", reason),)))

    worker.run_once(world.path, world.base)

    assert world.notices == []


def test_taking_a_job_out_is_not_told(world: World) -> None:
    world.waiting("a")
    assert actions.request_leave_prep_queue(world.db, "fp_a").outcome == "done"

    worker.run_once(world.path, world.base)

    assert world.notices == []
    assert prep_queue.rows(world.db) == []


def test_a_failed_launch_gets_only_its_own_notice(world: World) -> None:
    world.waiting("a")
    world.popen_error = OSError("no more processes")

    worker.run_once(world.path, world.base)

    assert len(world.notices) == 1
    assert world.notices[0][2] != COULD_NOT_START


# ── the thread ───────────────────────────────────────────────────────────────


def test_the_started_thread_launches_a_waiting_job(world: World) -> None:
    world.waiting("a")
    worker.start(world.path, world.base)
    try:
        assert _until(lambda: world.launched == ["a"])
    finally:
        worker.reset_for_tests()  # before the fixture closes the database


def test_it_runs_again_by_itself(passes: list, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(worker, "PASS_SECONDS", 0.01)

    worker.start(tmp_path / "x.db", tmp_path)

    assert _until(lambda: len(passes) >= 3)
    assert passes[0] == (tmp_path / "x.db", tmp_path)


def test_a_failing_pass_does_not_end_the_thread(passes: list, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    def _broken(db_path: Path, base: Path) -> QueuePass:
        passes.append((db_path, base))
        raise RuntimeError("boom")

    def _bad_log(_name: str, **_kw: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(worker, "run_once", _broken)
    monkeypatch.setattr(worker, "log_event", _bad_log)
    monkeypatch.setattr(worker, "FAILED_SECONDS", 0.01)

    worker.start(tmp_path / "x.db", tmp_path)

    assert _until(lambda: len(passes) >= 3)
    assert len(_threads()) == 1


def test_a_failed_pass_waits_longer_unless_woken(passes: list, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    def _failed(db_path: Path, base: Path) -> QueuePass:
        passes.append((db_path, base))
        return QueuePass(failed=True)

    monkeypatch.setattr(worker, "run_once", _failed)
    monkeypatch.setattr(worker, "PASS_SECONDS", 0.01)

    worker.start(tmp_path / "x.db", tmp_path)
    assert _until(lambda: len(passes) == 1)
    time.sleep(0.2)
    assert len(passes) == 1

    worker.wake()
    assert _until(lambda: len(passes) == 2)


def test_the_waits_are_five_and_sixty_seconds() -> None:
    assert (worker.PASS_SECONDS, worker.FAILED_SECONDS) == (5.0, 60.0)


def test_starting_twice_gives_one_thread(passes: list, tmp_path: Path) -> None:
    worker.start(tmp_path / "x.db", tmp_path)
    worker.start(tmp_path / "x.db", tmp_path)

    assert len(_threads()) == 1


def test_wake_runs_the_next_pass_now(passes: list, tmp_path: Path) -> None:
    worker.start(tmp_path / "x.db", tmp_path)
    assert _until(lambda: len(passes) == 1)

    worker.wake()

    assert _until(lambda: len(passes) == 2)


def test_a_wake_during_a_pass_asks_for_one_more(passes: list, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    inside, release = threading.Event(), threading.Event()

    def _slow(db_path: Path, base: Path) -> QueuePass:
        passes.append((db_path, base))
        inside.set()
        release.wait(5)
        return QueuePass()

    monkeypatch.setattr(worker, "run_once", _slow)
    worker.start(tmp_path / "x.db", tmp_path)
    assert inside.wait(5)

    worker.wake()
    release.set()

    assert _until(lambda: len(passes) == 2)


def test_stop_waits_for_the_pass_under_way_and_ends_the_thread(
    passes: list, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    inside = threading.Event()
    finished: list[int] = []

    def _slow(_db_path: Path, _base: Path) -> QueuePass:
        inside.set()
        time.sleep(0.2)
        finished.append(1)
        return QueuePass()

    monkeypatch.setattr(worker, "run_once", _slow)
    worker.start(tmp_path / "x.db", tmp_path)
    assert inside.wait(5)

    worker.stop()

    assert finished == [1]
    assert _threads() == []
    worker.wake()
    assert _threads() == []


def test_wake_before_start_does_nothing(passes: list) -> None:
    worker.wake()

    assert _threads() == []
    assert passes == []


def test_wake_replaces_a_dead_thread(passes: list, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    good = worker.run_once

    def _die(_db_path: Path, _base: Path) -> QueuePass:
        raise SystemExit

    monkeypatch.setattr(worker, "run_once", _die)
    worker.start(tmp_path / "x.db", tmp_path)
    assert _until(lambda: _threads() == [])

    monkeypatch.setattr(worker, "run_once", good)
    worker.wake()

    assert _until(lambda: len(passes) == 1)
    assert len(_threads()) == 1


def test_a_thread_that_cannot_start_does_not_raise(
    passes: list, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    real_start = threading.Thread.start
    tries: list[int] = []

    def _flaky(self: threading.Thread) -> None:
        tries.append(1)
        if len(tries) == 1:
            raise RuntimeError("can't start new thread")
        real_start(self)

    logged: list[str] = []
    monkeypatch.setattr(worker, "log_event", lambda name, **_kw: logged.append(name))
    monkeypatch.setattr(threading.Thread, "start", _flaky)

    worker.start(tmp_path / "x.db", tmp_path)
    assert logged == ["prep_queue_thread_failed"]

    worker.wake()
    assert _until(lambda: len(passes) == 1)


def test_an_app_built_by_create_app_has_no_thread_even_after_a_wake(world: World, passes: list) -> None:
    create_app(companies_root=world.base / "companies", db_path=world.path, base_root=world.base)
    worker.wake()

    assert _threads() == []
    assert passes == []


# ── the app: only the factory uvicorn runs starts the worker ──


def _app_env(monkeypatch: pytest.MonkeyPatch, world: World) -> None:
    monkeypatch.setenv("JSP_BASE", str(world.base))
    monkeypatch.setenv("DB_PATH", str(world.path))
    monkeypatch.setenv("COMPANIES_ROOT", str(world.base / "companies"))


def test_default_app_starts_the_worker_and_its_shutdown_ends_the_thread(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    _app_env(monkeypatch, world)

    with TestClient(default_app()):
        assert len(_threads()) == 1

    assert _threads() == []


def test_create_app_neither_starts_nor_stops_the_worker(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []
    monkeypatch.setattr(worker, "start", lambda *a: calls.append("start"))
    monkeypatch.setattr(worker, "stop", lambda *a: calls.append("stop"))

    with TestClient(create_app(companies_root=world.base / "companies", db_path=world.path, base_root=world.base)):
        pass

    assert calls == []


def test_the_shutdown_stops_the_worker_off_the_event_loop(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    on_loop: list[bool] = []

    def stop(timeout: float = 2.0) -> None:
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            on_loop.append(False)
        else:
            on_loop.append(True)

    _app_env(monkeypatch, world)
    monkeypatch.setattr(worker, "start", lambda *a: None)
    monkeypatch.setattr(worker, "stop", stop)

    with TestClient(default_app()):
        assert on_loop == []

    assert on_loop == [False]
