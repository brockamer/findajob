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


def _at(hour: int, minute: int = 0, day: int = 20) -> datetime:
    return datetime(2026, 12, day, hour, minute, tzinfo=UTC)


@pytest.fixture()
def _schedule(monkeypatch):
    """A nightly triage at 00:30 in UTC, so a Resume at 23:00 has its first run 90 minutes later."""
    monkeypatch.setenv("TZ", "UTC")
    monkeypatch.setenv("FINDAJOB_TRIAGE_SCHEDULE", "30 0 * * *")
    monkeypatch.setenv("FINDAJOB_TRIAGE_ENABLED", "true")


def _resumed(at: datetime) -> dict:
    return {"event": "search_resumed", "ts": at.isoformat(), "paused_since": "2026-12-01T00:00:00+00:00"}


def _check_at(monkeypatch, tmp_path, now: datetime, events: list[dict]) -> str:
    monkeypatch.setattr(health_check, "_now_utc", lambda: now)
    return _run(monkeypatch, tmp_path, events)


def test_a_resume_before_its_first_run_does_not_warn(monkeypatch, tmp_path, _schedule):
    # Resumed at 23:00; the first run is 00:30; checked at 23:30, before that run.
    body = _check_at(monkeypatch, tmp_path, _at(23, 30), [_WATCHDOG, _resumed(_at(23))])
    assert _TRIAGE_WARN not in body


def test_a_resume_whose_first_run_is_still_inside_its_runtime_does_not_warn(monkeypatch, tmp_path, _schedule):
    # First run 00:30 plus the tile's 120 minutes is 02:30; checked at 01:30.
    body = _check_at(monkeypatch, tmp_path, _at(1, 30, day=21), [_WATCHDOG, _resumed(_at(23))])
    assert _TRIAGE_WARN not in body


def test_a_restore_that_resumes_counts_as_a_resume(monkeypatch, tmp_path, _schedule):
    restored = {
        "event": "restore_changed_search_pause",
        "ts": _at(23).isoformat(),
        "paused_before": True,
        "paused_after": False,
    }
    body = _check_at(monkeypatch, tmp_path, _at(1, 30, day=21), [_WATCHDOG, restored])
    assert _TRIAGE_WARN not in body


def test_a_restore_that_pauses_is_not_a_resume(monkeypatch, tmp_path, _schedule):
    restored = {
        "event": "restore_changed_search_pause",
        "ts": _at(23).isoformat(),
        "paused_before": False,
        "paused_after": True,
    }
    body = _check_at(monkeypatch, tmp_path, _at(1, 30, day=21), [_WATCHDOG, restored])
    assert _TRIAGE_WARN in body


def test_a_resume_with_no_triage_since_warns_the_next_morning(monkeypatch, tmp_path, _schedule):
    # Resumed at 08:00; the 00:30 run never finished; checked at 07:00 the next morning.
    body = _check_at(monkeypatch, tmp_path, _at(7, day=21), [_WATCHDOG, _resumed(_at(8))])
    assert _TRIAGE_WARN in body


def test_the_newest_resume_in_the_window_decides(monkeypatch, tmp_path, _schedule):
    events = [_WATCHDOG, _resumed(_at(8)), _resumed(_at(23))]
    assert _TRIAGE_WARN not in _check_at(monkeypatch, tmp_path, _at(23, 30), events)


def test_a_resume_with_no_readable_schedule_does_not_warn(monkeypatch, tmp_path, _schedule):
    monkeypatch.setenv("FINDAJOB_TRIAGE_SCHEDULE", "*/30 * * * *")  # a form the reader does not parse
    body = _check_at(monkeypatch, tmp_path, _at(7, day=21), [_WATCHDOG, _resumed(_at(8))])
    assert _TRIAGE_WARN not in body


def test_the_schedule_is_read_in_the_stack_zone_not_utc(monkeypatch, tmp_path, _schedule):
    # 00:30 in Los Angeles is 08:30 UTC. Resumed at 06:00 UTC (22:00 the night before in LA), the first run is
    # 08:30 UTC and its runtime ends at 10:30 UTC. Read as UTC, the first run would be a day later and both
    # checks would be quiet, so the second one tells the two readings apart.
    monkeypatch.setenv("TZ", "America/Los_Angeles")
    events = [_WATCHDOG, _resumed(_at(6))]
    assert _TRIAGE_WARN not in _check_at(monkeypatch, tmp_path, _at(10), events)
    assert _TRIAGE_WARN in _check_at(monkeypatch, tmp_path, _at(10, 31), events)


def test_a_resume_with_no_timestamp_does_not_warn(monkeypatch, tmp_path, _schedule):
    body = _check_at(monkeypatch, tmp_path, _at(7, day=21), [_WATCHDOG, {"event": "search_resumed"}])
    assert _TRIAGE_WARN not in body


def test_a_skipped_triage_alone_no_longer_quiets_the_warning(monkeypatch, tmp_path):
    body = _run(monkeypatch, tmp_path, [_WATCHDOG, {"event": "triage_skipped_paused"}])
    assert _TRIAGE_WARN in body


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


def test_a_bad_tz_does_not_kill_the_push_and_any_resume_in_the_last_25h_stays_quiet(monkeypatch, tmp_path, _schedule):
    import findajob.timeutil as timeutil

    def bad_zone():
        raise ValueError("no such zone")

    monkeypatch.setattr(timeutil, "local_zoneinfo", bad_zone)
    body = _check_at(monkeypatch, tmp_path, _at(7, day=21), [_WATCHDOG, _resumed(_at(8))])
    assert _TRIAGE_WARN not in body


def test_a_bad_tz_with_no_resume_still_warns(monkeypatch, tmp_path, _schedule):
    import findajob.timeutil as timeutil

    def bad_zone():
        raise ValueError("no such zone")

    monkeypatch.setattr(timeutil, "local_zoneinfo", bad_zone)
    assert _TRIAGE_WARN in _check_at(monkeypatch, tmp_path, _at(7, day=21), [_WATCHDOG])
