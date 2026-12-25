"""Audit-log writes and structured event logging.

Two related concerns landed here together because they share the same
operational role: persisting a record of what the pipeline did.

- :func:`log_event` appends one JSON-line to ``logs/pipeline.jsonl``.
  Used everywhere — fetchers, scoring, prep, web routes — for any
  observable event worth surfacing to the operator's tail / health-check
  pipeline. Size-bounded via a custom inline rotator (see below) — the
  file caps at 5 MB, rotates to gzipped ``pipeline.jsonl.N.gz`` siblings
  keeping the most recent 6, with anything older than 90 days swept.
- :func:`read_events` reads that log back from a given time on, older
  files included. Every reader of a time window uses it.
- :func:`write_audit` inserts one row into ``audit_log`` for every
  ``jobs.*`` field transition. Used by ``findajob.actions`` (every web
  POST handler) and the watchdog. Provides the durable trail that the
  ``/audit/`` page renders.

Rotation design (#8) — custom inline rather than
``logging.handlers.RotatingFileHandler``. Three of the four features we
need (gzip on rotation, 90-day mtime sweep, test-monkeypatch-compatible
``LOG_PATH`` resolution) require custom hooks anyway, and stdlib's
per-process open file handle would introduce a multi-process race the
existing open-append-close pattern avoids. The hot path stays
open-append-close so POSIX ``O_APPEND`` atomicity guarantees no lock is
needed there; the rare rotation block is serialized across processes
with a non-blocking ``fcntl.flock`` on a sidecar lock file.

The :func:`cron_event_span` context manager wraps a cron entry point's
main() so every run emits paired ``cron_started`` / ``cron_finished``
events with the cron slug. The web ``/tools/`` trigger panel and the
pipeline log viewer both read these events.

Extracted from ``utils.py`` in M4.E2.I2 (#550). #8 added rotation in 2026-05.
"""

from __future__ import annotations

import fcntl
import gzip
import json
import os
import shutil
import sqlite3
import time
import zlib
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path

from findajob.paths import BASE

LOG_PATH: str = f"{BASE}/logs/pipeline.jsonl"

_MAX_BYTES = 5 * 1024 * 1024
_BACKUP_COUNT = 6
_RETENTION_SECONDS = 90 * 24 * 60 * 60


def _rotate(path: str) -> None:
    """Shift existing ``.N.gz`` backups up, gzip the current file to
    ``.1.gz``, then sweep any backup older than 90 days.

    Caller must hold the rotation flock. Safe to re-enter — if another
    process rotated between the caller's size check and lock
    acquisition, ``_maybe_rotate`` re-checks size under the lock and
    short-circuits before calling this.
    """
    for i in range(_BACKUP_COUNT, 0, -1):
        src = f"{path}.{i}.gz"
        if i == _BACKUP_COUNT:
            if os.path.exists(src):
                os.remove(src)
            continue
        dst = f"{path}.{i + 1}.gz"
        if os.path.exists(src):
            os.replace(src, dst)
    staging = f"{path}.1"
    try:
        os.replace(path, staging)
    except FileNotFoundError:
        return
    target = f"{path}.1.gz"
    with open(staging, "rb") as f_in, gzip.open(target, "wb") as f_out:
        shutil.copyfileobj(f_in, f_out)
    os.remove(staging)
    cutoff = time.time() - _RETENTION_SECONDS
    log_dir = Path(path).parent
    base_name = Path(path).name
    for entry in log_dir.glob(f"{base_name}.*.gz"):
        try:
            if entry.stat().st_mtime < cutoff:
                entry.unlink()
        except OSError:
            continue


def _maybe_rotate(path: str) -> None:
    """Size-check ``path`` and rotate under a non-blocking flock.

    Returns immediately if size is under threshold, the file is missing,
    or another process is already rotating. The flock is sidecar
    (``<path>.rotate.lock``) so the hot append path never contends.
    """
    try:
        if os.path.getsize(path) < _MAX_BYTES:
            return
    except OSError:
        return
    lock_path = f"{path}.rotate.lock"
    try:
        lock_fd = os.open(lock_path, os.O_WRONLY | os.O_CREAT, 0o644)
    except OSError:
        return
    try:
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        try:
            if os.path.getsize(path) < _MAX_BYTES:
                return
        except OSError:
            return
        _rotate(path)
    finally:
        os.close(lock_fd)


def log_event(event_type: str, **kwargs: object) -> None:
    entry = {"ts": datetime.now(UTC).isoformat(), "event": event_type, **kwargs}
    os.makedirs(os.path.dirname(LOG_PATH), exist_ok=True)
    _maybe_rotate(LOG_PATH)
    with open(LOG_PATH, "a") as f:
        f.write(json.dumps(entry) + "\n")


