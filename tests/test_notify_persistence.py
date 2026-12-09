"""findajob.notifications.ntfy.send() persists rows before/after ntfy POST (#440).

Post-#537: notification logic lives in `findajob.notifications.*`; the
`importlib.util.spec_from_file_location` workaround is no longer needed.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest
import requests

from findajob.notifications import ntfy


def _build_notifications_db(db_path: Path) -> None:
    conn = sqlite3.connect(db_path)
    conn.executescript(
        """
        CREATE TABLE notifications (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            sent_at TEXT NOT NULL DEFAULT (datetime('now')),
            kind TEXT NOT NULL,
            title TEXT NOT NULL,
            body TEXT NOT NULL,
            priority TEXT NOT NULL DEFAULT 'default',
            tags TEXT,
            delivery_status TEXT NOT NULL DEFAULT 'sent',
            delivery_error TEXT,
            cta_url TEXT,
            read_at TEXT
        );
        """
    )
    conn.commit()
    conn.close()


@pytest.fixture
def notify(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    db = tmp_path / "pipeline.db"
    _build_notifications_db(db)
    monkeypatch.setattr(ntfy, "DB_PATH", str(db))
    # send() skips delivery without a topic; these tests exercise the POST path.
    monkeypatch.setenv("NTFY_TOPIC", "test-topic")
    monkeypatch.setattr(ntfy, "load_env", lambda: {})
    ntfy._runtime.cache_clear()
    yield ntfy
    ntfy._runtime.cache_clear()


class _Resp:
    def __init__(self, status_code: int) -> None:
        self.status_code = status_code


def _read_rows(db_path) -> list[sqlite3.Row]:
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    rows = conn.execute("SELECT * FROM notifications ORDER BY id ASC").fetchall()
    conn.close()
    return rows


def test_send_persists_row_with_kind(notify, monkeypatch):
    """A successful ntfy POST persists a row tagged with kind + status='sent'."""

    monkeypatch.setattr(ntfy, "_post", lambda url, **kw: _Resp(200))

    notify.send("hello", "world", priority="low", tags="bell", kind="daily_stats")

    rows = _read_rows(notify.DB_PATH)
    assert len(rows) == 1
    r = rows[0]
    assert r["kind"] == "daily_stats"
    assert r["title"] == "hello"
    assert r["body"] == "world"
    assert r["priority"] == "low"
    assert r["tags"] == "bell"
    assert r["delivery_status"] == "sent"
    assert r["delivery_error"] is None


def test_send_persists_row_when_ntfy_fails(notify, monkeypatch):
    """ntfy.sh outage MUST NOT delete the audit row — it flips delivery_status."""

    def _refused(url, **kw):
        raise requests.ConnectionError(f"Max retries exceeded with url: {url}")

    monkeypatch.setattr(ntfy, "_post", _refused)

    notify.send("alert", "the thing happened", kind="health_check")

    rows = _read_rows(notify.DB_PATH)
    assert len(rows) == 1
    r = rows[0]
    assert r["delivery_status"] == "failed"
    assert r["delivery_error"] == "ntfy request failed: ConnectionError"
    # requests' message holds the URL; the stored error must not carry the topic.
    assert "test-topic" not in r["delivery_error"]


@pytest.mark.parametrize("status", [400, 429, 500, 503])
def test_send_marks_non_2xx_response_failed(notify, monkeypatch, status):
    """A reply outside 2xx is a failed delivery, not a sent one."""
    monkeypatch.setattr(ntfy, "_post", lambda url, **kw: _Resp(status))

    notify.send("alert", "body", kind="health_check")

    r = _read_rows(notify.DB_PATH)[0]
    assert r["delivery_status"] == "failed"
    assert r["delivery_error"] == f"ntfy returned HTTP {status}"


def test_send_default_kind_is_send_raw(notify, monkeypatch):
    monkeypatch.setattr(ntfy, "_post", lambda url, **kw: _Resp(200))

    notify.send("title", "body")

    rows = _read_rows(notify.DB_PATH)
    assert rows[0]["kind"] == "send_raw"


def test_send_returns_row_id(notify, monkeypatch):
    monkeypatch.setattr(ntfy, "_post", lambda url, **kw: _Resp(200))

    rid1 = notify.send("a", "b", kind="daily_stats")
    rid2 = notify.send("c", "d", kind="health_check")
    assert rid1 == 1
    assert rid2 == 2


def test_send_does_not_crash_when_table_missing(tmp_path, monkeypatch):
    """Brand-new stack with no init_db run yet: send() should not crash."""
    db = tmp_path / "pipeline.db"
    sqlite3.connect(db).close()  # empty DB, no tables

    monkeypatch.setattr(ntfy, "DB_PATH", str(db))

    monkeypatch.setattr(ntfy, "_post", lambda url, **kw: _Resp(200))

    rid = ntfy.send("title", "body", kind="daily_stats")
    assert rid is None  # silent skip, no exception


def test_taxonomy_constant_includes_known_kinds(notify):
    """The closed-set taxonomy must list every kind referenced in production."""
    expected = {
        "daily_stats",
        "apply_reminder",
        "feedback_review",
        "health_check",
        "send_raw",
        "discovery_run",
        "gmail_auth_failure",
        "rejection_detected",
        "waitlist_resurface",
        "prep_briefing_ready",
        "prep_drafts_ready",
        "prep_failure",
        "prep_paused",
        "interview_prep_ready",
        "interview_prep_failed",
        "interview_prep_paused",
        "study_guide_failed",
        "flashcard_failed",
        "podcast_ready",
        "podcast_failed",
        "spend_ceiling_warning",
        "spend_ceiling_reached",
        "model_unavailable",
        "rapidapi_quota_paused",
    }
    assert set(notify.NOTIFICATION_KINDS) == expected


def test_send_rejects_unknown_kind(notify, monkeypatch):
    """send() raises ValueError on unregistered kind."""

    monkeypatch.setattr(ntfy, "_post", lambda url, **kw: _Resp(200))

    with pytest.raises(ValueError, match="Unknown notification kind"):
        notify.send("title", "body", kind="bogus_kind")
