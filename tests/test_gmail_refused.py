"""A refused search or email never makes a Gmail reader skip mail (#1444).

Every test runs one of the two readers, the job-alert adapter or the rejection check, against
a fake mailbox that answers searches by their criteria and records each email it hands over.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from fastapi.testclient import TestClient

from findajob import audit, fetchers, gmail_alert_floor, gmail_imap, gmail_setup, paths
from findajob.db.migrate import apply_pending
from findajob.fetchers.adapters.gmail import GmailLinkedInAdapter
from findajob.onboarding import mark_complete
from findajob.web.app import create_app
from scripts import detect_rejections
from tests import test_triage_linkedin_company_waits as waits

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
    # The second search matched 502, but the mailbox ended at 500 when the run began.
    assert box.downloaded == []
    assert reader.position() == (500, 7)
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


def _events(name: str) -> list[dict]:
    path = Path(audit.LOG_PATH)
    lines = path.read_text().splitlines() if path.exists() else []
    return [event for event in map(json.loads, lines) if event["event"] == name]


def _held(reader: Reader) -> tuple[str | None, tuple[int, ...]]:
    state = gmail_imap.load_state()
    return getattr(state, f"{reader.name}_held_since"), getattr(state, f"{reader.name}_held_uids")


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> list[datetime]:
    now = [datetime(2026, 5, 1, tzinfo=UTC)]
    monkeypatch.setattr(gmail_imap, "_now", lambda: now[0])
    return now


def test_144_held_runs_download_each_email_once_then_the_position_moves_on(
    reader: Reader, clock: list[datetime]
) -> None:
    """Every 30 minutes for 3 days, one search refused every time, across two limits."""
    reader.start_at(500)
    box = Mailbox(end=510)
    box.mail = {501: reader.a, 502: reader.b, 503: reader.b}
    box.refused_searches = {reader.a}
    for _ in range(144):
        reader.run(box)
        clock[0] += timedelta(minutes=30)
    assert box.downloaded == [502, 503]
    assert reader.position() == (500, 7)
    assert _events("gmail_position_moved_on") == []

    reader.run(box)  # 3 days after the first refusal: on to the mailbox end
    assert reader.position() == (510, 7)
    assert _held(reader) == (None, ())
    [moved] = _events("gmail_position_moved_on")
    assert (moved["reader"], moved["count"]) == (reader.name, 1)

    box.mail.update({511: reader.a, 512: reader.b})
    for _ in range(144):
        clock[0] += timedelta(minutes=30)
        reader.run(box)
    assert box.downloaded == [502, 503, 512]
    assert reader.position() == (510, 7)  # a new hold, counted from its own start
    assert len(_events("gmail_position_moved_on")) == 1
    clock[0] += timedelta(minutes=30)
    reader.run(box)
    assert reader.position() == (512, 7)
    assert len(_events("gmail_position_moved_on")) == 2


def test_a_complete_run_ends_a_hold_and_the_next_one_starts_afresh(reader: Reader, clock: list[datetime]) -> None:
    reader.start_at(500)
    box = Mailbox()
    box.mail = {501: reader.a}
    box.refused_emails = {501}
    reader.run(box)
    clock[0] += timedelta(days=2)
    box.refused_emails = set()
    reader.run(box)
    assert _held(reader) == (None, ())
    box.mail[502] = reader.a
    box.refused_emails = {502}
    clock[0] += timedelta(days=2)
    reader.run(box)
    assert reader.position() == (501, 7)
    assert _held(reader)[0] == "2026-05-05T00:00:00Z"


@pytest.mark.parametrize("failure", [ConnectionError(), RuntimeError("boom")])
def test_a_run_that_cannot_connect_changes_no_hold(reader: Reader, failure: Exception, clock: list[datetime]) -> None:
    reader.start_at(500)
    box = Mailbox()
    box.mail = {501: reader.a, 502: reader.b}
    box.refused_emails = {501}
    reader.run(box)
    before = gmail_imap.load_state()
    clock[0] += timedelta(days=4)
    box.client.select.side_effect = failure
    reader.run(box)
    assert gmail_imap.load_state() == before


def test_a_failed_sign_in_changes_no_hold(setup: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    reader = Reader("alerts", monkeypatch)
    reader.start_at(500)
    box = Mailbox()
    box.mail = {501: reader.a, 502: reader.b}
    box.refused_emails = {501}
    reader.run(box)
    before = gmail_imap.load_state()
    box.client.login.side_effect = gmail_imap.imaplib.IMAP4.error(b"[AUTHENTICATIONFAILED]")
    reader.run(box)
    after = gmail_imap.load_state()
    assert after.auth_failure_streak == 1
    assert (after.last_uid, after.alerts_held_since, after.alerts_held_uids) == (
        before.last_uid,
        before.alerts_held_since,
        (502,),
    )


def test_a_first_read_stays_a_first_read_until_it_is_complete(reader: Reader, clock: list[datetime]) -> None:
    box = Mailbox()
    box.mail = {120: reader.a, 130: reader.b}
    box.refused_emails = {120}
    reader.run(box)
    reader.run(box)
    assert box.downloaded == [130]
    assert reader.position() == (0, 0)
    assert gmail_imap.load_state().rejection_backlog_scan_complete is False
    box.refused_emails = set()
    reader.run(box)
    assert box.downloaded == [130, 120]
    assert reader.position() == (500, 7)
    assert gmail_imap.load_state().rejection_backlog_scan_complete is (reader.name == "rejection")


def test_without_a_mailbox_end(reader: Reader) -> None:
    box = Mailbox(end=None)
    box.mail = {120: reader.a}
    reader.run(box)
    assert reader.position() == (0, 0)  # a first read: not set
    reader.start_at(900, uidvalidity=3)
    reader.run(box)
    assert reader.position() == (0, 0)  # after a renumbering: not set
    reader.start_at(100)
    reader.run(box)
    assert reader.position() == (120, 7)  # a normal run: the highest email read


def test_an_answer_without_the_email_counts_as_refused(reader: Reader) -> None:
    reader.start_at(500)
    box = Mailbox()
    box.mail = {501: reader.a}
    answer = box.client.uid.side_effect
    box.client.uid.side_effect = lambda verb, *args: ("OK", [None]) if verb == "FETCH" else answer(verb, *args)
    reader.run(box)
    assert reader.position() == (500, 7)


def test_a_state_file_from_before_the_hold_reads_on(reader: Reader) -> None:
    payload = {
        "_schema": 1,
        "last_uid": 500,
        "last_uidvalidity": 7,
        "rejection_last_uid": 500,
        "rejection_last_uidvalidity": 7,
        "rejection_backlog_scan_complete": True,
    }
    Path(gmail_imap.GMAIL_STATE_PATH).write_text(json.dumps(payload))
    box = Mailbox()
    box.mail = {501: reader.a}
    reader.run(box)
    assert box.downloaded == [501]
    assert reader.position() == (501, 7)


def test_an_email_dropped_by_a_pause_window_counts_as_read(setup: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    reader = Reader("alerts", monkeypatch)
    reader.start_at(500)
    now = datetime.now(UTC)
    gmail_alert_floor.write_floor(
        setup, now=now - timedelta(hours=1), address="user@example.com", paused_since=now - timedelta(days=9)
    )
    dated = (now - timedelta(days=2)).strftime("%d-%b-%Y %H:%M:%S +0000")
    box = Mailbox()
    box.mail = {501: reader.a, 502: reader.b}
    box.refused_searches = {reader.b}
    answer = box.client.uid.side_effect
    date_requests: list[str] = []

    def with_dates(verb: str, *args: str) -> tuple[str, list]:
        if verb == "FETCH" and "INTERNALDATE" in args[1]:
            date_requests.append(args[0])
            return "OK", [f'1 (UID {args[0]} INTERNALDATE "{dated}")'.encode()]
        return answer(verb, *args)

    box.client.uid.side_effect = with_dates
    reader.run(box)
    reader.run(box)
    assert box.downloaded == []
    assert date_requests == ["501"]
    assert _held(reader)[1] == (501,)


@pytest.mark.parametrize("start", [(0, 0), (500, 7), (900, 6)])
def test_a_backfill_never_moves_the_position(
    setup: Path, monkeypatch: pytest.MonkeyPatch, start: tuple[int, int]
) -> None:
    """It could pass mail Gmail refused, or save an old position under a new validity number."""
    reader = Reader("alerts", monkeypatch)
    reader.start_at(*start)
    box = Mailbox()
    box.mail = {501: reader.a, 502: reader.b}
    box.refused_emails = {501}
    reader.run(box, since_days=14)
    assert box.downloaded == [502]
    assert reader.position() == start
    assert _held(reader) == (None, ())


def test_a_backfill_leaves_a_held_stretch_alone(setup: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    reader = Reader("alerts", monkeypatch)
    reader.start_at(500)
    box = Mailbox()
    box.mail = {501: reader.a, 502: reader.b}
    box.refused_emails = {501}
    reader.run(box)
    held = _held(reader)
    reader.run(box, since_days=14)
    assert box.downloaded == [502, 502]  # a backfill reads everything it finds
    assert _held(reader) == held
    assert reader.position() == (500, 7)


# ── the state changes while a reader runs ───────────────────────────────


def test_a_reader_saves_only_its_own_part(reader: Reader) -> None:
    """The other reader finishes during this one's search: its new position stays."""
    reader.start_at(500)
    box = Mailbox()
    box.mail = {501: reader.a}
    other = (
        {"rejection_last_uid": 777, "rejection_last_uidvalidity": 7}
        if reader.name == "alerts"
        else {"last_uid": 777, "last_uidvalidity": 7}
    )
    box.on_search = lambda _criteria: gmail_imap.save_state(replace(gmail_imap.load_state(), **other))
    reader.run(box)
    state = gmail_imap.load_state()
    assert {key: getattr(state, key) for key in other} == other
    assert reader.position() == (501, 7)


