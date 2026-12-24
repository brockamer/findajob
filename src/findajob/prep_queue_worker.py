"""One background thread that starts waiting preps as slots free up (#1523).

Every :data:`PASS_SECONDS` it runs :func:`run_once`: one ``actions.start_queued_preps`` pass on its
own connection, holding the restore lock shared. After an error that was not a locked database it
waits :data:`FAILED_SECONDS`. :func:`wake` runs the next pass at once and replaces a dead thread.

Only :func:`start` begins the thread, and only the app factory uvicorn runs may call it. Before
that, :func:`wake` does nothing, so an app built with ``create_app`` never starts paid work by itself.
"""

from __future__ import annotations

import sqlite3
import threading
from contextlib import ExitStack
from pathlib import Path
from typing import TYPE_CHECKING

from findajob import restore_lock
from findajob.audit import log_event
from findajob.prep.failure_words import REDO_FOLDER_UNREADABLE, REDO_INTERVIEW_FILES, REDO_RESEARCH_NO_POSTING

if TYPE_CHECKING:
    from findajob.actions import QueuePass

PASS_SECONDS: float = 5.0
FAILED_SECONDS: float = 60.0
THREAD_NAME = "prep-queue"

COULD_NOT_START = (
    "{title} at {company} couldn't start, so findajob took it out of the queue. "
    "Nothing you made was deleted. Open the job to try again."
)
_LEFT_QUEUE = "findajob took this job out of the queue."
_TOLD_REASONS = {
    "redo_no_posting": COULD_NOT_START,
    "redo_research_no_posting": f"{REDO_RESEARCH_NO_POSTING} {_LEFT_QUEUE}",
    "redo_changed": COULD_NOT_START,
    "redo_unreadable": f"{REDO_FOLDER_UNREADABLE} {_LEFT_QUEUE}",
    "redo_interview_files": f"{REDO_INTERVIEW_FILES} {_LEFT_QUEUE}",
    "error": COULD_NOT_START,
}
"""Why a job left the queue unstarted, when the user has to be told, and the notice that says so.
The other reasons are the user's own doing."""

_cond = threading.Condition()
_target: tuple[Path, Path] | None = None  # (database, base); None until start()
_woken = False
_thread: threading.Thread | None = None
_stop: threading.Event | None = None  # ends the current thread


def _safe_log(name: str, **fields: object) -> None:
    """Log without raising: an unwritable log must not end the thread."""
    try:
        log_event(name, **fields)
    except Exception:  # noqa: BLE001
        pass


def _tell_not_started(conn: sqlite3.Connection, result: QueuePass) -> None:
    """One notice for each job that left the queue without starting, and not by the user's own doing."""
    from findajob.notifications import ntfy

    for job_id, reason in result.dropped:
        words = _TOLD_REASONS.get(reason)
        if words is None:
            continue
        try:
            job = conn.execute("SELECT title, company FROM jobs WHERE id=?", (job_id,)).fetchone()
            if job is None:
                continue
            title, company = job
            body = words.format(title=title, company=company)
            ntfy.send(f"Prep failed: {company} — {title}", body, kind="prep_failure")
        except Exception as e:  # noqa: BLE001 - the next job's notice must still go
            _safe_log("prep_queue_notice_failed", job_id=job_id, error=type(e).__name__)


def run_once(db_path: Path, base: Path) -> QueuePass:
    """One pass, with its notices. While a restore holds the lock it touches and logs nothing.

    The restore lock is held shared until the notices are stored, because they write to the
    database too. A missing database file is not created. An error is logged under the lock and
    reported as ``failed``; only a lock file that cannot be opened raises.
    """
    from findajob import actions
    from findajob import db as dbmod

    with ExitStack() as held:
        try:
            held.enter_context(restore_lock.shared(base))
        except restore_lock.StateBusy:
            return actions.QueuePass()
        if not Path(db_path).is_file():
            return actions.QueuePass()
        try:
            conn = dbmod.connect(db_path)
            try:
                conn.row_factory = sqlite3.Row
                result = actions.start_queued_preps(conn)
                _tell_not_started(conn, result)
            finally:
                conn.close()
        except Exception as e:  # noqa: BLE001
            _safe_log("prep_queue_pass_failed", error=f"{type(e).__name__}: {e}")
            return actions.QueuePass(failed=True)
        return result


def _due(stop: threading.Event) -> bool:
    """The wait between passes is over early. The caller holds ``_cond``."""
    return _woken or stop.is_set()


def _loop(stop: threading.Event) -> None:
    global _woken
    while True:
        with _cond:
            if stop.is_set() or _target is None:
                return
            db_path, base = _target
            _woken = False  # a wake() from here on asks for one more pass
        try:
            pause = FAILED_SECONDS if run_once(db_path, base).failed else PASS_SECONDS
        except Exception as e:  # noqa: BLE001 - the thread must outlive a failed pass
            _safe_log("prep_queue_pass_failed", error=f"{type(e).__name__}: {e}")
            pause = FAILED_SECONDS
        with _cond:
            _cond.wait_for(lambda: _due(stop), pause)


def _ensure_thread() -> None:
    """Start the thread unless it is alive. The caller holds ``_cond``."""
    global _thread, _stop
    if _thread is not None and _thread.is_alive():
        return
    stop = threading.Event()
    thread = threading.Thread(target=_loop, args=(stop,), name=THREAD_NAME, daemon=True)
    thread.start()
    _thread, _stop = thread, stop  # set only once started, so a failed start is tried again


def start(db_path: Path, base: Path) -> None:
    """Begin the passes. A second call starts no second thread. Never raises."""
    global _target
    try:
        with _cond:
            _target = (Path(db_path), Path(base))
            _ensure_thread()
    except Exception as e:  # noqa: BLE001 - the app must come up; the next wake() tries again
        _safe_log("prep_queue_thread_failed", error=f"{type(e).__name__}: {e}")


def wake() -> None:
    """Run the next pass now, even during the wait after a failed one, and replace a dead thread.

    Does nothing before :func:`start`. Never blocks on a pass, never raises.
    """
    global _woken
    try:
        with _cond:
            if _target is None:
                return
            _woken = True
            _ensure_thread()
            _cond.notify_all()
    except Exception as e:  # noqa: BLE001 - a click must not fail because of the worker
        _safe_log("prep_queue_thread_failed", error=f"{type(e).__name__}: {e}")


def stop(timeout: float = 2.0) -> None:
    """End the thread and forget the target; :func:`wake` then does nothing. For the app's shutdown.

    Waits up to ``timeout`` for a pass that is under way, so that it is not cut off between a claim
    and its launch. A daemon thread never keeps the process alive longer than that.
    """
    global _target, _woken, _thread, _stop
    with _cond:
        thread = _thread
        if _stop is not None:
            _stop.set()
        _target = _thread = _stop = None
        _woken = False
        _cond.notify_all()
    if thread is not None:
        thread.join(timeout)


def reset_for_tests() -> None:
    """End the thread, so the next test starts with no live one."""
    stop(5.0)
