"""Helpers for the ``background_tasks`` table (M6.E1).

One row per detached subprocess run — `prep`, `interview_prep`, or
`speculative_research`. The launcher (an action handler / web route)
inserts a row with ``status='running'`` *before* spawning the
subprocess. The subprocess opens its own DB connection at the start
and on exit (via :func:`writeback_subprocess` context manager) writes
back ``status='succeeded'``, ``'failed'`` or ``'paused'``. A run stopped by the
free-model daily limit (``FreeModelsPaused``, or ``SystemExit(PAUSED_EXIT_CODE)``
raised from it) is ``paused`` with the user sentence in ``error_message``: it is
not a failure. SIGKILL paths leave the
row at ``running`` — the watchdog reaps via per-kind timeouts.

The launcher passes the new row's ``id`` to the subprocess via the
``FINDAJOB_BG_TASK_ID`` environment variable. The subprocess reads it
in :func:`task_id_from_env` and uses :func:`writeback_subprocess` to
close the row.

A run's task id doubles as its run token: :func:`prep_run_guard` builds the
clauses that keep an old prep run from writing over a newer run's claim. A run
that is refused or whose result is discarded exits non-zero, so it is recorded
``failed``, never ``succeeded``.

Why a helper module rather than inline SQL: every call site needs the
same operations, and the watchdog query has a specific shape that
benefits from being named. The orchestrator-side
:func:`writeback_subprocess` context manager folds the
read-env-then-record pattern into a single ``with`` statement.
"""

from __future__ import annotations

import os
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta

# Per-kind timeout in minutes. Watchdog reaps rows older than this and
# in ``status='running'``. Numbers chosen to match prior heuristics:
# - prep: 60min, matched by stale-prep watchdog reset (CLAUDE.md)
# - prep_phase_b: 60min, mirrors prep — Phase B is the more expensive
#   half of the split orchestrator (#691); reset target is briefing_ready
#   (NOT scored) so the operator can retry without losing the briefing.
# - interview_prep: 60min. A run may research the company first (#1585): up to
#   five calls, each normally under 5 minutes, then the notes, study guide,
#   flashcards and podcast. Reasoned from the call time limits, not measured.
#   Calls that time out are retried, so a slow run can take longer: a live one is
#   left running until ``INTERVIEW_PREP_HARD_CAP_MINUTES``. A run a restart
#   killed waits for neither (``LOCKED_TASK_KINDS``).
# - speculative_research: 10min, matched by ``fail_stuck_speculative``
# These are upper bounds — typical runtime is well below.
KIND_TIMEOUT_MINUTES: dict[str, int] = {
    "prep": 60,
    "prep_phase_b": 60,
    "interview_prep": 60,
    "speculative_research": 10,
    "podcast": 30,
    "study_guide": 10,
    "flashcards": 10,
}

# A live ``--phase=all`` run in its Phase B (``kind='prep'`` task, job at
# ``briefing_ready``) may run past ``KIND_TIMEOUT_MINUTES["prep"]``: the watchdog
# leaves it running until it is this old, then stops it like any other stuck run.
PREP_PHASE_ALL_HARD_CAP_MINUTES: int = 120

# A live interview-prep run past ``KIND_TIMEOUT_MINUTES["interview_prep"]`` is left running until it
# is this old, then stopped before its task is failed. A task failed while its run went on would let
# a second click pay for the same research (#1585).
INTERVIEW_PREP_HARD_CAP_MINUTES: int = 120

# Task kinds that represent one prep run of a job. A run's own task id is its
# run token (#1319): a newer task of these kinds for the same job means a newer
# run owns the job.
PREP_TASK_KINDS: tuple[str, ...] = ("prep", "prep_phase_b")

# Task kinds whose run holds a lock for its whole life (:mod:`findajob.prep.run_lock`), so the
# watchdog can prove that it has ended without waiting for the age limit (#1586).
LOCKED_TASK_KINDS: tuple[str, ...] = (*PREP_TASK_KINDS, "interview_prep")

