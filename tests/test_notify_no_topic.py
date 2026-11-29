"""send() must not deliver anywhere when no ntfy topic is configured.

Before this, an unset NTFY_TOPIC fell back to a fixed literal topic on the
public ntfy service, so notification content went to a topic anyone could
subscribe to. With no topic, delivery is skipped, the dashboard row is still
written as ``in_app_only``, and one ``ntfy_unconfigured`` event is logged per
process.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from findajob.notifications import ntfy


def _build_db(db_path: Path) -> None:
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
def no_topic(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    db = tmp_path / "pipeline.db"
    _build_db(db)
    monkeypatch.setattr(ntfy, "DB_PATH", str(db))
    monkeypatch.setattr(ntfy, "BASE", str(tmp_path))
    monkeypatch.delenv("NTFY_TOPIC", raising=False)
    monkeypatch.setattr(ntfy, "load_env", lambda: {})
    monkeypatch.setattr(ntfy, "_unconfigured_logged", False, raising=False)
    ntfy._runtime.cache_clear()
    events: list[tuple[str, dict]] = []
    monkeypatch.setattr(ntfy, "log_event", lambda name, **kw: events.append((name, kw)), raising=False)
    calls: list[tuple] = []

    def _fail_post(url, **kw):
        calls.append((url,))
        raise AssertionError("no HTTP request may be made when NTFY_TOPIC is unset")

    monkeypatch.setattr(ntfy, "_post", _fail_post)
    yield db, events, calls
    ntfy._runtime.cache_clear()


def _rows(db: Path) -> list[sqlite3.Row]:
    conn = sqlite3.connect(db)
    conn.row_factory = sqlite3.Row
    rows = conn.execute("SELECT * FROM notifications ORDER BY id").fetchall()
    conn.close()
    return rows


def test_send_without_topic_makes_no_request(no_topic):
    db, _events, calls = no_topic
    ntfy.send("Job at Acme", "/prep/acme", kind="prep_briefing_ready")
    assert calls == []


def test_send_without_topic_persists_in_app_only_row(no_topic):
    db, _events, _calls = no_topic
    ntfy.send("Job at Acme", "/prep/acme", kind="prep_briefing_ready")
    rows = _rows(db)
    assert len(rows) == 1
    assert rows[0]["delivery_status"] == "in_app_only"
    assert rows[0]["title"] == "Job at Acme"


def test_send_without_topic_logs_once_per_process(no_topic):
    _db, events, _calls = no_topic
    ntfy.send("one", "a")
    ntfy.send("two", "b")
    assert [name for name, _ in events].count("ntfy_unconfigured") == 1


def test_blank_topic_counts_as_unset(no_topic, monkeypatch):
    _db, _events, calls = no_topic
    monkeypatch.setenv("NTFY_TOPIC", "   ")
    ntfy._runtime.cache_clear()
    ntfy.send("t", "b")
    assert calls == []


def test_send_with_topic_still_posts(no_topic, monkeypatch):
    db, events, _calls = no_topic
    monkeypatch.setenv("NTFY_TOPIC", "my-private-topic-123")
    ntfy._runtime.cache_clear()
    seen: list[str] = []

    class _Resp:
        status_code = 200

    monkeypatch.setattr(ntfy, "_post", lambda url, **kw: seen.append(url) or _Resp())
    ntfy.send("t", "b")
    assert seen == ["https://ntfy.sh/my-private-topic-123"]
    assert _rows(db)[0]["delivery_status"] == "sent"
    assert events == []


# ── #1328: the template placeholder is never a real topic ─────────────────────


def test_template_placeholder_topic_is_treated_as_unset(no_topic, monkeypatch: pytest.MonkeyPatch):
    """A stack seeded from the old template holds ``NTFY_TOPIC=your-ntfy-topic``: send nothing."""
    db, events, calls = no_topic
    monkeypatch.setattr(ntfy, "load_env", lambda: {"NTFY_TOPIC": "your-ntfy-topic"})
    ntfy._runtime.cache_clear()

    ntfy.send("Job at Acme", "/prep/acme", kind="prep_briefing_ready")

    assert calls == []
    assert [r["delivery_status"] for r in _rows(db)] == ["in_app_only"]
    assert [name for name, _ in events] == ["ntfy_unconfigured"]


def test_a_real_topic_is_kept(no_topic, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(ntfy, "load_env", lambda: {"NTFY_TOPIC": "findajob-abc123"})
    ntfy._runtime.cache_clear()
    assert ntfy._runtime()["ntfy_topic"] == "findajob-abc123"


def test_env_template_ships_no_topic():
    """data/.env.example seeds every new stack, so its topic must be empty."""
    template = Path(__file__).resolve().parent.parent / "data" / ".env.example"
    lines = [line for line in template.read_text().splitlines() if line.startswith("NTFY_TOPIC=")]
    assert lines == ["NTFY_TOPIC="]


def test_onboarding_fills_the_empty_template_topic():
    """Finalize still writes the user's topic into the now-empty template line."""
    from findajob.onboarding.injector import merge_env_content

    template = (Path(__file__).resolve().parent.parent / "data" / ".env.example").read_text()
    merged = merge_env_content(template, template, {"NTFY_TOPIC": "findajob-abc123"})
    assert [line for line in merged.splitlines() if line.startswith("NTFY_TOPIC=")] == ["NTFY_TOPIC=findajob-abc123"]


@pytest.mark.parametrize("placeholder", ["your-ntfy-topic", "your-topic-name"])
def test_placeholder_from_the_container_environment_is_unset(no_topic, monkeypatch: pytest.MonkeyPatch, placeholder):
    """Compose's env_file puts data/.env into the environment, so the placeholder can arrive there alone."""
    monkeypatch.setenv("NTFY_TOPIC", placeholder)
    ntfy._runtime.cache_clear()
    assert ntfy._runtime()["ntfy_topic"] == ""
