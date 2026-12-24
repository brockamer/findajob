"""A refused search or email never makes a Gmail reader skip mail (#1444).

Every test runs one of the two readers, the job-alert adapter or the rejection check, against
a fake mailbox that answers searches by their criteria and records each email it hands over.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from findajob import audit, fetchers, gmail_imap, paths
from findajob.db.migrate import apply_pending
from findajob.fetchers.adapters.gmail import GmailLinkedInAdapter
from scripts import detect_rejections

ALERT_A = "alerts-a@example.com"
ALERT_B = "alerts-b@example.com"
# Two of the built-in rejection senders.
REJECT_A = "us.greenhouse-mail.io"
REJECT_B = "ashbyhq.com"


def _raw(uid: int) -> bytes:
    return (
        b"From: Example Hiring Team <no-reply@us.greenhouse-mail.io>\r\n"
        b"Subject: Your application to Example Corp\r\n"
        b"Date: Sat, 02 May 2026 10:00:00 +0000\r\n"
        b"Message-ID: <refused-%d@us.greenhouse-mail.io>\r\n"
        b"Content-Type: text/plain; charset=utf-8\r\n\r\n"
        b"Thank you for your interest in Example Corp. Unfortunately, we will not be moving forward "
        b"with your application.\r\n" % uid
    )


class Mailbox:
    """A fake IMAP server. ``mail`` maps a UID to the sender its search matches."""

    def __init__(self, *, uidvalidity: int = 7, end: int | None = 500) -> None:
        self.uidvalidity = uidvalidity
        self.end = end  # None: the server sends no UIDNEXT
        self.mail: dict[int, str] = {}
        self.refused_searches: set[str] = set()
        self.refused_emails: set[int] = set()
        self.downloaded: list[int] = []
        self.on_search: Callable[[str], None] = lambda _criteria: None
        self.client = MagicMock()
        self.client.login.return_value = ("OK", [])
        self.client.select.side_effect = self._select
        self.client.uid.side_effect = self._uid

    def _select(self, *_a: object, **_k: object) -> tuple[str, list[bytes]]:
        self.client.untagged_responses = {"UIDVALIDITY": [str(self.uidvalidity).encode()]}
        if self.end is not None:
            end = max([self.end, *self.mail])
            self.client.untagged_responses["UIDNEXT"] = [str(end + 1).encode()]
        return "OK", [b"1"]

    def _uid(self, verb: str, *args: str) -> tuple[str, list]:
        if verb == "SEARCH":
            criteria = args[0]
            if any(word in criteria for word in self.refused_searches):
                return "NO", [b""]
            found = [u for u, sender in self.mail.items() if f'"{sender}"' in criteria]
            if ":*" in criteria:
                low = int(criteria.split("UID ")[1].split(":")[0])
                # RFC 3501: n:* always includes the top message, even below n.
                found = [u for u in found if u >= low or u == max(self.mail)]
            self.on_search(criteria)
            return "OK", [b" ".join(str(u).encode() for u in sorted(found))]
        uid = int(args[0])
        if uid in self.refused_emails:
            return "NO", [b""]
        self.downloaded.append(uid)
        return "OK", [(b"x", _raw(uid)), b")"]


class Reader:
    """One of the two readers, run the way its cron runs it."""

    def __init__(self, name: str, monkeypatch: pytest.MonkeyPatch) -> None:
        self.name = name
        self.a, self.b = (ALERT_A, ALERT_B) if name == "alerts" else (REJECT_A, REJECT_B)
        self._monkeypatch = monkeypatch

    def run(self, box: Mailbox, since_days: int | None = None) -> None:
        self._monkeypatch.setattr(gmail_imap.imaplib, "IMAP4_SSL", lambda *_a, **_k: box.client)
        if self.name == "alerts":
            GmailLinkedInAdapter(since_days=since_days).fetch([])
        else:
            assert detect_rejections.main(since_days=since_days) == 0

    def start_at(self, uid: int, uidvalidity: int = 7) -> None:
        """A reader that has read up to ``uid``."""
        if self.name == "alerts":
            state = gmail_imap.GmailState(last_uid=uid, last_uidvalidity=uidvalidity)
        else:
            state = gmail_imap.GmailState(
                rejection_backlog_scan_complete=True,
                rejection_last_uid=uid,
                rejection_last_uidvalidity=uidvalidity,
            )
        gmail_imap.save_state(state)

    def position(self) -> tuple[int, int]:
        """The saved ``(position, validity number)``."""
        state = gmail_imap.load_state()
        if self.name == "alerts":
            return state.last_uid, state.last_uidvalidity
        return state.rejection_last_uid, state.rejection_last_uidvalidity


@pytest.fixture
def setup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(gmail_imap, "GMAIL_CONFIG_PATH", str(tmp_path / "gmail.json"))
    monkeypatch.setattr(gmail_imap, "GMAIL_STATE_PATH", str(tmp_path / "gmail_state.json"))
    monkeypatch.setattr(audit, "LOG_PATH", str(tmp_path / "events.jsonl"))
    monkeypatch.setattr(paths, "BASE", tmp_path)
    monkeypatch.setattr(detect_rejections, "DB_PATH", str(tmp_path / "pipeline.db"))
    monkeypatch.setattr(detect_rejections.ntfy, "send", lambda **_k: None)
    monkeypatch.setattr(fetchers, "notify_send_raw", lambda *_a, **_k: None)
    monkeypatch.setattr(fetchers, "parse_jobs_from_email_imap", lambda _msg: [])
    conn = sqlite3.connect(tmp_path / "pipeline.db")
    apply_pending(conn)
    conn.close()
    gmail_imap.save_config(
        gmail_imap.GmailConfig(
            address="user@example.com",
            app_password="abcdefghijklmnop",
            sender_allowlist=[ALERT_A, ALERT_B],
            configured_at="2026-04-30T00:00:00Z",
        )
    )
    return tmp_path


@pytest.fixture(params=["alerts", "rejection"])
def reader(request: pytest.FixtureRequest, setup: Path, monkeypatch: pytest.MonkeyPatch) -> Reader:
    return Reader(request.param, monkeypatch)


def test_a_refused_search_does_not_skip_its_email(reader: Reader) -> None:
    reader.start_at(500)
    box = Mailbox()
    box.mail = {501: reader.a, 502: reader.b}
    box.refused_searches = {reader.a}
    reader.run(box)
    assert box.downloaded == [502]  # what it did find is used at once
    assert reader.position() == (500, 7)
    box.refused_searches = set()
    reader.run(box)
    assert box.downloaded == [502, 501]  # and not downloaded a second time
    assert reader.position() == (502, 7)


def test_a_refused_search_after_a_renumbering_reads_the_window_again(reader: Reader) -> None:
    reader.start_at(900, uidvalidity=3)
    box = Mailbox(end=30)
    box.mail = {20: reader.a, 30: reader.b}
    box.refused_searches = {reader.a}
    reader.run(box)
    assert reader.position() == (900, 3)
    box.refused_searches = set()
    reader.run(box)
    assert box.downloaded == [30, 20]
    assert reader.position() == (30, 7)


def test_an_email_that_arrives_during_a_run_is_read_next(reader: Reader) -> None:
    reader.start_at(500)
    box = Mailbox()

    def arrive(criteria: str) -> None:
        # Both arrive after the first sender was searched, before the second is.
        if reader.a in criteria and not box.mail:
            box.mail.update({501: reader.a, 502: reader.b})

    box.on_search = arrive
    reader.run(box)
    reader.run(box)
    assert sorted(box.downloaded) == [501, 502]
    assert reader.position() == (502, 7)


def test_a_refused_email_is_tried_again(reader: Reader) -> None:
    reader.start_at(500)
    box = Mailbox()
    box.mail = {501: reader.a, 502: reader.b}
    box.refused_emails = {501}
    reader.run(box)
    assert reader.position() == (500, 7)
    box.refused_emails = set()
    reader.run(box)
    assert box.downloaded == [502, 501]
    assert reader.position() == (502, 7)


# ── the held stretch in the state file ──────────────────────────────────


@pytest.mark.parametrize("reader_name", ["alerts", "rejection"])
@pytest.mark.parametrize(
    "change",
    [
        {"since": None},
        {"since": "not a date"},
        {"since": 5},
        {"uidvalidity": None},
        {"uidvalidity": "7"},
        {"uidvalidity": -1},
        {"uidvalidity": True},
        {"uids": None},
        {"uids": 501},
        {"uids": "501"},
        {"uids": [501, "junk"]},
        {"uids": [501, -2]},
        {"uids": [501, 2.5]},
        {"uids": [[501]]},
    ],
)
def test_an_unreadable_held_field_reads_as_nothing_held(setup: Path, reader_name: str, change: dict) -> None:
    held = {"since": "2026-05-01T00:00:00Z", "uidvalidity": 7, "uids": [501]} | change
    payload = {"_schema": 1, "last_uid": 9}
    payload |= {f"{reader_name}_held_{key}": value for key, value in held.items() if value is not None}
    Path(gmail_imap.GMAIL_STATE_PATH).write_text(json.dumps(payload))
    assert gmail_imap.load_state() == gmail_imap.GmailState(last_uid=9)


def test_a_held_stretch_round_trips(setup: Path) -> None:
    state = gmail_imap.GmailState(
        alerts_held_since="2026-05-01T00:00:00Z",
        alerts_held_uidvalidity=7,
        alerts_held_uids=(501, 502),
        rejection_held_since="2026-05-02T00:00:00Z",
        rejection_held_uidvalidity=8,
    )
    gmail_imap.save_state(state)
    assert gmail_imap.load_state() == state


def test_the_state_file_stays_small_with_a_long_list(setup: Path) -> None:
    """After a renumbering the list can cover about 30 days of matching emails."""
    gmail_imap.save_state(gmail_imap.GmailState(rejection_held_uids=tuple(range(100_000, 105_000))))
    assert Path(gmail_imap.GMAIL_STATE_PATH).stat().st_size < 100_000
