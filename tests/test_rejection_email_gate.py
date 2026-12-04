"""``actions.request_record_rejection_email``: the gate behind the rejection-email confirm and reattribute (#1406).

Runs the function directly on a migrated database, so a refusal that leaked a write (a stage
change, an audit row, a suggestion update, a marker file) shows up here and not only through a route.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from findajob import actions, audit
from tests.conftest import init_test_db


@pytest.fixture()
def popen_calls(monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
    calls: list[list[str]] = []

    class _FakePopen:
        pid = 99999

        def __init__(self, args, **_kw):
            calls.append(args)

    monkeypatch.setattr(actions.subprocess, "Popen", _FakePopen)
    return calls


@pytest.fixture()
def root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, popen_calls) -> Path:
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


def _job(
    db: sqlite3.Connection,
    job_id: str,
    *,
    stage: str = "applied",
    company: str = "Lakeside Supply",
    title: str = "Operations Coordinator",
    synthetic: int = 0,
    folder: Path | None = None,
) -> str:
    if folder is not None:
        folder.mkdir(parents=True, exist_ok=True)
    db.execute(
        "INSERT INTO jobs (id, fingerprint, url, title, company, source, stage, prep_folder_path, synthetic) "
        "VALUES (?, ?, ?, ?, ?, 'test', ?, ?, ?)",
        (
            job_id,
            f"fp-{job_id}",
            f"https://example.org/{job_id}",
            title,
            company,
            stage,
            str(folder) if folder is not None else None,
            synthetic,
        ),
    )
    db.commit()
    return job_id


def _suggestion(
    db: sqlite3.Connection,
    *,
    suggestion_id: int = 1,
    matched_job_id: str | None = "job-1",
    user_action: str = "pending",
    reason: str = "Company passed",
) -> int:
    db.execute(
        "INSERT INTO rejection_suggestions (id, gmail_message_id, received_at, sender, subject, body_excerpt, "
        "extracted_company, extracted_role, matched_job_id, match_status, confidence, suggested_reason, user_action) "
        "VALUES (?, ?, '2026-05-09T10:00:00+00:00', 'jobs@example.org', 'Your application', 'Not moving forward.', "
        "'Lakeside Supply', 'Operations Coordinator', ?, ?, 'high', ?, ?)",
        (
            suggestion_id,
            f"msg-{suggestion_id}",
            matched_job_id,
            "matched" if matched_job_id else "unmatched",
            reason,
            user_action,
        ),
    )
    db.commit()
    return suggestion_id


def _stage(db: sqlite3.Connection, job_id: str) -> str:
    return db.execute("SELECT stage FROM jobs WHERE id=?", (job_id,)).fetchone()[0]


def _action(db: sqlite3.Connection, suggestion_id: int = 1) -> sqlite3.Row:
    return db.execute(
        "SELECT user_action, user_action_at, user_chose_job_id FROM rejection_suggestions WHERE id=?",
        (suggestion_id,),
    ).fetchone()


def _audit_rows(db: sqlite3.Connection, job_id: str) -> list[sqlite3.Row]:
    return db.execute("SELECT changed_by FROM audit_log WHERE job_id=? ORDER BY id", (job_id,)).fetchall()


def _events(root: Path) -> list[dict]:
    path = root / "events.jsonl"
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


def _untouched(db: sqlite3.Connection, job_id: str, stage: str, suggestion_id: int = 1) -> None:
    """A refusal changed nothing: same stage, no audit row, suggestion still pending."""
    assert _stage(db, job_id) == stage
    assert _audit_rows(db, job_id) == []
    row = _action(db, suggestion_id)
    assert row["user_action"] == "pending"
    assert row["user_action_at"] is None
    assert row["user_chose_job_id"] is None


# ── the gate order ───────────────────────────────────────────────────────────


def test_missing_suggestion_is_not_found_source(db):
    result = actions.request_record_rejection_email(db, 99, job_id=None)
    assert (result.outcome, result.missing) == ("not_found", "source")


def test_missing_suggestion_wins_over_a_bad_target(db):
    result = actions.request_record_rejection_email(db, 99, job_id="nope")
    assert (result.outcome, result.missing) == ("not_found", "source")


@pytest.mark.parametrize("answered", ["confirmed", "dismissed", "reassigned"])
def test_answered_suggestion_is_already_and_changes_nothing(db, answered):
    _job(db, "job-1")
    _suggestion(db, user_action=answered)
    result = actions.request_record_rejection_email(db, 1, job_id=None)
    assert result.outcome == "already"
    assert _stage(db, "job-1") == "applied"
    assert _audit_rows(db, "job-1") == []


def test_answered_suggestion_wins_over_a_missing_target(db):
    _suggestion(db, matched_job_id=None, user_action="dismissed")
    assert actions.request_record_rejection_email(db, 1, job_id="nope").outcome == "already"


def test_confirm_with_no_matched_job_is_bad_target(db):
    _suggestion(db, matched_job_id=None)
    assert actions.request_record_rejection_email(db, 1, job_id=None).outcome == "bad_target"
    row = _action(db)
    assert row["user_action"] == "pending"


def test_blank_picked_job_is_bad_target_not_a_confirm(db):
    _job(db, "job-1")
    _suggestion(db, matched_job_id="job-1")
    assert actions.request_record_rejection_email(db, 1, job_id="").outcome == "bad_target"
    _untouched(db, "job-1", "applied")


def test_confirm_with_a_matched_job_that_is_gone_is_not_found_target(db):
    _suggestion(db, matched_job_id="gone")
    result = actions.request_record_rejection_email(db, 1, job_id=None)
    assert (result.outcome, result.missing) == ("not_found", "target")


def test_picked_job_that_is_gone_is_not_found_target(db):
    _job(db, "job-1")
    _suggestion(db, matched_job_id="job-1")
    result = actions.request_record_rejection_email(db, 1, job_id="gone")
    assert (result.outcome, result.missing) == ("not_found", "target")
    _untouched(db, "job-1", "applied")


@pytest.mark.parametrize("stage", ["applied", "interview", "offer"])
def test_synthetic_target_is_bad_target_whatever_its_stage(db, stage):
    _job(db, "job-1", stage=stage, synthetic=1)
    _suggestion(db, matched_job_id="job-1")
    assert actions.request_record_rejection_email(db, 1, job_id=None).outcome == "bad_target"
    _untouched(db, "job-1", stage)


def test_synthetic_target_picked_by_hand_is_bad_target(db):
    """A direct POST can name a job the dropdown never offers."""
    _job(db, "job-real")
    _job(db, "job-outreach", synthetic=1)
    _suggestion(db, matched_job_id="job-real")
    assert actions.request_record_rejection_email(db, 1, job_id="job-outreach").outcome == "bad_target"
    _untouched(db, "job-outreach", "applied")
    assert _stage(db, "job-real") == "applied"


def test_synthetic_check_comes_before_the_stage_check(db):
    _job(db, "job-1", stage="scored", synthetic=1)
    _suggestion(db, matched_job_id="job-1")
    assert actions.request_record_rejection_email(db, 1, job_id=None).outcome == "bad_target"


@pytest.mark.parametrize("stage", ["scored", "rejected", "not_selected", "withdrawn", "waitlisted", "briefing_ready"])
def test_stage_outside_the_post_application_window_is_wrong_stage(db, stage):
    _job(db, "job-1", stage=stage)
    _suggestion(db, matched_job_id="job-1")
    result = actions.request_record_rejection_email(db, 1, job_id=None)
    assert (result.outcome, result.stage) == ("wrong_stage", stage)
    _untouched(db, "job-1", stage)


# ── the transition ───────────────────────────────────────────────────────────


@pytest.mark.parametrize("stage", ["applied", "interview", "offer"])
def test_confirm_marks_the_matched_job_not_selected(db, stage):
    _job(db, "job-1", stage=stage)
    _suggestion(db, matched_job_id="job-1", reason="Position filled")
    result = actions.request_record_rejection_email(db, 1, job_id=None)
    assert (result.outcome, result.stage) == ("done", "not_selected")
    job = db.execute("SELECT stage, reject_reason FROM jobs WHERE id='job-1'").fetchone()
    assert (job["stage"], job["reject_reason"]) == ("not_selected", "Position filled")
    row = _action(db)
    assert row["user_action"] == "confirmed"
    assert row["user_action_at"] is not None
    assert row["user_chose_job_id"] is None


def test_reattribute_marks_the_picked_job_and_not_the_matched_one(db):
    _job(db, "job-original")
    _job(db, "job-correct", company="Riverbend Goods", title="Office Manager")
    _suggestion(db, matched_job_id="job-original")
    result = actions.request_record_rejection_email(db, 1, job_id="job-correct")
    assert result.outcome == "done"
    assert _stage(db, "job-correct") == "not_selected"
    assert _stage(db, "job-original") == "applied"
    row = _action(db)
    assert (row["user_action"], row["user_chose_job_id"]) == ("reassigned", "job-correct")


def test_reattribute_works_for_a_suggestion_with_no_match(db):
    _job(db, "job-correct")
    _suggestion(db, matched_job_id=None)
    assert actions.request_record_rejection_email(db, 1, job_id="job-correct").outcome == "done"
    assert _stage(db, "job-correct") == "not_selected"


def test_audit_rows_carry_the_detector_tag(db):
    _job(db, "job-1")
    _suggestion(db, matched_job_id="job-1")
    actions.request_record_rejection_email(db, 1, job_id=None)
    rows = _audit_rows(db, "job-1")
    assert len(rows) == 2
    assert {r["changed_by"] for r in rows} == {"gmail_rejection_detector"}


def test_a_second_call_is_already_and_adds_no_audit_rows(db):
    _job(db, "job-1")
    _suggestion(db, matched_job_id="job-1")
    assert actions.request_record_rejection_email(db, 1, job_id=None).outcome == "done"
    assert actions.request_record_rejection_email(db, 1, job_id=None).outcome == "already"
    assert len(_audit_rows(db, "job-1")) == 2


def test_a_company_rejection_writes_no_feedback_row(db):
    _job(db, "job-1")
    _suggestion(db, matched_job_id="job-1")
    actions.request_record_rejection_email(db, 1, job_id=None)
    assert db.execute("SELECT COUNT(*) FROM feedback_log").fetchone()[0] == 0


def test_no_waitlist_resurface_notice(db, root, popen_calls):
    _job(db, "job-1", company="Lakeside Supply")
    _job(db, "job-wait", stage="waitlisted", company="Lakeside Supply", title="Office Manager")
    _suggestion(db, matched_job_id="job-1")
    assert actions.request_record_rejection_email(db, 1, job_id=None).outcome == "done"
    assert popen_calls == []
    assert "waitlist_resurface" not in {e["event"] for e in _events(root)}


def test_the_marker_file_is_written_after_the_commit(db, tmp_path):
    folder = tmp_path / "companies" / "_applied" / "lakeside"
    _job(db, "job-1", folder=folder)
    _suggestion(db, matched_job_id="job-1", reason="Company passed")
    actions.request_record_rejection_email(db, 1, job_id=None)
    assert [p.name for p in folder.glob("NOT_SELECTED_*")] != []


def test_a_refusal_writes_no_marker_file(db, tmp_path):
    folder = tmp_path / "companies" / "_applied" / "lakeside"
    _job(db, "job-1", stage="scored", folder=folder)
    _suggestion(db, matched_job_id="job-1")
    actions.request_record_rejection_email(db, 1, job_id=None)
    assert list(folder.glob("NOT_SELECTED_*")) == []


def test_log_events_keep_today_names(db, root):
    _job(db, "job-a")
    _job(db, "job-b")
    _suggestion(db, suggestion_id=1, matched_job_id="job-a")
    _suggestion(db, suggestion_id=2, matched_job_id="job-a")
    actions.request_record_rejection_email(db, 1, job_id=None)
    actions.request_record_rejection_email(db, 2, job_id="job-b")
    by_name = {e["event"]: e for e in _events(root) if e["event"].startswith("rejection_suggestion_")}
    assert by_name["rejection_suggestion_confirmed"]["job_id"] == "job-a"
    assert by_name["rejection_suggestion_reassigned"]["operator_chose_job_id"] == "job-b"
    assert by_name["rejection_suggestion_reassigned"]["original_matched_job_id"] == "job-a"


# ── one commit ───────────────────────────────────────────────────────────────


class _FailingSuggestionUpdate:
    """A connection whose suggestion UPDATE raises; every other call goes to the real one."""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn

    def execute(self, sql, *args):
        if "UPDATE rejection_suggestions" in sql:
            raise sqlite3.OperationalError("boom")
        return self._conn.execute(sql, *args)

    def __getattr__(self, name):
        return getattr(self._conn, name)


@pytest.mark.parametrize("job_id", [None, "job-2"])
def test_a_failed_suggestion_update_rolls_the_job_back(db, tmp_path, job_id):
    folder = tmp_path / "companies" / "_applied" / "lakeside"
    _job(db, "job-1", folder=folder)
    _job(db, "job-2")
    _suggestion(db, matched_job_id="job-1")
    target = "job-1" if job_id is None else job_id

    with pytest.raises(sqlite3.OperationalError):
        actions.request_record_rejection_email(_FailingSuggestionUpdate(db), 1, job_id=job_id)

    assert _stage(db, target) == "applied"
    assert _audit_rows(db, target) == []
    assert _action(db)["user_action"] == "pending"
    assert list(folder.glob("NOT_SELECTED_*")) == []


def test_a_suggestion_answered_meanwhile_rolls_the_job_back(db, root, monkeypatch):
    """The pending check passed, then another request answered the suggestion before the write."""
    _job(db, "job-1")
    _suggestion(db, matched_job_id="job-1")
    real = actions.handle_not_selected

    def _other_request_dismisses_first(conn, job, reason, **kw):
        other = sqlite3.connect(root / "pipeline.db")
        other.execute("UPDATE rejection_suggestions SET user_action='dismissed' WHERE id=1")
        other.commit()
        other.close()
        return real(conn, job, reason, **kw)

    monkeypatch.setattr(actions, "handle_not_selected", _other_request_dismisses_first)
    assert actions.request_record_rejection_email(db, 1, job_id=None).outcome == "already"
    assert _stage(db, "job-1") == "applied"
    assert _audit_rows(db, "job-1") == []
    assert _action(db)["user_action"] == "dismissed"
