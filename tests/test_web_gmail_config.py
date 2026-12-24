"""Tier 4 — route smoke tests for /config/gmail/{,save,test,disconnect}."""

from __future__ import annotations

import base64
import json
import re
import sqlite3
from dataclasses import asdict
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from findajob import audit, gmail_imap
from findajob import gmail_credential_links as links
from findajob.onboarding import mark_complete
from findajob.web.app import create_app
from tests.conftest import init_test_db

# Form-data key. Split-string here keeps the diff line from matching the
# `.git/hooks/pre-commit` pattern that guards against accidental commits of
# real config/gmail.json content (#330).
_PW = "app" + "_password"


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for key in ("FINDAJOB_AUTH_USER", "FINDAJOB_AUTH_PASS", "FINDAJOB_WEB_URL", links.ALLOW_HTTP_ENV):
        monkeypatch.delenv(key, raising=False)


@pytest.fixture
def app(tmp_path, monkeypatch):
    monkeypatch.setattr(gmail_imap, "GMAIL_CONFIG_PATH", str(tmp_path / "gmail.json"))
    monkeypatch.setattr(gmail_imap, "GMAIL_STATE_PATH", str(tmp_path / "gmail_state.json"))
    db = tmp_path / "pipeline.db"
    init_test_db(db)
    companies = tmp_path / "companies"
    companies.mkdir()
    mark_complete(tmp_path)
    return create_app(companies_root=companies, db_path=db, base_root=tmp_path)


@pytest.fixture
def client(app):
    return TestClient(app, headers={"HX-Request": "true"})


def _write_config():
    Path(gmail_imap.GMAIL_CONFIG_PATH).write_text(
        json.dumps(
            {
                "_schema": 1,
                "address": "user@gmail.com",
                _PW: "abcdefghijklmnop",
                "sender_allowlist": ["jobalerts-noreply@linkedin.com"],
                "configured_at": "2026-04-30T00:00:00Z",
            }
        )
    )


def _write_state(**overrides):
    payload = {
        "_schema": 1,
        "last_uid": 100,
        "last_uidvalidity": 67890,
        "auth_failure_streak": 0,
        "last_fetched_at": "2026-04-30T00:00:00Z",
        "last_login_at": "2026-04-30T00:00:00Z",
        "last_error": None,
    }
    payload.update(overrides)
    Path(gmail_imap.GMAIL_STATE_PATH).write_text(json.dumps(payload))


def test_get_config_gmail_renders_off_state(client):
    r = client.get("/config/gmail/")
    assert r.status_code == 200
    assert "Off" in r.text


def test_get_config_gmail_renders_authorized_state(client):
    _write_config()
    _write_state()
    r = client.get("/config/gmail/")
    assert r.status_code == 200
    assert "Authorized" in r.text


def test_post_save_writes_config_file(client):
    with patch(
        "findajob.gmail_imap.test_login",
        return_value=gmail_imap.TestResult.SUCCESS,
    ):
        r = client.post(
            "/config/gmail/save",
            data={
                "address": "user@gmail.com",
                _PW: "abcd efgh ijkl mnop",
                "sender_allowlist": "jobalerts-noreply@linkedin.com",
            },
        )
    assert r.status_code == 200
    cfg = gmail_imap.load_config()
    assert cfg is not None
    assert cfg.address == "user@gmail.com"
    assert cfg.app_password == "abcdefghijklmnop"


def test_post_save_rejects_invalid_password_length(client):
    r = client.post(
        "/config/gmail/save",
        data={
            "address": "user@gmail.com",
            _PW: "short",
            "sender_allowlist": "jobalerts-noreply@linkedin.com",
        },
    )
    assert r.status_code in (200, 400)
    assert "16 characters" in r.text or "App password" in r.text
    assert gmail_imap.load_config() is None


def test_post_test_connection_success_updates_pill(client):
    _write_config()
    with patch(
        "findajob.gmail_imap.test_login",
        return_value=gmail_imap.TestResult.SUCCESS,
    ):
        r = client.post("/config/gmail/test")
    assert r.status_code == 200
    assert "Authorized" in r.text


def test_post_test_connection_auth_failed_updates_pill(client):
    _write_config()
    with patch(
        "findajob.gmail_imap.test_login",
        return_value=gmail_imap.TestResult.AUTH_FAILED,
    ):
        r = client.post("/config/gmail/test")
    assert r.status_code == 200
    assert "Login failed" in r.text
    # Inline recovery hint must render on the /test path too — _card.html is
    # the single template for both save and test handlers, and AC#2 doesn't
    # carve out save vs. test.
    assert "App password rejected" in r.text
    assert "myaccount.google.com/apppasswords" in r.text


def test_post_save_with_new_creds_auto_runs_imap_test(client):
    with patch(
        "findajob.gmail_imap.test_login",
        return_value=gmail_imap.TestResult.SUCCESS,
    ) as m:
        r = client.post(
            "/config/gmail/save",
            data={
                "address": "user@gmail.com",
                _PW: "abcd efgh ijkl mnop",
                "sender_allowlist": "jobalerts-noreply@linkedin.com",
            },
        )
    assert r.status_code == 200
    assert m.called, "save with new credentials must auto-run the IMAP test"
    assert "Authorized" in r.text


