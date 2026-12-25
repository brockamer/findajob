"""#1473: the health check tells the operator once about a repaired or unrepairable job board.

The daily "N job boards not found" line is gone. A repaired board gets one NOTE (then its row is
deleted); a board findajob could not repair gets one WARN (then its row is marked alerted).
"""

from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from findajob.fetchers import dead_boards_store as store
from findajob.fetchers.adapters import registry
from findajob.fetchers.board_repair import repair_dead_boards
from findajob.fetchers.board_resolver import Resolution
from findajob.notifications import health_check
from findajob.notifications.health_check import UNREACHABLE_ALERT_AFTER, _dead_board_lines
from tests.conftest import init_test_db

LEVER_ACME = "https://jobs.lever.co/acme"
ASHBY_ACME = "https://jobs.ashbyhq.com/acme"
GREENHOUSE_ACME = "https://boards.greenhouse.io/acme"
T0 = "2026-12-01 00:00:00"
NOW = datetime(2026, 12, 9, 12, 0, 0, tzinfo=UTC)

NOTE = (
    "NOTE: findajob moved Acme's job board to its new address, https://jobs.ashbyhq.com/acme "
    "(it was https://jobs.lever.co/acme). To undo it, put the old line back in config/feed_urls.txt."
)
WARN_NAMED = (
    "WARN: Acme's job board at https://jobs.lever.co/acme was not found, and findajob couldn't find a new "
    "address for it, so no jobs from Acme come in. Correct or remove the line in config/feed_urls.txt."
)
WARN_UNNAMED = (
    "WARN: The job board at https://boards.greenhouse.io/acme was not found, and findajob couldn't find a new "
    "address for it, so no jobs from it come in. Correct or remove the line in config/feed_urls.txt."
)


def _row(address: str = LEVER_ACME, **kw) -> store.DeadBoard:
    fields = {
        "address": address,
        "kind": "lever",
        "company": "Acme",
        "first_dead_at": T0,
        "last_dead_at": T0,
        "last_resolve_at": T0,
        "resolve_outcome": "none_found",
        "alerted_at": None,
        "repaired_to": None,
        "repaired_at": None,
    }
    fields.update(kw)
    return store.DeadBoard(**fields)


# ── _dead_board_lines ────────────────────────────────────────────────────


def test_repaired_row_gives_the_approved_note() -> None:
    row = _row(repaired_to=ASHBY_ACME, repaired_at=T0, resolve_outcome=None)
    assert _dead_board_lines([row], set()) == ([NOTE], [(LEVER_ACME, ASHBY_ACME)], [])


def test_unrepairable_named_row_gives_the_approved_warn() -> None:
    assert _dead_board_lines([_row()], {LEVER_ACME}) == ([WARN_NAMED], [], [LEVER_ACME])


def test_unrepairable_unnamed_row_gives_the_approved_variant() -> None:
    row = _row(GREENHOUSE_ACME, kind="greenhouse", company=None)
    assert _dead_board_lines([row], {GREENHOUSE_ACME}) == ([WARN_UNNAMED], [], [GREENHOUSE_ACME])


@pytest.mark.parametrize("outcome", ["none_found", "unverified", "ambiguous", "unsupported"])
def test_each_alertable_outcome_warns(outcome: str) -> None:
    lines, pairs, marks = _dead_board_lines([_row(resolve_outcome=outcome)], {LEVER_ACME})
    assert lines == [WARN_NAMED]
    assert pairs == []
    assert marks == [LEVER_ACME]


def test_unreachable_waiting_alerted_and_unlisted_rows_say_nothing() -> None:
    recent = (NOW - timedelta(days=1)).strftime("%Y-%m-%d %H:%M:%S")
    rows = [
        _row("https://jobs.lever.co/a", resolve_outcome="unreachable", first_dead_at=recent, last_dead_at=recent),
        _row("https://jobs.lever.co/b", resolve_outcome=None),
        _row("https://jobs.lever.co/c", alerted_at=T0),
        _row("https://jobs.lever.co/d"),
    ]
    listed = {"https://jobs.lever.co/a", "https://jobs.lever.co/b", "https://jobs.lever.co/c"}
    assert _dead_board_lines(rows, listed, now=NOW) == ([], [], [])


def test_unreachable_under_seven_days_gives_no_line() -> None:
    first = (NOW - timedelta(days=6)).strftime("%Y-%m-%d %H:%M:%S")
    row = _row(resolve_outcome="unreachable", first_dead_at=first, last_dead_at=store.store_now(NOW))
    assert _dead_board_lines([row], {LEVER_ACME}, now=NOW) == ([], [], [])


