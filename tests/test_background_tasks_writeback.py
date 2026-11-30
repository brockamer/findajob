"""#554 — Subprocess writeback contract test (audit 4 §2 contract #6).

The M6 contract: a launcher inserts a ``background_tasks`` row with
``status='running'`` *before* spawning the subprocess. The subprocess
reads ``FINDAJOB_BG_TASK_ID`` from env and writes back
``status='succeeded'`` / ``'failed'`` on exit via
:func:`findajob.background_tasks.writeback_subprocess`. SIGKILL paths
leave the row at ``running`` — watchdog reaps via per-kind timeout.

These tests exercise the contract end-to-end:

1. **Clean exit** → row transitions ``running`` → ``succeeded``.
2. **Unhandled exception** → row transitions ``running`` → ``failed``
   with the exception class+message in ``error_message``.
3. **Missing env var** (manual CLI invocation) → no row writeback;
   any pre-existing row is untouched.
4. **Already-finished row** (race scenario: watchdog reaped before
   the subprocess could write back) → row stays at terminal state;
   late writeback is a no-op.

The launcher-side contract (insert before Popen, mark failed on Popen
error) is exercised in route-level tests for board_actions and
speculative.
"""

from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

import pytest

from findajob.background_tasks import (
    PAUSED_EXIT_CODE,
    TASK_ID_ENV_VAR,
    fetch_by_id,
    is_pause,
    pause_message,
    record_failed,
    record_paused,
    record_start,
    record_succeeded,
    writeback_subprocess,
    writeback_sync,
)
from findajob.db.migrate import apply_pending
from findajob.llm import free_mode
from findajob.llm.openrouter import FreeModelsPaused


@pytest.fixture
def db_path(tmp_path: Path) -> Path:
    """Build a tmp pipeline.db via the production migration runner."""
    path = tmp_path / "writeback.db"
    conn = sqlite3.connect(str(path))
    apply_pending(conn)
    conn.close()
    return path


def _open(db_path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(db_path))
    return conn


