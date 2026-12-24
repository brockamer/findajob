"""The job-alert floor (#1469): skip alerts that arrived while the search was paused."""

from __future__ import annotations

import io
import json
import tarfile
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock, patch

import pytest

from findajob import gmail_alert_floor, gmail_imap, paths
from findajob.fetchers.adapters.gmail import GmailLinkedInAdapter
from findajob.gmail_alert_floor import AlertFloor
from findajob.web.backup import stream_backup_tarball

SENDER = "jobalerts-noreply@linkedin.com"
ADDRESS = "user@example.com"
FLOOR = datetime(2026, 12, 10, 12, 0, tzinfo=UTC)
START = FLOOR - timedelta(days=10)
WINDOW = (AlertFloor(skip_from=START, skip_before=FLOOR),)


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

    def __init__(self, *, uidvalidity=7, uids=(), dates=None, on_search=None, uidnext=None):
        self.uidvalidity = uidvalidity
        self.uidnext = uidnext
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
        if self.uidnext is not None:
            self.client.untagged_responses["UIDNEXT"] = [str(self.uidnext).encode()]
        return ("OK", [b"1"])

    def _uid(self, verb, *args):
        if verb == "SEARCH":
            crit = " ".join(a.decode() if isinstance(a, bytes) else a for a in args)
            self.searches.append(crit)
            if self.on_search:
                self.on_search()
            if "UID " in crit and ":*" in crit:
                lo = int(crit.split("UID ")[1].split(":")[0])
                found = [u for u in self.uids if u >= lo] or [max(self.uids)]  # RFC 3501: n:* returns the top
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
    out = box.run(cfg, state, floor=WINDOW)
    assert box.body_fetches == [104, 105]
    assert len(out.messages) == 2
    assert out.new_uid == 105
    assert len(box.date_fetches) == 1  # one batched fetch per sender
    # the next run searches from past the dropped UIDs
    box2 = FakeMailbox(uids=range(101, 108), dates=dates)
    box2.run(cfg, replace(state, last_uid=out.new_uid), floor=WINDOW)
    assert "106:*" in box2.searches[0]


def test_all_dropped_still_moves_checkpoint(cfg, state_path):
    box = FakeMailbox(uids=range(101, 104), dates=_pause_dates(range(101, 104), before=True))
    out = box.run(cfg, gmail_imap.GmailState(last_uid=100, last_uidvalidity=7), floor=WINDOW)
    assert out.messages == []
    assert out.new_uid == 103
    assert box.body_fetches == []


def test_skipped_event_carries_count(cfg, state_path, monkeypatch):
    events = []
    monkeypatch.setattr(gmail_imap, "log_event", lambda e, **kw: events.append((e, kw)))
    box = FakeMailbox(uids=[101, 102], dates=_pause_dates([101, 102], before=True))
    box.run(cfg, gmail_imap.GmailState(last_uid=100, last_uidvalidity=7), floor=WINDOW)
    assert ("gmail_alerts_skipped", {"count": 2}) in events


# 6
def test_cold_start_honours_floor_and_since_days_ignores_it(cfg, state_path):
    dates = _pause_dates([50], before=True) | _pause_dates([51], before=False)
    box = FakeMailbox(uidvalidity=99, uids=[50, 51], dates=dates, uidnext=52)
    out = box.run(cfg, gmail_imap.GmailState(last_uid=0, last_uidvalidity=1), floor=WINDOW)
    assert "SINCE" in box.searches[0]
    assert box.body_fetches == [51]
    assert out.new_uid == 51
    box2 = FakeMailbox(uids=[50, 51], dates=dates)
    box2.run(cfg, gmail_imap.GmailState(last_uid=0, last_uidvalidity=7), since_days=30, floor=WINDOW)
    assert box2.body_fetches == [50, 51]
    assert box2.date_fetches == []


