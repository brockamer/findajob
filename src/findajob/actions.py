#!/usr/bin/env python3
"""Stage-transition actions for the job pipeline.

All state transitions that move a job between stages, move its prep folder,
or drop marker files live here. Invoked from `scripts/watchdog.py` and from
the web POST handlers in `findajob.web.routes.board_actions`.

Every function takes an open `sqlite3.Connection` as its first argument and,
by default, commits itself. Helpers that touch the filesystem (folder moves,
marker file creation/deletion) accept a kwarg-only ``deferred_fs`` list so
callers can compose multiple writes into one atomic transaction:

- When ``deferred_fs is None`` (default, single-call), the helper runs its
  DB writes, calls ``conn.commit()``, and then executes its filesystem ops
  inline. Failure to commit leaves the filesystem untouched; failure of an
  fs op leaves the DB authoritative (cosmetic disk artifact at worst).
- When ``deferred_fs`` is a list, the helper appends its filesystem ops as
  zero-arg closures to that list and does NOT commit. The caller owns the
  transaction: call ``conn.commit()`` first, then execute each closure.
  Used by ``reattribute_from_archive`` for atomic source-and-target updates.

This replaces the older ``commit=False`` kwarg from #707. The two concerns
(transaction ownership + fs deferral) collapsed into one kwarg because every
caller that wanted ``commit=False`` also needed fs deferral to be meaningful
in a rollback (#709).

Functions retain their existing return values (`bool` for folder-moved,
`str` for restored-stage, `None` elsewhere).
"""

import glob
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import uuid
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from findajob import posting_checks, prep_queue, search_pause
from findajob.audit import log_event, write_audit
from findajob.background_tasks import (
    FOLDER_TASK_KINDS,
    PREP_TASK_KINDS,
    TASK_ID_ENV_VAR,
    prep_run_guard,
    record_failed,
    record_not_started,
    record_start,
    record_start_if_idle,
    running_prep_sql,
    running_task_sql,
)
from findajob.classification import posting_missing
from findajob.list_digest import list_digest
from findajob.paths import BASE, IMAGE_ROOT, resolve_prep_folder
from findajob.prep.briefing import research_state
from findajob.prep.failure_words import RedoStanding, _drafts_failed_body, _redo_failed_body, _research_failed_body
from findajob.prep.redo import _APPLIED_SNAPSHOT_RE, folder_contents
from findajob.score_basis import base_score
from findajob.timeutil import day_window_start_utc, parse_utc

if TYPE_CHECKING:
    from findajob.interview.research import InterviewResearch
    from findajob.spend_ceiling import LaunchGateRefusal

FsOp = Callable[[], None]


def _log_quietly(event: str, **fields: object) -> None:
    """:func:`log_event` that never raises. Between a prep claim and its launch, and in the prep
    queue: an unwritable log there would strand a claimed job or stop the line (#1523)."""
    try:
        log_event(event, **fields)
    except Exception:  # noqa: BLE001
        pass


def _prep_folder(stored: str | None) -> str | None:
    """A stored ``prep_folder_path`` mapped onto this layout's ``companies/`` (#1388).

    Reads the module's ``BASE`` at call time. The move helpers below write the
    resolved destination back, so a move heals the row.
    """
    return resolve_prep_folder(stored, os.path.join(BASE, "companies"))


def snapshot_applied_md_files(
    folder_path: str | os.PathLike[str],
    date: str | None = None,
) -> list[str]:
    """Copy every ``*.md`` in ``folder_path`` to ``{name}.applied-{date}.md`` siblings.

    Captures the as-sent state of generated materials at the moment of the
    apply transition (#210). The ``.applied-...`` siblings live alongside the
    original ``.md`` so later in-browser edits don't overwrite the snapshot.

    Args:
        folder_path: The materials folder (typically the moved-to-``_applied``
            destination). Returns ``[]`` if the path is not a directory.
        date: ``YYYY-MM-DD``. Defaults to today (UTC).

    Returns:
        List of created snapshot paths (absolute). Idempotent — existing
        ``*.applied-*.md`` files are never re-snapshotted, and existing
        snapshot targets for the given date are never overwritten.
    """
    folder = Path(folder_path)
    if not folder.is_dir():
        return []
    if date is None:
        date = datetime.now(UTC).strftime("%Y-%m-%d")

    created: list[str] = []
    for md in sorted(folder.glob("*.md")):
        if _APPLIED_SNAPSHOT_RE.search(md.name):
            continue
        snap = md.with_name(f"{md.stem}.applied-{date}.md")
        if snap.exists():
            continue
        shutil.copy2(md, snap)
        created.append(str(snap))
    return created


class StageMoved(Exception):
    """A guarded stage write matched no row: the stage changed, or a prep run started, since the caller read the row."""


def _stage_guard(expect_stage: str | None) -> tuple[str, tuple[str, ...]]:
    """SQL + params to AND into a stage ``UPDATE ... WHERE id=?`` on ``jobs``.

    ``None`` leaves the write unconditional. Otherwise the write lands only while the
    row is still at ``expect_stage`` and no prep task of the job runs.
    """
    if expect_stage is None:
        return "", ()
    return f" AND stage=? AND NOT {running_prep_sql('jobs.id')}", (expect_stage,)


def _require_landed(conn: sqlite3.Connection, cur: sqlite3.Cursor) -> None:
    """Raise :class:`StageMoved` when a guarded stage ``UPDATE`` matched no row.

    Nothing else has been written yet, so the commit only releases the no-op transaction.
    """
    if cur.rowcount == 0:
        conn.commit()
        raise StageMoved


def handle_rejection(
    conn: sqlite3.Connection,
    job: Any,
    reason: str,
    *,
    deferred_fs: list[FsOp] | None = None,
    expect_stage: str | None = None,
) -> bool:
    """Store rejection in DB, write to feedback_log, and move company folder to _rejected.

    Drops a marker file named ``REJECTED_{reason}_{date}.txt`` inside the moved
    folder. Returns True if a folder will be (or was) moved.

    Args:
        deferred_fs: When ``None`` (default), the helper commits the DB writes
            and then executes filesystem ops inline. When a list is passed,
            the helper appends fs ops to it as closures and does NOT commit;
            the caller must commit and then execute each closure. See module
            docstring.
        expect_stage: When given, the stage ``UPDATE`` lands only while the row
            is still at this stage and no prep task of the job runs; otherwise
            :class:`StageMoved` is raised before anything else is written. Only
            valid with ``deferred_fs=None``.
    """
    assert expect_stage is None or deferred_fs is None
    own_transaction = deferred_fs is None
    fs_ops: list[FsOp] = []

    now = datetime.now(UTC).isoformat()
    old_stage = job["stage"]
    guard, guard_params = _stage_guard(expect_stage)
    cur = conn.execute(
        "UPDATE jobs SET stage=?, reject_reason=?, updated_at=? WHERE id=?" + guard,
        ("rejected", reason, now, job["id"], *guard_params),
    )
    if expect_stage is not None:
        _require_landed(conn, cur)
    # jd_excerpt: first 500 chars of raw_jd_text for post-hoc analysis
    jd = conn.execute(
        "SELECT raw_jd_text, prep_folder_path, synthetic, relevance_score, llm_relevance_score, scored_by "
        "FROM jobs WHERE id=?",
        (job["id"],),
    ).fetchone()
    jd_excerpt = (jd["raw_jd_text"] or "")[:500] if jd and jd["raw_jd_text"] else ""
    from findajob.classification import is_synthetic_job  # local import to avoid circular at module load

    # Read the flag from this helper's own row: the web callers' SELECTs omit `synthetic`,
    # and is_synthetic_job reads a missing key as False (#1337).
    if not (jd is not None and is_synthetic_job(jd)):
        # The AI's score, not the learning trial's lowered one, read from this
        # transaction's own row (#1391).
        fb_score = base_score(jd["relevance_score"], jd["llm_relevance_score"], jd["scored_by"])
        conn.execute(
            """INSERT INTO feedback_log (job_id, title, company, relevance_score, reject_reason, jd_excerpt)
               VALUES (?, ?, ?, ?, ?, ?)""",
            (job["id"], job["title"], job["company"], fb_score, reason, jd_excerpt),
        )

    # Stage folder move + marker write as deferred fs ops; DB row gets the
    # post-move path eagerly so it commits atomically with the stage change.
    folder_moved = False
    folder = _prep_folder(jd["prep_folder_path"] if jd else None)
    if folder and os.path.isdir(folder):
        assert isinstance(folder, str)  # mypy narrowing — prep_folder_path is TEXT
        # Derive companies_root from the folder being moved rather than the
        # process-global `BASE`. See #716 for the BASE-relative isolation bug.
        rejected_dir = str(Path(folder).parent / "_rejected")
        folder_name = os.path.basename(folder)
        dest = os.path.join(rejected_dir, folder_name)
        safe_reason = re.sub(r"[^\w\s-]", "", reason).strip().replace(" ", "_")[:60]
        date_str = datetime.now().strftime("%Y-%m-%d")
        marker_path = os.path.join(dest, f"REJECTED_{safe_reason}_{date_str}.txt")
        src_folder: str = folder
        job_id: str = job["id"]

        def _move_and_mark(
            src: str = src_folder,
            d: str = dest,
            rd: str = rejected_dir,
            mp: str = marker_path,
            jid: str = job_id,
            fname: str = folder_name,
            r: str = reason,
        ) -> None:
            os.makedirs(rd, exist_ok=True)
            shutil.move(src, d)
            open(mp, "w").close()
            log_event("folder_moved_to_rejected", job_id=jid, folder=fname, reason=r)

        fs_ops.append(_move_and_mark)
        conn.execute("UPDATE jobs SET prep_folder_path=? WHERE id=?", (dest, job["id"]))
        folder_moved = True

    # Stage UPDATE + audit rows commit as one transaction (#958): no pre-commit, and
    # only the last write_audit commits, so the stage change is never durable without
    # its audit rows.
    write_audit(conn, job["id"], "stage", old_stage, "rejected", commit=False)
    write_audit(conn, job["id"], "reject_reason", "", reason, commit=own_transaction)
    log_event("job_rejected", job_id=job["id"], company=job["company"], title=job["title"], reason=reason)

    if deferred_fs is None:
        for op in fs_ops:
            op()
    else:
        deferred_fs.extend(fs_ops)
    return folder_moved


def handle_not_selected(
    conn: sqlite3.Connection,
    job: Any,
    reason: str,
    *,
    changed_by: str | None = None,
    deferred_fs: list[FsOp] | None = None,
) -> bool:
    """Company rejected the application. Sets stage=not_selected, drops a marker file.

    Never writes feedback_log; the shadow loop reads a company rejection only
    through ``findajob.outcomes`` (#1338).
    Folder stays in _applied/ (no move). Returns False (no folder moved).

    Args:
        changed_by: audit_log changed_by tag. ``None`` preserves the existing
            manual-flow behavior (audit row inserted without the column,
            falling through to the table default ``'system'``). Pass
            ``'gmail_rejection_detector'`` from the rejections-review confirm
            endpoint per spec §4.5.2 so the audit trail distinguishes
            operator-confirmed Gmail-detected rejections from manual flips.
        deferred_fs: When ``None`` (default), commits and runs the marker
            write inline. When a list, appends the marker write as a closure
            and does NOT commit. See module docstring.
    """
    own_transaction = deferred_fs is None
    fs_ops: list[FsOp] = []

    now = datetime.now(UTC).isoformat()
    old_stage = job["stage"]
    conn.execute(
        "UPDATE jobs SET stage=?, reject_reason=?, updated_at=? WHERE id=?",
        ("not_selected", reason, now, job["id"]),
    )

    # Stage marker write as a deferred fs op (folder stays in _applied/).
    jd = conn.execute("SELECT prep_folder_path FROM jobs WHERE id=?", (job["id"],)).fetchone()
    folder = _prep_folder(jd["prep_folder_path"] if jd else None)
    if folder and os.path.isdir(folder):
        assert isinstance(folder, str)  # mypy narrowing — prep_folder_path is TEXT
        safe_reason = re.sub(r"[^\w\s-]", "", reason).strip().replace(" ", "_")[:60]
        date_str = datetime.now().strftime("%Y-%m-%d")
        marker_path = os.path.join(folder, f"NOT_SELECTED_{safe_reason}_{date_str}.txt")
        folder_name = os.path.basename(folder)
        job_id: str = job["id"]

        def _write_marker(
            mp: str = marker_path,
            jid: str = job_id,
            fname: str = folder_name,
            r: str = reason,
        ) -> None:
            open(mp, "w").close()
            log_event("marker_added_not_selected", job_id=jid, folder=fname, reason=r)

        fs_ops.append(_write_marker)

    # Stage UPDATE + audit rows commit as one transaction (#958).
    write_audit(conn, job["id"], "stage", old_stage, "not_selected", changed_by=changed_by, commit=False)
    write_audit(conn, job["id"], "reject_reason", "", reason, changed_by=changed_by, commit=own_transaction)
    log_event("job_not_selected", job_id=job["id"], company=job["company"], title=job["title"], reason=reason)

    if deferred_fs is None:
        for op in fs_ops:
            op()
    else:
        deferred_fs.extend(fs_ops)
    return False


def handle_waitlist(
    conn: sqlite3.Connection,
    job: Any,
    *,
    deferred_fs: list[FsOp] | None = None,
    expect_stage: str | None = None,
) -> bool:
    """Move job to waitlisted stage and folder to _waitlisted/.

    Returns True if a folder will be (or was) moved, False otherwise. Does
    NOT write to feedback_log — waitlisting is not rejection.

    Args:
        deferred_fs: See module docstring.
        expect_stage: See :func:`handle_rejection`. Only valid with ``deferred_fs=None``.
    """
    assert expect_stage is None or deferred_fs is None
    own_transaction = deferred_fs is None
    fs_ops: list[FsOp] = []

    now = datetime.now(UTC).isoformat()
    old_stage = job["stage"]
    guard, guard_params = _stage_guard(expect_stage)
    cur = conn.execute(
        "UPDATE jobs SET stage=?, updated_at=? WHERE id=?" + guard, ("waitlisted", now, job["id"], *guard_params)
    )
    if expect_stage is not None:
        _require_landed(conn, cur)

    folder_moved = False
    jd = conn.execute("SELECT prep_folder_path FROM jobs WHERE id=?", (job["id"],)).fetchone()
    folder = _prep_folder(jd["prep_folder_path"] if jd else None)
    if folder and os.path.isdir(folder):
        assert isinstance(folder, str)  # mypy narrowing — prep_folder_path is TEXT
        waitlisted_dir = os.path.join(BASE, "companies", "_waitlisted")
        dest = os.path.join(waitlisted_dir, os.path.basename(folder))
        src_folder: str = folder
        folder_name = os.path.basename(folder)
        job_id: str = job["id"]

        def _move_to_waitlisted(
            src: str = src_folder,
            d: str = dest,
            wd: str = waitlisted_dir,
            jid: str = job_id,
            fname: str = folder_name,
        ) -> None:
            os.makedirs(wd, exist_ok=True)
            shutil.move(src, d)
            log_event("folder_moved_to_waitlisted", job_id=jid, folder=fname)

        fs_ops.append(_move_to_waitlisted)
        conn.execute("UPDATE jobs SET prep_folder_path=? WHERE id=?", (dest, job["id"]))
        folder_moved = True

    # Stage UPDATE + audit row commit as one transaction (#958): the lone write_audit
    # is the single commit (own_transaction), so the stage change carries its audit row.
    write_audit(conn, job["id"], "stage", old_stage, "waitlisted", commit=own_transaction)
    log_event("job_waitlisted", job_id=job["id"], company=job["company"], title=job["title"])

    if deferred_fs is None:
        for op in fs_ops:
            op()
    else:
        deferred_fs.extend(fs_ops)
    return folder_moved


def handle_reactivate(
    conn: sqlite3.Connection,
    job: Any,
    *,
    deferred_fs: list[FsOp] | None = None,
    expect_stage: str | None = None,
) -> bool:
    """Restore a waitlisted job to scored or materials_drafted.

    Returns True if a folder will be (or was) moved back.

    Args:
        deferred_fs: See module docstring.
        expect_stage: See :func:`handle_rejection`. Only valid with ``deferred_fs=None``.
    """
    assert expect_stage is None or deferred_fs is None
    own_transaction = deferred_fs is None
    fs_ops: list[FsOp] = []

    now = datetime.now(UTC).isoformat()
    jd = conn.execute("SELECT prep_folder_path FROM jobs WHERE id=?", (job["id"],)).fetchone()
    folder = _prep_folder(jd["prep_folder_path"] if jd else None)
    folder_moved = False
    guard, guard_params = _stage_guard(expect_stage)

    if folder and os.path.isdir(folder):
        assert isinstance(folder, str)  # mypy narrowing — prep_folder_path is TEXT
        dest = os.path.join(BASE, "companies", os.path.basename(folder))
        src_folder: str = folder

        def _move_from_waitlisted(src: str = src_folder, d: str = dest) -> None:
            shutil.move(src, d)

        fs_ops.append(_move_from_waitlisted)
        cur = conn.execute(
            "UPDATE jobs SET stage=?, prep_folder_path=?, updated_at=? WHERE id=?" + guard,
            ("materials_drafted", dest, now, job["id"], *guard_params),
        )
        if expect_stage is not None:
            _require_landed(conn, cur)
        new_stage = "materials_drafted"
        folder_moved = True
    else:
        cur = conn.execute(
            "UPDATE jobs SET stage=?, updated_at=? WHERE id=?" + guard, ("scored", now, job["id"], *guard_params)
        )
        if expect_stage is not None:
            _require_landed(conn, cur)
        new_stage = "scored"

    # Stage UPDATE + audit row commit as one transaction (#958).
    write_audit(conn, job["id"], "stage", "waitlisted", new_stage, commit=own_transaction)
    log_event("job_reactivated", job_id=job["id"], company=job["company"], title=job["title"], stage=new_stage)

    if deferred_fs is None:
        for op in fs_ops:
            op()
    else:
        deferred_fs.extend(fs_ops)
    return folder_moved


def change_reject_reason(conn: sqlite3.Connection, job: Any, new_reason: str, *, changed_by: str = "user") -> bool:
    """Change a rejected job's reason, keeping ``feedback_log`` in step (#1337).

    ``jobs.reject_reason``, the job's ``feedback_log`` rows and the audit row commit
    as one transaction. A job with no ``feedback_log`` row (a synthetic job, or one
    rejected before the table existed) simply has nothing to update there.

    Returns ``True`` when the reason changed, ``False`` (and writes nothing) when
    ``new_reason`` equals the current one.
    """
    old = job["reject_reason"] or ""
    if new_reason == old:
        return False
    conn.execute(
        "UPDATE jobs SET reject_reason=?, updated_at=datetime('now') WHERE id=?",
        (new_reason, job["id"]),
    )
    conn.execute("UPDATE feedback_log SET reject_reason=? WHERE job_id=?", (new_reason, job["id"]))
    write_audit(conn, job["id"], "reject_reason", old, new_reason, changed_by=changed_by, commit=False)
    conn.commit()
    return True


def notify_waitlist_resurface(conn: sqlite3.Connection, company: str) -> None:
    """If there are waitlisted jobs at this company, send a notification."""
    rows = conn.execute(
        "SELECT title FROM jobs WHERE company = ? AND stage = 'waitlisted' AND archived_at IS NULL", (company,)
    ).fetchall()
    if not rows:
        return
    titles = [r["title"] for r in rows]
    title = f"Waitlisted jobs at {company}"
    body = "You just rejected/withdrew from this company. Waitlisted roles:\n" + "\n".join(f"• {t}" for t in titles)
    subprocess.Popen(
        [sys.executable, f"{IMAGE_ROOT}/scripts/notify.py", "send-raw", title, body, "--kind", "waitlist_resurface"],
        start_new_session=True,
    )
    log_event("waitlist_resurface", company=company, count=len(titles))


# ── Archive: a flag on ``jobs.archived_at``, never a stage (#1465) ───────────

ARCHIVE_AUDIT_FIELD = "archived"
"""``audit_log.field_changed`` for an archive or bring-back write. Every reader of the stage
history filters ``field_changed='stage'``, so this field changes none of them."""


def _flip_archive(
    conn: sqlite3.Connection,
    job_ids: Sequence[str],
    *,
    archive: bool,
    batch: str | None,
    changed_by: str,
    event: str,
    commit: bool,
) -> list[str]:
    """Shared body of :func:`archive_jobs` and :func:`unarchive_jobs`: one conditional UPDATE per id."""
    if isinstance(job_ids, str | bytes):
        raise TypeError("job_ids must be a sequence of ids, not a single string")
    if archive:
        sql = "UPDATE jobs SET archived_at=?, archive_batch=? WHERE id=? AND archived_at IS NULL"
        old_value, new_value = "0", "1"
    else:
        sql = "UPDATE jobs SET archived_at=NULL, archive_batch=NULL WHERE id=? AND archived_at IS NOT NULL"
        old_value, new_value = "1", "0"
    now = datetime.now(UTC).isoformat()
    landed: list[str] = []
    try:
        for job_id in job_ids:
            params = (now, batch, job_id) if archive else (job_id,)
            if conn.execute(sql, params).rowcount != 1:
                continue
            # Explicit strings: write_audit stores str(new_value), so None would be stored as "None".
            write_audit(conn, job_id, ARCHIVE_AUDIT_FIELD, old_value, new_value, changed_by=changed_by, commit=False)
            landed.append(job_id)
        if commit:
            conn.commit()
    except Exception:
        if commit:
            conn.rollback()  # all or nothing: a caller that commits later must not persist half a batch
        raise
    if commit:
        # An event says a write landed, so it is logged only for a write this call committed.
        for job_id in landed:
            _log_archive_event(conn, event, job_id, batch)
    return landed


def _log_archive_event(conn: sqlite3.Connection, event: str, job_id: str, batch: str | None) -> None:
    try:
        row = conn.execute("SELECT title, company, stage FROM jobs WHERE id=?", (job_id,)).fetchone()
        if row is None:
            log_event(event, job_id=job_id, batch=batch)
        else:
            log_event(event, job_id=job_id, company=row[1], title=row[0], stage=row[2], batch=batch)
    except Exception:
        pass  # the writes are committed; a log failure must not hide that they landed


def archive_jobs(
    conn: sqlite3.Connection,
    job_ids: Sequence[str],
    *,
    batch: str | None = None,
    changed_by: str = "user",
    event: str = "job_archived",
    commit: bool = True,
) -> list[str]:
    """Archive jobs by id; return the ids whose write landed (#1465).

    One conditional ``UPDATE ... WHERE archived_at IS NULL`` per id, so a job already archived,
    or archived by a concurrent caller, is skipped and not returned. Each landed write adds one
    ``audit_log`` row (field ``archived``, ``0`` to ``1``) and one ``event`` log line. ``batch``
    is stored in ``archive_batch`` (:func:`request_archive_sweep` shares one id). ``job_ids`` is a
    sequence of ids; a bare string raises ``TypeError``.

    Writes no ``feedback_log`` row, no ``stage`` audit row, moves no folder and leaves ``stage``,
    ``stage_updated`` and ``updated_at`` alone.

    With ``commit=True`` (the default) all rows commit together, and an error rolls them all back
    before it is re-raised, so no half batch persists. A failing event log is swallowed: the writes
    are already committed. With ``commit=False`` the caller owns the transaction: the helper neither
    commits nor rolls back, and logs no event (the caller commits, then logs if it wants to).
    """
    return _flip_archive(conn, job_ids, archive=True, batch=batch, changed_by=changed_by, event=event, commit=commit)


def unarchive_jobs(
    conn: sqlite3.Connection,
    job_ids: Sequence[str],
    *,
    changed_by: str = "user",
    event: str = "job_unarchived",
    commit: bool = True,
) -> list[str]:
    """Bring archived jobs back by id; return the ids whose write landed (#1465).

    One conditional ``UPDATE ... WHERE archived_at IS NOT NULL`` per id, clearing ``archived_at``
    and ``archive_batch``. Each landed write adds one ``audit_log`` row (field ``archived``,
    ``1`` to ``0``) and one ``event`` log line. Touches nothing else, as :func:`archive_jobs`,
    and ``commit`` and a bare-string ``job_ids`` behave as they do there.
    """
    return _flip_archive(conn, job_ids, archive=False, batch=None, changed_by=changed_by, event=event, commit=commit)


# ── Archive sweep: every waiting job found N or more days ago, in one batch (#1466) ──

SWEEP_LISTS: dict[str, tuple[str, ...]] = {
    "waiting": ("scored", "manual_review"),
    "ready": ("briefing_ready", "materials_drafted"),
    "later": ("waitlisted",),
}
"""The lists a sweep can archive, in display order, with the stages each one holds. No other stage is
ever swept: a job still being looked at, one in prep, and one the operator applied to, passed on or
withdrew from all stay where they are."""

SWEEP_DEFAULT_LISTS = frozenset({"waiting", "ready"})
"""The lists ticked by default. ``later`` (waitlisted) is left alone unless the operator ticks it."""

SWEEP_DEFAULT_DAYS = 30
SWEEP_MAX_DAYS = 3650
SWEEP_CHANGED_BY = "archive_sweep"
"""``audit_log.changed_by`` for a sweep write and for its undo."""

SWEEP_BATCH_RE = re.compile(r"^sweep-[0-9a-f]{32}\Z")
"""A sweep's ``archive_batch``: ``sweep-`` and 32 hex digits. ``\\Z``, not ``$``: no trailing newline passes."""

# ``new_matches.NOT_DUPLICATE_SQL``, repeated because ``actions`` imports nothing from ``findajob.web``;
# ``tests/test_actions_archive_sweep.py`` pins the two equal.
_SWEEP_NOT_DUPLICATE_SQL = "(jobs.dupe_of IS NULL OR jobs.dupe_of = '')"

NOT_YET_APPLIED_STAGES: tuple[str, ...] = (
    "discovered",
    "enriched",
    "scored",
    "manual_review",
    "waitlisted",
    "prep_in_progress",
    "briefing_ready",
    "materials_drafted",
)
"""The stages of a job not yet applied to. A closed posting shows its "Closed" pill at these
(``findajob.web.posting_state``)."""

CLOSED_CHANGED_BY = "archive_closed"
"""``audit_log.changed_by`` for archiving closed jobs and for its undo."""

CLOSED_BATCH_RE = re.compile(r"^closed-[0-9a-f]{32}\Z")
"""The ``archive_batch`` of jobs archived because their posting closed: ``closed-`` and 32 hex digits."""

# ``prep_in_progress`` is left out by stage, not only by its task: the prep claim commits the stage
# before the task row exists.
_CLOSED_STAGES_SQL = ", ".join(f"'{s}'" for s in NOT_YET_APPLIED_STAGES if s != "prep_in_progress")

# The few closed postings drive the query and each job is looked up by its id. SQLite 3.50 does that
# without the ``+`` too; it only keeps another version from reading every job in those stages.
CLOSED_JOBS_SQL = (
    "jobs.id IN (SELECT pc.job_id FROM posting_checks pc WHERE pc.closed_at IS NOT NULL) "
    f"AND +jobs.stage IN ({_CLOSED_STAGES_SQL}) "
    f"AND jobs.archived_at IS NULL AND {_SWEEP_NOT_DUPLICATE_SQL} AND jobs.synthetic = 0 "
    f"AND NOT {running_prep_sql('jobs.id')} "
    f"AND NOT {prep_queue.queued_sql('jobs.id')}"
)
"""A condition on ``jobs``, with no bound params: the job's posting closed and the job can be archived
for that. The Next steps card, the All jobs "Posting closed" filter and the click all read this one.

A job not yet applied to, not archived, not a duplicate, not synthetic, with no prep running and not
waiting in the prep queue: archiving a waiting job would take it out of the queue
(``prep_queue_leave``), and Undo could not put it back. It joins when it leaves the queue."""

# The index (0032) holds every column of the condition, so the long posting text is not read (#1593).
_CLOSED_IDS_SQL = f"SELECT jobs.id FROM jobs INDEXED BY idx_jobs_closed WHERE {CLOSED_JOBS_SQL} ORDER BY jobs.id"


@dataclass(frozen=True)
class SweepResult:
    """Outcome of a batch archive or its undo: :func:`request_archive_sweep`,
    :func:`request_archive_closed` and the two undo gates.

    ``done``: ``count`` jobs were written under ``batch``. ``nothing``: no job matched, nothing was
    written (``batch`` is the asked-for batch on an undo, ``None`` on an archive). ``busy``: another
    writer held the database, nothing was written. ``not_found``: an undo was asked for a batch id
    of the wrong kind; no query ran. ``changed`` (closed jobs only): the jobs that match are not the
    ones the page showed; nothing was written.
    """

    outcome: Literal["done", "nothing", "busy", "not_found", "changed"]
    batch: str | None = None
    count: int = 0


