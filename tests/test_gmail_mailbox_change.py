"""A different mailbox is read from its own start, never from the old mailbox's position (#1435).

Two ways a mailbox changes under findajob:

- The operator types a new address over the old one on the Gmail card and saves.
  The saved read position (``GmailState``) belonged to the old mailbox, so the save
  starts a fresh state. A new app password for the same address keeps it.
- The server resets the mailbox's ``UIDVALIDITY``. The job-alert reader already starts
  over; the rejection reader now does too, from its own stored validity number.
"""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from fastapi.testclient import TestClient

from findajob import audit, gmail_imap
from findajob.gmail_imap import FetchOutcome
from findajob.onboarding import mark_complete
from findajob.web.app import create_app
from scripts import detect_rejections
from tests.conftest import init_test_db

_PW = "app_password"
_SUCCESS = gmail_imap.TestResult.SUCCESS

# A state the old mailbox built up: every cursor away from zero.
_OLD_STATE = gmail_imap.GmailState(
    last_uid=100,
    last_uidvalidity=67890,
    last_fetched_at="2026-04-30T00:00:00Z",
    last_login_at="2026-04-30T00:00:00Z",
    rejection_last_uid=500,
    rejection_backlog_scan_complete=True,
    rejection_backlog_window_days=30,
    rejection_last_uidvalidity=67890,
)


# ── the Gmail card's save ───────────────────────────────────────────────


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(gmail_imap, "GMAIL_CONFIG_PATH", str(tmp_path / "gmail.json"))
    monkeypatch.setattr(gmail_imap, "GMAIL_STATE_PATH", str(tmp_path / "gmail_state.json"))
    db = tmp_path / "pipeline.db"
    init_test_db(db)
    (tmp_path / "companies").mkdir()
    mark_complete(tmp_path)
    app = create_app(companies_root=tmp_path / "companies", db_path=db, base_root=tmp_path)
    return TestClient(app, headers={"HX-Request": "true"})


def _connect_old_mailbox() -> None:
    gmail_imap.save_config(
        gmail_imap.GmailConfig(
            address="old.mailbox@gmail.com",
            app_password="abcdefghijklmnop",
            sender_allowlist=["jobalerts-noreply@linkedin.com"],
            configured_at="2026-04-30T00:00:00Z",
        )
    )
    gmail_imap.save_state(_OLD_STATE)


def _save(client: TestClient, address: str, password: str = "") -> None:
    with patch("findajob.gmail_imap.test_login", return_value=_SUCCESS):
        r = client.post(
            "/config/gmail/save",
            data={"address": address, _PW: password, "sender_allowlist": "jobalerts-noreply@linkedin.com"},
        )
    assert r.status_code == 200


def test_a_different_address_starts_a_fresh_read_position(client) -> None:
    _connect_old_mailbox()
    _save(client, "new.mailbox@gmail.com", "qrstuvwxyzabcdef")
    state = gmail_imap.load_state()
    assert state.last_uid == 0
    assert state.last_uidvalidity == 0  # the job-alert reader's first read covers the last 30 days
    assert state.last_fetched_at is None
    assert state.rejection_last_uid == 0
    assert state.rejection_backlog_scan_complete is False  # the rejection reader's first-run backlog runs
    assert state.rejection_last_uidvalidity == 0
    assert state.last_login_at is not None and state.last_login_at != _OLD_STATE.last_login_at


def test_a_new_password_for_the_same_address_keeps_the_read_position(client) -> None:
    _connect_old_mailbox()
    _save(client, "old.mailbox@gmail.com", "qrstuvwxyzabcdef")
    state = gmail_imap.load_state()
    assert state.last_uid == 100
    assert state.rejection_last_uid == 500
    assert state.rejection_backlog_scan_complete is True
    assert state.rejection_last_uidvalidity == 67890


def test_the_same_address_in_other_case_keeps_the_read_position(client) -> None:
    """Gmail addresses are not case-sensitive: the same mailbox, written differently."""
    _connect_old_mailbox()
    _save(client, "Old.Mailbox@Gmail.com", "qrstuvwxyzabcdef")
    assert gmail_imap.load_config().address == "Old.Mailbox@Gmail.com"  # the save went through
    assert gmail_imap.load_state().rejection_last_uid == 500