# 7 (reader half)
def test_unparseable_or_missing_internaldate_is_kept(cfg, state_path):
    dates = {101: "not a date", 103: _imap_date(FLOOR - timedelta(days=1))}  # 102: no answer
    box = FakeMailbox(uids=[101, 102, 103], dates=dates)
    out = box.run(cfg, gmail_imap.GmailState(last_uid=100, last_uidvalidity=7), floor=WINDOW)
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
    out = box.run(cfg, gmail_imap.GmailState(last_uid=100, last_uidvalidity=7), floor=WINDOW)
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
            gmail_alert_floor.write_floor(
                tmp_path, now=datetime.now(UTC) - timedelta(seconds=1), address=ADDRESS, paused_since=START
            )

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
    gmail_alert_floor.write_floor(
        tmp_path, now=datetime.now(UTC) - timedelta(hours=1), address=ADDRESS, paused_since=START
    )
    seen = {}

    def fake(config, state, since_days=None, *, floor=None):
        seen.update(since_days=since_days, floor=floor)
        return gmail_imap.FetchOutcome(result=gmail_imap.TestResult.CONNECTION_ERROR)

    monkeypatch.setattr(gmail_imap, "fetch_new_messages", fake)
    GmailLinkedInAdapter().fetch([])
    assert seen["floor"] and seen["since_days"] is None


# 5
def test_rejection_scan_ignores_floor_and_leaves_alert_checkpoint(cfg, state_path, tmp_path, monkeypatch):
    gmail_alert_floor.write_floor(
        tmp_path, now=datetime.now(UTC) - timedelta(hours=1), address=ADDRESS, paused_since=START
    )

    def boom(*a, **k):
        raise AssertionError("the rejection scan must never read the floor")

    monkeypatch.setattr(gmail_alert_floor, "read_floor", boom)
    rcfg = replace(cfg, rejection_sender_allowlist=["no-reply@us.greenhouse-mail.io"])
    state = gmail_imap.GmailState(last_uid=100, last_uidvalidity=7, rejection_last_uid=500)
    box = FakeMailbox(uids=[501, 502], dates=_pause_dates([501, 502], before=True))
    with patch("findajob.gmail_imap.imaplib.IMAP4_SSL", return_value=box.client):
        out = gmail_imap.fetch_new_messages_for_rejection_scan(rcfg, state)
    assert out.new_uid == 502
    assert box.date_fetches == []
    assert (state.last_uid, state.last_uidvalidity) == (100, 7)


# 8 (I1): the window has a lower bound; later pauses are read
def test_window_bounds_are_start_inclusive_end_exclusive(cfg, state_path):
    dates = {
        101: _imap_date(START - timedelta(hours=1)),  # before the pause: never read, KEPT
        102: _imap_date(START),  # exactly skip_from: skipped
        103: _imap_date(FLOOR - timedelta(seconds=1)),  # skipped
        104: _imap_date(FLOOR),  # exactly skip_before: KEPT
    }
    box = FakeMailbox(uids=[101, 102, 103, 104], dates=dates)
    out = box.run(cfg, gmail_imap.GmailState(last_uid=100, last_uidvalidity=7), floor=WINDOW)
    assert box.body_fetches == [101, 104]
    assert out.new_uid == 104


def test_later_unticked_pause_is_read_with_an_old_window_present(cfg, state_path):
    old = (AlertFloor(skip_from=START - timedelta(days=30), skip_before=START - timedelta(days=20)),)
    dates = {101: _imap_date(FLOOR - timedelta(days=2)), 102: _imap_date(FLOOR - timedelta(days=1))}
    box = FakeMailbox(uids=[101, 102], dates=dates)
    out = box.run(cfg, gmail_imap.GmailState(last_uid=100, last_uidvalidity=7), floor=old)
    assert len(out.messages) == 2


