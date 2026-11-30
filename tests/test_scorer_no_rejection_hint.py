"""No live scorer call sends the rejection-history hint (#1391).

The #1331 eval found that the hint made scores worse on made-up data, and the
operator chose to drop it. Triage, the null-score retry and ``rescore_all``
call ``score_job`` with the profile and no feedback block. The eval keeps its
own copy of the hint (``findajob.evals.learning_loop.hint_block``), so
``score_job`` still accepts the argument.
"""

from __future__ import annotations

import sqlite3
import sys
from typing import Any

import scripts.rescore_all as rescore_all
from tests.conftest import init_test_db
from tests.test_triage_free_mode import GOOD, _Harness


def _recorder(calls: list[tuple[tuple[Any, ...], dict[str, Any]]]):
    def fake(*args: Any, **kwargs: Any):
        calls.append((args, kwargs))
        return ({**GOOD}, 5, None)

    return fake


def _assert_no_hint(calls: list[tuple[tuple[Any, ...], dict[str, Any]]], profile: str) -> None:
    assert calls, "score_job was never called"
    for args, kwargs in calls:
        assert args[4] == profile  # the profile still reaches the scorer
        assert len(args) == 5, f"a sixth positional argument (the hint) was passed: {args[5:]!r}"
        assert "feedback_block" not in kwargs


def test_triage_scores_without_the_hint(tmp_path, monkeypatch):
    h = _Harness(tmp_path, monkeypatch, n_jobs=2)
    calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []
    monkeypatch.setattr(h.orchestrator, "score_job", _recorder(calls))

    h.orchestrator.main()

    _assert_no_hint(calls, "Test candidate profile.\n")


def test_null_score_retry_scores_without_the_hint(tmp_path, monkeypatch):
    from findajob.triage import null_score_retry

    db = tmp_path / "pipeline.db"
    init_test_db(db)
    conn = sqlite3.connect(db)
    conn.row_factory = sqlite3.Row
    conn.execute(
        "INSERT INTO jobs (id, fingerprint, url, title, company, location, raw_jd_text, stage, source, "
        "stage_updated) VALUES ('j1', 'fp1', 'https://example.com/1', 'Product Manager', 'Acme', 'Remote', "
        "'A usable description.', 'manual_review', 'manual', strftime('%Y-%m-%dT%H:%M:%S+00:00', 'now'))"
    )
    conn.commit()
    calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []
    monkeypatch.setattr(null_score_retry, "score_job", _recorder(calls))

    assert null_score_retry.score_null_manual_review_rows(conn, "profile text") == 1

    _assert_no_hint(calls, "profile text")


def test_rescore_all_scores_without_the_hint(tmp_path, monkeypatch):
    db = tmp_path / "pipeline.db"
    init_test_db(db)
    conn = sqlite3.connect(db)
    conn.execute(
        "INSERT INTO jobs (id, fingerprint, url, title, company, location, source, raw_jd_text, stage, "
        "scored_by) VALUES ('j1', 'fp1', 'https://example.com/1', 'Product Manager', 'Acme', 'Remote', "
        "'manual', 'A usable job description.', 'scored', 'llm')"
    )
    conn.commit()
    conn.close()
    profile = tmp_path / "profile.md"
    profile.write_text("Test profile.\n")
    calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []
    monkeypatch.setattr(rescore_all, "DB_PATH", str(db))
    monkeypatch.setattr(rescore_all, "PROFILE_PATH", str(profile))
    monkeypatch.setattr(rescore_all, "score_job", _recorder(calls))
    monkeypatch.setattr(sys, "argv", ["rescore_all.py"])

    rescore_all.main()

    _assert_no_hint(calls, "Test profile.\n")
