"""#1077 — the single-use Gmail credential link: table and token library.

Every database is built by ``init_test_db`` (the production migration chain). The
concurrency tests open separate connections on a file database, because one
connection cannot race itself.
"""

from __future__ import annotations

import base64
import sqlite3
import threading
from pathlib import Path

import pytest

from findajob import gmail_credential_links as links
from tests.conftest import init_test_db

ALLOW = ["jobs@example.com", "alerts@example.org"]


@pytest.fixture
def db_path(tmp_path: Path) -> Path:
    path = tmp_path / "pipeline.db"
    init_test_db(path)
    return path


@pytest.fixture
def conn(db_path: Path):
    c = sqlite3.connect(db_path, timeout=10)
    try:
        yield c
    finally:
        c.close()


def _row(conn: sqlite3.Connection, link_id: int) -> tuple:
    return conn.execute(
        "SELECT used_at, revoked_at, revoked_reason, attempts, failed_attempts, token_hash "
        "FROM gmail_credential_links WHERE id = ?",
        (link_id,),
    ).fetchone()


def test_table_exists_after_apply_pending(conn: sqlite3.Connection) -> None:
    cols = [r[1] for r in conn.execute("PRAGMA table_info(gmail_credential_links)")]
    assert cols == [
        "id",
        "token_hash",
        "sender_allowlist",
        "created_at",
        "expires_at",
        "used_at",
        "revoked_at",
        "revoked_reason",
        "attempts",
        "failed_attempts",
    ]
    assert conn.execute("SELECT COUNT(*) FROM gmail_credential_links").fetchone()[0] == 0


def test_token_is_urlsafe_and_long(conn: sqlite3.Connection) -> None:
    _, token = links.create_link(conn, sender_allowlist=ALLOW)
    assert len(token) >= 40
    assert len(token) <= links.MAX_TOKEN_LEN
    padded = token + "=" * (-len(token) % 4)
    base64.urlsafe_b64decode(padded)  # raises on a non-urlsafe alphabet
    assert set(token) <= set("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_")
    _, other = links.create_link(conn, sender_allowlist=ALLOW)
    assert other != token


def test_only_hash_is_stored(conn: sqlite3.Connection) -> None:
    link_id, token = links.create_link(conn, sender_allowlist=ALLOW)
    dump = "|".join(str(v) for r in conn.execute("SELECT * FROM gmail_credential_links") for v in r)
    assert token not in dump
    stored = _row(conn, link_id)[5]
    assert len(stored) == 64
    assert stored != token
    int(stored, 16)  # hex digest


def test_check_returns_link_for_valid_token(conn: sqlite3.Connection) -> None:
    link_id, token = links.create_link(conn, sender_allowlist=ALLOW, ttl_hours=24)
    link = links.check(conn, token)
    assert link is not None
    assert link.id == link_id
    assert link.sender_allowlist == ALLOW
    assert link.state == "unused"
    assert link.used_at is None and link.revoked_at is None and link.revoked_reason is None
    assert link.attempts == 0 and link.failed_attempts == 0
    assert link.expires_at > link.created_at
    with pytest.raises(AttributeError):
        link.state = "used"  # type: ignore[misc]  # frozen


def test_check_works_with_row_factory(db_path: Path) -> None:
    c = sqlite3.connect(db_path, timeout=10)
    c.row_factory = sqlite3.Row
    try:
        link_id, token = links.create_link(c, sender_allowlist=ALLOW)
        link = links.check(c, token)
        assert link is not None and link.id == link_id
        latest = links.latest(c)
        assert latest is not None and latest.id == link_id
        assert links.consume(c, token) is True
        latest = links.latest(c)
        assert latest is not None and latest.state == "used"
    finally:
        c.close()


def test_check_rejects_unknown_empty_and_oversized_token(conn: sqlite3.Connection) -> None:
    links.create_link(conn, sender_allowlist=ALLOW)
    assert links.check(conn, "") is None
    assert links.check(conn, "not-a-real-token") is None
    assert links.check(conn, "a" * (links.MAX_TOKEN_LEN + 1)) is None
    # The same guards hold on the writers.
    assert links.claim_attempt(conn, "") is False
    assert links.claim_attempt(conn, "a" * (links.MAX_TOKEN_LEN + 1)) is False
    assert links.consume(conn, "") is False
    assert links.consume(conn, "nope") is False


