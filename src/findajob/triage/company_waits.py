"""LinkedIn alert rows that arrive with no company wait here (#1529).

A LinkedIn job-alert email can give a row with a title and a URL but no company.
Triage asks the LinkedIn get for the company before it stores such a row. When the
get gives none, the row waits in ``linkedin_company_waits`` and every later triage
run asks again, because Gmail is read by incremental position and the alert email is not
read again, so the table is the only place the row survives.

A waiting row is not a job. No list, count or stage reads the table; the row becomes
a job only when its company resolves and the orchestrator inserts it.

Outcome rule. The get reports one outcome (``job["_linkedin_outcome"]``). A try
counts only when LinkedIn answered about this row: ``no_company`` or ``row_error``
(COUNTED_OUTCOMES). A failure of the account or the transport (``account_error``,
``refused``, or no outcome at all) never counts, so an outage cannot use up a row.

Two limits end the wait: MAX_TRIES counted tries, or MAX_AGE_DAYS since the row was
first seen. A row past either limit is rejected before any get, so the age limit never
spends a request. A rejected row has the shape triage always wrote for a blank
company (stage ``rejected``, audit ``None -> discovered -> rejected``), so it still
reads as set aside by findajob, and it never writes ``feedback_log``.

Every writer here commits before it returns, except ``remove(..., commit=False)``,
which exists so the orchestrator can join the delete to its jobs insert. Therefore no
write transaction is open when a get runs: the rate gate takes ``BEGIN IMMEDIATE`` on
its own connection, and an open write would turn every get into a gate fault (#1236).

Nothing happens at import.
"""

from __future__ import annotations

import sqlite3
import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any, Final, Literal

from findajob.audit import log_event, write_audit
from findajob.cleaning import fingerprint, loose_fingerprint
from findajob.timeutil import parse_utc

MAX_TRIES: Final = 3
MAX_AGE_DAYS: Final = 45
COUNTED_OUTCOMES: Final = frozenset({"no_company", "row_error"})

Verdict = Literal["resolved", "waiting", "rejected"]
GiveUp = Literal["tries", "age", "no_api_id"]

_TS_FMT: Final = "%Y-%m-%d %H:%M:%S"
_SOURCE: Final = "gmail_linkedin"


def _now() -> datetime:
    """The current time, aware UTC. A test seam."""
    return datetime.now(UTC)


def count_waiting(conn: sqlite3.Connection) -> int:
    """How many rows are waiting for their company."""
    return int(conn.execute("SELECT COUNT(*) FROM linkedin_company_waits").fetchone()[0])


