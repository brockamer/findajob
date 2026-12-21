"""The job-alert floor (#1469): skip alerts that arrived while the search was paused."""

from __future__ import annotations

import io
import json
import tarfile
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from findajob import gmail_alert_floor, gmail_imap, paths
from findajob.fetchers.adapters.gmail import GmailLinkedInAdapter
from findajob.web.backup import stream_backup_tarball

SENDER = "jobalerts-noreply@linkedin.com"
ADDRESS = "user@example.com"
FLOOR = datetime(2026, 12, 10, 12, 0, tzinfo=UTC)


@pytest.fixture
def cfg() -> gmail_imap.GmailConfig:
    return gmail_imap.GmailConfig(
        address=ADDRESS,
        app_password="abcdefghijklmnop",
        sender_allowlist=[SENDER],
        configured_at="2026-04-30T00:00:00Z",
    )


@pytest.fixture
def state_path(tmp_path, monkeypatch):
    p = tmp_path / "gmail_state.json"
    monkeypatch.setattr(gmail_imap, "GMAIL_STATE_PATH", str(p))
    return p


@pytest.fixture
def cfg_path(tmp_path, monkeypatch):
    p = tmp_path / "gmail.json"
    monkeypatch.setattr(gmail_imap, "GMAIL_CONFIG_PATH", str(p))
    return p


@pytest.fixture(autouse=True)
def _reset_reports():
    gmail_alert_floor._reset_unreadable_state()


def _imap_date(dt: datetime) -> str:
    return dt.strftime("%d-%b-%Y %H:%M:%S +0000")


class FakeMailbox:
    """A fake IMAP client. ``dates`` maps UID to an INTERNALDATE string.

    ``UID FETCH a,b,c (UID INTERNALDATE)`` is answered the way imaplib returns it: ONE bytes
    item per message (no literal, so no tuple), in no particular order, for example
    ``b'2 (UID 102 INTERNALDATE "01-Dec-2026 10:00:00 +0000")'``. ``BODY.PEEK[]`` is answered
    with the usual ``[(header, raw), b')']`` shape.
    """

    def __init__(self, *, uidvalidity=7, uids=(), dates=None, on_search=None):
        self.uidvalidity = uidvalidity
        self.uids = list(uids)
        self.dates = dates or {}
        self.on_search = on_search
        self.searches: list[str] = []
        self.body_fetches: list[int] = []
        self.date_fetches: list[str] = []
        self.client = MagicMock()
        self.client.login.return_value = ("OK", [])
        self.client.logout.return_value = ("OK", [])
        self.client.select = MagicMock(side_effect=self._select)
        self.client.uid = MagicMock(side_effect=self._uid)

    def _select(self, mailbox, **kw):
        self.client.untagged_responses = {"UIDVALIDITY": [str(self.uidvalidity).encode()]}
        return ("OK", [b"1"])

    def _uid(self, verb, *args):
        if verb == "SEARCH":
            crit = " ".join(a.decode() if isinstance(a, bytes) else a for a in args)
            self.searches.append(crit)
            if self.on_search:
                self.on_search()
            if "UID " in crit and ":*" in crit:
                lo = int(crit.split("UID ")[1].split(":")[0])
                found = [u for u in self.uids if u >= lo]
            else:
                found = list(self.uids)
            return ("OK", [b" ".join(str(u).encode() for u in found)])
        if verb == "FETCH" and "INTERNALDATE" in args[1]:
            self.date_fetches.append(args[0])
            items = []
            for i, uid in enumerate(int(x) for x in args[0].split(",")):
                if uid in self.dates:
                    items.append(b'%d (UID %d INTERNALDATE "%s")' % (i + 1, uid, self.dates[uid].encode()))
            return ("OK", list(reversed(items)))
        if verb == "FETCH":
            uid = int(args[0])
            self.body_fetches.append(uid)
            return ("OK", [(b"1 (UID %d BODY[] {5}" % uid, b"From: x\r\n\r\n%d" % uid), b")"])
        return ("OK", [])

    def run(self, cfg, state, **kw):
        with patch("findajob.gmail_imap.imaplib.IMAP4_SSL", return_value=self.client):
            return gmail_imap.fetch_new_messages(cfg, state, **kw)


