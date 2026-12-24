"""Decide when a posting has closed, from its own company board's list (#1485).

A board is trusted to show that a posting is gone only through a complete list from this run. When
in doubt nothing is counted. ``posting_checks`` holds observations; nothing here writes a job, a
stage, a score or a log table.
"""

from __future__ import annotations

import re
import sqlite3
from bisect import bisect_right
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from urllib.parse import parse_qs, urlsplit

from findajob.cleaning import fingerprint
from findajob.fetchers.adapters.ashby import AshbyAdapter
from findajob.fetchers.adapters.base import BoardReport
from findajob.fetchers.adapters.gem import GemAdapter
from findajob.fetchers.adapters.greenhouse import GreenhouseAdapter
from findajob.fetchers.adapters.lever import LeverAdapter
from findajob.timeutil import parse_utc, utc_str_to_local_date
from findajob.urlcheck import is_http_url

MIN_GAP = timedelta(hours=18)
BIG_DROP_MIN = 5  # open rows on a board before the "more than half gone" rule applies

BOARD_SOURCES: frozenset[str] = frozenset(
    adapter.source_label for adapter in (GreenhouseAdapter, LeverAdapter, AshbyAdapter, GemAdapter)
)

_DB_TS_FMT = "%Y-%m-%d %H:%M:%S"
_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.IGNORECASE)


@dataclass
class RunCounts:
    """What one run recorded."""

    seen: int = 0
    missed: int = 0  # first misses
    closed: int = 0
    held: int = 0  # absent, but a company board still offers the same role
    boards_ignored: list[str] = field(default_factory=list)  # too many gone at once
    # Stored jobs a board offers now: the new address when the same role is posted at another one,
    # else None. Not a count: keep it out of log lines.
    listed: dict[str, str | None] = field(default_factory=dict, compare=False)


@dataclass(frozen=True)
class PostingCheck:
    job_id: str
    board: str
    last_seen_at: str
    missed_at: str | None
    closed_at: str | None
    first_seen_at: str = ""  # start of the current unbroken stay on the board
    posted_again_at: str | None = None  # when the job was brought back from the archive
    text_is_older: bool = False  # the stored posting text is from an earlier address


def posting_key(url: str) -> str:
    """What identifies a posting: the Greenhouse number, else the address's one UUID, else the address."""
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
    ids = [segment for segment in parts.path.split("/") if _UUID.fullmatch(segment)]
    if len(ids) == 1:
        return f"posting:{ids[0].lower()}"
    return url


def load(conn: sqlite3.Connection, job_id: str) -> PostingCheck | None:
    row = conn.execute(
        "SELECT job_id, board, last_seen_at, missed_at, closed_at, first_seen_at, posted_again_at, text_is_older"
        " FROM posting_checks WHERE job_id = ?",
        (job_id,),
    ).fetchone()
    if row is None:
        return None
    return replace(PostingCheck(*row[:6]), posted_again_at=row[6], text_is_older=bool(row[7]))


def mark_posted_again(conn: sqlite3.Connection, job_id: str, at: datetime, *, new_address: bool) -> None:
    """Note that a job was brought back at ``at``, in the caller's transaction.

    ``new_address`` says the stored posting text is now of an earlier posting; an older mark stays.
    A job with no row gets no mark: ``board`` and the sighting times are not known here.
    """
    conn.execute(
        "UPDATE posting_checks SET posted_again_at = ?, text_is_older = MAX(text_is_older, ?) WHERE job_id = ?",
        (at.astimezone(UTC).strftime(_DB_TS_FMT), int(new_address), job_id),
    )


