"""request_keep_learned_score and the /score-fine route (#1391 Task 6)."""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime

import pytest

from findajob import actions
from findajob.scoring_loop import load_history, run_shadow_pass
from tests.conftest import init_test_db

NOW = datetime(2026, 11, 29, 12, 0, tzinfo=UTC)
SCOPES = {"Skills Mismatch": "role", "Company Not a Fit": "company"}


@pytest.fixture
def conn(tmp_path):
    db = tmp_path / "pipeline.db"
    init_test_db(db)
    c = sqlite3.connect(db)
    c.row_factory = sqlite3.Row
    yield c
    c.close()


def _job(conn, jid, title="Grant Writer", company="Northwind Analytics", **cols):
    values = {
        "id": jid,
        "fingerprint": f"fp-{jid}",
        "url": f"https://example.com/{jid}",
        "title": title,
        "company": company,
        "source": "manual",
        "stage": "scored",
        "score_status": "scored",
        "scored_by": "llm",
        "relevance_score": 6,
        "llm_relevance_score": 8,
    }
    values.update(cols)
    names = ", ".join(values)
    marks = ", ".join("?" for _ in values)
    conn.execute(f"INSERT INTO jobs ({names}) VALUES ({marks})", list(values.values()))
    conn.commit()


def _reject(conn, jid, company):
    _job(conn, jid, company=company, stage="rejected", reject_reason="Skills Mismatch", relevance_score=8)
    conn.execute(
        "INSERT INTO feedback_log (job_id, title, company, reject_reason, created_at) "
        "VALUES (?, 'Grant Writer', ?, 'Skills Mismatch', '2026-11-20 10:00:00')",
        (jid, company),
    )
    conn.commit()


def _audits(conn, jid):
    return [
        tuple(r)
        for r in conn.execute(
            "SELECT field_changed, old_value, new_value, changed_by FROM audit_log WHERE job_id=? ORDER BY id", (jid,)
        )
    ]


def test_done_restores_marks_and_audits(conn):
    _job(conn, "j1")
    res = actions.request_keep_learned_score(conn, "fp-j1")
    assert res.outcome == "done"
    row = conn.execute("SELECT relevance_score, scored_by FROM jobs WHERE id='j1'").fetchone()
    assert tuple(row) == (8, "operator")
    assert _audits(conn, "j1") == [
        ("relevance_score", "6", "8", "user"),
        ("learned_adjustment", "lowered", "kept", "user"),
    ]
    assert conn.execute("SELECT COUNT(*) FROM feedback_log").fetchone()[0] == 0


def test_second_tap_is_already(conn):
    _job(conn, "j1")
    actions.request_keep_learned_score(conn, "fp-j1")
    assert actions.request_keep_learned_score(conn, "fp-j1").outcome == "already"
    assert len(_audits(conn, "j1")) == 2


def test_not_lowered_is_already_with_no_write(conn):
    _job(conn, "j1", relevance_score=8)
    assert actions.request_keep_learned_score(conn, "fp-j1").outcome == "already"
    assert _audits(conn, "j1") == []


@pytest.mark.parametrize(
    "cols",
    [
        {"scored_by": "prefilter_stage1", "relevance_score": 1},  # a filter rule hid it
        {"scored_by": "prefilter", "relevance_score": 1, "llm_relevance_score": None},  # re-scored by a rule
        {"scored_by": "operator", "relevance_score": 7},  # kept by the operator another way, no fine mark
    ],
)
def test_a_row_superseded_since_the_page_loaded_is_stale_with_no_write(conn, cols):
    _job(conn, "j1", **cols)
    before = tuple(conn.execute("SELECT relevance_score, scored_by FROM jobs WHERE id='j1'").fetchone())
    assert actions.request_keep_learned_score(conn, "fp-j1").outcome == "wrong_stage"
    assert tuple(conn.execute("SELECT relevance_score, scored_by FROM jobs WHERE id='j1'").fetchone()) == before
    assert _audits(conn, "j1") == []
    assert not conn.in_transaction


