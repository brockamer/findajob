"""Decide when a posting has closed, from its own company board's list (#1485).

A board is trusted to show that a posting is gone only through a complete list from this run. When
in doubt nothing is counted. ``posting_checks`` holds observations; nothing here writes a job, a
stage, a score or a log table.
"""

from __future__ import annotations

import re
import sqlite3
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from urllib.parse import parse_qs, urlsplit

from findajob.cleaning import fingerprint
from findajob.fetchers.adapters.ashby import AshbyAdapter
from findajob.fetchers.adapters.base import BoardReport
from findajob.fetchers.adapters.gem import GemAdapter
from findajob.fetchers.adapters.greenhouse import GreenhouseAdapter
from findajob.fetchers.adapters.lever import LeverAdapter
from findajob.timeutil import parse_utc, utc_str_to_local_date

MIN_GAP = timedelta(hours=18)
BIG_DROP_MIN = 5  # open tracked jobs on a board before the "more than half gone" rule applies

BOARD_SOURCES: frozenset[str] = frozenset(
    adapter.source_label for adapter in (GreenhouseAdapter, LeverAdapter, AshbyAdapter, GemAdapter)
)

_DB_TS_FMT = "%Y-%m-%d %H:%M:%S"


@dataclass
class RunCounts:
    """What one run recorded."""

    seen: int = 0
    missed: int = 0  # first misses
    closed: int = 0
    held: int = 0  # absent, but the board still offers the same role
    boards_ignored: list[str] = field(default_factory=list)  # too many gone at once


@dataclass(frozen=True)
class PostingCheck:
    job_id: str
    board: str
    last_seen_at: str
    missed_at: str | None
    closed_at: str | None


def posting_key(url: str) -> str:
    """What identifies a posting: the number for Greenhouse, otherwise the exact address."""
    try:
        parts = urlsplit(url)
        host = parts.hostname or ""
        gh_jid = parse_qs(parts.query).get("gh_jid", [""])[0]
    except ValueError:
        return url
    if re.fullmatch(r"[0-9]+", gh_jid):
        return f"greenhouse:{gh_jid}"
    if host == "greenhouse.io" or host.endswith(".greenhouse.io"):
        number = re.search(r"/jobs/([0-9]+)(?:/|$)", parts.path)
        if number:
            return f"greenhouse:{number.group(1)}"
    return url


def load(conn: sqlite3.Connection, job_id: str) -> PostingCheck | None:
    row = conn.execute(
        "SELECT job_id, board, last_seen_at, missed_at, closed_at FROM posting_checks WHERE job_id = ?",
        (job_id,),
    ).fetchone()
    return None if row is None else PostingCheck(*row)


def _closes(missed_at: str, run_at: datetime, run_stamp: str, tz: str | None) -> bool:
    """A second miss counts on a later local day, at least ``MIN_GAP`` after the first."""
    first = parse_utc(missed_at)
    if first is None or run_at - first < MIN_GAP:
        return False
    return utc_str_to_local_date(run_stamp, tz) > utc_str_to_local_date(missed_at, tz)


def record_run(
    conn: sqlite3.Connection,
    reports: Sequence[BoardReport],
    rows: Sequence[dict],
    *,
    run_at: datetime,
    tz: str | None = None,
) -> RunCounts:
    """Record what this run's board lists say about stored jobs.

    ``rows`` are the run's fetched rows, ``run_at`` the run's start (timezone-aware). Commits any
    open transaction, then writes in one of its own; raises after rolling it back.
    """
    counts = RunCounts()
    if not reports:
        return counts

    boards_of: dict[str, set[str]] = {}
    complete: dict[str, bool] = {}
    for report in reports:
        complete[report.board] = report.complete and complete.get(report.board, True)
        for url in report.urls:
            boards_of.setdefault(posting_key(url), set()).add(report.board)

    same_role = {
        (row["source"], fingerprint(row["title"], row.get("company") or "", row.get("location") or ""))
        for row in rows
        if row.get("source") in BOARD_SOURCES and row.get("title")
    }
    jobs = [
        (job_id, posting_key(url or ""), job_fingerprint)
        for job_id, url, job_fingerprint in conn.execute(
            "SELECT id, url, fingerprint FROM jobs WHERE source != 'web_speculative'"
        )
    ]
    run_stamp = run_at.astimezone(UTC).strftime(_DB_TS_FMT)

    conn.commit()
    conn.execute("BEGIN IMMEDIATE")
    try:
        stored = {
            row[0]: PostingCheck(*row)
            for row in conn.execute("SELECT job_id, board, last_seen_at, missed_at, closed_at FROM posting_checks")
        }
        sightings: list[tuple[str, str, str]] = []
        marks: list[tuple[str | None, str | None, str]] = []  # (missed_at, closed_at, job_id)
        absent: list[PostingCheck] = []
        open_tracked: dict[str, int] = {}
        open_absent: dict[str, int] = {}

        for job_id, key, job_fingerprint in jobs:
            check = stored.get(job_id)
            listed_on = boards_of.get(key)
            if check is not None:
                # A run that started no later than what is stored has nothing to add.
                if any(
                    t is not None and t >= run_stamp for t in (check.last_seen_at, check.missed_at, check.closed_at)
                ):
                    continue
                if check.closed_at is None:
                    open_tracked[check.board] = open_tracked.get(check.board, 0) + 1
                    if not listed_on:
                        open_absent[check.board] = open_absent.get(check.board, 0) + 1
            if listed_on:
                board = check.board if check is not None and check.board in listed_on else min(listed_on)
                sightings.append((job_id, board, run_stamp))
            elif check is not None and complete.get(check.board, False):
                if (check.board.partition("/")[0], job_fingerprint) in same_role:
                    counts.held += 1
                    marks.append((None, None, job_id))
                else:
                    absent.append(check)

        ignored = {
            board
            for board, tracked in open_tracked.items()
            if complete.get(board, False) and tracked >= BIG_DROP_MIN and open_absent.get(board, 0) * 2 > tracked
        }
        counts.boards_ignored = sorted(ignored)

        for check in absent:
            if check.board in ignored or check.closed_at is not None:
                continue
            if check.missed_at is None:
                counts.missed += 1
                marks.append((run_stamp, None, check.job_id))
            elif _closes(check.missed_at, run_at, run_stamp, tz):
                counts.closed += 1
                marks.append((check.missed_at, run_stamp, check.job_id))

        counts.seen = len(sightings)
        conn.executemany(
            "INSERT INTO posting_checks (job_id, board, last_seen_at) VALUES (?, ?, ?)"
            " ON CONFLICT(job_id) DO UPDATE SET board = excluded.board,"
            " last_seen_at = excluded.last_seen_at, missed_at = NULL, closed_at = NULL",
            sightings,
        )
        conn.executemany("UPDATE posting_checks SET missed_at = ?, closed_at = ? WHERE job_id = ?", marks)
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    return counts
