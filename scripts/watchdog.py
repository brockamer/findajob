#!/usr/bin/env python3
"""Stale-task cleanup watchdog.

Runs every 10 min via supercronic. Three responsibilities, all driven by the
``background_tasks`` table after M6:

1. **Reap stuck `prep` rows.** Any ``background_tasks`` row with
   ``kind='prep'`` and ``status='running'`` older than 60 minutes is marked
   ``failed``; the corresponding ``jobs`` row is rolled back from
   ``prep_in_progress`` to ``scored`` via :func:`findajob.actions.reset_prep_to_scored`
   so the operator can re-flag. The stuck process group is sent SIGTERM first,
   whatever the job's stage, unless a newer prep run owns the job
   (:func:`stop_prep_process`, #1141). A live ``--phase=all`` run in its Phase B
   is left running until the 120-minute hard cap.
   A second pass, :func:`reap_stranded_prep`, runs after both prep reapers and
   returns a job to ``briefing_ready`` (briefing on disk) or ``scored`` when it
   has sat at ``prep_in_progress`` past the prep timeout with no running prep
   task: a worker that died between the claim and its task row, a failed
   reset, a launch that raised (#1424).
   A research redo is returned to the stage it started from instead, by either pass,
   and its folder and path stay as they are (#1584).
   Before all of these, :func:`reap_ended_prep` returns a prep whose process is
   proven to have ended, without waiting for any age limit: its run lock is free
   (:mod:`findajob.prep.run_lock`, #1586). It fails the task of an ended
   interview-prep run the same way, and writes no job for it.
2. **Reap stuck `interview_prep` and `speculative_research` rows.** Same
   pattern; per-kind timeouts from :data:`findajob.background_tasks.KIND_TIMEOUT_MINUTES`.
   A live interview-prep run is left until its 120-minute hard cap, then stopped.
   Speculative research stamps the corresponding ``speculative_requests``
   row to ``status='failed'`` so the operator's status page stops polling.
3. **Sweep orphan folders.** Top-level companies/ subdirectories that no
   jobs row references and that are older than ``ORPHAN_FOLDER_MIN_AGE_MIN``
   move to ``companies/.stale/`` for forensic inspection. Speculative research
   folders count as referenced while a job's ``speculative_briefing_folder`` or
   a non-trashed ``speculative_requests.briefing_folder`` names them, and
   :func:`restore_referenced_speculative_folders` runs first to bring back any
   such folder that is already missing (#1483).

Pre-M6 this file did stage-time heuristics on ``jobs.stage_updated``;
M6 swap moved the signal into ``background_tasks`` rows, which gives a
faster + more accurate signal (the row exists from the moment the
launcher inserts it, before ``stage_updated`` writes happen).
"""

from __future__ import annotations

import os
import shutil
import signal
import sqlite3
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

from findajob.actions import (
    reset_briefing_ready_to_scored,
    reset_prep_to_briefing_ready,
    reset_prep_to_scored,
    reset_stranded_prep,
)
from findajob.audit import cron_event_span, log_event
from findajob.background_tasks import (
    INTERVIEW_PREP_HARD_CAP_MINUTES,
    KIND_TIMEOUT_MINUTES,
    LOCKED_TASK_KINDS,
    PREP_PHASE_ALL_HARD_CAP_MINUTES,
    PREP_TASK_KINDS,
    find_stuck,
    record_failed,
    running_prep_sql,
)
from findajob.db import connect
from findajob.paths import BASE, load_env
from findajob.prep import run_lock
from findajob.prep.quarantine import (
    referenced_speculative_folder_names,
    restore_speculative_folder,
    tracked_top_level_folder_names,
)
from findajob.prep_queue import queued_sql
from findajob.restore_lock import state_job

DB_PATH = f"{BASE}/data/pipeline.db"
ORPHAN_FOLDER_MIN_AGE_MIN = 120
"""2h grace before sweeping an orphan — long enough that an in-flight prep
that hasn't yet written prep_folder_path won't get swept mid-run."""

BRIEFING_READY_WINDOW_ENV = "FINDAJOB_BRIEFING_READY_WINDOW_DAYS"
BRIEFING_READY_WINDOW_DEFAULT_DAYS = 14
"""Briefing-ready jobs the operator hasn't decided on within this many days
reset to ``scored``. ``prep_folder_path`` is kept, so the dashboard still
links the briefing and a re-flag resurfaces it instead of re-running Phase A.
#691 set 48h; #1222 raised the default to 14 days, because a user who checks
the board weekly never saw a 48h briefing. ``0`` in the env var turns the
reset off."""

