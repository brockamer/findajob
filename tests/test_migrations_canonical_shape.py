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

from findajob.db.migrate import apply_pending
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


# ── helpers shared by the per-table tests ────────────────────────────────

_RAW_MASTER = "SELECT type, name, tbl_name, sql FROM sqlite_master WHERE tbl_name = ? ORDER BY type, name"


def _raw_master(db_path: Path, table: str) -> list[tuple]:
    """Every sqlite_master row for ``table`` (indexes and autoindexes included), raw text."""
    conn = sqlite3.connect(str(db_path))
    try:
        return conn.execute(_RAW_MASTER, (table,)).fetchall()
    finally:
        conn.close()


@pytest.fixture(scope="module")
def fresh_db(tmp_path_factory: pytest.TempPathFactory) -> Path:
    db = tmp_path_factory.mktemp("fresh") / "fresh.db"
    build_shape(db, "fresh")
    return db


def _upgrade(db: Path) -> None:
    conn = sqlite3.connect(str(db))
    try:
        apply_pending(conn)
    finally:
        conn.close()


def _seeded_shape(tmp_path: Path, shape: str, stamp: int) -> Path:
    db = tmp_path / f"{shape}.db"
    build_shape(db, shape)
    conn = sqlite3.connect(str(db))
    try:
        seed_rows(conn, stamp)
    finally:
        conn.close()
    return db


def _rows(db: Path, query: str) -> list[tuple]:
    conn = sqlite3.connect(str(db))
    try:
        return conn.execute(query).fetchall()
    finally:
        conn.close()


# Shapes whose ``background_tasks`` is built by this tree's 0002. ``old_check``
# below adds the table as an old instance held it.
_BG_COLS = "id, job_id, kind, started_at, finished_at, status, error_message, pid"


def _old_background_tasks(db: Path) -> None:
    """Give ``db`` the ``background_tasks`` an instance held before #879/#873: the
    kind list lacks ``podcast``, ``study_guide`` and ``flashcards``. Rows and the
    AUTOINCREMENT counter are carried over, so the table still shows its delete gap."""
    conn = sqlite3.connect(str(db))
    try:
        seq = conn.execute("SELECT seq FROM sqlite_sequence WHERE name='background_tasks'").fetchone()[0]
        conn.executescript(
            f"""
            CREATE TABLE bg_old (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                job_id TEXT NOT NULL,
                kind TEXT NOT NULL CHECK(kind IN ('prep', 'prep_phase_b', 'interview_prep', 'speculative_research')),
                started_at TEXT NOT NULL DEFAULT (datetime('now')),
                finished_at TEXT,
                status TEXT NOT NULL DEFAULT 'running' CHECK(status IN ('running', 'succeeded', 'failed')),
                error_message TEXT,
                pid INTEGER
            );
            INSERT INTO bg_old ({_BG_COLS}) SELECT {_BG_COLS} FROM background_tasks;
            DROP TABLE background_tasks;
            ALTER TABLE bg_old RENAME TO background_tasks;
            CREATE INDEX idx_background_tasks_job_id ON background_tasks(job_id);
            CREATE INDEX idx_background_tasks_status_kind ON background_tasks(status, kind);
            UPDATE sqlite_sequence SET seq = {seq} WHERE name = 'background_tasks';
            """
        )
        conn.commit()
    finally:
        conn.close()


# ── background_tasks (0014) ──────────────────────────────────────────────


@pytest.mark.parametrize("shape", ["pre_m5_stamped_1", "v13_live_after_hooks"])
def test_background_tasks_matches_fresh_raw(tmp_path: Path, fresh_db: Path, shape: str) -> None:
    db = tmp_path / f"{shape}.db"
    build_shape(db, shape)
    _upgrade(db)
    assert _raw_master(db, "background_tasks") == _raw_master(fresh_db, "background_tasks")


def test_background_tasks_old_check_matches_fresh_raw(tmp_path: Path, fresh_db: Path) -> None:
    """An instance with the old kind list ends with exactly the fresh text and accepts the new kinds."""
    db = _seeded_shape(tmp_path, "v13_live_after_hooks", V13_STAMP)
    _old_background_tasks(db)
    _upgrade(db)
    assert _raw_master(db, "background_tasks") == _raw_master(fresh_db, "background_tasks")
    conn = sqlite3.connect(str(db))
    try:
        for kind in ("podcast", "study_guide", "flashcards"):
            conn.execute("INSERT INTO background_tasks (job_id, kind) VALUES ('probe', ?)", (kind,))
    finally:
        conn.close()


