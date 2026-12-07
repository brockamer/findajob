"""Tests that init_db.py is the single source of truth for the SQLite schema.

Each test creates a fresh DB via init_db.py, then asserts that every column
written by production code (cost_tracking.log_call, board_actions user_notes
writes, etc.) exists on the freshly-initialized DB.

When a one-shot migration is introduced (scripts/migrate_*.py), add a new
test here asserting init_db.py covers its columns — otherwise fresh deploys
will crash at the first production write to those columns.
"""

from __future__ import annotations

import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest


@pytest.fixture
def fresh_db(tmp_path, monkeypatch):
    """Run init_db.py against a scratch BASE and return the DB path."""
    base = tmp_path / "repo"
    (base / "data").mkdir(parents=True)

    # Use JSP_BASE to redirect findajob.paths.BASE to the scratch tree.
    # No PYTHONPATH manipulation — migrations now live inside the
    # findajob package (src/findajob/migrations/) so they're discoverable
    # alongside the real findajob.db.migrate module.
    env = os.environ.copy()
    env["JSP_BASE"] = str(base)

    repo_root = Path(__file__).resolve().parents[1]
    init_db = repo_root / "scripts" / "init_db.py"

    result = subprocess.run(
        [sys.executable, str(init_db)],
        env=env,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, f"init_db.py failed: {result.stderr}"
    return base / "data" / "pipeline.db"


def _columns(db_path: Path, table: str) -> set[str]:
    conn = sqlite3.connect(str(db_path))
    try:
        return {row[1] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}
    finally:
        conn.close()


def test_cost_log_has_token_and_cost_columns(fresh_db):
    """cost_tracking.log_call inserts into input_tokens, output_tokens, cost_usd."""
    cols = _columns(fresh_db, "cost_log")
    assert "input_tokens" in cols
    assert "output_tokens" in cols
    assert "cost_usd" in cols


def test_jobs_has_user_notes_column(fresh_db):
    """board_actions /notes handler writes to jobs.user_notes from the Applied tab."""
    cols = _columns(fresh_db, "jobs")
    assert "user_notes" in cols


def test_jobs_has_shadow_columns(fresh_db):
    """Migration 0018 (#1337): the scorer's shadow-loop columns exist and the adjustment defaults to 0."""
    cols = _columns(fresh_db, "jobs")
    assert {"llm_relevance_score", "shadow_adjustment", "shadow_evidence"} <= cols
    conn = sqlite3.connect(str(fresh_db))
    try:
        info = {r[1]: r for r in conn.execute("PRAGMA table_info(jobs)")}
    finally:
        conn.close()
    assert info["shadow_adjustment"][4] == "0"  # dflt_value
    assert info["shadow_adjustment"][3] == 1  # NOT NULL


def test_config_changes_table_exists(fresh_db):
    """Migration 0007: config_changes table must have all required columns."""
    cols = _columns(fresh_db, "config_changes")
    assert cols >= {"id", "lever", "changed_at", "changed_by", "change_summary", "content_hash", "diff_summary"}


def test_recall_audit_table_dropped(fresh_db):
    """Migration 0012 (#1058): the stats-platform recall_audit table that 0007
    created is dropped; config_changes from the same migration is kept."""
    assert _columns(fresh_db, "recall_audit") == set()
    assert _columns(fresh_db, "config_changes")


def test_jobs_has_company_tier_column(fresh_db):
    """Migration 0007: jobs.company_tier column added for tier-aware scoring."""
    cols = _columns(fresh_db, "jobs")
    assert "company_tier" in cols


def test_jobs_has_scored_by_column(fresh_db):
    """Migration 0007: jobs.scored_by column tracks which model scored the job."""
    cols = _columns(fresh_db, "jobs")
    assert "scored_by" in cols


def test_jobs_has_archive_columns(fresh_db):
    """Migration 0022 (#1465): archived_at and archive_batch exist, nullable, with no default."""
    cols = _columns(fresh_db, "jobs")
    assert {"archived_at", "archive_batch"} <= cols
    conn = sqlite3.connect(str(fresh_db))
    try:
        info = {r[1]: r for r in conn.execute("PRAGMA table_info(jobs)")}
    finally:
        conn.close()
    for col in ("archived_at", "archive_batch"):
        assert info[col][3] == 0  # nullable
        assert info[col][4] is None  # no default
