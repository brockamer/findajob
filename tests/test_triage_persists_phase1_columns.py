"""Verify the triage scoring path persists scored_by + company_tier (via write_score)."""

import inspect
from pathlib import Path

from findajob import scoring


def test_orchestrator_scores_through_write_score():
    src = Path(__file__).resolve().parents[1] / "src" / "findajob" / "triage" / "orchestrator.py"
    assert "write_score(" in src.read_text(), "orchestrator no longer calls write_score"


def test_write_score_update_includes_scored_by():
    assert "scored_by=?" in inspect.getsource(scoring.write_score), "scored_by not in write_score UPDATE"


def test_write_score_update_includes_company_tier():
    assert "company_tier=?" in inspect.getsource(scoring.write_score), "company_tier not in write_score UPDATE"