def _keep_since(lines: Iterable[str], since: str, events: list[dict]) -> bool:
    """Append the events with ``ts >= since``; return whether an older one was seen.

    An older event is dropped as its line is read, so only the window is held in memory. A line that
    is not valid JSON, not an object or without a text ``ts`` is skipped.
    """
    older = False
    for line in lines:
        try:
            e = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(e, dict) or not isinstance(e.get("ts"), str):
            continue
        if e["ts"] >= since:
            events.append(e)
        else:
            older = True
    return older


def _rotation_mark(path: str) -> tuple[object, ...]:
    """What changes at each step of :func:`_rotate`: whether ``.1`` exists, and which file each ``.N.gz`` is.

    The live file's inode cannot serve: ``_rotate`` deletes the old live
    file's last name and the next write can reuse its inode number.
    """
    marks: list[object] = [os.path.exists(f"{path}.1")]
    for number in range(1, _BACKUP_COUNT + 1):
        try:
            st = os.stat(f"{path}.{number}.gz")
            marks.append((st.st_ino, st.st_size, st.st_mtime_ns))
        except OSError:
            marks.append(None)
    return tuple(marks)


def _read_rotated(path: str, number: int, since: str, events: list[dict]) -> bool:
    """:func:`_keep_since` over rotated file ``number``; a missing file gives ``False``.

    While ``.1`` exists it is the complete copy and ``.1.gz`` may be half-written, so ``.1`` wins. A
    damaged (zlib.error) or truncated (EOFError) file keeps what was read before the fault, and never
    hides the other files' events.
    """
    try:
        if number == 1:
            try:
                with open(f"{path}.1", encoding="utf-8", errors="replace") as f:
                    return _keep_since(f, since, events)
            except FileNotFoundError:
                pass  # no rotation is running, or it has just finished: ``.1.gz`` is complete
        with gzip.open(f"{path}.{number}.gz", "rt", encoding="utf-8", errors="replace") as f:
            return _keep_since(f, since, events)
    except (OSError, EOFError, zlib.error):
        return False  # go on: how far back the damaged file reached is not known


def _read_window(path: str, since: str) -> list[dict]:
    """One pass over the files, newest first, up to the first one that reaches back before ``since``."""
    files: list[list[dict]] = [[]]
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            reached = _keep_since(f, since, files[0])
    except FileNotFoundError:
        reached = False
    for number in range(1, _BACKUP_COUNT + 1):
        if reached:
            break
        # A missing number is not the end: during a rotation ``.1.gz`` has already moved to ``.2.gz``.
        files.append([])
        reached = _read_rotated(path, number, since, files[-1])
    return [e for events in reversed(files) for e in events]


def read_events(since: str, path: str | None = None) -> list[dict]:
    """The log's events with ``ts >= since``, oldest first, rotated files included (#1541, #1545).

    ``since`` is a time in :func:`log_event`'s ``ts`` format and ``path`` the live file (default
    ``LOG_PATH``, read at call time). It opens the live file first and then older ones, and stops at the
    first file that holds an event before ``since``: every file behind that one is older still. A missing
    live file is empty; one that cannot be read raises ``OSError``.

    A rotation during the read can skip events or read them twice. When the rotated files change across
    a pass, it reads again, up to three times: a retry can itself land inside the rotation it follows.
    """
    log = path or LOG_PATH
    before = _rotation_mark(log)
    for _ in range(3):
        events = _read_window(log, since)
        after = _rotation_mark(log)
        if after == before:
            break
        before = after
    return events


def write_audit(
    conn: sqlite3.Connection,
    job_id: str,
    field_changed: str,
    old_value: object,
    new_value: object,
    *,
    changed_by: str | None = None,
    commit: bool = True,
) -> None:
    if changed_by is not None:
        conn.execute(
            "INSERT INTO audit_log (job_id, field_changed, old_value, new_value, changed_by) VALUES (?, ?, ?, ?, ?)",
            (
                job_id,
                field_changed,
                str(old_value) if old_value is not None else None,
                str(new_value),
                changed_by,
            ),
        )
    else:
        conn.execute(
            "INSERT INTO audit_log (job_id, field_changed, old_value, new_value) VALUES (?, ?, ?, ?)",
            (job_id, field_changed, str(old_value) if old_value is not None else None, str(new_value)),
        )
    if commit:
        conn.commit()


@contextmanager
def cron_event_span(cron_name: str) -> Iterator[None]:
    """Emit paired cron_started + cron_finished events around a cron run.

    Args:
        cron_name: Slug matching the entry in
            :data:`findajob.web.cron_registry.CRON_TILES`.

    Emits ``cron_finished`` with ``status='failed'`` on any exception
    and re-raises. SIGKILL leaves a dangling ``cron_started``; the web
    layer's ``is_currently_running`` helper applies a max-runtime
    ceiling per cron so leaked starts self-clear (see spec §4.3).
    """
    log_event("cron_started", cron=cron_name)
    status = "succeeded"
    try:
        yield
    except BaseException:
        status = "failed"
        raise
    finally:
        log_event("cron_finished", cron=cron_name, status=status)