def _sweep_where(stages: Sequence[str], cutoff: str, *, any_age: bool = False) -> tuple[str, tuple[str, ...]]:
    """The one filter for the preview counts and the confirm: ``(condition, params)`` on ``jobs``.

    A job matches when it is in one of ``stages``, is not archived, is not a duplicate, has no
    running prep task, and was found before ``cutoff`` (a naive-UTC string). ``datetime()`` reads
    both ``created_at`` formats in the table (``YYYY-MM-DD HH:MM:SS`` and ISO with ``T`` and an
    offset) as UTC; a NULL ``created_at`` gives NULL, which is never ``< ?``, so it is never swept.
    ``any_age`` drops the age condition and ``cutoff`` is not read (#1468).
    """
    marks = ", ".join("?" for _ in stages)
    where = (
        f"jobs.stage IN ({marks}) AND jobs.archived_at IS NULL AND {_SWEEP_NOT_DUPLICATE_SQL} "
        f"AND NOT {running_prep_sql('jobs.id')}"
    )
    if any_age:
        return where, tuple(stages)
    return f"{where} AND datetime(jobs.created_at) < ?", (*stages, cutoff)


def _sweep_cutoff(days: int, now: datetime | None) -> str:
    """Naive-UTC cutoff: a job found before it has read "N days ago" or more in the stack's local days."""
    if isinstance(days, bool) or not isinstance(days, int) or not 1 <= days <= SWEEP_MAX_DAYS:
        raise ValueError(f"days must be a whole number from 1 to {SWEEP_MAX_DAYS}, got {days!r}")
    return day_window_start_utc(days, now=now)


def archive_sweep_counts(
    db: sqlite3.Connection, days: int, *, now: datetime | None = None, any_age: bool = False
) -> dict[str, int]:
    """How many jobs a sweep of ``days`` days would archive from each list (the preview).

    One ``SELECT ... GROUP BY CASE`` with the filter the confirm uses. Every list is a key, ``0``
    when empty. Read-only. ``now`` is a test seam. ``days`` outside ``1..SWEEP_MAX_DAYS`` raises
    ``ValueError``. ``any_age`` counts every age, as the sweep does, and ignores ``days``.
    """
    cutoff = "" if any_age else _sweep_cutoff(days, now)
    all_stages = [stage for stages in SWEEP_LISTS.values() for stage in stages]
    where, params = _sweep_where(all_stages, cutoff, any_age=any_age)
    case_params: list[str] = []
    branches = []
    for name, stages in SWEEP_LISTS.items():
        branches.append(f"WHEN jobs.stage IN ({', '.join('?' for _ in stages)}) THEN ?")
        case_params.extend([*stages, name])
    rows = db.execute(
        f"SELECT CASE {' '.join(branches)} END AS list_name, COUNT(*) FROM jobs WHERE {where} GROUP BY list_name",
        (*case_params, *params),
    ).fetchall()
    counts = dict.fromkeys(SWEEP_LISTS, 0)
    for name, n in rows:
        counts[name] = n
    return counts


def is_locked_error(exc: sqlite3.OperationalError) -> bool:
    """True when another connection's write lock caused ``exc``, so a later try can succeed."""
    return "locked" in str(exc)


def _require_no_transaction(db: sqlite3.Connection, gate: str) -> None:
    """Refuse a connection with an open transaction: a batch gate takes and ends its own.

    A transaction of the caller's is not ours to join: the select would sit outside our lock and the
    commit would end the caller's work.
    """
    if db.in_transaction:
        raise RuntimeError(f"{gate} needs a connection with no open transaction")


def _log_batch(event: str, batch: str, count: int, **fields: object) -> None:
    try:
        log_event(event, batch=batch, count=count, **fields)
    except Exception:
        pass  # the writes are committed; a log failure must not hide that they landed


def _archive_batch(
    db: sqlite3.Connection,
    *,
    gate: str,
    select_sql: str,
    params: Sequence[object],
    prefix: str,
    changed_by: str,
    event: str,
    seen: str | None = None,
    **event_fields: object,
) -> SweepResult:
    """Archive the jobs ``select_sql`` names as one batch, under SQLite's write lock.

    ``BEGIN IMMEDIATE``, the select, :func:`archive_jobs` with ``commit=False``, one commit, then one
    ``event``. The batch id is ``prefix`` and 32 hex digits. With ``seen`` (the
    :func:`~findajob.list_digest.list_digest` of the ids a page showed), a selection that is not
    empty and has another digest is ``changed`` and nothing is written. The comparison is inside
    the lock, so nothing can move between it and the write.
    """
    _require_no_transaction(db, gate)
    batch = prefix + uuid.uuid4().hex
    try:
        db.execute("BEGIN IMMEDIATE")
        ids = [r[0] for r in db.execute(select_sql, params)]
        if ids and seen is not None and list_digest(ids) != seen:
            db.rollback()
            return SweepResult("changed")
        landed = archive_jobs(db, ids, batch=batch, changed_by=changed_by, commit=False) if ids else []
        db.commit()  # explicit: no path may leave the write lock held
    except sqlite3.OperationalError as exc:
        db.rollback()
        if not is_locked_error(exc):
            raise
        return SweepResult("busy")
    except Exception:
        db.rollback()
        raise
    if not landed:
        return SweepResult("nothing")
    _log_batch(event, batch, len(landed), **event_fields)
    return SweepResult("done", batch, len(landed))


def _undo_batch(
    db: sqlite3.Connection, batch: str, *, gate: str, batch_re: re.Pattern[str], changed_by: str, event: str
) -> SweepResult:
    """Bring back every job still archived under ``batch``, under SQLite's write lock.

    A ``batch`` that ``batch_re`` does not match is ``not_found`` and runs no query, so neither kind
    of batch can be undone through the other's gate.
    """
    if not isinstance(batch, str) or not batch_re.match(batch):
        return SweepResult("not_found")
    _require_no_transaction(db, gate)
    try:
        db.execute("BEGIN IMMEDIATE")
        ids = [
            r[0]
            for r in db.execute(
                "SELECT id FROM jobs WHERE archive_batch=? AND archived_at IS NOT NULL ORDER BY id", (batch,)
            )
        ]
        landed = unarchive_jobs(db, ids, changed_by=changed_by, commit=False) if ids else []
        db.commit()  # explicit: no path may leave the write lock held
    except sqlite3.OperationalError as exc:
        db.rollback()
        if not is_locked_error(exc):
            raise
        return SweepResult("busy", batch)
    except Exception:
        db.rollback()
        raise
    if not landed:
        return SweepResult("nothing", batch)
    _log_batch(event, batch, len(landed))
    return SweepResult("done", batch, len(landed))


def _batch_list(db: sqlite3.Connection, prefix: str, batch_re: re.Pattern[str]) -> list[tuple[str, int, str]]:
    """``(batch, count, archived_at)`` for every batch of one kind with a job still archived, newest first."""
    rows = db.execute(
        "SELECT archive_batch, COUNT(*), MIN(archived_at) AS at FROM jobs "
        "WHERE archived_at IS NOT NULL AND archive_batch LIKE ? "
        "GROUP BY archive_batch ORDER BY at DESC, archive_batch DESC",
        (prefix + "%",),
    ).fetchall()
    return [(r[0], r[1], r[2]) for r in rows if batch_re.match(r[0])]


def request_archive_sweep(
    db: sqlite3.Connection,
    days: int,
    lists: Sequence[str] | frozenset[str] | set[str],
    *,
    now: datetime | None = None,
    any_age: bool = False,
) -> SweepResult:
    """Archive every job in the ticked ``lists`` found ``days`` or more local days ago, as one batch (#1466).

    Takes ``BEGIN IMMEDIATE`` first, so SQLite's write lock is held from the select to the commit:
    no job can change stage, start prep or be archived in between. The ids come from a fresh
    ``SELECT`` with :func:`_sweep_where` (the filter the preview counts use), never from the
    preview. :func:`archive_jobs` then writes the flag, the ``archived`` audit row and the
    ``archive_batch`` (``sweep-`` plus 32 hex digits) for each, and one commit lands them all. One
    ``archive_sweep`` event follows the commit.

    ``days`` outside ``1..SWEEP_MAX_DAYS`` raises ``ValueError``; unknown list names are dropped;
    no ticked list, or no matching job, is ``nothing`` and writes nothing. A writer that holds the
    database past the connection's busy timeout rolls back and returns ``busy``. The connection
    must have no open transaction (``RuntimeError``). Any other error rolls back and is raised.

    Writes no ``feedback_log`` row and no ``stage`` audit row, moves no folder, and leaves
    ``stage``, ``stage_updated``, ``updated_at`` and ``prep_folder_path`` alone.

    ``any_age=True`` (accepting an offer, #1468) archives the matching jobs whenever they were
    found, including today and a job with no found date; ``days`` is then ignored.
    """
    cutoff = "" if any_age else _sweep_cutoff(days, now)
    _require_no_transaction(db, "request_archive_sweep")
    stages = [stage for name, stages in SWEEP_LISTS.items() if name in set(lists) for stage in stages]
    if not stages:
        return SweepResult("nothing")
    where, params = _sweep_where(stages, cutoff, any_age=any_age)
    return _archive_batch(
        db,
        gate="request_archive_sweep",
        select_sql=f"SELECT jobs.id FROM jobs WHERE {where} ORDER BY jobs.id",
        params=params,
        prefix="sweep-",
        changed_by=SWEEP_CHANGED_BY,
        event="archive_sweep",
        days=None if any_age else days,
        any_age=any_age,
        lists=sorted(set(lists) & SWEEP_LISTS.keys()),
    )


def request_undo_archive_sweep(db: sqlite3.Connection, batch: str) -> SweepResult:
    """Bring back every job a sweep archived and that is still archived under its batch id (#1466).

    A ``batch`` that is not a sweep id (:data:`SWEEP_BATCH_RE`) is ``not_found`` and runs no query.
    Otherwise it takes ``BEGIN IMMEDIATE``, selects ``archive_batch=? AND archived_at IS NOT NULL``
    and calls :func:`unarchive_jobs` with ``commit=False``, then commits and logs one
    ``archive_sweep_undone`` event. No job is left to bring back: ``nothing``. A busy writer rolls
    back and returns ``busy``; any other error rolls back and is raised; an open transaction on
    the connection is a ``RuntimeError``.

    Bringing a job back clears its ``archive_batch``, so a job brought back on its own is not in
    the batch any more; one archived again on its own has no batch, and one caught by a later sweep
    has that sweep's id. None of them is touched. Writes no ``feedback_log`` row and no ``stage``
    audit row, moves no folder, and leaves ``stage``, ``stage_updated`` and ``updated_at`` alone.
    """
    return _undo_batch(
        db,
        batch,
        gate="request_undo_archive_sweep",
        batch_re=SWEEP_BATCH_RE,
        changed_by=SWEEP_CHANGED_BY,
        event="archive_sweep_undone",
    )


def archive_sweeps(db: sqlite3.Connection) -> list[tuple[str, int, str]]:
    """Every sweep with at least one job still archived: ``(batch, count, archived_at)``, newest first.

    ``count`` is the jobs still archived under the batch (it drops when one is brought back on
    its own). ``archived_at`` is the batch's earliest stamp, as stored (an ISO UTC string; every
    row of a sweep shares one). A batch that is not a sweep id, and a job with no batch, are never
    listed. Read-only.
    """
    return _batch_list(db, "sweep-", SWEEP_BATCH_RE)


# ── Archive the jobs whose posting closed, as one batch (#1485) ────────────────


def closed_job_ids(db: sqlite3.Connection) -> list[str]:
    """The ids of the jobs :data:`CLOSED_JOBS_SQL` names, in id order. Read-only."""
    return [str(r[0]) for r in db.execute(_CLOSED_IDS_SQL)]


def request_archive_closed(db: sqlite3.Connection, seen: str) -> SweepResult:
    """Archive every job whose posting closed (:data:`CLOSED_JOBS_SQL`) as one batch (#1485).

    ``seen`` is the :func:`~findajob.list_digest.list_digest` of the job ids the page showed. The ids
    are selected again under the write lock. None is left: ``nothing``. Another set than the page's:
    ``changed``. Both write nothing, so no job the user was not told about is archived. Otherwise
    each job gets the archive flag, an ``archived`` audit row by :data:`CLOSED_CHANGED_BY` and the
    batch ``closed-`` plus 32 hex digits, which records why it was archived. One ``archive_closed``
    event follows the commit. ``busy``, the open-transaction ``RuntimeError`` and the rollback are
    as in :func:`request_archive_sweep`.

    Writes no ``feedback_log`` row and no ``stage`` audit row, moves no folder, leaves ``stage``,
    ``stage_updated``, ``updated_at`` and ``posting_checks`` alone, and calls nothing outside.
    """
    return _archive_batch(
        db,
        gate="request_archive_closed",
        select_sql=_CLOSED_IDS_SQL,
        params=(),
        prefix="closed-",
        changed_by=CLOSED_CHANGED_BY,
        event="archive_closed",
        seen=seen,
    )


def request_undo_archive_closed(db: sqlite3.Connection, batch: str) -> SweepResult:
    """Bring back every job still archived under one closed-postings batch (#1485).

    A ``batch`` that is not :data:`CLOSED_BATCH_RE` is ``not_found`` and runs no query. Otherwise as
    :func:`request_undo_archive_sweep`, with the ``archive_closed_undone`` event.
    """
    return _undo_batch(
        db,
        batch,
        gate="request_undo_archive_closed",
        batch_re=CLOSED_BATCH_RE,
        changed_by=CLOSED_CHANGED_BY,
        event="archive_closed_undone",
    )


def closed_archives(db: sqlite3.Connection) -> list[tuple[str, int, str]]:
    """Every closed-postings batch with a job still archived, as :func:`archive_sweeps` gives sweeps."""
    return _batch_list(db, "closed-", CLOSED_BATCH_RE)


# ── A closed job comes back when a board lists it again (#1485) ────────────────

POSTED_AGAIN_CHANGED_BY = "posted_again"
"""``audit_log.changed_by`` for bringing a job back because its posting is listed again."""

# The range is the ``closed-`` prefix written so that SQLite can search the index with it
# (``.`` is the character after ``-``). CLOSED_BATCH_RE then checks the whole id.
_POSTED_AGAIN_SQL = (
    "SELECT jobs.id, jobs.url, jobs.archive_batch FROM jobs INDEXED BY idx_jobs_archive_batch "
    "WHERE jobs.archive_batch >= 'closed-' AND jobs.archive_batch < 'closed.' AND jobs.archived_at IS NOT NULL "
    f"AND jobs.stage IN ({', '.join(f"'{s}'" for s in NOT_YET_APPLIED_STAGES)}) "
    f"AND {_SWEEP_NOT_DUPLICATE_SQL} AND jobs.synthetic = 0 ORDER BY jobs.id"
)


def bring_back_posted_again(db: sqlite3.Connection, listed: Mapping[str, str | None], at: datetime) -> SweepResult:
    """Bring back the jobs archived because their posting closed that a board offers again (#1485).

    ``listed`` is ``posting_checks.RunCounts.listed``: job id to new address, or None. Only a job
    that is still archived under a closed-postings batch, not yet applied to, not a duplicate and
    not synthetic comes back. A new address replaces the stored one, with its own ``audit_log`` row
    (field ``url``), and the job is marked posted again at ``at``. One transaction under the write
    lock: all or nothing. ``nothing``, ``busy`` and the open-transaction ``RuntimeError`` are as in
    :func:`request_archive_sweep`.

    Changes no stage, score, folder or ``updated_at``, and writes no ``feedback_log`` row.
    """
    _require_no_transaction(db, "bring_back_posted_again")
    if not listed:
        return SweepResult("nothing")
    try:
        db.execute("BEGIN IMMEDIATE")
        jobs = [
            (str(job_id), old)
            for job_id, old, batch in db.execute(_POSTED_AGAIN_SQL)
            if job_id in listed and CLOSED_BATCH_RE.match(batch)
        ]
        ids = [job_id for job_id, _ in jobs]
        landed = unarchive_jobs(db, ids, changed_by=POSTED_AGAIN_CHANGED_BY, commit=False) if ids else []
        for job_id, old in jobs:
            new = listed[job_id]
            moved = new is not None and new != old
            if moved:
                db.execute("UPDATE jobs SET url=? WHERE id=?", (new, job_id))
                write_audit(db, job_id, "url", old, new, changed_by=POSTED_AGAIN_CHANGED_BY, commit=False)
            posting_checks.mark_posted_again(db, job_id, at, new_address=moved)
        db.commit()  # explicit: no path may leave the write lock held
    except sqlite3.OperationalError as exc:
        db.rollback()
        if not is_locked_error(exc):
            raise
        return SweepResult("busy")
    except Exception:
        db.rollback()
        raise
    if not landed:
        return SweepResult("nothing")
    try:
        log_event("posted_again", count=len(landed))
    except Exception:
        pass  # the writes are committed; a log failure must not hide that they landed
    return SweepResult("done", count=len(landed))


# ── a research redo goes back to where it started (#1584) ──

RESEARCH_REDO = "research_redo"
"""``audit_log.changed_by`` of the claim that starts a research-only Redo. The claim's ``old_value`` is the stage
that a failed run returns to."""


def research_redo_origin(conn: sqlite3.Connection, job_id: str, *, run_started_at: str | None = None) -> str | None:
    """The stage the job's last prep claim came from when that claim started a research redo, else ``None``.

    While the job is at ``prep_in_progress`` the last claim is the current run's. After that it can be one that
    was handed back and started no run. ``run_started_at`` (``background_tasks.started_at``) asks about that
    run instead: the last claim made by then. SQLite stamps both times to the second, the claim first.
    """
    started = parse_utc(run_started_at)
    claims = conn.execute(
        "SELECT old_value, changed_by, changed_at FROM audit_log "
        "WHERE job_id=? AND field_changed='stage' AND new_value='prep_in_progress' ORDER BY id DESC",
        (job_id,),
    )
    for old_value, changed_by, changed_at in claims:
        claimed = parse_utc(changed_at)
        if started is not None and claimed is not None and claimed > started:
            continue
        return old_value if changed_by == RESEARCH_REDO else None
    return None


def _restore_research_redo(
    conn: sqlite3.Connection, job_id: str, guard: str, guard_params: Sequence[object]
) -> str | None:
    """Return a failed research redo to its starting stage, with ``prep_folder_path`` as it is (#1584).

    The old research and its folder were never touched, so only the stage goes back. ``guard`` is the caller's
    own SQL to AND into the ``UPDATE`` on ``jobs``. The write also needs the run's claim to still be the
    job's newest stage row, so a claim that lands meanwhile wins.

    ``None``: not a research redo, or its old research is gone, so the caller's own reset is right. ``""``:
    a research redo, but the job moved on and nothing was written. The caller must then write nothing
    either, because its own reset clears the path. Otherwise the stage the job went back to.
    """
    claim = conn.execute(
        "SELECT id, old_value, new_value, changed_by FROM audit_log "
        "WHERE job_id=? AND field_changed='stage' ORDER BY id DESC LIMIT 1",
        (job_id,),
    ).fetchone()
    if claim is None or claim[2] != "prep_in_progress" or claim[3] != RESEARCH_REDO or not claim[1]:
        return None
    job = conn.execute("SELECT prep_folder_path FROM jobs WHERE id=?", (job_id,)).fetchone()
    if job is None or research_state(job[0], os.path.join(BASE, "companies")) == "missing":
        return None
    stage: str = claim[1]
    now = datetime.now(UTC).isoformat()
    cur = conn.execute(
        "UPDATE jobs SET stage=?, stage_updated=?, updated_at=? WHERE id=? AND stage='prep_in_progress' "
        "AND (SELECT MAX(id) FROM audit_log WHERE job_id=jobs.id AND field_changed='stage') = ?" + guard,
        (stage, now, now, job_id, claim[0], *guard_params),
    )
    if cur.rowcount == 0:
        conn.commit()  # release the no-op transaction
        return ""
    # Stage UPDATE + audit row commit together (#958).
    write_audit(conn, job_id, "stage", "prep_in_progress", stage)
    return stage


def reset_prep_to_scored(
    conn: sqlite3.Connection,
    job_id: str,
    reason: str,
    *,
    task_id: int | None = None,
    require_running: bool = True,
    from_stage: str = "prep_in_progress",
) -> bool:
    """Roll a failed prep attempt back from prep_in_progress to scored.

    Guards on stage='prep_in_progress' (``from_stage``: a ``--phase=all`` run
    resets from the ``briefing_ready`` row Phase A wrote) so a job that raced ahead to
    materials_drafted or was moved to applied isn't clobbered. Writes both an
    audit_log entry and a prep_failed_reset event — without the audit entry,
    the 60-min stale-prep reset can't distinguish real hangs from silent
    error-path resets (see #172).

    ``task_id`` is the calling run's ``background_tasks`` id (#1319). When it
    is given, the same UPDATE also refuses a job that a newer prep run has
    claimed, and (with ``require_running``) a run whose task is no longer
    ``running``; see :func:`findajob.background_tasks.prep_run_guard`. Without
    it the guard is the stage alone.

    A failed research redo goes back to the stage it started from instead, with its folder
    path kept (:func:`_restore_research_redo`, #1584).

    Returns True if the reset actually happened.
    """
    now = datetime.now(UTC).isoformat()
    guard, guard_params = prep_run_guard(task_id, require_running=require_running)
    if from_stage == "prep_in_progress":
        restored = _restore_research_redo(conn, job_id, guard, guard_params)
        if restored:
            log_event("prep_failed_reset", job_id=job_id, reason=reason, to_stage=restored)
        if restored is not None:
            return bool(restored)
    cur = conn.execute(
        "UPDATE jobs SET stage='scored', prep_folder_path=NULL, "
        "stage_updated=?, updated_at=? WHERE id=? AND stage=?" + guard,
        (now, now, job_id, from_stage, *guard_params),
    )
    if cur.rowcount == 0:
        conn.commit()  # release the no-op transaction
        return False
    # Stage UPDATE + audit row commit together (#958): write_audit's commit flushes both.
    write_audit(conn, job_id, "stage", from_stage, "scored")
    log_event("prep_failed_reset", job_id=job_id, reason=reason)
    return True


def reset_prep_to_briefing_ready(
    conn: sqlite3.Connection,
    job_id: str,
    reason: str,
    *,
    task_id: int | None = None,
    require_running: bool = True,
) -> bool:
    """Roll a failed Phase B attempt back from prep_in_progress to briefing_ready.

    Companion to :func:`reset_prep_to_scored` for the #691 briefing-first
    gate. The operator has already paid for Phase A — the briefing exists
    on disk and the fit scores are stored. A Phase B subprocess crash
    that reset to ``scored`` would discard both and force a re-run of the
    whole pipeline. Resetting to ``briefing_ready`` instead preserves the
    Phase A work so the operator can retry Phase B (or reject from the
    briefing) without re-paying ~$0.33.

    Guards on stage='prep_in_progress' to avoid clobbering a Phase B that
    raced ahead to materials_drafted. Critically does NOT null
    ``prep_folder_path`` — that's how Phase B re-entry knows where to
    re-read the briefing.

    ``task_id`` and ``require_running`` add the run-token guard, as in
    :func:`reset_prep_to_scored` (#1319).

    Returns True if the reset actually happened.
    """
    now = datetime.now(UTC).isoformat()
    guard, guard_params = prep_run_guard(task_id, require_running=require_running)
    cur = conn.execute(
        "UPDATE jobs SET stage='briefing_ready', stage_updated=?, updated_at=? "
        "WHERE id=? AND stage='prep_in_progress'" + guard,
        (now, now, job_id, *guard_params),
    )
    if cur.rowcount == 0:
        conn.commit()  # release the no-op transaction
        return False
    # Stage UPDATE + audit row commit together (#958).
    write_audit(conn, job_id, "stage", "prep_in_progress", "briefing_ready")
    log_event("prep_phase_b_failed_reset", job_id=job_id, reason=reason)
    return True


def _only_an_empty_briefing(stored: str) -> bool:
    """Whether the job's folder is known to hold no research and nothing else a reset could lose (#1621).

    "Briefing ready" offers drafts, which are paid for and would have no research behind them. ``False`` when
    the briefing cannot be read, and when the folder also holds drafts or interview files: a reset to
    ``scored`` clears the path, which would take those off the job's page.
    """
    companies = os.path.join(BASE, "companies")
    return research_state(stored, companies) == "missing" and folder_contents(stored, companies) in ("none", "gone")


def reset_stranded_prep(
    conn: sqlite3.Connection,
    job_id: str,
    *,
    seen_stage_updated: str | None,
) -> str | None:
    """Return a job stranded at ``prep_in_progress`` to where its work left off (#1424).

    For the watchdog's sweep of a job no prep task owns. One conditional
    ``UPDATE`` writes the reset: the row must still be at ``prep_in_progress``
    with the ``stage_updated`` and ``prep_folder_path`` the caller read, and no
    prep task of the job may be running. A claim or a stage move that lands
    after the read therefore wins, and nothing is written.

    The target is ``briefing_ready`` (``prep_folder_path`` kept) only when the
    stored folder holds a briefing on disk (:func:`findajob.prep.briefing.find_briefing`);
    otherwise ``scored`` with ``prep_folder_path`` cleared. An empty briefing file with nothing else
    beside it does not count (:func:`_only_an_empty_briefing`, #1621). The stage audit row
    commits with the ``UPDATE``.

    A briefing folder under a stage directory (``companies/_waitlisted/``,
    ``companies/_rejected/``: a reactivate-and-prep move that raised, or a Redo whose
    worker died) is brought back to ``companies/``. The same ``UPDATE`` writes the new
    path, and the folder moves after the commit (``prep_stranded_folder_moved``). When
    ``companies/<name>`` already exists the job goes to ``scored`` with the path cleared
    instead (``prep_stranded_folder_kept``). A move that raises is logged
    (``prep_stranded_move_failed``) and left: the next Continue finds the folder missing
    and returns the job to ``scored``.

    A stranded research redo goes back to the stage it started from instead, and its folder stays
    where it is, a stage directory included (:func:`_restore_research_redo`, #1584).

    Returns the stage the job moved to, or ``None`` when nothing was written.
    """
    from findajob.prep.briefing import find_briefing

    row = conn.execute("SELECT prep_folder_path FROM jobs WHERE id=?", (job_id,)).fetchone()
    if row is None:
        return None
    stored = row[0]
    guard = f" AND stage_updated IS ? AND prep_folder_path IS ? AND NOT {running_prep_sql('jobs.id')}"
    restored = _restore_research_redo(conn, job_id, guard, (seen_stage_updated, stored))
    if restored is not None:
        return restored or None
    briefing = find_briefing(stored) if stored and not _only_an_empty_briefing(stored) else None
    target = "briefing_ready" if briefing is not None else "scored"
    new_path: str | None = stored if target == "briefing_ready" else None
    move_from: str | None = None
    if briefing is not None:
        folder = briefing.parent
        if folder.parent.name.startswith("_"):
            dest = os.path.join(BASE, "companies", folder.name)
            if os.path.exists(dest):
                target, new_path = "scored", None
                _log_quietly("prep_stranded_folder_kept", job_id=job_id, folder=str(folder), dest=dest)
            else:
                new_path, move_from = dest, str(folder)
    now = datetime.now(UTC).isoformat()
    cur = conn.execute(
        "UPDATE jobs SET stage=?, stage_updated=?, updated_at=?, prep_folder_path=? "
        "WHERE id=? AND stage='prep_in_progress' AND stage_updated IS ? AND prep_folder_path IS ? "
        f"AND NOT {running_prep_sql('jobs.id')}",
        (target, now, now, new_path, job_id, seen_stage_updated, stored),
    )
    if cur.rowcount == 0:
        conn.commit()  # release the no-op transaction
        return None
    # Stage UPDATE + audit row commit together (#958).
    write_audit(conn, job_id, "stage", "prep_in_progress", target)
    if move_from is not None and new_path is not None:
        try:
            shutil.move(move_from, new_path)
            _log_quietly("prep_stranded_folder_moved", job_id=job_id, src=move_from, dest=new_path)
        except Exception as exc:  # noqa: BLE001 — the DB side is committed; leave the folder and say so
            _log_quietly(
                "prep_stranded_move_failed",
                job_id=job_id,
                src=move_from,
                dest=new_path,
                error=f"{type(exc).__name__}: {exc}",
            )
    return target


