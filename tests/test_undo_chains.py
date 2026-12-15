"""Chained undos unwind the stage history instead of looping (#1481, #1362).

Every undo restores the stage the job held before it *first* entered its current
stage in its current run. A row written by an earlier undo is a step back, not a
new entry, so a chain of undos walks back one step at a time.

The tests run the gate functions the board, the job page and the materials page
call, on a migrated database.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from findajob import actions, audit
from tests.conftest import init_test_db


@pytest.fixture()
def root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(audit, "LOG_PATH", str(tmp_path / "events.jsonl"))
    monkeypatch.setattr(actions, "BASE", str(tmp_path))

    class _FakePopen:
        pid = 99999

        def __init__(self, *_a, **_kw):
            pass

    monkeypatch.setattr(actions.subprocess, "Popen", _FakePopen)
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


def _job(db: sqlite3.Connection, stage: str, *, folder: Path | None = None) -> str:
    db.execute(
        "INSERT INTO jobs (id, fingerprint, url, title, company, source, stage, prep_folder_path, relevance_score) "
        "VALUES ('id_fp', 'fp', 'https://x.test', 'Sr Ops', 'Acme', 'test', ?, ?, 7)",
        (stage, str(folder) if folder is not None else None),
    )
    db.commit()
    return "id_fp"


def _history(db: sqlite3.Connection, job_id: str, stages: list[str], *, oldest_age: int = 3600) -> None:
    """Seed one stage row per step, oldest first, each a minute apart."""
    for i, (old, new) in enumerate(zip(stages, stages[1:], strict=False)):
        db.execute(
            "INSERT INTO audit_log (job_id, field_changed, old_value, new_value, changed_at) "
            "VALUES (?, 'stage', ?, ?, datetime('now', ?))",
            (job_id, old, new, f"-{oldest_age - 60 * i} seconds"),
        )
    db.commit()


def _stage(db: sqlite3.Connection) -> str:
    return db.execute("SELECT stage FROM jobs WHERE id='id_fp'").fetchone()[0]


# ── the chains in the issue ──────────────────────────────────────────────────


def test_un_withdraw_then_un_interview_ends_at_applied(db: sqlite3.Connection) -> None:
    job_id = _job(db, "withdrawn")
    _history(db, job_id, ["materials_drafted", "applied", "interview", "withdrawn"])

    assert actions.request_un_withdraw(db, "fp").stage == "interview"
    assert actions.request_un_interview(db, "fp").stage == "applied"
    assert _stage(db) == "applied"


def test_un_not_selected_then_un_interview_ends_at_applied(db: sqlite3.Connection) -> None:
    job_id = _job(db, "not_selected")
    _history(db, job_id, ["materials_drafted", "applied", "interview", "not_selected"])

    assert actions.request_un_not_selected(db, "fp").stage == "interview"
    assert actions.request_un_interview(db, "fp").stage == "applied"
    assert _stage(db) == "applied"


def test_promote_from_fallback_then_un_interview_ends_at_applied(db: sqlite3.Connection) -> None:
    job_id = _job(db, "withdrawn_fallback")
    _history(db, job_id, ["materials_drafted", "applied", "interview", "withdrawn_fallback"])

    assert actions.request_promote_from_fallback(db, "fp").stage == "interview"
    assert actions.request_un_interview(db, "fp").stage == "applied"
    assert _stage(db) == "applied"


def test_promote_from_fallback_after_mark_as_fallback_skips_withdrawn_then_unwinds(db: sqlite3.Connection) -> None:
    job_id = _job(db, "withdrawn_fallback")
    _history(db, job_id, ["materials_drafted", "applied", "interview", "withdrawn", "withdrawn_fallback"])

    assert actions.request_promote_from_fallback(db, "fp").stage == "interview"
    assert actions.request_un_interview(db, "fp").stage == "applied"


# ── histories that are already looping in a live database ──────────────────────


def test_a_job_that_already_looped_unwinds_on_the_next_undo(db: sqlite3.Connection) -> None:
    """Rows the old lookup wrote: withdrawn → interview → withdrawn → interview."""
    job_id = _job(db, "interview")
    _history(
        db,
        job_id,
        ["materials_drafted", "applied", "interview", "withdrawn", "interview", "withdrawn", "interview"],
    )

    assert actions.request_un_interview(db, "fp").stage == "applied"


# ── re-entry and plain histories keep today's answer ─────────────────────────


def test_plain_un_interview_restores_applied(db: sqlite3.Connection) -> None:
    job_id = _job(db, "interview")
    _history(db, job_id, ["materials_drafted", "applied", "interview"])

    assert actions.request_un_interview(db, "fp").stage == "applied"


def test_interview_reached_again_after_an_undo_restores_the_stage_before_it(db: sqlite3.Connection) -> None:
    job_id = _job(db, "interview")
    _history(db, job_id, ["materials_drafted", "applied", "interview", "applied", "interview"])

    assert actions.request_un_interview(db, "fp").stage == "applied"


def test_un_interview_from_response_received(db: sqlite3.Connection) -> None:
    job_id = _job(db, "interview")
    _history(db, job_id, ["applied", "response_received", "interview"])

    assert actions.request_un_interview(db, "fp").stage == "response_received"


def test_no_history_falls_back_to_applied(db: sqlite3.Connection) -> None:
    _job(db, "interview")

    assert actions.request_un_interview(db, "fp").stage == "applied"


def test_a_broken_chain_still_answers(db: sqlite3.Connection) -> None:
    """A row whose old value does not match the stage before it (a data fix, a lost row)."""
    job_id = _job(db, "withdrawn")
    _history(db, job_id, ["materials_drafted", "applied"], oldest_age=3600)
    _history(db, job_id, ["interview", "withdrawn"], oldest_age=1800)

    assert actions.request_un_withdraw(db, "fp").stage == "interview"
    assert actions.request_un_interview(db, "fp").stage == "applied"


def test_a_history_whose_first_row_has_no_old_value(db: sqlite3.Connection) -> None:
    job_id = _job(db, "interview")
    db.execute(
        "INSERT INTO audit_log (job_id, field_changed, old_value, new_value, changed_at) "
        "VALUES (?, 'stage', NULL, 'applied', datetime('now', '-3600 seconds'))",
        (job_id,),
    )
    db.commit()
    _history(db, job_id, ["applied", "interview"], oldest_age=1800)

    assert actions.request_un_interview(db, "fp").stage == "applied"


# ── Undo Applied: the 30-second window and the sent-materials snapshots ──────


def test_un_interview_back_to_applied_does_not_reopen_the_undo_apply_window(db: sqlite3.Connection, root: Path) -> None:
    """The window keys on the row that entered applied, not on the row an undo wrote."""
    folder = root / "companies" / "_applied" / "Acme_Sr_Ops_2026-05-13_120000"
    folder.mkdir(parents=True)
    snapshot = folder / "Resume.applied-2026-05-13.md"
    snapshot.write_text("sent")
    job_id = _job(db, "interview", folder=folder)
    _history(db, job_id, ["materials_drafted", "applied", "interview"])

    assert actions.request_un_interview(db, "fp").stage == "applied"
    assert actions.undo_apply_open(db, job_id) is False
    assert actions.request_un_apply(db, "fp").outcome == "undo_expired"

    assert _stage(db) == "applied"
    assert snapshot.read_text() == "sent"
    assert folder.is_dir()


def test_undo_apply_window_is_open_right_after_apply(db: sqlite3.Connection) -> None:
    job_id = _job(db, "applied")
    _history(db, job_id, ["materials_drafted", "applied"], oldest_age=5)

    assert actions.undo_apply_open(db, job_id) is True


def test_undo_apply_window_is_open_after_apply_un_apply_apply(db: sqlite3.Connection) -> None:
    job_id = _job(db, "applied")
    db.executemany(
        "INSERT INTO audit_log (job_id, field_changed, old_value, new_value, changed_at) "
        "VALUES (?, 'stage', ?, ?, datetime('now', ?))",
        [
            (job_id, "materials_drafted", "applied", "-20 seconds"),
            (job_id, "applied", "materials_drafted", "-15 seconds"),
            (job_id, "materials_drafted", "applied", "-5 seconds"),
        ],
    )
    db.commit()

    assert actions.undo_apply_open(db, job_id) is True
    assert actions.request_un_apply(db, "fp").stage == "materials_drafted"


def test_undo_apply_window_is_closed_after_40_seconds(db: sqlite3.Connection) -> None:
    job_id = _job(db, "applied")
    _history(db, job_id, ["materials_drafted", "applied"], oldest_age=40)

    assert actions.undo_apply_open(db, job_id) is False


def test_un_apply_restores_the_stage_before_the_entry_into_applied(db: sqlite3.Connection) -> None:
    job_id = _job(db, "applied")
    _history(db, job_id, ["scored", "briefing_ready"], oldest_age=600)
    _history(db, job_id, ["briefing_ready", "applied"], oldest_age=10)

    assert actions.request_un_apply(db, "fp").stage == "briefing_ready"


def test_un_interview_after_a_click_on_interview_from_offer_returns_to_offer(db: sqlite3.Connection) -> None:
    """offer → interview is a new interview, not an undo: Offer has no Undo."""
    job_id = _job(db, "interview")
    _history(db, job_id, ["applied", "interview", "offer", "interview"])

    assert actions.request_un_interview(db, "fp").stage == "offer"


def test_a_prep_reset_keeps_the_stage_before_apply(db: sqlite3.Connection) -> None:
    job_id = _job(db, "applied")
    _history(db, job_id, ["scored", "prep_in_progress", "scored", "prep_in_progress", "briefing_ready"], oldest_age=600)
    _history(db, job_id, ["briefing_ready", "applied"], oldest_age=5)

    assert actions.undo_apply_open(db, job_id) is True
    assert actions.request_un_apply(db, "fp").stage == "briefing_ready"
