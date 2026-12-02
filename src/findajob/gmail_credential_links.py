"""Single-use links for entering a Gmail app password (#1077).

The operator creates a link; the mailbox owner opens it and enters their own app
password, so the operator never sees it. This module owns the ``gmail_credential_links``
table (migration 0021): token creation, the checks a page needs, and the atomic state
changes. It imports nothing from the web layer.

Security properties:

- The raw token is returned once by :func:`create_link` and is never stored. The table
  holds its SHA-256 hex digest. The token carries 256 bits of randomness, so a plain
  digest suffices and no salt or slow hash is needed.
- Every state change is one conditional ``UPDATE`` that tests its own preconditions in
  the ``WHERE`` clause (the same shape as the #957 prep claim). Two racing callers
  therefore cannot both win: the loser's ``UPDATE`` re-evaluates after the winner
  commits and touches zero rows.
- A password check claims an attempt BEFORE it talks to Gmail (:func:`claim_attempt`), so
  parallel posts never exceed ``MAX_ATTEMPTS`` logins in total. The link is cancelled
  once ``MAX_FAILED_ATTEMPTS`` rejected passwords are recorded, and the count stops
  there: :func:`end_failed_attempt` only updates a link that is not yet revoked. Tries
  already claimed when it is cancelled can still reach Google, up to ``MAX_ATTEMPTS``,
  but their rejections are not counted past that. The hard bound on tries is
  ``MAX_ATTEMPTS``, not the rejection count.
- ``consume`` deliberately does not test ``attempts``, so a claimed attempt that reaches
  it is not refused for the count alone. It does require the link to be unrevoked: a
  failing parallel attempt can cancel the link first, and the correct password then
  fails closed. :func:`check` refuses a spent link a new page.
- A token that is empty or longer than ``MAX_TOKEN_LEN`` never reaches the database.

All times are SQLite ``datetime('now')`` strings (naive UTC, ``YYYY-MM-DD HH:MM:SS``),
which compare correctly as text. Valid ``revoked_reason`` values are checked here, not
by a SQL CHECK, so a new reason never needs a table rebuild.

Writers commit before they return. They work on a plain connection, one with a
``sqlite3.Row`` row factory, and one opened by another thread.
"""

from __future__ import annotations

import hashlib
import json
import os
import secrets
import sqlite3
from dataclasses import dataclass
from typing import Literal

DEFAULT_TTL_HOURS = 72
MAX_TTL_HOURS = 168
MAX_FAILED_ATTEMPTS = 5
MAX_ATTEMPTS = 20
MAX_TOKEN_LEN = 64
ALLOW_HTTP_ENV = "FINDAJOB_GMAIL_LINK_ALLOW_HTTP"

REVOKE_REASONS = frozenset({"operator", "replaced", "failed_passwords", "attempt_limit", "restore"})

_TRUTHY = frozenset({"1", "true", "yes"})

LinkState = Literal["unused", "used", "expired", "revoked"]


def http_override_on() -> bool:
    """True when the operator allows links over plain http (private networks only)."""
    return os.environ.get(ALLOW_HTTP_ENV, "").strip().lower() in _TRUTHY


@dataclass(frozen=True)
class Link:
    id: int
    sender_allowlist: list[str]
    created_at: str
    expires_at: str
    used_at: str | None
    revoked_at: str | None
    revoked_reason: str | None
    attempts: int
    failed_attempts: int
    state: LinkState


# Column order is the contract with _to_link, which reads by position so it works with
# sqlite3.Row, plain tuples and any row factory. State precedence: used, revoked, expired.
_SELECT = """
SELECT id, sender_allowlist, created_at, expires_at, used_at, revoked_at,
       revoked_reason, attempts, failed_attempts, token_hash,
       CASE
           WHEN used_at IS NOT NULL THEN 'used'
           WHEN revoked_at IS NOT NULL THEN 'revoked'
           WHEN expires_at <= datetime('now') THEN 'expired'
           ELSE 'unused'
       END
FROM gmail_credential_links
"""


def _hash(raw_token: str) -> str:
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


def _token_ok(raw_token: str) -> bool:
    return isinstance(raw_token, str) and 0 < len(raw_token) <= MAX_TOKEN_LEN


def _to_link(row: tuple) -> Link:
    allowlist = json.loads(row[1])
    return Link(
        id=row[0],
        sender_allowlist=[str(a) for a in allowlist],
        created_at=row[2],
        expires_at=row[3],
        used_at=row[4],
        revoked_at=row[5],
        revoked_reason=row[6],
        attempts=row[7],
        failed_attempts=row[8],
        state=row[10],
    )


def _lookup(conn: sqlite3.Connection, raw_token: str) -> Link | None:
    """Fetch the row for a token, comparing digests in constant time. No state filter."""
    if not _token_ok(raw_token):
        return None
    digest = _hash(raw_token)
    row = conn.execute(_SELECT + " WHERE token_hash = ?", (digest,)).fetchone()
    if row is None or not secrets.compare_digest(row[9], digest):
        return None
    return _to_link(row)


def _check_reason(reason: str) -> None:
    if reason not in REVOKE_REASONS:
        raise ValueError(f"unknown revoke reason {reason!r}; expected one of {sorted(REVOKE_REASONS)}")


