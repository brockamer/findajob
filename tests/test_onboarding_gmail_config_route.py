"""Tests for /onboarding/gmail-config/{session_id}/* (#407).

The gmail-config gate sits between feed-config (optional, upstream) and the
connections gate (#571, terminal, downstream). /finish preserves the #407
invariant that an IMAP test must have passed before the gate releases; on
success it hands off to the connections gate which writes the sentinel.
The sentinel is no longer written from this route.
"""

from __future__ import annotations

import base64
from dataclasses import replace
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from findajob import gmail_imap
from findajob.web.app import create_app
from tests.conftest import init_test_db


@pytest.fixture(autouse=True)
def _no_sign_in_pair(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in ("FINDAJOB_AUTH_USER", "FINDAJOB_AUTH_PASS", "FINDAJOB_WEB_URL", "FINDAJOB_GMAIL_LINK_ALLOW_HTTP"):
        monkeypatch.delenv(key, raising=False)


@pytest.fixture
def base_root(tmp_path: Path) -> Path:
    (tmp_path / "data").mkdir()
    (tmp_path / "companies").mkdir()
    (tmp_path / "candidate_context").mkdir()
    (tmp_path / "config").mkdir()
    db_path = tmp_path / "data" / "pipeline.db"
    init_test_db(db_path)
    return tmp_path


@pytest.fixture
def client(base_root: Path, monkeypatch: pytest.MonkeyPatch) -> TestClient:
    # Route gmail_imap config/state writes into the test base_root so we don't
    # poison whatever's installed at the repo's real config/ path.
    monkeypatch.setattr(gmail_imap, "GMAIL_CONFIG_PATH", str(base_root / "config" / "gmail.json"))
    monkeypatch.setattr(gmail_imap, "GMAIL_STATE_PATH", str(base_root / "config" / "gmail_state.json"))
    app = create_app(
        companies_root=base_root / "companies",
        db_path=base_root / "data" / "pipeline.db",
        base_root=base_root,
    )
    return TestClient(app, follow_redirects=False)


SID = "test-session-id"


def test_get_renders_onboarding_wrapper_around_existing_card(client: TestClient) -> None:
    """The gate page extends base.html, includes the existing _card.html, and
    surfaces the onboarding-specific Skip + Continue buttons."""
    response = client.get(f"/onboarding/gmail-config/{SID}/")
    assert response.status_code == 200
    body = response.text
    # Onboarding wrapper copy
    assert "Set up Gmail job-alert ingestion" in body
    # 2FA prereq guidance is surfaced
    assert "myaccount.google.com" in body
    # Existing _card.html is included (form posts to /config/gmail/save)
    assert "/config/gmail/save" in body
    # Skip + Continue buttons target the gate's POST endpoints
    assert f"/onboarding/gmail-config/{SID}/skip" in body
    assert f"/onboarding/gmail-config/{SID}/finish" in body
    assert "Continue →" in body or "Continue &rarr;" in body
    assert "dashboard" not in body.lower()


def test_get_does_not_render_saved_app_password(client: TestClient) -> None:
    """The gate includes the same card as /config/gmail/, so the saved app
    password must stay out of this page too."""
    cfg = gmail_imap.GmailConfig(
        address="someone@example.com",
        app_password="abcdefghijklmnop",
        sender_allowlist=["jobalerts-noreply@linkedin.com"],
        configured_at="2026-05-04T00:00:00Z",
    )
    gmail_imap.save_config(cfg)
    response = client.get(f"/onboarding/gmail-config/{SID}/")
    assert response.status_code == 200
    assert "someone@example.com" in response.text
    assert "abcdefghijklmnop" not in response.text


def test_post_skip_redirects_to_connections_gate_without_writing_sentinel(client: TestClient, base_root: Path) -> None:
    """Skip is always allowed — it hands off to the connections gate, which
    is responsible for writing the sentinel. Skipping here must not write the
    sentinel itself."""
    assert not (base_root / "data" / ".onboarding-complete").exists()
    response = client.post(f"/onboarding/gmail-config/{SID}/skip")
    assert response.status_code == 303
    assert response.headers["location"] == f"/onboarding/connections/{SID}/"
    assert not (base_root / "data" / ".onboarding-complete").exists()


def test_post_finish_blocked_when_no_config(client: TestClient, base_root: Path) -> None:
    """Without a saved gmail.json, /finish must NOT write the sentinel.  The
    user gets a 400 with a pointer to either save+test or skip."""
    response = client.post(f"/onboarding/gmail-config/{SID}/finish")
    assert response.status_code == 400
    assert "Enter your Gmail address and app password and click Save" in response.text
    assert not (base_root / "data" / ".onboarding-complete").exists()


def test_post_finish_blocked_when_test_not_run(client: TestClient, base_root: Path) -> None:
    """Saved config without a successful test run must be rejected."""
    cfg = gmail_imap.GmailConfig(
        address="someone@example.com",
        app_password="abcdefghijklmnop",
        sender_allowlist=["jobalerts-noreply@linkedin.com"],
        configured_at="2026-05-04T00:00:00Z",
    )
    gmail_imap.save_config(cfg)
    # No test run yet → state.last_login_at is None
    response = client.post(f"/onboarding/gmail-config/{SID}/finish")
    assert response.status_code == 400
    assert "been able to sign in to your Gmail yet" in response.text
    assert not (base_root / "data" / ".onboarding-complete").exists()


def test_post_finish_blocked_when_test_failed(client: TestClient, base_root: Path) -> None:
    """Saved config + last_error=auth_failed must be rejected."""
    cfg = gmail_imap.GmailConfig(
        address="someone@example.com",
        app_password="abcdefghijklmnop",
        sender_allowlist=["jobalerts-noreply@linkedin.com"],
        configured_at="2026-05-04T00:00:00Z",
    )
    gmail_imap.save_config(cfg)
    state = gmail_imap.load_state()
    gmail_imap.save_state(replace(state, last_error="auth_failed"))

    response = client.post(f"/onboarding/gmail-config/{SID}/finish")
    assert response.status_code == 400
    assert "been able to sign in to your Gmail yet" in response.text
    assert not (base_root / "data" / ".onboarding-complete").exists()


def test_post_finish_advances_to_connections_gate_when_test_passed(client: TestClient, base_root: Path) -> None:
    """Saved config + state.last_login_at set + no error → /finish redirects
    to the connections gate. The sentinel is not written here — that
    responsibility moved to the connections gate (#571)."""
    cfg = gmail_imap.GmailConfig(
        address="someone@example.com",
        app_password="abcdefghijklmnop",
        sender_allowlist=["jobalerts-noreply@linkedin.com"],
        configured_at="2026-05-04T00:00:00Z",
    )
    gmail_imap.save_config(cfg)
    state = gmail_imap.load_state()
    gmail_imap.save_state(replace(state, last_login_at="2026-05-04T00:01:00Z", last_error=None))

    response = client.post(f"/onboarding/gmail-config/{SID}/finish")
    assert response.status_code == 303
    assert response.headers["location"] == f"/onboarding/connections/{SID}/"
    assert not (base_root / "data" / ".onboarding-complete").exists()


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
    """?voice_redact_failed=1 → amber banner with retry guidance renders inline (#634)."""
    response = client.get(f"/onboarding/gmail-config/{SID}/?voice_redact_failed=1")
    assert response.status_code == 200
    body = response.text
    assert _GENERAL_BANNER in _banner_text(body)
    assert "paste them when asked" in body
    assert "too much text" not in body
    assert "/onboarding/?mode=rerun" in body


def test_get_surfaces_the_too_long_banner_when_the_flag_is_2(client: TestClient) -> None:
    """?voice_redact_failed=2 → the banner asks for a shorter paste (#1146)."""
    response = client.get(f"/onboarding/gmail-config/{SID}/?voice_redact_failed=2")
    assert response.status_code == 200
    body = response.text
    assert _TOO_LONG_BANNER in _banner_text(body)
    assert "paste fewer words, up to about 8,000" in body
    assert "/onboarding/?mode=rerun" in body
    assert "paste them when asked" not in body


def test_get_omits_voice_redact_warning_when_query_param_absent(client: TestClient) -> None:
    """Default page render does NOT include the warning banner."""
    response = client.get(f"/onboarding/gmail-config/{SID}/")
    assert response.status_code == 200
    assert "writing samples weren" not in response.text


def test_gate_renders_link_panel(base_root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FINDAJOB_AUTH_USER", "admin")
    monkeypatch.setenv("FINDAJOB_AUTH_PASS", "correct-horse-9")
    monkeypatch.setattr(gmail_imap, "GMAIL_CONFIG_PATH", str(base_root / "config" / "gmail.json"))
    monkeypatch.setattr(gmail_imap, "GMAIL_STATE_PATH", str(base_root / "config" / "gmail_state.json"))
    app = create_app(
        companies_root=base_root / "companies",
        db_path=base_root / "data" / "pipeline.db",
        base_root=base_root,
    )
    token = base64.b64encode(b"admin:correct-horse-9").decode()
    authed = TestClient(app, base_url="https://testserver", headers={"Authorization": f"Basic {token}"})
    body = authed.get(f"/onboarding/gmail-config/{SID}/").text
    assert 'id="gmail-link-panel"' in body
    assert "Let someone else connect their Gmail" in body
    assert "Create link" in body
    assert "No link sent yet." in body


def test_gate_panel_says_set_sign_in_first_without_pair(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    body = client.get(f"/onboarding/gmail-config/{SID}/").text
    assert 'id="gmail-link-panel"' in body
    assert "Set a sign-in for this instance first." in body
    assert "Create link" not in body


def test_finish_error_rerender_has_no_link_panel(client: TestClient) -> None:
    response = client.post(f"/onboarding/gmail-config/{SID}/finish")
    assert response.status_code == 400
    assert 'id="gmail-link-panel"' not in response.text