_WATCHDOG_REASON = "watchdog_stale_reset"
_BRIEFING_STALE_REASON = "watchdog_briefing_ready_stale"
_ENDED_PREP_ERROR = "watchdog: the prep process ended without a result"
UNREADABLE_LOCK_MAX_AGE_SECONDS = 86400
"""How long a lock file with unreadable content is kept and reported."""


PREP_SCRIPT_NAME = "prep_application.py"
INTERVIEW_SCRIPT_NAME = "interview_prep.py"

STOP_GRACE_SECONDS = 5.0
"""How long a SIGTERMed prep process group has to exit before SIGKILL."""
STOP_POLL_SECONDS = 0.25
"""Interval between checks that a SIGTERMed prep process group is gone."""


def _read_cmdline(pid: int) -> list[str]:
    """argv of ``pid`` from ``/proc``, or ``[]`` when it is gone or unreadable."""
    try:
        raw = Path(f"/proc/{pid}/cmdline").read_bytes()
    except OSError:
        return []
    return [arg.decode(errors="replace") for arg in raw.split(b"\0") if arg]


def _is_this_jobs_prep(pid: int, job_id: str, script: str = PREP_SCRIPT_NAME) -> bool:
    """True when ``pid``'s argv runs ``script`` for ``job_id``."""
    argv = _read_cmdline(pid)
    return any(os.path.basename(arg) == script for arg in argv) and job_id in argv


def _newer_prep_task_exists(conn: sqlite3.Connection, job_id: str, task_id: int) -> bool:
    """True when a prep task of ``job_id`` newer than ``task_id`` exists: a newer run owns the job."""
    marks = ", ".join("?" for _ in PREP_TASK_KINDS)
    row = conn.execute(
        f"SELECT 1 FROM background_tasks WHERE job_id=? AND kind IN ({marks}) AND id > ? LIMIT 1",
        (job_id, *PREP_TASK_KINDS, task_id),
    ).fetchone()
    return row is not None


def _leads_this_jobs_prep(pid: int, job_id: str, script: str = PREP_SCRIPT_NAME) -> bool:
    """True when ``pid`` is a live process group leader running ``script`` for this job."""
    if not _is_this_jobs_prep(pid, job_id, script):
        return False
    try:
        return os.getpgid(pid) == pid
    except (ProcessLookupError, PermissionError):
        return False


def _group_has_live_member(pgid: int) -> bool:
    """True when a process of group ``pgid`` is still running (not a zombie).

    Reads ``/proc/<pid>/stat`` of every process: the field after the command name
    is the state, the third is the process group. A leader that has exited but is
    not yet reaped stays in the group as a zombie; a child that ignored SIGTERM is
    still a live member, so the group is not stopped while that child runs.
    """
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        try:
            fields = (entry / "stat").read_text().rpartition(")")[2].split()
        except OSError:
            continue  # exited while we looked
        if len(fields) >= 3 and fields[2] == str(pgid) and fields[0] != "Z":
            return True
    return False


def _group_gone_within(pgid: int, seconds: float) -> bool:
    """Poll up to ``seconds`` for process group ``pgid`` to be gone.

    ``os.killpg(pgid, 0)`` signals nothing and raises ``ProcessLookupError`` once
    the group is empty. A group whose members have all exited but are not yet
    reaped counts as gone (:func:`_group_has_live_member`); a zombie leader with a
    child still running does not. A ``PermissionError`` means the group still exists.
    """
    deadline = time.monotonic() + seconds
    while True:
        try:
            os.killpg(pgid, 0)
        except ProcessLookupError:
            return True
        except PermissionError:
            pass
        if not _group_has_live_member(pgid):
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(STOP_POLL_SECONDS)


def stop_prep_process(conn: sqlite3.Connection, pid: int | None, job_id: str, task_id: int) -> bool:
    """SIGTERM a stuck prep run's process group before its row is reset (#1141).

    The launcher starts prep with ``start_new_session=True``, so the recorded
    PID leads its own group and the signal reaches the role subprocesses too.
    The stop does not depend on the job's stage. It is skipped when a newer prep
    task exists for the job (``task_id`` is the run's token, #1319): a newer run
    owns the job, and its process is never signalled through an old PID. A PID
    can be reused after 60 minutes, so the signal goes only to a group leader
    whose argv runs ``prep_application.py`` for this ``job_id``.

    The group gets :data:`STOP_GRACE_SECONDS` to exit after SIGTERM; one still
    alive then is sent SIGKILL (``watchdog_prep_killed``). A run that shrugs off
    SIGTERM would otherwise keep spending on a job already reset.

    A stop that cannot be sent (no recorded PID, a mismatch, a process that
    exits first) leaves the run alive, but its task is failed, so the run token
    refuses every database write it makes afterwards.
    """
    if not pid:
        return False
    if _newer_prep_task_exists(conn, job_id, task_id):
        return False
    if not _leads_this_jobs_prep(pid, job_id):
        return False
    return _stop_group(pid, job_id)