def _pause_dates(uids, *, before):
    return {u: _imap_date(FLOOR - timedelta(days=3, hours=u) if before else FLOOR + timedelta(hours=u)) for u in uids}


# 1
def test_no_floor_returns_every_pause_period_alert(cfg, state_path):
    box = FakeMailbox(uids=range(101, 106), dates=_pause_dates(range(101, 106), before=True))
    out = box.run(cfg, gmail_imap.GmailState(last_uid=100, last_uidvalidity=7))
    assert len(out.messages) == 5
    assert out.new_uid == 105
    assert box.date_fetches == []


# 2 + 3
def test_floor_drops_old_alerts_without_fetching_bodies_and_moves_checkpoint(cfg, state_path):
    dates = _pause_dates(range(101, 104), before=True) | _pause_dates(range(104, 106), before=False)
    box = FakeMailbox(uids=range(101, 106), dates=dates)
    state = gmail_imap.GmailState(last_uid=100, last_uidvalidity=7)
    out = box.run(cfg, state, skip_before=FLOOR)
    assert box.body_fetches == [104, 105]
    assert len(out.messages) == 2
    assert out.new_uid == 105
    assert len(box.date_fetches) == 1  # one batched fetch per sender
    # the next run searches from past the dropped UIDs
    box2 = FakeMailbox(uids=range(101, 108), dates=dates)
    box2.run(cfg, replace(state, last_uid=out.new_uid), skip_before=FLOOR)
    assert "106:*" in box2.searches[0]


def test_all_dropped_still_moves_checkpoint(cfg, state_path):
    box = FakeMailbox(uids=range(101, 104), dates=_pause_dates(range(101, 104), before=True))
    out = box.run(cfg, gmail_imap.GmailState(last_uid=100, last_uidvalidity=7), skip_before=FLOOR)
    assert out.messages == []
    assert out.new_uid == 103
    assert box.body_fetches == []


def test_skipped_event_carries_count(cfg, state_path, monkeypatch):
    events = []
    monkeypatch.setattr(gmail_imap, "log_event", lambda e, **kw: events.append((e, kw)))
    box = FakeMailbox(uids=[101, 102], dates=_pause_dates([101, 102], before=True))
    box.run(cfg, gmail_imap.GmailState(last_uid=100, last_uidvalidity=7), skip_before=FLOOR)
    assert ("gmail_alerts_skipped", {"count": 2}) in events


# 6
def test_cold_start_honours_floor_and_since_days_ignores_it(cfg, state_path):
    dates = _pause_dates([50], before=True) | _pause_dates([51], before=False)
    box = FakeMailbox(uidvalidity=99, uids=[50, 51], dates=dates)
    out = box.run(cfg, gmail_imap.GmailState(last_uid=0, last_uidvalidity=1), skip_before=FLOOR)
    assert "SINCE" in box.searches[0]
    assert box.body_fetches == [51]
    assert out.new_uid == 51
    box2 = FakeMailbox(uids=[50, 51], dates=dates)
    box2.run(cfg, gmail_imap.GmailState(last_uid=0, last_uidvalidity=7), since_days=30, skip_before=FLOOR)
    assert box2.body_fetches == [50, 51]
    assert box2.date_fetches == []


# 7 (reader half)
def test_unparseable_or_missing_internaldate_is_kept(cfg, state_path):
    dates = {101: "not a date", 103: _imap_date(FLOOR - timedelta(days=1))}  # 102: no answer
    box = FakeMailbox(uids=[101, 102, 103], dates=dates)
    out = box.run(cfg, gmail_imap.GmailState(last_uid=100, last_uidvalidity=7), skip_before=FLOOR)
    assert box.body_fetches == [101, 102]
    assert out.new_uid == 103


def test_date_fetch_failure_keeps_everything(cfg, state_path):
    box = FakeMailbox(uids=[101, 102], dates={})
    orig = box._uid

    def boom(verb, *a):
        if verb == "FETCH" and "INTERNALDATE" in a[1]:
            return ("NO", [])
        return orig(verb, *a)

    box.client.uid = MagicMock(side_effect=boom)
    out = box.run(cfg, gmail_imap.GmailState(last_uid=100, last_uidvalidity=7), skip_before=FLOOR)
    assert len(out.messages) == 2