def test_check_uses_constant_time_compare(conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch) -> None:
    _, token = links.create_link(conn, sender_allowlist=ALLOW)
    calls: list[tuple] = []
    real = links.secrets.compare_digest

    def spy(a, b):
        calls.append((a, b))
        return real(a, b)

    monkeypatch.setattr(links.secrets, "compare_digest", spy)
    assert links.check(conn, token) is not None
    assert len(calls) == 1
    assert token not in calls[0]  # only digests are compared, never the raw token


def test_consume_is_single_use(conn: sqlite3.Connection) -> None:
    link_id, token = links.create_link(conn, sender_allowlist=ALLOW)
    assert links.consume(conn, token) is True
    assert links.consume(conn, token) is False
    assert links.check(conn, token) is None
    latest = links.latest(conn)
    assert latest is not None and latest.state == "used" and latest.used_at is not None
    assert _row(conn, link_id)[0] is not None


def test_concurrent_consume_wins_once(db_path: Path, conn: sqlite3.Connection) -> None:
    _, token = links.create_link(conn, sender_allowlist=ALLOW)
    barrier = threading.Barrier(2)
    results: list[bool] = []
    lock = threading.Lock()

    def worker() -> None:
        c = sqlite3.connect(db_path, timeout=10)
        try:
            barrier.wait(timeout=10)
            won = links.consume(c, token)
            with lock:
                results.append(won)
        finally:
            c.close()

    threads = [threading.Thread(target=worker) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)
    assert sorted(results) == [False, True]


def test_expired_link_is_rejected(conn: sqlite3.Connection) -> None:
    link_id, token = links.create_link(conn, sender_allowlist=ALLOW)
    conn.execute(
        "UPDATE gmail_credential_links SET expires_at = '2000-01-01 00:00:00' WHERE id = ?",
        (link_id,),
    )
    conn.commit()
    assert links.check(conn, token) is None
    assert links.claim_attempt(conn, token) is False
    assert links.consume(conn, token) is False
    latest = links.latest(conn)
    assert latest is not None and latest.state == "expired"


def test_new_link_revokes_unused_previous_as_replaced(conn: sqlite3.Connection) -> None:
    first_id, first = links.create_link(conn, sender_allowlist=ALLOW)
    second_id, second = links.create_link(conn, sender_allowlist=ALLOW)
    assert first_id != second_id
    assert links.check(conn, first) is None
    assert links.check(conn, second) is not None
    row = _row(conn, first_id)
    assert row[1] is not None and row[2] == "replaced"
    assert _row(conn, second_id)[1] is None
    # A used link is not touched by a later create.
    assert links.consume(conn, second) is True
    links.create_link(conn, sender_allowlist=ALLOW)
    assert _row(conn, second_id)[1] is None and _row(conn, second_id)[0] is not None


def test_revoke_outstanding_records_reason(conn: sqlite3.Connection) -> None:
    link_id, token = links.create_link(conn, sender_allowlist=ALLOW)
    assert links.revoke_outstanding(conn, reason="operator") == 1
    assert links.revoke_outstanding(conn, reason="operator") == 0
    assert links.check(conn, token) is None
    row = _row(conn, link_id)
    assert row[1] is not None and row[2] == "operator"
    latest = links.latest(conn)
    assert latest is not None and latest.state == "revoked" and latest.revoked_reason == "operator"
    with pytest.raises(ValueError):
        links.revoke_outstanding(conn, reason="because")
    for reason in ("operator", "replaced", "failed_passwords", "attempt_limit", "restore"):
        assert reason in links.REVOKE_REASONS


def test_claim_attempt_caps_at_max_attempts(conn: sqlite3.Connection) -> None:
    link_id, token = links.create_link(conn, sender_allowlist=ALLOW)
    for _ in range(links.MAX_ATTEMPTS):
        assert links.claim_attempt(conn, token) is True
    assert links.claim_attempt(conn, token) is False
    assert _row(conn, link_id)[3] == links.MAX_ATTEMPTS
    assert links.claim_attempt(conn, "unknown-token") is False


def test_parallel_claims_never_exceed_max_attempts(db_path: Path, conn: sqlite3.Connection) -> None:
    link_id, token = links.create_link(conn, sender_allowlist=ALLOW)
    n = 30
    barrier = threading.Barrier(n)
    results: list[bool] = []
    lock = threading.Lock()

    def worker() -> None:
        c = sqlite3.connect(db_path, timeout=30)
        try:
            barrier.wait(timeout=30)
            won = links.claim_attempt(c, token)
            with lock:
                results.append(won)
        finally:
            c.close()

    threads = [threading.Thread(target=worker) for _ in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=60)
    assert len(results) == n
    assert results.count(True) == links.MAX_ATTEMPTS
    assert _row(conn, link_id)[3] == links.MAX_ATTEMPTS


