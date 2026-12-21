"""Tests for the first-triage dashboard banner + trigger route (#752).

Banner appears on /board/dashboard when:
- jobs table is empty
- ``data/.onboarding-complete`` sentinel exists AND mtime < 48h ago
- ``first_triage_banner_dismissed`` cookie is unset

Trigger-triage route POSTs to /board/trigger-triage, spawns the real
``scripts/triage.py`` subprocess in production. Tests monkeypatch Popen
to capture invocations without actually firing triage.
"""

from __future__ import annotations

import html
import os
import sqlite3
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from findajob import audit, config_loader
from findajob.onboarding import mark_complete
from findajob.web.app import create_app
from findajob.web.routes import board_actions


@pytest.fixture()
def popen_calls(monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
    calls: list[list[str]] = []

    class _FakePopen:
        pid = 99999

        def __init__(self, args: list[str], **_kw: object) -> None:
            calls.append(args)

    monkeypatch.setattr(board_actions.subprocess, "Popen", _FakePopen)
    return calls


@pytest.fixture()
def client(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    popen_calls: list[list[str]],
) -> TestClient:
    """Empty pipeline.db, onboarding-complete sentinel just written, no
    active_sources / spend-ceiling banners (to keep tests focused on the
    first-triage banner)."""
    from findajob.db.migrate import apply_pending
    from findajob.fetchers.adapters import registry

    db_path = tmp_path / "pipeline.db"
    conn = sqlite3.connect(str(db_path))
    try:
        apply_pending(conn)
    finally:
        conn.close()

    companies = tmp_path / "companies"
    companies.mkdir()

    # Set spend ceiling so the launch gate passes for trigger-triage tests
    ceiling_path = tmp_path / "config" / "spend_ceiling.txt"
    ceiling_path.parent.mkdir(parents=True, exist_ok=True)
    ceiling_path.write_text("50.00\n")
    monkeypatch.setattr(config_loader, "_SPEND_CEILING_PATH", ceiling_path)

    # Isolate active_sources banner from these tests
    active_path = tmp_path / "config" / "active_sources.txt"
    active_path.write_text("jobs-api14\n")
    monkeypatch.setattr(registry, "_active_sources_path", lambda: active_path)
    monkeypatch.setattr(
        registry,
        "_onboarding_complete_path",
        lambda: tmp_path / "data" / ".onboarding-complete",
    )

    monkeypatch.setattr(audit, "LOG_PATH", str(tmp_path / "events.jsonl"))
    monkeypatch.setattr("findajob.actions.BASE", str(tmp_path))  # the moved prep code reads actions.BASE (#1401)

    mark_complete(tmp_path)
    return TestClient(create_app(companies_root=companies, db_path=db_path, base_root=tmp_path))


def _sentinel(tmp_path: Path) -> Path:
    return tmp_path / "data" / ".onboarding-complete"


def _insert_job(db_path: Path) -> None:
    conn = sqlite3.connect(str(db_path))
    conn.execute(
        "INSERT INTO jobs (id, fingerprint, title, company, location, url, source, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, datetime('now'))",
        ("job-1", "fp1", "Test Engineer", "TestCo", "Remote", "http://x", "test"),
    )
    conn.commit()
    conn.close()


# ── banner present in the happy path ─────────────────────────────────────────


@pytest.mark.classic_pages
def test_banner_appears_on_fresh_dashboard(client: TestClient, tmp_path: Path) -> None:
    """Empty jobs + sentinel fresh + no cookie → banner renders."""
    resp = client.get("/board/dashboard")
    assert resp.status_code == 200
    assert "Your first triage hasn't run yet" in resp.text
    assert "Trigger triage now" in resp.text


# ── banner self-suppresses once jobs land ────────────────────────────────────


@pytest.mark.classic_pages
def test_banner_absent_when_jobs_table_has_rows(client: TestClient, tmp_path: Path) -> None:
    """First triage landed a row → banner self-suppresses (no logic needed)."""
    _insert_job(tmp_path / "pipeline.db")
    resp = client.get("/board/dashboard")
    assert resp.status_code == 200
    assert "Your first triage hasn't run yet" not in resp.text


# ── banner absent past the first-visit window ────────────────────────────────


@pytest.mark.classic_pages
def test_banner_absent_when_sentinel_older_than_48h(client: TestClient, tmp_path: Path) -> None:
    """Onboarding-sentinel mtime > 48h ago → banner suppressed (user past first-visit window)."""
    s = _sentinel(tmp_path)
    assert s.is_file()
    old = time.time() - 49 * 3600
    os.utime(s, (old, old))
    resp = client.get("/board/dashboard")
    assert resp.status_code == 200
    assert "Your first triage hasn't run yet" not in resp.text


# ── banner absent when sentinel missing ──────────────────────────────────────


def test_banner_absent_when_sentinel_missing(client: TestClient, tmp_path: Path) -> None:
    """No sentinel → no banner (would-be redirected to /onboarding/ in prod;
    in tests we just confirm the helper doesn't crash and returns no banner)."""
    _sentinel(tmp_path).unlink()
    # The onboarding-guard would normally 307; create_app's test bypass
    # depends on the sentinel — recreate then immediately remove only for
    # the banner-state check. Re-add and prove no banner is rendered
    # despite sentinel briefly existing.
    mark_complete(tmp_path)  # restore for the guard
    _sentinel(tmp_path).unlink()  # remove again to test the helper edge case
    resp = client.get("/board/dashboard", follow_redirects=False)
    # If the guard redirects, that's expected behavior. If not, banner absent.
    if resp.status_code == 307:
        assert "/onboarding/" in resp.headers.get("location", "")
    else:
        assert "Your first triage hasn't run yet" not in resp.text


# ── banner absent when dismiss cookie set ────────────────────────────────────


@pytest.mark.classic_pages
def test_banner_absent_when_dismiss_cookie_set(client: TestClient) -> None:
    """Cookie suppresses even within the first-visit window."""
    client.cookies.set("first_triage_banner_dismissed", "1")
    resp = client.get("/board/dashboard")
    assert resp.status_code == 200
    assert "Your first triage hasn't run yet" not in resp.text


# ── dismiss redirect ─────────────────────────────────────────────────────────


@pytest.mark.classic_pages
def test_dismiss_redirect_sets_cookie(client: TestClient) -> None:
    """?dismiss_first_triage_banner=1 → 303 + cookie set."""
    resp = client.get("/board/dashboard?dismiss_first_triage_banner=1", follow_redirects=False)
    assert resp.status_code == 303
    assert "first_triage_banner_dismissed" in resp.headers.get("set-cookie", "")


# ── trigger-triage route ─────────────────────────────────────────────────────


def test_trigger_triage_route_returns_303_and_spawns_subprocess(
    client: TestClient,
    popen_calls: list[list[str]],
) -> None:
    """POST → 303 to dashboard with triage_launched flag; Popen invoked with triage.py."""
    resp = client.post("/board/trigger-triage", follow_redirects=False)
    assert resp.status_code == 303
    assert resp.headers.get("location") == "/board/dashboard?triage_launched=1"
    assert len(popen_calls) == 1
    assert any("triage.py" in arg for arg in popen_calls[0])


def test_trigger_triage_blocked_by_spend_ceiling_refusal(
    client: TestClient,
    tmp_path: Path,
    popen_calls: list[list[str]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Ceiling reached → 402, no subprocess spawn."""
    from findajob import cost_rollups, spend_ceiling
    from findajob.notifications import ntfy

    # The refusal fires a spend-ceiling alert through ntfy.send(). Stub the
    # transport so the test never reaches ntfy.sh, whatever topic the machine
    # has configured, and clear the once-per-month dedupe set so the result
    # does not depend on which test ran earlier. The assertion below is about
    # the 402 and the missing triage spawn, not about alert delivery.
    class _OkResponse:
        status_code = 200

    monkeypatch.setattr(ntfy, "_post", lambda *_a, **_kw: _OkResponse())
    monkeypatch.setattr(spend_ceiling, "_alerts_fired", set())

    # Force the launch gate to refuse by setting a tiny ceiling and a big sum.
    ceiling_path = tmp_path / "config" / "spend_ceiling.txt"
    ceiling_path.write_text("1.00\n")
    # Insert a cost_log row exceeding the ceiling
    conn = sqlite3.connect(str(tmp_path / "pipeline.db"))
    conn.execute("INSERT INTO cost_log (operation, model, cost_usd) VALUES ('test', 'test-model', 5.00)")
    conn.commit()
    conn.close()
    # Confirm rollup sees it
    _ = cost_rollups  # silence unused import

    resp = client.post("/board/trigger-triage", follow_redirects=False)
    assert resp.status_code == 402
    assert len(popen_calls) == 0


# ── triage_launched query param ──────────────────────────────────────────────


@pytest.mark.classic_pages
def test_triage_launched_renders_confirmation_copy(client: TestClient) -> None:
    """After 303 to ?triage_launched=1 → banner shows 'Triage started' copy."""
    resp = client.get("/board/dashboard?triage_launched=1")
    assert resp.status_code == 200
    assert "Triage started" in resp.text
    # And the trigger button is NOT shown again in the confirmation state
    assert resp.text.count("Trigger triage now") == 0


# ── the search pause (#1467) ─────────────────────────────────────────────────

NOT_UPDATING = "Your search is paused, so this won't update until you resume it."


def _pause(tmp_path: Path) -> None:
    (tmp_path / "config").mkdir(exist_ok=True)
    (tmp_path / "config" / "search_pause.json").write_text('{"paused_since": "2026-03-01T00:00:00+00:00"}\n')


@pytest.mark.classic_pages
def test_banner_while_paused_says_it_will_not_update_and_hides_the_trigger(client: TestClient, tmp_path: Path) -> None:
    _pause(tmp_path)
    resp = client.get("/board/dashboard")
    assert resp.status_code == 200
    assert "Your first triage hasn't run yet" in resp.text
    assert NOT_UPDATING in html.unescape(resp.text)
    assert "Nightly run scheduled for" not in resp.text
    assert "Scheduled run not configured" not in resp.text
    assert "Trigger triage now" not in resp.text
    assert "/board/trigger-triage" not in resp.text


@pytest.mark.classic_pages
def test_banner_when_not_paused_keeps_the_schedule_line_and_the_trigger(client: TestClient) -> None:
    resp = client.get("/board/dashboard")
    assert NOT_UPDATING not in resp.text
    assert "Trigger triage now" in resp.text
    assert "Nightly run scheduled for" in resp.text or "Scheduled run not configured" in resp.text