def reset_briefing_ready_to_scored(
    conn: sqlite3.Connection,
    job_id: str,
    reason: str,
) -> bool:
    """Roll a stuck briefing_ready job back to scored after the decision-window expires.

    For the watchdog's decision-window reaper (#691; window configurable
    since #1222). A briefing the operator never decided on isn't dead — the
    briefing folder remains on disk and stays tracked, so the dashboard
    keeps linking it and a re-flag (``POST /board/jobs/{fp}/prep``) calls
    :func:`resurface_briefing` instead of re-paying Phase A. The DB row
    drops out of the "awaiting decision" state without forfeiting the
    Phase A work.

    Guards on stage='briefing_ready' to avoid clobbering a job that the
    operator continued in the meantime, and on the prep queue (#1523): the
    stage change would take a Write queued since the reaper's read out of the
    queue. Critically does NOT null
    ``prep_folder_path`` — that's the resurface path for re-flagged jobs.

    Returns True if the reset actually happened.
    """
    now = datetime.now(UTC).isoformat()
    cur = conn.execute(
        "UPDATE jobs SET stage='scored', stage_updated=?, updated_at=? WHERE id=? AND stage='briefing_ready' "
        f"AND NOT {prep_queue.queued_sql('jobs.id')}",
        (now, now, job_id),
    )
    if cur.rowcount == 0:
        conn.commit()  # release the no-op transaction
        return False
    # Stage UPDATE + audit row commit together (#958).
    write_audit(conn, job_id, "stage", "briefing_ready", "scored")
    log_event("briefing_ready_stale_reset", job_id=job_id, reason=reason)
    return True


def resurface_briefing(
    conn: sqlite3.Connection,
    job_id: str,
    *,
    from_stage: str = "scored",
    changed_by: str | None = None,
    task_id: int | None = None,
    require_running: bool = True,
) -> bool:
    """Move a job back to ``briefing_ready`` when its prep folder still holds a briefing.

    The re-flag half of #1222. A row that the decision-window reaper reset to
    ``scored`` keeps ``prep_folder_path``; when that folder still holds a
    briefing (:func:`findajob.prep.briefing.find_briefing`), Phase A's work is
    on disk and re-running it would bill it twice. Callers:

    - ``POST /board/jobs/{fp}/prep`` (``from_stage='scored'``) — before the
      spend-ceiling gate, because resurfacing spends nothing.
    - ``POST /materials/{fp}/continue-prep`` (``from_stage='scored'``) — then
      claims the row for Phase B as usual.
    - Phase A in ``prep/orchestrator.py`` (``from_stage='prep_in_progress'``)
      — covers launch paths that keep the folder, such as
      ``reactivate_and_prep`` and a manual CLI run.

    The UPDATE is guarded on ``from_stage`` and on the unchanged
    ``prep_folder_path``, so a concurrent transition wins. Phase A passes its
    ``task_id`` (#1319) so a stale run cannot resume a newer run's claim; see
    :func:`findajob.background_tasks.prep_run_guard`. Returns True if the
    row moved; False (and no write) when there is no briefing or the row
    changed underneath.
    """
    from findajob.prep.briefing import has_kept_briefing

    row = conn.execute("SELECT stage, prep_folder_path FROM jobs WHERE id=?", (job_id,)).fetchone()
    if row is None or row[0] != from_stage or not has_kept_briefing(row[1]):
        return False
    folder = row[1]
    now = datetime.now(UTC).isoformat()
    guard, guard_params = prep_run_guard(task_id, require_running=require_running)
    cur = conn.execute(
        "UPDATE jobs SET stage='briefing_ready', stage_updated=?, updated_at=? "
        "WHERE id=? AND stage=? AND prep_folder_path=?" + guard,
        (now, now, job_id, from_stage, folder, *guard_params),
    )
    if cur.rowcount == 0:
        conn.commit()  # release the no-op transaction
        return False
    # Stage UPDATE + audit row commit together (#958).
    write_audit(conn, job_id, "stage", from_stage, "briefing_ready", changed_by=changed_by)
    log_event("briefing_resurfaced", job_id=job_id, from_stage=from_stage, folder=folder)
    return True


def promote_to_scored(
    conn: sqlite3.Connection,
    job: Any,
    reason: str = "Promoted from web UI",
    *,
    expect_stage: str | None = None,
) -> None:
    """Promote a job to stage='scored' with relevance_score=7.

    Used when the operator marks a job as "Promote" from either:
    - Review tab (stage='manual_review' → 'scored'), or
    - Archive tab (stage='scored', score<7 → score=7).

    Bumps the score so it lands on the Dashboard's score>=7 filter for a
    Flag for Prep decision. The caller (web handler) is responsible for
    verifying the source stage is in the promotable set.

    The operator's act makes the score operator-set (``scored_by='operator'``),
    so ``rescore_all`` and the shadow loop leave the row alone.

    ``expect_stage``: see :func:`handle_rejection`.
    """
    now = datetime.now(UTC).isoformat()
    old_stage = job["stage"]
    guard, guard_params = _stage_guard(expect_stage)
    cur = conn.execute(
        """UPDATE jobs SET relevance_score=7, stage='scored',
                score_status='scored', score_flag_reason=?,
                stage_updated=?, updated_at=?, scored_by='operator'
           WHERE id=?"""
        + guard,
        (reason, now, now, job["id"], *guard_params),
    )
    if expect_stage is not None:
        _require_landed(conn, cur)
    # Stage UPDATE + audit row commit together (#958): write_audit's commit flushes both.
    write_audit(conn, job["id"], "stage", old_stage, "scored")
    log_event("review_promoted", job_id=job["id"], company=job["company"], title=job["title"])


_OVERWRITE_FIELD_MAP: dict[str, str] = {
    "url": "url",
    "location": "location",
    "remote_status": "remote_status",
    "raw_jd_text": "raw_jd_text",
    "notes": "ai_notes",
    "known_contacts": "known_contacts",
}


def _apply_overwrite_fields(set_parts: list[str], params: list, overwrite_fields: dict[str, str]) -> None:
    """Append non-blank submitted fields to a SET clause builder."""
    for key, col in _OVERWRITE_FIELD_MAP.items():
        if overwrite_fields.get(key):
            set_parts.append(f"{col}=?")
            params.append(overwrite_fields[key])


#: Stages that have an Undo. Leaving one of them for a stage already on the job's path is a
#: step back; leaving any other stage (``offer`` → ``interview``, a prep reset) starts a new run.
_UNDOABLE_STAGES: frozenset[str] = frozenset(
    {"applied", "interview", "not_selected", "withdrawn", "withdrawn_fallback"}
)


@dataclass(frozen=True)
class _StageEntry:
    """One step of a job's replayed stage history: the stage, and when this run of it began."""

    stage: str
    entered_at: str | None


def _stage_run(conn: sqlite3.Connection, job_id: str) -> list[_StageEntry]:
    """Replay a job's ``audit_log`` stage rows into its path; see :func:`_replay_stage_rows`."""
    rows = conn.execute(
        "SELECT old_value, new_value, changed_at FROM audit_log "
        "WHERE job_id=? AND field_changed='stage' ORDER BY changed_at, id",
        (job_id,),
    ).fetchall()
    return _replay_stage_rows(rows)


def _replay_stage_rows(rows: Iterable[tuple[Any, Any, Any]]) -> list[_StageEntry]:
    """Replay a job's ``audit_log`` stage rows, oldest first, into the path that led to its stage (#1481).

    A row that leaves a stage in :data:`_UNDOABLE_STAGES` for a stage already on the path is a
    step back (an undo), so the path is cut back to that stage and the stage keeps the time it
    was first entered. Any other row adds its stage, even one already on the path: a click on
    Interview from ``offer`` is a new interview, and its undo returns to ``offer``. An undo looks
    back only through the current application: the search stops at the first stage before
    ``applied`` (that stage still counts, so Un-apply finds it), so after Reject, Un-reject and
    a second Apply, a Withdraw is a new withdrawal and not a step back into the first one. A row whose
    old value is not the last stage on the path (a lost row, a data fix) first cuts the path
    back to that old value, or starts a new path from it. A row with no old value, and an undo
    that fell back to ``applied`` with no apply on the path, start a new path at their stage.

    Every undo reads this path, never the newest row: the newest row into a stage may be one an
    earlier undo wrote, and restoring its old value would send the job back where it came from.

    ``rows`` are ``(old_value, new_value, changed_at)`` tuples, already ordered by ``changed_at, id``.
    """
    path: list[_StageEntry] = []

    def _cut_to(stage: str, *, this_application: bool = False) -> bool:
        for i in range(len(path) - 1, -1, -1):
            if path[i].stage == stage:
                del path[i + 1 :]
                return True
            if this_application and path[i].stage not in APPLIED_ONWARD_STAGES:
                return False
        return False

    for old, new, changed_at in rows:
        if not new:
            continue
        if not old:
            # Unknown predecessor: nothing earlier on the path is known to lead here.
            path = [_StageEntry(new, changed_at)]
            continue
        if (not path or path[-1].stage != old) and not _cut_to(old):
            path = [_StageEntry(old, None)]
        if old in _UNDOABLE_STAGES:
            if _cut_to(new, this_application=True):
                continue
            if new == "applied" and old not in APPLY_FROM:
                # An undo that fell back to ``applied`` (no apply on record): the stages it
                # left are not this application's history, so the path starts again here.
                path = [_StageEntry(new, changed_at)]
                continue
        path.append(_StageEntry(new, changed_at))
    return path


def applied_entry_times(conn: sqlite3.Connection, job_ids: Iterable[str] | None = None) -> dict[str, str]:
    """When each job entered ``applied`` in its current application, by job id (#1544). Read only.

    The time is the ``entered_at`` of the last ``applied`` step on the job's replayed path
    (:func:`_replay_stage_rows`), so an undo back to ``applied`` (Un-interview, Un-withdraw,
    Un-not-selected, Promote from Fallback) keeps the original day and a real re-apply moves it.
    One query reads the stage rows of every job that has a row into ``applied`` (or of ``job_ids``
    only); the replay runs in Python. When the path holds no ``applied`` step, or that step has no
    time, the job falls back to the newest ``changed_at`` of its rows into ``applied``, so a job
    with such a row never drops out of the result. A job with no row into ``applied`` before an
    undo (an old import) has no better date, so its day is the undo's. ``job_ids`` is meant for a
    few ids: it is not chunked against SQLite's variable limit.
    """
    sql = "SELECT job_id, old_value, new_value, changed_at FROM audit_log WHERE field_changed='stage' AND job_id IN "
    params: list[str] = []
    if job_ids is None:
        sql += "(SELECT job_id FROM audit_log WHERE field_changed='stage' AND new_value='applied')"
    else:
        params = list(job_ids)
        if not params:
            return {}
        sql += "(" + ",".join("?" * len(params)) + ")"
    sql += " ORDER BY job_id, changed_at, id"
    by_job: dict[str, list[tuple[Any, Any, Any]]] = {}
    for job_id, old, new, changed_at in conn.execute(sql, params).fetchall():
        by_job.setdefault(job_id, []).append((old, new, changed_at))
    result: dict[str, str] = {}
    for job_id, rows in by_job.items():
        entered = next((e.entered_at for e in reversed(_replay_stage_rows(rows)) if e.stage == "applied"), None)
        if not entered:
            into = [r[2] for r in rows if r[1] == "applied" and r[2]]
            entered = max(into) if into else None
        if entered:
            result[job_id] = entered
    return result


def _stage_before(
    conn: sqlite3.Connection, job_id: str, stage: str, fallback: str, *, skip: frozenset[str] = frozenset()
) -> str:
    """The stage a job held before it first entered ``stage`` in its current run (#1481).

    Stages in ``skip`` are passed over, walking further back. ``fallback`` when the history
    does not reach that far.
    """
    path = _stage_run(conn, job_id)
    for i in range(len(path) - 1, -1, -1):
        if path[i].stage == stage:
            for entry in reversed(path[:i]):
                if entry.stage not in skip:
                    return entry.stage
            return fallback
    return fallback


def un_reject_job(
    conn: sqlite3.Connection,
    job: Any,
    overwrite_fields: dict[str, str],
    *,
    deferred_fs: list[FsOp] | None = None,
    expect_stage: str | None = None,
) -> None:
    """Reverse a user rejection: restore to scored, delete feedback_log rows.

    Clears reject_reason, sets relevance_score=8, overwrites non-blank
    submitted fields, moves prep folder from _rejected/ back to companies/.
    Deletes feedback_log rows so the scorer's feedback loop stays clean.
    The operator's act makes the score operator-set (``scored_by='operator'``),
    so ``rescore_all`` and the shadow loop leave the row alone.

    Args:
        deferred_fs: See module docstring.
        expect_stage: See :func:`handle_rejection`. Only valid with ``deferred_fs=None``.
    """
    assert expect_stage is None or deferred_fs is None
    own_transaction = deferred_fs is None
    fs_ops: list[FsOp] = []

    now = datetime.now(UTC).isoformat()

    set_parts = ["stage='scored'", "reject_reason=''", "relevance_score=8", "updated_at=?", "scored_by='operator'"]
    params: list = [now]
    _apply_overwrite_fields(set_parts, params, overwrite_fields)
    params.append(job["id"])
    guard, guard_params = _stage_guard(expect_stage)
    params.extend(guard_params)

    cur = conn.execute(f"UPDATE jobs SET {', '.join(set_parts)} WHERE id=?{guard}", params)
    if expect_stage is not None:
        _require_landed(conn, cur)
    if overwrite_fields.get("raw_jd_text"):
        posting_checks.text_replaced(conn, job["id"])
    conn.execute("DELETE FROM feedback_log WHERE job_id=?", (job["id"],))

    folder = _prep_folder(job["prep_folder_path"] if job["prep_folder_path"] else None)
    if folder and os.path.isdir(folder):
        assert isinstance(folder, str)  # mypy narrowing — prep_folder_path is TEXT
        dest = os.path.join(BASE, "companies", os.path.basename(folder))
        src_folder: str = folder
        folder_name = os.path.basename(folder)
        job_id: str = job["id"]

        def _move_from_rejected(
            src: str = src_folder,
            d: str = dest,
            jid: str = job_id,
            fname: str = folder_name,
        ) -> None:
            shutil.move(src, d)
            log_event("folder_moved_from_rejected", job_id=jid, folder=fname)

        fs_ops.append(_move_from_rejected)
        conn.execute("UPDATE jobs SET prep_folder_path=? WHERE id=?", (dest, job["id"]))

    # Stage UPDATE + audit rows commit as one transaction (#958).
    write_audit(conn, job["id"], "stage", "rejected", "scored", commit=False)
    write_audit(conn, job["id"], "reject_reason", job["reject_reason"] or "", "", commit=own_transaction)
    log_event("job_un_rejected", job_id=job["id"], company=job["company"], title=job["title"])

    if deferred_fs is None:
        for op in fs_ops:
            op()
    else:
        deferred_fs.extend(fs_ops)


def un_not_selected_job(
    conn: sqlite3.Connection,
    job: Any,
    *,
    deferred_fs: list[FsOp] | None = None,
) -> str:
    """Reverse a company-not-selected stage: restore the prior stage from
    audit_log, clear the reject_reason, delete all NOT_SELECTED_*.txt marker
    files from the job's folder.

    Returns the restored stage (for the caller to surface in audit/log
    events). Fallback to 'applied' if no audit_log row found — the audit
    write inside handle_not_selected guarantees coverage for all in-system
    transitions, so the fallback is belt-and-suspenders.

    Unlike un_reject_job, there is no feedback_log row to delete (company
    rejections never wrote one) and no folder move (handle_not_selected
    keeps the folder in companies/_applied/).

    Args:
        deferred_fs: See module docstring.
    """
    own_transaction = deferred_fs is None
    fs_ops: list[FsOp] = []

    now = datetime.now(UTC).isoformat()

    restored_stage = _stage_before(conn, job["id"], "not_selected", "applied")

    conn.execute(
        "UPDATE jobs SET stage=?, reject_reason='', updated_at=? WHERE id=?",
        (restored_stage, now, job["id"]),
    )

    folder = _prep_folder(job["prep_folder_path"] if job["prep_folder_path"] else None)
    if folder and os.path.isdir(folder):
        assert isinstance(folder, str)  # mypy narrowing — prep_folder_path is TEXT
        # Snapshot the marker list at planning time so a deferred caller
        # gets the same set of markers it would have deleted today. Each
        # closure binds its own ``mp`` via default-arg trick — without it,
        # lazy capture would bind every closure to the final iteration's
        # ``marker_path``.
        folder_name = os.path.basename(folder)
        job_id: str = job["id"]
        for marker_path in glob.glob(os.path.join(folder, "NOT_SELECTED_*.txt")):

            def _remove_marker(
                mp: str = marker_path,
                jid: str = job_id,
                fname: str = folder_name,
            ) -> None:
                os.remove(mp)
                log_event(
                    "marker_removed_not_selected",
                    job_id=jid,
                    folder=fname,
                    marker=os.path.basename(mp),
                )

            fs_ops.append(_remove_marker)

    # Stage UPDATE + audit rows commit as one transaction (#958).
    write_audit(conn, job["id"], "stage", "not_selected", restored_stage, changed_by="user", commit=False)
    write_audit(
        conn, job["id"], "reject_reason", job["reject_reason"] or "", "", changed_by="user", commit=own_transaction
    )
    log_event(
        "job_un_not_selected",
        job_id=job["id"],
        company=job["company"],
        title=job["title"],
        restored_stage=restored_stage,
    )

    if deferred_fs is None:
        for op in fs_ops:
            op()
    else:
        deferred_fs.extend(fs_ops)
    return restored_stage


def un_withdraw_job(
    conn: sqlite3.Connection,
    job: Any,
    *,
    deferred_fs: list[FsOp] | None = None,
) -> str:
    """Reverse a withdraw: restore the prior stage from audit_log
    (typically applied/interview/offer).

    Returns the restored stage. Falls back to 'applied' if no audit_log
    row found — the audit write inside the inline _transition_stage call
    in board_actions.py guarantees coverage for in-system transitions, so
    the fallback is belt-and-suspenders.

    Unlike un_not_selected_job, there is no marker file to delete (withdraw
    never wrote one) and no folder to touch (withdraw doesn't move folders).
    Unlike un_reject_job, no feedback_log row exists (withdraw doesn't
    write to feedback_log). Pure stage restoration — ``deferred_fs`` exists
    only for caller-composition uniformity; the list stays empty.

    Args:
        deferred_fs: See module docstring. Always appends zero closures for
            this helper (no fs ops); accepted for API parity.
    """
    own_transaction = deferred_fs is None

    now = datetime.now(UTC).isoformat()

    restored_stage = _stage_before(conn, job["id"], "withdrawn", "applied")

    conn.execute(
        "UPDATE jobs SET stage=?, updated_at=? WHERE id=?",
        (restored_stage, now, job["id"]),
    )
    # Stage UPDATE + audit row commit as one transaction (#958).
    write_audit(conn, job["id"], "stage", "withdrawn", restored_stage, changed_by="user", commit=own_transaction)
    log_event(
        "job_un_withdrawn", job_id=job["id"], company=job["company"], title=job["title"], restored_stage=restored_stage
    )
    return restored_stage


def un_interview_job(
    conn: sqlite3.Connection,
    job: Any,
    *,
    deferred_fs: list[FsOp] | None = None,
) -> str:
    """Reverse an interview stage: restore the prior stage from audit_log
    (typically applied).

    Pure stage restoration — no marker files, no folder moves, no
    feedback_log. ``deferred_fs`` accepted for API parity; the list
    stays empty.
    """
    own_transaction = deferred_fs is None

    now = datetime.now(UTC).isoformat()

    restored_stage = _stage_before(conn, job["id"], "interview", "applied")

    conn.execute(
        "UPDATE jobs SET stage=?, updated_at=? WHERE id=?",
        (restored_stage, now, job["id"]),
    )
    # Stage UPDATE + audit row commit as one transaction (#958).
    write_audit(conn, job["id"], "stage", "interview", restored_stage, changed_by="user", commit=own_transaction)
    log_event(
        "job_un_interview", job_id=job["id"], company=job["company"], title=job["title"], restored_stage=restored_stage
    )
    return restored_stage


def un_apply_job(
    conn: sqlite3.Connection,
    job: Any,
    *,
    deferred_fs: list[FsOp] | None = None,
) -> None:
    """Reverse a recent /apply (#699): move folder back from companies/_applied/
    to companies/, delete the *.applied-YYYY-MM-DD.md snapshot siblings written
    by snapshot_applied_md_files, restore the prior stage from audit_log (the
    stage before the job first entered applied, :func:`_stage_before`; fallback
    materials_drafted), clear apply_flag, and write an audit_log row tagged 'web_un_apply'.

    Caller (the /un-apply route) is responsible for the 30s time-window guard;
    this helper is unconditional — if the row's stage is 'applied', it reverses.

    Note on apply_flag: the spec clears it back to 0 even though /prep-completed
    materials_drafted rows have apply_flag=1. The asymmetry is intentional — an
    un-applied row is "draft I had decided to send, then changed my mind", not
    "draft pending dispatch", so the flag-zero state is correct.

    Args:
        deferred_fs: See module docstring. The single closure performs the
            folder move AND the snapshot deletes in one pass; the snapshot
            glob iterates at execution time (at the post-move destination),
            so there's no closure-capture trap from collecting per-file
            closures inside a loop (#709 pattern).
    """
    own_transaction = deferred_fs is None
    fs_ops: list[FsOp] = []

    now = datetime.now(UTC).isoformat()

    # Re-fetch prep_folder_path from the DB so callers can pass any row shape
    # that has at least .id — matches handle_rejection's pattern.
    jd = conn.execute("SELECT prep_folder_path FROM jobs WHERE id=?", (job["id"],)).fetchone()
    folder = _prep_folder(jd["prep_folder_path"] if jd and jd["prep_folder_path"] else None)
    new_path: str | None = None  # no folder to move: the write leaves the column alone
    if folder and os.path.isdir(folder):
        assert isinstance(folder, str)  # mypy narrowing — prep_folder_path is TEXT
        dest = os.path.join(BASE, "companies", os.path.basename(folder))
        new_path = dest
        src_folder: str = folder
        dest_folder: str = dest
        folder_name = os.path.basename(folder)
        job_id: str = job["id"]

        def _move_and_clean_snapshots(
            src: str = src_folder,
            d: str = dest_folder,
            jid: str = job_id,
            fname: str = folder_name,
        ) -> None:
            # Single closure: glob iteration happens at execution time on the
            # post-move folder, so collapsing the per-file deletes inside the
            # loop into one closure body sidesteps the lazy-capture trap that
            # bit un_not_selected_job in #709.
            shutil.move(src, d)
            log_event("folder_moved_from_applied", job_id=jid, folder=fname)
            for md in Path(d).glob("*.md"):
                if _APPLIED_SNAPSHOT_RE.search(md.name):
                    md.unlink()
                    log_event("snapshot_removed_for_un_apply", job_id=jid, snapshot=md.name)

        fs_ops.append(_move_and_clean_snapshots)

    # Restore the actual prior stage from audit_log — apply() is reachable from
    # briefing_ready (Phase B skipped) as well as materials_drafted, so a hardcoded
    # materials_drafted would land a briefing-only job in a stage it was never in
    # (#959). The stage before the job first entered applied in its current run
    # (#1481), as for every undo. The '… → applied' row is reliably present because
    # #958 made apply's stage change + audit row commit atomically; materials_drafted
    # stays the final belt-and-suspenders fallback.
    restored_stage = _stage_before(conn, job["id"], "applied", "materials_drafted")

    conn.execute(
        # COALESCE: an interview run can link a new folder after the read above (#1585).
        "UPDATE jobs SET stage=?, apply_flag=0, prep_folder_path=COALESCE(?, prep_folder_path), "
        "stage_updated=?, updated_at=? WHERE id=?",
        (restored_stage, new_path, now, now, job["id"]),
    )
    # Stage UPDATE + audit row commit as one transaction (#958).
    write_audit(conn, job["id"], "stage", "applied", restored_stage, changed_by="web_un_apply", commit=own_transaction)
    log_event(
        "job_un_applied",
        job_id=job["id"],
        company=job["company"],
        title=job["title"],
    )

    if deferred_fs is None:
        for op in fs_ops:
            op()
    else:
        deferred_fs.extend(fs_ops)


def handle_withdraw_as_fallback(
    conn: sqlite3.Connection,
    job: Any,
    reason: str,
) -> None:
    """Withdraw a post-application job as fallback-eligible.

    Sets stage='withdrawn_fallback', stores the withdraw reason in
    reject_reason (stage-disjoint from rejected/not_selected).
    No folder move — the row stays in _applied/.
    """
    now = datetime.now(UTC).isoformat()
    old_stage = job["stage"]
    conn.execute(
        "UPDATE jobs SET stage=?, reject_reason=?, updated_at=? WHERE id=?",
        ("withdrawn_fallback", reason, now, job["id"]),
    )
    # Stage UPDATE + audit rows commit as one transaction (#958).
    write_audit(conn, job["id"], "stage", old_stage, "withdrawn_fallback", commit=False)
    write_audit(conn, job["id"], "reject_reason", "", reason)
    log_event(
        "job_withdrawn_as_fallback",
        job_id=job["id"],
        company=job["company"],
        title=job["title"],
        reason=reason,
    )


def mark_as_fallback(
    conn: sqlite3.Connection,
    job: Any,
) -> None:
    """Convert an existing withdrawn row to withdrawn_fallback.

    No folder move, no reason change — the original withdraw context
    stays intact. Used from the Archive tab to opt existing withdrawn
    rows into the fallback surface.
    """
    now = datetime.now(UTC).isoformat()
    conn.execute(
        "UPDATE jobs SET stage=?, updated_at=? WHERE id=?",
        ("withdrawn_fallback", now, job["id"]),
    )
    # Stage UPDATE + audit row commit as one transaction (#958).
    write_audit(conn, job["id"], "stage", "withdrawn", "withdrawn_fallback")
    log_event(
        "job_marked_as_fallback",
        job_id=job["id"],
        company=job["company"],
        title=job["title"],
    )


def promote_from_fallback(
    conn: sqlite3.Connection,
    job: Any,
) -> str:
    """Restore a withdrawn_fallback job to its pre-withdraw stage.

    Two entry paths into withdrawn_fallback:
    1. Direct: applied → withdrawn_fallback (withdraw-as-fallback route).
       Audit chain: old='applied', new='withdrawn_fallback'.
    2. Indirect: applied → withdrawn → withdrawn_fallback (mark-as-fallback
       from Archive). Audit chain has two hops.

    For path 2, the stage before withdrawn_fallback is 'withdrawn' — restoring
    to that would send the row back to Archive, defeating the purpose, so
    withdrawn is skipped and the stage before it restored. The lookup is
    :func:`_stage_before` (#1481). Falls back to 'applied'.

    Clears reject_reason. No folder move. Returns the restored stage.
    """
    now = datetime.now(UTC).isoformat()

    restored_stage = _stage_before(conn, job["id"], "withdrawn_fallback", "applied", skip=frozenset({"withdrawn"}))

    conn.execute(
        "UPDATE jobs SET stage=?, reject_reason='', updated_at=? WHERE id=?",
        (restored_stage, now, job["id"]),
    )
    # Stage UPDATE + audit row commit as one transaction (#958).
    write_audit(conn, job["id"], "stage", "withdrawn_fallback", restored_stage, changed_by="user")
    log_event(
        "job_promoted_from_fallback",
        job_id=job["id"],
        company=job["company"],
        title=job["title"],
        restored_stage=restored_stage,
    )
    return restored_stage


def reactivate_from_ingest(
    conn: sqlite3.Connection,
    job: Any,
    overwrite_fields: dict[str, str],
    *,
    deferred_fs: list[FsOp] | None = None,
    expect_stage: str | None = None,
) -> None:
    """Reactivate a waitlisted job via manual ingest.

    Sets stage=scored, relevance_score=8, overwrites non-blank submitted
    fields, moves prep folder from _waitlisted/ back to companies/.
    The operator's act makes the score operator-set (``scored_by='operator'``),
    so ``rescore_all`` and the shadow loop leave the row alone.

    Args:
        deferred_fs: See module docstring.
        expect_stage: See :func:`handle_rejection`. Only valid with ``deferred_fs=None``.
    """
    assert expect_stage is None or deferred_fs is None
    own_transaction = deferred_fs is None
    fs_ops: list[FsOp] = []

    now = datetime.now(UTC).isoformat()

    set_parts = ["stage='scored'", "relevance_score=8", "updated_at=?", "scored_by='operator'"]
    params: list = [now]
    _apply_overwrite_fields(set_parts, params, overwrite_fields)
    params.append(job["id"])
    guard, guard_params = _stage_guard(expect_stage)
    params.extend(guard_params)

    cur = conn.execute(f"UPDATE jobs SET {', '.join(set_parts)} WHERE id=?{guard}", params)
    if expect_stage is not None:
        _require_landed(conn, cur)
    if overwrite_fields.get("raw_jd_text"):
        posting_checks.text_replaced(conn, job["id"])

    folder = _prep_folder(job["prep_folder_path"] if job["prep_folder_path"] else None)
    if folder and os.path.isdir(folder):
        assert isinstance(folder, str)  # mypy narrowing — prep_folder_path is TEXT
        dest = os.path.join(BASE, "companies", os.path.basename(folder))
        src_folder: str = folder
        folder_name = os.path.basename(folder)
        job_id: str = job["id"]

        def _move_from_waitlisted(
            src: str = src_folder,
            d: str = dest,
            jid: str = job_id,
            fname: str = folder_name,
        ) -> None:
            shutil.move(src, d)
            log_event("folder_moved_from_waitlisted", job_id=jid, folder=fname)

        fs_ops.append(_move_from_waitlisted)
        conn.execute("UPDATE jobs SET prep_folder_path=? WHERE id=?", (dest, job["id"]))

    # Stage UPDATE + audit row commit as one transaction (#958).
    write_audit(conn, job["id"], "stage", "waitlisted", "scored", commit=own_transaction)
    log_event("job_reactivated_via_ingest", job_id=job["id"], company=job["company"], title=job["title"])

    if deferred_fs is None:
        for op in fs_ops:
            op()
    else:
        deferred_fs.extend(fs_ops)


