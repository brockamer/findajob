"""findajob.calibration.decided_jobs and score_check: the in-instance reader (#1339)."""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime, timedelta

import pytest

from findajob.calibration import decided_jobs, score_check
from tests.conftest import init_test_db

NOW = datetime(2026, 11, 29, 12, 0, tzinfo=UTC)


@pytest.fixture
def conn(tmp_path):
    db = tmp_path / "pipeline.db"
    init_test_db(db)
    c = sqlite3.connect(db)
    yield c
    c.close()


def _job(conn, jid, stage, title="Widget Program Lead", company="Acme", **cols):
    values = {
        "id": jid,
        "fingerprint": f"fp-{jid}",
        "url": f"https://example.com/{jid}",
        "title": title,
        "company": company,
        "source": "manual",
        "stage": stage,
    }
    values.update(cols)
    names = ", ".join(values)
    marks = ", ".join("?" for _ in values)
    conn.execute(f"INSERT INTO jobs ({names}) VALUES ({marks})", list(values.values()))
    conn.commit()


def _stage(conn, jid, old, new, at, by="system"):
    conn.execute(
        "INSERT INTO audit_log (job_id, field_changed, old_value, new_value, changed_at, changed_by) "
        "VALUES (?, 'stage', ?, ?, ?, ?)",
        (jid, old, new, at, by),
    )
    conn.commit()


def _ago(days, seconds=0):
    """A naive UTC timestamp string ``days`` days (less ``seconds``) before NOW."""
    return (NOW - timedelta(days=days, seconds=-seconds)).strftime("%Y-%m-%d %H:%M:%S")


def _decided(conn, **kw):
    return [(d.job_id, d.outcome) for d in decided_jobs(conn, now=NOW, **kw).decided]


def _waiting(conn):
    return list(decided_jobs(conn, now=NOW).waiting)


def test_interview_is_decided_interview(conn):
    _job(conn, "j1", "interview")
    _stage(conn, "j1", "applied", "interview", _ago(20))
    assert _decided(conn) == [("j1", "interview")]
    assert _waiting(conn) == []


def test_offer_from_applied_is_decided_offer(conn):
    _job(conn, "j1", "offer", relevance_score=9)
    _stage(conn, "j1", "applied", "offer", _ago(20))
    assert _decided(conn) == [("j1", "offer")]
    rel = score_check(conn, now=NOW).relevance
    assert rel.jobs == 1
    assert rel.interviews == 1
    assert rel.offers == 1


def test_rejection_after_interview_counts_as_interview(conn):
    _job(conn, "j1", "not_selected")
    _stage(conn, "j1", "applied", "interview", _ago(20))
    _stage(conn, "j1", "interview", "not_selected", _ago(10))
    assert _decided(conn) == [("j1", "interview")]


def test_rejection_before_interview_is_no_interview(conn):
    _job(conn, "j1", "not_selected")
    _stage(conn, "j1", "applied", "not_selected", _ago(10))
    assert _decided(conn) == [("j1", "no_interview")]


def test_thirty_days_without_reply_is_no_interview(conn):
    _job(conn, "j1", "applied")
    _stage(conn, "j1", "materials_drafted", "applied", _ago(30))
    _job(conn, "j2", "applied")
    _stage(conn, "j2", "materials_drafted", "applied", _ago(30, seconds=1))  # 29 d 23 h 59 m 59 s ago
    assert _decided(conn) == [("j1", "no_interview")]
    assert _waiting(conn) == ["j2"]


def test_in_flight_counts_only_as_waiting(conn):
    _job(conn, "j1", "applied", relevance_score=8)
    _stage(conn, "j1", "materials_drafted", "applied", _ago(10))
    assert _decided(conn) == []
    assert _waiting(conn) == ["j1"]
    check = score_check(conn, now=NOW)
    assert check.relevance.jobs == 0
    assert check.waiting == 1


def test_withdrawn_before_outcome_is_excluded(conn):
    _job(conn, "j1", "withdrawn")
    _stage(conn, "j1", "materials_drafted", "applied", _ago(60))
    _stage(conn, "j1", "applied", "withdrawn", _ago(50))
    _job(conn, "j2", "withdrawn_fallback")
    _stage(conn, "j2", "materials_drafted", "applied", _ago(60))
    _stage(conn, "j2", "applied", "withdrawn_fallback", _ago(50))
    assert _decided(conn) == []
    assert _waiting(conn) == []


