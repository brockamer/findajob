"""Shared Gmail validate/test/write helper (#1077)."""

from __future__ import annotations

import json
import os
import stat
from pathlib import Path
from unittest.mock import patch

import pytest

from findajob import gmail_imap, gmail_setup

_PW16 = "abcdabcdabcdabcd"


@pytest.fixture
def gmail_paths(tmp_path, monkeypatch):
    cfg = tmp_path / "gmail.json"
    state = tmp_path / "gmail_state.json"
    monkeypatch.setattr(gmail_imap, "GMAIL_CONFIG_PATH", str(cfg))
    monkeypatch.setattr(gmail_imap, "GMAIL_STATE_PATH", str(state))
    return cfg, state


def test_normalize_password_strips_spaces_and_newlines():
    assert gmail_setup.normalize_password("abcd efgh\nijkl\tmnop\r\n") == "abcdefghijklmnop"
    assert gmail_setup.normalize_password("  abcd  ") == "abcd"


_OPERATOR_PW_MSG = "App password must be 16 characters. Generate one at myaccount.google.com/apppasswords."
_BLANK_PW_MSG = "Enter the app password."
_OWNER_PW_MSG = "The app password is 16 letters. Spaces don't count. Create one at myaccount.google.com/apppasswords."


@pytest.mark.parametrize(
    ("address", "password", "allow_blank", "owner", "expected"),
    [
        ("owner@example.com", "abcd abcd abcd abcd", False, False, None),
        ("owner@example.com", "abcd\nabcd\nabcd\nabcd", False, False, None),
        ("owner.example.com", _PW16, False, False, "Enter a valid email address."),
        ("a" * 250 + "@x.com", _PW16, False, False, "Enter a valid email address."),
        ("owner@example.com", "short", False, False, _OPERATOR_PW_MSG),
        ("owner@example.com", "abcdabcdabcdabc!", False, False, _OPERATOR_PW_MSG),
        ("owner@example.com", "", False, False, _BLANK_PW_MSG),
        ("owner@example.com", " \n\t ", False, False, _BLANK_PW_MSG),
        ("owner@example.com", "", True, False, None),
        ("owner@example.com", "   ", True, False, None),
        ("owner@example.com", "short", True, False, _OPERATOR_PW_MSG),
        ("owner@example.com", "short", False, True, _OWNER_PW_MSG),
        ("owner@example.com", "", False, True, _BLANK_PW_MSG),
        ("owner@example.com", "  \n ", False, True, _BLANK_PW_MSG),
        # A bad address is reported before a blank password.
        ("nope", "", False, True, "Enter a valid email address."),
        # The operator's blank-keeps-the-saved-password rule is unchanged, owner or not.
        ("owner@example.com", "  ", True, True, None),
        # The address message is the same on the owner path.
        ("owner.example.com", _PW16, False, True, "Enter a valid email address."),
        ("owner@example.com", "abcd abcd abcd abcd", False, True, None),
    ],
)
def test_validate_credentials(address, password, allow_blank, owner, expected):
    got = gmail_setup.validate_credentials(address, password, allow_blank_password=allow_blank, owner=owner)
    assert got == expected


@pytest.mark.parametrize(
    "address",
    [
        "own er@example.com",
        "owner@example.com ",
        " owner@example.com",
        "owner\t@example.com",
        "owner@example.com\n",
        'ow"ner@example.com',
        "ow\\ner@example.com",
        "ow\u00e9ner@example.com",
        "owner@exampl\u00e9.com",
        "owner@example.com\u200b",
        "\u0430wner@example.com",
        "owner@exam\x00ple.com",
        "owner@exam\x1fple.com",
        "owner@exam\x7fple.com",
    ],
)
def test_validate_address_rejects_space_quote_backslash_control_and_non_ascii(address):
    assert gmail_setup.validate_address(address) is not None
    assert (
        gmail_setup.validate_credentials(address, _PW16, allow_blank_password=False) == "Enter a valid email address."
    )


