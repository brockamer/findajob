"""One background thread that re-ranks the learned scores for the web (#1552).

A web action that moves the learning evidence calls :func:`request`, which returns at once.
Requests that arrive while a pass runs collapse into one more pass, so a burst costs at most
two passes.  A restore from backup holds ``data/.restore-lock`` exclusively; a pass that finds
it busy is deferred and retried after :data:`RETRY_SECONDS`, and a new request wakes it early.
Nothing is logged while deferred; once a pass gets the lock, one ``learned_recompute_deferred`` event
records how many times it waited.
A failed pass is logged and the thread carries on.
"""

from __future__ import annotations

import sqlite3
import threading
from datetime import UTC, datetime
from pathlib import Path

from findajob import restore_lock
from findajob.audit import log_event

RETRY_SECONDS: float = 30.0

_cond = threading.Condition()
_pending: tuple[str, Path] | None = None
_running = False
_thread: threading.Thread | None = None
_stop: threading.Event | None = None  # ends the current worker thread (tests only)
_deferrals = 0  # passes a restore deferred; reported once, inside the next pass's lock


def _run_pass(db_path: str, base: Path) -> None:
    """One re-rank pass on its own connection.  May raise; the loop catches."""
    from findajob import db as dbmod
    from findajob import scoring_loop
    from findajob.config_loader import load_scorer_scopes

    if scoring_loop.learned_adjustment_mode() != "on":
        return
    profile_path = base / "candidate_context" / "profile.md"
    global _deferrals
    with restore_lock.shared(base):
        if _deferrals:  # logged under the lock, so a restore never sees a write to logs/
            _safe_log("learned_recompute_deferred", at="web", retries=str(_deferrals))
            _deferrals = 0
        conn = dbmod.connect(db_path)
        try:
            conn.row_factory = sqlite3.Row
            try:
                scoring_loop.recompute(
                    conn,
                    mode="on",
                    profile_text=profile_path.read_text,
                    scopes=load_scorer_scopes,
                    now=datetime.now(UTC),
                    at="web",
                )
            except Exception:
                conn.rollback()
                raise
        finally:
            conn.close()


def _safe_log(name: str, **fields: str) -> None:
    """Log without ever raising: an unwritable log must not kill the worker."""
    try:
        log_event(name, **fields)
    except Exception:  # noqa: BLE001
        pass


def _loop(stop: threading.Event) -> None:
    global _pending, _running, _deferrals
    while True:
        with _cond:
            while _pending is None and not stop.is_set():
                _cond.wait()
            if stop.is_set():
                return
            assert _pending is not None
            db_path, base = _pending
            _pending = None
            _running = True
        deferred = False
        try:
            _run_pass(db_path, base)
        except restore_lock.StateBusy:
            deferred = True  # log nothing while a restore swaps logs/
            _deferrals += 1
        except Exception as e:  # noqa: BLE001 - the worker must outlive a failed pass
            _safe_log("learned_recompute_failed", at="web", error=f"{type(e).__name__}: {e}")
        finally:
            with _cond:
                _running = False
                if deferred and _pending is None:
                    _pending = (db_path, base)
                _cond.notify_all()
                if deferred:
                    _cond.wait(RETRY_SECONDS)  # a new request wakes it early


def request(db_path: str, base: Path) -> None:
    """Ask for a pass with the latest paths.  Never blocks on a pass, never raises."""
    global _pending, _thread, _stop
    try:
        with _cond:
            _pending = (db_path, base)
            if _thread is None or not _thread.is_alive():
                ev = threading.Event()
                t = threading.Thread(target=_loop, args=(ev,), name="learned-recompute", daemon=True)
                t.start()
                _thread, _stop = t, ev  # set only once started; _pending stays set if start fails
            _cond.notify_all()
    except Exception as e:  # noqa: BLE001 - a web action must never fail because of the learning loop
        _safe_log("learned_recompute_failed", at="web", error=f"{type(e).__name__}: {e}")


def wait_idle(timeout: float = 10.0) -> bool:
    """True once nothing is pending and no pass runs; False on timeout."""
    with _cond:
        return _cond.wait_for(lambda: _pending is None and not _running, timeout)


def reset_for_tests() -> None:
    """End the worker thread and clear all state, so the next test starts with no live thread."""
    global _pending, _thread, _stop, _deferrals
    wait_idle(2.0)
    with _cond:
        _pending = None
        _deferrals = 0
        if _stop is not None:
            _stop.set()
        t = _thread
        _thread = None
        _stop = None
        _cond.notify_all()
    if t is not None:
        t.join(2.0)
