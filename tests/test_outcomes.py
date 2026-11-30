"""findajob.outcomes.job_outcomes: the replay of stage audit rows (#1338, spec 11.4)."""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime

import pytest

from findajob.outcomes import OutcomeRecord, job_outcomes
from tests.conftest import init_test_db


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


def _d(day: int) -> datetime:
    return datetime(2026, 11, day, 9, 0, 0, tzinfo=UTC)


def _ts(day: int) -> str:
    return f"2026-11-{day:02d} 09:00:00"


def _triples(conn, jid="j1"):
    return [(r.kind, r.at, r.after_interview) for r in job_outcomes(conn) if r.job_id == jid]


def test_interview_stands(conn):
    _job(conn, "j1", "interview")
    _stage(conn, "j1", "applied", "interview", _ts(1))
    assert _triples(conn) == [("interview", _d(1), False)]


def test_un_interview_cancels(conn):
    _job(conn, "j1", "applied")
    _stage(conn, "j1", "applied", "interview", _ts(1))
    _stage(conn, "j1", "interview", "applied", _ts(2), by="user")
    assert _triples(conn) == []


def test_interview_cycle_keeps_latest_entry(conn):
    _job(conn, "j1", "interview")
    _stage(conn, "j1", "applied", "interview", _ts(1))
    _stage(conn, "j1", "interview", "applied", _ts(2), by="user")
    _stage(conn, "j1", "applied", "interview", _ts(3))
    assert _triples(conn) == [("interview", _d(3), False)]


def test_rejection_after_interview(conn):
    _job(conn, "j1", "not_selected")
    _stage(conn, "j1", "applied", "interview", _ts(1))
    _stage(conn, "j1", "interview", "not_selected", _ts(5), by="gmail_rejection_detector")
    assert _triples(conn) == [("employer_rejection", _d(5), True), ("interview", _d(1), False)]


def test_rejection_before_interview(conn):
    _job(conn, "j1", "not_selected")
    _stage(conn, "j1", "applied", "not_selected", _ts(4), by="system")
    assert _triples(conn) == [("employer_rejection", _d(4), False)]


def test_restore_into_interview_does_not_redate_and_buggy_un_interview_leaves_nothing(conn):
    _job(conn, "j1", "interview")
    _stage(conn, "j1", "applied", "interview", _ts(1))
    _stage(conn, "j1", "interview", "not_selected", _ts(2))
    _stage(conn, "j1", "not_selected", "interview", _ts(3), by="user")
    # After the restore alone: the interview keeps its first date, no rejection stands.
    assert _triples(conn) == [("interview", _d(1), False)]
    # The un-interview restores the latest old_value, which is not_selected (existing bug):
    # the row reads interview -> not_selected by 'user'. It is an un-interview, not a rejection.
    _stage(conn, "j1", "interview", "not_selected", _ts(4), by="user")
    conn.execute("UPDATE jobs SET stage='not_selected' WHERE id='j1'")
    conn.commit()
    assert _triples(conn) == [("employer_rejection", None, False)]


def test_offer_correction_back_to_interview(conn):
    _job(conn, "j1", "interview")
    _stage(conn, "j1", "applied", "offer", _ts(1))
    _stage(conn, "j1", "offer", "interview", _ts(2), by="user")
    assert _triples(conn) == [("interview", _d(2), False)]


def test_offer_stands(conn):
    _job(conn, "j1", "offer")
    _stage(conn, "j1", "applied", "offer", _ts(1))
    assert _triples(conn) == [("offer", _d(1), False)]


def test_withdrawal_keeps_interview(conn):
    _job(conn, "j1", "withdrawn")
    _stage(conn, "j1", "applied", "interview", _ts(1))
    _stage(conn, "j1", "interview", "withdrawn", _ts(2))
    assert _triples(conn) == [("interview", _d(1), False)]


def test_same_second_tie_breaks_by_id(conn):
    _job(conn, "j1", "applied")
    _stage(conn, "j1", "applied", "interview", _ts(1))
    _stage(conn, "j1", "interview", "applied", _ts(1), by="user")
    assert _triples(conn) == []
    _job(conn, "j2", "interview")
    _stage(conn, "j2", "interview", "applied", _ts(1), by="user")
    _stage(conn, "j2", "applied", "interview", _ts(1))
    assert _triples(conn, "j2") == [("interview", _d(1), False)]


def test_no_audit_history_uses_stage(conn):
    _job(conn, "j1", "interview")
    _job(conn, "j2", "not_selected")
    _job(conn, "j3", "offer")
    _job(conn, "j4", "applied")
    assert _triples(conn, "j1") == [("interview", None, False)]
    assert _triples(conn, "j2") == [("employer_rejection", None, False)]
    assert _triples(conn, "j3") == [("offer", None, False)]
    assert _triples(conn, "j4") == []


def test_synthetic_and_dupe_jobs_are_never_read(conn):
    _job(conn, "s1", "interview", synthetic=1)
    _stage(conn, "s1", "applied", "interview", _ts(1))
    _job(conn, "d1", "interview", dupe_of="j9")
    _stage(conn, "d1", "applied", "interview", _ts(1))
    assert job_outcomes(conn) == ()


def test_sorted_one_record_per_kind(conn):
    _job(conn, "b", "not_selected", title="Gadget Analyst", company="Globex")
    _stage(conn, "b", "applied", "offer", _ts(1))
    _stage(conn, "b", "offer", "interview", _ts(2), by="user")
    _stage(conn, "b", "interview", "offer", _ts(3))
    _stage(conn, "b", "offer", "not_selected", _ts(4))
    _job(conn, "a", "interview")
    _stage(conn, "a", "applied", "interview", _ts(1))
    out = job_outcomes(conn)
    assert [(r.job_id, r.kind) for r in out] == [
        ("a", "interview"),
        ("b", "employer_rejection"),
        ("b", "interview"),
        ("b", "offer"),
    ]
    assert out[0] == OutcomeRecord("a", "Widget Program Lead", "Acme", "interview", _d(1))
    # b: rejected while an offer stood.
    assert out[1].after_interview is True
    assert out[1].title == "Gadget Analyst" and out[1].company == "Globex"


def test_changed_by_is_ignored_for_employer_rejections(conn):
    for i, by in enumerate(["system", "gmail_rejection_detector", "archive_reattribute"]):
        jid = f"n{i}"
        _job(conn, jid, "not_selected")
        _stage(conn, jid, "applied", "not_selected", _ts(3), by=by)
    assert [(r.job_id, r.kind, r.at) for r in job_outcomes(conn)] == [
        ("n0", "employer_rejection", _d(3)),
        ("n1", "employer_rejection", _d(3)),
        ("n2", "employer_rejection", _d(3)),
    ]


def test_archive_reattribute_rejection_after_withdrawn(conn):
    _job(conn, "j1", "not_selected")
    _stage(conn, "j1", "applied", "interview", _ts(1))
    _stage(conn, "j1", "interview", "withdrawn", _ts(2))
    _stage(conn, "j1", "withdrawn", "not_selected", _ts(3), by="archive_reattribute")
    assert _triples(conn) == [("employer_rejection", _d(3), True), ("interview", _d(1), False)]


def test_un_not_selected_cancels_rejection(conn):
    _job(conn, "j1", "applied")
    _stage(conn, "j1", "applied", "not_selected", _ts(1))
    _stage(conn, "j1", "not_selected", "applied", _ts(2))
    assert _triples(conn) == []


def test_database_error_propagates(conn):
    conn.execute("DROP TABLE audit_log")
    with pytest.raises(sqlite3.Error):
        job_outcomes(conn)