def _stop_group(pid: int, job_id: str) -> bool:
    """SIGTERM the group ``pid`` leads, then SIGKILL what is left after the grace time. The caller has
    checked that the group is this job's run. False when the signal could not be sent."""
    try:
        os.killpg(pid, signal.SIGTERM)
    except (ProcessLookupError, PermissionError):
        return False
    log_event("watchdog_prep_signalled", job_id=job_id, pid=pid)
    if not _group_gone_within(pid, STOP_GRACE_SECONDS):
        try:
            os.killpg(pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            return True  # exited between the last poll and the kill, or not ours to kill
        log_event("watchdog_prep_killed", job_id=job_id, pid=pid)
    return True


def _task_age_minutes(started_at: str) -> float:
    """Minutes since ``started_at`` (naive UTC, ``YYYY-MM-DD HH:MM:SS``)."""
    started = datetime.strptime(started_at, "%Y-%m-%d %H:%M:%S").replace(tzinfo=UTC)
    return (datetime.now(UTC) - started).total_seconds() / 60


def _extend_phase_all_run(conn: sqlite3.Connection, row: sqlite3.Row) -> bool:
    """True when a stuck ``prep`` row is a live ``--phase=all`` run in its Phase B.

    Such a run records ``kind='prep'`` but works with the job at
    ``briefing_ready``. It is left running (not signalled, not failed) while it
    is younger than :data:`PREP_PHASE_ALL_HARD_CAP_MINUTES`, its process is
    alive as this job's prep group leader, and no newer prep task exists. The
    task stays ``running``, so every guard keeps refusing a folder move and the
    run's own result lands. Liveness only extends the block, never frees it.
    """
    pid, job_id = row["pid"], row["job_id"]
    if not pid:
        return False
    stage_row = conn.execute("SELECT stage FROM jobs WHERE id=?", (job_id,)).fetchone()
    if stage_row is None or stage_row[0] != "briefing_ready":
        return False
    try:
        age = _task_age_minutes(row["started_at"])
    except (ValueError, TypeError):
        return False  # an unreadable start time is never a reason to leave a run alive
    if age >= PREP_PHASE_ALL_HARD_CAP_MINUTES:
        return False
    if _newer_prep_task_exists(conn, job_id, row["id"]) or not _leads_this_jobs_prep(pid, job_id):
        return False
    log_event("watchdog_prep_extended", job_id=job_id, task_id=row["id"], pid=pid, age_minutes=round(age, 1))
    return True


def _group_may_be_alive(pgid: int) -> bool:
    """False only when process group ``pgid`` is proven to have no running member.

    Unlike :func:`_group_has_live_member`, every doubt counts as alive: an entry of ``/proc``
    that cannot be read, or a group that exists but shows no member. Members that have exited
    and only wait to be collected do not count; that answer is taken twice, because a program
    can start another one while ``/proc`` is being read.
    """
    try:
        for _ in range(2):
            try:
                os.killpg(pgid, 0)  # sends nothing
            except ProcessLookupError:
                return False
            exited = 0
            for entry in Path("/proc").iterdir():
                if not entry.name.isdigit():
                    continue
                try:
                    fields = (entry / "stat").read_text().rpartition(")")[2].split()
                except (FileNotFoundError, ProcessLookupError):
                    continue  # ended while we looked
                if fields[2] == str(pgid):
                    # "Z" with other threads left: only the main thread has ended.
                    if fields[0] != "Z" or int(fields[17]) > 1:
                        return True
                    exited += 1
            if not exited:
                return True
        return False
    except Exception:  # noqa: BLE001 - a PermissionError too: the group is there, and not ours to see
        return True


def _reap_ended_run(conn: sqlite3.Connection, record: run_lock.RunRecord, task_id: int) -> tuple[bool, int]:
    """Settle one ended run. The caller holds its lock.

    Only a prep run can move a job back. An interview-prep run only has its task failed.

    Returns ``(delete, reset)``: whether the lock file is finished with, and how
    many jobs went back (0 or 1). ``(False, 0)`` leaves everything as it is.
    """
    row = conn.execute(
        "SELECT job_id, kind, status, started_at, error_message FROM background_tasks WHERE id=?", (task_id,)
    ).fetchone()
    # Task numbers repeat when an older database is put back by hand.
    if (
        row is None
        or row["kind"] not in LOCKED_TASK_KINDS
        or (record.task_id, record.job_id, record.started_at) != (task_id, row["job_id"], row["started_at"])
    ):
        return True, 0
    # Settled by the run itself, or by another pass: only a pass like this one, stopped before its
    # reset, leaves something to finish.
    if row["status"] != "running" and (row["status"], row["error_message"]) != ("failed", _ENDED_PREP_ERROR):
        return True, 0
    # A program the run started can outlive it, in its process group.
    if not run_lock.from_earlier_start(record) and _group_may_be_alive(record.pgid):
        return False, 0

    job_id = row["job_id"]
    failed = record_failed(conn, task_id, _ENDED_PREP_ERROR)
    ours = failed or row["status"] == "failed"
    target = None
    # An interview run claims no job, but one that started just after a prep claim records that claim.
    claimed = row["kind"] in PREP_TASK_KINDS and record.claimed_at is not None
    if ours and claimed and not _newer_prep_task_exists(conn, job_id, task_id):
        # Writes only while the job is still at this run's own claim, so a newer claim is never undone.
        target = reset_stranded_prep(conn, job_id, seen_stage_updated=record.claimed_at)
    if failed or target is not None:
        log_event("watchdog_ended_prep", job_id=job_id, task_id=task_id, to_stage=target)
    return True, int(target is not None)


def reap_ended_prep(conn: sqlite3.Connection) -> int:
    """Settle runs whose process has ended without a result (#1586). Returns the jobs reset.

    A container restart or an out-of-memory kill leaves a task ``running``. Each
    prep and interview-prep run holds a lock for its whole life (:mod:`findajob.prep.run_lock`), so
    a lock that can be taken proves that the process has ended, at any age. The
    job is left alone while a program the run started still lives. A run without
    a lock file is not looked at; the age limits of the other passes cover it.

    The pass keeps the lock while it works and deletes the file last, so a pass
    that stops half-way is finished by the next one. Anything it cannot prove it
    leaves alone, and no error here stops the rest of the watchdog.
    """
    unproven: list[str] = []
    count = 0
    try:
        # Beside the database this connection has open, so that locks and rows are of one instance.
        db_file = conn.execute("PRAGMA database_list").fetchone()[2]
        if not db_file:
            return 0  # an in-memory database has no folder
        dir_fd = run_lock.open_lock_dir(db_file)
    except FileNotFoundError:
        return 0
    except (OSError, sqlite3.Error) as exc:
        log_event("watchdog_ended_prep_unproven", files=[run_lock.DIR_NAME], reason=str(exc))
        return 0
    try:
        for name in sorted(os.listdir(dir_fd)):
            task_id = run_lock.task_id_of(name)
            if task_id is None:
                run_lock.delete_old_temp(dir_fd, name)
                continue
            fd: int | None = None
            try:
                try:
                    fd = run_lock.claim_ended(dir_fd, name)
                except OSError:
                    unproven.append(name)
                    continue
                if fd is None:
                    continue  # the run is alive, or the file is gone
                record = run_lock.read_record(fd)
                if record is None:
                    unproven.append(name)  # unreadable or half-written
                    if time.time() - os.fstat(fd).st_mtime > UNREADABLE_LOCK_MAX_AGE_SECONDS:
                        run_lock.delete_claimed(dir_fd, name, fd)  # no live run holds it; stop reporting it
                    continue
                delete, reset = _reap_ended_run(conn, record, task_id)
                count += reset
                if delete:
                    run_lock.delete_claimed(dir_fd, name, fd)
            except Exception as exc:
                # Drop this row's open write so the next row's commit does not make it durable.
                try:
                    conn.rollback()
                except sqlite3.Error:
                    pass
                log_event("watchdog_prep_row_error", task_id=task_id, error=str(exc), error_type=type(exc).__name__)
            finally:
                if fd is not None:
                    os.close(fd)
        if unproven:
            log_event("watchdog_ended_prep_unproven", files=unproven)
    except Exception as exc:  # noqa: BLE001 — this pass must not stop the watchdog
        log_event("watchdog_prep_row_error", error=str(exc), error_type=type(exc).__name__)
    finally:
        os.close(dir_fd)
    return count


def reap_prep(conn: sqlite3.Connection) -> int:
    """Mark stuck `prep` background_tasks failed; reset jobs.stage to scored.

    Stage reset routes through :func:`findajob.actions.reset_prep_to_scored`
    so the audit_log entry + folder cleanup are consistent with the
    user-driven path. Watchdog never bypasses the action layer.

    A live ``--phase=all`` run in its Phase B is left running until
    :data:`~findajob.background_tasks.PREP_PHASE_ALL_HARD_CAP_MINUTES`
    (:func:`_extend_phase_all_run`). Every other stuck run is stopped whatever
    the job's stage, then its task is failed.

    The task is failed first, so the reset passes ``require_running=False`` and
    only the "no newer prep run" half of the run token (#1319): a job a newer
    run has claimed is left alone.
    """
    timeout = KIND_TIMEOUT_MINUTES["prep"]
    stuck = find_stuck(conn, kind="prep", max_age_minutes=timeout)
    count = 0
    for row in stuck:
        try:
            if _extend_phase_all_run(conn, row):
                continue
            stop_prep_process(conn, row["pid"], row["job_id"], row["id"])
            failed = record_failed(
                conn,
                row["id"],
                error_message=f"watchdog: subprocess > {timeout}min — likely died (PID {row['pid']})",
            )
            # A task that finished since find_stuck is not ours to reset: a new claim may own the job.
            if failed and reset_prep_to_scored(
                conn, row["job_id"], reason=_WATCHDOG_REASON, task_id=row["id"], require_running=False
            ):
                count += 1
        except Exception as exc:
            # Drop this row's open write so the next row's commit does not make it durable.
            try:
                conn.rollback()
            except sqlite3.Error:
                pass
            log_event(
                "watchdog_prep_row_error",
                job_id=row["job_id"],
                task_id=row["id"],
                error=str(exc),
                error_type=type(exc).__name__,
            )
    return count


def reap_prep_phase_b(conn: sqlite3.Connection) -> int:
    """Mark stuck `prep_phase_b` background_tasks failed; reset stage to briefing_ready.

    Companion to :func:`reap_prep` for the #691 briefing-first gate. The
    distinct ``kind='prep_phase_b'`` (vs ``kind='prep'``) lets the
    watchdog route Phase B failures to ``reset_prep_to_briefing_ready``
    (preserves ``prep_folder_path`` + briefing folder) instead of
    ``reset_prep_to_scored`` (would discard both). The operator can
    re-try Phase B without re-paying Phase A.
    """
    timeout = KIND_TIMEOUT_MINUTES["prep_phase_b"]
    stuck = find_stuck(conn, kind="prep_phase_b", max_age_minutes=timeout)
    count = 0
    for row in stuck:
        try:
            stop_prep_process(conn, row["pid"], row["job_id"], row["id"])
            failed = record_failed(
                conn,
                row["id"],
                error_message=f"watchdog: subprocess > {timeout}min — likely died (PID {row['pid']})",
            )
            # A task that finished since find_stuck is not ours to reset: a new claim may own the job.
            if failed and reset_prep_to_briefing_ready(
                conn, row["job_id"], reason=_WATCHDOG_REASON, task_id=row["id"], require_running=False
            ):
                count += 1
        except Exception as exc:
            # Drop this row's open write so the next row's commit does not make it durable.
            try:
                conn.rollback()
            except sqlite3.Error:
                pass
            log_event(
                "watchdog_prep_row_error",
                job_id=row["job_id"],
                task_id=row["id"],
                error=str(exc),
                error_type=type(exc).__name__,
            )
    return count


def _parse_stage_updated(value: object) -> datetime | None:
    """``jobs.stage_updated`` as an aware UTC datetime, or ``None`` when it cannot be read.

    Writers use ISO-8601 with an offset (the claim) or SQLite's naive
    ``YYYY-MM-DD HH:MM:SS`` (naive UTC); both parse.
    """
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.strip())
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def reap_stranded_prep(conn: sqlite3.Connection) -> int:
    """Return jobs stranded at ``prep_in_progress`` with no running prep task (#1424).

    The two prep reapers work from ``running`` task rows. A job can sit at
    ``prep_in_progress`` with none: the worker died between the claim and
    ``record_start``, a folder operation raised after the claim, or a reaper
    failed the task but its reset did not land. This pass runs after both reapers
    and selects the jobs themselves.

    A job qualifies when it has been at ``prep_in_progress`` longer than the prep
    timeout, measured from ``jobs.stage_updated`` in Python (a NULL one falls back to
    ``updated_at``, then ``created_at``; an unparseable value skips the row, never
    resets it). The reset is
    :func:`findajob.actions.reset_stranded_prep`: one conditional ``UPDATE``
    that needs the stage, the ``stage_updated`` read here and no running prep
    task. The job goes to ``briefing_ready`` when a briefing is on disk, else to
    ``scored``. No notification: a hung run sends none either.
    """
    timeout = KIND_TIMEOUT_MINUTES["prep"]
    cutoff = datetime.now(UTC) - timedelta(minutes=timeout)
    conn.row_factory = sqlite3.Row
    rows = conn.execute(
        "SELECT id, stage_updated, updated_at, created_at FROM jobs "
        f"WHERE stage='prep_in_progress' AND NOT {running_prep_sql('jobs.id')}"
    ).fetchall()
    count = 0
    for row in rows:
        try:
            # A NULL stage_updated (a row inserted by hand) falls back to updated_at, then created_at.
            # A value that is present but unreadable is never a reason to reset.
            stamp = next(
                (v for v in (row["stage_updated"], row["updated_at"], row["created_at"]) if v is not None), None
            )
            since = _parse_stage_updated(stamp)
            if since is None or since > cutoff:
                continue
            target = reset_stranded_prep(conn, row["id"], seen_stage_updated=row["stage_updated"])
            if target is not None:
                log_event("watchdog_stranded_prep_reset", job_id=row["id"], to_stage=target)
                count += 1
        except Exception as exc:
            # Drop this row's open write so the next row's commit does not make it durable.
            try:
                conn.rollback()
            except sqlite3.Error:
                pass
            log_event(
                "watchdog_prep_row_error",
                job_id=row["id"],
                error=str(exc),
                error_type=type(exc).__name__,
            )
    return count