def refresh_active_job(conn: sqlite3.Connection, job: Any, overwrite_fields: dict[str, str]) -> None:
    """Refresh an already-visible job submitted again via ingest.

    Bumps relevance_score to 8 if below 8. Promotes manual_review → scored.
    Overwrites non-blank submitted fields. No folder moves.

    Every call sets ``scored_by='operator'``, even when the score does not
    change: the operator's act makes the score operator-set, so ``rescore_all``
    and the shadow loop leave the row alone.
    """
    now = datetime.now(UTC).isoformat()
    old_stage = job["stage"]
    new_stage = "scored" if old_stage == "manual_review" else old_stage

    set_parts = ["updated_at=?", "scored_by='operator'"]
    params: list = [now]

    if (job["relevance_score"] or 0) < 8:
        set_parts.append("relevance_score=8")
    if new_stage != old_stage:
        set_parts.append("stage=?")
        params.append(new_stage)

    _apply_overwrite_fields(set_parts, params, overwrite_fields)
    params.append(job["id"])

    conn.execute(f"UPDATE jobs SET {', '.join(set_parts)} WHERE id=?", params)
    if overwrite_fields.get("raw_jd_text"):
        posting_checks.text_replaced(conn, job["id"])

    # When the stage changes, its audit row commits in the same transaction as the
    # UPDATE (#958); with no stage change there's no audit row, so commit directly.
    if new_stage != old_stage:
        write_audit(conn, job["id"], "stage", old_stage, new_stage)
    else:
        conn.commit()
    log_event(
        "job_refreshed_via_ingest",
        job_id=job["id"],
        company=job["company"],
        title=job["title"],
        old_stage=old_stage,
    )


# ── prep launch and gated transitions ──
#
# Moved from ``web/routes/board_actions.py`` (#1401) so the board, the materials
# page and the job page share one claim, one concurrency cap and one set of
# launchers. ``board_actions`` keeps its old private names as aliases bound to
# these objects. Nothing here imports a web route module.

MAX_CONCURRENT_PREPS = 3
"""Upper bound on simultaneously-running prep subprocesses.

Keeps LLM-API spending bounded when the operator mass-flags a morning's worth
of jobs. When the cap is reached, a new prep waits in the queue (``prep_queue``,
#1523) and starts by itself when a slot is free.
"""


def _prep_in_flight(db: sqlite3.Connection) -> int:
    return db.execute("SELECT COUNT(*) FROM jobs WHERE stage='prep_in_progress'").fetchone()[0]


def claim_prep_slot(
    db: sqlite3.Connection,
    job_id: str,
    *,
    from_stages: tuple[str, ...],
    audit_old_value: str,
    exclude: bool = False,
    changed_by: str | None = None,
    queue_id: int | None = None,
    blocked_by: tuple[str, ...] = PREP_TASK_KINDS,
) -> str:
    """Atomically claim a job for prep by flipping its stage to prep_in_progress.

    A single conditional ``UPDATE`` collapses the stage check, the concurrency-cap
    check, and the write into one statement, so a concurrent double-click or burst
    wins at most one slot (#957). The claim is the FIRST state mutation in every
    prep-launching handler — folder ops and subprocess launches run only for the
    ``"claimed"`` winner — which is why two simultaneous ``/prep`` POSTs can no
    longer both reach ``_launch_prep_subprocess``.

    ``from_stages`` is the set of stages a job may be claimed from. With
    ``exclude=False`` (default) the claim requires ``stage IN from_stages``
    (continue_prep: only ``briefing_ready``; reactivate_and_prep: only
    ``waitlisted``). With ``exclude=True`` it requires ``stage NOT IN from_stages``
    (prep / regenerate, which proceed from any non-idempotent stage).

    The cap predicate is byte-identical to :func:`_prep_in_flight`; the claimed job
    self-excludes because it is not yet ``prep_in_progress``, so ``< MAX`` holds the
    cap at exactly ``MAX_CONCURRENT_PREPS``.

    The same ``UPDATE`` requires the row to still be at ``audit_old_value``, the stage the
    caller read, and no prep task of the job to be running (:func:`running_prep_sql`). A
    row another writer moved since the read is therefore never pulled into prep, and a run
    that still owns the job (Phase B under ``--phase=all`` runs at ``briefing_ready``) is
    never claimed over. The audit row's ``old_value`` is always true. ``blocked_by`` is the task
    kinds that refuse the claim. Every caller that can buy research must pass its entry of
    ``prep_queue.BLOCKED_BY``, because the default covers prep runs only: Redo adds the ones that write into the
    folder it deletes, and a start that would buy research adds the interview-prep run (#1614). The row must
    also not be archived (#1621): the user may have archived it since the caller read it, and an
    archived job offers only Bring back.

    On a successful claim the stage audit row is written *inside the claim's
    transaction* (``audit_old_value`` → ``prep_in_progress``, attributed to
    ``changed_by``) and committed together with the ``UPDATE`` — so there is no
    window where the stage changed without its audit row (#958). This is
    concurrency-safe: the conditional ``UPDATE`` holds the RESERVED lock across the
    audit INSERT to the single commit, so a concurrent caller blocks on its own
    ``UPDATE`` until both land, then re-evaluates to 0 rows. Callers must therefore
    NOT write their own stage audit row — doing so would double it.

    **The queue (#1523).** ``queue_id`` is the ``prep_queue`` row a queued start claims from; a
    direct click passes none. With one, the same ``UPDATE`` also requires that row to still be
    this job's and in line, so a row that was taken out, held or replaced claims nothing; and the
    cap counts jobs at ``prep_in_progress`` *or* with a running prep task, because Redo and "Bring
    back and research" go on writing drafts after the stage moves on. Every won claim, direct or
    queued, deletes the job's row in the claim's transaction, so one row launches at most once
    even without the ``prep_queue_leave`` trigger.

    Returns one of:
      ``"claimed"``       — this caller won; stage is now ``prep_in_progress`` and
                            its audit row is written.
      ``"prep_running"``  — claim missed because a task of ``blocked_by`` of the job is running.
      ``"queue_full"``    — claim missed and the concurrency cap is saturated.
      ``"invalid_stage"`` — claim missed because the stage was not claimable
                            (e.g. a concurrent caller already claimed it, or the row is
                            no longer at the stage the caller read), or the job is archived.

    The miss disambiguation re-reads the in-flight count purely to pick the right
    response (queue the job vs an idempotent row); the claim itself is authoritative, so a
    TOCTOU on that re-read is harmless.
    """
    op = "NOT IN" if exclude else "IN"
    placeholders = ",".join("?" * len(from_stages))
    now = datetime.now(UTC).isoformat()
    busy_sql = "SELECT COUNT(*) FROM jobs WHERE stage='prep_in_progress'"
    row_sql = ""
    row_params: tuple[int, ...] = ()
    if queue_id is not None:
        busy_sql = (
            f"SELECT COUNT(*) FROM jobs AS busy WHERE busy.stage='prep_in_progress' OR {running_prep_sql('busy.id')}"
        )
        row_sql = " AND EXISTS (SELECT 1 FROM prep_queue WHERE id = ? AND job_id = jobs.id AND hold_reason IS NULL)"
        row_params = (queue_id,)
    cur = db.execute(
        f"UPDATE jobs SET stage='prep_in_progress', stage_updated=?, updated_at=? "
        f"WHERE id=? AND stage {op} ({placeholders}) AND stage=? AND jobs.archived_at IS NULL "
        f"AND NOT {running_task_sql('jobs.id', blocked_by)} "
        f"AND ({busy_sql}) < ?" + row_sql,
        (now, now, job_id, *from_stages, audit_old_value, MAX_CONCURRENT_PREPS, *row_params),
    )
    if cur.rowcount == 1:
        # Fold the audit row and the queue row into the claim's transaction (one commit) — see #958.
        write_audit(db, job_id, "stage", audit_old_value, "prep_in_progress", changed_by=changed_by, commit=False)
        # Not left to the trigger: a rebuild of ``jobs`` drops it, and a row that outlived its run would start again.
        db.execute("DELETE FROM prep_queue WHERE job_id = ?", (job_id,))
        db.commit()
        return "claimed"
    db.commit()  # release the (no-op) transaction before disambiguating
    if db.execute(f"SELECT {running_task_sql('?', blocked_by)}", (job_id,)).fetchone()[0]:
        return "prep_running"
    if db.execute(busy_sql).fetchone()[0] >= MAX_CONCURRENT_PREPS:
        return "queue_full"
    return "invalid_stage"


def _reset_after_launch_failure(db: sqlite3.Connection, job_id: str, kind: str, task_id: int) -> None:
    """Return a job whose prep process never started to a state the user can act on (#1424).

    Phase B goes back to ``briefing_ready``. Phase A uses the stranded pass's rule: back
    to ``briefing_ready`` with the path kept when the job's current folder holds a briefing
    (a reactivate-and-prep launch has just moved its folder back), else to ``scored`` with
    the path cleared. A research redo goes through :func:`reset_prep_to_scored`, which returns it
    to its starting stage (#1584). The task is already failed, so the reset passes
    ``require_running=False`` and keeps only the "no newer prep run" half of the run token:
    a newer claim is never overwritten. Best-effort: the caller re-raises the launch error
    either way, and the watchdog's stranded-job pass backstops a reset that fails.
    """
    from findajob.prep.briefing import find_briefing

    reason = "launch_failed"
    try:
        keep_briefing = kind == "prep_phase_b"
        if not keep_briefing and research_redo_origin(db, job_id) is None:
            row = db.execute("SELECT prep_folder_path FROM jobs WHERE id=?", (job_id,)).fetchone()
            keep_briefing = bool(
                row and row[0] and not _only_an_empty_briefing(row[0]) and find_briefing(row[0]) is not None
            )
        if keep_briefing:
            reset_prep_to_briefing_ready(db, job_id, reason=reason, task_id=task_id, require_running=False)
        else:
            reset_prep_to_scored(db, job_id, reason=reason, task_id=task_id, require_running=False)
    except Exception as exc:  # noqa: BLE001 — never mask the launch error being re-raised
        _log_quietly("prep_reset_failed", job_id=job_id, reason=reason, error=f"{type(exc).__name__}: {exc}")


def _launch_prep_subprocess(
    db: sqlite3.Connection,
    job: sqlite3.Row,
    *,
    kind: str = "prep",
    extra_args: tuple[str, ...] = (),
) -> int:
    """Insert a ``background_tasks`` row, then spawn prep_application.

    Returns the new task_id so a caller (e.g. status page) can poll.
    The subprocess reads ``FINDAJOB_BG_TASK_ID`` from env and writes
    back ``status='succeeded'``/``'failed'`` on exit. Watchdog reaps
    stuck rows after the kind-specific timeout in
    :data:`KIND_TIMEOUT_MINUTES`.

    ``kind`` and ``extra_args`` are how the Phase B route (#691)
    re-uses this launcher: ``kind='prep_phase_b'`` gives the watchdog
    a distinct row class to reap into ``briefing_ready`` (not
    ``scored``), and ``extra_args=('--phase=b',)`` tells the
    orchestrator to skip Phase A re-runs.
    """
    task_id = record_start(db, job_id=job["id"], kind=kind)
    try:
        proc = subprocess.Popen(
            [
                sys.executable,
                f"{IMAGE_ROOT}/scripts/prep_application.py",
                *extra_args,
                "--",
                job["company"],
                job["title"],
                job["url"],
                job["id"],
            ],
            start_new_session=True,
            env={**os.environ, TASK_ID_ENV_VAR: str(task_id)},
        )
    except Exception as e:
        try:
            record_failed(db, task_id, error_message=f"Popen failed: {e}")
        except Exception as task_exc:  # noqa: BLE001 - the reset and the launch error still go ahead
            db.rollback()
            error = f"{type(task_exc).__name__}: {task_exc}"
            _log_quietly("prep_task_not_failed", job_id=job["id"], task_id=task_id, error=error)
        _reset_after_launch_failure(db, job["id"], kind, task_id)
        raise
    # Backfill the PID once we have it. Best-effort, and outside the Popen try:
    # the child is already running, so a failed backfill (a locked database)
    # must not mark its task failed. With the run token (#1319) that would make
    # the orchestrator refuse every one of its writes and strand the job.
    try:
        db.execute("UPDATE background_tasks SET pid=? WHERE id=?", (proc.pid, task_id))
        db.commit()
    except Exception as e:  # noqa: BLE001 — the pid is forensic and the watchdog's signal path only
        db.rollback()
        _log_quietly("prep_pid_backfill_failed", job_id=job["id"], task_id=task_id, error=f"{type(e).__name__}: {e}")
    return task_id


def _launch_interview_prep_subprocess(
    db: sqlite3.Connection, job: sqlite3.Row, *, research: bool = False
) -> int | None:
    """Spawn the interview_prep generator unless one is already running.

    The in-flight gate lives here so every entry point shares it: the
    ``background_tasks`` row is inserted only when no ``running`` interview_prep
    row exists for the job (one atomic statement, #1171). Returns the new
    task_id, or ``None`` when a run is already in flight and nothing was
    launched — a re-click or double click is a no-op. The gate keys on the
    ``running`` row, not the process: a run whose process died keeps blocking
    until the watchdog, which runs every 10 minutes, finds its run lock free and
    fails the row (#1586). A run still alive past the 60-minute ceiling keeps
    blocking until the watchdog stops it at 120 minutes. The row also provides the operator-visible status surface
    that the prior sentinel-file approach lacked.

    ``research`` passes ``--research``, the only thing that lets the run pay for
    the company research (#1585). It goes before the ``--``, so the job fields
    keep their places."""
    task_id = record_start_if_idle(db, job_id=job["id"], kind="interview_prep")
    if task_id is None:
        log_event("interview_prep_already_running", job_id=job["id"])
        return None
    try:
        proc = subprocess.Popen(
            [
                sys.executable,
                f"{IMAGE_ROOT}/scripts/interview_prep.py",
                *(("--research",) if research else ()),
                "--",
                job["company"],
                job["title"],
                job["id"],
            ],
            start_new_session=True,
            env={**os.environ, TASK_ID_ENV_VAR: str(task_id)},
        )
    except Exception as e:
        record_failed(db, task_id, error_message=f"Popen failed: {e}")
        raise
    # Backfill the PID once we have it. Best-effort, and outside the Popen try:
    # the child is already running, so a failed backfill must not mark its task
    # failed — that would reopen the in-flight gate while the run spends (#1171).
    try:
        db.execute("UPDATE background_tasks SET pid=? WHERE id=?", (proc.pid, task_id))
        db.commit()
    except Exception as e:  # noqa: BLE001 — the run also records its own pid
        log_event(
            "interview_prep_pid_backfill_failed", job_id=job["id"], task_id=task_id, error=f"{type(e).__name__}: {e}"
        )
    return task_id


def _transition_stage(
    db: sqlite3.Connection,
    job: sqlite3.Row,
    new_stage: str,
    event_name: str,
    *,
    changed_by: str | None = None,
    expect_stage: str | None = None,
    also_require: tuple[str, tuple[str, ...]] = ("", ()),
    same_commit: Callable[[], None] | None = None,
) -> None:
    """Apply a plain stage transition: UPDATE, audit, log. No folder work.

    With ``expect_stage`` the ``UPDATE`` lands only while the row is still at that
    stage and no prep task of the job runs; otherwise :class:`StageMoved` is raised
    and nothing is written. ``also_require`` (SQL starting with ``AND``, and its
    parameters) adds conditions to that same ``UPDATE``; it needs ``expect_stage``.
    ``same_commit`` runs once the ``UPDATE`` has landed, and what it writes commits with it.
    """
    now = datetime.now(UTC).isoformat()
    guard, guard_params = _stage_guard(expect_stage)
    also, also_params = also_require
    cur = db.execute(
        "UPDATE jobs SET stage=?, stage_updated=?, updated_at=? WHERE id=?" + guard + also,
        (new_stage, now, now, job["id"], *guard_params, *also_params),
    )
    if expect_stage is not None:
        _require_landed(db, cur)
    if same_commit is not None:
        same_commit()
    # Stage UPDATE + audit row commit as one transaction (#958): write_audit's
    # default commit flushes both, so the stage never lands without its audit row.
    write_audit(db, job["id"], "stage", job["stage"], new_stage, changed_by=changed_by)
    log_event(
        event_name,
        job_id=job["id"],
        company=job["company"],
        title=job["title"],
        stage=new_stage,
    )


def _move_folder_to_applied(db: sqlite3.Connection, job: sqlite3.Row) -> bool:
    """Move a prep folder from companies/ to companies/_applied/ + snapshot *.md.

    Snapshots every ``*.md`` in the moved folder to ``{name}.applied-{date}.md``
    siblings (#210) so later in-browser edits don't overwrite the as-sent state.

    Returns True if a folder was actually moved.
    """
    jd = db.execute("SELECT prep_folder_path FROM jobs WHERE id=?", (job["id"],)).fetchone()
    folder = resolve_prep_folder(jd["prep_folder_path"] if jd else None, os.path.join(BASE, "companies"))
    if not folder or not os.path.isdir(folder):
        return False
    applied_dir = os.path.join(BASE, "companies", "_applied")
    os.makedirs(applied_dir, exist_ok=True)
    dest = os.path.join(applied_dir, os.path.basename(folder))
    shutil.move(folder, dest)
    db.execute("UPDATE jobs SET prep_folder_path=? WHERE id=?", (dest, job["id"]))
    db.commit()
    snapshot_applied_md_files(dest)
    log_event("folder_moved_to_applied", job_id=job["id"], folder=os.path.basename(folder))
    return True


RedoScope = Literal["all", "research", "sent", "interview_files", "unreadable"]


def redo_scope(job: Any) -> RedoScope:
    """What a Redo of the job would do, or why it is refused (#1584). Reads the folder, writes nothing.

    ``job`` needs ``stage``, ``synthetic`` and ``prep_folder_path``. After a claim, give the stage from before
    it: a folder that is gone means a full Redo only with the drafts ready.

    ``all``: delete the folder, then run both phases. ``research``: run the research only and delete
    nothing. The other three refuse: ``sent`` (the folder holds sent drafts), ``interview_files`` (a real
    job without drafts has interview files, which new research would take off its page) and
    ``unreadable`` (findajob cannot tell what a Redo would replace).

    ``sent`` comes from the ``*.applied-DATE.md`` snapshots, which apply writes and its undo deletes (#1401).
    A job can leave the applied stages by other doors (a backup, a pass and its undo) and keep them, so
    the stage alone does not say it.
    """
    contents = folder_contents(job["prep_folder_path"], os.path.join(BASE, "companies"))
    if contents == "unknown":
        return "unreadable"
    if contents == "sent":
        return "sent"
    if job["synthetic"] or contents == "drafts":
        return "all"
    if contents == "interview":
        return "interview_files"
    if contents == "gone" and job["stage"] == "materials_drafted":
        return "all"
    return "research"


RESEARCH_REDO_FROM: tuple[str, ...] = ("scored", "briefing_ready", "materials_drafted")
"""The stages at which the job page offers "Redo the research…" (#1584)."""


def research_redo_offered(job: Any) -> bool:
    """Whether the job page offers "Redo the research…" for the job as it is now (#1584). Read-only.

    ``job`` needs ``stage``, ``synthetic``, ``prep_folder_path``, ``dupe_of`` and ``archived_at``. The page and
    the failure notice both ask this, so a notice never names a button the page does not have. A running
    prep or a place in the queue also hides the button, but only for a while, so they are left to the page:
    when the notice goes out, the task of the run that failed is still ``running``.
    """
    if job["synthetic"] or job["dupe_of"] or job["archived_at"] is not None or job["stage"] not in RESEARCH_REDO_FROM:
        return False
    return (
        redo_scope(job) == "research"
        and research_state(job["prep_folder_path"], os.path.join(BASE, "companies")) == "ready"
    )


def failed_redo_standing(db: sqlite3.Connection, job_id: str) -> RedoStanding:
    """What the notice about a failed research redo may say (#1584). Ask after the reset, just before sending.

    ``gone``: the job has no old research any more, so its reset was the usual one. ``unsure``: findajob
    cannot tell. ``kept``: the old research is there and the job points at it. ``offered``: the same, and the job page
    offers to redo it. Never raises.
    """
    try:
        cur = db.cursor()
        cur.row_factory = sqlite3.Row
        job = cur.execute(
            "SELECT stage, synthetic, prep_folder_path, dupe_of, archived_at FROM jobs WHERE id=?", (job_id,)
        ).fetchone()
    except sqlite3.Error:
        return "unsure"
    if job is None:
        return "unsure"
    state = research_state(job["prep_folder_path"], os.path.join(BASE, "companies"))
    if state == "ready":
        return "offered" if research_redo_offered(job) else "kept"
    # At another stage the usual text would name a button that is not there.
    return "gone" if state == "missing" and job["stage"] == "scored" else "unsure"


def _undo_prep_claim(db: sqlite3.Connection, job: sqlite3.Row, restore_stage: str, reason: str) -> None:
    """Hand a just-won :func:`claim_prep_slot` back: ``prep_in_progress`` -> ``restore_stage``, with its audit row.

    Guards on ``stage='prep_in_progress'`` so it never overwrites a stage another writer set since.
    The folder and ``prep_folder_path`` are not touched: the claim did not touch them. ``reason`` goes to the log.
    """
    now = datetime.now(UTC).isoformat()
    cur = db.execute(
        "UPDATE jobs SET stage=?, stage_updated=?, updated_at=? WHERE id=? AND stage='prep_in_progress'",
        (restore_stage, now, now, job["id"]),
    )
    if cur.rowcount == 0:
        db.commit()
        return
    write_audit(db, job["id"], "stage", "prep_in_progress", restore_stage)  # commits with the UPDATE (#958)
    _log_quietly("prep_claim_undone", job_id=job["id"], stage=restore_stage, reason=reason)


_REDO_BLOCKED_BY = prep_queue.BLOCKED_BY["redo"]
"""Running tasks of the job that refuse a Redo: each writes into the folder that Redo deletes (#1523)."""


def _execute_regenerate(
    db: sqlite3.Connection, job: sqlite3.Row, *, scope: RedoScope, source_event: str, queue_id: int | None = None
) -> str:
    """Claim a job for regeneration, then (on success) launch a fresh prep run.

    ``scope`` is what the caller's :func:`redo_scope` answered: ``all`` deletes the old prep folder and
    runs both phases; ``research`` runs Phase A only and touches neither the folder nor its path. The claim
    of a research redo is marked :data:`RESEARCH_REDO`, which is how the run and its resets know it (#1584).

    The atomic claim is the FIRST mutation (#957): the destructive ``rmtree`` and
    the subprocess launch run only for the ``"claimed"`` winner, so two concurrent
    regenerates can't both delete the folder and both launch. regenerate proceeds
    from any stage except ``prep_in_progress`` (the caller's idempotency fast-path
    already returned for live runs).

    The claim refuses a job at or after applying, so an apply that commits between the
    caller's stage read and the claim is a missed claim, not a deletion. The scope is then
    decided again from the row read back AFTER the claim, never from the caller's row: that row can be
    stale, and a Phase B that failed meanwhile leaves the same stage with draft files. Any other answer
    than ``scope`` hands the claim back, and nothing is deleted, launched or changed.

    Returns the claim outcome (``"claimed" | "prep_running" | "queue_full" | "invalid_stage"``), or a key of
    :data:`_CLAIM_HANDED_BACK` for a claim handed back, so the dashboard handler (HTMX row) and the
    materials-page handler (redirect) can render their own response shapes. Shared by both so the
    side-effect sequence — and now the claim — lives in one place.
    """
    claim = claim_prep_slot(
        db,
        job["id"],
        from_stages=("prep_in_progress", *APPLIED_ONWARD_STAGES),
        exclude=True,
        audit_old_value=job["stage"],
        changed_by=RESEARCH_REDO if scope == "research" else None,
        queue_id=queue_id,
        blocked_by=_REDO_BLOCKED_BY,
    )
    if claim != "claimed":
        return claim

    # Stage change + its audit row were committed atomically inside the claim (#958).
    # Re-read the row: the one passed in was read before the claim and can be stale.
    fresh = db.execute("SELECT stage, synthetic, prep_folder_path FROM jobs WHERE id=?", (job["id"],)).fetchone()
    if fresh is None or fresh["stage"] != "prep_in_progress":
        return "invalid_stage"  # another writer moved the job after our claim: delete and launch nothing
    # The stage from before the claim: every claimed job is at prep_in_progress.
    scope_now = redo_scope({**dict(fresh), "stage": job["stage"]})
    if scope_now != scope:
        outcome = _SCOPE_REFUSALS.get(scope_now, _REDO_CHANGED).outcome
        _undo_prep_claim(db, job, job["stage"], "sent_materials_kept" if outcome == "sent_kept" else outcome)
        return outcome

    if scope == "all" and scope_now == "all":  # the only way to the rmtree
        folder = resolve_prep_folder(fresh["prep_folder_path"], os.path.join(BASE, "companies"))
        if folder and os.path.isdir(folder):
            shutil.rmtree(folder)
            _log_quietly("folder_removed_for_regen", job_id=job["id"], folder=os.path.basename(folder))
        db.execute("UPDATE jobs SET prep_folder_path=NULL WHERE id=?", (job["id"],))
    db.execute("UPDATE jobs SET apply_flag=1 WHERE id=?", (job["id"],))
    db.commit()
    _log_quietly(
        source_event,
        job_id=job["id"],
        company=job["company"],
        title=job["title"],
    )

    _launch_prep_subprocess(db, job, extra_args=("--phase=a",) if scope == "research" else ())
    return "claimed"


def prep_is_running(db: sqlite3.Connection, job_id: str, stage: str) -> bool:
    """True when a prep run owns the job (#1141, #1409). Read-only.

    The stage alone is not enough: under ``--phase=all`` Phase B runs while the
    row sits at ``briefing_ready``. A running prep task for the job says the
    child is alive. Folder-moving actions (waitlist, reject, apply) refuse
    while this is True, because the running prep would keep writing into the
    old path.
    """
    if stage == "prep_in_progress":
        return True
    return bool(db.execute(f"SELECT {running_prep_sql('?')}", (job_id,)).fetchone()[0])


def undo_apply_open(db: sqlite3.Connection, job_id: str) -> bool:
    """True while a job's apply can still be undone (the 30-second window). Read-only.

    The window counts from the row that entered ``applied`` in the job's current
    run (:func:`_stage_run`), not from the newest row into ``applied``: an Undo
    Interview back to applied writes such a row, and must not reopen an undo that
    moves the folder and deletes the sent-materials snapshots (#1481). The entry
    must come from a stage in :data:`APPLY_FROM`; any other entry (an undo that
    fell back to ``applied``) keeps the window shut.

    SQL-side window check: both the apply route's ``write_audit`` and this gate
    use SQLite's ``datetime('now')``, so test seeds and production writes are
    comparable without Python/DB clock drift.
    """
    path = _stage_run(db, job_id)
    # Fail closed: the window needs a real apply, a row into ``applied`` from a stage Apply
    # accepts. An undo that falls back to ``applied`` on a job with no apply row writes the
    # first ``applied`` on the path itself, and must not open an Undo that deletes files.
    if len(path) < 2 or path[-1].stage != "applied" or path[-1].entered_at is None:
        return False
    if path[-2].stage not in APPLY_FROM:
        return False
    return bool(db.execute("SELECT ? > datetime('now', '-30 seconds')", (path[-1].entered_at,)).fetchone()[0])


# ── gate functions: the prep-launching actions (#1401) ──
#
# One function per action. Every route that performs the action calls it: the
# board handler, the materials handler where one exists, and the job page. A
# function takes ``(db, fingerprint, ...)``, reads the row columns it needs,
# runs its gates in a fixed order, does the transition and returns an
# ``ActionResult``. Each route set turns the result into its own response. A
# refusal comes before any write, with one deliberate exception: on its default
# path ``request_continue_prep`` resurfaces a kept briefing (``scored`` ->
# ``briefing_ready``, no spend, #1222) before the spend and claim checks, so a
# refusal after that leaves the job at ``briefing_ready``. None of these
# functions imports FastAPI.
#
# The spend-ceiling and free-mode gates are imported inside the helpers so that
# ``findajob.spend_ceiling`` and ``findajob.llm.free_mode`` are read at call
# time: a patch of ``findajob.spend_ceiling.check_launch_gate`` or of
# ``findajob.llm.free_mode.launch_refusal`` reaches every caller.


