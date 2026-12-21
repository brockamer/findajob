"""The health check stays quiet about a search that is paused on purpose (#1467, D6)."""

from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime, timedelta

import pytest

from findajob import audit
from findajob.notifications import health_check


@pytest.fixture(autouse=True)
def _log_to_tmp(monkeypatch, tmp_path):
    monkeypatch.setattr(audit, "LOG_PATH", str(tmp_path / "events.jsonl"))


def _write_pause(tmp_path, since: datetime | None = None, raw: str | None = None) -> None:
    (tmp_path / "config").mkdir(exist_ok=True)
    body = raw if raw is not None else json.dumps({"paused_since": (since or datetime.now(UTC)).isoformat()})
    (tmp_path / "config" / "search_pause.json").write_text(body, encoding="utf-8")


def _run(
    monkeypatch, tmp_path, events: list[dict], rows: list[str] | None = None, week: list[dict] | None = None
) -> str:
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
    (tmp_path / "companies").mkdir(exist_ok=True)
    sent: list[str] = []
    monkeypatch.setattr(health_check, "recent_log_events", lambda hours=25: events if hours <= 25 else week or events)
    monkeypatch.setattr(health_check, "db_connect", lambda: conn)
    monkeypatch.setattr(health_check, "BASE", str(tmp_path))
    monkeypatch.setattr(health_check, "send", lambda title, body, **kw: sent.append(body))
    health_check.cmd_health_check()
    # The host's own memory lines depend on the machine running the test; drop them.
    lines = [
        ln
        for ln in (sent[0] if sent else "").splitlines()
        if not ln.startswith(("WARN: low memory", "WARN: high swap"))
    ]
    return "\n".join(lines)


_WATCHDOG = {"event": "watchdog_run"}
_TRIAGE_WARN = "pipeline_complete not seen"


def test_paused_search_does_not_warn_that_triage_has_not_run(monkeypatch, tmp_path):
    _write_pause(tmp_path)
    assert _TRIAGE_WARN not in _run(monkeypatch, tmp_path, [_WATCHDOG])


def test_a_resume_in_the_window_does_not_warn(monkeypatch, tmp_path):
    body = _run(monkeypatch, tmp_path, [_WATCHDOG, {"event": "search_resumed"}])
    assert _TRIAGE_WARN not in body


def test_a_skipped_triage_in_the_window_does_not_warn(monkeypatch, tmp_path):
    body = _run(monkeypatch, tmp_path, [_WATCHDOG, {"event": "triage_skipped_paused"}])
    assert _TRIAGE_WARN not in body


def test_not_paused_and_no_such_events_warns(monkeypatch, tmp_path):
    assert _TRIAGE_WARN in _run(monkeypatch, tmp_path, [_WATCHDOG])


def _backlog_rows(n: int) -> list[str]:
    return [
        f"INSERT INTO jobs (title, company, stage, relevance_score) VALUES ('t{i}', 'c', 'manual_review', 5)"
        for i in range(n)
    ]


def test_paused_hides_the_backlog_warning_but_not_the_null_score_one(monkeypatch, tmp_path):
    _write_pause(tmp_path)
    rows = [
        *_backlog_rows(101),
        "INSERT INTO jobs (title, company, stage, relevance_score) VALUES ('n', 'c', 'manual_review', NULL)",
    ]
    body = _run(monkeypatch, tmp_path, [_WATCHDOG], rows)
    assert "real-flag jobs in manual_review backlog" not in body
    assert "1 null-score jobs in manual_review" in body


def test_not_paused_shows_the_backlog_warning(monkeypatch, tmp_path):
    body = _run(monkeypatch, tmp_path, [_WATCHDOG, {"event": "pipeline_complete"}], _backlog_rows(101))
    assert "101 real-flag jobs in manual_review backlog" in body


def test_unreadable_file_adds_the_warn_line(monkeypatch, tmp_path):
    _write_pause(tmp_path, raw="{not json")
    body = _run(monkeypatch, tmp_path, [_WATCHDOG])
    assert (
        "WARN: findajob couldn't read config/search_pause.json, so it treats your search as paused. "
        "Resume it under Settings → Pause search to fix this."
    ) in body


def test_readable_pause_adds_no_pause_line(monkeypatch, tmp_path):
    _write_pause(tmp_path)
    assert _run(monkeypatch, tmp_path, [_WATCHDOG]) == ""


def test_paused_still_shows_a_terminated_triage_error(monkeypatch, tmp_path):
    _write_pause(tmp_path)
    body = _run(monkeypatch, tmp_path, [_WATCHDOG, {"event": "pipeline_terminated", "ts": "t", "note": "stopped"}])
    assert "ERROR: triage was terminated (SIGTERM)" in body


def test_paused_still_warns_when_the_watchdog_is_silent(monkeypatch, tmp_path):
    _write_pause(tmp_path)
    assert "watchdog_run not seen" in _run(monkeypatch, tmp_path, [])


# A3: the two mornings that must send nothing.


def test_healthy_database_paused_for_a_week_sends_no_push(monkeypatch, tmp_path):
    _write_pause(tmp_path, since=datetime.now(UTC) - timedelta(days=7))
    # What a paused stack really logs: the skips, their closing cron_finished, and the jobs that keep running.
    events = [
        _WATCHDOG,
        {"event": "detect_rejections_run"},
        {"event": "cron_finished", "cron": "watchdog"},
        {"event": "triage_skipped_paused", "paused_since": "2026-12-01T00:00:00+00:00"},
        {"event": "cron_finished", "cron": "triage", "status": "skipped_paused"},
        {"event": "notify_stats_skipped_paused", "paused_since": "2026-12-01T00:00:00+00:00"},
        {"event": "cron_finished", "cron": "notify-stats", "status": "skipped_paused"},
        {"event": "discover_skipped_paused", "paused_since": None},
    ]
    assert _run(monkeypatch, tmp_path, events) == ""


def test_the_morning_after_resuming_from_a_two_week_pause_sends_no_push(monkeypatch, tmp_path):
    # Resumed; the first run finished and fetched nothing yet; the 7-day baseline holds no jobs_fetched
    # that produced jobs, so dead-feed detection has nothing to compare with.
    events = [
        _WATCHDOG,
        {"event": "search_resumed", "paused_since": "2026-12-01T00:00:00+00:00"},
        {"event": "jobs_fetched", "adapters": {"jobs-api14": 0}},
        {"event": "pipeline_complete"},
    ]
    assert _run(monkeypatch, tmp_path, events, week=list(events)) == ""