def test_password_rejections_revoke_at_limit(conn: sqlite3.Connection) -> None:
    link_id, token = links.create_link(conn, sender_allowlist=ALLOW)
    for i in range(links.MAX_FAILED_ATTEMPTS):
        assert links.claim_attempt(conn, token) is True
        revoked = links.end_failed_attempt(conn, token, password_rejected=True)
        assert revoked is (i == links.MAX_FAILED_ATTEMPTS - 1)
    row = _row(conn, link_id)
    assert row[1] is not None and row[2] == "failed_passwords"
    assert row[4] == links.MAX_FAILED_ATTEMPTS
    assert links.check(conn, token) is None
    assert links.claim_attempt(conn, token) is False


def test_non_password_failures_do_not_count_as_rejections(conn: sqlite3.Connection) -> None:
    link_id, token = links.create_link(conn, sender_allowlist=ALLOW)
    for _ in range(links.MAX_FAILED_ATTEMPTS + 2):
        assert links.claim_attempt(conn, token) is True
        assert links.end_failed_attempt(conn, token, password_rejected=False) is False
    row = _row(conn, link_id)
    assert row[1] is None and row[4] == 0
    assert links.end_failed_attempt(conn, "unknown-token", password_rejected=True) is False


def test_attempt_limit_revokes_on_last_failed_attempt(conn: sqlite3.Connection) -> None:
    link_id, token = links.create_link(conn, sender_allowlist=ALLOW)
    for i in range(links.MAX_ATTEMPTS):
        assert links.claim_attempt(conn, token) is True
        revoked = links.end_failed_attempt(conn, token, password_rejected=False)
        assert revoked is (i == links.MAX_ATTEMPTS - 1)
    row = _row(conn, link_id)
    assert row[1] is not None and row[2] == "attempt_limit"
    assert links.check(conn, token) is None


def test_spent_link_fails_check_but_last_claim_can_consume(conn: sqlite3.Connection) -> None:
    link_id, token = links.create_link(conn, sender_allowlist=ALLOW)
    for _ in range(links.MAX_ATTEMPTS):
        assert links.claim_attempt(conn, token) is True
    assert links.check(conn, token) is None  # no new page for a spent link
    assert links.claim_attempt(conn, token) is False
    assert links.consume(conn, token) is True  # the last claimed attempt still succeeds
    assert _row(conn, link_id)[0] is not None


def test_ttl_bounds(conn: sqlite3.Connection) -> None:
    for bad in (0, -1, links.MAX_TTL_HOURS + 1, True, 1.5, "24"):
        with pytest.raises(ValueError):
            links.create_link(conn, sender_allowlist=ALLOW, ttl_hours=bad)  # type: ignore[arg-type]
    assert conn.execute("SELECT COUNT(*) FROM gmail_credential_links").fetchone()[0] == 0
    link_id, _ = links.create_link(conn, sender_allowlist=ALLOW, ttl_hours=1)
    link = links.latest(conn)
    assert link is not None and link.id == link_id
    links.create_link(conn, sender_allowlist=ALLOW, ttl_hours=links.MAX_TTL_HOURS)
    hours = conn.execute(
        "SELECT (julianday(expires_at) - julianday(created_at)) * 24 "
        "FROM gmail_credential_links ORDER BY id DESC LIMIT 1"
    ).fetchone()[0]
    assert round(hours) == links.MAX_TTL_HOURS


def test_latest_none_when_empty(conn: sqlite3.Connection) -> None:
    assert links.latest(conn) is None


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (None, False),
        ("", False),
        ("0", False),
        ("no", False),
        ("1", True),
        ("true", True),
        ("TRUE", True),
        ("Yes", True),
        (" 1 ", True),
    ],
)
def test_http_override_values(monkeypatch: pytest.MonkeyPatch, value: str | None, expected: bool) -> None:
    assert links.ALLOW_HTTP_ENV == "FINDAJOB_GMAIL_LINK_ALLOW_HTTP"
    if value is None:
        monkeypatch.delenv(links.ALLOW_HTTP_ENV, raising=False)
    else:
        monkeypatch.setenv(links.ALLOW_HTTP_ENV, value)
    assert links.http_override_on() is expected