@dataclass(frozen=True)
class ActionResult:
    """What a ``request_*`` gate function did, for the caller to turn into a response."""

    outcome: Literal[
        "done",
        "already",
        "not_found",
        "wrong_stage",
        "prep_running",
        "interview_running",
        "queue_full",
        "queued",
        "lost_race",
        "spend_ceiling",
        "free_refused",
        "undo_expired",
        "bad_target",
        "sent_kept",
        "redo_no_posting",
        "redo_research_no_posting",
        "redo_unreadable",
        "redo_interview_files",
        "redo_changed",
        "no_credit",
        "busy",
        "posting_exists",
        "posting_too_short",
        "posting_missing",
        "folder_unreadable",
    ]
    """``interview_running`` comes from :func:`request_prep` and :func:`request_reactivate_and_prep` only: an
    interview-prep run of the job is going, which can be buying the same research (#1614).
    ``posting_missing`` and ``folder_unreadable`` come from :func:`request_interview_research` only:
    the research needs a posting first, or findajob cannot tell whether the research is there already.
    The ``redo_*`` outcomes come from :func:`request_regenerate` only."""
    stage: str | None = None
    """The restored or new stage on ``done``; the current stage on ``wrong_stage``."""
    spend: "LaunchGateRefusal | None" = None
    """The refusal on ``spend_ceiling``: the board's 402 text needs the amounts. Not set by
    :func:`request_start_waiting_preps`."""
    sentence: str | None = None
    """The free-mode sentence on ``free_refused``, the words of ``folder_unreadable``, and what an interview
    ``launch_note`` says. With ``no_research``, ``folder_unreadable`` and ``over_budget`` it is the whole
    notice, with :data:`INTERVIEW_MARKED` already in front when the stage moved; with the other notes it is not."""
    stage_changed: bool = False
    """``request_interview`` only: the call moved the job into ``interview``."""
    launch_note: (
        Literal["free_refused", "already_running", "posting_missing", "no_research", "folder_unreadable", "over_budget"]
        | None
    ) = None
    """``request_interview`` only: why no interview-prep run was started. ``no_research``: the company was
    never researched, which needs its own click (:func:`request_interview_research`). ``folder_unreadable``:
    findajob cannot tell whether it was. ``over_budget``: the stage moved and the monthly budget is used up."""
    held: bool = False
    """``queued`` only: the job already had a row and it is held, so it does not start by itself."""
    missing: Literal["source", "target"] | None = None
    """``request_reattribute`` and ``request_record_rejection_email``: what a ``not_found`` is about.

    ``source`` is the job being moved (or the rejection suggestion); ``target`` is the job it goes to."""


_SCOPE_REFUSALS: dict[str, ActionResult] = {
    "sent": ActionResult("sent_kept"),
    "interview_files": ActionResult("redo_interview_files"),
    "unreadable": ActionResult("redo_unreadable"),
}
""":func:`redo_scope` answers that refuse a Redo, before the claim and again after it (#1584)."""
_REDO_CHANGED = ActionResult("redo_changed")
_CLAIM_HANDED_BACK = {result.outcome: result for result in (*_SCOPE_REFUSALS.values(), _REDO_CHANGED)}
"""What :func:`_execute_regenerate` answers when it handed its claim back."""


def _spend_refusal(db: sqlite3.Connection) -> ActionResult | None:
    from findajob.spend_ceiling import check_launch_gate

    refusal = check_launch_gate(db)
    return None if refusal is None else ActionResult("spend_ceiling", spend=refusal)


def _free_refusal(kind: str) -> ActionResult | None:
    from findajob.llm.free_mode import launch_refusal

    sentence = launch_refusal(kind)
    return None if sentence is None else ActionResult("free_refused", sentence=sentence)


def _claim_outcome(claim: str, db: sqlite3.Connection | None = None, job_id: str | None = None) -> ActionResult | None:
    """A missed :func:`claim_prep_slot` as a result; ``None`` when this caller won (``"claimed"``).

    ``prep_running`` (a task that refuses this start runs), ``queue_full`` and the outcomes of a claim that a Redo
    handed back map to the result of the same name.
    ``invalid_stage`` is ``lost_race`` (a concurrent caller claimed it first) unless the caller
    passes ``db`` and ``job_id`` and the job now sits at or after applying: then the claim missed
    because the job was applied since the caller read it, and the result is ``wrong_stage`` with
    that stage, the same answer the caller's own stage check gives. Prep and Redo pass them.
    """
    if claim == "prep_running":
        return ActionResult("prep_running")
    if claim == "queue_full":
        return ActionResult("queue_full")
    if claim in _CLAIM_HANDED_BACK:
        return _CLAIM_HANDED_BACK[claim]
    if claim == "invalid_stage":
        if db is not None and job_id is not None:
            row = db.execute("SELECT stage FROM jobs WHERE id=?", (job_id,)).fetchone()
            if row is not None and row["stage"] in APPLIED_ONWARD_STAGES:
                return ActionResult("wrong_stage", stage=row["stage"])
        return ActionResult("lost_race")  # a concurrent caller claimed it first
    return None


def _name_the_run(db: sqlite3.Connection, job_id: str, result: ActionResult) -> ActionResult:
    """``prep_running`` as ``interview_running`` when it is an interview-prep run that goes (#1614).

    A page of a job with a running prep already shows that run. Nothing on the page of a job taken back from
    its interview does, so the pages must say it. Any other result is returned as it is. The run may have
    ended since the refusal: then the one that ended last is the one that refused.
    """
    if result.outcome != "prep_running":
        return result
    kinds = prep_queue.BLOCKED_BY["research"]
    row = db.execute(
        f"SELECT kind FROM background_tasks WHERE job_id = ? AND kind IN ({', '.join('?' * len(kinds))}) "
        "ORDER BY status = 'running' DESC, status = 'running' AND kind != 'interview_prep' DESC, "
        "finished_at DESC, id DESC LIMIT 1",
        (job_id, *kinds),
    ).fetchone()
    return ActionResult("interview_running") if row is not None and row[0] == "interview_prep" else result


def _already_queued(row: prep_queue.QueueEntry, stage: str) -> ActionResult:
    return ActionResult("queued", stage=stage, held=row.hold_reason is not None)


def _add_to_queue(
    db: sqlite3.Connection, job_id: str, action: str, stage: str, agreed: prep_queue.Agreed | None = None
) -> ActionResult:
    """Put a job at the back of the line. ``stage`` is the one the caller read, and it does not change.

    Nothing added means: a row from another click (``queued``), a run of the job that refuses
    this start (``prep_running``), or a job that was moved or archived since the read (``lost_race``).
    """
    if prep_queue.add(db, job_id, action, stage, agreed):
        _log_quietly("prep_queued", job_id=job_id, action=action)
        return ActionResult("queued", stage=stage)
    row = prep_queue.entry(db, job_id)
    if row is not None:
        return _already_queued(row, stage)
    blocked_by = running_task_sql("?", prep_queue.BLOCKED_BY[action])
    being_made = db.execute(f"SELECT {blocked_by}", (job_id,)).fetchone()[0]
    return ActionResult("prep_running" if being_made or prep_is_running(db, job_id, stage) else "lost_race")


def _wait_in_line(
    db: sqlite3.Connection,
    job_id: str,
    action: str,
    stage: str,
    queue_id: int | None,
    agreed: prep_queue.Agreed | None = None,
) -> ActionResult | None:
    """What a direct click does instead of claiming a slot, or ``None`` when it may claim now (#1523).

    Called after every refusal of the gate. A job with a row keeps its action, place and hold,
    whatever this click asked for. Behind another job in line, this one goes to the back; held
    jobs do not count. A start from the queue (``queue_id``) never waits. ``agreed`` is for a Redo
    (:func:`request_regenerate`) and goes into its row.
    """
    if queue_id is not None:
        return None
    if prep_is_running(db, job_id, stage):
        return ActionResult("prep_running")  # the claim's own refusal, which a row must not hide
    row = prep_queue.entry(db, job_id)
    if row is not None:
        return _already_queued(row, stage)
    return _add_to_queue(db, job_id, action, stage, agreed) if prep_queue.anyone_in_line(db, but=job_id) else None


def _queue_if_full(
    db: sqlite3.Connection,
    missed: ActionResult,
    job_id: str,
    action: str,
    stage: str,
    queue_id: int | None,
    agreed: prep_queue.Agreed | None = None,
) -> ActionResult:
    """A missed claim's result; for a direct click, a full cap puts the job in line instead."""
    if missed.outcome != "queue_full" or queue_id is not None:
        return missed
    return _add_to_queue(db, job_id, action, stage, agreed)


# Stages at or after applying. Prep and Redo refuse here (#1401): a prep claim
# would pull the job back into prep, and Redo would delete the folder that holds
# the materials actually sent.
APPLIED_ONWARD_STAGES: tuple[str, ...] = (
    "applied",
    "response_received",
    "interview",
    "offer",
    "not_selected",
    "withdrawn",
    "withdrawn_fallback",
)

# Source stages each action accepts: the stages where the board, job page or materials page shows its button (#1413)
PREP_FROM: tuple[str, ...] = ("scored", "manual_review")
APPLY_FROM: tuple[str, ...] = ("scored", "briefing_ready", "materials_drafted")
WAITLIST_FROM: tuple[str, ...] = ("scored", "manual_review", "briefing_ready", "materials_drafted")
REJECT_FROM: tuple[str, ...] = (
    "scored",
    "manual_review",
    "briefing_ready",
    "materials_drafted",
    "waitlisted",
    "withdrawn_fallback",
)
INTERVIEW_FROM: tuple[str, ...] = ("applied", "response_received", "interview", "offer")
OFFER_FROM: tuple[str, ...] = ("applied", "response_received", "interview")
WITHDRAW_FROM: tuple[str, ...] = ("applied", "response_received", "interview", "offer")


def request_prep(
    db: sqlite3.Connection, fingerprint: str, *, source_event: str = "web_prep_dispatched", queue_id: int | None = None
) -> ActionResult:
    """Research a job: launch Phase A (the briefing). Board ``/prep``, job page "Research it".

    Gate order: unknown fingerprint (``not_found``) -> ``prep_in_progress``,
    ``briefing_ready`` or ``materials_drafted`` (``already``) -> a stage at or after applying
    or outside :data:`PREP_FROM` (``wrong_stage``) -> a kept briefing (#1222: resurface it to
    ``briefing_ready``, flag it, no spend, no launch; ``done`` with
    ``stage='briefing_ready'``; a direct click only) -> spend ceiling -> free mode (``prep``) -> the
    queue (``queued``: :func:`_wait_in_line`) -> the atomic claim (``prep_running``, ``interview_running``,
    ``lost_race``, or ``queued`` when every slot is taken) -> flag, log, launch ``--phase=a``. The queue
    and the claim both refuse while an interview-prep run of the job goes (#1614). A concurrent apply
    answers ``wrong_stage``, or ``lost_race`` when every slot is taken or another job is in line.
    A job with a queue row is not resurfaced: the stage change would delete the row.

    ``queue_id`` claims from that ``prep_queue`` row (:func:`claim_prep_slot`), and ``done`` then
    always means a launch. It never resurfaces a kept briefing here: that stage write would not
    check the row, so a job just taken out would still move. The run's Phase A resurfaces it
    after the claim, before any LLM call.
    """
    job = db.execute("SELECT id, title, company, url, stage FROM jobs WHERE fingerprint=?", (fingerprint,)).fetchone()
    if job is None:
        return ActionResult("not_found")
    if job["stage"] in ("prep_in_progress", "briefing_ready", "materials_drafted"):
        return ActionResult("already", stage=job["stage"])
    # A stale page must never pull a job the user has applied to back into
    # prep: the claim would overwrite its stage and spend on a new run.
    if job["stage"] in APPLIED_ONWARD_STAGES or job["stage"] not in PREP_FROM:
        return ActionResult("wrong_stage", stage=job["stage"])

    # The resurface runs before the spend gate: Phase A's work is on disk, so
    # nothing is spent.
    if queue_id is None and prep_queue.entry(db, job["id"]) is None and resurface_briefing(db, job["id"]):
        db.execute("UPDATE jobs SET apply_flag=1 WHERE id=?", (job["id"],))
        db.commit()
        return ActionResult("done", stage="briefing_ready")

    refused = _spend_refusal(db) or _free_refusal("prep")
    if refused is not None:
        return refused

    waits = _wait_in_line(db, job["id"], "research", job["stage"], queue_id)
    if waits is not None:
        return _name_the_run(db, job["id"], waits)

    # The claim is the first mutation (#957): a double-click wins at most one slot.
    missed = _claim_outcome(
        claim_prep_slot(
            db,
            job["id"],
            from_stages=PREP_FROM,
            audit_old_value=job["stage"],
            queue_id=queue_id,
            blocked_by=prep_queue.BLOCKED_BY["research"],
        ),
        db,
        job["id"],
    )
    if missed is not None:
        missed = _queue_if_full(db, missed, job["id"], "research", job["stage"], queue_id)
        return _name_the_run(db, job["id"], missed)

    # Stage change and its audit row were committed atomically inside the claim (#958).
    db.execute("UPDATE jobs SET apply_flag=1 WHERE id=?", (job["id"],))
    db.commit()
    _log_quietly(source_event, job_id=job["id"], company=job["company"], title=job["title"])

    # Phase A only: the user continues from the briefing through continue-prep.
    _launch_prep_subprocess(db, job, extra_args=("--phase=a",))
    return ActionResult("done", stage="prep_in_progress")


def request_continue_prep(
    db: sqlite3.Connection,
    fingerprint: str,
    *,
    resurface_kept_briefing: bool = False,
    refusals_first: bool = False,
    source_event: str = "web_continue_prep_dispatched",
    queue_id: int | None = None,
) -> ActionResult:
    """Write the application: launch Phase B from ``briefing_ready`` (#691).

    Callers: board ``/continue-prep`` (``refusals_first=True``), materials
    ``/continue-prep`` and the job page "Write my application"
    (``resurface_kept_briefing=True``).

    Gate order, default (materials, job page): unknown fingerprint
    (``not_found``) -> ``prep_in_progress`` or ``materials_drafted`` (``already``)
    -> a running prep task of the job (``prep_running``: Phase B under ``--phase=all``
    runs at ``briefing_ready``) -> free mode (``prep_phase_b``) -> with ``resurface_kept_briefing``, a ``scored``
    row whose folder still holds a briefing goes back to ``briefing_ready`` (#1222)
    -> stage must be ``briefing_ready`` (``wrong_stage``, with the current stage)
    -> spend ceiling -> the queue (``queued``: :func:`_wait_in_line`) -> the atomic claim
    (``prep_running``, ``lost_race``, or ``queued`` when every slot is taken) -> log, launch
    ``--phase=b``. The free gate runs before the resurface because the
    resurface writes a stage change, so a refused click changes nothing.

    With ``refusals_first=True`` (the board's order) the refusals come first:
    spend ceiling -> free mode -> unknown fingerprint -> already -> prep running ->
    stage -> queue -> claim.

    The resurface comes before a new queue row, because its stage change deletes the row. So a
    ``scored`` job that already has a row (a queued Redo, say) is not resurfaced: it keeps its
    row and stage, and the answer is ``queued`` after the spend ceiling.

    ``queue_id`` claims from that ``prep_queue`` row (:func:`claim_prep_slot`). It never
    resurfaces a briefing: a job is queued after its resurface, and the stage write here
    would take a row out of the queue without starting it.
    """
    if refusals_first:
        refused = _spend_refusal(db) or _free_refusal("prep_phase_b")
        if refused is not None:
            return refused

    job = db.execute(
        "SELECT id, fingerprint, title, company, url, stage, prep_folder_path FROM jobs WHERE fingerprint=?",
        (fingerprint,),
    ).fetchone()
    if job is None:
        return ActionResult("not_found")
    if job["stage"] in ("prep_in_progress", "materials_drafted"):
        return ActionResult("already", stage=job["stage"])
    if prep_is_running(db, job["id"], job["stage"]):
        return ActionResult("prep_running", stage=job["stage"])

    if not refusals_first:
        refused = _free_refusal("prep_phase_b")
        if refused is not None:
            return refused

    stage = job["stage"]
    if resurface_kept_briefing and queue_id is None and stage == "scored":
        from findajob.prep.briefing import has_kept_briefing

        row = prep_queue.entry(db, job["id"])
        if row is not None and has_kept_briefing(job["prep_folder_path"]):
            return _spend_refusal(db) or _already_queued(row, stage)
        if row is None and resurface_briefing(db, job["id"]):
            stage = "briefing_ready"
    if stage != "briefing_ready":
        return ActionResult("wrong_stage", stage=stage)

    if not refusals_first:
        refused = _spend_refusal(db)
        if refused is not None:
            return refused

    waits = _wait_in_line(db, job["id"], "write", stage, queue_id)
    if waits is not None:
        return waits

    claim = claim_prep_slot(
        db,
        job["id"],
        from_stages=("briefing_ready",),
        audit_old_value=stage,
        queue_id=queue_id,
        blocked_by=prep_queue.BLOCKED_BY["write"],
    )
    missed = _claim_outcome(claim)
    if missed is not None:
        return _queue_if_full(db, missed, job["id"], "write", stage, queue_id)

    _log_quietly(source_event, job_id=job["id"], company=job["company"], title=job["title"])
    _launch_prep_subprocess(db, job, kind="prep_phase_b", extra_args=("--phase=b",))
    return ActionResult("done", stage="prep_in_progress")


def request_regenerate(
    db: sqlite3.Connection,
    fingerprint: str,
    *,
    refusals_first: bool = False,
    agreed: prep_queue.Agreed = "all",
    research_only: bool = False,
    source_event: str = "web_regen_dispatched",
    queue_id: int | None = None,
) -> ActionResult:
    """Redo a job's prep. :func:`redo_scope` says how much of it.

    With drafts, and on an outreach job: delete the prep folder and run prep from scratch. On a real job
    without drafts: run the research only and delete nothing; the old research stays until the new one
    is saved (#1584).

    Callers: board ``/regenerate`` (``refusals_first=True``), materials
    ``/regenerate`` and the job page "Redo my drafts". ``agreed`` is what the user was told. After
    ``research`` this never does a full Redo: when the scope is ``all`` by now, the answer is
    ``redo_changed`` and nothing is deleted. After ``all`` a scope of ``research`` runs the research only.
    ``research_only`` is for the job page's "Redo the research": it implies ``research``, and the job must
    still offer that button.

    Gate order, default (materials, job page): unknown fingerprint (``not_found``)
    -> ``prep_in_progress`` (``already``: never clobber a live run) -> a running prep
    task of the job (``prep_running``: the run writes into the folder Redo deletes) -> a stage at
    or after applying (``wrong_stage``: never delete sent materials) -> the scope (``sent_kept``: the
    folder holds applied snapshots, so the drafts were sent and the job left the applied stages by
    another door; ``redo_interview_files``; ``redo_unreadable``; decided again after the claim) -> a full
    Redo that the user did not agree to, or with ``research_only`` a job that does not offer it any
    more (``redo_changed``) -> a podcast, study
    guide, flashcards or interview notes being made (``prep_running``: they are written into that folder; the claim
    refuses them too) -> a real job with no usable posting
    (``redo_no_posting``: Redo deletes the drafts first and the run could not replace them;
    ``redo_research_no_posting`` when only the research would run) -> spend
    ceiling -> free mode (``prep``) -> the queue (``queued``: :func:`_wait_in_line`, nothing is
    deleted) -> :func:`_execute_regenerate` (the claim first, then the scope again, then for a full Redo
    the ``rmtree``, then the launch; ``prep_running`` when a run started meanwhile,
    ``lost_race``, ``queued`` when every slot is taken, or a scope refusal or ``redo_changed`` with the
    claim handed back). A concurrent apply answers
    ``wrong_stage``, or ``lost_race`` when every slot is taken or another job is in line.

    With ``refusals_first=True`` (the board's order): spend ceiling -> free mode ->
    unknown fingerprint -> already -> prep running -> applied onward -> scope -> agreed ->
    being made -> no posting -> queue -> execute.

    ``queue_id`` claims from that ``prep_queue`` row (:func:`claim_prep_slot`). The row holds ``agreed``, and
    its start passes it back in (:func:`_start_from_row`).
    """
    if research_only:
        agreed = "research"
    if refusals_first:
        refused = _spend_refusal(db) or _free_refusal("prep")
        if refused is not None:
            return refused

    job = db.execute(
        "SELECT id, title, company, url, stage, prep_folder_path, raw_jd_text, synthetic, dupe_of, archived_at "
        "FROM jobs WHERE fingerprint=?",
        (fingerprint,),
    ).fetchone()
    if job is None:
        return ActionResult("not_found")
    if job["stage"] == "prep_in_progress":
        return ActionResult("already", stage=job["stage"])
    # A run that still owns the job (Phase B at briefing_ready) would keep writing into the
    # folder that Redo deletes.
    if prep_is_running(db, job["id"], job["stage"]):
        return ActionResult("prep_running", stage=job["stage"])
    # Irreversible: a full Redo deletes the prep folder. After applying,
    # that folder holds the materials actually sent, so a stale "Redo" click
    # must refuse before any write.
    if job["stage"] in APPLIED_ONWARD_STAGES:
        return ActionResult("wrong_stage", stage=job["stage"])
    scope = redo_scope(job)
    if scope in _SCOPE_REFUSALS:
        return _SCOPE_REFUSALS[scope]
    # The claim's own check needs the scope to stay as it is here, so this holds after the claim too.
    if agreed != "all" and scope != "research":
        return _REDO_CHANGED
    if research_only and not research_redo_offered(job):
        return _REDO_CHANGED
    # An episode, a study guide or flashcards being made would be lost with the folder. Checked again in the claim.
    if db.execute(f"SELECT {running_task_sql('?', FOLDER_TASK_KINDS)}", (job["id"],)).fetchone()[0]:
        return ActionResult("prep_running", stage=job["stage"])
    if not job["synthetic"] and posting_missing(job["raw_jd_text"]):
        return ActionResult("redo_research_no_posting" if scope == "research" else "redo_no_posting")

    if not refusals_first:
        refused = _spend_refusal(db) or _free_refusal("prep")
        if refused is not None:
            return refused

    if scope == "research":
        # From here on the pages say that the research stays, so a row must not be able to delete it.
        agreed = "research"
    waits = _wait_in_line(db, job["id"], "redo", job["stage"], queue_id, agreed)
    if waits is not None:
        return waits

    claim = _execute_regenerate(db, job, scope=scope, source_event=source_event, queue_id=queue_id)
    missed = _claim_outcome(claim, db, job["id"])
    if missed is not None:
        return _queue_if_full(db, missed, job["id"], "redo", job["stage"], queue_id, agreed)
    return ActionResult("done", stage="prep_in_progress")


def request_reactivate_and_prep(
    db: sqlite3.Connection,
    fingerprint: str,
    *,
    source_event: str = "web_reactivate_and_prep_dispatched",
    queue_id: int | None = None,
) -> ActionResult:
    """Bring a waitlisted job back and research it in one step (#702 G9).

    Gate order: unknown fingerprint (``not_found``) -> ``prep_in_progress`` or
    ``materials_drafted`` (``already``) -> stage must be ``waitlisted``
    (``wrong_stage``) -> spend ceiling -> free mode (``prep``) -> the queue (``queued``:
    :func:`_wait_in_line`) -> the atomic claim straight from ``waitlisted`` (``prep_running``,
    ``interview_running`` as for :func:`request_prep`, ``lost_race``, or ``queued`` when every slot is
    taken) -> the folder
    moves back out of ``companies/_waitlisted/``, flag, log, launch. A tripped
    gate, and a job that waits in line, leave the row at ``waitlisted`` with its folder in place.

    ``queue_id`` claims from that ``prep_queue`` row (:func:`claim_prep_slot`).
    """
    job = db.execute(
        "SELECT id, fingerprint, title, company, url, stage FROM jobs WHERE fingerprint=?", (fingerprint,)
    ).fetchone()
    if job is None:
        return ActionResult("not_found")
    if job["stage"] in ("prep_in_progress", "materials_drafted"):
        return ActionResult("already", stage=job["stage"])
    if job["stage"] != "waitlisted":
        return ActionResult("wrong_stage", stage=job["stage"])

    refused = _spend_refusal(db) or _free_refusal("prep")
    if refused is not None:
        return refused

    waits = _wait_in_line(db, job["id"], "bring_back", "waitlisted", queue_id)
    if waits is not None:
        return _name_the_run(db, job["id"], waits)

    # Claiming straight from waitlisted (#957) collapses the audit trail to one
    # waitlisted -> prep_in_progress row, written by the claim (#958).
    claim = claim_prep_slot(
        db,
        job["id"],
        from_stages=("waitlisted",),
        audit_old_value="waitlisted",
        queue_id=queue_id,
        blocked_by=prep_queue.BLOCKED_BY["bring_back"],
    )
    missed = _claim_outcome(claim)
    if missed is not None:
        missed = _queue_if_full(db, missed, job["id"], "bring_back", "waitlisted", queue_id)
        return _name_the_run(db, job["id"], missed)

    # Minimal duplication of handle_reactivate's folder move, which stays
    # canonical for the plain reactivate route and keeps its own audit semantics.
    folder = resolve_prep_folder(
        db.execute("SELECT prep_folder_path FROM jobs WHERE id=?", (job["id"],)).fetchone()[0],
        os.path.join(BASE, "companies"),
    )
    if folder and os.path.isdir(folder):
        dest = os.path.join(BASE, "companies", os.path.basename(folder))
        shutil.move(folder, dest)
        db.execute("UPDATE jobs SET prep_folder_path=? WHERE id=?", (dest, job["id"]))

    db.execute("UPDATE jobs SET apply_flag=1 WHERE id=?", (job["id"],))
    db.commit()
    _log_quietly(source_event, job_id=job["id"], company=job["company"], title=job["title"])

    # The launcher wants the full job row with the url.
    full_job = db.execute("SELECT id, title, company, url, stage FROM jobs WHERE id=?", (job["id"],)).fetchone()
    _launch_prep_subprocess(db, full_job)
    return ActionResult("done", stage="prep_in_progress")


def request_leave_prep_queue(db: sqlite3.Connection, fingerprint: str) -> ActionResult:
    """Take a job out of the prep queue, in line or held (#1523). No stage, folder or audit write.

    Unknown fingerprint is ``not_found``. The delete comes first, so it and a start cannot
    both win: a deleted row claims nothing (``done``). With no row to delete, a job a prep
    run owns is ``wrong_stage`` and any other is ``already``. ``stage`` is the current stage.
    A locked database is ``busy`` and takes nothing out.
    """
    job = db.execute("SELECT id FROM jobs WHERE fingerprint=?", (fingerprint,)).fetchone()
    if job is None:
        return ActionResult("not_found")
    try:
        removed = prep_queue.remove(db, job["id"])
    except sqlite3.OperationalError as exc:
        db.rollback()
        if not is_locked_error(exc):
            raise
        return ActionResult("busy")
    stage = db.execute("SELECT stage FROM jobs WHERE id=?", (job["id"],)).fetchone()["stage"]
    if removed:
        return ActionResult("done", stage=stage)
    if prep_is_running(db, job["id"], stage):
        return ActionResult("wrong_stage", stage=stage)
    return ActionResult("already", stage=stage)


# ── the prep queue: start the jobs in line, hold them, start the held ones (#1523) ──
#
# These start paid work with no click behind it, so: every launch goes through its action's own
# gate and claims its own queue row; a budget or credit stop holds the jobs in line, and only
# :func:`request_start_waiting_preps` puts them back; and no alert, notice or web request runs
# while this connection holds the write lock.

QUEUE_KINDS = {"research": "prep", "write": "prep_phase_b", "redo": "prep", "bring_back": "prep"}
"""Queue action -> the ``free_mode.KIND_ROLES`` kind its gate asks about."""

_QUEUE_DROPS = frozenset(
    {"already", "wrong_stage", "redo_no_posting", "redo_research_no_posting", "not_found", *_CLAIM_HANDED_BACK}
)
"""Outcomes that mean this job can no longer start from its row, so the row goes."""


@dataclass(frozen=True)
class QueuePass:
    """What one :func:`start_queued_preps` pass did."""

    started: tuple[str, ...] = ()
    """Job ids launched, in order."""
    dropped: tuple[tuple[str, str], ...] = ()
    """``(job id, reason)`` for each row removed without starting: an outcome in :data:`_QUEUE_DROPS`, or ``error``."""
    failed: bool = False
    """An error other than a locked database stopped the pass; wait longer before the next one."""