def briefing_ready_window_days() -> int:
    """The decision window from ``FINDAJOB_BRIEFING_READY_WINDOW_DAYS``.

    Read from the process environment on every run; ``main()`` loads
    ``data/.env`` first, so a value set there applies to a manual
    ``docker exec`` run too (#1393). A value that is not a
    whole number >= 0 falls back to the default and logs
    ``briefing_ready_window_invalid``.
    """
    raw = os.environ.get(BRIEFING_READY_WINDOW_ENV, "").strip()
    if not raw:
        return BRIEFING_READY_WINDOW_DEFAULT_DAYS
    try:
        days = int(raw)
    except ValueError:
        days = -1
    if days < 0:
        log_event(
            "briefing_ready_window_invalid",
            value=raw,
            default_days=BRIEFING_READY_WINDOW_DEFAULT_DAYS,
        )
        return BRIEFING_READY_WINDOW_DEFAULT_DAYS
    return days


def reap_briefing_ready_stale(conn: sqlite3.Connection) -> int:
    """Reset briefing_ready jobs older than the decision window to ``scored``.

    The window is :func:`briefing_ready_window_days` (default 14 days; ``0``
    disables the reset). A briefing the operator never decided on isn't
    dead — ``prep_folder_path`` is preserved, so the dashboard keeps the
    briefing link and a re-flag resurfaces the existing briefing instead of
    re-paying Phase A (#1222). This reaper only takes the row out of the
    dashboard's awaiting-decision state.

    Distinct from :func:`reap_prep_phase_b`: this one is time-since-stage,
    not subprocess-stuck. No ``background_tasks`` row to mark failed —
    Phase A already finished cleanly; only the operator's decision is
    overdue. Uses ``jobs.stage_updated`` as the age signal.

    A job with a ``prep_queue`` row is skipped (#1523): its Write is waiting for a
    slot or for the user to start it, and a reset would drop it from the queue.
    """
    window_days = briefing_ready_window_days()
    if window_days == 0:
        return 0
    cutoff = (datetime.now(UTC) - timedelta(days=window_days)).isoformat()
    stale = conn.execute(
        f"SELECT id FROM jobs WHERE stage='briefing_ready' AND stage_updated < ? AND NOT {queued_sql('jobs.id')}",
        (cutoff,),
    ).fetchall()
    count = 0
    for row in stale:
        if reset_briefing_ready_to_scored(conn, row["id"], reason=_BRIEFING_STALE_REASON):
            count += 1
    return count