def test_validate_address_accepts_ordinary_addresses():
    assert gmail_setup.validate_address("owner@example.com") is None
    assert gmail_setup.validate_address("first.last+tag@example.com") is None


def test_validate_address_allows_an_apostrophe():
    # Google Workspace allows it in a username. IMAP quoted strings escape only " and \\.
    assert gmail_setup.validate_address("o'brien@example.com") is None
    assert gmail_setup.validate_credentials("o'brien@example.com", _PW16, allow_blank_password=False) is None


@pytest.mark.parametrize("owner", [False, True])
@pytest.mark.parametrize("password", ["abcdabcdabcdabc\u00e9", "abcdabcdabcdab\u00e9\u00e9", "\u0430bcdabcdabcdabcd"])
def test_validate_credentials_refuses_a_non_ascii_password(password, owner):
    # str.isalnum() accepts these letters; the check must not.
    assert len(gmail_setup.normalize_password(password)) == 16
    assert password.replace(" ", "").isalnum()
    want = _OWNER_PW_MSG if owner else _OPERATOR_PW_MSG
    assert (
        gmail_setup.validate_credentials("owner@example.com", password, allow_blank_password=False, owner=owner) == want
    )


_SENDER_ERR = "Each sender must be a valid email address. Max 20."


def test_parse_senders():
    assert gmail_setup.parse_senders("a@example.com\n  b@example.com  \n\n") == (
        ["a@example.com", "b@example.com"],
        None,
    )
    assert gmail_setup.parse_senders("") == ([], _SENDER_ERR)
    assert gmail_setup.parse_senders("  \n \n") == ([], _SENDER_ERR)
    assert gmail_setup.parse_senders("not-an-email") == ([], _SENDER_ERR)
    assert gmail_setup.parse_senders("a@example.com\nnope")[1] == _SENDER_ERR
    twenty = "\n".join(f"s{i}@example.com" for i in range(20))
    assert gmail_setup.parse_senders(twenty)[1] is None
    assert gmail_setup.parse_senders(twenty + "\nextra@example.com") == ([], _SENDER_ERR)


@pytest.mark.parametrize(
    "bad",
    [
        'se"nder@example.com',
        "se nder@example.com",
        "se\\nder@example.com",
        "s\u00e9nder@example.com",
        "a" * 250 + "@x.com",
    ],
)
def test_parse_senders_applies_the_address_rule(bad):
    assert gmail_setup.parse_senders(bad) == ([], _SENDER_ERR)
    assert gmail_setup.parse_senders(f"ok@example.com\n{bad}") == ([], _SENDER_ERR)


def test_parse_senders_allows_an_apostrophe():
    assert gmail_setup.parse_senders("o'brien@example.com") == (["o'brien@example.com"], None)


def test_creds_changed():
    old = gmail_imap.GmailConfig("a@example.com", _PW16, ["s@example.com"], "t")
    same = gmail_imap.GmailConfig("a@example.com", _PW16, ["other@example.com"], "t2")
    new_addr = gmail_imap.GmailConfig("b@example.com", _PW16, ["s@example.com"], "t")
    new_pw = gmail_imap.GmailConfig("a@example.com", "z" * 16, ["s@example.com"], "t")
    assert gmail_setup.creds_changed(None, same) is True
    assert gmail_setup.creds_changed(old, same) is False
    assert gmail_setup.creds_changed(old, new_addr) is True
    assert gmail_setup.creds_changed(old, new_pw) is True


def test_check_login_only_writes_nothing(gmail_paths, tmp_path):
    cfg_path, state_path = gmail_paths
    before = sorted(p.name for p in tmp_path.iterdir())
    with patch("findajob.gmail_imap.test_login", return_value=gmail_imap.TestResult.SUCCESS) as m:
        got = gmail_setup.check_login_only("owner@example.com", _PW16, ["s@example.com"])
    assert got == gmail_imap.TestResult.SUCCESS
    tested = m.call_args.args[0]
    assert (tested.address, tested.app_password) == ("owner@example.com", _PW16)
    assert not cfg_path.exists()
    assert not state_path.exists()
    assert sorted(p.name for p in tmp_path.iterdir()) == before