def _queue_kinds(rows: Iterable[prep_queue.QueueEntry]) -> set[str]:
    return {QUEUE_KINDS[row.action] for row in rows}


def _kinds_without_credit(rows: Iterable[prep_queue.QueueEntry]) -> set[str]:
    """The kinds of ``rows`` that need a paid model while there is no credit. A kind whose models are all free
    is never one. Can make a web request, so never call it while holding the write lock."""
    from findajob.llm import free_mode

    return {kind for kind in sorted(_queue_kinds(rows)) if free_mode.credit_used_up([kind])}


_ROW_AGREED: dict[object, prep_queue.Agreed] = {"research": "research", "all": "all", None: "all"}
"""``prep_queue.agreed`` of a Redo -> what its start may do. ``None`` is a row from before migration 0034,
when every Redo said that it deletes. Any other value is not here, and its start is refused (#1584)."""


def _start_from_row(db: sqlite3.Connection, fingerprint: str, row: prep_queue.QueueEntry) -> ActionResult:
    """Run the gate of the row's action, claiming from the row."""
    if row.action == "research":
        return request_prep(db, fingerprint, queue_id=row.id)
    if row.action == "write":
        return request_continue_prep(db, fingerprint, queue_id=row.id)
    if row.action == "redo":
        agreed = _ROW_AGREED.get(row.agreed)
        if agreed is None:
            return _REDO_CHANGED
        return request_regenerate(db, fingerprint, agreed=agreed, queue_id=row.id)
    return request_reactivate_and_prep(db, fingerprint, queue_id=row.id)


def _hold_queue(db: sqlite3.Connection, queue_ids: Sequence[int], reason: Literal["budget", "credit"]) -> None:
    """Hold the rows a pass read, as far as they are still in line. A locked database raises.

    Only those ids: a job the user started after the pass read the line is not among them. For
    ``budget`` the spend is read again under the write lock and nothing is held when there is
    budget again, so a start click that landed first is not undone.
    """
    from findajob.spend_ceiling import over_budget

    held = 0
    try:
        db.execute("BEGIN IMMEDIATE")
        if reason != "budget" or over_budget(db):
            held = prep_queue.hold(db, queue_ids, reason)
        db.commit()
    except BaseException:
        db.rollback()
        raise
    if held:
        _log_quietly("prep_queue_held", reason=reason, count=held)


def _recent_preps_stopped(db: sqlite3.Connection) -> bool:
    """True while the line waits: a prep paused, or the last two to finish both failed, within 10 minutes."""
    kinds = ", ".join(f"'{k}'" for k in PREP_TASK_KINDS)
    recent = "finished_at > datetime('now', '-10 minutes')"
    if db.execute(
        f"SELECT 1 FROM background_tasks WHERE kind IN ({kinds}) AND status='paused' AND {recent} LIMIT 1"
    ).fetchone():
        return True
    last = db.execute(
        f"SELECT status='failed' AND {recent} FROM background_tasks "
        f"WHERE kind IN ({kinds}) AND finished_at IS NOT NULL ORDER BY finished_at DESC, id DESC LIMIT 2"
    ).fetchall()
    return len(last) == 2 and all(row[0] for row in last)


def _claimed_since(db: sqlite3.Connection, job_id: str, audit_id: int) -> bool:
    """True when a prep claim of the job committed after ``audit_id``: the claim writes this audit row itself."""
    row = db.execute(
        "SELECT 1 FROM audit_log WHERE job_id=? AND id>? AND field_changed='stage' AND new_value='prep_in_progress'",
        (job_id, audit_id),
    ).fetchone()
    return row is not None


def _drop_queue_row(db: sqlite3.Connection, row: prep_queue.QueueEntry, reason: str) -> bool:
    """Remove a row that cannot start, by its own id: the user may have queued the job again since."""
    removed = prep_queue.remove_entry(db, row.id)
    if removed:
        _log_quietly("prep_queue_dropped", job_id=row.job_id, action=row.action, reason=reason)
    return removed


def _after_failed_start(
    db: sqlite3.Connection,
    row: prep_queue.QueueEntry,
    job: sqlite3.Row,
    before: tuple[int, int],
    exc: Exception,
) -> Literal["kept", "dropped", "started", "gone"]:
    """Settle a queued job whose gate raised ``exc``. The caller has rolled back and stops the pass.

    ``before`` is the newest audit and task id from just before the gate ran.

    Row still there: nothing started. A locked database keeps it for the next pass; any other
    error removes it (``dropped``), so one broken job cannot block the line for good.

    Row gone and the claim landed: a job at ``prep_in_progress`` with a running prep task was
    launched (``started``). Otherwise the job goes back to a stage the user can act on (a research redo
    to the one it started from), unless the launcher already put it there; its run is recorded as a
    failed prep task, so an error that repeats makes the line wait (:func:`_recent_preps_stopped`)
    instead of emptying it; and one
    "Prep failed" notice says so, because nobody is watching a request. A reset that raises is
    logged and left to the watchdog's stranded pass, with no notice. Row gone without a claim
    means the user took the job out meanwhile: nothing to do.
    """
    last_audit, last_task = before
    locked = isinstance(exc, sqlite3.OperationalError) and is_locked_error(exc)
    if db.execute("SELECT 1 FROM prep_queue WHERE id=?", (row.id,)).fetchone() is not None:
        return "dropped" if not locked and _drop_queue_row(db, row, "error") else "kept"
    if not _claimed_since(db, row.job_id, last_audit):
        return "gone"
    # One statement, so the stage and the task are from the same moment: a click after the
    # launcher's reset can have started a run of its own.
    kinds = ", ".join(f"'{k}'" for k in PREP_TASK_KINDS)
    now = db.execute(
        "SELECT jobs.stage, jobs.stage_updated, task.id AS task_id, task.status FROM jobs "
        "LEFT JOIN background_tasks AS task ON task.id = (SELECT MAX(id) FROM background_tasks "
        f"WHERE job_id = jobs.id AND kind IN ({kinds}) AND id > ?) WHERE jobs.id = ?",
        (last_task, row.job_id),
    ).fetchone()
    if now is None:
        return "gone"
    stage: str | None = now["stage"]
    if stage == "prep_in_progress" and now["status"] == "running":
        return "started"
    redo_from = research_redo_origin(db, row.job_id)
    # The failed task comes before the reset. After it the user can start a new run, and a newer
    # task row than that run's would make ``prep_run_guard`` throw away its paid result.
    message = f"Queued start failed: {type(exc).__name__}: {exc}"
    try:
        if stage == "prep_in_progress" and now["task_id"] is None:
            record_not_started(db, job_id=row.job_id, kind=QUEUE_KINDS[row.action], error_message=message)
        elif now["status"] == "running":  # the launcher could not close it: it would block the next click
            record_failed(db, now["task_id"], error_message=message)
    except Exception as task_exc:  # noqa: BLE001 - the reset and the notice must still go ahead
        db.rollback()
        error = f"{type(task_exc).__name__}: {task_exc}"
        _log_quietly("prep_task_not_failed", job_id=row.job_id, task_id=now["task_id"], error=error)
    if stage == "prep_in_progress":
        try:
            stage = reset_stranded_prep(db, row.job_id, seen_stage_updated=now["stage_updated"])
        except Exception as reset_exc:  # noqa: BLE001 - the watchdog's stranded pass is the backstop
            db.rollback()
            stage = None
            error = f"{type(reset_exc).__name__}: {reset_exc}"
            _log_quietly("prep_reset_failed", job_id=row.job_id, reason="queued_start_failed", error=error)
    if stage not in ("scored", "briefing_ready" if redo_from is None else redo_from):
        return "gone"  # not reset, or the job moved on: no "try again" text
    from findajob.notifications import ntfy

    if redo_from is not None:
        words = _redo_failed_body("subprocess_failed", failed_redo_standing(db, row.job_id))
    elif stage == "briefing_ready":
        words = _drafts_failed_body("subprocess_failed")
    else:
        words = _research_failed_body("subprocess_failed")
    ntfy.send(f"Prep failed: {job['company']} — {job['title']}", words, kind="prep_failure")
    return "gone"


def start_queued_preps(db: sqlite3.Connection) -> QueuePass:
    """One pass over the prep queue: start the jobs in line while slots are free (#1523).

    With nobody in line it reads one table and returns. Then, in this order, so that a stop is
    recorded even with every slot busy: budget used up -> hold the jobs in line for ``budget``;
    credit used up -> hold those that need a paid model for ``credit``; preps pausing or
    failing (:func:`_recent_preps_stopped`) -> wait. Otherwise each row in order goes through its
    action's gate with its ``queue_id``:

    * ``done``: launched; the claim removed the row. ``queue_full``: stop.
    * ``spend_ceiling``: hold for ``budget``, stop.
    * ``free_refused``: with no credit, hold the rows that need a paid model for ``credit`` and go on
      with the rest; otherwise it is the daily free limit, so the row stays and later rows of that
      kind are passed over.
    * ``prep_running``, ``interview_running``, ``lost_race`` (the row was held, taken out or replaced):
      keep, go on. A row kept behind an interview-prep run starts after it (#1614).
    * an outcome in :data:`_QUEUE_DROPS`: remove the row by its id, go on. When a Redo handed its claim
      back, the claim already removed the row, and the job is reported all the same.
    * an exception: roll back, :func:`_after_failed_start`, stop.

    Never raises for the queue's own work: an error outside a gate is rolled back, logged and
    reported as ``failed``, and touches no row. The connection must have no open transaction.
    """
    if db.in_transaction:
        raise RuntimeError("start_queued_preps needs a connection with no open transaction")
    started: list[str] = []
    dropped: list[tuple[str, str]] = []
    failed = False
    try:
        line = [row for row in prep_queue.rows(db) if row.hold_reason is None]
        if not line:
            return QueuePass()
        ids = [row.id for row in line]
        if _spend_refusal(db) is not None:
            _hold_queue(db, ids, "budget")
            return QueuePass()
        if no_credit := _kinds_without_credit(line):
            _hold_queue(db, [row.id for row in line if QUEUE_KINDS[row.action] in no_credit], "credit")
            line = [row for row in line if QUEUE_KINDS[row.action] not in no_credit]
            if not line:
                return QueuePass()
        if _recent_preps_stopped(db):
            return QueuePass()

        passed_over: set[str] = set()  # kinds at the daily free limit, or held for credit during this pass
        for row in line:
            kind = QUEUE_KINDS[row.action]
            if kind in passed_over:
                continue
            job = db.execute("SELECT fingerprint, title, company FROM jobs WHERE id=?", (row.job_id,)).fetchone()
            before = db.execute(
                "SELECT (SELECT COALESCE(MAX(id), 0) FROM audit_log), "
                "(SELECT COALESCE(MAX(id), 0) FROM background_tasks)"
            ).fetchone()
            try:
                result = ActionResult("not_found") if job is None else _start_from_row(db, job["fingerprint"], row)
            except Exception as exc:  # noqa: BLE001 - one job's error must not lose the rest of the line
                db.rollback()
                failed = not (isinstance(exc, sqlite3.OperationalError) and is_locked_error(exc))
                settled = _after_failed_start(db, row, job, (before[0], before[1]), exc)
                if settled != "kept":
                    _log_quietly("prep_queue_start_failed", job_id=row.job_id, error=f"{type(exc).__name__}: {exc}")
                if settled == "started":
                    started.append(row.job_id)
                elif settled == "dropped":
                    dropped.append((row.job_id, "error"))
                break
            if result.outcome == "done":
                started.append(row.job_id)
            elif result.outcome == "queue_full":
                break
            elif result.outcome == "spend_ceiling":
                _hold_queue(db, ids, "budget")
                break
            elif result.outcome == "free_refused":
                no_credit = _kinds_without_credit(line)
                if kind in no_credit:
                    _hold_queue(db, [r.id for r in line if QUEUE_KINDS[r.action] in no_credit], "credit")
                    passed_over |= no_credit
                else:
                    passed_over.add(kind)
            elif result.outcome in _QUEUE_DROPS:
                handed_back = result.outcome in _CLAIM_HANDED_BACK and _claimed_since(db, row.job_id, before[0])
                if _drop_queue_row(db, row, result.outcome) or handed_back:
                    dropped.append((row.job_id, result.outcome))
    except Exception as exc:  # noqa: BLE001 - see the docstring
        db.rollback()
        if not (isinstance(exc, sqlite3.OperationalError) and is_locked_error(exc)):
            failed = True
            _log_quietly("prep_queue_start_failed", error=f"{type(exc).__name__}: {exc}")
    return QueuePass(tuple(started), tuple(dropped), failed)


def request_start_waiting_preps(db: sqlite3.Connection) -> ActionResult:
    """The user's click that puts every held job back in line (#1523). The only thing that clears a hold.

    Gate order: nothing held (``already``) -> no credit and every held job needs it (``no_credit``;
    asked before the lock, because it can make a web request) -> under ``BEGIN IMMEDIATE``, over budget
    (``spend_ceiling``) -> the holds read at the start are cleared (``done``), except those of jobs that
    need credit while there is none. A job held during the credit question stays held: the user has not
    seen that stop. Rows keep their id, so these jobs go ahead of newer ones. A refusal clears
    nothing; a locked database is ``busy``. It launches nothing itself: the next pass does. The
    connection must have no open transaction.
    """
    from findajob.spend_ceiling import over_budget

    if db.in_transaction:
        raise RuntimeError("request_start_waiting_preps needs a connection with no open transaction")
    try:
        waiting = prep_queue.rows(db)
        held = [row for row in waiting if row.hold_reason is not None]
        if not held:
            return ActionResult("already")
        no_credit = _kinds_without_credit(waiting)
        if _queue_kinds(held) <= no_credit:
            return ActionResult("no_credit")
        db.execute("BEGIN IMMEDIATE")
        if over_budget(db):
            db.rollback()
            return ActionResult("spend_ceiling")
        count = prep_queue.release(db, [row.id for row in held if QUEUE_KINDS[row.action] not in no_credit])
        db.commit()
    except sqlite3.OperationalError as exc:
        db.rollback()
        if not is_locked_error(exc):
            raise
        return ActionResult("busy")
    except BaseException:
        db.rollback()
        raise
    if not count:
        return ActionResult("already")  # taken out, or started by another click, since the read
    _log_quietly("prep_queue_released", count=count)
    return ActionResult("done")


def waiting_block(db: sqlite3.Connection) -> Literal["budget", "credit"] | None:
    """What stops the held jobs from being started now, for the pages; ``None`` when nothing does (#1523).

    ``credit`` only when every held job needs a paid model: with one that does not, the start click
    works, as in :func:`request_start_waiting_preps`.

    Read-only and sends no alert, but it can make a web request: call it only when a row is held,
    and never inside a transaction.
    """
    from findajob.spend_ceiling import over_budget

    if over_budget(db):
        return "budget"
    held = [row for row in prep_queue.rows(db) if row.hold_reason is not None]
    return "credit" if held and _queue_kinds(held) <= _kinds_without_credit(held) else None


_INTERVIEW_NO_NOTES = (
    "We couldn't make your interview notes because the saved job description is missing or too short. "
)
_NEXT_PASTE = "Paste the job description on the job's page, then try again."
_NEXT_COMPANY_SITE = "Prepare from the job posting on the company's site."
INTERVIEW_POSTING_MISSING = _INTERVIEW_NO_NOTES + _NEXT_COMPANY_SITE
"""Said when interview prep is not started: the stored posting is a fetch stand-in or under the prep floor (#1570)."""
INTERVIEW_POSTING_PASTE = _INTERVIEW_NO_NOTES + _NEXT_PASTE
"""The same, for a job whose page offers the paste box (#1575)."""
INTERVIEW_MARKED = "Marked as interviewing. "
"""The lead sentence of the notice when the stage moved on the same click."""
INTERVIEW_NO_RESEARCH = "findajob hasn't researched this company yet, so it hasn't started your interview notes."
"""Said when interview prep is not started because the company was never researched (#1585)."""
INTERVIEW_FOLDER_UNREADABLE = (
    "findajob can't open this job's folder, so it can't tell whether the research is already done. "
    "It started nothing, so you don't pay twice."
)
"""Said when the job's folder cannot be read, so nothing is started (#1585)."""
INTERVIEW_OVER_BUDGET = (
    f"{INTERVIEW_MARKED}Your monthly budget is used up, so findajob hasn't started your interview notes. "
    "You can start them next month, or sooner if you raise the budget."
)
"""Said when the stage moved and the budget stopped the notes (#1612)."""
INTERVIEW_OVER_BUDGET_NOTES_KEPT = (
    f"{INTERVIEW_MARKED}Your monthly budget is used up, so findajob didn't update your interview notes. "
    "The ones you have are still here."
)
"""The same, for a job that has notes from an earlier run."""


def interview_research_state(db: sqlite3.Connection, job: Any) -> "InterviewResearch":
    """Whether an interview-prep run has company research to work from (#1585). ``job`` needs ``id``.

    ``ready``: the job's folder holds it. ``speculative``: an outreach job whose approved research the run
    copies at no cost. ``missing``: there is none. ``unknown``: it cannot be told, so nothing may be bought.
    Read-only.
    """
    from findajob.interview.research import interview_research

    return interview_research(db, job["id"], companies_root=os.path.join(BASE, "companies"))[0]


def _interview_run_going(db: sqlite3.Connection, job_id: str) -> bool:
    return bool(db.execute(f"SELECT {running_task_sql('?', ('interview_prep',))}", (job_id,)).fetchone()[0])


def _has_interview_notes(job: Any) -> bool:
    """Whether the job's folder holds interview notes. ``False`` when it cannot be listed. Reads only."""
    try:
        folder = resolve_prep_folder(job["prep_folder_path"], os.path.join(BASE, "companies"))
        names = os.listdir(folder) if folder else []
    except (OSError, ValueError):  # ValueError: a NUL byte in the path
        return False
    return any(" Interview Prep - " in name and name.endswith((".md", ".docx")) for name in names)


def request_interview(db: sqlite3.Connection, fingerprint: str) -> ActionResult:
    """Mark a job as Interviewing and start (or refresh) its interview prep.

    Callers: board ``/interview`` and the job page "Interview scheduled".

    Gate order: unknown fingerprint (``not_found``) -> a stage outside
    :data:`INTERVIEW_FROM` (``wrong_stage``) -> the stage moves to ``interview`` when it is not there already
    (a record, not LLM work; the write needs the stage read here, and a miss is named
    by :func:`_missed_write`) -> the company research is not there or cannot be told
    (:func:`interview_research_state`; no spend) -> a missing posting (a non-synthetic job whose stored posting is a
    fetch stand-in or under the prep floor; ``launch_note='posting_missing'``, no spend) -> spend
    ceiling (``already_running`` instead while a run is going) -> free mode (``interview_prep``) -> the launch, which is
    atomic on the running task row (#1171).

    The result is ``done`` with ``stage_changed`` set when the stage moved. Without
    research only the launch stops: ``launch_note='already_running'`` while a run is going,
    otherwise ``'no_research'`` or ``'folder_unreadable'`` with the whole notice as ``sentence``.
    Buying the research is :func:`request_interview_research`, on its own click. A
    missing posting stops only the launch (``launch_note='posting_missing'``, with
    :func:`interview_posting_sentence` as ``sentence``). A used-up monthly budget stops only the launch
    when the stage moved (``launch_note='over_budget'``, with the whole notice as ``sentence``, #1612); on
    a job already at ``interview`` there is nothing to record, so it is the ``spend_ceiling`` refusal.
    A free-mode refusal stops only the launch
    (``launch_note='free_refused'``, with
    ``sentence``), and a run already in flight starts nothing
    (``launch_note='already_running'``): a re-click regenerates the artifact
    unless a run is live.
    """
    job = db.execute(
        "SELECT id, fingerprint, title, company, url, stage, synthetic, raw_jd_text, archived_at, prep_folder_path "
        "FROM jobs WHERE fingerprint=?",
        (fingerprint,),
    ).fetchone()
    if job is None:
        return ActionResult("not_found")
    if job["stage"] not in INTERVIEW_FROM:
        return ActionResult("wrong_stage", stage=job["stage"])

    stage_changed = job["stage"] != "interview"
    if stage_changed:
        try:
            _transition_stage(db, job, "interview", event_name="web_interview", expect_stage=job["stage"])
        except StageMoved:
            return _missed_write(db, job["id"], "interview")

    research = interview_research_state(db, job)
    if research in ("missing", "unknown"):
        if _interview_run_going(db, job["id"]):
            return ActionResult("done", stage="interview", stage_changed=stage_changed, launch_note="already_running")
        lead = INTERVIEW_MARKED if stage_changed else ""
        return ActionResult(
            "done",
            stage="interview",
            stage_changed=stage_changed,
            launch_note="no_research" if research == "missing" else "folder_unreadable",
            sentence=lead + (INTERVIEW_NO_RESEARCH if research == "missing" else INTERVIEW_FOLDER_UNREADABLE),
        )
    if not job["synthetic"] and posting_missing(job["raw_jd_text"]):
        return ActionResult(
            "done",
            stage="interview",
            stage_changed=stage_changed,
            launch_note="posting_missing",
            sentence=interview_posting_sentence(job),
        )
    refused = _spend_refusal(db)
    if refused is not None:
        if _interview_run_going(db, job["id"]):  # "hasn't started your notes" would not be true
            return ActionResult("done", stage="interview", stage_changed=stage_changed, launch_note="already_running")
        if not stage_changed:
            return refused
        return ActionResult(
            "done",
            stage="interview",
            stage_changed=True,
            launch_note="over_budget",
            sentence=INTERVIEW_OVER_BUDGET_NOTES_KEPT if _has_interview_notes(job) else INTERVIEW_OVER_BUDGET,
        )
    free = _free_refusal("interview_prep")
    if free is not None:
        return ActionResult(
            "done", stage="interview", stage_changed=stage_changed, launch_note="free_refused", sentence=free.sentence
        )
    if _launch_interview_prep_subprocess(db, job) is None:
        return ActionResult("done", stage="interview", stage_changed=stage_changed, launch_note="already_running")
    return ActionResult("done", stage="interview", stage_changed=stage_changed)


def request_interview_research(db: sqlite3.Connection, fingerprint: str) -> ActionResult:
    """Start one run that researches the company, then writes the interview notes (#1585).

    Caller: the job page ``/jobs/{fp}/interview-research``. The only way to buy research for a job
    that was applied to without it.

    Gate order: unknown fingerprint (``not_found``) -> not at ``interview``, or archived
    (``wrong_stage``) -> an interview-prep run is going (``already``) -> the research is there, in the
    job's folder or approved for outreach (``already``, so a stale page cannot buy it twice) -> it
    cannot be told (``folder_unreadable``, with ``sentence``) -> a missing posting on a non-synthetic job
    (``posting_missing``) -> spend ceiling -> free mode for ``interview_research``, which covers the
    research and the notes -> the launch, which is atomic on the running task row (``already`` when
    another click won).

    Writes nothing but the task row: no stage, no date, no audit row.
    """
    job = db.execute(
        "SELECT id, title, company, stage, synthetic, raw_jd_text, archived_at FROM jobs WHERE fingerprint=?",
        (fingerprint,),
    ).fetchone()
    if job is None:
        return ActionResult("not_found")
    if job["stage"] != "interview" or job["archived_at"] is not None:
        return ActionResult("wrong_stage", stage=job["stage"])
    if _interview_run_going(db, job["id"]):
        return ActionResult("already", stage="interview")
    research = interview_research_state(db, job)
    if research == "unknown":
        return ActionResult("folder_unreadable", stage="interview", sentence=INTERVIEW_FOLDER_UNREADABLE)
    if research != "missing":
        return ActionResult("already", stage="interview")
    if not job["synthetic"] and posting_missing(job["raw_jd_text"]):
        return ActionResult("posting_missing", stage="interview")
    refused = _spend_refusal(db) or _free_refusal("interview_research")
    if refused is not None:
        return refused
    if _launch_interview_prep_subprocess(db, job, research=True) is None:
        return ActionResult("already", stage="interview")
    return ActionResult("done", stage="interview")


# ── the pasted posting (#1575) ──


def _posting_may_be_pasted(job: Any) -> bool:
    """The job part of :func:`can_paste_posting`: everything but the stored posting.

    A real, unarchived job at an interview-prep source stage. Its research is kept, so interview prep, the
    study guide, flashcards and the podcast can use the posting, or was never done, so the research
    needs the posting first (#1585). A folder that cannot be read is refused: nothing can start there.
    """
    return (
        not job["synthetic"]
        and job["archived_at"] is None
        and job["stage"] in INTERVIEW_FROM
        and research_state(job["prep_folder_path"], os.path.join(BASE, "companies")) != "unknown"
    )


def can_paste_posting(job: Any) -> bool:
    """True when the job page offers the paste box and :func:`request_save_posting` accepts a posting.

    ``job`` needs ``stage``, ``synthetic``, ``archived_at``, ``raw_jd_text`` and ``prep_folder_path``.
    The posting is checked first, so a job with a good one touches no file.
    """
    return posting_missing(job["raw_jd_text"]) and _posting_may_be_pasted(job)


def interview_posting_next(job: Any) -> str:
    """The last sentence of a missing-posting notice: the paste box when the job page shows it."""
    return _NEXT_PASTE if can_paste_posting(job) else _NEXT_COMPANY_SITE


def interview_posting_sentence(job: Any) -> str:
    """:data:`INTERVIEW_POSTING_PASTE` or :data:`INTERVIEW_POSTING_MISSING` for this job."""
    return _INTERVIEW_NO_NOTES + interview_posting_next(job)


_POSTING_JOB_SQL = (
    "SELECT id, stage, synthetic, archived_at, raw_jd_text, prep_folder_path FROM jobs WHERE fingerprint=?"
)


def request_save_posting(db: sqlite3.Connection, fingerprint: str, text: str) -> ActionResult:
    """Save a pasted posting on a job whose stored one is missing (#1575). Job page ``/jobs/{fp}/posting``.

    Gate order: unknown fingerprint (``not_found``) -> a job the paste box is never offered for
    (synthetic, archived, a stage outside :data:`INTERVIEW_FROM`, or a folder or briefing that cannot
    be read: ``wrong_stage``) -> the stored posting is usable (``done`` when the pasted text equals it, so a
    second submit writes nothing; else ``posting_exists``) -> the pasted text, stripped, is itself
    missing by ``posting_missing`` (``posting_too_short``) -> one conditional ``UPDATE`` of
    ``raw_jd_text`` that needs the stage and the text read here. A write that matched no row is named
    from a fresh read.

    The ``audit_log`` row (field ``raw_jd_text``, lengths only, never the text) commits with the
    ``UPDATE``. A locked database is ``busy``; any failure rolls back, so nothing is half-written.
    No stage change, no ``feedback_log`` row, no re-score and no LLM call.
    """
    try:
        return _save_posting(db, fingerprint, text.strip())
    except sqlite3.OperationalError as exc:
        db.rollback()
        if not is_locked_error(exc):
            raise
        return ActionResult("busy")
    except Exception:
        db.rollback()
        raise


def _posting_saved_already(job: Any, pasted: str) -> ActionResult:
    """The answer when the stored posting is usable: ``done`` for the same text, else ``posting_exists``."""
    same = (job["raw_jd_text"] or "").strip() == pasted
    return ActionResult("done" if same else "posting_exists", stage=job["stage"])


def _save_posting(db: sqlite3.Connection, fingerprint: str, pasted: str) -> ActionResult:
    job = db.execute(_POSTING_JOB_SQL, (fingerprint,)).fetchone()
    if job is None:
        return ActionResult("not_found")
    if not _posting_may_be_pasted(job):
        return ActionResult("wrong_stage", stage=job["stage"])
    if not posting_missing(job["raw_jd_text"]):
        return _posting_saved_already(job, pasted)
    if posting_missing(pasted):
        return ActionResult("posting_too_short", stage=job["stage"])
    cur = db.execute(
        "UPDATE jobs SET raw_jd_text=?, updated_at=? "
        "WHERE id=? AND stage=? AND synthetic=0 AND archived_at IS NULL AND raw_jd_text IS ?",
        (pasted, datetime.now(UTC).isoformat(), job["id"], job["stage"], job["raw_jd_text"]),
    )
    if cur.rowcount == 0:
        db.commit()  # release the no-op transaction
        now = db.execute(_POSTING_JOB_SQL, (fingerprint,)).fetchone()
        if now is None:
            return ActionResult("not_found")
        if _posting_may_be_pasted(now) and not posting_missing(now["raw_jd_text"]):
            return _posting_saved_already(now, pasted)
        return ActionResult("wrong_stage", stage=now["stage"])
    posting_checks.text_replaced(db, job["id"])
    write_audit(
        db,
        job["id"],
        "raw_jd_text",
        f"{len(job['raw_jd_text'] or '')} chars",
        f"{len(pasted)} chars",
        changed_by="user",
    )
    return ActionResult("done", stage=job["stage"])