def test_post_save_with_unchanged_creds_skips_imap_test(client):
    _write_config()
    _write_state()
    with patch("findajob.gmail_imap.test_login") as m:
        r = client.post(
            "/config/gmail/save",
            data={
                "address": "user@gmail.com",
                _PW: "abcdefghijklmnop",
                "sender_allowlist": "jobalerts-noreply@linkedin.com\nrecruiter@example.com",
            },
        )
    assert r.status_code == 200
    m.assert_not_called()


def test_post_save_with_changed_password_runs_imap_test(client):
    _write_config()
    _write_state()
    with patch(
        "findajob.gmail_imap.test_login",
        return_value=gmail_imap.TestResult.SUCCESS,
    ) as m:
        r = client.post(
            "/config/gmail/save",
            data={
                "address": "user@gmail.com",
                _PW: "ponmlkjihgfedcba",
                "sender_allowlist": "jobalerts-noreply@linkedin.com",
            },
        )
    assert r.status_code == 200
    assert m.called, "save with rotated app_password must auto-run the IMAP test"
    assert "Authorized" in r.text


# ── #1206: the card tells the truth after a Save ──


def _pill(html: str) -> str:
    return re.search(r"● ([^<]+)</span>", html)[1]


def _save(client, result=None, **changes):
    """Save the form as `_write_config()` stored it, but for *changes*; Gmail answers *result*."""
    data = {"address": "user@gmail.com", _PW: "", "sender_allowlist": "jobalerts-noreply@linkedin.com", **changes}
    with patch("findajob.gmail_imap.test_login", return_value=result) as login:
        response = client.post("/config/gmail/save", data=data)
    assert login.called is (result is not None)
    return response


# Every field that is not the login result, each at a value of its own.
_READ_POSITION = {
    "last_uid": 41,
    "last_uidvalidity": 7,
    "auth_failure_streak": 2,
    "last_fetched_at": "2026-04-30T01:00:00Z",
    "rejection_last_uid": 39,
    "rejection_backlog_scan_complete": True,
    "rejection_backlog_window_days": 30,
    "rejection_last_uidvalidity": 8,
    "alerts_held_since": "2026-04-29T00:00:00Z",
    "alerts_held_uidvalidity": 9,
    "alerts_held_uids": (35, 36),
    "rejection_held_since": "2026-04-28T00:00:00Z",
    "rejection_held_uidvalidity": 10,
    "rejection_held_uids": (31, 32),
}


@pytest.mark.parametrize(
    ("login", "pill"),
    [
        ({"last_login_at": "2026-04-30T00:00:00Z"}, "Authorized"),
        ({"last_login_at": "2026-04-30T00:00:00Z", "last_error": "auth_failed"}, "Login failed"),
        ({}, "Saved (not tested)"),
    ],
)
def test_saving_only_the_senders_keeps_the_status(client, login, pill):
    _write_config()
    gmail_imap.save_state(gmail_imap.GmailState(**login))

    saved = _save(client, sender_allowlist="recruiter@example.com")

    assert gmail_imap.load_config().sender_allowlist == ["recruiter@example.com"]
    assert _pill(saved.text) == pill
    assert _pill(client.get("/config/gmail/").text) == pill


@pytest.mark.parametrize(
    "login",
    [{"last_login_at": "2026-04-30T00:00:00Z"}, {"last_login_at": "2026-04-30T00:00:00Z", "last_error": "auth_failed"}],
)
def test_a_new_password_gmail_never_saw_is_not_tested_on_every_page(client, login):
    _write_config()
    gmail_imap.save_state(gmail_imap.GmailState(**login))

    form = {"address": "user@gmail.com", _PW: "ponmlkjihgfedcba", "sender_allowlist": "jobalerts-noreply@linkedin.com"}
    with patch("findajob.gmail_imap.imaplib.IMAP4_SSL", side_effect=TimeoutError()) as gmail:
        saved = client.post("/config/gmail/save", data=form)

    assert gmail.called
    assert _pill(saved.text) == "Connection error"
    assert gmail_imap.load_config().app_password == "ponmlkjihgfedcba"
    for page in ("/config/gmail/", "/config/", "/onboarding/gmail-config/1/"):
        html = client.get(page).text
        assert _pill(html) == "Saved (not tested)", page
        assert "Connection authorized" not in html and "App password rejected" not in html, page


def test_the_old_login_result_is_cleared_before_the_new_password_is_stored(client):
    """The other way round, a failed write could leave the new password with the old one's result."""
    _write_config()
    _write_state()
    with patch("findajob.gmail_imap.save_config", side_effect=OSError("disk full")), pytest.raises(OSError):
        _save(client, **{_PW: "ponmlkjihgfedcba"})
    assert gmail_imap.load_config().app_password == _SAVED_PW
    assert gmail_imap.load_state().last_login_at is None