@pytest.mark.parametrize("old_check", [False, True], ids=["current_check", "old_check"])
def test_background_tasks_rows_preserved(tmp_path: Path, old_check: bool) -> None:
    db = _seeded_shape(tmp_path, "v13_live_after_hooks", V13_STAMP)
    if old_check:
        _old_background_tasks(db)
    query = f"SELECT {_BG_COLS} FROM background_tasks ORDER BY id"
    before = _rows(db, query)
    assert [r[0] for r in before] == [1, 2]  # control: seeded, id 3 deleted
    _upgrade(db)
    assert _rows(db, query) == before


@pytest.mark.parametrize("old_check", [False, True], ids=["current_check", "old_check"])
def test_background_tasks_sequence_preserved(tmp_path: Path, old_check: bool) -> None:
    """The AUTOINCREMENT counter survives the rebuild: after ids 1-3 and a delete of
    3, the next insert gets id 4, not 3 (the old hooks reset it to max(id))."""
    db = _seeded_shape(tmp_path, "v13_live_after_hooks", V13_STAMP)
    if old_check:
        _old_background_tasks(db)
    assert _rows(db, "SELECT seq FROM sqlite_sequence WHERE name='background_tasks'") == [(3,)]  # control
    _upgrade(db)
    assert _rows(db, "SELECT seq FROM sqlite_sequence WHERE name='background_tasks'") == [(3,)]
    conn = sqlite3.connect(str(db))
    try:
        cur = conn.execute("INSERT INTO background_tasks (job_id, kind) VALUES ('next', 'prep')")
        assert cur.lastrowid == 4
    finally:
        conn.close()


# ── view_prefs (0015) ────────────────────────────────────────────────────

_VP_COLS = "tab, query_string, updated_at, cols_ordered"


def _old_view_prefs(db: Path) -> None:
    """Give ``db`` the ``view_prefs`` an instance held before #358: no ``fallback`` tab."""
    conn = sqlite3.connect(str(db))
    try:
        conn.executescript(
            f"""
            CREATE TABLE vp_old (
                tab TEXT PRIMARY KEY CHECK (tab IN (
                    'dashboard','applied','review','waitlist',
                    'rejected','not_selected','archive'
                )),
                query_string TEXT NOT NULL,
                updated_at TEXT NOT NULL DEFAULT (datetime('now')),
                cols_ordered INTEGER NOT NULL DEFAULT 0
            );
            INSERT INTO vp_old ({_VP_COLS}) SELECT {_VP_COLS} FROM view_prefs;
            DROP TABLE view_prefs;
            ALTER TABLE vp_old RENAME TO view_prefs;
            """
        )
        conn.commit()
    finally:
        conn.close()


@pytest.mark.parametrize("shape", ["pre_m5_stamped_1", "v13_live_after_hooks"])
def test_view_prefs_matches_fresh_raw(tmp_path: Path, fresh_db: Path, shape: str) -> None:
    db = tmp_path / f"{shape}.db"
    build_shape(db, shape)
    _upgrade(db)
    assert _raw_master(db, "view_prefs") == _raw_master(fresh_db, "view_prefs")


def test_view_prefs_old_check_matches_fresh_raw(tmp_path: Path, fresh_db: Path) -> None:
    db = _seeded_shape(tmp_path, "v13_live_after_hooks", V13_STAMP)
    _old_view_prefs(db)
    _upgrade(db)
    assert _raw_master(db, "view_prefs") == _raw_master(fresh_db, "view_prefs")
    conn = sqlite3.connect(str(db))
    try:
        conn.execute("INSERT INTO view_prefs (tab, query_string) VALUES ('fallback', 'sort=title')")
    finally:
        conn.close()


@pytest.mark.parametrize("old_check", [False, True], ids=["current_check", "old_check"])
def test_view_prefs_rows_preserved(tmp_path: Path, old_check: bool) -> None:
    """Every column survives, ``cols_ordered`` included (the old hook reset it to 0)."""
    db = _seeded_shape(tmp_path, "v13_live_after_hooks", V13_STAMP)
    if old_check:
        _old_view_prefs(db)
    query = f"SELECT {_VP_COLS} FROM view_prefs ORDER BY tab"
    before = _rows(db, query)
    assert [(r[0], r[3]) for r in before] == [("applied", 1)]  # control: seeded with cols_ordered=1
    _upgrade(db)
    assert _rows(db, query) == before