# 4
def test_floor_written_while_run_in_flight(cfg, cfg_path, state_path, tmp_path, monkeypatch):
    monkeypatch.setattr(paths, "BASE", tmp_path)
    gmail_imap.save_config(cfg)
    gmail_imap.save_state(gmail_imap.GmailState(last_uid=100, last_uidvalidity=7))
    box = FakeMailbox(uids=[101, 102], dates=_pause_dates([101, 102], before=True))
    wrote = []

    def write_now():
        if not wrote:
            wrote.append(1)
            gmail_alert_floor.write_floor(tmp_path, now=datetime.now(UTC) - timedelta(seconds=1), address=ADDRESS)

    box.on_search = write_now
    with patch("findajob.gmail_imap.imaplib.IMAP4_SSL", return_value=box.client):
        GmailLinkedInAdapter().fetch([])  # loaded state and no floor; the floor lands mid-call
    assert box.body_fetches == [101, 102]  # this run read them (the floor was read before the call)
    assert gmail_imap.load_state().last_uid == 102  # its save landed
    box.uids = [101, 102, 103, 104]
    box.dates |= _pause_dates([103, 104], before=True)
    box.body_fetches.clear()
    with patch("findajob.gmail_imap.imaplib.IMAP4_SSL", return_value=box.client):
        GmailLinkedInAdapter().fetch([])
    assert box.body_fetches == []
    assert gmail_imap.load_state().last_uid == 104


def test_adapter_passes_floor_and_since_days_ignores_it(cfg, cfg_path, state_path, tmp_path, monkeypatch):
    monkeypatch.setattr(paths, "BASE", tmp_path)
    gmail_imap.save_config(cfg)
    gmail_alert_floor.write_floor(tmp_path, now=datetime.now(UTC) - timedelta(hours=1), address=ADDRESS)
    seen = {}

    def fake(config, state, since_days=None, *, skip_before=None):
        seen.update(since_days=since_days, skip_before=skip_before)
        return gmail_imap.FetchOutcome(result=gmail_imap.TestResult.CONNECTION_ERROR)

    monkeypatch.setattr(gmail_imap, "fetch_new_messages", fake)
    GmailLinkedInAdapter().fetch([])
    assert seen["skip_before"] is not None and seen["since_days"] is None


# 5
def test_rejection_scan_ignores_floor_and_leaves_alert_checkpoint(cfg, state_path, tmp_path):
    gmail_alert_floor.write_floor(tmp_path, now=datetime.now(UTC) - timedelta(hours=1), address=ADDRESS)
    rcfg = replace(cfg, rejection_sender_allowlist=["no-reply@us.greenhouse-mail.io"])
    state = gmail_imap.GmailState(last_uid=100, last_uidvalidity=7, rejection_last_uid=500)
    box = FakeMailbox(uids=[501, 502], dates=_pause_dates([501, 502], before=True))
    with patch("findajob.gmail_imap.imaplib.IMAP4_SSL", return_value=box.client):
        out = gmail_imap.fetch_new_messages_for_rejection_scan(rcfg, state)
    assert out.new_uid == 502
    assert box.date_fetches == []
    assert (state.last_uid, state.last_uidvalidity) == (100, 7)


# 8
def test_old_floor_does_not_hide_a_later_pause(cfg, state_path):
    old_floor = FLOOR - timedelta(days=30)
    # alerts from a later pause arrived after the old floor
    box = FakeMailbox(uids=[101, 102], dates=_pause_dates([101, 102], before=False))
    out = box.run(cfg, gmail_imap.GmailState(last_uid=100, last_uidvalidity=7), skip_before=old_floor)
    assert len(out.messages) == 2