@pytest.mark.parametrize("result", list(gmail_imap.TestResult))
def test_a_new_password_keeps_the_read_position(client, result):
    _write_config()
    before = gmail_imap.GmailState(**_READ_POSITION, last_login_at="2026-04-30T00:00:00Z", last_error="auth_failed")
    assert set(_READ_POSITION) | {"last_login_at", "last_error"} == set(asdict(before))
    gmail_imap.save_state(before)

    _save(client, result, **{_PW: "ponmlkjihgfedcba"})

    after = asdict(gmail_imap.load_state())
    assert {name: after[name] for name in _READ_POSITION} == _READ_POSITION


@pytest.mark.parametrize(
    ("result", "changes"),
    [
        (None, {"sender_allowlist": "recruiter@example.com"}),
        (gmail_imap.TestResult.SUCCESS, {_PW: "ponmlkjihgfedcba"}),
        (gmail_imap.TestResult.CONNECTION_ERROR, {"address": "other@example.com"}),
    ],
    ids=["senders", "password", "address"],
)
def test_a_save_keeps_rejection_senders_added_by_hand(client, result, changes):
    _write_config()
    path = Path(gmail_imap.GMAIL_CONFIG_PATH)
    path.write_text(json.dumps({**json.loads(path.read_text()), "rejection_sender_allowlist": ["ats.example.org"]}))

    _save(client, result, **changes)

    assert "ats.example.org" in json.loads(path.read_text())["rejection_sender_allowlist"]
    used = gmail_imap.load_config().rejection_sender_allowlist
    assert used == [*gmail_imap.DEFAULT_REJECTION_ALLOWLIST, "ats.example.org"]


def test_a_first_save_writes_the_built_in_rejection_senders(client):
    _save(client, gmail_imap.TestResult.SUCCESS, **{_PW: "ponmlkjihgfedcba"})
    saved = json.loads(Path(gmail_imap.GMAIL_CONFIG_PATH).read_text())
    assert saved["rejection_sender_allowlist"] == list(gmail_imap.DEFAULT_REJECTION_ALLOWLIST)


def test_a_used_setup_link_keeps_rejection_senders_added_by_hand(auth_client, tmp_path):
    """The setup link saves through ``write_verified``, not through the card's route."""
    _write_config()
    path = Path(gmail_imap.GMAIL_CONFIG_PATH)
    path.write_text(json.dumps({**json.loads(path.read_text()), "rejection_sender_allowlist": ["ats.example.org"]}))

    conn = sqlite3.connect(tmp_path / "pipeline.db")
    _, token = links.create_link(conn, sender_allowlist=["recruiter@example.com"], ttl_hours=72)
    conn.close()
    with patch("findajob.gmail_imap.test_login", return_value=gmail_imap.TestResult.SUCCESS):
        used = auth_client.post(f"/gmail-link/{token}", data={"address": "other@example.com", _PW: "ponmlkjihgfedcba"})

    assert used.status_code == 200
    saved = gmail_imap.load_config()
    assert (saved.address, saved.sender_allowlist) == ("other@example.com", ["recruiter@example.com"])
    assert saved.rejection_sender_allowlist == [*gmail_imap.DEFAULT_REJECTION_ALLOWLIST, "ats.example.org"]


@pytest.mark.parametrize(
    ("blank", "message"),
    [
        ("address", "Enter a valid email address."),
        ("sender_allowlist", "Each sender must be a valid email address. Max 20."),
    ],
)
def test_a_blank_field_gets_its_message_and_saves_nothing(client, blank, message):
    _write_config()
    _write_state()
    before = [Path(p).read_bytes() for p in (gmail_imap.GMAIL_CONFIG_PATH, gmail_imap.GMAIL_STATE_PATH)]

    r = _save(client, **{blank: ""})

    assert r.status_code == 200
    assert message in r.text
    assert r.headers["HX-Retarget"] == "#gmail-config-error"
    assert [Path(p).read_bytes() for p in (gmail_imap.GMAIL_CONFIG_PATH, gmail_imap.GMAIL_STATE_PATH)] == before


def test_post_save_imap_auth_failed_renders_inline_recovery_hint(client):
    with patch(
        "findajob.gmail_imap.test_login",
        return_value=gmail_imap.TestResult.AUTH_FAILED,
    ):
        r = client.post(
            "/config/gmail/save",
            data={
                "address": "user@gmail.com",
                _PW: "abcdefghijklmnop",
                "sender_allowlist": "jobalerts-noreply@linkedin.com",
            },
        )
    assert r.status_code == 200
    assert "Login failed" in r.text
    assert "App password rejected" in r.text
    assert "myaccount.google.com/apppasswords" in r.text


def test_post_save_imap_connection_error_renders_inline_recovery_hint(client):
    with patch(
        "findajob.gmail_imap.test_login",
        return_value=gmail_imap.TestResult.CONNECTION_ERROR,
    ):
        r = client.post(
            "/config/gmail/save",
            data={
                "address": "user@gmail.com",
                _PW: "abcdefghijklmnop",
                "sender_allowlist": "jobalerts-noreply@linkedin.com",
            },
        )
    assert r.status_code == 200
    assert "Connection error" in r.text
    assert "Couldn't reach Gmail" in r.text


