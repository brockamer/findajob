"""Archived jobs leave the reminders, the daily stats, the health backlog and the waitlist nudge (#1465).

A job with ``archived_at`` set keeps its stage but is not waiting for the user, so the "waiting"
counts skip it. The history counts (submitted, passed on, said no, total) keep it.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from findajob.notifications import apply_reminder, daily_stats, health_check
from tests.conftest import init_test_db

ARCHIVED_AT = "2026-03-11T10:00:00+00:00"


@pytest.fixture
def db_path(tmp_path: Path) -> Path:
    path = tmp_path / "pipeline.db"
    init_test_db(path)
    return path


def _add(
    db_path: Path,
    job_id: str,
    stage: str,
    *,
    score: int | None = 8,
    archived: bool = False,
    apply_flag: int = 0,
    company: str | None = None,
) -> None:
    conn = sqlite3.connect(db_path)
    try:
        conn.execute(
            "INSERT INTO jobs (id, fingerprint, url, title, company, source, relevance_score, stage, apply_flag, "
            "archived_at, created_at, updated_at) "
            "VALUES (?, ?, ?, 'Coordinator', ?, 'test', ?, ?, ?, ?, ?, ?)",
            (
                job_id,
                f"fp-{job_id}",
                f"https://example.test/{job_id}",
                company or f"Co {job_id}",
                score,
                stage,
                apply_flag,
                ARCHIVED_AT if archived else None,
                "2099-01-01T00:00:00+00:00",
                "2099-01-01T00:00:00+00:00",
            ),
        )
        conn.commit()
    finally:
        conn.close()


def _connect(db_path: Path):
    def connect() -> sqlite3.Connection:
        conn = sqlite3.connect(db_path)
        conn.row_factory = sqlite3.Row
        return conn

    return connect


def _run(module, command: str, monkeypatch: pytest.MonkeyPatch, db_path: Path) -> str:
    sent: list[str] = []
    monkeypatch.setattr(module, "db_connect", _connect(db_path))
    monkeypatch.setattr(module, "send", lambda title, body, **kw: sent.append(body))
    getattr(module, command)()
    assert sent
    return sent[0]


def test_the_apply_reminder_counts_only_jobs_that_are_not_archived(db_path: Path, monkeypatch) -> None:
    for stage, score in (
        ("scored", 8),
        ("materials_drafted", 8),
        ("manual_review", None),
        ("waitlisted", 8),
        ("applied", 8),
    ):
        _add(db_path, f"live-{stage}", stage, score=score)
        _add(db_path, f"arch-{stage}", stage, score=score, archived=True)

    body = _run(apply_reminder, "cmd_apply_reminder", monkeypatch, db_path)

    # One live row each. The manual_review row has no score, so it is a check card but not a strong match.
    assert "1 strong match waiting" in body
    assert "1 application ready to send" in body
    assert "1 job for you to check" in body
    assert "Set aside for later: 1" in body
    assert "Applications submitted to date: 2" in body  # history keeps the archived application


def test_the_daily_stats_skip_archived_jobs_in_the_waiting_counts_and_keep_the_history(
    db_path: Path, monkeypatch
) -> None:
    _add(db_path, "live-s", "scored")
    _add(db_path, "arch-s", "scored", archived=True)
    _add(db_path, "live-d", "materials_drafted")
    _add(db_path, "arch-d", "materials_drafted", archived=True)
    _add(db_path, "live-f", "scored", apply_flag=1, score=6)
    _add(db_path, "arch-f", "scored", apply_flag=1, score=6, archived=True)
    _add(db_path, "arch-a", "applied", archived=True)
    _add(db_path, "arch-r", "rejected", archived=True)
    _add(db_path, "arch-n", "not_selected", archived=True)

    body = _run(daily_stats, "cmd_daily_stats", monkeypatch, db_path)

    # The queue is the live scored 8 plus the live drafted row; the archived twins are not in it.
    assert "2 strong matches waiting for you" in body
    assert "1 job you've flagged but haven't started yet" in body
    assert "1 application ready to send" in body
    assert "1 application submitted overall" in body
    assert "1 job you've passed on" in body
    assert "1 application where the company said no" in body
    assert "9 jobs tracked in total" in body


def _health_body(db_path: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> str:
    (tmp_path / "companies").mkdir(exist_ok=True)
    monkeypatch.setattr(health_check, "recent_log_events", lambda hours=25: [])
    monkeypatch.setattr(health_check, "BASE", str(tmp_path))
    monkeypatch.setattr(health_check, "db_connect", _connect(db_path))
    sent: list[str] = []
    monkeypatch.setattr(health_check, "send", lambda title, body, **kw: sent.append(body))
    health_check.cmd_health_check()
    assert sent
    return sent[0]


def test_an_archived_review_backlog_raises_no_warning(db_path: Path, monkeypatch, tmp_path: Path) -> None:
    for i in range(health_check.REVIEW_BACKLOG_WARN + 1):
        _add(db_path, f"arch-{i}", "manual_review", score=5, archived=True)
    assert "real-flag jobs" not in _health_body(db_path, monkeypatch, tmp_path)


def test_a_live_review_backlog_still_raises_the_warning(db_path: Path, monkeypatch, tmp_path: Path) -> None:
    """The control: the same rows, not archived, are over the threshold."""
    for i in range(health_check.REVIEW_BACKLOG_WARN + 1):
        _add(db_path, f"live-{i}", "manual_review", score=5)
    assert "real-flag jobs" in _health_body(db_path, monkeypatch, tmp_path)


def test_an_archived_target_company_low_score_is_not_listed(db_path: Path, monkeypatch, tmp_path: Path) -> None:
    from findajob import config_loader

    monkeypatch.setattr(config_loader, "is_company_of_interest", lambda company: True)
    _add(db_path, "arch-low", "scored", score=4, archived=True, company="Archived Target Co")
    _add(db_path, "live-low", "scored", score=4, company="Live Target Co")
    body = _health_body(db_path, monkeypatch, tmp_path)
    assert "REVIEW: 1 target-company job(s)" in body
    assert "Live Target Co" in body
    assert "Archived Target Co" not in body


def test_an_archived_null_score_review_row_still_counts_as_a_scorer_failure(
    db_path: Path, monkeypatch, tmp_path: Path
) -> None:
    _add(db_path, "arch-null", "manual_review", score=None, archived=True)
    assert "1 null-score jobs in manual_review" in _health_body(db_path, monkeypatch, tmp_path)


def _queue(db_path: Path, job_id: str, hold: str | None = None) -> None:
    conn = sqlite3.connect(db_path)
    try:
        conn.execute("INSERT INTO prep_queue (job_id, action, hold_reason) VALUES (?, 'research', ?)", (job_id, hold))
        conn.commit()
    finally:
        conn.close()


@pytest.mark.parametrize("hold", [None, "budget"], ids=["in-line", "held"])
def test_the_apply_reminder_leaves_queued_jobs_out_of_the_waiting_counts(
    db_path: Path, monkeypatch, hold: str | None
) -> None:
    """A waiting job (#1523) has no Research it or Pass to do, and its drafts may be about to be redone."""
    for stage, score in (("scored", 8), ("materials_drafted", 8), ("manual_review", None)):
        _add(db_path, f"live-{stage}", stage, score=score)
        _add(db_path, f"queued-{stage}", stage, score=score)
        _queue(db_path, f"queued-{stage}", hold)

    body = _run(apply_reminder, "cmd_apply_reminder", monkeypatch, db_path)

    assert "1 strong match waiting" in body
    assert "1 application ready to send" in body
    assert "1 job for you to check" in body


def test_the_daily_stats_leave_queued_jobs_out_of_the_waiting_counts(db_path: Path, monkeypatch) -> None:
    _add(db_path, "live-s", "scored")
    _add(db_path, "queued-s", "scored", apply_flag=1)
    _add(db_path, "live-d", "materials_drafted")
    _add(db_path, "queued-d", "materials_drafted")
    _add(db_path, "queued-r", "rejected")
    for job_id in ("queued-s", "queued-d", "queued-r"):
        _queue(db_path, job_id)

    body = _run(daily_stats, "cmd_daily_stats", monkeypatch, db_path)

    assert "1 strong match waiting for you" not in body  # one scored and one drafted are live
    assert "2 strong matches waiting for you" in body
    assert "0 jobs you've flagged but haven't started yet" in body
    assert "1 application ready to send" in body
    assert "1 job you've passed on" in body  # history
    assert "5 jobs tracked in total" in body