# ── gate functions: the board transitions (#1401) ──
#
# The same shape as the prep-launching functions above: look the row up, run the
# gates in the order the board has always run them, call the primitive
# (``handle_rejection``, ``un_apply_job``, ...) and return an ``ActionResult``.
# A route turns ``not_found``, ``wrong_stage`` and the rest into its own response.
# The primitives stay as they are: ingest, the watchdog, the rejections review
# and the prep orchestrator call them directly.
#
# Each function accepts only the source stages named by its ``*_FROM`` constant
# (:data:`APPLY_FROM`, :data:`WAITLIST_FROM`, :data:`REJECT_FROM`, :data:`INTERVIEW_FROM`,
# :data:`OFFER_FROM`, :data:`WITHDRAW_FROM`, and :data:`PREP_FROM` above).

POST_APPLICATION_STAGES = ("applied", "interview", "offer")
"""Stages a job can leave through "they passed" or "I withdrew, keep as a backup"."""

PROMOTABLE_STAGES = ("manual_review", "scored")
"""Stages ``request_promote`` accepts: the Review tab and the Archive tab's weak rows."""
DASHBOARD_SCORE_MIN = 7
"""The Dashboard's score floor. A ``scored`` job below it is not on the Dashboard, only on the Archive tab."""


def is_weak_match(relevance_score: int | None) -> bool:
    """True for a job the board counts as a weak match: its score is under the Dashboard's floor.

    The Dashboard lists ``relevance_score >= DASHBOARD_SCORE_MIN``, so a null score is below
    it. Such a ``scored`` job gets "Promote" on the Archive tab, and "Looks fine — keep it" on
    its job page; both call :func:`request_promote`.
    """
    return (relevance_score or 0) < DASHBOARD_SCORE_MIN


_REATTRIBUTE_STAGES = ("applied", "interview", "offer", "withdrawn", "rejected", "not_selected")

# One SELECT that serves every primitive below: each reads only these columns.
_TRANSITION_JOB_SQL = (
    "SELECT id, fingerprint, title, company, url, stage, prep_folder_path, reject_reason, "
    "relevance_score, synthetic FROM jobs WHERE fingerprint=?"
)


def _transition_job(db: sqlite3.Connection, fingerprint: str) -> sqlite3.Row | None:
    row: sqlite3.Row | None = db.execute(_TRANSITION_JOB_SQL, (fingerprint,)).fetchone()
    return row


def _missed_write(db: sqlite3.Connection, job_id: str, target: str) -> ActionResult:
    """Name why a guarded stage write to ``target`` matched no row (:class:`StageMoved`).

    Re-reads the row: a prep run now owns the job (``prep_running``), another caller
    already moved it to ``target`` (``already``), or it moved elsewhere (``wrong_stage``).
    """
    row = db.execute("SELECT stage FROM jobs WHERE id=?", (job_id,)).fetchone()
    if row is None:
        return ActionResult("not_found")
    current = row["stage"]
    if prep_is_running(db, job_id, current):
        return ActionResult("prep_running", stage=current)
    if current == target:
        return ActionResult("already", stage=current)
    return ActionResult("wrong_stage", stage=current)


def request_apply(db: sqlite3.Connection, fingerprint: str) -> ActionResult:
    """Mark a job as applied and move its folder to ``companies/_applied/``. Board ``/apply``.

    Gate order: unknown fingerprint (``not_found``) -> already ``applied``
    (``already``, a no-op) -> prep running (``prep_running``: the move would
    strand a half-written folder, #1141, #1409) -> a stage outside
    :data:`APPLY_FROM` (``wrong_stage``) -> stage change, one conditional
    ``UPDATE`` that needs the stage read here and no running prep task, audited with
    ``changed_by='outreach_button'`` for a synthetic job and ``'user'`` otherwise
    -> the folder move and its ``*.md`` snapshots, only when that write landed. A
    write that missed is named by :func:`_missed_write`.
    """
    from findajob.classification import is_synthetic_job  # local import: avoids a cycle at module load

    job = _transition_job(db, fingerprint)
    if job is None:
        return ActionResult("not_found")
    if job["stage"] == "applied":
        return ActionResult("already", stage="applied")
    if prep_is_running(db, job["id"], job["stage"]):
        return ActionResult("prep_running", stage=job["stage"])
    if job["stage"] not in APPLY_FROM:
        return ActionResult("wrong_stage", stage=job["stage"])
    changed_by = "outreach_button" if is_synthetic_job(job) else "user"
    try:
        _transition_stage(
            db, job, "applied", event_name="web_applied", changed_by=changed_by, expect_stage=job["stage"]
        )
    except StageMoved:
        return _missed_write(db, job["id"], "applied")
    _move_folder_to_applied(db, job)
    return ActionResult("done", stage="applied")


def request_un_apply(db: sqlite3.Connection, fingerprint: str) -> ActionResult:
    """Reverse a recent apply inside the 30-second window (#699 F3). Board ``/un-apply``.

    Gate order: unknown fingerprint (``not_found``) -> stage must be ``applied``
    (``wrong_stage``) -> the window must be open (``undo_expired``,
    :func:`undo_apply_open`) -> :func:`un_apply_job`. ``stage`` on ``done`` is the
    restored stage.
    """
    job = _transition_job(db, fingerprint)
    if job is None:
        return ActionResult("not_found")
    if job["stage"] != "applied":
        return ActionResult("wrong_stage", stage=job["stage"])
    if not undo_apply_open(db, job["id"]):
        return ActionResult("undo_expired")
    un_apply_job(db, job)
    restored = db.execute("SELECT stage FROM jobs WHERE id=?", (job["id"],)).fetchone()
    return ActionResult("done", stage=restored[0] if restored else None)


def save_notes(db: sqlite3.Connection, fingerprint: str, notes: str, *, history: bool) -> Literal["done", "not_found"]:
    """Write the user's free-text notes for a job. Board ``/notes`` and job-page ``/jobs/{fp}/notes``.

    Always overwrites ``jobs.user_notes`` and bumps ``updated_at``. With ``history`` it also appends
    one ``notes_history`` row (the board's keyup saves pass ``False`` so mid-edit keystrokes do not
    flood the table). An unknown fingerprint is ``not_found`` and writes nothing. One commit.
    """
    row = db.execute("SELECT id FROM jobs WHERE fingerprint=?", (fingerprint,)).fetchone()
    if row is None:
        return "not_found"
    db.execute(
        "UPDATE jobs SET user_notes=?, updated_at=datetime('now') WHERE fingerprint=?",
        (notes, fingerprint),
    )
    if history:
        db.execute("INSERT INTO notes_history (job_id, notes) VALUES (?, ?)", (row[0], notes))
    db.commit()
    return "done"


def request_waitlist(db: sqlite3.Connection, fingerprint: str) -> ActionResult:
    """Defer a job to the Waitlist and move its folder to ``companies/_waitlisted/``. Board ``/waitlist``.

    Gate order: unknown fingerprint (``not_found``) -> already ``waitlisted``
    (``already``) -> prep running (``prep_running``) -> a stage outside
    :data:`WAITLIST_FROM` (``wrong_stage``) -> :func:`handle_waitlist`, whose
    stage write needs the stage read here and no running prep task (a miss is named by
    :func:`_missed_write`).
    """
    job = _transition_job(db, fingerprint)
    if job is None:
        return ActionResult("not_found")
    if job["stage"] == "waitlisted":
        return ActionResult("already", stage="waitlisted")
    if prep_is_running(db, job["id"], job["stage"]):
        return ActionResult("prep_running", stage=job["stage"])
    if job["stage"] not in WAITLIST_FROM:
        return ActionResult("wrong_stage", stage=job["stage"])
    try:
        handle_waitlist(db, job, expect_stage=job["stage"])
    except StageMoved:
        return _missed_write(db, job["id"], "waitlisted")
    return ActionResult("done", stage="waitlisted")


def request_reject(
    db: sqlite3.Connection, fingerprint: str, reason: str | None, *, notify: bool = True
) -> ActionResult:
    """Reject a job. Board ``/reject``, materials ``/reject``.

    ``notify=False`` (the All jobs batch, ``request_bulk``) skips the waitlist notice;
    the caller sends it once per company.

    Gate order: unknown fingerprint (``not_found``) -> already ``rejected``
    (``already``) -> prep running (``prep_running``) -> a stage outside
    :data:`REJECT_FROM` (``wrong_stage``) -> :func:`handle_rejection`
    with the stripped reason (``"Other"`` when blank), which moves the folder to
    ``_rejected/`` and writes ``feedback_log`` for a real job but not for a
    synthetic one (it reads ``synthetic`` from its own row) -> the waitlist
    resurface notice. The stage write needs the stage read here and no running prep
    task; a miss is named by :func:`_missed_write` and writes nothing else.
    """
    job = _transition_job(db, fingerprint)
    if job is None:
        return ActionResult("not_found")
    if job["stage"] == "rejected":
        return ActionResult("already", stage="rejected")
    if prep_is_running(db, job["id"], job["stage"]):
        return ActionResult("prep_running", stage=job["stage"])
    if job["stage"] not in REJECT_FROM:
        return ActionResult("wrong_stage", stage=job["stage"])
    try:
        handle_rejection(db, job, (reason or "").strip() or "Other", expect_stage=job["stage"])
    except StageMoved:
        return _missed_write(db, job["id"], "rejected")
    if notify:
        notify_waitlist_resurface(db, job["company"])
    return ActionResult("done", stage="rejected")


def request_offer(db: sqlite3.Connection, fingerprint: str) -> ActionResult:
    """Record an offer. Board ``/offer``.

    Gate order: unknown fingerprint (``not_found``) -> already ``offer`` (``done``,
    the board re-renders the row either way; nothing is written) -> a stage outside
    :data:`OFFER_FROM` (``wrong_stage``) -> stage change, one conditional ``UPDATE``
    that needs the stage read here and no running prep task; a miss is named by
    :func:`_missed_write`. An ``offer_accepted`` mark left from an earlier offer is cleared
    in the same transaction (#1468): a new offer has not been accepted.
    """
    job = _transition_job(db, fingerprint)
    if job is None:
        return ActionResult("not_found")
    if job["stage"] == "offer":
        return ActionResult("done", stage="offer")
    if job["stage"] not in OFFER_FROM:
        return ActionResult("wrong_stage", stage=job["stage"])
    try:
        _transition_stage(
            db,
            job,
            "offer",
            event_name="web_offer",
            expect_stage=job["stage"],
            same_commit=lambda: _clear_old_accept_mark(db, job["id"]),
        )
    except StageMoved:
        return _missed_write(db, job["id"], "offer")
    return ActionResult("done", stage="offer")


def request_un_interview(db: sqlite3.Connection, fingerprint: str) -> ActionResult:
    """Reverse the interview stage. Board ``/un-interview``.

    Gate order: unknown fingerprint (``not_found``) -> stage must be ``interview``
    (``wrong_stage``) -> :func:`un_interview_job`; ``stage`` on ``done`` is the
    restored stage.
    """
    job = _transition_job(db, fingerprint)
    if job is None:
        return ActionResult("not_found")
    if job["stage"] != "interview":
        return ActionResult("wrong_stage", stage=job["stage"])
    return ActionResult("done", stage=un_interview_job(db, job))


def request_withdraw(
    db: sqlite3.Connection,
    fingerprint: str,
    *,
    notify: bool = True,
    accepting: tuple[str, str] | None = None,
) -> ActionResult:
    """Withdraw from an application. Board ``/withdraw``.

    ``notify=False`` (the All jobs batch, ``request_bulk``) skips the waitlist notice;
    the caller sends it once per company.

    Gate order: unknown fingerprint (``not_found``) -> already ``withdrawn``
    (``already``) -> a stage outside :data:`WITHDRAW_FROM` (``wrong_stage``) -> stage
    change, one conditional ``UPDATE`` that needs the stage read here and no running
    prep task (a miss is named by :func:`_missed_write`) -> the waitlist resurface notice.

    ``accepting`` is ``(stage the page showed, id of the offer being accepted)`` (#1468). The same
    ``UPDATE`` then also needs this job unarchived and at that stage, and the other job still an
    offer that can be accepted. A miss is ``wrong_stage``.
    """
    job = _transition_job(db, fingerprint)
    if job is None:
        return ActionResult("not_found")
    if job["stage"] == "withdrawn":
        return ActionResult("already", stage="withdrawn")
    if job["stage"] not in WITHDRAW_FROM:
        return ActionResult("wrong_stage", stage=job["stage"])
    also_require: tuple[str, tuple[str, ...]] = ("", ())
    if accepting is not None:
        shown_stage, offer_id = accepting
        if job["stage"] != shown_stage:
            return ActionResult("wrong_stage", stage=job["stage"])
        also_require = (f" AND archived_at IS NULL AND EXISTS ({_OPEN_OFFER_SQL})", (offer_id,))
    try:
        _transition_stage(
            db,
            job,
            "withdrawn",
            event_name="web_withdrawn",
            expect_stage=job["stage"],
            also_require=also_require,
        )
    except StageMoved:
        return _missed_write(db, job["id"], "withdrawn")
    if notify:
        notify_waitlist_resurface(db, job["company"])
    return ActionResult("done", stage="withdrawn")


def request_withdraw_as_fallback(db: sqlite3.Connection, fingerprint: str) -> ActionResult:
    """Withdraw, but keep the job as a backup. Board ``/withdraw-as-fallback``.

    Gate order: unknown fingerprint (``not_found``) -> already ``withdrawn_fallback``
    (``already``) -> stage must be ``applied``, ``interview`` or ``offer``
    (``wrong_stage``) -> :func:`handle_withdraw_as_fallback` with the reason
    "Better opportunity" -> the waitlist resurface notice.
    """
    job = _transition_job(db, fingerprint)
    if job is None:
        return ActionResult("not_found")
    if job["stage"] == "withdrawn_fallback":
        return ActionResult("already", stage="withdrawn_fallback")
    if job["stage"] not in POST_APPLICATION_STAGES:
        return ActionResult("wrong_stage", stage=job["stage"])
    handle_withdraw_as_fallback(db, job, "Better opportunity")
    notify_waitlist_resurface(db, job["company"])
    return ActionResult("done", stage="withdrawn_fallback")


def request_not_selected(db: sqlite3.Connection, fingerprint: str, reason: str | None) -> ActionResult:
    """Record that the company passed on the application. Board ``/not-selected``.

    Gate order: unknown fingerprint (``not_found``) -> already ``not_selected``
    (``already``) -> stage must be ``applied``, ``interview`` or ``offer``
    (``wrong_stage``) -> :func:`handle_not_selected` with the stripped reason
    (``"Company passed"`` when blank) -> the waitlist resurface notice -> the
    ``board_not_selected`` event. NEVER writes ``feedback_log``: a company
    rejection reaches the shadow loop only through ``findajob.outcomes`` (#1338).
    """
    job = _transition_job(db, fingerprint)
    if job is None:
        return ActionResult("not_found")
    if job["stage"] == "not_selected":
        return ActionResult("already", stage="not_selected")
    if job["stage"] not in POST_APPLICATION_STAGES:
        return ActionResult("wrong_stage", stage=job["stage"])
    final_reason = (reason or "").strip() or "Company passed"
    handle_not_selected(db, job, final_reason)
    notify_waitlist_resurface(db, job["company"])
    log_event("board_not_selected", fingerprint=fingerprint, reason=final_reason, prior_stage=job["stage"])
    return ActionResult("done", stage="not_selected")


def request_un_not_selected(db: sqlite3.Connection, fingerprint: str) -> ActionResult:
    """Reverse "they passed". Board ``/un-not-selected``.

    Gate order: unknown fingerprint (``not_found``) -> stage must be
    ``not_selected`` (``wrong_stage``) -> :func:`un_not_selected_job`; ``stage`` on
    ``done`` is the restored stage.
    """
    job = _transition_job(db, fingerprint)
    if job is None:
        return ActionResult("not_found")
    if job["stage"] != "not_selected":
        return ActionResult("wrong_stage", stage=job["stage"])
    return ActionResult("done", stage=un_not_selected_job(db, job))


def request_change_not_selected_reason(db: sqlite3.Connection, fingerprint: str, reason: str | None) -> ActionResult:
    """Change the reason on a ``not_selected`` row. Board ``/change-not-selected-reason``.

    Gate order: unknown fingerprint (``not_found``) -> stage must be
    ``not_selected`` (``wrong_stage``) -> the stripped reason (``"Other"`` when
    blank); the UPDATE and its audit row (``changed_by='user'``) happen only when
    the reason differs from the stored one. ``feedback_log`` is not touched.
    """
    job = _transition_job(db, fingerprint)
    if job is None:
        return ActionResult("not_found")
    if job["stage"] != "not_selected":
        return ActionResult("wrong_stage", stage=job["stage"])
    new_reason = (reason or "").strip() or "Other"
    old_reason = job["reject_reason"] or ""
    if new_reason != old_reason:
        db.execute(
            "UPDATE jobs SET reject_reason=?, updated_at=datetime('now') WHERE id=?",
            (new_reason, job["id"]),
        )
        write_audit(db, job["id"], "reject_reason", old_reason, new_reason, changed_by="user")
        db.commit()
    return ActionResult("done", stage="not_selected")


def request_un_withdraw(db: sqlite3.Connection, fingerprint: str) -> ActionResult:
    """Reverse a withdraw. Board ``/un-withdraw``.

    Gate order: unknown fingerprint (``not_found``) -> stage must be ``withdrawn``
    (``wrong_stage``) -> :func:`un_withdraw_job`; ``stage`` on ``done`` is the
    restored stage.
    """
    job = _transition_job(db, fingerprint)
    if job is None:
        return ActionResult("not_found")
    if job["stage"] != "withdrawn":
        return ActionResult("wrong_stage", stage=job["stage"])
    return ActionResult("done", stage=un_withdraw_job(db, job))


def request_mark_as_fallback(db: sqlite3.Connection, fingerprint: str) -> ActionResult:
    """Turn a withdrawn job into a backup. Board ``/mark-as-fallback``.

    Gate order: unknown fingerprint (``not_found``) -> already ``withdrawn_fallback``
    (``already``) -> stage must be ``withdrawn`` (``wrong_stage``) ->
    :func:`mark_as_fallback`.
    """
    job = _transition_job(db, fingerprint)
    if job is None:
        return ActionResult("not_found")
    if job["stage"] == "withdrawn_fallback":
        return ActionResult("already", stage="withdrawn_fallback")
    if job["stage"] != "withdrawn":
        return ActionResult("wrong_stage", stage=job["stage"])
    mark_as_fallback(db, job)
    return ActionResult("done", stage="withdrawn_fallback")


def request_promote_from_fallback(db: sqlite3.Connection, fingerprint: str) -> ActionResult:
    """Bring a backup back into play. Board ``/promote-from-fallback``.

    Gate order: unknown fingerprint (``not_found``) -> stage must be
    ``withdrawn_fallback`` (``wrong_stage``) -> :func:`promote_from_fallback`;
    ``stage`` on ``done`` is the restored stage.
    """
    job = _transition_job(db, fingerprint)
    if job is None:
        return ActionResult("not_found")
    if job["stage"] != "withdrawn_fallback":
        return ActionResult("wrong_stage", stage=job["stage"])
    return ActionResult("done", stage=promote_from_fallback(db, job))


def request_reactivate(db: sqlite3.Connection, fingerprint: str) -> ActionResult:
    """Bring a waitlisted job back without researching it. Board ``/reactivate``.

    Gate order: unknown fingerprint (``not_found``) -> stage must be ``waitlisted``
    (``wrong_stage``) -> :func:`handle_reactivate`, whose stage write needs the job
    still waitlisted with no running prep task (a miss is ``wrong_stage`` with the
    current stage). ``stage`` on ``done`` is ``materials_drafted`` when a folder came
    back and ``scored`` otherwise.
    """
    job = _transition_job(db, fingerprint)
    if job is None:
        return ActionResult("not_found")
    if job["stage"] != "waitlisted":
        return ActionResult("wrong_stage", stage=job["stage"])
    try:
        folder_moved = handle_reactivate(db, job, expect_stage="waitlisted")
    except StageMoved:
        row = db.execute("SELECT stage FROM jobs WHERE id=?", (job["id"],)).fetchone()
        return ActionResult("wrong_stage", stage=row["stage"] if row else None)
    return ActionResult("done", stage="materials_drafted" if folder_moved else "scored")


def recompute_learned_scores(db: sqlite3.Connection) -> None:
    """Ask for a re-rank of the learned scores after a web change that moves the evidence (#1391). Never raises.

    Does nothing unless the learning trial is ``on``. Otherwise it hands the pass to the background
    worker in :mod:`findajob.learned_worker` and returns at once; the worker opens its own connection,
    waits out an in-app restore and logs ``learned_recompute_failed`` on any failure. Call it after
    the gate's own commit.
    """
    try:
        from findajob import learned_worker
        from findajob.scoring_loop import learned_adjustment_mode

        if learned_adjustment_mode() != "on":
            return
        db_file = next((row[2] for row in db.execute("PRAGMA database_list") if row[1] == "main"), "")
        if not db_file:
            log_event("learned_recompute_failed", at="web", error="no database file")
            return
        learned_worker.request(db_file, Path(BASE))
    except Exception as e:  # noqa: BLE001 - a web action must never fail because of the learning loop
        try:
            log_event("learned_recompute_failed", at="web", error=f"{type(e).__name__}: {e}")
        except Exception:  # noqa: BLE001
            pass


def request_un_reject(db: sqlite3.Connection, fingerprint: str) -> ActionResult:
    """Undo a rejection: back to ``scored``, ``feedback_log`` row deleted. Board ``/un-reject``.

    Gate order: unknown fingerprint (``not_found``) -> stage must be ``rejected``
    (``wrong_stage``) -> :func:`un_reject_job` with no overwritten fields, whose stage
    write needs the stage read here and no running prep task; a miss is named by
    :func:`_missed_write`.
    """
    job = _transition_job(db, fingerprint)
    if job is None:
        return ActionResult("not_found")
    if job["stage"] != "rejected":
        return ActionResult("wrong_stage", stage=job["stage"])
    try:
        un_reject_job(db, job, overwrite_fields={}, expect_stage=job["stage"])
    except StageMoved:
        return _missed_write(db, job["id"], "scored")
    recompute_learned_scores(db)
    return ActionResult("done", stage="scored")


def request_keep_learned_score(db: sqlite3.Connection, fingerprint: str) -> ActionResult:
    """Put a lowered job back at its AI score and mark it so the learning trial never lowers it again (#1391).

    Job-page ``/score-fine``. Gate order: unknown or synthetic fingerprint (``not_found``) -> stage must be
    ``scored`` (``wrong_stage``) -> ``BEGIN IMMEDIATE`` and a re-read: stage again (``wrong_stage``); a row
    no longer AI-scored (``scored_by`` not ``llm``, or no AI score: re-scored or hidden by a rule since the
    page loaded) is ``wrong_stage``, except this button's own earlier tap (kept mark, back at the AI score),
    which is ``already`` -> one conditional UPDATE (``relevance_score = llm_relevance_score``,
    ``scored_by = 'operator'``); an AI-scored row that is no longer lowered is ``already`` -> two ``user``
    audit rows (``relevance_score`` and ``learned_adjustment`` lowered -> kept), in one commit.
    The audit row is the durable mark and counts the job as counter-evidence in the loop's history.
    Writes no ``feedback_log`` row. A locked database, at ``BEGIN IMMEDIATE`` or at the commit, answers
    ``busy`` with nothing written.
    """
    from findajob.scoring_loop import KEPT_FIELD  # local import: scoring_loop is heavy

    job = _transition_job(db, fingerprint)
    if job is None or job["synthetic"]:
        return ActionResult("not_found")
    if job["stage"] != "scored":
        return ActionResult("wrong_stage", stage=job["stage"])
    if db.in_transaction:
        # Not ours to join: the commit below would end the caller's work.
        raise RuntimeError("request_keep_learned_score needs a connection with no open transaction")
    try:
        db.execute("BEGIN IMMEDIATE")
    except sqlite3.OperationalError as exc:
        if is_locked_error(exc):
            return ActionResult("busy", stage="scored")  # a busy writer: nothing written, tap again
        raise
    try:
        row = db.execute(
            "SELECT stage, scored_by, relevance_score, llm_relevance_score, "
            f"EXISTS (SELECT 1 FROM audit_log WHERE job_id=jobs.id AND field_changed='{KEPT_FIELD}') AS kept "
            "FROM jobs WHERE id=?",
            (job["id"],),
        ).fetchone()
        if row is None:
            db.rollback()
            return ActionResult("not_found")
        if row["stage"] != "scored":
            db.rollback()
            return ActionResult("wrong_stage", stage=row["stage"])
        old, ai = row["relevance_score"], row["llm_relevance_score"]
        if row["scored_by"] != "llm" or ai is None:
            db.rollback()
            if row["kept"] and row["scored_by"] == "operator" and ai is not None and old == ai:
                return ActionResult("already", stage="scored")  # this button's own earlier tap
            # Re-scored, or a rule hid it, since the page loaded: not a restore to report.
            return ActionResult("wrong_stage", stage="scored")
        cur = db.execute(
            "UPDATE jobs SET relevance_score=llm_relevance_score, scored_by='operator' "
            "WHERE id=? AND stage='scored' AND scored_by='llm' AND llm_relevance_score IS NOT NULL "
            "AND relevance_score < llm_relevance_score",
            (job["id"],),
        )
        if cur.rowcount != 1:
            db.rollback()
            return ActionResult("already", stage="scored")
        write_audit(db, job["id"], "relevance_score", old, ai, changed_by="user", commit=False)
        write_audit(db, job["id"], KEPT_FIELD, "lowered", "kept", changed_by="user", commit=False)
        db.commit()
    except sqlite3.OperationalError as exc:
        if db.in_transaction:
            db.rollback()
        if is_locked_error(exc):
            return ActionResult("busy", stage="scored")  # e.g. the commit could not get its lock: nothing written
        raise
    except BaseException:
        if db.in_transaction:
            db.rollback()
        raise
    log_event("learned_score_kept", job_id=job["id"], company=job["company"], title=job["title"], score=ai)
    recompute_learned_scores(db)
    return ActionResult("done", stage="scored")


def request_change_reject_reason(db: sqlite3.Connection, fingerprint: str, reason: str | None) -> ActionResult:
    """Change the reason on a rejected row, keeping ``feedback_log`` in step (#1337). Board ``/change-reject-reason``.

    Gate order: unknown fingerprint (``not_found``) -> stage must be ``rejected``
    (``wrong_stage``) -> :func:`change_reject_reason` with the stripped reason
    (``"Other"`` when blank).
    """
    job = _transition_job(db, fingerprint)
    if job is None:
        return ActionResult("not_found")
    if job["stage"] != "rejected":
        return ActionResult("wrong_stage", stage=job["stage"])
    if change_reject_reason(db, job, (reason or "").strip() or "Other"):
        recompute_learned_scores(db)
    return ActionResult("done", stage="rejected")


def request_promote(db: sqlite3.Connection, fingerprint: str) -> ActionResult:
    """Keep a weak or under-review job: score 7, stage ``scored``. Board ``/promote``.

    Gate order: unknown fingerprint (``not_found``) -> stage must be
    ``manual_review`` or ``scored`` (``wrong_stage``) -> :func:`promote_to_scored`, whose
    stage write needs the stage read here and no running prep task; a miss is named by
    :func:`_missed_write`.
    """
    job = _transition_job(db, fingerprint)
    if job is None:
        return ActionResult("not_found")
    if job["stage"] not in PROMOTABLE_STAGES:
        return ActionResult("wrong_stage", stage=job["stage"])
    try:
        promote_to_scored(db, job, reason="Promoted from web UI", expect_stage=job["stage"])
    except StageMoved:
        return _missed_write(db, job["id"], "scored")
    return ActionResult("done", stage="scored")


_ARCHIVE_JOB_SQL = "SELECT id, stage, archived_at FROM jobs WHERE fingerprint=?"


def request_archive(db: sqlite3.Connection, fingerprint: str) -> ActionResult:
    """Archive a job without changing its stage (#1465). The flag is ``jobs.archived_at``.

    Gate order: unknown fingerprint (``not_found``) -> already archived (``already``, with the
    current stage) -> :func:`archive_jobs`; an empty return means a concurrent caller archived it
    first (``already``). There is no stage gate and no prep-running gate: the flag touches no
    stage, folder or task, and a prep run that is still going finishes and writes its stage while
    the job stays archived. ``stage`` on ``done`` is the unchanged stage.

    Writes no ``feedback_log`` row and no ``stage`` audit row, moves no folder and leaves
    ``updated_at`` alone.
    """
    job = db.execute(_ARCHIVE_JOB_SQL, (fingerprint,)).fetchone()
    if job is None:
        return ActionResult("not_found")
    if job["archived_at"] is not None:
        return ActionResult("already", stage=job["stage"])
    if not archive_jobs(db, [job["id"]]):
        return ActionResult("already", stage=job["stage"])
    return ActionResult("done", stage=job["stage"])