def reap_interview_prep(conn: sqlite3.Connection) -> int:
    """Mark stuck `interview_prep` background_tasks failed.

    A run that is still alive (its recorded PID leads a group running this job's
    interview prep) is left running until :data:`INTERVIEW_PREP_HARD_CAP_MINUTES`
    and then stopped first. Its task stays ``running`` meanwhile, so no second
    run can start and pay for the same research (#1585).

    No stage reset — interview_prep doesn't move ``jobs.stage`` to a
    transient state the way prep does (`prep_in_progress`). The job
    remains in `interview` regardless of whether the artifact was
    generated. Marking the row failed surfaces the failure on the
    operator's status page.
    """
    timeout = KIND_TIMEOUT_MINUTES["interview_prep"]
    stuck = find_stuck(conn, kind="interview_prep", max_age_minutes=timeout)
    count = 0
    for row in stuck:
        pid, job_id = row["pid"], row["job_id"]
        message = f"watchdog: subprocess > {timeout}min — likely died (PID {pid})"
        if pid and _leads_this_jobs_prep(pid, job_id, INTERVIEW_SCRIPT_NAME):
            try:
                age = _task_age_minutes(row["started_at"])
            except (ValueError, TypeError):
                age = float("inf")  # an unreadable start time is never a reason to leave a run alive
            if age < INTERVIEW_PREP_HARD_CAP_MINUTES:
                log_event("watchdog_interview_prep_extended", job_id=job_id, task_id=row["id"], pid=pid)
                continue
            _stop_group(pid, job_id)
            if not _group_gone_within(pid, 1.0):  # a killed process takes a moment to go
                # The task is failed all the same: left ``running``, it would block the job for ever.
                log_event("watchdog_interview_prep_unstoppable", job_id=job_id, task_id=row["id"], pid=pid)
            message = f"watchdog: stopped after {INTERVIEW_PREP_HARD_CAP_MINUTES}min (PID {pid})"
        record_failed(conn, row["id"], error_message=message)
        log_event("interview_prep_watchdog_failed", task_id=row["id"], job_id=row["job_id"])
        count += 1
    return count


