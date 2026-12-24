"""The first rejection scan and the one after it (#1444).

The first scan looks back a set number of days. Whatever it finds, the scan after it must
never search the whole mailbox.
"""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from findajob import audit, gmail_imap
from findajob.db.migrate import apply_pending
from scripts import detect_rejections

SENDER = "no-reply@us.greenhouse-mail.io"
WHOLE_MAILBOX = "UID 1:*"
REJECTION = (
    b"From: Example Hiring Team <no-reply@us.greenhouse-mail.io>\r\n"
    b"Subject: Your application to Example Corp\r\n"
    b"Date: Sat, 02 May 2026 10:00:00 +0000\r\n"
    b"Message-ID: <first-scan-1@us.greenhouse-mail.io>\r\n"
    b"Content-Type: text/plain; charset=utf-8\r\n\r\n"
    b"Thank you for your interest in Example Corp. Unfortunately, we will not be moving forward "
    b"with your application.\r\n"
)


class Mailbox:
    """A fake IMAP server. ``found`` answers the first sender's search; every other search finds nothing."""

    def __init__(self, *, found: tuple[int, ...] = (), uidnext: int | None = 501) -> None:
        self.found = found
        self.uidnext = uidnext
        self.refused = ""  # a search with this word, or a "FETCH", answers NO
        self.on_search = lambda: None
        self.searches: list[str] = []
        self.client = MagicMock()
        self.client.login.return_value = ("OK", [])
        self.client.select.side_effect = self._select
        self.client.uid.side_effect = self._uid

    def _select(self, *_a: object, **_k: object) -> tuple[str, list[bytes]]:
        self.client.untagged_responses = {"UIDVALIDITY": [b"7"]}
        if self.uidnext is not None:
            self.client.untagged_responses["UIDNEXT"] = [str(self.uidnext).encode()]
        return "OK", [b"1"]

    def _uid(self, verb: str, *args: str) -> tuple[str, list]:
        if verb == "SEARCH":
            first = not self.searches
            self.searches.append(args[0])
            if self.refused and self.refused in args[0]:
                return "NO", [b""]
            self.on_search()
            return "OK", [b" ".join(str(u).encode() for u in self.found) if first else b""]
        if self.refused == verb:
            return "NO", [b""]
        return "OK", [(b"x", REJECTION), b")"]


@pytest.fixture
def run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(gmail_imap, "GMAIL_CONFIG_PATH", str(tmp_path / "gmail.json"))
    monkeypatch.setattr(gmail_imap, "GMAIL_STATE_PATH", str(tmp_path / "gmail_state.json"))
    monkeypatch.setattr(audit, "LOG_PATH", str(tmp_path / "events.jsonl"))
    monkeypatch.setattr(detect_rejections, "DB_PATH", str(tmp_path / "pipeline.db"))
    monkeypatch.setattr(detect_rejections.ntfy, "send", lambda **_k: None)
    conn = sqlite3.connect(tmp_path / "pipeline.db")
    apply_pending(conn)
    conn.close()
    gmail_imap.save_config(
        gmail_imap.GmailConfig(
            address="user@example.com",
            app_password="abcdefghijklmnop",
            sender_allowlist=["alerts@example.com"],
            configured_at="2026-04-30T00:00:00Z",
            rejection_sender_allowlist=[SENDER],
        )
    )

    def _run(box: Mailbox, since_days: int | None = None) -> tuple[list[str], gmail_imap.GmailState]:
        """One scan: the searches it sent and the state it left."""
        box.searches.clear()
        monkeypatch.setattr(gmail_imap.imaplib, "IMAP4_SSL", lambda *_a, **_k: box.client)
        assert detect_rejections.main(since_days=since_days) == 0
        return list(box.searches), gmail_imap.load_state()

    return _run


def _bounded(searches: list[str]) -> bool:
    return bool(searches) and all("SINCE" in s for s in searches)


def test_after_a_first_scan_that_finds_nothing_the_next_one_reads_on(run) -> None:
    box = Mailbox()
    searches, state = run(box)
    assert _bounded(searches)
    assert state.rejection_last_uid == 500
    searches, _ = run(box)
    assert searches
    assert all("UID 501:*" in s for s in searches)


