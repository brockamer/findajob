"""Triage records which stored postings each company board still lists (#1485)."""

from __future__ import annotations

import sqlite3
import types
from pathlib import Path

import pytest

from findajob import audit, posting_checks, title_rule_audit
from findajob.fetchers.adapters.base import BoardReport
from findajob.triage import orchestrator
from tests.test_triage_adapter_isolation import _run_triage, _WorkingAdapter

BOARD = "lever_json/northwind"
COMPANIES = {"one": "Northwind", "two": "Contoso"}
LONG_AGO = "2020-01-01 00:00:00"


@pytest.fixture(autouse=True)
def _no_outside_calls(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(audit, "LOG_PATH", str(tmp_path / "logs" / "pipeline.jsonl"))
    monkeypatch.setattr(title_rule_audit, "run_audit", lambda *_a: None)
    monkeypatch.setattr(orchestrator.time, "sleep", lambda _s: None)
    # the connectivity probe of a run with no rows answers "network down"
    monkeypatch.setattr(
        orchestrator.subprocess, "run", lambda *_a, **_k: types.SimpleNamespace(stdout="000", returncode=0)
    )


def _url(job: str) -> str:
    return f"https://jobs.lever.co/northwind/{job}"


def _row(job: str) -> dict:
    return {
        "title": "Software Engineer",  # fixture hard-reject regex: scored without an LLM call
        "company": COMPANIES[job],
        "location": "Remote",
        "url": _url(job),
        "source": "lever_json",
    }


def _report(*jobs: str, board: str = BOARD) -> BoardReport:
    return BoardReport(board, frozenset(_url(j) for j in jobs), True)


class _Board:
    """A company-board adapter whose complete list holds exactly ``jobs``."""

    name = "board"

    def __init__(self, *jobs: str) -> None:
        self.jobs = jobs
        self.board_reports: list[BoardReport] = []

    def fetch(self, queries: list[str]) -> list[dict]:
        self.board_reports = [_report(*self.jobs)]
        return [_row(j) for j in self.jobs]


def _checks(tmp_path: Path) -> dict[str, tuple]:
    conn = sqlite3.connect(tmp_path / "pipeline.db")
    rows = conn.execute(
        "SELECT j.url, pc.last_seen_at, pc.missed_at, pc.closed_at"
        " FROM posting_checks pc JOIN jobs j ON j.id = pc.job_id"
    ).fetchall()
    conn.close()
    return {row[0].rsplit("/", 1)[1]: row[1:] for row in rows}


def _sighted_long_ago(tmp_path: Path, monkeypatch) -> None:
    """A first run stores and sights both jobs; the sighting is then backdated."""
    _run_triage(tmp_path, monkeypatch, [_Board("one", "two")])
    conn = sqlite3.connect(tmp_path / "pipeline.db")
    conn.execute("UPDATE posting_checks SET first_seen_at = ?, last_seen_at = ?", (LONG_AGO, LONG_AGO))
    conn.commit()
    conn.close()
    assert set(_checks(tmp_path)) == {"one", "two"}


def _named(events: list[tuple[str, dict]], name: str) -> list[dict]:
    return [kw for event, kw in events if event == name]


def test_a_job_new_in_this_run_has_a_sighting(tmp_path: Path, monkeypatch) -> None:
    events = _run_triage(tmp_path, monkeypatch, [_Board("one")])

    last_seen, missed, closed = _checks(tmp_path)["one"]
    assert last_seen and missed is None and closed is None
    assert _named(events, "posting_checks_recorded") == [
        {"seen": 1, "missed": 0, "closed": 0, "held": 0, "boards_ignored": [], "boards": 1, "boards_complete": 1}
    ]


def test_a_later_run_without_the_job_records_one_miss(tmp_path: Path, monkeypatch) -> None:
    _sighted_long_ago(tmp_path, monkeypatch)

    _run_triage(tmp_path, monkeypatch, [_Board("two")])

    last_seen, missed, closed = _checks(tmp_path)["one"]
    assert last_seen == LONG_AGO
    assert missed is not None and closed is None


def test_an_adapter_that_fails_after_filling_its_reports_records_nothing(tmp_path: Path, monkeypatch) -> None:
    class _FailsLate(_Board):
        def fetch(self, queries: list[str]) -> list[dict]:
            super().fetch(queries)
            raise ValueError("boom")

    _sighted_long_ago(tmp_path, monkeypatch)

    events = _run_triage(tmp_path, monkeypatch, [_FailsLate("two"), _WorkingAdapter()])

    assert _named(events, "adapter_failed")
    assert _checks(tmp_path)["one"] == (LONG_AGO, None, None)
    assert _checks(tmp_path)["two"] == (LONG_AGO, None, None)


def test_the_reports_of_a_retried_fetch_are_dropped(tmp_path: Path, monkeypatch) -> None:
    class _EmptyThenOtherBoard(_Board):
        calls = 0

        def fetch(self, queries: list[str]) -> list[dict]:
            self.calls += 1
            if self.calls == 1:
                self.board_reports = [_report("two")]
                return []
            self.board_reports = [_report("two", board="lever_json/contoso")]
            return [_row("two")]

    _sighted_long_ago(tmp_path, monkeypatch)
    adapter = _EmptyThenOtherBoard()

    _run_triage(tmp_path, monkeypatch, [adapter])

    assert adapter.calls == 2
    assert _checks(tmp_path)["one"] == (LONG_AGO, None, None)


def test_an_adapter_without_board_reports_still_works(tmp_path: Path, monkeypatch) -> None:
    events = _run_triage(tmp_path, monkeypatch, [_WorkingAdapter()])

    assert _named(events, "pipeline_complete")
    assert not _named(events, "posting_checks_recorded")
    assert not _named(events, "posting_checks_error")
    assert _checks(tmp_path) == {}


def test_a_failure_while_recording_does_not_stop_triage(tmp_path: Path, monkeypatch) -> None:
    def _boom(conn: sqlite3.Connection, *_a: object, **_k: object) -> None:
        conn.execute("BEGIN IMMEDIATE")
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(posting_checks, "record_run", _boom)

    events = _run_triage(tmp_path, monkeypatch, [_Board("one")])

    assert _named(events, "posting_checks_error") == [{"error": "OperationalError: database is locked"}]
    assert not _named(events, "posting_checks_recorded")
    assert _named(events, "pipeline_complete")[0]["scored"] == 1


def test_no_write_transaction_is_open_during_a_fetch(tmp_path: Path, monkeypatch) -> None:
    locked_out: list[bool] = []
    left_open: list[bool] = []

    class _Probing(_Board):
        def fetch(self, queries: list[str]) -> list[dict]:
            other = sqlite3.connect(tmp_path / "pipeline.db", timeout=0)
            try:
                other.execute("BEGIN IMMEDIATE")
                other.rollback()
                locked_out.append(False)
            except sqlite3.OperationalError:
                locked_out.append(True)
            finally:
                other.close()
            return super().fetch(queries)

    _sighted_long_ago(tmp_path, monkeypatch)
    record_run = posting_checks.record_run

    def _spy(conn: sqlite3.Connection, *args: object, **kwargs: object) -> posting_checks.RunCounts:
        counts = record_run(conn, *args, **kwargs)
        left_open.append(conn.in_transaction)
        return counts

    monkeypatch.setattr(posting_checks, "record_run", _spy)

    _run_triage(tmp_path, monkeypatch, [_Probing("one"), _Probing("two")])

    assert locked_out == [False, False]
    assert left_open == [False]


def test_an_offline_run_records_nothing(tmp_path: Path, monkeypatch) -> None:
    class _NoRows(_Board):
        def fetch(self, queries: list[str]) -> list[dict]:
            super().fetch(queries)
            return []

    _sighted_long_ago(tmp_path, monkeypatch)

    events = _run_triage(tmp_path, monkeypatch, [_NoRows("two")])

    assert _named(events, "scoring_skipped")[-1]["reason"] == "network_down"
    assert _checks(tmp_path)["one"] == (LONG_AGO, None, None)


# ── a closed job that is listed again comes back ─────────────────────────────


def _archived_as_closed(tmp_path: Path, monkeypatch) -> None:
    """Job "one" is stored, closed and archived with "Archive them"."""
    _sighted_long_ago(tmp_path, monkeypatch)
    conn = sqlite3.connect(tmp_path / "pipeline.db")
    conn.execute(
        "UPDATE posting_checks SET missed_at = ?, closed_at = ? WHERE job_id IN (SELECT id FROM jobs WHERE url = ?)",
        (LONG_AGO, LONG_AGO, _url("one")),
    )
    conn.execute(
        "UPDATE jobs SET archived_at = ?, archive_batch = ? WHERE url = ?",
        (LONG_AGO, "closed-" + "a" * 32, _url("one")),
    )
    conn.commit()
    conn.close()


def _is_archived(tmp_path: Path) -> bool:
    conn = sqlite3.connect(tmp_path / "pipeline.db")
    row = conn.execute("SELECT archived_at FROM jobs WHERE url = ?", (_url("one"),)).fetchone()
    conn.close()
    return row[0] is not None


def test_a_search_brings_back_a_listed_job(tmp_path: Path, monkeypatch) -> None:
    _archived_as_closed(tmp_path, monkeypatch)

    events = _run_triage(tmp_path, monkeypatch, [_Board("one", "two")])

    assert not _is_archived(tmp_path)
    assert "listed" not in _named(events, "posting_checks_recorded")[0]
    assert not _named(events, "posted_again_error")


def test_nothing_comes_back_when_recording_failed(tmp_path: Path, monkeypatch) -> None:
    _archived_as_closed(tmp_path, monkeypatch)

    def _boom(*_a: object, **_k: object) -> None:
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(posting_checks, "record_run", _boom)

    _run_triage(tmp_path, monkeypatch, [_Board("one", "two")])

    assert _is_archived(tmp_path)


def test_a_failure_while_bringing_back_does_not_stop_triage(tmp_path: Path, monkeypatch) -> None:
    _archived_as_closed(tmp_path, monkeypatch)

    def _boom(*_a: object, **_k: object) -> None:
        raise ValueError("boom")

    monkeypatch.setattr(orchestrator.actions, "bring_back_posted_again", _boom)

    events = _run_triage(tmp_path, monkeypatch, [_Board("one", "two")])  # returns: the run went on

    assert _named(events, "posted_again_error") == [{"error": "ValueError: boom"}]
    assert _is_archived(tmp_path)