@pytest.mark.parametrize(("hours_ago", "warned"), [(1, True), (48, True), (49, False)])
def test_unreachable_warns_only_when_a_search_confirmed_it_lately(hours_ago: int, warned: bool) -> None:
    """#1535: an old row says nothing and is not marked, so the WARN goes out once a search confirms it."""
    last = (NOW - timedelta(hours=hours_ago)).strftime("%Y-%m-%d %H:%M:%S")
    row = _row(resolve_outcome="unreachable", first_dead_at=T0, last_dead_at=last)
    expected = ([WARN_NAMED], [], [LEVER_ACME]) if warned else ([], [], [])
    assert _dead_board_lines([row], {LEVER_ACME}, now=NOW) == expected


def test_unreachable_for_seven_days_warns() -> None:
    first = (NOW - UNREACHABLE_ALERT_AFTER).strftime("%Y-%m-%d %H:%M:%S")
    row = _row(resolve_outcome="unreachable", first_dead_at=first, last_dead_at=store.store_now(NOW))
    assert _dead_board_lines([row], {LEVER_ACME}, now=NOW) == ([WARN_NAMED], [], [LEVER_ACME])


def test_notes_come_first_then_warns_each_in_address_order() -> None:
    rows = [
        _row("https://jobs.lever.co/widgetco", company="Widget Co"),
        _row("https://jobs.lever.co/examplecorp", company="Example Corp"),
        _row("https://jobs.lever.co/old2", company="Two", repaired_to="https://jobs.ashbyhq.com/two"),
        _row("https://jobs.lever.co/old1", company="One", repaired_to="https://jobs.ashbyhq.com/one"),
    ]
    lines, pairs, marks = _dead_board_lines(rows, {r.address for r in rows})
    assert [ln.split(" ")[0] for ln in lines] == ["NOTE:", "NOTE:", "WARN:", "WARN:"]
    assert "One's" in lines[0] and "Two's" in lines[1]
    assert "Example Corp's" in lines[2] and "Widget Co's" in lines[3]
    assert pairs == [
        ("https://jobs.lever.co/old1", "https://jobs.ashbyhq.com/one"),
        ("https://jobs.lever.co/old2", "https://jobs.ashbyhq.com/two"),
    ]
    assert marks == ["https://jobs.lever.co/examplecorp", "https://jobs.lever.co/widgetco"]


def test_old_daily_line_is_gone() -> None:
    assert not hasattr(health_check, "_dead_slug_warning")
    assert not hasattr(health_check, "_detect_dead_slugs")


# ── cmd_health_check end to end ──────────────────────────────────────────


class Stack:
    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.base = tmp_path / "base"
        (self.base / "companies").mkdir(parents=True)
        (self.base / "config").mkdir()
        self.feed = self.base / "config" / "feed_urls.txt"
        self.feed.write_text(f"{LEVER_ACME} # Acme\n")
        self.db = tmp_path / "pipeline.db"
        init_test_db(self.db)
        self.tmp = tmp_path
        self.sent: list[str] = []
        self.send_result: int | None = 7
        self.runs = 0
        monkeypatch.setattr(health_check, "db_connect", self._connect)
        monkeypatch.setattr(health_check, "BASE", str(self.base))
        monkeypatch.setattr(health_check, "recent_log_events", lambda hours=25: [])
        monkeypatch.setattr(health_check, "send", self._send)
        monkeypatch.setattr(registry, "_active_sources_path", lambda: tmp_path / "active_sources.txt")

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db))
        conn.row_factory = sqlite3.Row
        return conn

    def _send(self, title: str, body: str, **kw) -> int | None:
        self.sent.append(body)
        return self.send_result

    def conn(self) -> sqlite3.Connection:
        return self._connect()

    def rows(self) -> list[store.DeadBoard]:
        conn = self.conn()
        try:
            return store.all_rows(conn)
        finally:
            conn.close()

    def seed(self, address: str = LEVER_ACME, outcome: str | None = "none_found", first_dead_at: str = T0) -> None:
        conn = self.conn()
        try:
            store.record_dead(conn, address, "lever", "Acme", first_dead_at)
            if outcome is not None:
                store.set_resolved(conn, address, outcome, first_dead_at)
        finally:
            conn.close()

    def repair(self, events: list[dict], resolver) -> list[tuple[str, str]]:
        """Run the triage repair step over ``events`` (a fresh log file for each call)."""
        self.runs += 1
        log = self.tmp / f"pipeline-{self.runs}.jsonl"
        stamp = "2026-12-09T00:00:01+00:00"
        log.write_text("".join(json.dumps({"ts": stamp, **e}) + "\n" for e in events))
        conn = self.conn()
        try:
            return repair_dead_boards(
                conn, "2026-12-09T00:00:00+00:00", base=self.base, resolver=resolver, log_path=str(log)
            )
        finally:
            conn.close()

    def check(self) -> str:
        """Run the health check; return the body it sent (``""`` when nothing was sent)."""
        before = len(self.sent)
        health_check.cmd_health_check()
        return self.sent[-1] if len(self.sent) > before else ""


