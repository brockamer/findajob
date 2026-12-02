"""#1424 — promote, un-reject and reactivate-from-ingest write the stage only while it still holds.

Each writer takes ``expect_stage``: the write lands only while the row is at that stage
and no prep task of the job runs, and ``StageMoved`` is raised before anything else is written.
A prep claim that lands between the caller's read and its write must not be overwritten.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from findajob import actions, audit
from findajob.actions import StageMoved
from findajob.background_tasks import record_start
from tests.conftest import init_test_db


@pytest.fixture()
def db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> sqlite3.Connection:
    monkeypatch.setattr(audit, "LOG_PATH", str(tmp_path / "events.jsonl"))
    monkeypatch.setattr(actions, "BASE", str(tmp_path))
    (tmp_path / "companies").mkdir()
    path = tmp_path / "pipeline.db"
    init_test_db(path)
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    yield conn
    conn.close()


def _job(db: sqlite3.Connection, stage: str, *, folder: Path | None = None, reject_reason: str = "") -> sqlite3.Row:
    if folder is not None:
        folder.mkdir(parents=True, exist_ok=True)
    db.execute(
        "INSERT INTO jobs (id, fingerprint, url, title, company, source, stage, relevance_score, reject_reason, "
        "prep_folder_path) VALUES ('j1', 'fp', 'https://x.test', 'Sr Ops', 'Acme', 'test', ?, 4, ?, ?)",
        (stage, reject_reason, str(folder) if folder is not None else None),
    )
    db.commit()
    return _read(db)


def _read(db: sqlite3.Connection) -> sqlite3.Row:
    row: sqlite3.Row = db.execute("SELECT * FROM jobs WHERE id='j1'").fetchone()
    return row


def _claim(db: sqlite3.Connection) -> None:
    """A prep claim lands: the stage moves and the launcher's task row exists."""
    db.execute("UPDATE jobs SET stage='prep_in_progress' WHERE id='j1'")
    record_start(db, job_id="j1", kind="prep")
    db.commit()


def _untouched(db: sqlite3.Connection, before: sqlite3.Row) -> None:
    now = _read(db)
    assert now["stage"] == "prep_in_progress"
    for col in ("relevance_score", "reject_reason", "scored_by", "prep_folder_path"):
        assert now[col] == before[col], col
    assert db.execute("SELECT COUNT(*) FROM audit_log WHERE field_changed='stage'").fetchone()[0] == 0


def test_promote_does_not_overwrite_a_prep_claim(db):
    job = _job(db, "scored")
    _claim(db)

    with pytest.raises(StageMoved):
        actions.promote_to_scored(db, job, expect_stage="scored")

    _untouched(db, job)


def test_promote_does_not_overwrite_a_manual_review_row_a_claim_took(db):
    job = _job(db, "manual_review")
    _claim(db)

    with pytest.raises(StageMoved):
        actions.promote_to_scored(db, job, expect_stage="manual_review")

    _untouched(db, job)


def test_promote_refuses_when_a_prep_task_runs_even_at_the_same_stage(db):
    """Phase B under --phase=all runs at briefing_ready; a running task alone blocks the write."""
    job = _job(db, "scored")
    record_start(db, job_id="j1", kind="prep")

    with pytest.raises(StageMoved):
        actions.promote_to_scored(db, job, expect_stage="scored")

    assert _read(db)["relevance_score"] == 4


def test_promote_lands_when_the_row_has_not_moved(db):
    job = _job(db, "manual_review")

    actions.promote_to_scored(db, job, expect_stage="manual_review")

    row = _read(db)
    assert (row["stage"], row["relevance_score"], row["scored_by"]) == ("scored", 7, "operator")
    assert db.execute("SELECT COUNT(*) FROM audit_log WHERE field_changed='stage'").fetchone()[0] == 1


def test_un_reject_does_not_overwrite_a_prep_claim_or_touch_feedback_or_folder(db, tmp_path):
    folder = tmp_path / "companies" / "_rejected" / "Acme_1"
    job = _job(db, "rejected", folder=folder, reject_reason="Low Fit Score")
    db.execute(
        "INSERT INTO feedback_log (job_id, title, company, relevance_score, reject_reason) "
        "VALUES ('j1', 'Sr Ops', 'Acme', 4, 'Low Fit Score')"
    )
    _claim(db)

    with pytest.raises(StageMoved):
        actions.un_reject_job(db, job, {"notes": "new"}, expect_stage="rejected")

    _untouched(db, job)
    assert db.execute("SELECT COUNT(*) FROM feedback_log").fetchone()[0] == 1
    assert folder.is_dir()


def test_un_reject_lands_when_the_row_has_not_moved(db, tmp_path):
    folder = tmp_path / "companies" / "_rejected" / "Acme_1"
    job = _job(db, "rejected", folder=folder, reject_reason="Low Fit Score")

    actions.un_reject_job(db, job, {}, expect_stage="rejected")

    row = _read(db)
    assert (row["stage"], row["reject_reason"], row["relevance_score"]) == ("scored", "", 8)
    assert not folder.exists()
    assert (tmp_path / "companies" / "Acme_1").is_dir()


def test_reactivate_from_ingest_does_not_overwrite_a_prep_claim_or_move_the_folder(db, tmp_path):
    folder = tmp_path / "companies" / "_waitlisted" / "Acme_1"
    job = _job(db, "waitlisted", folder=folder)
    _claim(db)

    with pytest.raises(StageMoved):
        actions.reactivate_from_ingest(db, job, {}, expect_stage="waitlisted")

    _untouched(db, job)
    assert folder.is_dir()


def test_reactivate_from_ingest_lands_when_the_row_has_not_moved(db, tmp_path):
    folder = tmp_path / "companies" / "_waitlisted" / "Acme_1"
    job = _job(db, "waitlisted", folder=folder)

    actions.reactivate_from_ingest(db, job, {}, expect_stage="waitlisted")

    row = _read(db)
    assert (row["stage"], row["relevance_score"]) == ("scored", 8)
    assert (tmp_path / "companies" / "Acme_1").is_dir()


@pytest.mark.parametrize(
    ("gate", "stage"),
    [(actions.request_un_reject, "rejected"), (actions.request_promote, "scored")],
)
def test_the_gates_name_a_claim_that_landed_after_their_read(db, monkeypatch, gate, stage):
    """A prep claim between the gate's read and its write is refused as ``prep_running``; nothing is written."""
    _job(db, stage)
    real = actions._transition_job

    def _read_then_claim(conn, fingerprint):
        row = real(conn, fingerprint)
        _claim(conn)
        return row

    monkeypatch.setattr(actions, "_transition_job", _read_then_claim)

    result = gate(db, "fp")

    assert (result.outcome, result.stage) == ("prep_running", "prep_in_progress")
    assert _read(db)["relevance_score"] == 4
    assert db.execute("SELECT COUNT(*) FROM audit_log WHERE field_changed='stage'").fetchone()[0] == 0