# Task kinds that write a paid file into the job's prep folder without being a prep run. Redo deletes
# that folder, so it does not start while one runs (#1523).
FOLDER_TASK_KINDS: tuple[str, ...] = ("interview_prep", "podcast", "study_guide", "flashcards")

# Environment variable through which the launcher passes the task_id
# to the spawned subprocess.
TASK_ID_ENV_VAR: str = "FINDAJOB_BG_TASK_ID"

# Exit code of a subprocess that stopped because free models paused (#1355).
PAUSED_EXIT_CODE: int = 4

# A child that exits with ``PAUSED_EXIT_CODE`` prints this prefix and its pause
# reason on the last line of stderr, so a parent that captured stderr keeps the
# reason (a pause file exists only for ``daily_cap``) (#1409).
PAUSE_REASON_PREFIX: str = "findajob-pause-reason: "
_PAUSE_REASONS = frozenset({"daily_cap", "model_unavailable", "busy", "no_credit"})


def pause_reason_line(reason: str) -> str:
    """The stderr line a paused child prints before it exits with ``PAUSED_EXIT_CODE``."""
    return f"{PAUSE_REASON_PREFIX}{reason}"


def pause_reason_from_stderr(stderr: bytes | str | None) -> str | None:
    """The pause reason a child reported on stderr, or ``None`` when it named none or an unknown one."""
    if not stderr:
        return None
    text = stderr.decode("utf-8", "replace") if isinstance(stderr, bytes) else stderr
    for line in reversed(text.splitlines()):
        if line.startswith(PAUSE_REASON_PREFIX):
            reason = line[len(PAUSE_REASON_PREFIX) :].strip()
            return reason if reason in _PAUSE_REASONS else None
    return None


def record_own_pid(db_path: str) -> None:
    """Put this process's id on its own task when the launcher could not. Never raises."""
    task_id = task_id_from_env()
    if task_id is None:
        return
    from findajob.audit import log_event
    from findajob.db import connect

    try:
        conn = connect(db_path, timeout=30)
        try:
            conn.execute("UPDATE background_tasks SET pid=? WHERE id=? AND pid IS NULL", (os.getpid(), task_id))
            conn.commit()
        finally:
            conn.close()
    except Exception as exc:  # noqa: BLE001 — the run goes on without it
        try:
            log_event("task_pid_not_recorded", task_id=task_id, reason=f"{type(exc).__name__}: {exc}")
        except Exception:  # noqa: BLE001 — a full disk stops the log too
            pass


def task_id_from_env() -> int | None:
    """Read the task id the launcher set via :data:`TASK_ID_ENV_VAR`.

    Returns ``None`` when the script is invoked outside a launcher
    context (manual CLI run, test harness without env). Subprocess
    writeback is best-effort: if the launcher didn't set the env, the
    subprocess simply does not call :func:`record_succeeded` /
    :func:`record_failed`. Watchdog still owns recovery.
    """
    raw = os.environ.get(TASK_ID_ENV_VAR)
    if not raw:
        return None
    try:
        return int(raw)
    except ValueError:
        return None


def running_task_sql(job_ref: str, kinds: tuple[str, ...]) -> str:
    """SQL boolean: a task of one of ``kinds`` of the job named by ``job_ref`` is ``running``."""
    names = ", ".join(f"'{k}'" for k in kinds)
    return (
        f"EXISTS (SELECT 1 FROM background_tasks WHERE job_id = {job_ref} AND status = 'running' AND kind IN ({names}))"
    )


def running_prep_sql(job_ref: str) -> str:
    """SQL boolean: a prep-kind task of the job named by ``job_ref`` is ``running``.

    ``job_ref`` is a SQL fragment: ``'?'`` for a bound id, ``'jobs.id'`` inside a
    statement on ``jobs``. A guarded stage write ANDs ``NOT`` of this into its
    ``UPDATE``, so the check and the write share one statement and one writer lock.
    """
    return running_task_sql(job_ref, PREP_TASK_KINDS)