def reap_speculative_research(conn: sqlite3.Connection) -> int:
    """Mark stuck `speculative_research` rows failed; stamp speculative_requests.status='failed'.

    Two-surface update: ``background_tasks`` for the M6 audit trail,
    and ``speculative_requests`` for the existing status-page UI. The
    legacy ``fail_stuck_speculative`` heuristic this replaces only
    touched ``speculative_requests`` — losing visibility into "which
    PID? which start time?" Watchdog now writes both.
    """
    timeout = KIND_TIMEOUT_MINUTES["speculative_research"]
    stuck = find_stuck(conn, kind="speculative_research", max_age_minutes=timeout)
    count = 0
    for row in stuck:
        record_failed(
            conn,
            row["id"],
            error_message=f"watchdog: subprocess > {timeout}min — likely died (PID {row['pid']})",
        )
        # job_id stores the speculative_requests.id stringified.
        try:
            request_id = int(row["job_id"])
        except (TypeError, ValueError):
            log_event("speculative_research_watchdog_skip", task_id=row["id"], reason="invalid_job_id")
            continue
        try:
            conn.execute(
                """UPDATE speculative_requests
                   SET status='failed', error_message=?
                   WHERE id=? AND status='researching'""",
                (f"research timed out (>{timeout}min) — subprocess likely died", request_id),
            )
            conn.commit()
        except sqlite3.OperationalError:
            # Speculative table missing on a legacy stack — record the
            # background_tasks failure but skip the parallel update.
            pass
        log_event("speculative_research_watchdog_failed", task_id=row["id"], request_id=request_id)
        count += 1
    return count