def test_withdrawn_after_interview_counts_interview(conn):
    _job(conn, "j1", "withdrawn")
    _stage(conn, "j1", "applied", "interview", _ago(40))
    _stage(conn, "j1", "interview", "withdrawn", _ago(30))
    assert _decided(conn) == [("j1", "interview")]


def test_synthetic_and_dupe_never_count(conn):
    _job(conn, "s1", "applied", synthetic=1)
    _stage(conn, "s1", "materials_drafted", "applied", _ago(60))
    _job(conn, "s2", "interview", synthetic=1)
    _stage(conn, "s2", "applied", "interview", _ago(20))
    _job(conn, "d1", "applied", dupe_of="x")
    _stage(conn, "d1", "materials_drafted", "applied", _ago(60))
    _job(conn, "s3", "applied", synthetic=1)
    _stage(conn, "s3", "materials_drafted", "applied", _ago(5))
    assert _decided(conn) == []
    assert _waiting(conn) == []


def test_un_applied_job_is_excluded(conn):
    _job(conn, "j1", "materials_drafted")
    _stage(conn, "j1", "materials_drafted", "applied", _ago(60))
    _stage(conn, "j1", "applied", "materials_drafted", _ago(60, seconds=30), by="web_un_apply")
    assert _decided(conn) == []
    assert _waiting(conn) == []


def test_reapply_after_un_apply_dates_from_the_reapply(conn):
    # The board's MIN(changed_at) would date this job 60 days ago and decide it.
    _job(conn, "j1", "applied")
    _stage(conn, "j1", "materials_drafted", "applied", _ago(60))
    _stage(conn, "j1", "applied", "materials_drafted", _ago(60, seconds=30), by="web_un_apply")
    _stage(conn, "j1", "materials_drafted", "applied", _ago(10))
    assert _decided(conn) == []
    assert _waiting(conn) == ["j1"]


def test_restore_into_applied_does_not_redate(conn):
    _job(conn, "j1", "applied")
    _stage(conn, "j1", "materials_drafted", "applied", _ago(60))
    _stage(conn, "j1", "applied", "not_selected", _ago(50))
    _stage(conn, "j1", "not_selected", "applied", _ago(5))
    assert _decided(conn) == [("j1", "no_interview")]
    assert _waiting(conn) == []


def test_a_reply_received_does_not_redate(conn):
    _job(conn, "j1", "applied")
    _stage(conn, "j1", "materials_drafted", "applied", _ago(60))
    _stage(conn, "j1", "applied", "response_received", _ago(50))
    _stage(conn, "j1", "response_received", "applied", _ago(5))
    assert _decided(conn) == [("j1", "no_interview")]
    assert _waiting(conn) == []


def test_applied_without_audit_row_falls_back(conn):
    _job(conn, "a", "applied", stage_updated=_ago(40))
    _job(conn, "b", "applied", stage_updated=None, updated_at=_ago(40))
    _job(conn, "c", "applied", stage_updated=None, updated_at=None)
    _job(conn, "d", "applied", stage_updated=_ago(5))
    assert _decided(conn) == [("a", "no_interview"), ("b", "no_interview")]
    assert _waiting(conn) == ["c", "d"]


def test_regenerate_from_interview_still_counts(conn):
    _job(conn, "j1", "prep_in_progress")
    _stage(conn, "j1", "applied", "interview", _ago(20))
    _stage(conn, "j1", "interview", "prep_in_progress", _ago(10))
    assert _decided(conn) == [("j1", "interview")]


def test_other_stage_without_outcome_is_excluded(conn):
    _job(conn, "j1", "rejected")
    _stage(conn, "j1", "materials_drafted", "applied", _ago(60))
    _stage(conn, "j1", "applied", "rejected", _ago(50))
    _job(conn, "j2", "materials_drafted")
    _stage(conn, "j2", "materials_drafted", "applied", _ago(60))
    _stage(conn, "j2", "applied", "prep_in_progress", _ago(50))
    _stage(conn, "j2", "prep_in_progress", "materials_drafted", _ago(49))
    assert _decided(conn) == []
    assert _waiting(conn) == []