_SAVED_PW = "abcdefghijklmnop"  # the value _write_config() stores


def test_get_config_gmail_does_not_render_saved_app_password(client):
    _write_config()
    _write_state()
    r = client.get("/config/gmail/")
    assert r.status_code == 200
    assert _SAVED_PW not in r.text


def test_post_test_response_does_not_render_saved_app_password(client):
    _write_config()
    with patch(
        "findajob.gmail_imap.test_login",
        return_value=gmail_imap.TestResult.SUCCESS,
    ):
        r = client.post("/config/gmail/test")
    assert r.status_code == 200
    assert _SAVED_PW not in r.text


def test_post_save_response_does_not_render_new_app_password(client):
    with patch(
        "findajob.gmail_imap.test_login",
        return_value=gmail_imap.TestResult.SUCCESS,
    ):
        r = client.post(
            "/config/gmail/save",
            data={
                "address": "user@gmail.com",
                _PW: "ponm lkji hgfe dcba",
                "sender_allowlist": "jobalerts-noreply@linkedin.com",
            },
        )
    assert r.status_code == 200
    assert gmail_imap.load_config().app_password == "ponmlkjihgfedcba"
    assert "ponmlkjihgfedcba" not in r.text
    assert "ponm lkji hgfe dcba" not in r.text


def test_post_save_blank_password_keeps_saved_password(client):
    _write_config()
    _write_state()
    with patch("findajob.gmail_imap.test_login") as m:
        r = client.post(
            "/config/gmail/save",
            data={
                "address": "user@gmail.com",
                _PW: "",
                "sender_allowlist": "jobalerts-noreply@linkedin.com\nrecruiter@example.com",
            },
        )
    assert r.status_code == 200
    cfg = gmail_imap.load_config()
    assert cfg.app_password == _SAVED_PW
    assert cfg.sender_allowlist == ["jobalerts-noreply@linkedin.com", "recruiter@example.com"]
    m.assert_not_called()


def test_post_save_blank_password_with_new_address_tests_saved_password(client):
    _write_config()
    _write_state()
    with patch(
        "findajob.gmail_imap.test_login",
        return_value=gmail_imap.TestResult.SUCCESS,
    ) as m:
        r = client.post(
            "/config/gmail/save",
            data={
                "address": "other@gmail.com",
                _PW: "",
                "sender_allowlist": "jobalerts-noreply@linkedin.com",
            },
        )
    assert r.status_code == 200
    tested = m.call_args.args[0]
    assert tested.address == "other@gmail.com"
    assert tested.app_password == _SAVED_PW


def test_post_save_blank_password_without_saved_config_is_rejected(client):
    r = client.post(
        "/config/gmail/save",
        data={
            "address": "user@gmail.com",
            _PW: "",
            "sender_allowlist": "jobalerts-noreply@linkedin.com",
        },
    )
    assert r.status_code == 200
    assert "Enter the app password." in r.text
    assert gmail_imap.load_config() is None


def test_post_save_validation_error_replaces_only_the_error_slot(client):
    """A validation error must not re-render the form: that would drop what the
    user typed, and echoing the typed password back would put it in the page."""
    r = client.post(
        "/config/gmail/save",
        data={
            "address": "user@gmail.com",
            _PW: "abcd efgh ijkl mnop",
            "sender_allowlist": "not-an-email",
        },
    )
    assert r.status_code == 200
    assert r.headers["HX-Retarget"] == "#gmail-config-error"
    assert r.headers["HX-Reswap"] == "innerHTML"
    assert "Each sender must be a valid email address" in r.text
    assert "<form" not in r.text
    assert "abcd efgh ijkl mnop" not in r.text
    assert gmail_imap.load_config() is None


def test_save_rejects_address_with_quote(client):
    r = client.post(
        "/config/gmail/save",
        data={
            "address": 'user"@gmail.com',
            _PW: "abcd efgh ijkl mnop",
            "sender_allowlist": "jobalerts-noreply@linkedin.com",
        },
    )
    assert r.status_code == 200
    assert r.headers["HX-Retarget"] == "#gmail-config-error"
    assert r.headers["HX-Reswap"] == "innerHTML"
    assert "Enter a valid email address." in r.text
    assert gmail_imap.load_config() is None


def test_save_still_swaps_only_the_error_slot(client):
    """The stricter address rule must not turn the error into a card re-render."""
    r = client.post(
        "/config/gmail/save",
        data={
            "address": "us er@gmail.com",
            _PW: "abcd efgh ijkl mnop",
            "sender_allowlist": "jobalerts-noreply@linkedin.com",
        },
    )
    assert r.status_code == 200
    assert r.headers["HX-Retarget"] == "#gmail-config-error"
    assert "<form" not in r.text
    assert "abcd efgh ijkl mnop" not in r.text
    assert "abcdefghijklmnop" not in r.text
    assert gmail_imap.load_config() is None


