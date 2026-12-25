"""#1465 migration 0022: ``jobs`` gains ``archived_at`` and ``archive_batch``.

Both columns are nullable with no default. NULL means "not archived", so an existing
row keeps every value it had and needs no backfill.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

from findajob.db.migrate import apply_pending
from tests.fixtures._historical_schema_shapes import _apply_files_through

_NEW_COLS = ("archived_at", "archive_batch")
# Columns later migrations add (0024 #1512, 0035 #1637, 0036 #1135); apply_pending runs them after 0022.
_LATER_COLS = ("jd_clean_md", "jd_clean_key", "other_locations", "posted_at")


def _info(conn: sqlite3.Connection) -> dict[str, tuple]:
    return {r[1]: r for r in conn.execute("PRAGMA table_info(jobs)")}


def test_0021_database_lacks_the_columns(tmp_path: Path) -> None:
    """Control: the columns 0022 adds really are absent before it, so the tests below are not vacuous."""
    conn = sqlite3.connect(str(tmp_path / "pre0022.db"))
    try:
        _apply_files_through(conn, 21)
        info = _info(conn)
        for col in _NEW_COLS:
            assert col not in info
    finally:
        conn.close()


def test_existing_row_survives_with_both_columns_null(tmp_path: Path) -> None:
    conn = sqlite3.connect(str(tmp_path / "pre0022.db"))
    try:
        _apply_files_through(conn, 21)
        conn.execute(
            "INSERT INTO jobs (id, fingerprint, url, title, company, source, stage, relevance_score, user_notes) "
            "VALUES ('j1', 'fp-1', 'https://example.test/1', 'Title One', 'Co One', 'test', 'scored', 8, 'a note')"
        )
        conn.commit()
        before_cols = [c for c in _info(conn)]
        before = conn.execute(f"SELECT {', '.join(before_cols)} FROM jobs").fetchall()

        apply_pending(conn)

        info = _info(conn)
        for col in _NEW_COLS:
            assert col in info
        assert [c for c in info if c not in _NEW_COLS + _LATER_COLS] == before_cols
        after = conn.execute(f"SELECT {', '.join(before_cols)} FROM jobs").fetchall()
        assert after == before
        assert conn.execute("SELECT archived_at, archive_batch FROM jobs WHERE id='j1'").fetchone() == (None, None)
    finally:
        conn.close()


def test_fresh_database_has_nullable_columns_without_default(tmp_path: Path) -> None:
    conn = sqlite3.connect(str(tmp_path / "fresh.db"))
    try:
        apply_pending(conn)
        info = _info(conn)
        for col in _NEW_COLS:
            _cid, _name, ctype, notnull, default, _pk = info[col]
            assert ctype == "TEXT"
            assert notnull == 0
            assert default is None
    finally:
        conn.close()


def test_schema_version_is_at_least_22(tmp_path: Path) -> None:
    conn = sqlite3.connect(str(tmp_path / "fresh.db"))
    try:
        apply_pending(conn)
        assert int(conn.execute("SELECT value FROM _meta WHERE key='schema_version'").fetchone()[0]) >= 22
    finally:
        conn.close()