@pytest.mark.parametrize("sign_in_fails", [False, True])
def test_another_mailbox_connected_during_a_run_gets_nothing_from_it(reader: Reader, sign_in_fails: bool) -> None:
    reader.start_at(500)
    box = Mailbox()
    box.mail = {501: reader.a}

    def connect_another(*_a: object) -> tuple[str, list]:
        gmail_setup.write_verified("new@example.com", "abcdefghijklmnop", [ALERT_A])
        if sign_in_fails:
            raise gmail_imap.imaplib.IMAP4.error(b"[AUTHENTICATIONFAILED]")
        return "OK", []

    box.client.login.side_effect = connect_another
    reader.run(box)
    state = gmail_imap.load_state()
    assert replace(state, last_login_at=None) == gmail_imap.GmailState()


def test_a_second_renumbering_during_a_hold_drops_the_list(reader: Reader) -> None:
    reader.start_at(500)
    box = Mailbox()
    box.mail = {501: reader.a, 502: reader.b}
    box.refused_emails = {501}
    reader.run(box)
    box.uidvalidity, box.end = 9, 600
    box.refused_emails = set()
    reader.run(box)
    assert box.downloaded == [502, 501, 502]  # the same number means another email now
    assert reader.position() == (600, 9)
    assert _held(reader) == (None, ())