def prep_run_guard(task_id: int | None, *, require_running: bool) -> tuple[str, tuple[int, ...]]:
    """SQL fragment + params to AND into an ``UPDATE jobs ... WHERE id=? AND stage=?``.

    The run token (#1319): a prep run's ``background_tasks.id`` identifies the
    run. Both clauses live in the same statement as the stage check, so SQLite's
    single writer lock leaves no gap between the check and the write.

    Returns ``("", ())`` when ``task_id`` is ``None`` (a CLI run without the
    launcher's env var, or a direct-call test): the stage-only guard. Otherwise:

    * ``NOT EXISTS`` a newer prep-kind task for the same job: a newer run has
      claimed the job, so this (older) run's write must not land.
    * when ``require_running``, ``EXISTS`` this task still ``running``: the
      watchdog fails a reaped run's task before it resets the job, so a reaped
      run is blocked even in the window before the newer run's row exists.
      Every orchestrator write passes ``True``; the watchdog's own resets pass
      ``False``, because they run after it has failed the task.
    """
    if task_id is None:
        return "", ()
    kinds = ", ".join(f"'{k}'" for k in PREP_TASK_KINDS)
    clause = f" AND NOT EXISTS (SELECT 1 FROM background_tasks WHERE job_id = jobs.id AND kind IN ({kinds}) AND id > ?)"
    params: tuple[int, ...] = (task_id,)
    if require_running:
        clause += " AND EXISTS (SELECT 1 FROM background_tasks WHERE id = ? AND status = 'running')"
        params += (task_id,)
    return clause, params


def record_start(
    conn: sqlite3.Connection,
    *,
    job_id: str,
    kind: str,
    pid: int | None = None,
) -> int:
    """Insert a new row in ``status='running'`` with ``started_at=now``.

    Args:
        conn: Open writable SQLite connection.
        job_id: ``jobs.id`` for prep/interview_prep; stringified
            ``speculative_requests.id`` for speculative_research.
        kind: One of the values constrained by the table's CHECK clause.
        pid: Subprocess PID when known. Optional — useful for forensic
            inspection ("which OS process owned this row?").

    Returns:
        The newly-inserted ``background_tasks.id``. The launcher passes
        this to the subprocess via :data:`TASK_ID_ENV_VAR`.
    """
    cur = conn.execute(
        "INSERT INTO background_tasks (job_id, kind, pid) VALUES (?, ?, ?)",
        (job_id, kind, pid),
    )
    conn.commit()
    task_id = cur.lastrowid
    if task_id is None:  # pragma: no cover — sqlite3 always returns id on AUTOINCREMENT INSERT
        raise RuntimeError("INSERT into background_tasks did not return a lastrowid")
    return task_id


def _utcnow_iso() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%d %H:%M:%S")


def record_start_if_idle(
    conn: sqlite3.Connection,
    *,
    job_id: str,
    kind: str,
) -> int | None:
    """Like :func:`record_start`, but only when no ``running`` row exists for
    ``(job_id, kind)``. Returns the new ``background_tasks.id``, or ``None``
    when a run is already in flight (#1171).

    The check and the insert are ONE statement, so two concurrent callers (a
    double click) cannot both pass: SQLite takes the write lock for the
    ``INSERT``, and the loser re-evaluates ``NOT EXISTS`` against the winner's
    committed row. A separate :func:`find_active_for_subject` read followed by
    :func:`record_start` leaves a window between the two. Same shape as
    ``findajob.actions.claim_prep_slot``.
    """
    cur = conn.execute(
        "INSERT INTO background_tasks (job_id, kind) "
        "SELECT ?, ? WHERE NOT EXISTS ("
        "SELECT 1 FROM background_tasks WHERE job_id=? AND kind=? AND status='running')",
        (job_id, kind, job_id, kind),
    )
    conn.commit()
    if cur.rowcount != 1:
        return None
    task_id = cur.lastrowid
    if task_id is None:  # pragma: no cover — sqlite3 always returns id on AUTOINCREMENT INSERT
        raise RuntimeError("INSERT into background_tasks did not return a lastrowid")
    return task_id