@pytest.fixture
def stack(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Stack:
    return Stack(tmp_path, monkeypatch)


def _none_found(company, kind, slug, *, exclude=frozenset()) -> Resolution:
    return Resolution("none_found")


def _to_ashby(company, kind, slug, *, exclude=frozenset()) -> Resolution:
    return Resolution("repaired", kind="ashby", slug="acme", url=ASHBY_ACME, name="Acme")


_LEVER_404 = {"event": "lever_fetch_skip", "slug": "acme", "status": 404}
_LEVER_OK = {"event": "lever_fetch", "slug": "acme", "count": 3}


def test_unrepairable_board_alerts_once_and_not_the_next_day(stack: Stack) -> None:
    stack.repair([_LEVER_404], _none_found)
    assert stack.rows()[0].alerted_at is None

    assert WARN_NAMED in stack.check()
    assert stack.rows()[0].alerted_at is not None

    assert WARN_NAMED not in stack.check()


def test_board_that_answers_then_dies_again_alerts_once_more(stack: Stack) -> None:
    stack.repair([_LEVER_404], _none_found)
    assert WARN_NAMED in stack.check()

    stack.repair([_LEVER_OK], _none_found)
    assert stack.rows() == []

    stack.repair([_LEVER_404], _none_found)
    assert len(stack.rows()) == 1 and stack.rows()[0].alerted_at is None
    assert WARN_NAMED in stack.check()


def test_note_is_sent_once_and_its_row_deleted(stack: Stack) -> None:
    assert stack.repair([_LEVER_404], _to_ashby) == [(LEVER_ACME, ASHBY_ACME)]
    assert stack.rows()[0].repaired_to == ASHBY_ACME

    first = stack.check()
    assert NOTE in first
    assert stack.rows() == []

    assert NOTE not in stack.check()


def test_repair_after_warn_sends_note_once_and_no_second_warn(stack: Stack) -> None:
    stack.repair([_LEVER_404], _none_found)
    assert WARN_NAMED in stack.check()
    assert stack.rows()[0].alerted_at is not None

    # A later run repairs the same board.
    assert stack.repair([_LEVER_404], _to_ashby) == [(LEVER_ACME, ASHBY_ACME)]
    body = stack.check()
    assert body.count(NOTE) == 1
    assert "WARN: Acme's job board" not in body
    assert stack.rows() == []

    further = stack.check()
    assert NOTE not in further
    assert "job board" not in further


def test_send_returning_none_changes_nothing(stack: Stack) -> None:
    stack.repair([_LEVER_404], _to_ashby)
    stack.send_result = None
    assert NOTE in stack.check()
    assert stack.rows()[0].repaired_to == ASHBY_ACME

    stack.send_result = 7
    assert NOTE in stack.check()
    assert stack.rows() == []


def test_send_returning_none_leaves_a_warn_unmarked(stack: Stack) -> None:
    stack.seed()
    stack.send_result = None
    assert WARN_NAMED in stack.check()
    assert stack.rows()[0].alerted_at is None

    stack.send_result = 7
    assert WARN_NAMED in stack.check()
    assert stack.rows()[0].alerted_at is not None


def test_unreachable_for_seven_days_warns_once(stack: Stack) -> None:
    old = (datetime.now(UTC) - UNREACHABLE_ALERT_AFTER - timedelta(minutes=5)).strftime("%Y-%m-%d %H:%M:%S")
    stack.seed(outcome="unreachable", first_dead_at=old)
    assert "job board" not in stack.check()  # no search has confirmed it since
    assert stack.rows()[0].alerted_at is None

    stack.seed(outcome=None, first_dead_at=store.store_now())  # found dead again: only last_dead_at moves
    assert stack.rows()[0].first_dead_at == old
    assert WARN_NAMED in stack.check()
    assert stack.rows()[0].alerted_at is not None
    assert WARN_NAMED not in stack.check()


def test_unreachable_for_six_days_waits(stack: Stack) -> None:
    recent = (datetime.now(UTC) - timedelta(days=6)).strftime("%Y-%m-%d %H:%M:%S")
    stack.seed(outcome="unreachable", first_dead_at=recent)
    stack.seed(outcome=None, first_dead_at=store.store_now())
    assert "job board" not in stack.check()
    assert stack.rows()[0].alerted_at is None


def test_waiting_behind_the_cap_or_unreachable_is_not_alerted(stack: Stack) -> None:
    recent = (datetime.now(UTC) - timedelta(days=1)).strftime("%Y-%m-%d %H:%M:%S")
    stack.feed.write_text(f"{LEVER_ACME} # Acme\nhttps://jobs.lever.co/waiting # Waiting Co\n")
    stack.seed(LEVER_ACME, outcome="unreachable", first_dead_at=recent)
    stack.seed("https://jobs.lever.co/waiting", outcome=None, first_dead_at=recent)
    assert "job board" not in stack.check()
    assert [r.alerted_at for r in stack.rows()] == [None, None]


def test_a_removed_line_is_not_alerted(stack: Stack) -> None:
    stack.seed()
    stack.feed.write_text("# nothing listed\n")
    assert "job board" not in stack.check()
    assert stack.rows()[0].alerted_at is None


def test_missing_feed_file_gives_no_warn_but_still_sends_a_note(stack: Stack) -> None:
    stack.repair([_LEVER_404], _to_ashby)
    stack.seed("https://jobs.lever.co/gone", outcome="none_found")
    stack.feed.unlink()
    body = stack.check()
    assert NOTE in body
    assert "was not found" not in body


def test_a_bad_byte_in_the_feed_file_still_sends_the_note_and_warns(stack: Stack) -> None:
    stack.repair([_LEVER_404], _to_ashby)
    stack.seed("https://jobs.lever.co/widgetco", outcome="none_found")
    stack.feed.write_bytes(b"https://jobs.lever.co/widgetco # Widget Co \xff\n")
    body = stack.check()
    assert NOTE in body
    assert "WARN: Acme's job board at https://jobs.lever.co/widgetco was not found" in body


def test_an_unreadable_feed_file_still_sends_the_note_but_no_warn(stack: Stack) -> None:
    stack.repair([_LEVER_404], _to_ashby)
    stack.seed("https://jobs.lever.co/widgetco", outcome="none_found")
    stack.feed.unlink()
    stack.feed.mkdir()  # open() raises IsADirectoryError, an OSError, even as root
    body = stack.check()
    assert NOTE in body
    assert "was not found" not in body
    assert stack.rows()[0].alerted_at is None  # the unrepaired row waits for a readable file


def test_an_already_alerted_board_alone_sends_nothing(stack: Stack, monkeypatch: pytest.MonkeyPatch) -> None:
    """A healthy stack whose only dead board was already reported: no notification at all."""
    healthy = [{"event": "pipeline_complete"}, {"event": "watchdog_run"}]
    monkeypatch.setattr(health_check, "recent_log_events", lambda hours=25: healthy)
    real_open = open

    def no_meminfo(file, *args, **kwargs):
        if file == "/proc/meminfo":  # the host's memory must not decide this test
            raise OSError("no meminfo in this test")
        return real_open(file, *args, **kwargs)

    monkeypatch.setattr(health_check, "open", no_meminfo, raising=False)
    stack.seed()

    assert stack.check() == WARN_NAMED  # the harness itself finds nothing else
    assert stack.rows()[0].alerted_at is not None

    sent_before = len(stack.sent)
    assert stack.check() == ""
    assert len(stack.sent) == sent_before


def test_missing_table_or_feed_file_does_not_stop_the_health_check(monkeypatch, tmp_path) -> None:
    """No ``dead_boards`` table and no ``feed_urls.txt``: the health check still sends its other lines."""
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute(
        "CREATE TABLE jobs (id INTEGER PRIMARY KEY, title TEXT, company TEXT, stage TEXT, "
        "relevance_score INTEGER, created_at TEXT, stage_updated TEXT, prep_folder_path TEXT, dupe_of TEXT, "
        "speculative_briefing_folder TEXT, archived_at TEXT, scored_by TEXT, llm_relevance_score INTEGER)"
    )
    conn.execute("CREATE TABLE speculative_requests (briefing_folder TEXT, status TEXT)")
    (tmp_path / "companies").mkdir()
    sent: list[str] = []
    events = [{"event": "pipeline_terminated", "ts": "2026-01-01T00:00:00", "note": "stopped"}]
    monkeypatch.setattr(health_check, "recent_log_events", lambda hours=25: events)
    monkeypatch.setattr(health_check, "db_connect", lambda: conn)
    monkeypatch.setattr(health_check, "BASE", str(tmp_path))
    monkeypatch.setattr(health_check, "send", lambda title, body, **kw: sent.append(body))
    health_check.cmd_health_check()
    assert "ERROR: triage was terminated" in sent[0]
