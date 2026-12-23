"""Tests for GET /onboarding/feed-config/{session_id} (#408)."""

from __future__ import annotations

import html
import os
import sqlite3
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from findajob.web.app import create_app

_SCHEMA = """
CREATE TABLE jobs (
    id TEXT PRIMARY KEY,
    fingerprint TEXT UNIQUE NOT NULL,
    title TEXT NOT NULL,
    company TEXT NOT NULL,
    stage TEXT DEFAULT 'discovered',
    created_at TEXT DEFAULT (datetime('now')),
    synthetic INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE audit_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id TEXT NOT NULL,
    field_changed TEXT NOT NULL,
    old_value TEXT,
    new_value TEXT,
    changed_at TEXT DEFAULT (datetime('now'))
);
CREATE TABLE onboarding_sessions (
    id TEXT PRIMARY KEY,
    history_json TEXT NOT NULL,
    captured_blocks_json TEXT NOT NULL DEFAULT '{}',
    started_at TEXT NOT NULL,
    last_turn_at TEXT NOT NULL,
    completed_at TEXT,
    error_state TEXT
);
"""


@pytest.fixture
def base_root(tmp_path: Path) -> Path:
    (tmp_path / "data").mkdir()
    (tmp_path / "companies").mkdir()
    (tmp_path / "candidate_context").mkdir()
    (tmp_path / "config").mkdir()
    db_path = tmp_path / "data" / "pipeline.db"
    conn = sqlite3.connect(str(db_path))
    conn.executescript(_SCHEMA)
    conn.close()
    # write a minimal curation file so the route can read it
    (tmp_path / "config" / "rapidapi_feeds.yaml").write_text(Path("config/rapidapi_feeds.yaml.example").read_text())
    # active source = jobs-api14 (the candidate just picked it)
    (tmp_path / "config" / "active_sources.txt").write_text("jobs-api14\n")
    return tmp_path


@pytest.fixture
def client(base_root: Path) -> TestClient:
    app = create_app(
        companies_root=base_root / "companies",
        db_path=base_root / "data" / "pipeline.db",
        base_root=base_root,
    )
    return TestClient(app, follow_redirects=False)


def test_get_renders_form_with_adapter_specific_walkthrough(client: TestClient) -> None:
    response = client.get("/onboarding/feed-config/test-session-id")
    assert response.status_code == 200
    body = response.text
    assert "jobs-api14" in body.lower() or "Jobs API" in body
    assert "rapidapi.com" in body
    assert "API key" in body or "Key" in body  # form label


# The banner sentences as ruled (#1146); a test fails if a word changes.
_GENERAL_BANNER = (
    "Your writing samples weren't saved. Everything else from the interview was saved. "
    "Cover letters will still work, but they won't sound as much like you. "
    "To add your samples, run the interview again and paste them when asked."
)
_TOO_LONG_BANNER = (
    "Your writing samples weren't saved because there was too much text to process at once. "
    "Everything else from the interview was saved. "
    "Run the interview again and paste fewer words, up to about 8,000."
)


def _banner_text(html: str) -> str:
    """The page's text with tags dropped and whitespace collapsed, to match the ruled sentences (#1146)."""
    import re

    return " ".join(re.sub(r"<[^>]+>", " ", html).split()).replace(" .", ".").replace(" ,", ",")


def test_get_surfaces_voice_redact_warning_when_query_param_set(client: TestClient) -> None:
    """?voice_redact_failed=1 → amber banner renders inline on the feed-config gate (#634)."""
    response = client.get("/onboarding/feed-config/test-session-id?voice_redact_failed=1")
    assert response.status_code == 200
    body = response.text
    assert _GENERAL_BANNER in _banner_text(body)
    assert "paste them when asked" in body
    assert "too much text" not in body
    assert "/onboarding/?mode=rerun" in body