class _CommitLocked(sqlite3.Connection):
    fail_commit = False

    def commit(self) -> None:
        if self.fail_commit:
            raise sqlite3.OperationalError("database is locked")
        super().commit()


def test_a_lock_at_commit_is_busy_with_no_write(tmp_path):
    db = tmp_path / "pipeline.db"
    init_test_db(db)
    c = sqlite3.connect(db, factory=_CommitLocked)
    c.row_factory = sqlite3.Row
    _job(c, "j1")
    c.fail_commit = True
    try:
        assert actions.request_keep_learned_score(c, "fp-j1").outcome == "busy"
        assert not c.in_transaction
    finally:
        c.fail_commit = False
    assert tuple(c.execute("SELECT relevance_score, scored_by FROM jobs WHERE id='j1'").fetchone()) == (6, "llm")
    assert _audits(c, "j1") == []
    c.close()


def test_after_reject_is_wrong_stage_with_no_write(conn):
    _job(conn, "j1", stage="rejected")
    res = actions.request_keep_learned_score(conn, "fp-j1")
    assert res.outcome == "wrong_stage"
    assert conn.execute("SELECT relevance_score FROM jobs WHERE id='j1'").fetchone()[0] == 6
    assert _audits(conn, "j1") == []


def test_unknown_and_synthetic_are_not_found(conn):
    _job(conn, "s1", synthetic=1)
    assert actions.request_keep_learned_score(conn, "nope").outcome == "not_found"
    assert actions.request_keep_learned_score(conn, "fp-s1").outcome == "not_found"


def _neighbour_delta(conn):
    hist = load_history(conn, now=NOW, scopes=SCOPES, profile_text="")
    run_shadow_pass(conn, hist)
    return conn.execute("SELECT shadow_adjustment FROM jobs WHERE id='n1'").fetchone()[0]


def test_kept_job_is_counter_evidence_for_a_neighbour(conn):
    for i, c in enumerate(["Riverbend Clinic", "Copperline Utilities", "Maple Grove Schools"]):
        _reject(conn, f"r{i}", c)
    _job(conn, "n1", company="Harbor Freight Co", relevance_score=8)
    _job(conn, "j1", company="Lakeside Dental")
    before = _neighbour_delta(conn)
    actions.request_keep_learned_score(conn, "fp-j1")
    after = _neighbour_delta(conn)
    assert after > before


def test_synthetic_kept_row_is_never_an_advance(conn):
    _job(conn, "s1", synthetic=1)
    conn.execute(
        "INSERT INTO audit_log (job_id, field_changed, old_value, new_value, changed_by) "
        "VALUES ('s1', 'learned_adjustment', 'lowered', 'kept', 'user')"
    )
    conn.commit()
    assert load_history(conn, now=NOW, scopes=SCOPES, profile_text="").advances == ()


def test_open_transaction_raises_and_writes_nothing(conn):
    _job(conn, "j1")
    conn.execute("UPDATE jobs SET title='Other' WHERE id='j1'")  # opens a transaction
    with pytest.raises(RuntimeError, match="no open transaction"):
        actions.request_keep_learned_score(conn, "fp-j1")
    assert conn.in_transaction  # the caller's work was not committed
    conn.rollback()
    assert conn.execute("SELECT relevance_score FROM jobs WHERE id='j1'").fetchone()[0] == 6
    assert _audits(conn, "j1") == []


def test_locked_database_is_busy_with_no_write(tmp_path):
    db = tmp_path / "pipeline.db"
    init_test_db(db)
    holder = sqlite3.connect(db, isolation_level=None)
    mine = sqlite3.connect(db, timeout=0.05)
    mine.row_factory = sqlite3.Row
    _job(mine, "j1")
    holder.execute("BEGIN IMMEDIATE")
    try:
        assert actions.request_keep_learned_score(mine, "fp-j1").outcome == "busy"
    finally:
        holder.execute("ROLLBACK")
        holder.close()
    assert _audits(mine, "j1") == []
    mine.close()
