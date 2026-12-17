"""Background worker for the learned re-rank (#1552). Made-up data only."""

from __future__ import annotations

import sqlite3
import threading
import time

import pytest

from findajob import learned_worker, restore_lock
from findajob import scoring_loop as sl
from tests.conftest import init_test_db


@pytest.fixture(autouse=True)
def _idle():
    learned_worker.reset_for_tests()
    yield
    learned_worker.reset_for_tests()


@pytest.fixture
def events(monkeypatch):
    seen = []
    monkeypatch.setattr(learned_worker, "log_event", lambda name, **kw: seen.append((name, kw)))
    return seen


@pytest.fixture
def base(tmp_path, monkeypatch):
    init_test_db(tmp_path / "pipeline.db")
    (tmp_path / "candidate_context").mkdir()
    (tmp_path / "candidate_context" / "profile.md").write_text("Grant writer.\n")
    monkeypatch.setenv("FINDAJOB_LEARNED_ADJUSTMENT", "on")
    return tmp_path


def test_burst_of_requests_runs_at_most_two_passes(tmp_path, monkeypatch):
    calls = []
    first_started = threading.Event()
    release = threading.Event()

    def fake(db_path, base):
        calls.append(db_path)
        if len(calls) == 1:
            first_started.set()
            release.wait(5)

    monkeypatch.setattr(learned_worker, "_run_pass", fake)
    learned_worker.request("db", tmp_path)
    assert first_started.wait(5)
    for _ in range(10):
        learned_worker.request("db", tmp_path)
    release.set()
    assert learned_worker.wait_idle(5)
    assert len(calls) == 2


