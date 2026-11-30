"""Tests for null-score manual_review retry logic.

`score_null_manual_review_rows()` re-scores rows that landed in
manual_review with relevance_score=NULL (scorer timeout/failure).

Lives in `findajob.triage.null_score_retry` after the M3 extraction
(#537). Pre-extraction these tests loaded `scripts/triage.py` via
`importlib.util` and had to patch `findajob.scoring` to dodge the
module-load `_FEEDBACK_BLOCK = _build_feedback_block()` DB read; that
hack is no longer needed because the orchestrator import is now
side-effect-free.
"""

import sqlite3
from unittest.mock import patch

import pytest

from findajob.triage.null_score_retry import score_null_manual_review_rows

MINIMAL_SCHEMA = """
CREATE TABLE jobs (
    id TEXT PRIMARY KEY,
    fingerprint TEXT UNIQUE NOT NULL,
    url TEXT NOT NULL DEFAULT '',
    title TEXT NOT NULL,
    company TEXT NOT NULL DEFAULT '',
    location TEXT DEFAULT '',
    raw_jd_text TEXT,
    relevance_score INTEGER,
    interview_likelihood INTEGER,
    strengths_alignment TEXT DEFAULT '',
    industry_sector TEXT DEFAULT '',
    comp_estimate TEXT DEFAULT '',
    ai_notes TEXT DEFAULT '',
    score_status TEXT DEFAULT '',
    score_flag_reason TEXT DEFAULT '',
    remote_status TEXT DEFAULT 'Unknown',
    scored_by TEXT DEFAULT '',
    company_tier TEXT DEFAULT 'unknown',
    llm_relevance_score INTEGER,
    shadow_adjustment INTEGER NOT NULL DEFAULT 0,
    shadow_evidence TEXT,
    stage TEXT DEFAULT 'enriched',
    stage_updated TEXT DEFAULT (datetime('now')),
    status TEXT DEFAULT 'active',
    updated_at TEXT DEFAULT (datetime('now')),
    dupe_of TEXT DEFAULT '',
    synthetic INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE audit_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id TEXT NOT NULL,
    field_changed TEXT NOT NULL,
    old_value TEXT,
    new_value TEXT,
    changed_at TEXT DEFAULT (datetime('now')),
    changed_by TEXT DEFAULT 'system'
);
CREATE TABLE cost_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id TEXT,
    operation TEXT NOT NULL,
    model TEXT NOT NULL,
    latency_ms INTEGER,
    success INTEGER DEFAULT 1,
    error_message TEXT,
    logged_at TEXT DEFAULT (datetime('now')),
    input_tokens INTEGER,
    output_tokens INTEGER,
    cost_usd REAL
);
"""

GOOD_SCORE = {
    "relevance_score": 8,
    "interview_likelihood": 7,
    "strengths_alignment": "Strong",
    "industry_sector": "Tech",
    "comp_estimate": "$150k",
    "ai_notes": "Good fit",
    "score_status": "scored",
    "score_flag_reason": "",
    "remote_status": "Remote",
}


@pytest.fixture
def db():
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript(MINIMAL_SCHEMA)
    return conn


def _insert_job(conn, job_id, stage, relevance_score=None, days_old=0):
    stage_updated = f"datetime('now', '-{days_old} days')" if days_old else "datetime('now')"
    conn.execute(
        f"""INSERT INTO jobs (id, fingerprint, title, company, stage, relevance_score, stage_updated)
            VALUES (?, ?, 't', 'Co', ?, ?, ({stage_updated}))""",
        (job_id, job_id, stage, relevance_score),
    )
    conn.commit()


def test_null_score_row_rescored_to_scored(db):
    """A manual_review row with null relevance_score is re-scored on the next triage run."""
    _insert_job(db, "fp1", "manual_review", relevance_score=None)

    fake_score = {**GOOD_SCORE}
    fake_latency = 500

    with patch(
        "findajob.triage.null_score_retry.score_job",
        return_value=(fake_score, fake_latency, None),
    ):
        count = score_null_manual_review_rows(db, "profile text", "", limit=50)

    assert count == 1
    row = db.execute("SELECT stage, relevance_score FROM jobs WHERE id='fp1'").fetchone()
    assert row["stage"] == "scored"
    assert row["relevance_score"] == 8

    audit = db.execute(
        "SELECT old_value, new_value FROM audit_log WHERE job_id='fp1' AND field_changed='stage'"
    ).fetchone()
    assert audit["old_value"] == "manual_review"
    assert audit["new_value"] == "scored"

    # No completion (the double stands in for a prefilter hit): an explicit zero row.
    cost = db.execute("SELECT operation, cost_usd, input_tokens, output_tokens, latency_ms FROM cost_log").fetchall()
    assert [tuple(r) for r in cost] == [("score", 0.0, 0, 0, 500)]