def test_a_first_scan_ends_at_the_mailbox_end_when_older_mail_matched(run) -> None:
    _, state = run(Mailbox(found=(120,)))
    assert state.rejection_last_uid == 500


def test_an_email_that_arrives_during_the_first_scan_is_read_next(run) -> None:
    """The end is the one from before the search, even when a newer email already matched."""
    box = Mailbox(found=(120, 503))
    box.on_search = lambda: box.client.untagged_responses.update(UIDNEXT=[b"504"])
    _, state = run(box)
    assert state.rejection_last_uid == 500


def test_a_position_still_at_zero_gets_the_bounded_scan(run) -> None:
    """An instance whose first scan was already marked done and found nothing."""
    gmail_imap.save_state(gmail_imap.GmailState(rejection_backlog_scan_complete=True, rejection_last_uidvalidity=7))
    searches, state = run(Mailbox())
    assert _bounded(searches)
    assert state.rejection_last_uid == 500


@pytest.mark.parametrize("found", [(), (120,)])
def test_without_a_mailbox_end_the_next_scan_stays_bounded(run, found: tuple[int, ...]) -> None:
    box = Mailbox(found=found, uidnext=None)
    for _ in range(2):
        searches, state = run(box)
        assert _bounded(searches)
        assert state.rejection_last_uid == 0


def _suggestions() -> int:
    conn = sqlite3.connect(detect_rejections.DB_PATH)
    try:
        return int(conn.execute("SELECT COUNT(*) FROM rejection_suggestions").fetchone()[0])
    finally:
        conn.close()


@pytest.mark.parametrize("refused", ["FROM", "BODY"])
def test_a_first_scan_with_a_refused_search_is_done_again(run, refused: str) -> None:
    box = Mailbox(found=(120,))
    box.refused = refused
    _, state = run(box)
    assert state.rejection_last_uid == 0
    assert state.rejection_backlog_scan_complete is False
    box.refused = ""
    searches, state = run(box)
    assert _bounded(searches)
    assert state.rejection_last_uid == 500
    # The email the unfinished scan already read is not put up for review twice.
    assert _suggestions() == 1


def test_an_email_the_server_refuses_keeps_the_first_scan_unfinished_for_3_days(
    run, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = [datetime(2026, 5, 1, tzinfo=UTC)]
    monkeypatch.setattr(gmail_imap, "_now", lambda: clock[0])
    box = Mailbox(found=(120,))
    box.refused = "FETCH"
    _, state = run(box)
    assert state.rejection_last_uid == 0
    assert state.rejection_backlog_scan_complete is False
    assert '"rejection_email_unreadable"' in Path(audit.LOG_PATH).read_text()
    clock[0] += timedelta(days=3)
    searches, state = run(box)
    assert _bounded(searches)
    assert state.rejection_last_uid == 500
    assert state.rejection_backlog_scan_complete is True


def test_a_manual_rescan_then_the_scheduled_run_suggests_an_email_once(run) -> None:
    gmail_imap.save_state(
        gmail_imap.GmailState(
            rejection_backlog_scan_complete=True, rejection_last_uid=100, rejection_last_uidvalidity=7
        )
    )
    box = Mailbox(found=(120,))
    run(box, since_days=30)
    assert _suggestions() == 1
    _, state = run(box)
    assert state.rejection_last_uid == 120
    assert _suggestions() == 1


@pytest.mark.parametrize(
    "before",
    [
        gmail_imap.GmailState(),
        gmail_imap.GmailState(
            rejection_backlog_scan_complete=True, rejection_last_uid=100, rejection_last_uidvalidity=7
        ),
        # The mailbox was renumbered: the next scheduled run starts over, not the rescan.
        gmail_imap.GmailState(
            rejection_backlog_scan_complete=True, rejection_last_uid=900, rejection_last_uidvalidity=3
        ),
    ],
)
def test_a_manual_rescan_never_moves_the_position(run, before: gmail_imap.GmailState) -> None:
    gmail_imap.save_state(before)
    searches, state = run(Mailbox(found=(480,)), since_days=30)
    assert _bounded(searches)
    assert state == before
    assert WHOLE_MAILBOX not in " ".join(searches)