def _revoke_live(conn: sqlite3.Connection, reason: str) -> int:
    """Revoke every unused, unrevoked, unexpired link. The caller commits."""
    cur = conn.execute(
        "UPDATE gmail_credential_links SET revoked_at = datetime('now'), revoked_reason = ? "
        "WHERE used_at IS NULL AND revoked_at IS NULL AND expires_at > datetime('now')",
        (reason,),
    )
    return cur.rowcount


def create_link(
    conn: sqlite3.Connection,
    *,
    sender_allowlist: list[str],
    ttl_hours: int = DEFAULT_TTL_HOURS,
) -> tuple[int, str]:
    """Create a link and return ``(link_id, raw_token)``.

    The live link, if any, is revoked with reason ``replaced`` in the same transaction,
    so at most one link is live. The raw token exists only in the return value.
    """
    if isinstance(ttl_hours, bool) or not isinstance(ttl_hours, int) or not 1 <= ttl_hours <= MAX_TTL_HOURS:
        raise ValueError(f"ttl_hours must be an integer from 1 to {MAX_TTL_HOURS}, got {ttl_hours!r}")
    allowlist = json.dumps([str(a) for a in sender_allowlist])
    raw_token = secrets.token_urlsafe(32)
    try:
        _revoke_live(conn, "replaced")
        cur = conn.execute(
            "INSERT INTO gmail_credential_links (token_hash, sender_allowlist, expires_at) "
            "VALUES (?, ?, datetime('now', ?))",
            (_hash(raw_token), allowlist, f"+{ttl_hours} hours"),
        )
        link_id = cur.lastrowid
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    assert link_id is not None
    return link_id, raw_token


def check(conn: sqlite3.Connection, raw_token: str) -> Link | None:
    """The link for a page to show, or None.

    None for an empty, oversized or unknown token, and for a link that is used, revoked,
    expired or has no attempts left. Read-only.
    """
    link = _lookup(conn, raw_token)
    if link is None or link.state != "unused" or link.attempts >= MAX_ATTEMPTS:
        return None
    return link


def claim_attempt(conn: sqlite3.Connection, raw_token: str) -> bool:
    """Atomically claim one password attempt. True exactly when this caller got one."""
    if not _token_ok(raw_token):
        return False
    cur = conn.execute(
        "UPDATE gmail_credential_links SET attempts = attempts + 1 "
        "WHERE token_hash = ? AND used_at IS NULL AND revoked_at IS NULL "
        "AND expires_at > datetime('now') AND attempts < ?",
        (_hash(raw_token), MAX_ATTEMPTS),
    )
    won = cur.rowcount == 1
    conn.commit()
    return won


def end_failed_attempt(conn: sqlite3.Connection, raw_token: str, *, password_rejected: bool) -> bool:
    """Close a claimed attempt that did not succeed. True when the link is now revoked.

    One ``UPDATE`` adds the rejection (when Gmail refused the password) and revokes the
    link at ``MAX_FAILED_ATTEMPTS`` rejections (reason ``failed_passwords``) or once
    ``MAX_ATTEMPTS`` attempts are claimed (reason ``attempt_limit``).
    """
    if not _token_ok(raw_token):
        return False
    digest = _hash(raw_token)
    add = 1 if password_rejected else 0
    conn.execute(
        "UPDATE gmail_credential_links SET "
        "failed_attempts = failed_attempts + ?, "
        "revoked_at = CASE WHEN failed_attempts + ? >= ? OR attempts >= ? "
        "THEN datetime('now') END, "
        "revoked_reason = CASE WHEN failed_attempts + ? >= ? THEN 'failed_passwords' "
        "WHEN attempts >= ? THEN 'attempt_limit' END "
        "WHERE token_hash = ? AND used_at IS NULL AND revoked_at IS NULL",
        (add, add, MAX_FAILED_ATTEMPTS, MAX_ATTEMPTS, add, MAX_FAILED_ATTEMPTS, MAX_ATTEMPTS, digest),
    )
    row = conn.execute("SELECT revoked_at FROM gmail_credential_links WHERE token_hash = ?", (digest,)).fetchone()
    conn.commit()
    return row is not None and row[0] is not None


def consume(conn: sqlite3.Connection, raw_token: str) -> bool:
    """Atomically mark the link used. True for exactly one caller.

    Does not test ``attempts``, so the count alone never refuses a claimed attempt. It does
    require the link to be unused, unrevoked and unexpired: when a failing parallel attempt
    cancels the link first, this returns False and the correct password fails closed.
    """
    if not _token_ok(raw_token):
        return False
    cur = conn.execute(
        "UPDATE gmail_credential_links SET used_at = datetime('now') "
        "WHERE token_hash = ? AND used_at IS NULL AND revoked_at IS NULL "
        "AND expires_at > datetime('now')",
        (_hash(raw_token),),
    )
    won = cur.rowcount == 1
    conn.commit()
    return won


def revoke_outstanding(conn: sqlite3.Connection, *, reason: str) -> int:
    """Revoke every live link with ``reason``. Returns how many were revoked."""
    _check_reason(reason)
    count = _revoke_live(conn, reason)
    conn.commit()
    return count


def latest(conn: sqlite3.Connection) -> Link | None:
    """The most recently created link in any state, or None."""
    row = conn.execute(_SELECT + " ORDER BY id DESC LIMIT 1").fetchone()
    return None if row is None else _to_link(row)