def test_request_after_pass_runs_again(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(learned_worker, "_run_pass", lambda d, b: calls.append(1))
    learned_worker.request("db", tmp_path)
    assert learned_worker.wait_idle(5)
    learned_worker.request("db", tmp_path)
    assert learned_worker.wait_idle(5)
    assert len(calls) == 2


def test_request_returns_without_waiting(tmp_path, monkeypatch):
    release = threading.Event()
    monkeypatch.setattr(learned_worker, "_run_pass", lambda d, b: release.wait(5))
    start = time.monotonic()
    learned_worker.request("db", tmp_path)
    assert time.monotonic() - start < 0.5
    release.set()
    assert learned_worker.wait_idle(5)


def test_failed_pass_logs_and_worker_survives(tmp_path, monkeypatch, events):
    calls = []

    def fake(db_path, base):
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("boom")

    monkeypatch.setattr(learned_worker, "_run_pass", fake)
    learned_worker.request("db", tmp_path)
    assert learned_worker.wait_idle(5)
    learned_worker.request("db", tmp_path)
    assert learned_worker.wait_idle(5)
    assert len(calls) == 2
    failed = [kw for n, kw in events if n == "learned_recompute_failed"]
    assert failed == [{"at": "web", "error": "RuntimeError: boom"}]


def test_failed_pass_changes_no_score(base, monkeypatch, events):
    db = str(base / "pipeline.db")
    c = sqlite3.connect(db)
    c.execute(
        "INSERT INTO jobs (id, fingerprint, url, title, company, source, stage, score_status, "
        "scored_by, relevance_score, llm_relevance_score) VALUES "
        "(1, 'fp-1', 'https://example.com/1', 'Grant Writer', 'Riverbend Clinic', 'manual', "
        "'scored', 'scored', 'llm', 8, 8)"
    )
    c.commit()
    c.close()

    def fake(conn, **kw):
        conn.execute("UPDATE jobs SET relevance_score=3")
        raise RuntimeError("boom")

    monkeypatch.setattr(sl, "recompute", fake)
    learned_worker.request(db, base)
    assert learned_worker.wait_idle(5)
    check = sqlite3.connect(db)
    try:
        assert check.execute("SELECT relevance_score FROM jobs WHERE id=1").fetchone()[0] == 8
    finally:
        check.close()
    assert any(n == "learned_recompute_failed" for n, _ in events)


def test_restore_lock_defers_then_runs(base, monkeypatch, events):
    monkeypatch.setattr(learned_worker, "RETRY_SECONDS", 0.05)
    calls = []
    monkeypatch.setattr(sl, "recompute", lambda conn, **kw: calls.append(conn))
    db = str(base / "pipeline.db")
    with restore_lock.restoring(base):
        learned_worker.request(db, base)
        assert learned_worker.wait_idle(0.3) is False
        assert calls == []
        assert [n for n, _ in events if n == "learned_recompute_deferred"] == []
        assert events == []
    assert learned_worker.wait_idle(5) is True
    assert len(calls) == 1
    deferred = [kw for n, kw in events if n == "learned_recompute_deferred"]
    assert len(deferred) == 1
    assert deferred[0]["at"] == "web" and int(deferred[0]["retries"]) >= 1


def test_thread_start_failure_is_logged_and_retried(base, monkeypatch, events):
    calls = []
    monkeypatch.setattr(sl, "recompute", lambda conn, **kw: calls.append(1))
    real_start = threading.Thread.start
    state = {"n": 0}

    def flaky(self):
        state["n"] += 1
        if state["n"] == 1:
            raise RuntimeError("can't start new thread")
        return real_start(self)

    learned_worker.reset_for_tests()  # no live worker, so the first request must start one
    monkeypatch.setattr(threading.Thread, "start", flaky)
    db = str(base / "pipeline.db")
    learned_worker.request(db, base)  # must not raise
    failed = [kw for n, kw in events if n == "learned_recompute_failed"]
    assert failed == [{"at": "web", "error": "RuntimeError: can't start new thread"}]
    learned_worker.request(db, base)
    assert learned_worker.wait_idle(5)
    assert len(calls) == 1
    learned_worker.reset_for_tests()
    assert sum(t.name == "learned-recompute" and t.is_alive() for t in threading.enumerate()) <= 1


def test_pass_uses_own_connection_and_closes_it(base, monkeypatch):
    got = []
    monkeypatch.setattr(sl, "recompute", lambda conn, **kw: got.append(conn))
    learned_worker.request(str(base / "pipeline.db"), base)
    assert learned_worker.wait_idle(5)
    assert len(got) == 1
    with pytest.raises(sqlite3.ProgrammingError):
        got[0].execute("SELECT 1")


def test_pass_skips_when_mode_no_longer_on(base, monkeypatch):
    monkeypatch.setenv("FINDAJOB_LEARNED_ADJUSTMENT", "shadow")
    calls = []
    monkeypatch.setattr(sl, "recompute", lambda conn, **kw: calls.append(1))
    learned_worker.request(str(base / "pipeline.db"), base)
    assert learned_worker.wait_idle(5)
    assert calls == []


def test_restore_lock_shared_raises_while_restoring(tmp_path):
    with restore_lock.restoring(tmp_path):
        with pytest.raises(restore_lock.StateBusy):
            with restore_lock.shared(tmp_path):
                pass
    with restore_lock.shared(tmp_path), restore_lock.shared(tmp_path):
        pass


def test_log_failure_on_deferred_path_still_retries(base, monkeypatch):
    monkeypatch.setattr(learned_worker, "RETRY_SECONDS", 0.05)

    def bad_log(name, **kw):
        raise OSError("disk full")

    monkeypatch.setattr(learned_worker, "log_event", bad_log)
    calls = []
    monkeypatch.setattr(sl, "recompute", lambda conn, **kw: calls.append(1))
    with restore_lock.restoring(base):
        learned_worker.request(str(base / "pipeline.db"), base)
        assert learned_worker.wait_idle(0.3) is False
    assert learned_worker.wait_idle(5) is True
    assert len(calls) == 1


def test_log_failure_on_failed_path_worker_survives(tmp_path, monkeypatch):
    def bad_log(name, **kw):
        raise OSError("disk full")

    monkeypatch.setattr(learned_worker, "log_event", bad_log)
    calls = []

    def fake(db_path, base):
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("boom")

    monkeypatch.setattr(learned_worker, "_run_pass", fake)
    learned_worker.request("db", tmp_path)
    assert learned_worker.wait_idle(5)
    learned_worker.request("db", tmp_path)
    assert learned_worker.wait_idle(5)
    assert len(calls) == 2