def test_unknown_month_in_internaldate_is_kept_not_fatal(cfg, state_path):
    dates = {101: "01-Xyz-2026 10:00:00 +0000", 102: _imap_date(FLOOR - timedelta(days=1))}
    box = FakeMailbox(uids=[101, 102], dates=dates)
    out = box.run(cfg, gmail_imap.GmailState(last_uid=100, last_uidvalidity=7), floor=WINDOW)
    assert out.result == gmail_imap.TestResult.SUCCESS
    assert box.body_fetches == [101]


# M1
def test_top_uid_below_checkpoint_is_neither_skipped_nor_refetched(cfg, state_path):
    box = FakeMailbox(uids=[90, 95], dates={95: _imap_date(FLOOR - timedelta(days=1))})
    out = box.run(cfg, gmail_imap.GmailState(last_uid=100, last_uidvalidity=7), floor=WINDOW)
    assert box.body_fetches == [] and box.date_fetches == []
    assert out.messages == [] and out.new_uid == 100


# M2
def test_date_fetch_is_chunked_and_failure_is_logged_and_kept(cfg, state_path, monkeypatch):
    import imaplib

    events = []
    monkeypatch.setattr(gmail_imap, "log_event", lambda e, **kw: events.append((e, kw)))
    uids = list(range(101, 101 + 450))
    box = FakeMailbox(uids=uids, dates=_pause_dates(uids, before=True))
    box.run(cfg, gmail_imap.GmailState(last_uid=100, last_uidvalidity=7), floor=WINDOW)
    assert [len(c.split(",")) for c in box.date_fetches] == [200, 200, 50]
    box2 = FakeMailbox(uids=[101, 102], dates=_pause_dates([101, 102], before=True))
    orig = box2._uid

    def boom(verb, *a):
        if verb == "FETCH" and "INTERNALDATE" in a[1]:
            raise imaplib.IMAP4.error("boom")
        return orig(verb, *a)

    box2.client.uid = MagicMock(side_effect=boom)
    out = box2.run(cfg, gmail_imap.GmailState(last_uid=100, last_uidvalidity=7), floor=WINDOW)
    assert len(out.messages) == 2
    ev = [kw for e, kw in events if e == "gmail_alert_dates_unavailable"]
    assert ev and "reason" in ev[0]
    assert not {"error", "exception", "failed"} & set(ev[0])


# M5: one UID matched by two senders
def test_uid_found_for_two_senders_is_handled_once(state_path):
    cfg2 = gmail_imap.GmailConfig(
        address=ADDRESS,
        app_password="abcdefghijklmnop",
        sender_allowlist=[SENDER, "other-alerts@example.com"],
        configured_at="2026-04-30T00:00:00Z",
    )
    box = FakeMailbox(uids=[101], dates=_pause_dates([101], before=True))
    out = box.run(cfg2, gmail_imap.GmailState(last_uid=100, last_uidvalidity=7), floor=WINDOW)
    assert out.messages == [] and out.new_uid == 101
    assert len(box.date_fetches) == 1


def _write(tmp_path, body):
    p = tmp_path / gmail_alert_floor.FLOOR_RELPATH
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(body if isinstance(body, str) else json.dumps(body))


def _w(a, b):
    return {"skip_from": a.isoformat(), "skip_before": b.isoformat()}