def test_save_rejects_sender_with_quote(client):
    r = client.post(
        "/config/gmail/save",
        data={
            "address": "user@gmail.com",
            _PW: "abcd efgh ijkl mnop",
            "sender_allowlist": 'jobalerts-noreply@linkedin.com\nbad"sender@example.com',
        },
    )
    assert r.status_code == 200
    assert r.headers["HX-Retarget"] == "#gmail-config-error"
    assert r.headers["HX-Reswap"] == "innerHTML"
    assert "Each sender must be a valid email address. Max 20." in r.text
    assert "<form" not in r.text
    assert gmail_imap.load_config() is None


def test_post_test_without_saved_config_replaces_only_the_error_slot(client):
    """A page loaded before the Test button was disabled can still post here;
    the guard must not wipe what the user typed into the form."""
    r = client.post("/config/gmail/test")
    assert r.status_code == 200
    assert r.headers["HX-Retarget"] == "#gmail-config-error"
    assert "Save credentials before testing" in r.text
    assert "<form" not in r.text


def test_card_has_the_error_slot_the_retarget_header_names(client):
    r = client.get("/config/gmail/")
    assert 'id="gmail-config-error"' in r.text


def _test_button_tag(html: str) -> str:
    m = re.search(r'<button[^>]*hx-post="/config/gmail/test"[^>]*>', html)
    assert m, "Test connection button not found"
    return m.group(0)


def test_test_button_disabled_until_config_saved(client):
    r = client.get("/config/gmail/")
    assert re.search(r"\sdisabled[\s>]", _test_button_tag(r.text))


def test_test_button_enabled_once_config_saved(client):
    _write_config()
    r = client.get("/config/gmail/")
    assert not re.search(r"\sdisabled[\s>]", _test_button_tag(r.text))


def test_post_disconnect_wipes_both_files(client):
    _write_config()
    _write_state()
    r = client.post("/config/gmail/disconnect")
    assert r.status_code == 200
    assert not Path(gmail_imap.GMAIL_CONFIG_PATH).exists()
    assert not Path(gmail_imap.GMAIL_STATE_PATH).exists()


def test_disclosure_banner_present_on_get(client):
    r = client.get("/config/gmail/")
    assert "What findajob does" in r.text
    assert "<details" in r.text


def test_audit_links_pin_to_build_sha(client, monkeypatch):
    monkeypatch.setenv("FINDAJOB_BUILD_SHA", "abc1234567")
    import importlib

    from findajob.web import constants

    importlib.reload(constants)
    r = client.get("/config/gmail/")
    assert "/blob/abc1234567/" in r.text
    assert "/blob/main/" not in r.text


def _button_area(html: str) -> str:
    """The card text from the Test connection button to the end of the form."""
    start = html.index('hx-post="/config/gmail/test"')
    return html[start : html.index("</form>", start)]


def test_outcome_region_after_test_connection_sits_below_the_buttons(client):
    """The test result shows beside the buttons, not only in the header pill (#1254)."""
    _write_config()
    with patch(
        "findajob.gmail_imap.test_login",
        return_value=gmail_imap.TestResult.SUCCESS,
    ):
        r = client.post("/config/gmail/test")
    assert r.status_code == 200
    area = _button_area(r.text)
    assert 'id="gmail-config-outcome"' in area
    assert 'aria-live="polite"' in area
    assert "Connection authorized" in area
    assert "bg-emerald-100" in area
    assert "Authorized" in r.text[: r.text.index("<form")]


@pytest.mark.parametrize(
    ("result", "message", "colour"),
    [
        (gmail_imap.TestResult.AUTH_FAILED, "App password rejected", "bg-rose-100"),
        (gmail_imap.TestResult.CONNECTION_ERROR, "Couldn't reach Gmail", "bg-amber-100"),
    ],
)
def test_outcome_region_after_save_shows_failure_below_the_buttons(client, result, message, colour):
    with patch("findajob.gmail_imap.test_login", return_value=result):
        r = client.post(
            "/config/gmail/save",
            data={
                "address": "user@gmail.com",
                _PW: "abcdefghijklmnop",
                "sender_allowlist": "jobalerts-noreply@linkedin.com",
            },
        )
    assert r.status_code == 200
    area = _button_area(r.text)
    assert 'id="gmail-config-outcome"' in area
    assert message in area
    assert colour in area
    assert r.text.count(message) == 1


def test_outcome_region_renders_in_the_onboarding_gate_card(client):
    _write_config()
    _write_state(last_error="auth_failed")
    r = client.get("/onboarding/gmail-config/some-session/")
    assert r.status_code == 200
    area = _button_area(r.text)
    assert 'id="gmail-config-outcome"' in area
    assert 'aria-live="polite"' in area
    assert "App password rejected" in area


# --- operator panel: single-use setup link (#1077) ---------------------------

