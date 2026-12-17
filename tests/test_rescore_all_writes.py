"""scripts/rescore_all.py stores the scorer's provenance the way triage does.

Triage writes ``jobs.scored_by`` and ``jobs.company_tier`` with every score
(``findajob.triage.orchestrator``). rescore_all wrote neither, so a re-scored
row kept the previous run's values — a location-gate reject (#1217) re-scored
by rescore_all still showed its old ``scored_by``.
"""

from __future__ import annotations

import sqlite3
import sys

import scripts.rescore_all as rescore_all
from tests.conftest import init_test_db


def test_rescore_writes_scored_by_and_company_tier(tmp_path, monkeypatch):
    db = tmp_path / "pipeline.db"
    init_test_db(db)
    conn = sqlite3.connect(db)
    conn.execute(
        "INSERT INTO jobs (id, fingerprint, url, title, company, location, source, raw_jd_text, stage, "
        "scored_by, company_tier) VALUES ('j1', 'fp1', 'https://example.com/1', 'Product Manager', 'Acme', "
        "'Seoul, South Korea', 'manual', 'A usable job description.', 'scored', 'llm', 'unknown')"
    )
    conn.commit()
    conn.close()
    profile = tmp_path / "profile.md"
    profile.write_text("Test profile.\n")
    scored = {
        "score_status": "scored",
        "relevance_score": 2,
        "interview_likelihood": 1,
        "strengths_alignment": "x",
        "industry_sector": None,
        "comp_estimate": None,
        "ai_notes": "location mismatch",
        "score_flag_reason": "location_mismatch",
        "remote_status": "Unknown",
        "scored_by": "prefilter_location",
        "company_tier": "tier_1",
    }
    monkeypatch.setattr(rescore_all, "DB_PATH", str(db))
    monkeypatch.setattr(rescore_all, "PROFILE_PATH", str(profile))
    monkeypatch.setattr(rescore_all, "score_job", lambda *a, **kw: (scored, 0, None))
    monkeypatch.setattr(sys, "argv", ["rescore_all.py"])

    rescore_all.main()

    row = (
        sqlite3.connect(db)
        .execute("SELECT relevance_score, scored_by, company_tier FROM jobs WHERE id='j1'")
        .fetchone()
    )
    assert row == (2, "prefilter_location", "tier_1")


def _seed_operator_and_llm_rows(tmp_path, monkeypatch):
    """Two scored jobs: j_op carries an operator-set score of 8, j_llm an LLM score of 6."""
    db = tmp_path / "pipeline.db"
    init_test_db(db)
    conn = sqlite3.connect(db)
    conn.executemany(
        "INSERT INTO jobs (id, fingerprint, url, title, company, location, source, raw_jd_text, stage, "
        "relevance_score, scored_by, company_tier) VALUES (?, ?, ?, ?, ?, 'Remote', 'manual', "
        "'A usable job description.', 'scored', ?, ?, 'unknown')",
        [
            ("j_op", "fp_op", "https://example.com/op", "Charge Nurse", "Riverbend Clinic", 8, "operator"),
            ("j_llm", "fp_llm", "https://example.com/llm", "Grant Writer", "Maple Grove Schools", 6, "llm"),
        ],
    )
    conn.commit()
    conn.close()
    profile = tmp_path / "profile.md"
    profile.write_text("Test profile.\n")
    scored = {
        "score_status": "scored",
        "relevance_score": 2,
        "interview_likelihood": 1,
        "strengths_alignment": "x",
        "industry_sector": None,
        "comp_estimate": None,
        "ai_notes": "weak fit",
        "score_flag_reason": "",
        "remote_status": "Unknown",
        "scored_by": "llm",
        "company_tier": "unknown",
    }
    monkeypatch.setattr(rescore_all, "DB_PATH", str(db))
    monkeypatch.setattr(rescore_all, "PROFILE_PATH", str(profile))
    monkeypatch.setattr(rescore_all, "score_job", lambda *a, **kw: (scored, 0, None))
    return db


def _scores(db):
    return dict(sqlite3.connect(db).execute("SELECT id, relevance_score FROM jobs").fetchall())


def test_rescore_skips_operator_rows(tmp_path, monkeypatch):
    db = _seed_operator_and_llm_rows(tmp_path, monkeypatch)
    monkeypatch.setattr(sys, "argv", ["rescore_all.py"])

    rescore_all.main()

    assert _scores(db) == {"j_op": 8, "j_llm": 2}


def test_rescore_skips_operator_rows_with_stage_filter(tmp_path, monkeypatch):
    db = _seed_operator_and_llm_rows(tmp_path, monkeypatch)
    monkeypatch.setattr(sys, "argv", ["rescore_all.py", "--stage", "scored", "--min-score", "5", "--limit", "10"])

    rescore_all.main()

    assert _scores(db) == {"j_op": 8, "j_llm": 2}


def test_rescore_include_operator_rescores_them(tmp_path, monkeypatch):
    db = _seed_operator_and_llm_rows(tmp_path, monkeypatch)
    monkeypatch.setattr(sys, "argv", ["rescore_all.py", "--include-operator"])

    rescore_all.main()

    assert _scores(db) == {"j_op": 2, "j_llm": 2}


def test_rescore_skips_operator_acted_rows(tmp_path, monkeypatch):
    """An llm-scored row the operator moved past scored keeps its frozen shadow values."""
    db = _seed_operator_and_llm_rows(tmp_path, monkeypatch)
    conn = sqlite3.connect(db)
    conn.execute(
        "INSERT INTO audit_log (job_id, field_changed, new_value) VALUES ('j_llm', 'stage', 'prep_in_progress')"
    )
    conn.commit()
    conn.close()

    monkeypatch.setattr(sys, "argv", ["rescore_all.py"])
    rescore_all.main()
    assert _scores(db) == {"j_op": 8, "j_llm": 6}

    monkeypatch.setattr(sys, "argv", ["rescore_all.py", "--include-operator"])
    rescore_all.main()
    assert _scores(db) == {"j_op": 2, "j_llm": 2}


def test_min_score_selects_lowered_row_by_base_score(tmp_path, monkeypatch):
    db = _seed_operator_and_llm_rows(tmp_path, monkeypatch)
    conn = sqlite3.connect(db)
    # j_llm: the AI said 8, the learning trial lowered it to 6.
    conn.execute("UPDATE jobs SET llm_relevance_score=8, relevance_score=6 WHERE id='j_llm'")
    conn.commit()
    conn.close()
    monkeypatch.setattr(sys, "argv", ["rescore_all.py", "--stage", "scored", "--min-score", "7"])

    rescore_all.main()

    assert _scores(db)["j_llm"] == 2