def record_not_started(conn: sqlite3.Connection, *, job_id: str, kind: str, error_message: str) -> None:
    """Insert a row that is already ``failed``: the run was claimed, but its process never started (#1523)."""
    conn.execute(
        "INSERT INTO background_tasks (job_id, kind, status, finished_at, error_message) VALUES (?, ?, 'failed', ?, ?)",
        (job_id, kind, _utcnow_iso(), (error_message or "")[:4000]),
    )
    conn.commit()


def record_succeeded(conn: sqlite3.Connection, task_id: int) -> None:
    """Mark ``task_id`` as succeeded. Idempotent on already-finished rows."""
    conn.execute(
        "UPDATE background_tasks SET status='succeeded', finished_at=? WHERE id=? AND status='running'",
        (_utcnow_iso(), task_id),
    )
    conn.commit()


def record_failed(conn: sqlite3.Connection, task_id: int, error_message: str) -> bool:
    """Mark ``task_id`` as failed with the given error message.

    Only a ``running`` row changes. Returns True when this call failed the
    task, False when it had already finished.

    Truncates ``error_message`` to 4000 characters defensively — the
    column has no length constraint but a 50 KB Python traceback in a
    DB row helps no one and makes the audit page slow.
    """
    truncated = (error_message or "")[:4000]
    cur = conn.execute(
        "UPDATE background_tasks SET status='failed', finished_at=?, error_message=? WHERE id=? AND status='running'",
        (_utcnow_iso(), truncated, task_id),
    )
    conn.commit()
    return cur.rowcount == 1


def record_paused(conn: sqlite3.Connection, task_id: int, message: str) -> None:
    """Mark ``task_id`` as paused by the free-model limit, with the user sentence.

    Only a ``running`` row changes, like :func:`record_failed`.
    """
    conn.execute(
        "UPDATE background_tasks SET status='paused', finished_at=?, error_message=? WHERE id=? AND status='running'",
        (_utcnow_iso(), (message or "")[:4000], task_id),
    )
    conn.commit()


def _cause_chain(exc: BaseException) -> Iterator[BaseException]:
    seen: set[int] = set()
    cur: BaseException | None = exc
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        yield cur
        cur = cur.__cause__


def is_pause(exc: BaseException) -> bool:
    """True when ``exc`` is a free-model pause: ``FreeModelsPaused`` or a
    ``SystemExit(PAUSED_EXIT_CODE)``, found on ``exc`` or along its ``__cause__`` chain."""
    # Deferred import: avoids an import cycle with findajob.llm.
    from findajob.llm.openrouter import FreeModelsPaused

    return any(
        isinstance(e, FreeModelsPaused) or (isinstance(e, SystemExit) and e.code == PAUSED_EXIT_CODE)
        for e in _cause_chain(exc)
    )


def pause_message(exc: BaseException) -> str:
    """The user sentence for a pause ``exc`` (see :func:`is_pause`).

    A ``FreeModelsPaused`` on the chain gives its reason's sentence. A bare
    ``SystemExit(PAUSED_EXIT_CODE)`` gives the daily-cap sentence when a pause
    is in force, otherwise the busy sentence.
    """
    from findajob.llm import free_mode
    from findajob.llm.openrouter import FreeModelsPaused

    for e in _cause_chain(exc):
        if isinstance(e, FreeModelsPaused):
            return free_mode.message_for(e)
    pause = free_mode.active_pause()
    if pause is not None:
        return free_mode.message_for(pause)
    return free_mode.BUSY_SENTENCE


def fetch_by_id(conn: sqlite3.Connection, task_id: int) -> sqlite3.Row | None:
    """Get a single row by id. Used by status-page polls."""
    conn.row_factory = sqlite3.Row
    return conn.execute(
        "SELECT id, job_id, kind, started_at, finished_at, status, error_message, pid FROM background_tasks WHERE id=?",
        (task_id,),
    ).fetchone()