# 7 (read_floor / write_floor)
class TestFloorFile:
    def test_round_trip_and_no_plain_address(self, tmp_path):
        gmail_alert_floor.write_floor(tmp_path, now=FLOOR, address=" User@Example.com ", paused_since=START)
        text = (tmp_path / gmail_alert_floor.FLOOR_RELPATH).read_text()
        assert "example.com" not in text.lower()
        assert gmail_alert_floor.read_floor(tmp_path, address=ADDRESS) == (AlertFloor(START, FLOOR),)

    def test_missing_is_empty(self, tmp_path):
        assert gmail_alert_floor.read_floor(tmp_path, address=ADDRESS) == ()

    @pytest.mark.parametrize("body", ["{not json", "[]", '"x"', "{}", '{"mailbox": "x", "windows": 5}'])
    def test_bad_file_is_empty(self, tmp_path, body):
        _write(tmp_path, body)
        assert gmail_alert_floor.read_floor(tmp_path, address=ADDRESS) == ()

    def test_future_end_and_inverted_and_missing_start_are_dropped(self, tmp_path):
        future = datetime.now(UTC) + timedelta(days=2)
        good = _w(START, FLOOR)
        _write(
            tmp_path,
            {
                "mailbox": gmail_alert_floor.mailbox_hash(ADDRESS),
                "windows": [
                    _w(START, future),
                    _w(FLOOR, START),
                    {"skip_before": FLOOR.isoformat()},
                    "junk",
                    good,
                ],
            },
        )
        assert gmail_alert_floor.read_floor(tmp_path, address=ADDRESS) == (AlertFloor(START, FLOOR),)

    def test_other_mailbox_is_empty_and_replaced_not_merged(self, tmp_path):
        gmail_alert_floor.write_floor(tmp_path, now=FLOOR, address="other@example.com", paused_since=START)
        assert gmail_alert_floor.read_floor(tmp_path, address=ADDRESS) == ()
        gmail_alert_floor.write_floor(tmp_path, now=FLOOR, address=ADDRESS, paused_since=START)
        assert gmail_alert_floor.read_floor(tmp_path, address="other@example.com") == ()
        assert len(gmail_alert_floor.read_floor(tmp_path, address=ADDRESS)) == 1

    def test_unreadable_file_starts_a_new_list(self, tmp_path):
        _write(tmp_path, "{bad")
        gmail_alert_floor.write_floor(tmp_path, now=FLOOR, address=ADDRESS, paused_since=START)
        assert gmail_alert_floor.read_floor(tmp_path, address=ADDRESS) == (AlertFloor(START, FLOOR),)

    def test_unreadable_logs_once_with_reason_not_error(self, tmp_path, monkeypatch):
        events = []
        monkeypatch.setattr(gmail_alert_floor, "log_event", lambda e, **kw: events.append((e, kw)))
        _write(tmp_path, "{bad")
        for _ in range(3):
            gmail_alert_floor.read_floor(tmp_path, address=ADDRESS)
        assert len(events) == 1
        assert events[0][0] == "gmail_alert_floor_unreadable"
        assert "reason" in events[0][1] and "error" not in events[0][1]

    def test_write_failure_raises_oserror(self, tmp_path):
        (tmp_path / "config").write_text("a file, not a directory")
        with pytest.raises(OSError):
            gmail_alert_floor.write_floor(tmp_path, now=FLOOR, address=ADDRESS, paused_since=START)

    def test_naive_datetimes_raise_valueerror(self, tmp_path):
        with pytest.raises(ValueError):
            gmail_alert_floor.write_floor(tmp_path, now=FLOOR.replace(tzinfo=None), address=ADDRESS, paused_since=START)
        with pytest.raises(ValueError):
            gmail_alert_floor.write_floor(tmp_path, now=FLOOR, address=ADDRESS, paused_since=START.replace(tzinfo=None))

    def test_cap_keeps_the_newest(self, tmp_path):
        n = gmail_alert_floor.MAX_WINDOWS + 5
        for i in range(n):
            s0 = START + timedelta(hours=2 * i)
            gmail_alert_floor.write_floor(tmp_path, now=s0 + timedelta(hours=1), address=ADDRESS, paused_since=s0)
        got = gmail_alert_floor.read_floor(tmp_path, address=ADDRESS)
        assert len(got) == gmail_alert_floor.MAX_WINDOWS
        assert got[-1].skip_from == START + timedelta(hours=2 * (n - 1))
        assert got[0].skip_from == START + timedelta(hours=2 * (n - gmail_alert_floor.MAX_WINDOWS))


