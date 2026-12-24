"""#1485 migration 0033: two columns on ``posting_checks`` for a job that was posted again."""

from __future__ import annotations

import sqlite3
from pathlib import Path

from findajob.db.migrate import apply_pending
from tests.fixtures._historical_schema_shapes import _apply_files_through


def test_0033_adds_the_columns_and_keeps_the_rows(tmp_path: Path) -> None:
    conn = sqlite3.connect(str(tmp_path / "pre0033.db"))
    try:
        _apply_files_through(conn, 32)
        conn.execute(
            "INSERT INTO posting_checks (job_id, board, first_seen_at, last_seen_at) VALUES ('a', 'b', 'x', 'x')"
        )
        conn.commit()

        apply_pending(conn)

        row = conn.execute("SELECT job_id, posted_again_at, text_is_older FROM posting_checks").fetchone()
        assert row == ("a", None, 0)
    finally:
        conn.close()