def find_stuck(conn: sqlite3.Connection, kind: str, max_age_minutes: int) -> list[sqlite3.Row]:
    """Return ``running`` rows of ``kind`` older than ``max_age_minutes``.

    Used by the watchdog. Cutoff is computed against UTC ``now``.
    Returned rows are :class:`sqlite3.Row` so callers can read columns
    by name.
    """
    cutoff = (datetime.now(UTC) - timedelta(minutes=max_age_minutes)).strftime("%Y-%m-%d %H:%M:%S")
    conn.row_factory = sqlite3.Row
    return list(
        conn.execute(
            "SELECT id, job_id, kind, started_at, finished_at, status, error_message, pid "
            "FROM background_tasks "
            "WHERE status='running' AND kind=? AND started_at < ? "
            "ORDER BY started_at ASC",
            (kind, cutoff),
        ).fetchall()
    )


def find_active_for_subject(conn: sqlite3.Connection, job_id: str, kind: str) -> sqlite3.Row | None:
    """Return the most-recent ``running`` row for ``(job_id, kind)`` or None.

    Used by status pages: "is there a task in flight for this subject?"
    Returns the most-recent row by ``started_at`` so a re-click that
    spawned a new task surfaces the new one.
    """
    conn.row_factory = sqlite3.Row
    return conn.execute(
        "SELECT id, job_id, kind, started_at, finished_at, status, error_message, pid "
        "FROM background_tasks "
        "WHERE job_id=? AND kind=? AND status='running' "
        "ORDER BY started_at DESC LIMIT 1",
        (job_id, kind),
    ).fetchone()


@contextmanager
def writeback_sync(conn: sqlite3.Connection, task_id: int) -> Iterator[int]:
    """Context manager for synchronous (in-handler) long-running work.

    Counterpart to :func:`writeback_subprocess` for code that runs in the
    same process as the launcher — no env-var relay, no fresh connection.
    On clean exit → :func:`record_succeeded`. On a free-model pause →
    :func:`record_paused`. On any other exception → :func:`record_failed`.
    The exception is re-raised.

    Usage in a web route::

        task_id = record_start(db, job_id=job["id"], kind="podcast")
        with writeback_sync(db, task_id):
            do_expensive_work(...)
    """
    try:
        yield task_id
    except BaseException as exc:
        if is_pause(exc):
            record_paused(conn, task_id, pause_message(exc))
        else:
            record_failed(conn, task_id, error_message=f"{type(exc).__name__}: {exc}")
        raise
    record_succeeded(conn, task_id)


@contextmanager
def writeback_subprocess(db_path: str) -> Iterator[int | None]:
    """Context manager: read task_id from env, record success/failure on exit.

    Used in the three orchestrator ``main()`` functions::

        def main() -> None:
            with writeback_subprocess(DB_PATH):
                ...do the work...

    On clean exit → :func:`record_succeeded`. On a free-model pause →
    :func:`record_paused`. On any other exception → :func:`record_failed`.
    The exception is re-raised. Both writebacks open a fresh
    short-timeout DB connection so the contract is independent of any
    connection state the orchestrator may have left behind. The
    exception still propagates so the subprocess exit code is
    preserved.

    Yields the task_id (or ``None`` when the env var isn't set —
    manual CLI run / test harness). Callers can use the yielded value
    for log_event correlation if they want.

    No-op when ``FINDAJOB_BG_TASK_ID`` isn't set: the orchestrator
    runs as before. Watchdog still owns recovery for SIGKILL.
    """
    # Local import: avoids a module-level circular when findajob.db
    # eventually imports findajob.background_tasks. It doesn't today,
    # but the local import costs nothing and forecloses the surface.
    from findajob.db import connect

    task_id = task_id_from_env()
    try:
        yield task_id
    except BaseException as exc:
        if task_id is not None:
            try:
                c = connect(db_path, timeout=5.0)
                try:
                    if is_pause(exc):
                        record_paused(c, task_id, pause_message(exc))
                    else:
                        record_failed(c, task_id, error_message=f"{type(exc).__name__}: {exc}")
                finally:
                    c.close()
            except Exception:  # pragma: no cover — writeback is best-effort
                pass
        raise
    if task_id is not None:
        try:
            c = connect(db_path, timeout=5.0)
            try:
                record_succeeded(c, task_id)
            finally:
                c.close()
        except Exception:  # pragma: no cover — writeback is best-effort
            pass
