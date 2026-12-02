"""scripts/manual_prep.py inserts a row prep_application.py will run on (#1141)
and runs prep so the watchdog can stop it (#1319)."""

import signal
import sqlite3
import sys
from pathlib import Path

import pytest

from findajob.db.migrate import apply_pending

SCRIPTS = Path(__file__).parent.parent / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import manual_prep  # noqa: E402

PREP_PID = 4321


class _FakeProc:
    """Stand-in for the ``Popen`` handle of the prep child."""

    def __init__(self, waits: list[object]) -> None:
        self.pid = PREP_PID
        self._waits = list(waits)

    def wait(self) -> int:
        item = self._waits.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item  # type: ignore[return-value]


@pytest.fixture()
def manual_env(tmp_path, monkeypatch):
    db_path = tmp_path / "pipeline.db"
    conn = sqlite3.connect(db_path)
    apply_pending(conn)
    conn.close()
    job_file = tmp_path / "job.txt"
    job_file.write_text("company: Acme\ntitle: Ops Lead\nurl: https://example.com/j/1\n---\n" + "x" * 80)
    monkeypatch.setattr(manual_prep, "DB_PATH", str(db_path))
    monkeypatch.setattr(sys, "argv", ["manual_prep.py", str(job_file)])
    return db_path


def _launch(monkeypatch, proc: _FakeProc) -> list[dict]:
    """Replace ``Popen`` with one that returns ``proc`` and records the launch."""
    launched: list[dict] = []

    def _popen(cmd, **kwargs):
        launched.append({"cmd": cmd, **kwargs})
        return proc

    monkeypatch.setattr(manual_prep.subprocess, "Popen", _popen)
    return launched


def _run_main() -> int | str | None:
    try:
        manual_prep.main()
    except SystemExit as exc:
        return exc.code
    return None


def test_manual_prep_inserts_the_row_already_claimed(manual_env, monkeypatch):
    launched = _launch(monkeypatch, _FakeProc([0]))

    assert _run_main() == 0

    conn = sqlite3.connect(manual_env)
    stage = conn.execute("SELECT stage FROM jobs WHERE company='Acme'").fetchone()[0]
    tasks = conn.execute("SELECT kind, status FROM background_tasks").fetchall()
    conn.close()
    assert stage == "prep_in_progress"
    assert tasks == [("prep", "running")], "the watchdog needs a task row to reset a run that dies"
    assert launched and any(str(arg).endswith("prep_application.py") for arg in launched[0]["cmd"])


def test_manual_prep_starts_prep_in_its_own_group_and_records_the_pid(manual_env, monkeypatch):
    launched = _launch(monkeypatch, _FakeProc([0]))

    _run_main()

    assert launched[0]["start_new_session"] is True, "the watchdog signals the run's process group"
    assert launched[0]["env"]["FINDAJOB_BG_TASK_ID"]
    conn = sqlite3.connect(manual_env)
    pid = conn.execute("SELECT pid FROM background_tasks").fetchone()[0]
    conn.close()
    assert pid == PREP_PID, "the watchdog only signals a run whose PID is recorded"


@pytest.mark.parametrize("returncode", [0, 1, 3])
def test_manual_prep_exits_with_the_prep_return_code(manual_env, monkeypatch, returncode):
    _launch(monkeypatch, _FakeProc([returncode]))

    assert _run_main() == returncode


def test_manual_prep_stops_the_run_on_ctrl_c(manual_env, monkeypatch):
    _launch(monkeypatch, _FakeProc([KeyboardInterrupt(), -signal.SIGTERM]))
    signalled: list[tuple[int, int]] = []
    monkeypatch.setattr(manual_prep.os, "killpg", lambda pgrp, sig: signalled.append((pgrp, sig)))

    code = _run_main()

    assert signalled == [(PREP_PID, signal.SIGTERM)]
    assert code not in (0, None)
    conn = sqlite3.connect(manual_env)
    stage = conn.execute("SELECT stage FROM jobs WHERE company='Acme'").fetchone()[0]
    status = conn.execute("SELECT status FROM background_tasks").fetchone()[0]
    conn.close()
    assert stage == "scored", "the killed child cannot write back, so the job is reset here"
    assert status == "failed", "the task must not keep holding a cap slot"