def test_check_login_only_passes_failures_through(gmail_paths):
    with patch("findajob.gmail_imap.test_login", return_value=gmail_imap.TestResult.AUTH_FAILED):
        got = gmail_setup.check_login_only("owner@example.com", _PW16, ["s@example.com"])
    assert got == gmail_imap.TestResult.AUTH_FAILED
    assert not Path(gmail_imap.GMAIL_CONFIG_PATH).exists()
    assert not Path(gmail_imap.GMAIL_STATE_PATH).exists()


def test_check_login_only_is_not_collected_by_pytest():
    assert not gmail_setup.check_login_only.__name__.startswith("test")


def test_run_login_test_success_records_login(gmail_paths):
    gmail_imap.save_state(gmail_imap.GmailState(last_uid=7, last_error="auth_failed"))
    cfg = gmail_imap.GmailConfig("owner@example.com", _PW16, ["s@example.com"], "t")
    with patch("findajob.gmail_imap.test_login", return_value=gmail_imap.TestResult.SUCCESS):
        assert gmail_setup.run_login_test(cfg) == "authorized"
    state = gmail_imap.load_state()
    assert state.last_login_at and state.last_login_at.endswith("Z")
    assert state.last_error is None
    assert state.last_uid == 7


def test_run_login_test_failures(gmail_paths):
    cfg = gmail_imap.GmailConfig("owner@example.com", _PW16, ["s@example.com"], "t")
    with patch("findajob.gmail_imap.test_login", return_value=gmail_imap.TestResult.AUTH_FAILED):
        assert gmail_setup.run_login_test(cfg) == "login_failed"
    assert gmail_imap.load_state().last_error == "auth_failed"
    with patch("findajob.gmail_imap.test_login", return_value=gmail_imap.TestResult.CONNECTION_ERROR):
        assert gmail_setup.run_login_test(cfg) == "connection_error"


def test_write_verified_writes_0600_config_and_fresh_state(gmail_paths):
    cfg_path, state_path = gmail_paths
    gmail_imap.save_state(
        gmail_imap.GmailState(
            last_uid=50,
            last_uidvalidity=9,
            auth_failure_streak=3,
            last_error="auth_failed",
            rejection_last_uid=999,
            rejection_backlog_scan_complete=True,
            rejection_backlog_window_days=30,
        )
    )
    gmail_setup.write_verified("owner@example.com", _PW16, ["s@example.com"])

    assert stat.S_IMODE(os.stat(cfg_path).st_mode) == 0o600
    payload = json.loads(cfg_path.read_text())
    assert payload["address"] == "owner@example.com"
    assert payload["app_password"] == _PW16
    assert payload["sender_allowlist"] == ["s@example.com"]
    assert payload["configured_at"].endswith("Z")

    state = gmail_imap.load_state()
    assert state.last_uid == 0
    assert state.rejection_last_uid == 0
    assert state.last_uidvalidity == 0
    assert state.auth_failure_streak == 0
    assert state.last_error is None
    assert state.rejection_backlog_scan_complete is False
    assert state.rejection_backlog_window_days == 0
    assert state.last_login_at and state.last_login_at.endswith("Z")
    loaded = gmail_imap.load_config()
    assert loaded is not None and loaded.address == "owner@example.com"


def test_write_verified_writes_state_before_config(gmail_paths):
    cfg_path, state_path = gmail_paths
    with patch("findajob.gmail_imap.save_config", side_effect=OSError("disk full")):
        with pytest.raises(OSError):
            gmail_setup.write_verified("owner@example.com", _PW16, ["s@example.com"])
    assert not cfg_path.exists()
    assert state_path.exists()
    assert gmail_imap.load_state().last_uid == 0
