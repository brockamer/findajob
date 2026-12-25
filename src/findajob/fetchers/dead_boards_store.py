"""Storage for dead company job board lines (#1473).

One ``dead_boards`` row per dead ``feed_urls.txt`` line, in ``pipeline.db``. Triage records each
dead line, tries to find the company's new board address, and either rewrites the line or tells
the operator once. This module is the only SQL for the table: it reads and writes rows and never
creates the database file. The rules live in the callers (``findajob.fetchers.board_resolver``
and the repair step). The table is created by migration 0027.

Every writer commits before it returns, so no write transaction is open while a caller makes
network calls. Times are naive UTC ``YYYY-MM-DD HH:MM:SS`` strings, passed in by the caller.
A row with ``repaired_to`` set waits for the health check's NOTE: ``prune`` leaves it alone and
only ``delete_repaired`` removes it.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Final

_STORE_FORMAT = "%Y-%m-%d %H:%M:%S"

#: Board kinds findajob can look up a new address for.
RESOLVABLE_KINDS: Final = frozenset({"greenhouse", "lever", "ashby"})

#: Resolve outcomes the operator is told about. ``unreachable`` is retried, and alerted once only
#: under R4: when the board has been dead 7 days or more (from ``first_dead_at``).
ALERTABLE_OUTCOMES: Final = ("none_found", "unverified", "ambiguous", "unsupported")

#: How long a dead result stays fresh enough to tell the user about (#1535). A search runs once a day;
#: two days allow for one that got no verdict, such as a 429.
CONFIRMED_WITHIN: Final = timedelta(days=2)

_COLUMNS = (
    "address",
    "kind",
    "company",
    "first_dead_at",
    "last_dead_at",
    "last_resolve_at",
    "resolve_outcome",
    "alerted_at",
    "repaired_to",
    "repaired_at",
)

_SELECT = f"SELECT {', '.join(_COLUMNS)} FROM dead_boards"


@dataclass(frozen=True)
class DeadBoard:
    address: str
    kind: str
    company: str | None
    first_dead_at: str
    last_dead_at: str
    last_resolve_at: str | None
    resolve_outcome: str | None
    alerted_at: str | None
    repaired_to: str | None
    repaired_at: str | None


def store_now(now: datetime | None = None) -> str:
    """``now`` (default: the current time) as a naive UTC store string."""
    moment = now or datetime.now(UTC)
    if moment.tzinfo is not None:
        moment = moment.astimezone(UTC)
    return moment.strftime(_STORE_FORMAT)


def recently_confirmed(row: DeadBoard, now: datetime | None = None) -> bool:
    """True when a search found the board dead within ``CONFIRMED_WITHIN`` (#1535).

    A row stays until its board answers, so it can be old: its source is no longer searched, or no
    run got a verdict. A ``last_dead_at`` that is not a store string reads as not confirmed.
    """
    try:
        last = datetime.strptime(row.last_dead_at, _STORE_FORMAT).replace(tzinfo=UTC)
    except (TypeError, ValueError):
        return False
    return (now or datetime.now(UTC)) - last <= CONFIRMED_WITHIN


def _from_row(row: tuple[object, ...]) -> DeadBoard:
    return DeadBoard(*row)  # type: ignore[arg-type]


def all_rows(conn: sqlite3.Connection) -> list[DeadBoard]:
    """Every row, ordered by address."""
    rows = conn.execute(f"{_SELECT} ORDER BY address").fetchall()
    return [_from_row(tuple(r)) for r in rows]


def record_dead(conn: sqlite3.Connection, address: str, kind: str, company: str | None, now: str) -> None:
    """Record a dead line. A repeat moves ``last_dead_at`` and refreshes ``company``.

    ``company`` is the line's stated company now, so an operator's corrected comment is the name
    a resolve checks (ruling R5). A repaired row keeps the company recorded with its move, which
    its NOTE names. Nothing else is overwritten.
    """
    outcome = None if kind in RESOLVABLE_KINDS else "unsupported"
    conn.execute(
        "INSERT INTO dead_boards (address, kind, company, first_dead_at, last_dead_at, resolve_outcome) "
        "VALUES (?, ?, ?, ?, ?, ?) "
        "ON CONFLICT(address) DO UPDATE SET last_dead_at = excluded.last_dead_at, "
        "company = CASE WHEN dead_boards.repaired_to IS NULL THEN excluded.company ELSE dead_boards.company END",
        (address, kind, company, now, now, outcome),
    )
    conn.commit()


def prune(conn: sqlite3.Connection, *, answered: set[str], listed: set[str]) -> None:
    """Delete rows whose line answered again or is no longer listed.

    A row with ``repaired_to`` set is never deleted here: it waits for the health check.
    """
    rows = conn.execute("SELECT address FROM dead_boards WHERE repaired_to IS NULL").fetchall()
    for (address,) in rows:
        if address in answered or address not in listed:
            conn.execute("DELETE FROM dead_boards WHERE address = ? AND repaired_to IS NULL", (address,))
    conn.commit()


def pick_to_resolve(conn: sqlite3.Connection, confirmed_at: str, limit: int = 5) -> list[DeadBoard]:
    """Up to ``limit`` unrepaired rows of a resolvable kind: never-tried first, then the oldest try.

    Only rows whose ``last_dead_at`` is ``confirmed_at``, the time this run gave ``record_dead``: a
    row that this run did not find dead is never looked up on old evidence (#1535).
    """
    marks = ", ".join("?" for _ in RESOLVABLE_KINDS)
    rows = conn.execute(
        f"{_SELECT} WHERE kind IN ({marks}) AND repaired_to IS NULL AND last_dead_at = ? "
        "ORDER BY last_resolve_at IS NOT NULL, last_resolve_at, first_dead_at, address LIMIT ?",
        (*sorted(RESOLVABLE_KINDS), confirmed_at, limit),
    ).fetchall()
    return [_from_row(tuple(r)) for r in rows]


def set_resolved(conn: sqlite3.Connection, address: str, outcome: str, now: str) -> None:
    """Record the outcome of a resolve and when it ran."""
    conn.execute(
        "UPDATE dead_boards SET resolve_outcome = ?, last_resolve_at = ? WHERE address = ?",
        (outcome, now, address),
    )
    conn.commit()


def touch_resolved(conn: sqlite3.Connection, address: str, now: str) -> None:
    """Record that a resolve ran without changing its outcome (an unreachable try)."""
    conn.execute("UPDATE dead_boards SET last_resolve_at = ? WHERE address = ?", (now, address))
    conn.commit()


def mark_repaired(conn: sqlite3.Connection, address: str, new_url: str, company: str, now: str) -> None:
    """Record that the line was rewritten to ``new_url``; the row now waits for the health check."""
    conn.execute(
        "UPDATE dead_boards SET repaired_to = ?, repaired_at = ?, company = ? WHERE address = ?",
        (new_url, now, company, address),
    )
    conn.commit()


def mark_alerted(conn: sqlite3.Connection, addresses: Iterable[str], now: str) -> None:
    """Stamp ``alerted_at`` on rows not yet alerted and not repaired."""
    conn.executemany(
        "UPDATE dead_boards SET alerted_at = ? WHERE address = ? AND alerted_at IS NULL AND repaired_to IS NULL",
        [(now, a) for a in addresses],
    )
    conn.commit()


def delete_repaired(conn: sqlite3.Connection, pairs: Iterable[tuple[str, str]]) -> None:
    """Delete repaired rows once told about, only where ``repaired_to`` still matches."""
    conn.executemany(
        "DELETE FROM dead_boards WHERE address = ? AND repaired_to = ?",
        [(a, r) for a, r in pairs],
    )
    conn.commit()