def request_unarchive(db: sqlite3.Connection, fingerprint: str) -> ActionResult:
    """Bring an archived job back, stage unchanged (#1465).

    Gate order: unknown fingerprint (``not_found``) -> not archived (``already``, with the current
    stage) -> :func:`unarchive_jobs`; an empty return means a concurrent caller brought it back
    first (``already``). Clears ``archived_at`` and ``archive_batch``. Writes no ``feedback_log``
    row and no ``stage`` audit row, moves no folder and leaves ``updated_at`` alone.
    """
    job = db.execute(_ARCHIVE_JOB_SQL, (fingerprint,)).fetchone()
    if job is None:
        return ActionResult("not_found")
    if job["archived_at"] is None:
        return ActionResult("already", stage=job["stage"])
    if not unarchive_jobs(db, [job["id"]]):
        return ActionResult("already", stage=job["stage"])
    return ActionResult("done", stage=job["stage"])


BULK_CAP = 500


@dataclass(frozen=True)
class BulkResult:
    """Outcome of :func:`request_bulk`, as fingerprints in the order they were tried.

    ``not_tried`` is in the order they would have been tried.

    ``changed``: the gate answered ``done``. ``already``: the gate answered ``already``.
    ``skipped``: every other outcome (``not_found``, ``wrong_stage``, ``prep_running``,
    ``lost_race``, ...). ``not_tried``: jobs not attempted because the database was locked.
    """

    changed: tuple[str, ...] = ()
    already: tuple[str, ...] = ()
    skipped: tuple[str, ...] = ()
    not_tried: tuple[str, ...] = ()


# Each lambda looks its gate up as a module global at call time, so a test can replace the gate.
_BULK_GATES: dict[str, Callable[[sqlite3.Connection, str, str | None], ActionResult]] = {
    "later": lambda db, fp, reason: request_waitlist(db, fp),
    "pass": lambda db, fp, reason: request_reject(db, fp, reason, notify=False),
    "withdrew": lambda db, fp, reason: request_withdraw(db, fp, notify=False),
    "archive": lambda db, fp, reason: request_archive(db, fp),
    "unarchive": lambda db, fp, reason: request_unarchive(db, fp),
    "applied": lambda db, fp, reason: request_apply(db, fp),
}
BULK_ACTIONS: tuple[str, ...] = tuple(_BULK_GATES)


def _bulk_notices(db: sqlite3.Connection, changed: Sequence[str]) -> None:
    """One waitlist notice per unique non-blank company of the ``changed`` jobs, in first-seen order.

    Read after the batch, so a waitlisted job the batch itself passed is not listed. Never raises:
    the writes are committed and a notice problem must not hide that.
    """
    try:
        if not changed:
            return
        marks = ", ".join("?" for _ in changed)
        by_fp = dict(
            (r[0], r[1])
            for r in db.execute(f"SELECT fingerprint, company FROM jobs WHERE fingerprint IN ({marks})", tuple(changed))
        )
        companies: list[str] = []
        for fp in changed:
            company = by_fp.get(fp)
            if company and company.strip() and company not in companies:
                companies.append(company)
        for company in companies:
            try:
                notify_waitlist_resurface(db, company)
            except Exception as exc:
                try:
                    log_event("bulk_notice_failed", company=company, error=type(exc).__name__)
                except Exception:
                    pass
    except Exception as exc:
        try:
            log_event("bulk_notice_failed", error=type(exc).__name__)
        except Exception:
            pass


def request_bulk(
    db: sqlite3.Connection,
    action: str,
    fingerprints: Sequence[str],
    *,
    reason: str | None = None,
    notices: bool = True,
    gate: Callable[[sqlite3.Connection, str, str | None], ActionResult] | None = None,
) -> BulkResult:
    """Run one per-job gate over many jobs and sort the outcomes (#1463).

    Holds no stage logic: every write is the gate's (``later`` -> :func:`request_waitlist`,
    ``pass`` -> :func:`request_reject`, ``withdrew`` -> :func:`request_withdraw`, ``archive`` ->
    :func:`request_archive`, ``unarchive`` -> :func:`request_unarchive`, ``applied`` ->
    :func:`request_apply`, #1560). A gate commits its own
    job, so a batch is per-job commits, not one transaction. Fingerprints are deduplicated in
    order; more than :data:`BULK_CAP` raises ``ValueError`` and tries nothing. An unknown action,
    a blank ``pass`` reason, a ``str``/``bytes`` for ``fingerprints`` (``TypeError``) and a
    connection with an open transaction (``RuntimeError``) are refused before any gate runs.

    A locked database rolls back the open transaction, stops, and reports the current and
    remaining jobs as ``not_tried``. Any other exception rolls back the open transaction and is re-raised after the
    notices for the jobs already changed. A gate that raises after its own commit (a folder move
    or an event write failing) has still changed its job: the rollback covers only the open
    transaction. Pass and withdrew call their gate with ``notify=False``;
    one waitlist notice per company goes after the loop, unless ``notices=False`` (#1468), which
    sends none. One ``bulk_action`` event logs the counts. ``gate`` replaces the action's own gate
    (accepting an offer adds conditions to the withdrawal).
    """
    if action not in _BULK_GATES:
        raise ValueError(f"unknown bulk action {action!r}")
    if isinstance(fingerprints, (str, bytes)):
        raise TypeError("fingerprints must be a sequence of fingerprints, not a single string")
    if action == "pass" and (reason is None or not reason.strip()):
        raise ValueError("a bulk pass needs a reason")
    fps = list(dict.fromkeys(fingerprints))
    if len(fps) > BULK_CAP:
        raise ValueError(f"a batch is at most {BULK_CAP} jobs, got {len(fps)}")
    if db.in_transaction:
        raise RuntimeError("request_bulk needs a connection with no open transaction")
    gate = gate or _BULK_GATES[action]
    changed: list[str] = []
    already: list[str] = []
    skipped: list[str] = []
    not_tried: list[str] = []
    try:
        for i, fp in enumerate(fps):
            try:
                outcome = gate(db, fp, reason).outcome
            except Exception as exc:
                if db.in_transaction:
                    db.rollback()
                if isinstance(exc, sqlite3.OperationalError) and is_locked_error(exc):
                    not_tried = fps[i:]
                    break
                raise
            if outcome == "done":
                changed.append(fp)
            elif outcome == "already":
                already.append(fp)
            else:
                skipped.append(fp)
    finally:
        if notices and action in ("pass", "withdrew"):
            _bulk_notices(db, changed)
    try:
        log_event(
            "bulk_action",
            action=action,
            changed=len(changed),
            already=len(already),
            skipped=len(skipped),
            not_tried=len(not_tried),
        )
    except Exception:
        pass  # the writes are committed; a log failure must not hide that they landed
    return BulkResult(tuple(changed), tuple(already), tuple(skipped), tuple(not_tried))


# ── accepting an offer (#1468) ──
#
# "Accepted" is not a stage. It is one ``audit_log`` row, so it needs no migration: a job is
# accepted while it is at Offer and its newest ``offer_accepted`` row reads ``1``. Every reader
# of stage history filters ``field_changed='stage'``, so the row changes no outcome.

OFFER_ACCEPTED_FIELD = "offer_accepted"
_ACCEPT_MARK_SQL = (
    "COALESCE((SELECT a.new_value FROM audit_log a WHERE a.job_id = jobs.id "
    f"AND a.field_changed = '{OFFER_ACCEPTED_FIELD}' ORDER BY a.id DESC LIMIT 1), '0') = '1'"
)
OFFER_ACCEPTED_SQL = f"(jobs.stage = 'offer' AND {_ACCEPT_MARK_SQL})"
"""SQL boolean on a ``jobs`` row: the job is at Offer and marked as accepted."""

_OPEN_OFFER_SQL = (
    "SELECT 1 FROM jobs AS won WHERE won.id=? AND won.stage='offer' AND won.archived_at IS NULL "
    "AND (won.dupe_of IS NULL OR won.dupe_of = '')"
)
"""One row while a job is an offer that can be accepted: the stage and flags :func:`_accept_refusal` needs."""


@dataclass(frozen=True)
class AcceptResult:
    """Outcome of accepting an offer: what happened to each step.

    ``changed``: the list of open applications is not the one the page showed. ``withdrew`` holds
    fingerprints, and a job found already withdrawn counts as ``changed``. ``withdraw_error``: the
    ``not_tried`` jobs were stopped by something other than a locked database. ``still_working``:
    jobs findajob is still preparing, which the sweep leaves in the lists.
    """

    outcome: Literal["done", "already", "not_found", "wrong_stage", "busy", "changed"]
    pause: Literal["off", "done", "already", "failed"] = "off"
    withdrew: BulkResult = BulkResult()
    withdraw_error: bool = False
    sweep: SweepResult | None = None
    sweep_failed: bool = False
    still_working: int = 0


def offer_accepted(db: sqlite3.Connection, job_id: str) -> bool:
    """Whether this job is at Offer and marked as accepted."""
    return db.execute(f"SELECT 1 FROM jobs WHERE id=? AND {OFFER_ACCEPTED_SQL}", (job_id,)).fetchone() is not None


def _accept_mark_stands(db: sqlite3.Connection, job_id: str) -> bool:
    """Whether the newest mark row reads ``1``, whatever the job's stage is now."""
    return db.execute(f"SELECT 1 FROM jobs WHERE id=? AND {_ACCEPT_MARK_SQL}", (job_id,)).fetchone() is not None


def _clear_old_accept_mark(db: sqlite3.Connection, job_id: str) -> None:
    """Clear a mark from an earlier offer, inside the transaction that records the new one.

    A failure is logged and the offer still commits: SQLite undoes only the failed statement. If
    the error ended the whole transaction, the offer is gone too, so it is raised.
    """
    try:
        if _accept_mark_stands(db, job_id):
            write_audit(db, job_id, OFFER_ACCEPTED_FIELD, "1", "0", changed_by="user", commit=False)
    except Exception as exc:
        if not db.in_transaction:
            raise
        _log_accept_step(job_id, "clear_mark", exc)


def _log_accept_step(job_id: str, step: str, exc: BaseException | None = None) -> None:
    """One ``offer_accept_step_incomplete`` event. No ``error`` key: the health check counts those."""
    if exc is None or (isinstance(exc, sqlite3.OperationalError) and is_locked_error(exc)):
        reason = "locked"
    else:
        reason = type(exc).__name__
    try:
        log_event("offer_accept_step_incomplete", job_id=job_id, step=step, reason=reason)
    except Exception:
        pass  # a log failure must not stop the remaining steps


def _accept_refusal(db: sqlite3.Connection, job_id: str) -> Literal["not_found", "wrong_stage", "already"] | None:
    """Why this job cannot take the mark now, or ``None``. Call it under the write lock."""
    row = db.execute("SELECT stage, archived_at, dupe_of FROM jobs WHERE id=?", (job_id,)).fetchone()
    if row is None:
        return "not_found"
    if row["stage"] != "offer" or row["archived_at"] is not None or row["dupe_of"]:
        return "wrong_stage"
    if _accept_mark_stands(db, job_id):
        return "already"
    return None


def _write_accept_mark(db: sqlite3.Connection, job_id: str) -> ActionResult:
    """Write the accepted mark under ``BEGIN IMMEDIATE``: ``done``, ``already``, ``wrong_stage``,
    ``not_found`` or ``busy``. Only ``done`` writes. Changes no column of ``jobs``.
    """
    if db.in_transaction:
        raise RuntimeError("_write_accept_mark needs a connection with no open transaction")
    try:
        db.execute("BEGIN IMMEDIATE")
        refused = _accept_refusal(db, job_id)
        if refused is None:
            write_audit(db, job_id, OFFER_ACCEPTED_FIELD, "0", "1", changed_by="user", commit=False)
        db.commit()
    except sqlite3.OperationalError as exc:
        db.rollback()
        if is_locked_error(exc):
            return ActionResult("busy")
        raise
    except BaseException:
        db.rollback()
        raise
    return ActionResult(refused or "done")


def request_unaccept_offer(db: sqlite3.Connection, fingerprint: str) -> ActionResult:
    """Take the accepted mark off a job, and change nothing else (#1468).

    Gate order under ``BEGIN IMMEDIATE``: unknown fingerprint (``not_found``) -> stage must be
    ``offer`` (``wrong_stage``) -> not marked (``already``). A locked database is ``busy``.
    Resumes no search, brings back no job and undoes no withdrawal.
    """
    if db.in_transaction:
        raise RuntimeError("request_unaccept_offer needs a connection with no open transaction")
    try:
        db.execute("BEGIN IMMEDIATE")
        job = _transition_job(db, fingerprint)
        if job is None:
            result = ActionResult("not_found")
        elif job["stage"] != "offer":
            result = ActionResult("wrong_stage", stage=job["stage"])
        elif not _accept_mark_stands(db, job["id"]):
            result = ActionResult("already", stage="offer")
        else:
            write_audit(db, job["id"], OFFER_ACCEPTED_FIELD, "1", "0", changed_by="user", commit=False)
            result = ActionResult("done", stage="offer")
        db.commit()
    except sqlite3.OperationalError as exc:
        db.rollback()
        if is_locked_error(exc):
            return ActionResult("busy")
        raise
    except BaseException:
        db.rollback()
        raise
    return result


def open_applications(db: sqlite3.Connection, exclude_id: str) -> list[sqlite3.Row]:
    """The other applications still open: ``id``, ``fingerprint``, ``title``, ``company``, ``stage``.

    Stage in :data:`WITHDRAW_FROM`, not archived, not a duplicate, and not ``exclude_id``.
    """
    marks = ", ".join("?" for _ in WITHDRAW_FROM)
    return db.execute(
        "SELECT id, fingerprint, title, company, stage FROM jobs "
        f"WHERE stage IN ({marks}) AND archived_at IS NULL AND {_SWEEP_NOT_DUPLICATE_SQL} AND id != ? "
        "ORDER BY company, title, id",
        (*WITHDRAW_FROM, exclude_id),
    ).fetchall()


def applications_digest(applications: Sequence[sqlite3.Row]) -> str:
    """The digest of :func:`open_applications` as a page showed it: each job and its stage."""
    return list_digest(f"{row['fingerprint']}:{row['stage']}" for row in applications)


def _accept_pause(job_id: str, base: Path | str | None) -> Literal["done", "already", "failed"]:
    """Pause the search. ``failed`` only when the search really is not paused afterwards."""
    before = search_pause.state(base).paused
    try:
        search_pause.pause(base)
    except Exception as exc:
        _log_accept_step(job_id, "pause", exc)
        if not search_pause.state(base).paused:
            return "failed"
    return "already" if before else "done"


def _accept_withdraw(
    db: sqlite3.Connection, job_id: str, applications: Sequence[tuple[str, str]]
) -> tuple[BulkResult, bool]:
    """Mark ``applications`` as Withdrew, :data:`BULK_CAP` at a time, with no notices.

    Each is ``(fingerprint, stage the page showed)``. One that has moved or been archived since is
    skipped, and so is every one left once ``job_id`` is no longer an offer that can be accepted.
    Returns the result and whether something other than a locked database stopped it. It stops at
    the first chunk that could not finish.
    """
    shown = dict(applications)
    targets = list(shown)
    refused: set[str] = set()  # kept here: a chunk that raises returns no result

    def gate(conn: sqlite3.Connection, fp: str, reason: str | None) -> ActionResult:
        result = request_withdraw(conn, fp, notify=False, accepting=(shown[fp], job_id))
        if result.outcome not in ("done", "already"):
            refused.add(fp)
        return result

    changed: list[str] = []
    skipped: list[str] = []
    not_tried: list[str] = []
    other_error = False
    for start in range(0, len(targets), BULK_CAP):
        try:
            part = request_bulk(db, "withdrew", targets[start : start + BULK_CAP], notices=False, gate=gate)
        except Exception as exc:
            if db.in_transaction:
                db.rollback()
            _log_accept_step(job_id, "withdraw", exc)
            # What landed before the error is only in the database: read it back.
            rest = targets[start:]
            withdrawn: set[str] = set()
            try:
                marks = ", ".join("?" for _ in rest)
                sql = f"SELECT fingerprint FROM jobs WHERE stage='withdrawn' AND fingerprint IN ({marks})"
                withdrawn = {r[0] for r in db.execute(sql, tuple(rest))}
            except sqlite3.Error as read_exc:
                _log_accept_step(job_id, "withdraw_read", read_exc)
            changed += [fp for fp in rest if fp in withdrawn]
            skipped += [fp for fp in rest if fp in refused - withdrawn]
            not_tried += [fp for fp in rest if fp not in withdrawn | refused]
            other_error = not (isinstance(exc, sqlite3.OperationalError) and is_locked_error(exc))
            break
        changed += [*part.changed, *part.already]
        skipped += part.skipped
        if part.not_tried:
            _log_accept_step(job_id, "withdraw")
            not_tried += [*part.not_tried, *targets[start + BULK_CAP :]]
            break
    return BulkResult(changed=tuple(changed), skipped=tuple(skipped), not_tried=tuple(not_tried)), other_error


def _count_still_preparing(db: sqlite3.Connection, job_id: str) -> int:
    """Unarchived jobs findajob is still preparing, which the sweep leaves in the lists."""
    stages = [stage for name in SWEEP_DEFAULT_LISTS for stage in SWEEP_LISTS[name]]
    marks = ", ".join("?" for _ in stages)
    try:
        return int(
            db.execute(
                f"SELECT COUNT(*) FROM jobs WHERE archived_at IS NULL AND {_SWEEP_NOT_DUPLICATE_SQL} "
                f"AND (stage='prep_in_progress' OR (stage IN ({marks}) AND {running_prep_sql('jobs.id')}))",
                stages,
            ).fetchone()[0]
        )
    except sqlite3.Error as exc:
        _log_accept_step(job_id, "count", exc)
        return 0


def request_accept_offer(
    db: sqlite3.Connection,
    fingerprint: str,
    *,
    pause_search: bool,
    withdraw: bool,
    seen: str,
    archive_waiting: bool,
    base: Path | str | None = None,
) -> AcceptResult:
    """Accept an offer: pause the search, withdraw the rest, archive the waiting jobs, mark (#1468).

    Gate order, under ``BEGIN IMMEDIATE`` and then released: unknown fingerprint (``not_found``)
    -> not at Offer, archived or a duplicate (``wrong_stage``) -> already marked (``already``)
    -> with ``withdraw``, ``seen`` is not :func:`applications_digest` of the open applications
    now (``changed``). A locked database is ``busy``. None of these does anything.

    When every check passes, that same transaction empties the prep queue, held rows included, and
    commits (#1523), so no waiting job can start a paid run once the offer is being accepted. It does
    not depend on the ticks, and the jobs keep their stage and files.

    Then, each step ticked: pause; withdraw exactly the applications listed under that lock,
    through :func:`request_withdraw`, with no notices; sweep the default lists at any age. An
    application is withdrawn only while it is as the page showed it and this job is still an offer
    that can be accepted; otherwise it is ``skipped``. The sweep does not run once this job is not
    (``sweep`` is ``None``). The
    mark is written LAST (:func:`_write_accept_mark`), so a run that dies part way leaves the job
    unmarked and a second run completes it. A step that fails is logged
    (``offer_accept_step_incomplete``) and the next one still runs; nothing is rolled back. If
    another request marked the job first the answer is still ``done``. ``busy`` or
    ``wrong_stage`` from the mark itself mean the steps ran and the job is not marked; the queue
    is already empty by then, and ``offer_accept_queue_cleared`` has recorded how many rows left it.

    ``base`` is where the pause file lives. The connection must have no open transaction.
    """
    if db.in_transaction:
        raise RuntimeError("request_accept_offer needs a connection with no open transaction")
    targets: list[tuple[str, str]] = []
    moved = False
    queue_cleared = 0
    try:
        db.execute("BEGIN IMMEDIATE")
        job = _transition_job(db, fingerprint)
        refused = "not_found" if job is None else _accept_refusal(db, job["id"])
        if job is not None and refused is None and withdraw:
            applications = open_applications(db, job["id"])
            moved = applications_digest(applications) != seen
            targets = [(row["fingerprint"], row["stage"]) for row in applications]
        if job is None or refused is not None or moved:
            db.rollback()  # nothing was written
        else:
            queue_cleared = prep_queue.clear(db)
            db.commit()  # and let the steps take their own locks
    except sqlite3.OperationalError as exc:
        db.rollback()
        if is_locked_error(exc):
            return AcceptResult("busy")
        raise
    except BaseException:
        db.rollback()
        raise
    if job is None or refused is not None:
        return AcceptResult(refused or "not_found")
    if moved:
        return AcceptResult("changed")
    job_id = job["id"]
    if queue_cleared:  # logged now, so a mark that fails later still leaves a record
        _log_quietly("offer_accept_queue_cleared", job_id=job_id, count=queue_cleared)

    pause: Literal["off", "done", "already", "failed"] = _accept_pause(job_id, base) if pause_search else "off"
    withdrew, withdraw_error = _accept_withdraw(db, job_id, targets)
    sweep: SweepResult | None = None
    sweep_failed = False
    if archive_waiting:
        try:
            if db.execute(_OPEN_OFFER_SQL, (job_id,)).fetchone() is None:
                _log_accept_step(job_id, "archive", StageMoved())
            else:
                sweep = request_archive_sweep(db, SWEEP_DEFAULT_DAYS, SWEEP_DEFAULT_LISTS, any_age=True)
                if sweep.outcome == "busy":
                    _log_accept_step(job_id, "archive")
        except Exception as exc:
            if db.in_transaction:
                db.rollback()
            _log_accept_step(job_id, "archive", exc)
            if isinstance(exc, sqlite3.OperationalError) and is_locked_error(exc):
                sweep = SweepResult("busy")
            else:
                sweep_failed = True
    still_working = _count_still_preparing(db, job_id)

    marked = _write_accept_mark(db, job_id).outcome
    outcome: Literal["done", "not_found", "wrong_stage", "busy"] = "done"
    if marked == "busy":
        outcome = "busy"
        _log_accept_step(job_id, "mark")
    elif marked in ("not_found", "wrong_stage"):
        outcome = "not_found" if marked == "not_found" else "wrong_stage"
        _log_accept_step(job_id, "mark", StageMoved())
    else:
        try:
            log_event(
                "offer_accepted",
                job_id=job_id,
                pause=pause,
                withdrew=len(withdrew.changed),
                skipped=len(withdrew.skipped),
                not_tried=len(withdrew.not_tried),
                archived=sweep.count if sweep else 0,
                queue_cleared=queue_cleared,
            )
        except Exception:
            pass  # the writes are committed; a log failure must not hide that they landed
    return AcceptResult(outcome, pause, withdrew, withdraw_error, sweep, sweep_failed, still_working)


def request_reattribute(
    db: sqlite3.Connection, fingerprint: str, target_fingerprint: str, reason: str | None
) -> ActionResult:
    """Move a company rejection from this job to another one (#707, #709). Board ``/reattribute-from-archive``.

    Gate order: a blank target (``bad_target``, before any lookup) -> the source
    (``not_found`` with ``missing='source'``) -> the source must be ``not_selected``
    (``wrong_stage``) -> the target (``not_found`` with ``missing='target'``).

    Then :func:`un_not_selected_job` on the source and :func:`handle_not_selected`
    on the target (``changed_by='archive_reattribute'``, reason ``"Reattributed"``
    when blank) share one ``deferred_fs`` list and one commit. A failure in either
    rolls back both rows and re-raises, and no file operation has run. The queued
    file operations (marker delete on the source, marker write on the target) run
    after the commit. ``stage`` on ``done`` is the source's restored stage.
    """
    if not target_fingerprint:
        return ActionResult("bad_target")
    source = _transition_job(db, fingerprint)
    if source is None:
        return ActionResult("not_found", missing="source")
    if source["stage"] != "not_selected":
        return ActionResult("wrong_stage", stage=source["stage"])
    target = _transition_job(db, target_fingerprint)
    if target is None:
        return ActionResult("not_found", missing="target")

    final_reason = (reason or "").strip() or "Reattributed"
    deferred_fs: list[FsOp] = []
    try:
        restored = un_not_selected_job(db, source, deferred_fs=deferred_fs)
        handle_not_selected(db, target, final_reason, changed_by="archive_reattribute", deferred_fs=deferred_fs)
        db.commit()
    except Exception:
        db.rollback()
        raise
    for fs_op in deferred_fs:
        fs_op()
    return ActionResult("done", stage=restored)


def request_record_rejection_email(db: sqlite3.Connection, suggestion_id: int, *, job_id: str | None) -> ActionResult:
    """Record a company rejection the Gmail detector found (#362, #1406). Rejections review confirm and reattribute.

    ``job_id=None`` is Confirm: the target is the job the detector matched. A value is Different
    job: the target is the job the operator picked. Gate order: the suggestion (``not_found`` with
    ``missing='source'``) -> it must still be pending (``already``) -> a target id, or the matched
    one (``bad_target``) -> the target job (``not_found`` with ``missing='target'``) -> not an
    outreach job (``bad_target``) -> the target's stage must be one of
    :data:`POST_APPLICATION_STAGES` (``wrong_stage``, with that stage).

    Then :func:`handle_not_selected` (``changed_by='gmail_rejection_detector'``) and the suggestion's
    ``confirmed`` or ``reassigned`` update share one commit. A failure, or a suggestion answered
    meanwhile (``already``), rolls both back, and no file operation has run. The marker file
    is written after the commit. No waitlist notice: the detector's path never sent one.
    ``stage`` on ``done`` is ``not_selected``.
    """
    from findajob.classification import is_synthetic_job

    suggestion = db.execute(
        "SELECT user_action, matched_job_id, suggested_reason, confidence FROM rejection_suggestions WHERE id = ?",
        (suggestion_id,),
    ).fetchone()
    if suggestion is None:
        return ActionResult("not_found", missing="source")
    if suggestion["user_action"] != "pending":
        return ActionResult("already")
    target_id = job_id if job_id is not None else suggestion["matched_job_id"]
    if not target_id:
        return ActionResult("bad_target")
    job = db.execute(
        "SELECT id, title, company, stage, prep_folder_path, synthetic FROM jobs WHERE id = ?", (target_id,)
    ).fetchone()
    if job is None:
        return ActionResult("not_found", missing="target")
    if is_synthetic_job(job):
        return ActionResult("bad_target")
    if job["stage"] not in POST_APPLICATION_STAGES:
        return ActionResult("wrong_stage", stage=job["stage"])

    reason = suggestion["suggested_reason"]
    now = datetime.now(UTC).strftime("%Y-%m-%d %H:%M:%S")
    deferred_fs: list[FsOp] = []
    try:
        handle_not_selected(db, job, reason, changed_by="gmail_rejection_detector", deferred_fs=deferred_fs)
        if job_id is None:
            cur = db.execute(
                "UPDATE rejection_suggestions SET user_action = 'confirmed', user_action_at = ? "
                "WHERE id = ? AND user_action = 'pending'",
                (now, suggestion_id),
            )
        else:
            cur = db.execute(
                "UPDATE rejection_suggestions SET user_action = 'reassigned', user_action_at = ?, "
                "user_chose_job_id = ? WHERE id = ? AND user_action = 'pending'",
                (now, job_id, suggestion_id),
            )
        if cur.rowcount == 0:
            db.rollback()
            return ActionResult("already")
        db.commit()
    except Exception:
        db.rollback()
        raise
    for fs_op in deferred_fs:
        fs_op()
    if job_id is None:
        log_event(
            "rejection_suggestion_confirmed",
            suggestion_id=suggestion_id,
            job_id=target_id,
            reason=reason,
            confidence=suggestion["confidence"],
        )
    else:
        log_event(
            "rejection_suggestion_reassigned",
            suggestion_id=suggestion_id,
            original_matched_job_id=suggestion["matched_job_id"],
            operator_chose_job_id=job_id,
            reason=reason,
        )
    return ActionResult("done", stage="not_selected")


def reattribute_candidates(db: sqlite3.Connection, q: str, exclude: str) -> list[sqlite3.Row]:
    """Jobs the reattribute search offers: up to 10 title or company matches.

    Only stages where a re-attribution makes sense (applied, interview, offer,
    withdrawn, rejected, not_selected), newest stage change first, without the
    ``exclude`` fingerprint. A blank query returns nothing and reads nothing.
    """
    q = (q or "").strip()
    if not q:
        return []
    pattern = f"%{q}%"
    stages = ", ".join(f"'{s}'" for s in _REATTRIBUTE_STAGES)
    return db.execute(
        "SELECT fingerprint, title, company, stage FROM jobs "
        "WHERE (title LIKE ? OR company LIKE ?) "
        f"  AND stage IN ({stages}) "
        "  AND fingerprint != ? "
        "ORDER BY stage_updated DESC, created_at DESC "
        "LIMIT 10",
        (pattern, pattern, exclude),
    ).fetchall()
