"""#1094: the ``rapidapi_quota`` store (load, save, open, begin_write, rows_for_key)."""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime
from pathlib import Path

import pytest

from findajob.fetchers.rapidapi_quota_store import (
    QuotaRow,
    begin_write,
    load_row,
    open_quota_db,
    rows_for_key,
    save_row,
)
from tests.conftest import init_test_db


def test_load_missing_row_returns_empty_row(tmp_path: Path) -> None:
    db = tmp_path / "p.db"
    init_test_db(db)
    conn = open_quota_db(db, 1.0)
    try:
        assert load_row(conn, "h.example", "fp") == QuotaRow("h.example", "fp")
    finally:
        conn.close()


def test_save_then_load_round_trips_every_field(tmp_path: Path) -> None:
    db = tmp_path / "p.db"
    init_test_db(db)
    row = QuotaRow(
        host="h.example",
        key_fp="fp",
        hdr_limit=150,
        hdr_remaining=42,
        hdr_reset_at=datetime(2027, 1, 3, 0, 0, 0, tzinfo=UTC),
        hdr_seen_at=datetime(2026, 12, 9, 10, 11, 12, tzinfo=UTC),
        last_success_at=datetime(2026, 12, 9, 10, 11, 13, tzinfo=UTC),
        period_started_at=datetime(2026, 12, 3, 0, 0, 0, tzinfo=UTC),
        period_end=datetime(2027, 1, 3, 0, 0, 0, tzinfo=UTC),
        period_count=17,
        period_refused=3,
        period_unfilled=5,
        paused_announced_at=datetime(2026, 12, 9, 11, 0, 0, tzinfo=UTC),
        warned_at=datetime(2026, 12, 9, 12, 0, 0, tzinfo=UTC),
        usage_logged_on="2026-12-09",
    )
    conn = open_quota_db(db, 1.0)
    try:
        save_row(conn, row)
        assert load_row(conn, "h.example", "fp") == row
        # A second save replaces the row rather than adding one.
        changed = QuotaRow("h.example", "fp", period_count=18)
        save_row(conn, changed)
        assert load_row(conn, "h.example", "fp") == changed
        assert conn.execute("SELECT COUNT(*) FROM rapidapi_quota").fetchone()[0] == 1
    finally:
        conn.close()


def test_open_refuses_missing_file(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        open_quota_db(tmp_path / "absent.db", 1.0)
    assert not (tmp_path / "absent.db").exists()


def test_begin_write_blocks_second_writer(tmp_path: Path) -> None:
    db = tmp_path / "p.db"
    init_test_db(db)
    a = open_quota_db(db, 1.0)
    b = open_quota_db(db, 0.05)
    try:
        begin_write(a)
        with pytest.raises(sqlite3.OperationalError):
            begin_write(b)
    finally:
        a.close()
        b.close()


def test_rows_for_key_filters_by_fingerprint(tmp_path: Path) -> None:
    db = tmp_path / "p.db"
    init_test_db(db)
    conn = open_quota_db(db, 1.0)
    try:
        save_row(conn, QuotaRow("a.example", "fp1", period_count=1))
        save_row(conn, QuotaRow("b.example", "fp1", period_count=2))
        save_row(conn, QuotaRow("a.example", "fp2", period_count=3))
        rows = rows_for_key(conn, "fp1")
        assert sorted(r.host for r in rows) == ["a.example", "b.example"]
        assert all(r.key_fp == "fp1" for r in rows)
    finally:
        conn.close()
