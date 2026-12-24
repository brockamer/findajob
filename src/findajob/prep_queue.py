"""The prep queue (#1523): the only module that reads and writes ``prep_queue`` rows.

A row is one job waiting to be prepped. With no ``hold_reason`` it is **in line**, with one
it is **held**; ``id`` is the order. The ``prep_queue_leave`` trigger (migration 0031) also
deletes a row when its job changes stage or is archived. ``findajob.actions`` decides what may
queue and what starts, and this module imports nothing from it.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from findajob.audit import log_event
from findajob.background_tasks import FOLDER_TASK_KINDS, PREP_TASK_KINDS, running_task_sql
from findajob.db import connect

_SELECT = "SELECT id, job_id, action, queued_at, hold_reason, agreed FROM prep_queue"

Agreed = Literal["research", "all"]
"""What the user was told a Redo does: the research again and nothing deleted, or everything again (#1584)."""


@dataclass(frozen=True)
class QueueEntry:
    id: int
    job_id: str
    action: str
    """``research``, ``write``, ``redo`` or ``bring_back``."""
    queued_at: str
    hold_reason: str | None
    """``budget``, ``credit``, or ``None`` for a row in line."""
    agreed: str | None = None
    """An :data:`Agreed` for a Redo. ``None`` for another action, or a Redo queued before migration 0034."""


def queued_sql(job_ref: str) -> str:
    """SQL boolean: the job named by ``job_ref`` has a row, in line or held.

    ``job_ref`` is a SQL fragment, as for :func:`findajob.background_tasks.running_prep_sql`: ``'?'`` or ``'jobs.id'``.
    A bare ``'id'`` would name the queue's own column.
    """
    return f"EXISTS (SELECT 1 FROM prep_queue WHERE job_id = {job_ref})"


def in_line_sql(job_ref: str) -> str:
    """SQL boolean: the job named by ``job_ref`` has a row in line. See :func:`queued_sql`."""
    return f"EXISTS (SELECT 1 FROM prep_queue WHERE job_id = {job_ref} AND hold_reason IS NULL)"


def order_sql(job_ref: str) -> str:
    """ORDER BY terms for queue order: jobs with no row first, then in line, then held, each by row id.

    Follow them with the order for the jobs with no row. ``job_ref`` as for :func:`queued_sql`.
    """
    row = f"FROM prep_queue WHERE job_id = {job_ref}"
    return f"COALESCE((SELECT 1 + (hold_reason IS NOT NULL) {row}), 0), (SELECT id {row})"


# The queue's action -> the kinds of running task of the same job that refuse its start, here and in the claim
# (:func:`findajob.actions.claim_prep_slot`). An interview-prep run can be buying the company research that
# ``research`` and ``bring_back`` would buy again (#1614). A Redo deletes the folder the others write into.
BLOCKED_BY: dict[str, tuple[str, ...]] = {
    "research": (*PREP_TASK_KINDS, "interview_prep"),
    "bring_back": (*PREP_TASK_KINDS, "interview_prep"),
    "write": PREP_TASK_KINDS,
    "redo": (*PREP_TASK_KINDS, *FOLDER_TASK_KINDS),
}


def add(db: sqlite3.Connection, job_id: str, action: str, stage: str, agreed: Agreed | None = None) -> bool:
    """Put a job at the back of the line and commit. ``True`` when a row was added.

    One statement requires the job to be at ``stage`` (the one the caller read), not archived
    and with no running task that refuses this action (:data:`BLOCKED_BY`). ``False`` means one of
    those no longer holds, or the job already has a row, which keeps its action, what was agreed and
    its place.

    A Redo needs ``agreed``, written by the same statement, because its start may delete drafts only
    when the user was told so (#1584). A Redo without it, or another action with it, raises.
    """
    if (action == "redo") != (agreed is not None):
        raise ValueError(f"prep_queue.add: action {action!r} with agreed={agreed!r}")
    # An unknown action goes on to the table's CHECK, which refuses it.
    blocked_by = BLOCKED_BY.get(action, PREP_TASK_KINDS)
    cur = db.execute(
        "INSERT INTO prep_queue (job_id, action, agreed) "
        "SELECT id, ?, ? FROM jobs WHERE id = ? AND stage = ? AND archived_at IS NULL "
        f"AND NOT {running_task_sql('jobs.id', blocked_by)} "
        "ON CONFLICT(job_id) DO NOTHING",  # not OR IGNORE: that would also hide an unknown action
        (action, agreed, job_id, stage),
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


def remove_entry(db: sqlite3.Connection, queue_id: int) -> bool:
    """Delete the row with this id and commit. A row the same job has queued since is another id, and stays."""
    cur = db.execute("DELETE FROM prep_queue WHERE id = ?", (queue_id,))
    db.commit()
    return cur.rowcount == 1


def hold(db: sqlite3.Connection, queue_ids: Iterable[int], reason: str) -> int:
    """Hold those of ``queue_ids`` still in line, for ``budget`` or ``credit``. The caller commits."""
    sql = "UPDATE prep_queue SET hold_reason = ? WHERE id = ? AND hold_reason IS NULL"
    return sum(db.execute(sql, (reason, queue_id)).rowcount for queue_id in queue_ids)


def hold_line_for_credit(db_path: str | Path) -> None:
    """A prep process was just refused for no credit (402): hold every row in line, at once.

    Called before that run ends, so the slot it frees starts nothing. It holds whatever is in line
    now, jobs the user has just released included: a 402 is fresh evidence, whenever the run began.
    Rows queued later are in line as normal. On its own connection, in one short transaction.
    Never raises: a locked or broken database is logged and the prep goes on.
    """
    try:
        conn = connect(db_path)
        try:
            cur = conn.execute("UPDATE prep_queue SET hold_reason = 'credit' WHERE hold_reason IS NULL")
            conn.commit()
        finally:
            conn.close()
        if cur.rowcount:
            log_event("prep_queue_held", reason="credit", count=cur.rowcount, source="payment_refused")
    except Exception as e:  # noqa: BLE001 - the queue must never break a prep
        try:
            log_event("prep_queue_hold_failed", reason="credit", error=f"{type(e).__name__}: {e}")
        except Exception:  # noqa: BLE001
            pass


def release(db: sqlite3.Connection, queue_ids: Iterable[int]) -> int:
    """Put those of ``queue_ids`` that are held back in line, each at its own place. The caller commits.

    By id, so a row held since the caller read the queue stays held. Returns how many were released.
    """
    sql = "UPDATE prep_queue SET hold_reason = NULL WHERE id = ? AND hold_reason IS NOT NULL"
    return sum(db.execute(sql, (queue_id,)).rowcount for queue_id in queue_ids)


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