def test_real_flag_row_not_retried(db):
    """A manual_review row with a real relevance_score is not re-scored."""
    _insert_job(db, "fp2", "manual_review", relevance_score=5)

    with patch("findajob.triage.null_score_retry.score_job") as mock_score:
        score_null_manual_review_rows(db, "profile text", "", limit=50)

    mock_score.assert_not_called()


def test_aged_out_rows_excluded(db):
    """Null-score rows older than 7 days are skipped to avoid retrying genuinely broken JDs."""
    _insert_job(db, "fp3", "manual_review", relevance_score=None, days_old=8)

    with patch("findajob.triage.null_score_retry.score_job") as mock_score:
        score_null_manual_review_rows(db, "profile text", "", limit=50)

    mock_score.assert_not_called()


def test_limit_caps_retry_batch(db):
    """limit parameter prevents API flood after a large outage."""
    for i in range(10):
        _insert_job(db, f"fp{i}", "manual_review", relevance_score=None)

    fake_score = {**GOOD_SCORE}

    with patch(
        "findajob.triage.null_score_retry.score_job",
        return_value=(fake_score, 100, None),
    ):
        count = score_null_manual_review_rows(db, "profile text", "", limit=3)

    assert count == 3


def test_retry_writes_tier_scored_by_and_status(db):
    """A retried row carries the retry's tier and scorer, and status 'active' (#1337)."""
    _insert_job(db, "fp1", "manual_review", relevance_score=None)
    db.execute("UPDATE jobs SET status='manual_review' WHERE id='fp1'")
    db.commit()

    with patch(
        "findajob.triage.null_score_retry.score_job",
        return_value=({**GOOD_SCORE, "scored_by": "llm", "company_tier": "tier_1"}, 500, None),
    ):
        count = score_null_manual_review_rows(db, "profile text", "", limit=50)

    assert count == 1
    row = db.execute("SELECT scored_by, company_tier, status FROM jobs WHERE id='fp1'").fetchone()
    assert (row["scored_by"], row["company_tier"], row["status"]) == ("llm", "tier_1", "active")


# ── free-mode pauses (#1355) ────────────────────────────────────────────


def _paused(reason):
    from findajob.llm.openrouter import FreeModelsPaused

    return FreeModelsPaused(reason=reason, role="job_scorer")


def test_null_retry_stops_on_first_pause_and_leaves_the_rest(db):
    """A daily-cap pause ends the retry: later rows are not tried and stay manual_review."""
    for i in range(1, 5):
        _insert_job(db, f"fp{i}", "manual_review", relevance_score=None)
    calls = []

    def fake_score(title, company, location, jd, profile, feedback_block=""):
        calls.append(1)
        if len(calls) == 2:
            raise _paused("daily_cap")
        return ({**GOOD_SCORE}, 100, None)

    with patch("findajob.triage.null_score_retry.score_job", side_effect=fake_score):
        count = score_null_manual_review_rows(db, "profile text", "", limit=50)

    assert count == 1
    assert len(calls) == 2
    stages = sorted(r["stage"] for r in db.execute("SELECT stage FROM jobs"))
    assert stages == ["manual_review"] * 3 + ["scored"]
    assert db.execute("SELECT COUNT(*) FROM cost_log").fetchone()[0] == 1


@pytest.mark.parametrize("reason", ["model_unavailable", "no_credit"])
def test_null_retry_stops_on_every_stopping_reason(db, reason):
    for i in range(1, 4):
        _insert_job(db, f"fp{i}", "manual_review", relevance_score=None)
    with patch("findajob.triage.null_score_retry.score_job", side_effect=_paused(reason)) as mock_score:
        count = score_null_manual_review_rows(db, "profile text", "", limit=50)
    assert count == 0
    assert mock_score.call_count == 1


def test_null_retry_busy_skips_one_row_only(db):
    for i in range(1, 4):
        _insert_job(db, f"fp{i}", "manual_review", relevance_score=None)
    calls = []

    def fake_score(title, company, location, jd, profile, feedback_block=""):
        calls.append(1)
        if len(calls) == 1:
            raise _paused("busy")
        return ({**GOOD_SCORE}, 100, None)

    with patch("findajob.triage.null_score_retry.score_job", side_effect=fake_score):
        count = score_null_manual_review_rows(db, "profile text", "", limit=50)

    assert count == 2
    assert len(calls) == 3