def text_replaced(conn: sqlite3.Connection, job_id: str) -> None:
    """The user replaced the job's stored posting text, so it is not an earlier one. No commit."""
    conn.execute("UPDATE posting_checks SET text_is_older = 0 WHERE job_id = ?", (job_id,))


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
    conn.commit()
    counts = RunCounts()
    if not reports:
        return counts

    boards_of: dict[str, set[str]] = {}
    complete: dict[str, bool] = {}
    for report in reports:
        keys = {posting_key(url) for url in report.urls}
        # Two addresses of one posting may hide a missing one behind a total that matches.
        whole = report.complete and len(keys) == len(report.urls)
        complete[report.board] = whole and complete.get(report.board, True)
        for key in keys:
            boards_of.setdefault(key, set()).add(report.board)

    same_role: dict[str, set[str]] = {}  # per strict fingerprint, the http(s) addresses the board rows gave
    for fetched in rows:
        if fetched.get("source") in BOARD_SOURCES and fetched.get("title"):
            role = fingerprint(fetched["title"], fetched.get("company") or "", fetched.get("location") or "")
            addresses = same_role.setdefault(role, set())
            if is_http_url(fetched.get("url")):
                addresses.add(fetched["url"])
    jobs = [
        (job_id, url or "", boards_of.get(posting_key(url or "")), job_fingerprint)
        for job_id, url, job_fingerprint in conn.execute(
            "SELECT id, url, fingerprint FROM jobs WHERE source != 'web_speculative'"
        )
    ]
    stored_keys = {posting_key(url) for _id, url, _boards, _fingerprint in jobs}
    run_stamp = run_at.astimezone(UTC).strftime(_DB_TS_FMT)

    conn.execute("BEGIN IMMEDIATE")
    try:
        stored = {
            row[0]: PostingCheck(*row)
            for row in conn.execute(
                "SELECT job_id, board, last_seen_at, missed_at, closed_at, first_seen_at FROM posting_checks"
            )
        }
        sightings: list[tuple[str, str, str, str]] = []
        marks: list[tuple[str | None, str | None, str]] = []  # (missed_at, closed_at, job_id)
        absent: list[PostingCheck] = []
        newest: dict[str, str] = {}  # per board, the last run that saw any of its rows
        open_rows: Counter[str] = Counter()  # per board, whatever the stay
        for row in stored.values():
            newest[row.board] = max(row.last_seen_at, newest.get(row.board, ""))
            if row.closed_at is None:
                open_rows[row.board] += 1
        open_since: dict[str, list[str]] = {}  # per board, the stay's start of each open row
        gone_since: dict[str, list[str]] = {}  # the same, for the open rows their board lacks

        for job_id, url, listed_on, job_fingerprint in jobs:
            role_offered = job_fingerprint in same_role
            check = stored.get(job_id)
            if check is not None:
                # A run that started no later than what is stored has nothing to add.
                if any(
                    t is not None and t >= run_stamp for t in (check.last_seen_at, check.missed_at, check.closed_at)
                ):
                    continue
            if listed_on:
                counts.listed[job_id] = None
            elif offered := same_role.get(job_fingerprint):
                # A row may carry the job's own posting when no report does: that is not a new address.
                if posting_key(url) in {posting_key(address) for address in offered}:
                    counts.listed[job_id] = None
                # An address another stored job has is that job's posting, not a new one of this job.
                elif new := [address for address in offered if posting_key(address) not in stored_keys]:
                    counts.listed[job_id] = min(new)
            since = run_stamp
            if listed_on:
                board = check.board if check is not None and check.board in listed_on else min(listed_on)
                if check is None or check.closed_at is not None or board != check.board:
                    open_rows[board] += 1
                # A stay is unbroken if the row is on the same board, unmarked, and was in every
                # run that saw anything there (an ignored absence leaves no mark).
                elif check.missed_at is None and check.last_seen_at >= newest[board]:
                    since = check.first_seen_at
                sightings.append((job_id, board, since, run_stamp))
            if check is not None and check.closed_at is None:
                gone = check.board not in (listed_on or ())  # moving to another board counts
                start = check.first_seen_at if gone else since
                open_since.setdefault(check.board, []).append(start)
                if gone:
                    gone_since.setdefault(check.board, []).append(start)
            if listed_on:
                continue
            if check is None:
                continue
            whole = complete.get(check.board, False)
            # An offer of the same role clears old marks even when the job's own board sent no whole list.
            if role_offered and (whole or check.missed_at is not None):
                counts.held += 1
                marks.append((None, None, job_id))
            elif whole and not role_offered:
                absent.append(check)

        for times in (*open_since.values(), *gone_since.values()):
            times.sort()
        ignored: set[str] = set()
        for check in absent:
            if check.closed_at is not None:
                continue
            # Wrong-list guard, on a board with BIG_DROP_MIN or more open rows. Nothing counts when more than
            # half are gone, either of the whole board or of the rows whose unbroken stay started by this
            # one's last sighting. Rows that return cannot dilute the second; partial lists that take
            # turns cannot shrink the first.
            # Cost: a real closure is never labelled once every neighbour has restarted its stay, or while
            # rows from an earlier big drop, or held because their role is still offered, make up more than half.
            board_open, board_gone = open_since[check.board], gone_since[check.board]
            group = bisect_right(board_open, check.last_seen_at)
            group_gone = bisect_right(board_gone, check.last_seen_at)
            big_drop = group_gone * 2 > group or len(board_gone) * 2 > len(board_open)
            if open_rows[check.board] >= BIG_DROP_MIN and big_drop:
                ignored.add(check.board)
                continue
            if check.missed_at is None:
                counts.missed += 1
                marks.append((run_stamp, None, check.job_id))
            elif _closes(check.missed_at, run_at, run_stamp, tz):
                counts.closed += 1
                marks.append((check.missed_at, run_stamp, check.job_id))

        counts.boards_ignored = sorted(ignored)
        counts.seen = len(sightings)
        conn.executemany(
            "INSERT INTO posting_checks (job_id, board, first_seen_at, last_seen_at) VALUES (?, ?, ?, ?)"
            " ON CONFLICT(job_id) DO UPDATE SET board = excluded.board,"
            " first_seen_at = excluded.first_seen_at, last_seen_at = excluded.last_seen_at,"
            " missed_at = NULL, closed_at = NULL",
            sightings,
        )
        conn.executemany("UPDATE posting_checks SET missed_at = ?, closed_at = ? WHERE job_id = ?", marks)
        conn.executemany(
            "UPDATE posting_checks SET posted_again_at = NULL WHERE job_id = ?",
            [(job_id,) for _, closed_at, job_id in marks if closed_at],
        )
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    return counts