def test_a_save_that_fails_validation_changes_nothing(client) -> None:
    _connect_old_mailbox()
    with patch("findajob.gmail_imap.test_login", return_value=_SUCCESS):
        client.post(
            "/config/gmail/save",
            data={"address": "new.mailbox@gmail.com", _PW: "short", "sender_allowlist": "x@linkedin.com"},
        )
    assert gmail_imap.load_state() == _OLD_STATE
    assert gmail_imap.load_config().address == "old.mailbox@gmail.com"


def test_a_first_connect_over_a_leftover_state_starts_fresh(client) -> None:
    gmail_imap.save_state(_OLD_STATE)  # a state with no config: nothing it belongs to
    _save(client, "new.mailbox@gmail.com", "qrstuvwxyzabcdef")
    state = gmail_imap.load_state()
    assert state.rejection_last_uid == 0
    assert state.rejection_backlog_scan_complete is False


# ── the stored validity number ──────────────────────────────────────────


def test_the_rejection_validity_number_round_trips(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(gmail_imap, "GMAIL_STATE_PATH", str(tmp_path / "gmail_state.json"))
    gmail_imap.save_state(gmail_imap.GmailState(rejection_last_uidvalidity=4242))
    assert gmail_imap.load_state().rejection_last_uidvalidity == 4242


def test_a_state_file_written_before_the_field_existed_reads_zero(tmp_path, monkeypatch) -> None:
    p = tmp_path / "gmail_state.json"
    monkeypatch.setattr(gmail_imap, "GMAIL_STATE_PATH", str(p))
    p.write_text(json.dumps({"_schema": 1, "last_uid": 7, "rejection_last_uid": 9}))
    state = gmail_imap.load_state()
    assert state.rejection_last_uid == 9
    assert state.rejection_last_uidvalidity == 0


# ── the rejection reader ────────────────────────────────────────────────


@pytest.fixture
def fake_config() -> gmail_imap.GmailConfig:
    return gmail_imap.GmailConfig(
        address="user@gmail.com",
        app_password="abcdefghijklmnop",
        sender_allowlist=["jobalerts-noreply@linkedin.com"],
        configured_at="2026-04-30T00:00:00Z",
        rejection_sender_allowlist=["no-reply@us.greenhouse-mail.io"],
    )


def _fake_imap(uidvalidity: int, found: list[int], uidnext: int | None = None) -> MagicMock:
    client = MagicMock()
    client.login.return_value = ("OK", [])
    client.logout.return_value = ("OK", [])

    def select(mailbox, **kwargs):
        client.untagged_responses = {"UIDVALIDITY": [str(uidvalidity).encode()]}
        if uidnext is not None:
            client.untagged_responses["UIDNEXT"] = [str(uidnext).encode()]
        return ("OK", [b"1"])

    client.select = MagicMock(side_effect=select)

    def uid(verb, *args):
        if verb == "SEARCH":
            return ("OK", [b" ".join(str(u).encode() for u in found)])
        if verb == "FETCH":
            return ("OK", [(b"1 (UID %d BODY.PEEK[]" % int(args[0]), b"From: x\r\n\r\nbody")])
        return ("OK", [])

    client.uid = MagicMock(side_effect=uid)
    return client


def _searches(client: MagicMock) -> list[str]:
    return [
        " ".join(a.decode() if isinstance(a, bytes) else a for a in c.args[1:])
        for c in client.uid.call_args_list
        if c.args[0] == "SEARCH"
    ]


def _scan(fake_config, state, client, monkeypatch, **kw):
    events: list[tuple[str, dict]] = []
    monkeypatch.setattr(gmail_imap, "log_event", lambda e, **f: events.append((e, f)))
    with patch("findajob.gmail_imap.imaplib.IMAP4_SSL", return_value=client):
        outcome = gmail_imap.fetch_new_messages_for_rejection_scan(fake_config, state, **kw)
    return outcome, events


def test_a_changed_validity_number_starts_the_rejection_read_over(fake_config, monkeypatch) -> None:
    state = gmail_imap.GmailState(rejection_last_uid=500, rejection_last_uidvalidity=7)
    client = _fake_imap(uidvalidity=99, found=[20], uidnext=21)
    outcome, events = _scan(fake_config, state, client, monkeypatch)
    searches = _searches(client)
    assert searches and all("SINCE" in s and "501:*" not in s for s in searches)
    assert outcome.uid_reset is True
    assert outcome.new_uid == 20  # below the old mailbox's 500: the new position, not the max of both
    assert outcome.new_uidvalidity == 99
    assert ("rejection_uidvalidity_reset", {"old": 7, "new": 99}) in events


def test_an_unrecorded_validity_number_is_adopted_without_a_rescan(fake_config, monkeypatch) -> None:
    """Every state file from before this change has 0: carry on from the saved position."""
    state = gmail_imap.GmailState(rejection_last_uid=500, rejection_last_uidvalidity=0)
    client = _fake_imap(uidvalidity=99, found=[])
    outcome, events = _scan(fake_config, state, client, monkeypatch)
    assert all("501:*" in s for s in _searches(client))
    assert outcome.uid_reset is False
    assert outcome.new_uidvalidity == 99
    assert not [e for e, _ in events if e == "rejection_uidvalidity_reset"]


def test_the_same_validity_number_reads_on_from_the_position(fake_config, monkeypatch) -> None:
    state = gmail_imap.GmailState(rejection_last_uid=500, rejection_last_uidvalidity=99)
    client = _fake_imap(uidvalidity=99, found=[])
    outcome, _ = _scan(fake_config, state, client, monkeypatch)
    assert all("501:*" in s for s in _searches(client))
    assert outcome.uid_reset is False


# ── the rejection check's saved position ────────────────────────────────


@pytest.fixture
def harness(tmp_path, monkeypatch):
    (tmp_path / "config").mkdir()
    (tmp_path / "logs").mkdir()
    monkeypatch.setattr(gmail_imap, "GMAIL_CONFIG_PATH", str(tmp_path / "config" / "gmail.json"))
    monkeypatch.setattr(gmail_imap, "GMAIL_STATE_PATH", str(tmp_path / "config" / "gmail_state.json"))
    monkeypatch.setattr(audit, "LOG_PATH", str(tmp_path / "logs" / "pipeline.jsonl"))
    db = tmp_path / "pipeline.db"
    monkeypatch.setattr(detect_rejections, "DB_PATH", str(db))
    import sqlite3

    from findajob.db.migrate import apply_pending

    conn = sqlite3.connect(db)
    apply_pending(conn)
    conn.close()
    gmail_imap.save_config(
        gmail_imap.GmailConfig(
            address="user@gmail.com",
            app_password="abcdefghijklmnop",
            sender_allowlist=["jobalerts-noreply@linkedin.com"],
            configured_at="2026-04-30T00:00:00Z",
            rejection_sender_allowlist=list(gmail_imap.DEFAULT_REJECTION_ALLOWLIST),
        )
    )
    return tmp_path


def _run(outcome: FetchOutcome) -> gmail_imap.GmailState:
    with patch.object(detect_rejections, "fetch_new_messages_for_rejection_scan", return_value=outcome):
        assert detect_rejections.main() == 0
    return gmail_imap.load_state()


def test_after_a_reset_the_lower_position_is_saved(harness) -> None:
    gmail_imap.save_state(
        gmail_imap.GmailState(
            rejection_backlog_scan_complete=True, rejection_last_uid=500, rejection_last_uidvalidity=7
        )
    )
    state = _run(FetchOutcome(result=_SUCCESS, new_uid=20, new_uidvalidity=99, uid_reset=True))
    assert state.rejection_last_uid == 20
    assert state.rejection_last_uidvalidity == 99


def test_the_validity_number_is_recorded_on_a_normal_run(harness) -> None:
    gmail_imap.save_state(gmail_imap.GmailState(rejection_backlog_scan_complete=True, rejection_last_uid=500))
    state = _run(FetchOutcome(result=_SUCCESS, new_uid=510, new_uidvalidity=99))
    assert state.rejection_last_uid == 510
    assert state.rejection_last_uidvalidity == 99


def test_without_a_reset_the_position_never_moves_back(harness) -> None:
    gmail_imap.save_state(gmail_imap.GmailState(rejection_backlog_scan_complete=True, rejection_last_uid=500))
    state = _run(FetchOutcome(result=_SUCCESS, new_uid=20, new_uidvalidity=99))
    assert state.rejection_last_uid == 500


def test_the_tree_under_test_is_this_worktree() -> None:
    import findajob

    assert Path(findajob.__file__).resolve().is_relative_to(Path(__file__).resolve().parents[1])


def test_a_different_address_whose_login_fails_still_starts_fresh(client) -> None:
    """The new config points at the new mailbox whatever the login says: its position must not be the old one."""
    _connect_old_mailbox()
    with patch("findajob.gmail_imap.test_login", return_value=gmail_imap.TestResult.AUTH_FAILED):
        client.post(
            "/config/gmail/save",
            data={"address": "new.mailbox@gmail.com", _PW: "qrstuvwxyzabcdef", "sender_allowlist": "x@linkedin.com"},
        )
    state = gmail_imap.load_state()
    assert gmail_imap.load_config().address == "new.mailbox@gmail.com"
    assert state.rejection_last_uid == 0
    assert state.last_uid == 0
    assert state.last_error == "auth_failed"


def test_a_renumbered_mailbox_during_a_one_shot_rescan_starts_from_zero(fake_config, monkeypatch) -> None:
    """The rescan keeps its own window; the old UIDs mean nothing, so the position starts at 0."""
    state = gmail_imap.GmailState(rejection_last_uid=500, rejection_last_uidvalidity=7)
    client = _fake_imap(uidvalidity=99, found=[20])
    outcome, _ = _scan(fake_config, state, client, monkeypatch, since_days=60)
    assert all("SINCE" in s for s in _searches(client))
    assert outcome.uid_reset is True
    assert outcome.new_uid == 20


def test_a_reset_that_finds_nothing_reads_on_from_the_mailbox_end(fake_config, monkeypatch) -> None:
    """Never a 0 position after a reset: the next run would search the whole mailbox's history."""
    state = gmail_imap.GmailState(rejection_last_uid=500, rejection_last_uidvalidity=7)
    client = _fake_imap(uidvalidity=99, found=[], uidnext=3001)
    outcome, _ = _scan(fake_config, state, client, monkeypatch)
    assert outcome.uid_reset is True
    assert outcome.new_uid == 3000


def test_a_reset_position_is_the_mailbox_end_even_when_older_mail_matched(fake_config, monkeypatch) -> None:
    state = gmail_imap.GmailState(rejection_last_uid=500, rejection_last_uidvalidity=7)
    client = _fake_imap(uidvalidity=99, found=[20], uidnext=3001)
    outcome, _ = _scan(fake_config, state, client, monkeypatch)
    assert outcome.new_uid == 3000


def test_without_a_mailbox_end_a_reset_leaves_the_position_unset(fake_config, monkeypatch) -> None:
    """A server that sends no UIDNEXT: nothing is set, so the next scan is the bounded one again (#1444)."""
    state = gmail_imap.GmailState(rejection_last_uid=500, rejection_last_uidvalidity=7)
    client = _fake_imap(uidvalidity=99, found=[20])
    outcome, _ = _scan(fake_config, state, client, monkeypatch)
    assert len(outcome.messages) == 1
    assert (outcome.new_uid, outcome.new_uidvalidity) == (0, 0)


def test_a_complete_normal_run_ends_at_the_mailbox_end(fake_config, monkeypatch) -> None:
    """The position is the end read before the first search, whatever matched (#1444)."""
    state = gmail_imap.GmailState(rejection_last_uid=500, rejection_last_uidvalidity=99)
    client = _fake_imap(uidvalidity=99, found=[], uidnext=3001)
    outcome, _ = _scan(fake_config, state, client, monkeypatch)
    assert outcome.new_uid == 3000
