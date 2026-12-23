"""The prep queue (#1523): the only module that reads and writes ``prep_queue`` rows.

A row is one job waiting to be prepped. With no ``hold_reason`` it is **in line**, with one
it is **held**; ``id`` is the order. The ``prep_queue_leave`` trigger (migration 0029) also
deletes a row when its job changes stage or is archived. SQL only: ``findajob.actions``
decides what may queue and what starts, and this module imports nothing from it.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass

from findajob.background_tasks import running_prep_sql

_SELECT = "SELECT id, job_id, action, queued_at, hold_reason FROM prep_queue"


@dataclass(frozen=True)
class QueueEntry:
    id: int
    job_id: str
    action: str
    """``research``, ``write``, ``redo`` or ``bring_back``."""
    queued_at: str
    hold_reason: str | None
    """``budget``, ``credit``, or ``None`` for a row in line."""


def queued_sql(job_ref: str) -> str:
    """SQL boolean: the job named by ``job_ref`` has a row, in line or held.

    ``job_ref`` is a SQL fragment, as for :func:`running_prep_sql`: ``'?'`` or ``'jobs.id'``.
    A bare ``'id'`` would name the queue's own column.
    """
    return f"EXISTS (SELECT 1 FROM prep_queue WHERE job_id = {job_ref})"


def in_line_sql(job_ref: str) -> str:
    """SQL boolean: the job named by ``job_ref`` has a row in line. See :func:`queued_sql`."""
    return f"EXISTS (SELECT 1 FROM prep_queue WHERE job_id = {job_ref} AND hold_reason IS NULL)"


def add(db: sqlite3.Connection, job_id: str, action: str, stage: str) -> bool:
    """Put a job at the back of the line and commit. ``True`` when a row was added.

    One statement requires the job to be at ``stage`` (the one the caller read), not archived
    and with no running prep task. ``False`` means one of those no longer holds, or the job
    already has a row, which keeps its action and place.
    """
    cur = db.execute(
        "INSERT OR IGNORE INTO prep_queue (job_id, action) "
        "SELECT id, ? FROM jobs WHERE id = ? AND stage = ? AND archived_at IS NULL "
        f"AND NOT {running_prep_sql('jobs.id')}",
        (action, job_id, stage),
    )
    db.commit()
    return cur.rowcount == 1


def remove(db: sqlite3.Connection, job_id: str, *, action: str | None = None) -> bool:
    """Delete a job's row and commit. With ``action``, only a row asking for it."""
    cur = db.execute(
        "DELETE FROM prep_queue WHERE job_id = ? AND (? IS NULL OR action = ?)",
        (job_id, action, action),
    )
    db.commit()
    return cur.rowcount == 1


def clear(db: sqlite3.Connection) -> int:
    """Delete every row, held ones included, and return how many. The caller commits."""
    return db.execute("DELETE FROM prep_queue").rowcount


def rows(db: sqlite3.Connection) -> list[QueueEntry]:
    """Every row, in line and held, in queue order."""
    return [QueueEntry(*r) for r in db.execute(f"{_SELECT} ORDER BY id")]


def entry(db: sqlite3.Connection, job_id: str) -> QueueEntry | None:
    row = db.execute(f"{_SELECT} WHERE job_id = ?", (job_id,)).fetchone()
    return None if row is None else QueueEntry(*row)


def places(db: sqlite3.Connection) -> dict[str, int]:
    """``job_id`` -> how many rows in line are ahead of it. Held rows are not counted or listed."""
    in_line = db.execute("SELECT job_id FROM prep_queue WHERE hold_reason IS NULL ORDER BY id")
    return {r[0]: ahead for ahead, r in enumerate(in_line)}


def anyone_in_line(db: sqlite3.Connection, *, but: str | None = None) -> bool:
    """True when a job other than ``but`` is in line. Held rows do not count."""
    row = db.execute(
        "SELECT 1 FROM prep_queue WHERE hold_reason IS NULL AND (? IS NULL OR job_id != ?) LIMIT 1",
        (but, but),
    ).fetchone()
    return row is not None
