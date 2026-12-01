"""The prep plumbing lives in ``findajob.actions`` (#1401, Task 1).

The board's private names are aliases bound to the same objects, so a test or
a sibling route that imports them from ``board_actions`` keeps working. The two
read-only helpers (``prep_is_running``, ``undo_apply_open``) answer the gates
that the board and the job page share.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from findajob import actions
from findajob.web.routes import board_actions
from tests.conftest import init_test_db


@pytest.fixture()
def db(tmp_path: Path) -> sqlite3.Connection:
    path = tmp_path / "pipeline.db"
    init_test_db(path)
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    yield conn
    conn.close()


def _insert_job(db: sqlite3.Connection, job_id: str, stage: str) -> None:
    db.execute(
        "INSERT INTO jobs (id, fingerprint, url, title, company, source, stage, relevance_score) "
        "VALUES (?, ?, 'https://example.com/job', 'Senior Ops', 'Acme Corp', 'test', ?, 8)",
        (job_id, f"fp_{job_id}", stage),
    )
    db.commit()


@pytest.mark.parametrize(
    ("board_name", "actions_name"),
    [
        ("_claim_prep_slot", "claim_prep_slot"),
        ("MAX_CONCURRENT_PREPS", "MAX_CONCURRENT_PREPS"),
        ("_prep_in_flight", "_prep_in_flight"),
        ("_launch_prep_subprocess", "_launch_prep_subprocess"),
        ("_launch_interview_prep_subprocess", "_launch_interview_prep_subprocess"),
        ("_transition_stage", "_transition_stage"),
        ("_move_folder_to_applied", "_move_folder_to_applied"),
        ("_execute_regenerate", "_execute_regenerate"),
    ],
)
def test_board_alias_is_the_actions_object(board_name: str, actions_name: str) -> None:
    assert getattr(board_actions, board_name) is getattr(actions, actions_name)


def test_prep_is_running_true_for_prep_in_progress(db: sqlite3.Connection) -> None:
    _insert_job(db, "j1", "prep_in_progress")
    assert actions.prep_is_running(db, "j1", "prep_in_progress") is True


def test_prep_is_running_true_for_briefing_ready_with_running_phase_b(db: sqlite3.Connection) -> None:
    _insert_job(db, "j2", "briefing_ready")
    db.execute("INSERT INTO background_tasks (job_id, kind, status) VALUES ('j2', 'prep_phase_b', 'running')")
    db.commit()
    assert actions.prep_is_running(db, "j2", "briefing_ready") is True


def test_prep_is_running_false_when_nothing_runs(db: sqlite3.Connection) -> None:
    _insert_job(db, "j3", "briefing_ready")
    db.execute("INSERT INTO background_tasks (job_id, kind, status) VALUES ('j3', 'prep_phase_b', 'failed')")
    # An interview_prep run is not a prep run.
    db.execute("INSERT INTO background_tasks (job_id, kind, status) VALUES ('j3', 'interview_prep', 'running')")
    db.commit()
    assert actions.prep_is_running(db, "j3", "briefing_ready") is False
    assert actions.prep_is_running(db, "nobody", "scored") is False


def _seed_applied_audit(db: sqlite3.Connection, job_id: str, age_seconds: int) -> None:
    db.execute(
        "INSERT INTO audit_log (job_id, field_changed, old_value, new_value, changed_at) "
        "VALUES (?, 'stage', 'briefing_ready', 'applied', datetime('now', ?))",
        (job_id, f"-{age_seconds} seconds"),
    )
    db.commit()


def test_undo_apply_open_true_for_a_fresh_apply(db: sqlite3.Connection) -> None:
    _insert_job(db, "j4", "applied")
    _seed_applied_audit(db, "j4", 10)
    assert actions.undo_apply_open(db, "j4") is True


def test_undo_apply_open_false_after_the_window(db: sqlite3.Connection) -> None:
    _insert_job(db, "j5", "applied")
    _seed_applied_audit(db, "j5", 40)
    assert actions.undo_apply_open(db, "j5") is False


def test_undo_apply_open_false_with_no_audit_row(db: sqlite3.Connection) -> None:
    _insert_job(db, "j6", "applied")
    assert actions.undo_apply_open(db, "j6") is False