def test_a_normal_run_does_not_pass_mail_the_search_has_not_shown(reader: Reader) -> None:
    """The mailbox end already counts the new email, but Gmail's search does not find it yet."""
    reader.start_at(500)
    box = Mailbox(end=501)
    reader.run(box)
    assert reader.position() == (500, 7)
    box.mail = {501: reader.a}
    reader.run(box)
    assert box.downloaded == [501]


@pytest.mark.parametrize("how", ["card", "setup link"])
def test_another_mailbox_starts_with_nothing_held(setup: Path, how: str) -> None:
    gmail_imap.save_state(
        gmail_imap.GmailState(
            alerts_held_since="2026-05-01T00:00:00Z",
            alerts_held_uidvalidity=7,
            alerts_held_uids=(501,),
            rejection_held_since="2026-05-01T00:00:00Z",
            rejection_held_uidvalidity=7,
            rejection_held_uids=(502,),
        )
    )
    if how == "setup link":
        gmail_setup.write_verified("new@example.com", "abcdefghijklmnop", [ALERT_A])
    else:
        (setup / "companies").mkdir()
        mark_complete(setup)
        with patch("findajob.gmail_imap.test_login", return_value=gmail_imap.TestResult.SUCCESS):
            response = TestClient(
                create_app(companies_root=setup / "companies", db_path=setup / "pipeline.db", base_root=setup),
                headers={"HX-Request": "true"},
            ).post(
                "/config/gmail/save",
                data={"address": "new@example.com", "app_password": "abcdefghijklmnop", "sender_allowlist": ALERT_A},
            )
        assert response.status_code == 200
    state = gmail_imap.load_state()
    assert (state.alerts_held_since, state.alerts_held_uids) == (None, ())
    assert (state.rejection_held_since, state.rejection_held_uids) == (None, ())