def test_writeback_clean_exit_marks_succeeded(db_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The orchestrator pattern: ``with writeback_subprocess(DB_PATH): ...``
    on normal completion → ``status='succeeded'`` + ``finished_at`` set."""
    conn = _open(db_path)
    task_id = record_start(conn, job_id="job-clean", kind="prep")
    conn.close()

    monkeypatch.setenv(TASK_ID_ENV_VAR, str(task_id))

    with writeback_subprocess(str(db_path)):
        # Simulate orchestrator work — no exception.
        pass

    conn = _open(db_path)
    row = fetch_by_id(conn, task_id)
    conn.close()
    assert row is not None
    assert row["status"] == "succeeded"
    assert row["finished_at"] is not None


def test_writeback_unhandled_exception_marks_failed(db_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """An unhandled exception inside the ``with`` block → ``status='failed'``
    with ``f"{type(exc).__name__}: {exc}"`` in error_message; the
    exception still propagates so the subprocess exit code is preserved."""
    conn = _open(db_path)
    task_id = record_start(conn, job_id="job-crash", kind="prep")
    conn.close()

    monkeypatch.setenv(TASK_ID_ENV_VAR, str(task_id))

    class _Boom(RuntimeError):
        pass

    with pytest.raises(_Boom):
        with writeback_subprocess(str(db_path)):
            raise _Boom("OpenRouter timed out")

    conn = _open(db_path)
    row = fetch_by_id(conn, task_id)
    conn.close()
    assert row is not None
    assert row["status"] == "failed"
    assert row["finished_at"] is not None
    assert row["error_message"] is not None
    assert "_Boom" in row["error_message"]
    assert "OpenRouter timed out" in row["error_message"]


def test_writeback_no_env_is_noop(db_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Manual CLI invocation: ``FINDAJOB_BG_TASK_ID`` unset → context
    manager runs the inner block but writes nothing back. Any
    pre-existing row stays untouched."""
    conn = _open(db_path)
    task_id = record_start(conn, job_id="job-no-env", kind="prep")
    conn.close()

    monkeypatch.delenv(TASK_ID_ENV_VAR, raising=False)

    with writeback_subprocess(str(db_path)):
        pass

    # Row stays at status='running' because the orchestrator wasn't
    # told which row to update.
    conn = _open(db_path)
    row = fetch_by_id(conn, task_id)
    conn.close()
    assert row is not None
    assert row["status"] == "running"
    assert row["finished_at"] is None


def test_writeback_against_already_finished_row_is_noop(db_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Race scenario: watchdog reaped the row before the subprocess
    could write back. The late writeback's UPDATE has
    ``WHERE status='running'`` so it's a no-op — the watchdog's
    earlier ``failed`` stamp survives."""
    conn = _open(db_path)
    task_id = record_start(conn, job_id="job-raced", kind="prep")
    # Watchdog reaped the row before we got here
    record_failed(conn, task_id, error_message="watchdog: subprocess > 60min")
    conn.close()

    monkeypatch.setenv(TASK_ID_ENV_VAR, str(task_id))

    # Subprocess exits cleanly — would normally call record_succeeded
    with writeback_subprocess(str(db_path)):
        pass

    conn = _open(db_path)
    row = fetch_by_id(conn, task_id)
    conn.close()
    assert row is not None
    # Watchdog's stamp wins: row stays at failed with watchdog's
    # error message; the late record_succeeded call hit the
    # WHERE status='running' guard.
    assert row["status"] == "failed"
    assert row["error_message"] is not None
    assert "watchdog" in row["error_message"]


def test_writeback_propagates_systemexit(db_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """``SystemExit`` (raised by sys.exit) is a BaseException — the
    context manager records failed and re-raises so the exit code
    propagates. Covers ``signal.signal(SIGTERM, ...)`` paths that
    raise SystemExit on shutdown."""
    conn = _open(db_path)
    task_id = record_start(conn, job_id="job-sigterm", kind="prep")
    conn.close()

    monkeypatch.setenv(TASK_ID_ENV_VAR, str(task_id))

    with pytest.raises(SystemExit) as exc_info:
        with writeback_subprocess(str(db_path)):
            sys.exit(143)
    assert exc_info.value.code == 143

    conn = _open(db_path)
    row = fetch_by_id(conn, task_id)
    conn.close()
    assert row is not None
    assert row["status"] == "failed"


# --- #1355: a run stopped by the free daily limit is "paused", not "failed" ---


def _busy() -> FreeModelsPaused:
    return FreeModelsPaused(reason="busy", role="prep_writer")


def test_paused_exit_code_is_four() -> None:
    assert PAUSED_EXIT_CODE == 4


def test_writeback_subprocess_free_models_paused_records_paused(db_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    conn = _open(db_path)
    task_id = record_start(conn, job_id="job-paused", kind="prep")
    conn.close()
    monkeypatch.setenv(TASK_ID_ENV_VAR, str(task_id))

    with pytest.raises(FreeModelsPaused):
        with writeback_subprocess(str(db_path)):
            raise _busy()

    conn = _open(db_path)
    row = fetch_by_id(conn, task_id)
    conn.close()
    assert row is not None
    assert row["status"] == "paused"
    assert row["finished_at"] is not None
    assert row["error_message"] == free_mode.BUSY_SENTENCE


def test_writeback_subprocess_systemexit_from_pause_records_paused(
    db_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    conn = _open(db_path)
    task_id = record_start(conn, job_id="job-paused-exit", kind="prep")
    conn.close()
    monkeypatch.setenv(TASK_ID_ENV_VAR, str(task_id))

    with pytest.raises(SystemExit) as exc_info:
        with writeback_subprocess(str(db_path)):
            raise SystemExit(PAUSED_EXIT_CODE) from _busy()
    assert exc_info.value.code == PAUSED_EXIT_CODE

    conn = _open(db_path)
    row = fetch_by_id(conn, task_id)
    conn.close()
    assert row is not None
    assert row["status"] == "paused"
    assert row["error_message"] == free_mode.BUSY_SENTENCE


def test_writeback_sync_free_models_paused_records_paused(db_path: Path) -> None:
    conn = _open(db_path)
    task_id = record_start(conn, job_id="job-sync-paused", kind="podcast")

    with pytest.raises(FreeModelsPaused):
        with writeback_sync(conn, task_id):
            raise FreeModelsPaused(reason="model_unavailable", role="podcast")

    row = fetch_by_id(conn, task_id)
    conn.close()
    assert row is not None
    assert row["status"] == "paused"
    assert row["error_message"] == free_mode.MODEL_UNAVAILABLE_SENTENCE


def test_writeback_sync_other_exception_still_failed(db_path: Path) -> None:
    conn = _open(db_path)
    task_id = record_start(conn, job_id="job-sync-fail", kind="podcast")

    with pytest.raises(ValueError):
        with writeback_sync(conn, task_id):
            raise ValueError("nope")

    row = fetch_by_id(conn, task_id)
    conn.close()
    assert row is not None
    assert row["status"] == "failed"
    assert "ValueError: nope" in row["error_message"]


def test_writeback_subprocess_other_systemexit_code_still_failed(
    db_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    conn = _open(db_path)
    task_id = record_start(conn, job_id="job-exit1", kind="prep")
    conn.close()
    monkeypatch.setenv(TASK_ID_ENV_VAR, str(task_id))

    with pytest.raises(SystemExit):
        with writeback_subprocess(str(db_path)):
            raise SystemExit(1)

    conn = _open(db_path)
    row = fetch_by_id(conn, task_id)
    conn.close()
    assert row is not None
    assert row["status"] == "failed"


def test_record_paused_only_updates_running_rows(db_path: Path) -> None:
    conn = _open(db_path)
    done = record_start(conn, job_id="job-done", kind="prep")
    record_succeeded(conn, done)
    failed = record_start(conn, job_id="job-failed", kind="prep")
    record_failed(conn, failed, "boom")
    running = record_start(conn, job_id="job-running", kind="prep")

    record_paused(conn, done, "x")
    record_paused(conn, failed, "x")
    record_paused(conn, running, "wait")

    rows = {t: fetch_by_id(conn, t) for t in (done, failed, running)}
    conn.close()
    assert rows[done]["status"] == "succeeded"
    assert rows[failed]["status"] == "failed"
    assert rows[failed]["error_message"] == "boom"
    assert rows[running]["status"] == "paused"
    assert rows[running]["error_message"] == "wait"
    assert rows[running]["finished_at"] is not None


def test_is_pause_walks_cause_chain() -> None:
    assert is_pause(_busy())
    assert is_pause(SystemExit(4))
    wrapped = RuntimeError("wrapper")
    wrapped.__cause__ = _busy()
    assert is_pause(wrapped)
    assert not is_pause(SystemExit(1))
    assert not is_pause(RuntimeError("x"))
    assert not is_pause(SystemExit(None))


def test_pause_message_uses_the_exception_reason() -> None:
    assert pause_message(FreeModelsPaused(reason="no_credit", role="r")) == free_mode.D6_SENTENCE
    exit_exc = SystemExit(4)
    exit_exc.__cause__ = FreeModelsPaused(reason="model_unavailable", role="r")
    assert pause_message(exit_exc) == free_mode.MODEL_UNAVAILABLE_SENTENCE


def test_pause_message_bare_exit_four_uses_active_pause(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from datetime import UTC, datetime, timedelta

    monkeypatch.setattr(free_mode.paths, "BASE", tmp_path, raising=False)
    # No pause file: the busy sentence.
    assert pause_message(SystemExit(4)) == free_mode.BUSY_SENTENCE

    resume = datetime.now(UTC) + timedelta(hours=3)
    monkeypatch.setattr(
        free_mode, "active_pause", lambda *a, **k: free_mode.Pause(resume_at=resume, role="prep_writer")
    )
    text = pause_message(SystemExit(4))
    assert text.startswith("findajob has used today's free requests and will continue ")


def test_pause_reason_round_trips_through_stderr() -> None:
    from findajob.background_tasks import pause_reason_from_stderr, pause_reason_line

    assert pause_reason_from_stderr(("log noise\n" + pause_reason_line("no_credit") + "\n").encode()) == "no_credit"
    assert pause_reason_from_stderr(pause_reason_line("busy")) == "busy"


@pytest.mark.parametrize("stderr", [None, b"", b"no marker here", b"findajob-pause-reason: made_up"])
def test_pause_reason_is_none_when_stderr_names_no_known_reason(stderr) -> None:
    from findajob.background_tasks import pause_reason_from_stderr

    assert pause_reason_from_stderr(stderr) is None
