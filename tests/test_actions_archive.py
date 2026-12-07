"""#1465: ``request_archive`` / ``request_unarchive`` and the helpers under them.

Archive is a flag on ``jobs.archived_at``, not a stage. These tests run the gates on a
migrated database and pin what they must NOT do: no stage change, no ``stage_updated`` or
``updated_at`` change, no folder move, no ``feedback_log`` row, no ``stage`` audit row.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from findajob import actions, audit
from findajob.actions import ActionResult
from tests.conftest import init_test_db


@pytest.fixture()
def root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(audit, "LOG_PATH", str(tmp_path / "events.jsonl"))
    monkeypatch.setattr(actions, "BASE", str(tmp_path))
    (tmp_path / "companies").mkdir()
    return tmp_path


@pytest.fixture()
def db(root: Path) -> sqlite3.Connection:
    path = root / "pipeline.db"
    init_test_db(path)
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    yield conn
    conn.close()


_STAMP = "2026-01-02T03:04:05+00:00"


def _job(db: sqlite3.Connection, stage: str, *, fp: str = "fp", folder: Path | None = None) -> str:
    if folder is not None:
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "Resume.md").write_text("resume")
    db.execute(
        "INSERT INTO jobs (id, fingerprint, url, title, company, source, stage, prep_folder_path, "
        "relevance_score, stage_updated, updated_at) "
        "VALUES (?, ?, 'https://x.test', 'Sr Ops', 'Acme', 'test', ?, ?, 7, ?, ?)",
        (f"id_{fp}", fp, stage, str(folder) if folder is not None else None, _STAMP, _STAMP),
    )
    db.commit()
    return f"id_{fp}"


def _second_read(root: Path, job_id: str) -> tuple[str | None, str | None, list[tuple]]:
    """The flag, the batch and the ``archived`` audit rows as a SECOND connection sees them.

    A write the helper forgot to commit is visible on the caller's own connection but not here.
    """
    other = sqlite3.connect(root / "pipeline.db")
    try:
        row = other.execute("SELECT archived_at, archive_batch FROM jobs WHERE id=?", (job_id,)).fetchone()
        audit_rows = other.execute(
            "SELECT field_changed, old_value, new_value, changed_by FROM audit_log "
            "WHERE job_id=? AND field_changed='archived' ORDER BY id",
            (job_id,),
        ).fetchall()
    finally:
        other.close()
    return row[0], row[1], [tuple(r) for r in audit_rows]


def _row(db: sqlite3.Connection, job_id: str) -> sqlite3.Row:
    return db.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()


def _archive_audit(db: sqlite3.Connection, job_id: str) -> list[tuple]:
    return [
        tuple(r)
        for r in db.execute(
            "SELECT field_changed, old_value, new_value, changed_by FROM audit_log "
            "WHERE job_id=? AND field_changed='archived' ORDER BY id",
            (job_id,),
        )
    ]


def _events(root: Path, name: str) -> list[dict]:
    path = root / "events.jsonl"
    if not path.exists():
        return []
    return [e for e in (json.loads(line) for line in path.read_text().splitlines()) if e["event"] == name]


def _assert_untouched_but_flag(db: sqlite3.Connection, job_id: str, before: sqlite3.Row, folder: Path | None) -> None:
    after = _row(db, job_id)
    for col in ("stage", "stage_updated", "updated_at", "prep_folder_path", "status", "reject_reason"):
        assert after[col] == before[col], col
    assert db.execute("SELECT COUNT(*) FROM feedback_log WHERE job_id=?", (job_id,)).fetchone()[0] == 0
    assert (
        db.execute("SELECT COUNT(*) FROM audit_log WHERE job_id=? AND field_changed='stage'", (job_id,)).fetchone()[0]
        == 0
    )
    if folder is not None:
        assert (folder / "Resume.md").read_text() == "resume"


def test_archive_scored_job_sets_only_the_flag(db: sqlite3.Connection, root: Path) -> None:
    folder = root / "companies" / "Acme"
    jid = _job(db, "scored", folder=folder)
    before = _row(db, jid)

    assert actions.request_archive(db, "fp") == ActionResult("done", stage="scored")

    after = _row(db, jid)
    assert after["archived_at"] is not None
    assert after["archive_batch"] is None
    _assert_untouched_but_flag(db, jid, before, folder)
    assert _archive_audit(db, jid) == [("archived", "0", "1", "user")]
    flag, batch, audit_rows = _second_read(root, jid)  # committed, not just visible to the caller
    assert flag is not None and batch is None
    assert audit_rows == [("archived", "0", "1", "user")]
    events = _events(root, "job_archived")
    assert len(events) == 1
    assert events[0]["job_id"] == jid
    assert events[0]["stage"] == "scored"


@pytest.mark.parametrize("stage", ["applied", "rejected", "waitlisted"])
def test_archive_leaves_stage_folder_and_history_alone(db: sqlite3.Connection, root: Path, stage: str) -> None:
    folder = root / "companies" / "Acme"
    jid = _job(db, stage, folder=folder)
    before = _row(db, jid)

    assert actions.request_archive(db, "fp") == ActionResult("done", stage=stage)

    assert _row(db, jid)["archived_at"] is not None
    _assert_untouched_but_flag(db, jid, before, folder)
    assert _archive_audit(db, jid) == [("archived", "0", "1", "user")]
    flag, _batch, audit_rows = _second_read(root, jid)
    assert flag is not None
    assert audit_rows == [("archived", "0", "1", "user")]


def test_archive_twice_is_already_and_writes_one_audit_row(db: sqlite3.Connection, root: Path) -> None:
    jid = _job(db, "scored")
    assert actions.request_archive(db, "fp").outcome == "done"
    first = _row(db, jid)["archived_at"]

    assert actions.request_archive(db, "fp") == ActionResult("already", stage="scored")

    assert _row(db, jid)["archived_at"] == first
    assert len(_archive_audit(db, jid)) == 1
    assert len(_events(root, "job_archived")) == 1


def test_archive_unknown_fingerprint_is_not_found_and_writes_nothing(db: sqlite3.Connection, root: Path) -> None:
    jid = _job(db, "scored")
    assert actions.request_archive(db, "nope") == ActionResult("not_found")
    assert actions.request_unarchive(db, "nope") == ActionResult("not_found")
    assert _row(db, jid)["archived_at"] is None
    assert db.execute("SELECT COUNT(*) FROM audit_log").fetchone()[0] == 0
    assert _events(root, "job_archived") == []


def test_unarchive_clears_both_columns_and_nothing_else(db: sqlite3.Connection, root: Path) -> None:
    folder = root / "companies" / "Acme"
    jid = _job(db, "applied", folder=folder)
    db.execute("UPDATE jobs SET archived_at=?, archive_batch='b9' WHERE id=?", (_STAMP, jid))
    db.commit()
    before = _row(db, jid)

    assert actions.request_unarchive(db, "fp") == ActionResult("done", stage="applied")

    after = _row(db, jid)
    assert after["archived_at"] is None
    assert after["archive_batch"] is None
    _assert_untouched_but_flag(db, jid, before, folder)
    assert _archive_audit(db, jid) == [("archived", "1", "0", "user")]
    flag, batch, audit_rows = _second_read(root, jid)
    assert (flag, batch) == (None, None)
    assert audit_rows == [("archived", "1", "0", "user")]
    assert len(_events(root, "job_unarchived")) == 1


def test_unarchive_of_a_job_that_is_not_archived_is_already(db: sqlite3.Connection, root: Path) -> None:
    jid = _job(db, "scored")
    assert actions.request_unarchive(db, "fp") == ActionResult("already", stage="scored")
    assert _archive_audit(db, jid) == []
    assert _events(root, "job_unarchived") == []


def test_archive_race_lost_is_already_with_no_audit_row(
    db: sqlite3.Connection, root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The row is read as not archived; another caller archives it before our UPDATE."""
    jid = _job(db, "scored")
    real = actions.archive_jobs

    def racing(conn, ids, **kw):
        conn.execute("UPDATE jobs SET archived_at=? WHERE id=?", (_STAMP, jid))
        conn.commit()
        return real(conn, ids, **kw)

    monkeypatch.setattr(actions, "archive_jobs", racing)
    assert actions.request_archive(db, "fp") == ActionResult("already", stage="scored")
    assert _row(db, jid)["archived_at"] == _STAMP
    assert _archive_audit(db, jid) == []
    assert _events(root, "job_archived") == []