def test_two_ticked_resumes_with_no_search_between_keep_both_windows(cfg, state_path, tmp_path):
    p1, r1 = START, START + timedelta(days=2)
    p2, r2 = START + timedelta(days=4), START + timedelta(days=6)
    gmail_alert_floor.write_floor(tmp_path, now=r1, address=ADDRESS, paused_since=p1)
    gmail_alert_floor.write_floor(tmp_path, now=r2, address=ADDRESS, paused_since=p2)
    windows = gmail_alert_floor.read_floor(tmp_path, address=ADDRESS)
    dates = {
        101: _imap_date(p1 + timedelta(hours=5)),  # pause 1: skipped
        102: _imap_date(r1 + timedelta(days=1)),  # between the pauses: KEPT
        103: _imap_date(p2 + timedelta(hours=5)),  # pause 2: skipped
    }
    box = FakeMailbox(uids=[101, 102, 103], dates=dates)
    out = box.run(cfg, gmail_imap.GmailState(last_uid=100, last_uidvalidity=7), floor=windows)
    assert box.body_fetches == [102]
    assert out.new_uid == 103


# 9: through the real backup and the real restore
def test_backup_and_restore_carry_the_floor_with_gmail_state(tmp_path):
    import sqlite3

    from findajob.web.restore import restore_from_tarball
    from tests.conftest import init_test_db

    base = tmp_path / "root"
    (base / "data").mkdir(parents=True)
    db = base / "data" / "pipeline.db"
    init_test_db(db)
    sqlite3.connect(db).close()
    (base / "data" / ".onboarding-complete").write_text("2026-05-24T00:00:00Z\n")
    (base / "config").mkdir()
    (base / "config" / "gmail_state.json").write_text('{"last_uid": 5}')
    gmail_alert_floor.write_floor(base, now=FLOOR, address=ADDRESS, paused_since=START)
    raw = b"".join(stream_backup_tarball(base, db))
    with tarfile.open(fileobj=io.BytesIO(raw), mode="r:gz") as tar:
        assert "state/config/gmail_alert_floor.json" in tar.getnames()
    target = tmp_path / "target"
    target.mkdir()
    result = restore_from_tarball(io.BytesIO(raw), target)
    assert result.success is True
    assert (target / "config" / "gmail_state.json").exists()
    assert gmail_alert_floor.read_floor(target, address=ADDRESS) == (AlertFloor(START, FLOOR),)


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
        101: _imap_date(START - timedelta(hours=1)),
        102: _imap_date(START + timedelta(hours=1)),
        103: _imap_date(FLOOR + timedelta(hours=1)),
    }
    box = FakeMailbox(uids=[101, 102, 103], dates=dates)
    out = box.run(cfg, gmail_imap.GmailState(last_uid=100, last_uidvalidity=7), floor=WINDOW)
    assert box.body_fetches == [101, 103]
    assert out.new_uid == 103


def test_window_edges_round_to_whole_seconds_toward_reading(tmp_path):
    """INTERNALDATE has whole-second resolution (#1469 re-look). A Resume at 12:00:00.700 must
    not hide an alert dated 12:00:00 that may have arrived after it, and a pause that began at
    11:00:00.300 must not hide an alert dated 11:00:00 that may have arrived before it."""
    start = datetime(2026, 12, 1, 11, 0, 0, 300000, tzinfo=UTC)
    resume = datetime(2026, 12, 1, 12, 0, 0, 700000, tzinfo=UTC)
    gmail_alert_floor.write_floor(tmp_path, now=resume, address=ADDRESS, paused_since=start)
    (window,) = gmail_alert_floor.read_floor(tmp_path, address=ADDRESS)
    assert window.skip_from == datetime(2026, 12, 1, 11, 0, 1, tzinfo=UTC)
    assert window.skip_before == datetime(2026, 12, 1, 12, 0, 0, tzinfo=UTC)
    assert not window.covers(datetime(2026, 12, 1, 12, 0, 0, tzinfo=UTC))
    assert not window.covers(datetime(2026, 12, 1, 11, 0, 0, tzinfo=UTC))
