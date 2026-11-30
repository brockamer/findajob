"""load_history, ELIGIBLE_SQL and no_operator_stage_clause (#1337 Task 15)."""

from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime

import pytest

from findajob import scoring_loop
from findajob.outcomes import OutcomeRecord
from findajob.scoring_loop import (
    ELIGIBLE_SQL,
    load_history,
    no_operator_stage_clause,
)
from tests.conftest import init_test_db

NOW = datetime(2026, 11, 29, 12, 0, tzinfo=UTC)


@pytest.fixture
def conn(tmp_path):
    db = tmp_path / "pipeline.db"
    init_test_db(db)
    c = sqlite3.connect(db)
    yield c
    c.close()


def _job(conn, jid, title="Grant Writer", company="Riverbend Clinic", **cols):
    values = {
        "id": jid,
        "fingerprint": f"fp-{jid}",
        "url": f"https://example.com/{jid}",
        "title": title,
        "company": company,
        "source": "manual",
        "stage": "scored",
    }
    values.update(cols)
    names = ", ".join(values)
    marks = ", ".join("?" for _ in values)
    conn.execute(f"INSERT INTO jobs ({names}) VALUES ({marks})", list(values.values()))
    conn.commit()


def _feedback(conn, jid, reason, created_at="2026-11-01 10:00:00", title="Grant Writer", company="Riverbend Clinic"):
    conn.execute(
        "INSERT INTO feedback_log (job_id, title, company, reject_reason, created_at) VALUES (?, ?, ?, ?, ?)",
        (jid, title, company, reason, created_at),
    )
    conn.commit()


def _audit(conn, jid, new_value, changed_at="2026-11-02 09:00:00", field="stage"):
    conn.execute(
        "INSERT INTO audit_log (job_id, field_changed, new_value, changed_at) VALUES (?, ?, ?, ?)",
        (jid, field, new_value, changed_at),
    )
    conn.commit()


def _load(conn):
    return load_history(conn, now=NOW, scopes={}, profile_text="")


# --- load_history: rejects ---------------------------------------------------


def test_reject_reason_from_jobs_while_rejected(conn):
    _job(conn, "r1", stage="rejected", reject_reason="wrong_seniority")
    _feedback(conn, "r1", "stale_reason")
    [rec] = _load(conn).rejects
    assert rec.job_id == "r1"
    assert rec.reason == "wrong_seniority"
    assert rec.title == "Grant Writer"
    assert rec.company == "Riverbend Clinic"
    assert rec.at == datetime(2026, 11, 1, 10, 0, tzinfo=UTC)


def test_reject_reason_from_feedback_log_after_reset(conn):
    _job(conn, "r1", stage="scored", reject_reason="")
    _feedback(conn, "r1", "wrong_industry")
    [rec] = _load(conn).rejects
    assert rec.reason == "wrong_industry"


def test_synthetic_and_orphan_rejects_not_read(conn):
    _job(conn, "s1", synthetic=1, stage="rejected", reject_reason="x")
    _feedback(conn, "s1", "x")
    _feedback(conn, "ghost", "y")  # no jobs row
    _job(conn, "d1", dupe_of="r0", stage="scored")
    _feedback(conn, "d1", "z")
    _job(conn, "ok", stage="scored")
    _feedback(conn, "ok", "wrong_industry")
    assert [r.job_id for r in _load(conn).rejects] == ["ok"]


def test_unparseable_dates_give_none(conn):
    _job(conn, "r1")
    _feedback(conn, "r1", "wrong_industry", created_at="not a date")
    [rec] = _load(conn).rejects
    assert rec.at is None


# --- load_history: advances --------------------------------------------------


def test_synthetic_applied_never_an_advance(conn):
    _job(conn, "s1", synthetic=1, stage="applied")
    _audit(conn, "s1", "applied")
    assert _load(conn).advances == ()


def test_advance_survives_reset_dated_by_first_row(conn):
    _job(conn, "a1", stage="scored", title="Data Analyst", company="Northwind Analytics")
    _audit(conn, "a1", "prep_in_progress", "2026-11-05 08:00:00")
    _audit(conn, "a1", "scored", "2026-11-06 08:00:00")
    _audit(conn, "a1", "prep_in_progress", "2026-11-07 08:00:00")
    [rec] = _load(conn).advances
    assert rec.job_id == "a1"
    assert rec.title == "Data Analyst"
    assert rec.at == datetime(2026, 11, 5, 8, 0, tzinfo=UTC)


def test_advance_by_current_stage_falls_back_to_created_at(conn):
    _job(conn, "a2", stage="applied", created_at="2026-10-20 07:00:00")
    [rec] = _load(conn).advances
    assert rec.at == datetime(2026, 10, 20, 7, 0, tzinfo=UTC)


def test_non_advance_stage_rows_are_not_advances(conn):
    _job(conn, "n1", stage="rejected")
    _audit(conn, "n1", "rejected")
    _job(conn, "n2", stage="scored")
    _audit(conn, "n2", "scored")
    assert _load(conn).advances == ()


