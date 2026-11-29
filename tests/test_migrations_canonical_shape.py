"""#1176 — every historical database shape reaches the canonical schema.

The shapes live in ``tests/fixtures/_historical_schema_shapes.py``. Each table
that a rebuild migration (0014 onward) owns adds its own convergence, row,
sequence and foreign-key tests to this file, in the commit that adds the
migration.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from tests.fixtures._historical_schema_shapes import (
    PRE_M5_STAMP,
    SHAPE_NAMES,
    V13_STAMP,
    build_shape,
    seed_rows,
)


def _sql_of(db_path: Path, table: str) -> str:
    conn = sqlite3.connect(str(db_path))
    try:
        row = conn.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone()
    finally:
        conn.close()
    assert row is not None, f"no table {table} in {db_path.name}"
    return row[0]


@pytest.mark.parametrize("shape", SHAPE_NAMES)
def test_shapes_build_as_described(tmp_path: Path, shape: str) -> None:
    """Each shape has the property it exists to reproduce, so a convergence
    test against it is not vacuous."""
    db = tmp_path / f"{shape}.db"
    build_shape(db, shape)
    conn = sqlite3.connect(str(db))
    try:
        version = int(conn.execute("SELECT value FROM _meta WHERE key='schema_version'").fetchone()[0])
        jobs_cols = {r[1] for r in conn.execute("PRAGMA table_info(jobs)")}
    finally:
        conn.close()
    jobs_sql = _sql_of(db, "jobs")

    if shape == "fresh":
        assert "briefing_ready" in jobs_sql
        assert "gdrive_folder_url" not in jobs_cols
    elif shape == "pre_m5_stamped_1":
        assert version == 1
        assert "briefing_ready" not in jobs_sql
        assert "withdrawn_fallback" not in jobs_sql
        assert "'needs_info'" in jobs_sql
        assert {"company_signal", "feedback_version", "gdrive_folder_url", "network_depth"} <= jobs_cols
    else:
        assert shape == "v13_live_after_hooks"
        assert version == 13
        # Rename-first rebuild left notes_history naming the dropped alias.
        assert "_jobs" in _sql_of(db, "notes_history")
        assert {"gdrive_folder_url", "network_depth"} <= jobs_cols
        assert "briefing_ready" in jobs_sql


@pytest.mark.parametrize(
    ("shape", "stamp", "counts"),
    [
        ("pre_m5_stamped_1", PRE_M5_STAMP, {"jobs": 1}),
        (
            "v13_live_after_hooks",
            V13_STAMP,
            {"jobs": 1, "background_tasks": 2, "notes_history": 2, "view_prefs": 1},
        ),
    ],
)
def test_seed_rows_fits_the_stamp(tmp_path: Path, shape: str, stamp: int, counts: dict[str, int]) -> None:
    """The seeder inserts only into tables and columns that exist at the stamp,
    and leaves a deleted last id so each AUTOINCREMENT counter is ahead of max(id)."""
    db = tmp_path / f"{shape}.db"
    build_shape(db, shape)
    conn = sqlite3.connect(str(db))
    try:
        seed_rows(conn, stamp)
        for table, n in counts.items():
            assert conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == n, table
        seqs = dict(conn.execute("SELECT name, seq FROM sqlite_sequence").fetchall())
    finally:
        conn.close()
    if shape == "v13_live_after_hooks":
        assert seqs["background_tasks"] == 3
        assert seqs["notes_history"] == 3