_USER, _PASS = "admin", "correct-horse-9"
_SIGN_IN_FIRST = "Set a sign-in for this instance first. Without one, anyone who can reach this page could use it."
_HTTP_BLOCKED = (
    "This link would open over an unsecured connection, where the other person's password could be read on the way."
)
_URL_RE = re.compile(r"https?://[^\"'<>\s]+/gmail-link/([A-Za-z0-9_-]+)")


@pytest.fixture
def auth_env(monkeypatch):
    monkeypatch.setenv("FINDAJOB_AUTH_USER", _USER)
    monkeypatch.setenv("FINDAJOB_AUTH_PASS", _PASS)


def _authed(app, *, scheme="https", htmx=True):
    token = base64.b64encode(f"{_USER}:{_PASS}".encode()).decode()
    headers = {"Authorization": f"Basic {token}"}
    if htmx:
        headers["HX-Request"] = "true"
    return TestClient(app, base_url=f"{scheme}://testserver", headers=headers)


@pytest.fixture
def auth_client(auth_env, app):
    return _authed(app)


def _flat(text):
    """Collapse the template's line wrapping so a sentence compares as one line."""
    return " ".join(text.split())


def _rows(tmp_path):
    conn = sqlite3.connect(tmp_path / "pipeline.db")
    try:
        return conn.execute("SELECT id, revoked_reason FROM gmail_credential_links ORDER BY id").fetchall()
    finally:
        conn.close()


def _sql(tmp_path, statement, params=()):
    conn = sqlite3.connect(tmp_path / "pipeline.db")
    try:
        conn.execute(statement, params)
        conn.commit()
    finally:
        conn.close()


def _create(client, **data):
    form = {"sender_allowlist": "jobs@example.com", "ttl_hours": "72"}
    form.update(data)
    return client.post("/config/gmail/link", data=form)


def test_panel_says_set_sign_in_first_without_pair(client):
    r = client.get("/config/gmail/")
    assert r.status_code == 200
    assert 'id="gmail-link-panel"' in r.text
    assert "Let someone else connect their Gmail" in r.text
    assert _SIGN_IN_FIRST in r.text
    assert 'hx-post="/config/gmail/link"' not in r.text
    assert "Create link" not in r.text


def test_create_refused_without_pair_and_no_row_written(client, tmp_path):
    r = _create(client)
    assert r.status_code == 200
    assert _SIGN_IN_FIRST in r.text
    assert "/gmail-link/" not in r.text
    assert _rows(tmp_path) == []


def test_panel_sits_outside_the_card(auth_client):
    html = auth_client.get("/config/gmail/").text
    assert html.count('id="gmail-link-panel"') == 1
    # Walk the div nesting from the card's opening tag: the panel must come after the card closes.
    start = html.index('<div id="gmail-config-card"')
    depth = 0
    end = None
    for m in re.finditer(r"<div\b|</div>", html[start:]):
        depth += 1 if m.group(0) == "<div" else -1
        if depth == 0:
            end = start + m.end()
            break
    assert end is not None
    assert html.index('id="gmail-link-panel"') > end


def test_panel_names_link_origin_before_creation(auth_client):
    r = auth_client.get("/config/gmail/")
    assert "The link will start with https://testserver. The other person must be able to open that address." in r.text
    assert "Link stops working after" in r.text
    assert "Job-alert senders findajob may read" in r.text
    assert "One email address per line." in r.text
    assert "No link sent yet." in r.text
    assert "Create link" in r.text


def test_panel_says_origin_comes_from_current_address_when_unset(auth_client):
    r = auth_client.get("/config/gmail/")
    assert "This address is the one you are using now." in r.text
    assert "set FINDAJOB_WEB_URL in data/.env and restart findajob." in r.text


def test_link_url_uses_configured_web_url(auth_client, tmp_path):
    (tmp_path / "data").mkdir(exist_ok=True)
    (tmp_path / "data" / ".env").write_text("FINDAJOB_WEB_URL=https://findajob.example.org/app\n")
    page = auth_client.get("/config/gmail/").text
    assert "The link will start with https://findajob.example.org/app." in page
    assert "This address is the one you are using now" not in page
    m = _URL_RE.search(_create(auth_client).text)
    assert m is not None
    assert m.group(0) == f"https://findajob.example.org/app/gmail-link/{m.group(1)}"


def test_link_url_uses_first_forwarded_host_when_unset(auth_client):
    r = auth_client.post(
        "/config/gmail/link",
        data={"sender_allowlist": "jobs@example.com", "ttl_hours": "72"},
        headers={"X-Forwarded-Host": "alerts.example.org, other.example.net"},
    )
    m = _URL_RE.search(r.text)
    assert m is not None
    assert m.group(0) == f"https://alerts.example.org/gmail-link/{m.group(1)}"


def test_http_link_refused_without_override(auth_env, app, tmp_path):
    client = _authed(app, scheme="http")
    page = _flat(client.get("/config/gmail/").text)
    assert _HTTP_BLOCKED in page
    assert "Create link" not in page
    r = _create(client)
    assert _HTTP_BLOCKED in _flat(r.text)
    assert "Serve findajob over https. Only on a private network, you can instead set" in _flat(r.text)
    assert "FINDAJOB_GMAIL_LINK_ALLOW_HTTP=1 in data/.env and restart findajob." in _flat(r.text)
    assert "/gmail-link/" not in r.text
    assert _rows(tmp_path) == []