def reap_podcast(conn: sqlite3.Connection) -> int:
    """Mark stuck `podcast` background_tasks failed.

    No stage reset — podcast generation doesn't move ``jobs.stage``.
    The ``background_tasks`` row is the only surface; marking it failed
    unblocks the per-job duplicate guard so the operator can retry.
    """
    timeout = KIND_TIMEOUT_MINUTES["podcast"]
    stuck = find_stuck(conn, kind="podcast", max_age_minutes=timeout)
    count = 0
    for row in stuck:
        record_failed(
            conn,
            row["id"],
            error_message=f"watchdog: podcast generation > {timeout}min — likely died",
        )
        log_event("podcast_watchdog_failed", task_id=row["id"], job_id=row["job_id"])
        count += 1
    return count


def reap_study_materials(conn: sqlite3.Connection) -> int:
    """Mark stuck `study_guide` / `flashcards` background_tasks failed (#873).

    Mirrors :func:`reap_podcast`: on-demand study-guide / flashcard generation
    is synchronous in the request, so the only way a row stays ``running`` is a
    worker killed mid-generation. With no reap, ``find_active_for_subject``
    would keep returning that row — the per-job concurrency guard stays armed
    and the materials-page button shows "Generating…" forever. No stage reset:
    these kinds don't move ``jobs.stage``; the ``background_tasks`` row is the
    only surface. Marking it failed unblocks the duplicate guard so the
    operator can retry.
    """
    count = 0
    for kind in ("study_guide", "flashcards"):
        timeout = KIND_TIMEOUT_MINUTES[kind]
        for row in find_stuck(conn, kind=kind, max_age_minutes=timeout):
            record_failed(
                conn,
                row["id"],
                error_message=f"watchdog: {kind} generation > {timeout}min — likely died",
            )
            log_event("study_material_watchdog_failed", task_id=row["id"], job_id=row["job_id"], kind=kind)
            count += 1
    return count


def restore_referenced_speculative_folders(conn: sqlite3.Connection) -> int:
    """Bring back every referenced speculative research folder that is missing (#1483).

    A folder named by ``jobs.speculative_briefing_folder`` or a non-trashed
    ``speculative_requests.briefing_folder`` moves back from ``companies/.stale/``,
    or is rebuilt from the stored research, so the materials page and prep find
    it. A live path is never touched. Returns the number of folders restored.

    This pass never stops the run: a failure reading the names logs
    ``speculative_folder_restore_failed`` and returns 0, so the sweep and the
    ``watchdog_run`` event still happen. A failure on one folder logs the same
    event with that folder's name. Each repeats every run while the cause
    persists, and the health check counts it.
    """
    companies_dir = str(Path(BASE) / "companies")
    try:
        names = sorted(referenced_speculative_folder_names(conn))
    except Exception as e:  # noqa: BLE001 — this pass must not stop the watchdog
        log_event("speculative_folder_restore_failed", folder=None, error=f"{type(e).__name__}: {e}")
        return 0
    count = 0
    for name in names:
        try:
            result = restore_speculative_folder(conn, companies_dir, name)
        except Exception as e:  # noqa: BLE001 — one bad folder must not stop the watchdog
            log_event("speculative_folder_restore_failed", folder=name, error=f"{type(e).__name__}: {e}")
            continue
        if result in ("restored_from_stale", "rebuilt_from_db"):
            count += 1
    return count