# 7 (read_floor)
class TestReadFloor:
    def _write(self, tmp_path, body):
        p = tmp_path / gmail_alert_floor.FLOOR_RELPATH
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(body if isinstance(body, str) else json.dumps(body))

    def test_round_trip_and_no_plain_address(self, tmp_path):
        now = datetime(2026, 12, 11, tzinfo=UTC)
        gmail_alert_floor.write_floor(tmp_path, now=now, address=" User@Example.com ")
        text = (tmp_path / gmail_alert_floor.FLOOR_RELPATH).read_text()
        assert "example.com" not in text.lower()
        assert gmail_alert_floor.read_floor(tmp_path, address=ADDRESS) == now

    def test_missing_is_none(self, tmp_path):
        assert gmail_alert_floor.read_floor(tmp_path, address=ADDRESS) is None

    @pytest.mark.parametrize("body", ["{not json", "[]", '"x"', "{}", '{"skip_before": 5}'])
    def test_bad_file_is_none(self, tmp_path, body):
        self._write(tmp_path, body)
        assert gmail_alert_floor.read_floor(tmp_path, address=ADDRESS) is None

    def test_future_is_none(self, tmp_path):
        gmail_alert_floor.write_floor(tmp_path, now=datetime.now(UTC) + timedelta(days=2), address=ADDRESS)
        assert gmail_alert_floor.read_floor(tmp_path, address=ADDRESS) is None

    def test_other_mailbox_is_none(self, tmp_path):
        gmail_alert_floor.write_floor(tmp_path, now=FLOOR, address="other@example.com")
        assert gmail_alert_floor.read_floor(tmp_path, address=ADDRESS) is None

    def test_unreadable_logs_once_with_reason_not_error(self, tmp_path, monkeypatch):
        events = []
        monkeypatch.setattr(gmail_alert_floor, "log_event", lambda e, **kw: events.append((e, kw)))
        self._write(tmp_path, "{bad")
        for _ in range(3):
            gmail_alert_floor.read_floor(tmp_path, address=ADDRESS)
        assert len(events) == 1
        assert events[0][0] == "gmail_alert_floor_unreadable"
        assert "reason" in events[0][1] and "error" not in events[0][1]

    def test_write_failure_raises_oserror(self, tmp_path):
        (tmp_path / "config").write_text("a file, not a directory")
        with pytest.raises(OSError):
            gmail_alert_floor.write_floor(tmp_path, now=FLOOR, address=ADDRESS)


# 9
def test_backup_carries_floor_with_gmail_state(tmp_path):
    base = tmp_path / "root"
    (base / "data").mkdir(parents=True)
    import sqlite3

    db = base / "data" / "pipeline.db"
    sqlite3.connect(db).close()
    (base / "config").mkdir()
    (base / "config" / "gmail_state.json").write_text("{}")
    gmail_alert_floor.write_floor(base, now=FLOOR, address=ADDRESS)
    raw = b"".join(stream_backup_tarball(base, db))
    with tarfile.open(fileobj=io.BytesIO(raw), mode="r:gz") as tar:
        names = tar.getnames()
        member = tar.extractfile("state/config/gmail_alert_floor.json")
        assert member is not None
        (base / "config" / "gmail_alert_floor.json").unlink()
        restored = Path(tmp_path / "restored" / "config")
        restored.mkdir(parents=True)
        (restored / "gmail_alert_floor.json").write_bytes(member.read())
    assert "state/config/gmail_state.json" in names
    assert gmail_alert_floor.read_floor(restored.parent, address=ADDRESS) == FLOOR


@pytest.fixture
def los_angeles_tz(monkeypatch):
    import time

    monkeypatch.setenv("TZ", "America/Los_Angeles")
    time.tzset()
    yield
    monkeypatch.undo()
    time.tzset()


def test_floor_comparison_is_zone_independent(cfg, state_path, los_angeles_tz):
    """Internaldate2tuple returns local time; the comparison must still be exact in UTC."""
    dates = {
        101: _imap_date(FLOOR - timedelta(hours=1)),
        102: _imap_date(FLOOR + timedelta(hours=1)),
    }
    box = FakeMailbox(uids=[101, 102], dates=dates)
    out = box.run(cfg, gmail_imap.GmailState(last_uid=100, last_uidvalidity=7), skip_before=FLOOR)
    assert box.body_fetches == [102]
    assert out.new_uid == 102