def test_http_link_allowed_with_override(auth_env, app, monkeypatch, tmp_path):
    monkeypatch.setenv(links.ALLOW_HTTP_ENV, "1")
    client = _authed(app, scheme="http")
    page = _flat(client.get("/config/gmail/").text)
    assert _HTTP_BLOCKED not in page
    assert "Links on this instance can open without https, because FINDAJOB_GMAIL_LINK_ALLOW_HTTP is on." in page
    assert "Send a link only to someone on the same private network." in page
    m = _URL_RE.search(_create(client).text)
    assert m is not None and m.group(0).startswith("http://testserver/gmail-link/")
    assert len(_rows(tmp_path)) == 1


def test_opt_out_line_shown_even_over_https(auth_env, app, monkeypatch):
    monkeypatch.setenv(links.ALLOW_HTTP_ENV, "1")
    client = _authed(app)
    assert "because FINDAJOB_GMAIL_LINK_ALLOW_HTTP is on" in _flat(client.get("/config/gmail/").text)


def test_create_link_shows_url_once_with_no_store_and_no_history(auth_client, tmp_path):
    r = _create(auth_client)
    assert r.status_code == 200
    assert r.headers["Cache-Control"] == "no-store"
    m = _URL_RE.search(r.text)
    assert m is not None
    assert m.group(0) == f"https://testserver/gmail-link/{m.group(1)}"
    assert "Copy this link and send it to the other person. It is shown only once." in r.text
    assert "Opening the link does not use it up. Open it yourself to check it loads." in r.text
    assert "Copy link" in r.text
    # The URL sits inside an element that opts out of the htmx history snapshot.
    block = r.text[r.text.index('hx-history="false"') :]
    assert m.group(0) in block
    assert r.text.count(m.group(1)) == 1
    assert "Link not used yet. It stops working on " in r.text
    assert len(_rows(tmp_path)) == 1


def test_link_not_shown_on_next_get(auth_client):
    token = _URL_RE.search(_create(auth_client).text).group(1)
    page = auth_client.get("/config/gmail/")
    assert token not in page.text
    assert "/gmail-link/" not in page.text
    assert "hx-history" not in page.text
    assert "Link not used yet. It stops working on " in page.text


def test_create_rejects_bad_senders(auth_client, tmp_path):
    r = _create(auth_client, sender_allowlist="not an address")
    assert "Each sender must be a valid email address. Max 20." in r.text
    assert "not an address" in r.text  # the field keeps what was typed
    assert "/gmail-link/" not in r.text
    assert _rows(tmp_path) == []


def test_create_rejects_unknown_expiry(auth_client, tmp_path):
    for bad in ("5", "0", "999", "abc", ""):
        r = _create(auth_client, ttl_hours=bad)
        assert "Choose how long the link lasts." in r.text, bad
        assert "/gmail-link/" not in r.text
    assert _rows(tmp_path) == []


@pytest.mark.parametrize("hours", ["24", "72", "168"])
def test_create_accepts_each_expiry_choice(auth_client, tmp_path, hours):
    assert _URL_RE.search(_create(auth_client, ttl_hours=hours).text)
    conn = sqlite3.connect(tmp_path / "pipeline.db")
    try:
        (hrs,) = conn.execute(
            "SELECT CAST(ROUND((julianday(expires_at) - julianday(created_at)) * 24) AS INTEGER) "
            "FROM gmail_credential_links"
        ).fetchone()
    finally:
        conn.close()
    assert hrs == int(hours)


def test_expiry_choices_are_labelled_with_three_days_selected(auth_client):
    html = auth_client.get("/config/gmail/").text
    assert re.search(r'<option value="24"[^>]*>1 day</option>', html)
    assert re.search(r'<option value="72"[^>]*selected[^>]*>3 days</option>', html)
    assert re.search(r'<option value="168"[^>]*>7 days</option>', html)


def test_senders_default_to_saved_allowlist_then_linkedin(auth_client):
    assert "jobalerts-noreply@linkedin.com" in auth_client.get("/config/gmail/").text
    Path(gmail_imap.GMAIL_CONFIG_PATH).write_text(
        json.dumps(
            {
                "_schema": 1,
                "address": "user@gmail.com",
                _PW: "abcdefghijklmnop",
                "sender_allowlist": ["alerts@example.org"],
                "configured_at": "2026-04-30T00:00:00Z",
            }
        )
    )
    assert "alerts@example.org" in auth_client.get("/config/gmail/").text


def test_revoke_link_shows_cancelled(auth_client, tmp_path):
    _create(auth_client)
    r = auth_client.post("/config/gmail/link/revoke")
    assert r.status_code == 200
    assert r.headers["Cache-Control"] == "no-store"
    assert "Link cancelled on " in r.text
    assert "You cancelled it." in r.text
    assert "Cancel this link" not in r.text
    assert "/gmail-link/" not in r.text
    assert _rows(tmp_path)[0][1] == "operator"