def test_manual_prep_stops_the_run_on_ctrl_c_during_the_pid_backfill(manual_env, monkeypatch):
    _launch(monkeypatch, _FakeProc([-signal.SIGTERM]))
    signalled: list[tuple[int, int]] = []
    monkeypatch.setattr(manual_prep.os, "killpg", lambda pgrp, sig: signalled.append((pgrp, sig)))
    real_connect = manual_prep.connect

    class _Conn:
        def __init__(self, conn):
            self._c = conn

        def execute(self, sql, *args):
            if sql.lstrip().startswith("UPDATE background_tasks SET pid"):
                raise KeyboardInterrupt
            return self._c.execute(sql, *args)

        def __getattr__(self, name):
            return getattr(self._c, name)

    monkeypatch.setattr(manual_prep, "connect", lambda *a, **k: _Conn(real_connect(*a, **k)))

    code = _run_main()

    assert signalled == [(PREP_PID, signal.SIGTERM)], "the detached child must still be stopped"
    assert code not in (0, None)
    conn = sqlite3.connect(manual_env)
    assert conn.execute("SELECT stage FROM jobs WHERE company='Acme'").fetchone()[0] == "scored"
    conn.close()


def test_manual_prep_keeps_a_started_run_running_when_the_pid_backfill_fails(manual_env, monkeypatch):
    """The child is already running, so a failed forensic PID write must not
    mark its task failed (#1319)."""
    _launch(monkeypatch, _FakeProc([0]))
    real_connect = manual_prep.connect

    class _Conn:
        def __init__(self, conn):
            self._c = conn

        def execute(self, sql, *args):
            if sql.lstrip().startswith("UPDATE background_tasks SET pid"):
                raise sqlite3.OperationalError("database is locked")
            return self._c.execute(sql, *args)

        def __getattr__(self, name):
            return getattr(self._c, name)

    monkeypatch.setattr(manual_prep, "connect", lambda *a, **k: _Conn(real_connect(*a, **k)))

    assert _run_main() == 0

    conn = sqlite3.connect(manual_env)
    status = conn.execute("SELECT status FROM background_tasks").fetchone()[0]
    conn.close()
    assert status == "running"


def test_manual_prep_resets_the_job_when_the_launch_fails(manual_env, monkeypatch):
    """A failed ``Popen`` must not leave the job it inserted at prep_in_progress
    with no running task, which the watchdog never reaps (#1319)."""

    def _boom(cmd, **kwargs):
        raise OSError("no such interpreter")

    monkeypatch.setattr(manual_prep.subprocess, "Popen", _boom)

    with pytest.raises(OSError):
        manual_prep.main()

    conn = sqlite3.connect(manual_env)
    stage = conn.execute("SELECT stage FROM jobs WHERE company='Acme'").fetchone()[0]
    status, error = conn.execute("SELECT status, error_message FROM background_tasks").fetchone()
    conn.close()
    assert stage == "scored"
    assert status == "failed"
    assert "Popen failed" in error


def test_manual_prep_stamps_stage_updated_in_the_claim_format(manual_env, monkeypatch):
    """#1424: the watchdog's stranded-job pass ages a row from stage_updated, so the insert must set it."""
    from datetime import datetime

    _launch(monkeypatch, _FakeProc([0]))

    assert _run_main() == 0

    conn = sqlite3.connect(manual_env)
    stamp = conn.execute("SELECT stage_updated FROM jobs WHERE company='Acme'").fetchone()[0]
    conn.close()
    assert datetime.fromisoformat(stamp).tzinfo is not None