# ── notes_history (0016) ─────────────────────────────────────────────────
#
# ``pre_m5_stamped_1`` is left out until the jobs rebuild lands: the legacy jobs
# hooks still run after the apply pass on that shape, and their rename-first
# rebuild re-points ``notes_history``'s foreign key at a dropped alias.

_NH_SHAPES = ["v13_live_after_hooks"]
_NH_COLS = "id, job_id, notes, updated_at, author"


@pytest.mark.parametrize("shape", _NH_SHAPES)
def test_notes_history_matches_fresh_raw(tmp_path: Path, fresh_db: Path, shape: str) -> None:
    db = tmp_path / f"{shape}.db"
    build_shape(db, shape)
    _upgrade(db)
    assert _raw_master(db, "notes_history") == _raw_master(fresh_db, "notes_history")


@pytest.mark.parametrize("shape", _NH_SHAPES)
def test_notes_history_fk_targets_jobs(tmp_path: Path, shape: str) -> None:
    """The reference names ``jobs`` (the old hooks left it naming a dropped alias),
    nothing is orphaned by the rebuild, and every job_id is stored as text."""
    db = _seeded_shape(tmp_path, shape, V13_STAMP)
    # control: the shape really holds the dangling reference before the upgrade
    assert [r[2] for r in _rows(db, "PRAGMA foreign_key_list(notes_history)")] != ["jobs"]
    _upgrade(db)
    conn = sqlite3.connect(str(db))
    try:
        assert [r[2] for r in conn.execute("PRAGMA foreign_key_list(notes_history)")] == ["jobs"]
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
        assert conn.execute("SELECT DISTINCT typeof(job_id) FROM notes_history").fetchall() == [("text",)]
        assert [r[2] for r in conn.execute("PRAGMA table_info(notes_history)") if r[1] == "job_id"] == ["TEXT"]
        # The repaired reference works with enforcement on.
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("INSERT INTO notes_history (job_id, notes) VALUES ('job-seed-1', 'after')")
    finally:
        conn.close()


def test_integer_job_id_cast_to_text(tmp_path: Path) -> None:
    """A numeric-looking id was coerced to INTEGER by the old column's affinity;
    the rebuild stores it as TEXT."""
    db = _seeded_shape(tmp_path, "v13_live_after_hooks", V13_STAMP)
    conn = sqlite3.connect(str(db))
    try:
        conn.execute("INSERT INTO notes_history (job_id, notes) VALUES (123, 'numeric id')")
        conn.commit()
        assert conn.execute("SELECT typeof(job_id) FROM notes_history WHERE notes='numeric id'").fetchone() == (
            "integer",
        )  # control
    finally:
        conn.close()
    _upgrade(db)
    assert _rows(db, "SELECT typeof(job_id), job_id FROM notes_history WHERE notes='numeric id'") == [("text", "123")]


@pytest.mark.parametrize("shape", _NH_SHAPES)
def test_notes_history_rows_preserved(tmp_path: Path, shape: str) -> None:
    db = _seeded_shape(tmp_path, shape, V13_STAMP)
    query = f"SELECT {_NH_COLS} FROM notes_history ORDER BY id"
    before = _rows(db, query)
    assert [r[0] for r in before] == [1, 2]  # control: seeded, id 3 deleted
    _upgrade(db)
    assert _rows(db, query) == before


@pytest.mark.parametrize("shape", _NH_SHAPES)
def test_notes_history_sequence_preserved(tmp_path: Path, shape: str) -> None:
    db = _seeded_shape(tmp_path, shape, V13_STAMP)
    assert _rows(db, "SELECT seq FROM sqlite_sequence WHERE name='notes_history'") == [(3,)]  # control
    _upgrade(db)
    assert _rows(db, "SELECT seq FROM sqlite_sequence WHERE name='notes_history'") == [(3,)]
    conn = sqlite3.connect(str(db))
    try:
        cur = conn.execute("INSERT INTO notes_history (job_id, notes) VALUES ('job-seed-1', 'next')")
        assert cur.lastrowid == 4
    finally:
        conn.close()