# ── the rejection check's suggestions ───────────────────────────────────


@pytest.mark.parametrize("answer", ["confirmed", "dismissed", "elsewhere"])
def test_an_answered_rejection_stays_answered_over_a_held_stretch(
    setup: Path, monkeypatch: pytest.MonkeyPatch, answer: str
) -> None:
    sent: list[dict] = []
    monkeypatch.setattr(detect_rejections.ntfy, "send", lambda **kwargs: sent.append(kwargs))
    reader = Reader("rejection", monkeypatch)
    reader.start_at(500)
    box = Mailbox()
    box.mail = {501: reader.a}
    box.refused_searches = {reader.b}
    reader.run(box)
    conn = sqlite3.connect(detect_rejections.DB_PATH)
    conn.execute("UPDATE rejection_suggestions SET user_action = ?", (answer,))
    conn.commit()
    reader.run(box)
    # And when the email is read again (the list is gone): still the same answered row.
    reader.start_at(500)
    reader.run(box)
    rows = conn.execute("SELECT user_action FROM rejection_suggestions").fetchall()
    conn.close()
    assert rows == [(answer,)]
    assert len(sent) == 1


def test_a_crash_before_the_suggestions_are_stored_reads_the_email_again(
    setup: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    reader = Reader("rejection", monkeypatch)
    reader.start_at(500)
    box = Mailbox()
    box.mail = {501: reader.a}
    box.refused_searches = {reader.b}
    with monkeypatch.context() as broken:
        broken.setattr(detect_rejections, "_persist_suggestion", MagicMock(side_effect=sqlite3.OperationalError))
        with pytest.raises(sqlite3.OperationalError):
            reader.run(box)
    assert _held(reader) == (None, ())
    reader.run(box)
    assert box.downloaded == [501, 501]


# ── job alerts through triage ───────────────────────────────────────────


def test_a_held_alert_costs_one_linkedin_lookup(setup: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The alert's job is already stored under another address, so only the read list stops a second lookup."""
    conn = waits._seed(setup)
    waits._seed_job(conn, "Senior Widget Engineer", "Acme", "", "https://example.com/other-address")
    monkeypatch.setattr(fetchers, "parse_jobs_from_email_imap", lambda _msg: [waits._alert(1)])
    reader = Reader("alerts", monkeypatch)
    reader.start_at(500)
    box = Mailbox()
    box.mail = {501: reader.a}
    box.refused_searches = {reader.b}
    monkeypatch.setattr(gmail_imap.imaplib, "IMAP4_SSL", lambda *_a, **_k: box.client)
    lookups: list[str] = []
    for _ in range(3):
        with pytest.MonkeyPatch.context() as run:
            waits._triage(setup, run, [GmailLinkedInAdapter()], waits._fake_fetch(lookups, company="Acme"))
    assert len(lookups) == 1
    assert conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 1
    conn.close()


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