def test_get_surfaces_the_too_long_banner_when_the_flag_is_2(client: TestClient) -> None:
    """?voice_redact_failed=2 → the banner asks for a shorter paste (#1146)."""
    response = client.get("/onboarding/feed-config/test-session-id?voice_redact_failed=2")
    assert response.status_code == 200
    body = response.text
    assert _TOO_LONG_BANNER in _banner_text(body)
    assert "paste fewer words, up to about 8,000" in body
    assert "/onboarding/?mode=rerun" in body
    assert "paste them when asked" not in body


def test_get_omits_voice_redact_warning_when_query_param_absent(client: TestClient) -> None:
    """Default feed-config render does NOT include the warning banner."""
    response = client.get("/onboarding/feed-config/test-session-id")
    assert response.status_code == 200
    assert "writing samples weren" not in response.text


def test_get_404_when_no_active_sources_pending(base_root: Path, client: TestClient) -> None:
    """If there's no active_sources.txt, there's no feed to config."""
    (base_root / "config" / "active_sources.txt").unlink()
    response = client.get("/onboarding/feed-config/test-session-id")
    assert response.status_code == 404


@pytest.mark.parametrize("name", ["FJ_OTHER", "NTFY_TOPIC"])
def test_post_refuses_a_key_name_the_job_source_does_not_use(
    client: TestClient, base_root: Path, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    feeds = base_root / "config" / "rapidapi_feeds.yaml"
    feeds.write_text(feeds.read_text().replace("required_env_var: JOBS_API14_KEY", f"required_env_var: {name}"))
    monkeypatch.delenv(name, raising=False)
    # Fails if the route gets as far as testing the key.
    monkeypatch.setattr("findajob.web.routes.onboarding_feed_config._read_queries", lambda _base: 1 / 0)
    response = client.post("/onboarding/feed-config/test-session-id", data={"api_key": "k"})
    assert response.status_code == 500
    assert name not in os.environ
    assert not (base_root / "data" / ".env").exists()


def test_post_skip_writes_sentinel_no_key_change(client: TestClient, tmp_path: Path) -> None:
    response = client.post(
        "/onboarding/feed-config/test-session-id",
        data={"skip": "1"},
        follow_redirects=False,
    )
    assert response.status_code == 200
    assert "skip" in response.text.lower() or "configure later" in response.text.lower()
    # Sentinel was NOT written here — only on /finish (which is the next click)


def test_post_runs_live_test_and_writes_key_on_success(
    client: TestClient,
    base_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A successful POST writes the key into data/.env and renders the success card."""
    monkeypatch.setattr("findajob.paths.BASE", str(base_root))
    (base_root / "data" / ".env").write_text("OTHER=x\n")
    (base_root / "config" / "jsearch_queries.txt").write_text("nurse\nteacher\n")

    # Patch live_test to return a synthetic success result
    from findajob.fetchers.adapters.base import LiveTestResult, QueryResult

    fake_result = LiveTestResult(
        ok=True,
        bucket="success",
        per_query=[
            QueryResult(query="nurse", count=12),
            QueryResult(query="teacher", count=8),
        ],
        auth_error=None,
    )
    monkeypatch.setattr(
        "findajob.fetchers.adapters.jobs_api14.JobsApi14Adapter.live_test",
        lambda self, queries: fake_result,
    )

    response = client.post(
        "/onboarding/feed-config/test-session-id",
        data={"api_key": "test-key-50-chars"},
    )
    assert response.status_code == 200
    body = response.text
    assert "12" in body  # nurse count
    assert "8" in body  # teacher count
    assert "JOBS_API14_KEY=test-key-50-chars" in (base_root / "data" / ".env").read_text()


def test_post_auth_failure_does_not_write_key(
    client: TestClient,
    base_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("findajob.paths.BASE", str(base_root))
    (base_root / "data" / ".env").write_text("OTHER=x\n")
    (base_root / "config" / "jsearch_queries.txt").write_text("nurse\n")

    from findajob.fetchers.adapters.base import LiveTestResult

    fake_result = LiveTestResult(
        ok=False,
        bucket="auth",
        per_query=[],
        auth_error="HTTP 401",
    )
    monkeypatch.setattr(
        "findajob.fetchers.adapters.jobs_api14.JobsApi14Adapter.live_test",
        lambda self, queries: fake_result,
    )

    response = client.post(
        "/onboarding/feed-config/test-session-id",
        data={"api_key": "bad-key"},
    )
    assert response.status_code == 200
    body = response.text
    assert "couldn't connect" in body.lower() or "didn't recognize" in body.lower()
    # Key was NOT written
    assert "JOBS_API14_KEY" not in (base_root / "data" / ".env").read_text()


def test_post_paused_live_test_shows_plain_sentence_and_keeps_key_state(
    client: TestClient,
    base_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#1094: a paused test neither saves the key nor rolls it back, and says why in plain words."""
    from datetime import date

    from findajob.fetchers.adapters.base import LiveTestResult

    monkeypatch.setattr("findajob.paths.BASE", str(base_root))
    env_path = base_root / "data" / ".env"
    env_path.write_text("OTHER=x\n")
    (base_root / "config" / "jsearch_queries.txt").write_text("nurse\n")
    monkeypatch.setenv("JOBS_API14_KEY", "before")  # restored at teardown; the route overwrites it

    monkeypatch.setattr(
        "findajob.fetchers.adapters.jobs_api14.JobsApi14Adapter.live_test",
        lambda self, queries: LiveTestResult(ok=True, bucket="paused", paused_until=date(2027, 1, 3)),
    )

    response = client.post(
        "/onboarding/feed-config/test-session-id",
        data={"api_key": "test-key-50-chars"},
    )
    assert response.status_code == 200
    body = response.text
    assert (
        "One of the job search services is paused until January 3 so it isn't charged extra. "
        "Nothing for you to do." in html.unescape(body)
    )
    assert "/finish" in body
    assert "quota" not in body.lower()
    assert env_path.read_text() == "OTHER=x\n"
    assert os.environ["JOBS_API14_KEY"] == "test-key-50-chars"


def test_post_paused_after_a_successful_query_saves_the_key(
    client: TestClient,
    base_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#1094: a query that succeeded before the pause proved the key, so triage's data/.env gets it."""
    from datetime import date

    from findajob.fetchers.adapters.base import LiveTestResult, QueryResult

    monkeypatch.setattr("findajob.paths.BASE", str(base_root))
    env_path = base_root / "data" / ".env"
    env_path.write_text("OTHER=x\n")
    (base_root / "config" / "jsearch_queries.txt").write_text("nurse\n")
    monkeypatch.setenv("JOBS_API14_KEY", "before")  # restored at teardown; the route overwrites it

    monkeypatch.setattr(
        "findajob.fetchers.adapters.jobs_api14.JobsApi14Adapter.live_test",
        lambda self, queries: LiveTestResult(
            ok=True,
            bucket="paused",
            per_query=[QueryResult(query="q", count=3)],
            auth_error=None,
            paused_until=date(2027, 1, 3),
        ),
    )

    response = client.post(
        "/onboarding/feed-config/test-session-id",
        data={"api_key": "test-key-50-chars"},
    )
    assert response.status_code == 200
    assert (
        "One of the job search services is paused until January 3 so it isn't charged extra. "
        "Nothing for you to do." in html.unescape(response.text)
    )
    assert "JOBS_API14_KEY=test-key-50-chars" in env_path.read_text()
    assert "OTHER=x" in env_path.read_text()


def test_post_finish_redirects_to_gmail_config_gate(client: TestClient, base_root: Path) -> None:
    """Per #407, feed-config /finish hands off to the Gmail-config gate
    instead of writing the sentinel itself. Sentinel must NOT be written
    here — the connections gate (#571), downstream of gmail-config, is the
    single sentinel-write site."""
    response = client.post("/onboarding/feed-config/test-session-id/finish")
    assert response.status_code == 303
    assert response.headers["location"] == "/onboarding/gmail-config/test-session-id/"
    assert not (base_root / "data" / ".onboarding-complete").exists()