def waiting_jobs(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    """The waiting rows as job dicts, oldest first, each marked ``_wait_retry``."""
    rows = conn.execute(
        "SELECT title, url, location, api_id FROM linkedin_company_waits ORDER BY first_seen_at, url"
    ).fetchall()
    return [
        {
            "title": r[0],
            "company": "",
            "url": r[1],
            "location": r[2],
            "source": _SOURCE,
            "api_id": r[3],
            "_wait_retry": True,
        }
        for r in rows
    ]


def remove(conn: sqlite3.Connection, url: str, *, commit: bool = True) -> None:
    """Delete a waiting row. ``commit=False`` joins the caller's open transaction."""
    conn.execute("DELETE FROM linkedin_company_waits WHERE url=?", (url,))
    if commit:
        conn.commit()


def give_up_reason(tries: int, first_seen_at: str | None, now: datetime) -> Literal["tries", "age"] | None:
    """Why a row must stop waiting, or None. An unreadable first-seen time counts as too old."""
    if tries >= MAX_TRIES:
        return "tries"
    first = parse_utc(first_seen_at)
    if first is None or now - first >= timedelta(days=MAX_AGE_DAYS):
        return "age"
    return None


def is_waiting(conn: sqlite3.Connection, url: str) -> bool:
    """True while a waits row exists for this URL. A read only."""
    return conn.execute("SELECT 1 FROM linkedin_company_waits WHERE url=?", (url,)).fetchone() is not None


def _waiting_url(conn: sqlite3.Connection, job: dict[str, Any]) -> str | None:
    """The waits row a fresh alert belongs to: its own URL, else one with the same LinkedIn job id.

    The same posting can come back under another link (tracking parameters differ between
    alert emails), so a row with the job's ``api_id`` counts as the same alert.
    """
    url = job["url"]
    api_id = job.get("api_id")
    if api_id:
        row = conn.execute(
            "SELECT url FROM linkedin_company_waits WHERE url = ? OR api_id = ? ORDER BY url = ? DESC, url LIMIT 1",
            (url, str(api_id), url),
        ).fetchone()
    else:
        row = conn.execute("SELECT url FROM linkedin_company_waits WHERE url = ?", (url,)).fetchone()
    return None if row is None else str(row[0])


def _refresh(conn: sqlite3.Connection, job: dict[str, Any], waiting_url: str | None = None) -> None:
    """A fresh alert for a row already waiting: take its newer title and location only."""
    conn.execute(
        "UPDATE linkedin_company_waits SET title=?, location=? WHERE url=?",
        (job["title"], job.get("location", ""), waiting_url or job["url"]),
    )
    conn.commit()


def _record_answer(conn: sqlite3.Connection, job: dict[str, Any], outcome: str) -> tuple[int, str]:
    """Store the get's answer. Returns the row's ``(tries, first_seen_at)`` after the write."""
    stamp = _now().strftime(_TS_FMT)
    counted = 1 if outcome in COUNTED_OUTCOMES else 0
    conn.execute(
        "INSERT INTO linkedin_company_waits "
        "(url, title, location, api_id, first_seen_at, tries, last_try_at, last_outcome) "
        "VALUES (?,?,?,?,?,?,?,?) "
        "ON CONFLICT(url) DO UPDATE SET tries = tries + excluded.tries, "
        "last_try_at = excluded.last_try_at, last_outcome = excluded.last_outcome",
        (job["url"], job["title"], job.get("location", ""), job.get("api_id", ""), stamp, counted, stamp, outcome),
    )
    row = conn.execute("SELECT tries, first_seen_at FROM linkedin_company_waits WHERE url=?", (job["url"],)).fetchone()
    conn.commit()
    return int(row[0]), str(row[1])


def _reject(conn: sqlite3.Connection, job: dict[str, Any], *, give_up: GiveUp, tries: int) -> None:
    """Write the rejected row, its two audit rows and the waits-row delete in one commit."""
    title = job["title"]
    location = job.get("location", "")
    fp = fingerprint(title, "", location)
    existing = conn.execute("SELECT id FROM jobs WHERE fingerprint = ?", (fp,)).fetchone()
    if existing:
        remove(conn, job["url"])
        log_event(
            "blank_company_rejected",
            title=title[:80],
            source=_SOURCE,
            give_up=give_up,
            tries=tries,
            dupe_of=existing[0],
        )
        return
    job_id = str(uuid.uuid4())
    now = _now().isoformat()
    conn.execute(
        """
        INSERT INTO jobs (
            id, fingerprint, loose_fingerprint, url, title, company, location, source,
            stage, status, reject_reason, stage_updated, created_at, updated_at
        )
        VALUES (?, ?, ?, ?, ?, '', ?, ?, 'rejected', 'rejected', 'Other', ?, ?, ?)
        """,
        (job_id, fp, loose_fingerprint(title, ""), job["url"], title, location, _SOURCE, now, now, now),
    )
    write_audit(conn, job_id, "stage", None, "discovered", commit=False)
    write_audit(conn, job_id, "stage", "discovered", "rejected", commit=False)
    remove(conn, job["url"], commit=False)
    conn.commit()
    log_event(
        "blank_company_rejected",
        title=title[:80],
        source=_SOURCE,
        give_up=give_up,
        tries=tries,
        job_id=job_id,
    )


def settle(conn: sqlite3.Connection, job: dict[str, Any], fetch: Callable[[dict[str, Any]], str]) -> Verdict:
    """Decide a blank-company ``gmail_linkedin`` row: resolved, waiting or rejected.

    ``fetch`` is the LinkedIn get (``findajob.fetchers.fetch_jd``). On ``resolved`` the job
    carries its company and ``_prefetched_jd``; the waits row is left for the caller to
    remove in the same commit as its jobs insert.
    """
    retry = bool(job.get("_wait_retry"))
    url = job["url"]
    # 1. A fresh alert for a row already waiting (same URL or same LinkedIn job id) only
    # refreshes that row's title and location.
    if not retry:
        waiting_url = _waiting_url(conn, job)
        if waiting_url is not None:
            _refresh(conn, job, waiting_url)
            return "waiting"
    # 2. Without a job id there is nothing to ask.
    if not job.get("api_id"):
        _reject(conn, job, give_up="no_api_id", tries=0)
        return "rejected"
    # 2b. A retry row past a limit is rejected before any get. A retry row whose waits row is
    # gone was settled by another path; a get would re-insert it and restart its age clock.
    if retry:
        stored = conn.execute("SELECT tries, first_seen_at FROM linkedin_company_waits WHERE url=?", (url,)).fetchone()
        if stored is None:
            return "waiting"
        reason = give_up_reason(int(stored[0]), stored[1], _now())
        if reason is not None:
            _reject(conn, job, give_up=reason, tries=int(stored[0]))
            return "rejected"
    # 3. The get. No write transaction is open here.
    job["_prefetched_jd"] = fetch(job)
    # 4. A company came back.
    company = job.get("_linkedin_company")
    if company:
        job["company"] = company
        return "resolved"
    # 5. Record the answer; only an answer about the row counts as a try.
    outcome = str(job.get("_linkedin_outcome") or "account_error")
    tries, first_seen_at = _record_answer(conn, job, outcome)
    # 6. Give up, or keep waiting.
    reason = give_up_reason(tries, first_seen_at, _now())
    if reason is not None:
        _reject(conn, job, give_up=reason, tries=tries)
        return "rejected"
    log_event(
        "blank_company_waiting",
        title=job["title"][:80],
        api_id=job.get("api_id"),
        outcome=outcome,
        tries=tries,
        retry=retry,
    )
    return "waiting"