def sweep_orphan_folders(conn: sqlite3.Connection) -> int:
    """Move orphan top-level folders in companies/ to companies/.stale/.

    An orphan is a top-level subdirectory (not starting with `_` or `.`) whose
    name no `jobs` row's `prep_folder_path` tracks at the top level of
    companies/ (matched by folder name, not exact path — see
    :func:`findajob.prep.quarantine.tracked_top_level_folder_names`) and no
    speculative research reference names (a job's `speculative_briefing_folder`,
    a non-trashed request's `briefing_folder`) AND whose
    mtime is older than ORPHAN_FOLDER_MIN_AGE_MIN. The age guard prevents
    sweeping a folder mid-prep — a slow in-flight run hasn't yet written
    prep_folder_path.

    Caused-by paths covered:
    - prep orchestrator exception handler nulls prep_folder_path but doesn't
      shutil.rmtree the partial folder.
    - reset_prep_to_scored() nulls prep_folder_path because at reset time
      it doesn't have outdir info.
    - Container kill / OOM during prep — process never wrote prep_folder_path
      to DB.

    Returns count of folders moved.
    """
    companies_dir = Path(BASE) / "companies"
    if not companies_dir.is_dir():
        return 0

    tracked_names = tracked_top_level_folder_names(conn)

    cutoff_ts = (datetime.now(UTC) - timedelta(minutes=ORPHAN_FOLDER_MIN_AGE_MIN)).timestamp()
    stale_dir = companies_dir / ".stale"

    count = 0
    for entry in companies_dir.iterdir():
        if not entry.is_dir():
            continue
        if entry.name.startswith(("_", ".")):
            continue
        # Matched by folder name, not exact path — survives a stale base
        # prefix on the stored path (e.g. an install-directory move).
        if entry.name in tracked_names:
            continue
        try:
            mtime = entry.stat().st_mtime
        except OSError:
            continue
        if mtime > cutoff_ts:
            continue  # too fresh — possibly an in-flight prep
        # Move to .stale/. mkdir is idempotent.
        stale_dir.mkdir(exist_ok=True)
        dst = stale_dir / entry.name
        if dst.exists():
            # Defensive: don't clobber an earlier sweep's same-named entry.
            log_event("orphan_folder_sweep_skipped", folder=entry.name, reason="dst_exists")
            continue
        try:
            shutil.move(str(entry), str(dst))
        except OSError as e:
            log_event("orphan_folder_sweep_failed", folder=entry.name, error=str(e))
            continue
        log_event("orphan_folder_swept", folder=entry.name)
        count += 1
    return count


def main() -> None:
    load_env()  # tunables such as FINDAJOB_BRIEFING_READY_WINDOW_DAYS when run by `docker exec` (#1393)
    with cron_event_span("watchdog"):
        conn = connect(DB_PATH, timeout=30)
        conn.row_factory = sqlite3.Row
        try:
            ended_count = reap_ended_prep(conn)  # first: it needs no age limit
            prep_count = reap_prep(conn)
            phase_b_count = reap_prep_phase_b(conn)
            stranded_count = reap_stranded_prep(conn)
            briefing_stale_count = reap_briefing_ready_stale(conn)
            interview_count = reap_interview_prep(conn)
            spec_count = reap_speculative_research(conn)
            podcast_count = reap_podcast(conn)
            study_materials_count = reap_study_materials(conn)
            spec_restored = restore_referenced_speculative_folders(conn)
            orphans = sweep_orphan_folders(conn)
        finally:
            conn.close()
        log_event(
            "watchdog_run",
            ended_prep_reset=ended_count,
            stale_reset=prep_count,
            prep_phase_b_failed=phase_b_count,
            stranded_prep_reset=stranded_count,
            briefing_ready_stale_reset=briefing_stale_count,
            interview_failed=interview_count,
            speculative_failed=spec_count,
            podcast_failed=podcast_count,
            study_materials_failed=study_materials_count,
            speculative_folders_restored=spec_restored,
            orphans_swept=orphans,
        )


if __name__ == "__main__":
    # Hold off while a restore swaps state (findajob.restore_lock).
    with state_job("watchdog"):
        main()
