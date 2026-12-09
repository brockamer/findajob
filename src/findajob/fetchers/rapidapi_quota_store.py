"""Storage for the RapidAPI request quota guard (#1094).

One ``rapidapi_quota`` row per RapidAPI host and key fingerprint, in ``pipeline.db``, so a
reservation is one write transaction shared by triage and the web app (``begin_write`` takes the
SQLite write lock with ``BEGIN IMMEDIATE``, so a read-then-write of one row cannot interleave with
another process). The key is stored only as its fingerprint, ``key_fp``. This module only reads
and writes rows, and never creates the database file; the rules live in
``findajob.fetchers.rapidapi_quota``. The table is created by migration 0025.

Datetimes are stored as naive UTC ``YYYY-MM-DD HH:MM:SS`` and read back as aware UTC.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from findajob.db import connect
from findajob.timeutil import parse_utc

_STORE_FORMAT = "%Y-%m-%d %H:%M:%S"

_COLUMNS = (
    "host",
    "key_fp",
    "hdr_limit",
    "hdr_remaining",
    "hdr_reset_at",
    "hdr_seen_at",
    "last_success_at",
    "period_started_at",
    "period_end",
    "period_count",
    "period_refused",
    "period_unfilled",
    "paused_announced_at",
    "warned_at",
    "usage_logged_on",
)

_SELECT = f"SELECT {', '.join(_COLUMNS)} FROM rapidapi_quota"

_UPSERT = (
    f"INSERT INTO rapidapi_quota ({', '.join(_COLUMNS)}) "
    f"VALUES ({', '.join('?' for _ in _COLUMNS)}) "
    "ON CONFLICT(host, key_fp) DO UPDATE SET "
    + ", ".join(f"{c} = excluded.{c}" for c in _COLUMNS if c not in ("host", "key_fp"))
)


@dataclass(frozen=True)
class QuotaRow:
    host: str
    key_fp: str
    hdr_limit: int | None = None
    hdr_remaining: int | None = None
    hdr_reset_at: datetime | None = None  # aware UTC
    hdr_seen_at: datetime | None = None
    last_success_at: datetime | None = None
    period_started_at: datetime | None = None
    period_end: datetime | None = None
    period_count: int = 0
    period_refused: int = 0
    period_unfilled: int = 0
    paused_announced_at: datetime | None = None
    warned_at: datetime | None = None
    usage_logged_on: str | None = None  # local YYYY-MM-DD


def _to_text(value: datetime | None) -> str | None:
    if value is None:
        return None
    if value.tzinfo is not None:
        value = value.astimezone(UTC)
    return value.strftime(_STORE_FORMAT)


def open_quota_db(path: Path, timeout: float) -> sqlite3.Connection:
    """Open the existing pipeline database for guard work; never creates the file.

    The connection runs in autocommit mode (``isolation_level=None``) so the caller controls the
    transaction with ``begin_write``.
    """
    if not path.exists():
        raise FileNotFoundError(f"database not found: {path}")
    conn = connect(path, timeout=timeout)
    conn.isolation_level = None
    return conn


def begin_write(conn: sqlite3.Connection) -> None:
    """Take the write lock now, so a read-then-write of one row cannot interleave with another writer."""
    conn.execute("BEGIN IMMEDIATE")


def load_row(conn: sqlite3.Connection, host: str, key_fp: str) -> QuotaRow:
    """Return the stored row, or an empty row for a host and key not seen yet."""
    found = conn.execute(f"{_SELECT} WHERE host = ? AND key_fp = ?", (host, key_fp)).fetchone()
    return QuotaRow(host, key_fp) if found is None else _from_tuple(found)


def save_row(conn: sqlite3.Connection, row: QuotaRow) -> None:
    """Insert the row, or replace every column of the existing one."""
    conn.execute(
        _UPSERT,
        (
            row.host,
            row.key_fp,
            row.hdr_limit,
            row.hdr_remaining,
            _to_text(row.hdr_reset_at),
            _to_text(row.hdr_seen_at),
            _to_text(row.last_success_at),
            _to_text(row.period_started_at),
            _to_text(row.period_end),
            row.period_count,
            row.period_refused,
            row.period_unfilled,
            _to_text(row.paused_announced_at),
            _to_text(row.warned_at),
            row.usage_logged_on,
        ),
    )


def rows_for_key(conn: sqlite3.Connection, key_fp: str) -> list[QuotaRow]:
    """Every host's row for one key fingerprint, ordered by host."""
    found = conn.execute(f"{_SELECT} WHERE key_fp = ? ORDER BY host", (key_fp,)).fetchall()
    return [_from_tuple(r) for r in found]


def _from_tuple(r: tuple) -> QuotaRow:
    return QuotaRow(
        host=r[0],
        key_fp=r[1],
        hdr_limit=r[2],
        hdr_remaining=r[3],
        hdr_reset_at=parse_utc(r[4]),
        hdr_seen_at=parse_utc(r[5]),
        last_success_at=parse_utc(r[6]),
        period_started_at=parse_utc(r[7]),
        period_end=parse_utc(r[8]),
        period_count=r[9],
        period_refused=r[10],
        period_unfilled=r[11],
        paused_announced_at=parse_utc(r[12]),
        warned_at=parse_utc(r[13]),
        usage_logged_on=r[14],
    )