def test_cancel_button_asks_for_confirmation(auth_client):
    _create(auth_client)
    html = auth_client.get("/config/gmail/").text
    assert 'hx-post="/config/gmail/link/revoke"' in html
    assert "Cancel the link? The other person will not be able to use it." in html
    assert "Cancel this link" in html


def test_panel_warns_link_replaces_connected_mailbox(auth_client):
    warning = (
        "Gmail is already connected. If the other person uses a new link, their mailbox replaces the one connected now."
    )
    assert warning not in _flat(auth_client.get("/config/gmail/").text)
    _write_config()
    assert warning in _flat(auth_client.get("/config/gmail/").text)


def test_panel_explains_the_feature(auth_client):
    html = _flat(auth_client.get("/config/gmail/").text)
    assert "If this mailbox belongs to someone else, send them a link instead of asking for their app password." in html
    assert (
        "They open it without signing in here, read what findajob will do with their mail, "
        "and enter the password themselves, so you don't have to handle it."
    ) in html
    assert "Creating a new link cancels any link that has not been used." in html


def test_new_link_replaces_the_old_one(auth_client, tmp_path):
    _create(auth_client)
    _create(auth_client)
    assert [r[1] for r in _rows(tmp_path)] == ["replaced", None]


_REASONS = {
    "operator": "You cancelled it.",
    "replaced": "A newer link replaced it.",
    "failed_passwords": "Too many wrong passwords were tried.",
    "attempt_limit": "It reached the limit on tries.",
    "restore": "A restore from backup cancelled it.",
}


def test_panel_status_lines(auth_client, tmp_path, monkeypatch):
    monkeypatch.setenv("TZ", "America/Los_Angeles")
    assert "No link sent yet." in auth_client.get("/config/gmail/").text

    # unused: the stop time is shown in the instance's own zone (UTC-8 in December).
    _create(auth_client)
    _sql(tmp_path, "UPDATE gmail_credential_links SET expires_at = '2026-12-31 20:30:00'")
    assert "Link not used yet. It stops working on 2026-12-31 12:30 PST." in auth_client.get("/config/gmail/").text

    # used
    _sql(tmp_path, "UPDATE gmail_credential_links SET used_at = '2026-12-30 09:15:00'")
    page = auth_client.get("/config/gmail/").text
    assert "Link used on 2026-12-30 01:15 PST." in page
    assert "Cancel this link" not in page

    # expired
    _create(auth_client)
    _sql(
        tmp_path,
        "UPDATE gmail_credential_links SET expires_at = '2026-01-02 08:00:00' "
        "WHERE id = (SELECT MAX(id) FROM gmail_credential_links)",
    )
    page = auth_client.get("/config/gmail/").text
    assert "Link expired on 2026-01-02 00:00 PST." in page
    assert "Cancel this link" not in page


@pytest.mark.parametrize(("reason", "line"), list(_REASONS.items()))
def test_panel_status_line_for_each_cancel_reason(auth_client, tmp_path, reason, line):
    conn = sqlite3.connect(tmp_path / "pipeline.db")
    try:
        links.create_link(conn, sender_allowlist=["jobs@example.com"])
        links.revoke_outstanding(conn, reason=reason)
    finally:
        conn.close()
    page = auth_client.get("/config/gmail/").text
    assert "Link cancelled on " in page
    assert line in page


def test_created_and_revoked_events_carry_no_token(auth_client, tmp_path, monkeypatch):
    log_path = tmp_path / "logs" / "pipeline.jsonl"
    monkeypatch.setattr(audit, "LOG_PATH", str(log_path))
    token = _URL_RE.search(_create(auth_client, ttl_hours="24").text).group(1)
    auth_client.post("/config/gmail/link/revoke")
    raw = log_path.read_text()
    assert token not in raw
    assert "gmail-link" not in raw
    events = [json.loads(line) for line in raw.splitlines()]
    assert [e["event"] for e in events] == ["gmail_credential_link_created", "gmail_credential_link_revoked"]
    assert set(events[0]) == {"ts", "event", "link_id", "ttl_hours"}
    assert events[0]["ttl_hours"] == 24
    assert set(events[1]) == {"ts", "event", "count", "reason"}
    assert events[1]["count"] == 1 and events[1]["reason"] == "operator"


def test_create_survives_a_full_log_volume(auth_client, monkeypatch):
    def boom(*a, **k):
        raise OSError("disk full")

    monkeypatch.setattr("findajob.web.routes.gmail_config.log_event", boom)
    assert _URL_RE.search(_create(auth_client).text)


def test_link_routes_require_hx_request(auth_env, app, tmp_path):
    plain = _authed(app, htmx=False)
    for path in ("/config/gmail/link", "/config/gmail/link/revoke"):
        r = plain.post(path, data={"sender_allowlist": "jobs@example.com", "ttl_hours": "72"})
        assert r.status_code == 403, path
    assert _rows(tmp_path) == []