def test_scores_and_would_score(conn):
    _job(conn, "j1", "interview", relevance_score=8, llm_relevance_score=9, shadow_adjustment=-2)
    _stage(conn, "j1", "applied", "interview", _ago(20))
    _job(conn, "j2", "interview", relevance_score=9, llm_relevance_score=None)
    _stage(conn, "j2", "applied", "interview", _ago(20))
    got = {d.job_id: d for d in decided_jobs(conn, now=NOW).decided}
    assert (got["j1"].relevance_score, got["j1"].llm_relevance_score, got["j1"].would_score) == (8, 9, 7)
    assert (got["j2"].relevance_score, got["j2"].llm_relevance_score, got["j2"].would_score) == (9, None, None)
    check = score_check(conn, now=NOW)
    assert check.relevance.jobs == 2
    assert check.llm_score.jobs == 1
    assert check.would_score.jobs == 1
    assert [b.index for b in check.would_score.bands if b.jobs] == [1]


def test_null_relevance_score_is_decided_but_not_banded(conn):
    _job(conn, "j1", "interview", relevance_score=None)
    _stage(conn, "j1", "applied", "interview", _ago(20))
    assert _decided(conn) == [("j1", "interview")]
    assert score_check(conn, now=NOW).relevance.jobs == 0


def test_iso_timestamps_parse(conn):
    _job(conn, "j1", "applied")
    _stage(conn, "j1", "materials_drafted", "applied", "2026-10-01T12:00:00+00:00")
    assert _decided(conn) == [("j1", "no_interview")]


def test_now_defaults_to_current_time(conn):
    _job(conn, "j1", "applied")
    then = (datetime.now(UTC) - timedelta(days=60)).strftime("%Y-%m-%d %H:%M:%S")
    _stage(conn, "j1", "materials_drafted", "applied", then)
    assert [(d.job_id, d.outcome) for d in decided_jobs(conn).decided] == [("j1", "no_interview")]


def test_naive_now_is_refused(conn):
    with pytest.raises(ValueError):
        decided_jobs(conn, now=datetime(2026, 11, 29, 12, 0))


def test_reader_writes_nothing(conn):
    _job(conn, "j1", "interview", relevance_score=8)
    _stage(conn, "j1", "applied", "interview", _ago(20))
    _job(conn, "j2", "applied")
    _stage(conn, "j2", "materials_drafted", "applied", _ago(40))
    before = conn.total_changes
    score_check(conn, now=NOW)
    assert conn.total_changes == before


@pytest.mark.parametrize("left_by", ["withdrawn", "not_selected"])
def test_reapply_after_regenerate_from_a_closed_stage_dates_from_the_reapply(conn, left_by):
    # Regenerate claims from any stage, so a job can leave applied through withdrawn or
    # not_selected, be rebuilt, and be applied to again. That is a new application.
    _job(conn, "j1", "applied")
    _stage(conn, "j1", "materials_drafted", "applied", _ago(60))
    _stage(conn, "j1", "applied", left_by, _ago(50))
    _stage(conn, "j1", left_by, "prep_in_progress", _ago(10))
    _stage(conn, "j1", "prep_in_progress", "briefing_ready", _ago(10, seconds=60))
    _stage(conn, "j1", "briefing_ready", "materials_drafted", _ago(10, seconds=120))
    _stage(conn, "j1", "materials_drafted", "applied", _ago(5))
    assert _decided(conn) == []
    assert _waiting(conn) == ["j1"]


def test_un_interview_back_to_applied_does_not_redate(conn):
    # The interview is cancelled (outcomes rule 9); the job dates from its first apply.
    _job(conn, "j1", "applied")
    _stage(conn, "j1", "materials_drafted", "applied", _ago(60))
    _stage(conn, "j1", "applied", "interview", _ago(50))
    _stage(conn, "j1", "interview", "applied", _ago(5), by="user")
    assert _decided(conn) == [("j1", "no_interview")]


def test_unparseable_applied_row_falls_back_to_stage_updated(conn):
    _job(conn, "late", "applied", stage_updated=_ago(5))
    _stage(conn, "late", "materials_drafted", "applied", "garbage")
    _job(conn, "early", "applied", stage_updated=_ago(40))
    _stage(conn, "early", "materials_drafted", "applied", "garbage")
    assert _decided(conn) == [("early", "no_interview")]
    assert _waiting(conn) == ["late"]


def test_iso_stage_updated_parses(conn):
    # Web transitions write datetime.now(UTC).isoformat(): microseconds and an offset.
    old = (NOW - timedelta(days=40, microseconds=-123456)).isoformat()
    new = (NOW - timedelta(days=5, microseconds=-123456)).isoformat()
    _job(conn, "a", "applied", stage_updated=old)
    _job(conn, "b", "applied", stage_updated=new)
    assert _decided(conn) == [("a", "no_interview")]
    assert _waiting(conn) == ["b"]