def test_unarchive_race_lost_is_already_with_no_audit_row(
    db: sqlite3.Connection, root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    jid = _job(db, "scored")
    db.execute("UPDATE jobs SET archived_at=? WHERE id=?", (_STAMP, jid))
    db.commit()
    real = actions.unarchive_jobs

    def racing(conn, ids, **kw):
        conn.execute("UPDATE jobs SET archived_at=NULL WHERE id=?", (jid,))
        conn.commit()
        return real(conn, ids, **kw)

    monkeypatch.setattr(actions, "unarchive_jobs", racing)
    assert actions.request_unarchive(db, "fp") == ActionResult("already", stage="scored")
    assert _archive_audit(db, jid) == []
    assert _events(root, "job_unarchived") == []


def test_helpers_return_only_landed_ids_and_share_a_batch(db: sqlite3.Connection, root: Path) -> None:
    a = _job(db, "scored", fp="a")
    b = _job(db, "scored", fp="b")
    c = _job(db, "applied", fp="c")
    db.execute("UPDATE jobs SET archived_at=?, archive_batch='old' WHERE id=?", (_STAMP, b))
    db.commit()

    assert actions.archive_jobs(db, [a, b, c], batch="b1") == [a, c]

    assert _row(db, a)["archive_batch"] == "b1"
    assert _row(db, c)["archive_batch"] == "b1"
    assert _row(db, a)["archived_at"] is not None
    assert (_row(db, b)["archived_at"], _row(db, b)["archive_batch"]) == (_STAMP, "old")
    assert _archive_audit(db, a) == [("archived", "0", "1", "user")]
    assert _archive_audit(db, b) == []
    assert _archive_audit(db, c) == [("archived", "0", "1", "user")]
    events = _events(root, "job_archived")
    assert len(events) == 2
    assert {e["batch"] for e in events} == {"b1"}

    assert actions.unarchive_jobs(db, [a, c]) == [a, c]
    for jid in (a, c):
        assert (_row(db, jid)["archived_at"], _row(db, jid)["archive_batch"]) == (None, None)
    assert (_row(db, b)["archived_at"], _row(db, b)["archive_batch"]) == (_STAMP, "old")
    # Ids that are not archived, or do not exist, are skipped.
    assert actions.unarchive_jobs(db, [a, "id_missing"]) == []


def test_helpers_accept_changed_by_and_event_name(db: sqlite3.Connection, root: Path) -> None:
    a = _job(db, "scored", fp="a")
    assert actions.archive_jobs(db, [a], changed_by="start_fresh", event="sweep_archived") == [a]
    assert _archive_audit(db, a) == [("archived", "0", "1", "start_fresh")]
    assert len(_events(root, "sweep_archived")) == 1
    assert actions.archive_jobs(db, []) == []


def test_archive_while_prep_runs_is_allowed(db: sqlite3.Connection, root: Path) -> None:
    jid = _job(db, "prep_in_progress")
    db.execute("INSERT INTO background_tasks (job_id, kind, status) VALUES (?, 'prep_phase_b', 'running')", (jid,))
    db.commit()

    assert actions.request_archive(db, "fp") == ActionResult("done", stage="prep_in_progress")
    assert _row(db, jid)["stage"] == "prep_in_progress"
    assert _row(db, jid)["archived_at"] is not None


# ── Review follow-ups: transaction, commit flag, log failure, bad input ───────


def _three_jobs(db: sqlite3.Connection) -> list[str]:
    return [_job(db, "scored", fp=fp) for fp in ("a", "b", "c")]


def _fail_on_second_audit(monkeypatch: pytest.MonkeyPatch) -> None:
    real = actions.write_audit
    calls: list[str] = []

    def flaky(conn, job_id, *args, **kw):
        calls.append(job_id)
        if len(calls) == 2:
            raise RuntimeError("audit write failed")
        return real(conn, job_id, *args, **kw)

    monkeypatch.setattr(actions, "write_audit", flaky)


def test_archive_rolls_back_every_write_when_one_fails(
    db: sqlite3.Connection, root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ids = _three_jobs(db)
    _fail_on_second_audit(monkeypatch)

    with pytest.raises(RuntimeError, match="audit write failed"):
        actions.archive_jobs(db, ids, batch="b1")

    db.commit()  # a caller that commits afterwards must not persist half a batch
    for jid in ids:
        assert _second_read(root, jid) == (None, None, [])
    assert _events(root, "job_archived") == []


def test_unarchive_rolls_back_every_write_when_one_fails(
    db: sqlite3.Connection, root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ids = _three_jobs(db)
    assert actions.archive_jobs(db, ids, batch="b1") == ids
    _fail_on_second_audit(monkeypatch)

    with pytest.raises(RuntimeError, match="audit write failed"):
        actions.unarchive_jobs(db, ids)

    db.commit()
    for jid in ids:
        flag, batch, audit_rows = _second_read(root, jid)
        assert (flag is not None, batch) == (True, "b1")
        assert audit_rows == [("archived", "0", "1", "user")]
    assert _events(root, "job_unarchived") == []


def test_commit_false_leaves_the_transaction_to_the_caller(db: sqlite3.Connection, root: Path) -> None:
    a, b, _c = _three_jobs(db)

    assert actions.archive_jobs(db, [a, b], batch="b1", commit=False) == [a, b]

    assert _row(db, a)["archived_at"] is not None  # visible on the caller's connection
    assert _second_read(root, a) == (None, None, [])  # not committed
    assert _events(root, "job_archived") == []  # no event for a write that may still be rolled back
    db.commit()
    for jid in (a, b):
        flag, batch, audit_rows = _second_read(root, jid)
        assert (flag is not None, batch) == (True, "b1")
        assert audit_rows == [("archived", "0", "1", "user")]

    assert actions.unarchive_jobs(db, [a], commit=False) == [a]
    assert _second_read(root, a)[0] is not None  # still archived for everyone else
    db.rollback()  # the caller can undo it, because the helper did not commit
    assert _row(db, a)["archived_at"] is not None
    assert _second_read(root, a)[0] is not None


def test_commit_false_does_not_roll_back_on_error(
    db: sqlite3.Connection, root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With ``commit=False`` the caller owns the transaction, so a failure leaves it for the caller to roll back."""
    ids = _three_jobs(db)
    _fail_on_second_audit(monkeypatch)

    with pytest.raises(RuntimeError, match="audit write failed"):
        actions.archive_jobs(db, ids, commit=False)

    assert _row(db, ids[0])["archived_at"] is not None  # not rolled back by the helper
    db.rollback()
    assert _row(db, ids[0])["archived_at"] is None


def test_a_failing_event_log_does_not_hide_that_the_writes_landed(
    db: sqlite3.Connection, root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ids = _three_jobs(db)

    def boom(*_a, **_k):
        raise OSError("disk full")

    monkeypatch.setattr(actions, "log_event", boom)

    assert actions.archive_jobs(db, ids) == ids
    for jid in ids:
        assert _second_read(root, jid)[0] is not None
    assert actions.unarchive_jobs(db, ids) == ids
    for jid in ids:
        assert _second_read(root, jid)[0] is None


@pytest.mark.parametrize("helper", ["archive_jobs", "unarchive_jobs"])
def test_a_bare_string_is_not_a_list_of_ids(db: sqlite3.Connection, helper: str) -> None:
    jid = _job(db, "scored")
    with pytest.raises(TypeError):
        getattr(actions, helper)(db, jid)
    assert _row(db, jid)["archived_at"] is None
