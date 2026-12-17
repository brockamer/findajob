"""Health-check wording for a terminated triage run, and the removed dead alert.

Triage runs under ``timeout ${FINDAJOB_TRIAGE_TIMEOUT:-7200}`` (ops/scheduled-jobs.yaml),
so a ``pipeline_terminated`` event means that wrapper (or a manual stop) sent SIGTERM.
The alert points at that setting. The ``INFO: N jobs scored None`` alert filtered on an
event name nothing emits and was removed; the DB-based null-score WARN is the one signal.
"""

from __future__ import annotations

import sqlite3

import pytest

from findajob.notifications import health_check


def _run_health_check(monkeypatch, tmp_path, events: list[dict], rows: list[str] | None = None) -> str:
    """Run cmd_health_check against stub inputs and return the notification body."""
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute(
        "CREATE TABLE jobs (id INTEGER PRIMARY KEY, title TEXT, company TEXT, stage TEXT, "
        "relevance_score INTEGER, created_at TEXT, stage_updated TEXT, prep_folder_path TEXT, dupe_of TEXT, "
        "speculative_briefing_folder TEXT, archived_at TEXT, scored_by TEXT, llm_relevance_score INTEGER)"
    )
    conn.execute("CREATE TABLE speculative_requests (briefing_folder TEXT, status TEXT)")
    for stmt in rows or []:
        conn.execute(stmt)
    (tmp_path / "companies").mkdir()
    sent: list[str] = []
    monkeypatch.setattr(health_check, "recent_log_events", lambda hours=25: events)
    monkeypatch.setattr(health_check, "db_connect", lambda: conn)
    monkeypatch.setattr(health_check, "BASE", str(tmp_path))
    monkeypatch.setattr(health_check, "send", lambda title, body, **kw: sent.append(body))
    health_check.cmd_health_check()
    return sent[0] if sent else ""


def test_terminated_alert_points_at_triage_timeout_setting(monkeypatch, tmp_path):
    body = _run_health_check(
        monkeypatch,
        tmp_path,
        [
            {"event": "pipeline_terminated", "ts": "2026-01-01T00:00:00", "note": "stopped"},
            {"event": "watchdog_run"},
        ],
    )
    assert "ERROR: triage was terminated (SIGTERM)" in body
    assert "FINDAJOB_TRIAGE_TIMEOUT" in body
    assert "systemd" not in body.lower()
    assert "TimeoutStartSec" not in body
    assert "findajob-triage.service" not in body


def test_null_score_events_raise_no_info_alert(monkeypatch, tmp_path):
    """A scoring event without a score no longer produces an ``INFO: ... scored None`` line."""
    body = _run_health_check(
        monkeypatch,
        tmp_path,
        [
            {"event": "pipeline_complete"},
            {"event": "watchdog_run"},
            {"event": "job_scored", "score": None},
            {"event": "score_error", "reason": "null_score", "score": None},
        ],
    )
    assert "scored None" not in body
    assert "INFO:" not in body


def test_null_score_alert_comes_from_the_database(monkeypatch, tmp_path):
    """The one null-score alert is the manual_review count read from the jobs table."""
    body = _run_health_check(
        monkeypatch,
        tmp_path,
        [],
        rows=["INSERT INTO jobs (title, company, stage, relevance_score) VALUES ('t', 'c', 'manual_review', NULL)"],
    )
    assert "WARN: 1 null-score jobs in manual_review" in body


def test_sigterm_handler_note_names_the_timeout_setting(monkeypatch):
    from findajob.triage import orchestrator

    logged: list[dict] = []
    monkeypatch.setattr(orchestrator, "log_event", lambda event, **kw: logged.append({"event": event, **kw}))
    with pytest.raises(SystemExit) as exc:
        orchestrator._on_sigterm(15, None)
    assert exc.value.code == 143
    assert logged[0]["event"] == "pipeline_terminated"
    assert "FINDAJOB_TRIAGE_TIMEOUT" in logged[0]["note"]
    assert "systemd" not in logged[0]["note"].lower()