# --- load_history: outcomes (#1338) ------------------------------------------


def test_outcomes_are_read_from_the_audit_log(conn):
    _job(conn, "o1", stage="interview", title="Widget Program Lead", company="Acme")
    _audit(conn, "o1", "applied", "2026-11-05 08:00:00")
    _audit(conn, "o1", "interview", "2026-11-10 08:00:00")
    hist = _load(conn)
    assert hist.outcomes == (
        OutcomeRecord("o1", "Widget Program Lead", "Acme", "interview", datetime(2026, 11, 10, 8, 0, tzinfo=UTC)),
    )
    [adv] = hist.advances
    assert adv.job_id == "o1"
    assert adv.at == datetime(2026, 11, 5, 8, 0, tzinfo=UTC)


def test_a_synthetic_interview_job_is_neither_an_outcome_nor_an_advance(conn):
    _job(conn, "s1", stage="interview", synthetic=1)
    _audit(conn, "s1", "interview", "2026-11-10 08:00:00")
    hist = _load(conn)
    assert hist.outcomes == ()
    assert hist.advances == ()


def test_no_outcomes_when_no_job_has_one(conn):
    _job(conn, "n1", stage="applied")
    _audit(conn, "n1", "applied")
    assert _load(conn).outcomes == ()


def test_outcome_read_failure_logs_and_raises(conn, tmp_path, monkeypatch):
    log_path = tmp_path / "events.jsonl"
    monkeypatch.setattr("findajob.audit.LOG_PATH", str(log_path))

    def boom(_conn):
        raise sqlite3.OperationalError("audit_log is locked")

    monkeypatch.setattr(scoring_loop, "job_outcomes", boom)
    with pytest.raises(sqlite3.OperationalError):
        _load(conn)
    events = [json.loads(line) for line in log_path.read_text().splitlines()]
    [ev] = [e for e in events if e["event"] == "shadow_history_unavailable"]
    assert "audit_log is locked" in ev["error"]


# --- load_history: corpus ----------------------------------------------------


def test_corpus_excludes_synthetic_and_dupe(conn):
    _job(conn, "c1", title="Charge Nurse")
    _job(conn, "c2", title="Special Education Teacher", synthetic=1)
    _job(conn, "c3", title="Field Service Technician", dupe_of="c1")
    _job(conn, "c4", title="Data Analyst", dupe_of=None)
    assert _load(conn).corpus_size == 2


# --- load_history: failure ---------------------------------------------------


def test_read_failure_logs_and_raises(conn, tmp_path, monkeypatch):
    log_path = tmp_path / "events.jsonl"
    monkeypatch.setattr("findajob.audit.LOG_PATH", str(log_path))
    conn.execute("DROP TABLE feedback_log")
    conn.commit()
    with pytest.raises(sqlite3.Error):
        _load(conn)
    events = [json.loads(line) for line in log_path.read_text().splitlines()]
    [ev] = [e for e in events if e["event"] == "shadow_history_unavailable"]
    assert "feedback_log" in ev["error"]


# --- ELIGIBLE_SQL ------------------------------------------------------------


def _eligible(conn) -> set[str]:
    rows = conn.execute(f"SELECT j.id FROM jobs j WHERE {ELIGIBLE_SQL}").fetchall()
    return {r[0] for r in rows}


def _eligible_job(conn, jid, **cols):
    base = {"score_status": "scored", "scored_by": "llm", "llm_relevance_score": 6, "relevance_score": 6}
    base.update(cols)
    _job(conn, jid, **base)


def test_eligible_sql_includes_clean_llm_row(conn):
    _eligible_job(conn, "e1")
    _audit(conn, "e1", "scored")
    assert _eligible(conn) == {"e1"}


def test_eligible_sql_excludes_ineligible_rows(conn):
    _eligible_job(conn, "e1")
    _eligible_job(conn, "op")
    _audit(conn, "op", "prep_in_progress")
    _eligible_job(conn, "pre", scored_by="prefilter_location")
    _eligible_job(conn, "syn", synthetic=1)
    _eligible_job(conn, "nul", llm_relevance_score=None)
    _eligible_job(conn, "dup", dupe_of="e1")
    _eligible_job(conn, "man", stage="manual_review")
    _eligible_job(conn, "reset")
    _audit(conn, "reset", "rejected")
    _audit(conn, "reset", "scored")
    assert _eligible(conn) == {"e1"}


def test_no_operator_stage_clause_uses_alias(conn):
    _eligible_job(conn, "op")
    _audit(conn, "op", "applied")
    _eligible_job(conn, "fine")
    _audit(conn, "fine", "enriched")
    rows = conn.execute(f"SELECT id FROM jobs WHERE {no_operator_stage_clause('jobs')}").fetchall()
    assert {r[0] for r in rows} == {"fine"}
