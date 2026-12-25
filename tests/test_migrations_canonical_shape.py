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
_NH_SHAPES = ["pre_m5_stamped_1", "v13_live_after_hooks"]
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
    db = _seeded_shape(tmp_path, shape, PRE_M5_STAMP if shape == "pre_m5_stamped_1" else V13_STAMP)
    if shape == "v13_live_after_hooks":
        # control: the shape really holds the dangling reference before the upgrade
        assert [r[2] for r in _rows(db, "PRAGMA foreign_key_list(notes_history)")] != ["jobs"]
    _upgrade(db)
    conn = sqlite3.connect(str(db))
    try:
        assert [r[2] for r in conn.execute("PRAGMA foreign_key_list(notes_history)")] == ["jobs"]
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
        assert [r[2] for r in conn.execute("PRAGMA table_info(notes_history)") if r[1] == "job_id"] == ["TEXT"]
        # The repaired reference works with enforcement on, and ids are stored as text.
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("INSERT INTO notes_history (job_id, notes) VALUES ('job-seed-1', 'after')")
        assert conn.execute("SELECT DISTINCT typeof(job_id) FROM notes_history").fetchall() == [("text",)]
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


def test_notes_history_rows_preserved(tmp_path: Path) -> None:
    db = _seeded_shape(tmp_path, "v13_live_after_hooks", V13_STAMP)
    query = f"SELECT {_NH_COLS} FROM notes_history ORDER BY id"
    before = _rows(db, query)
    assert [r[0] for r in before] == [1, 2]  # control: seeded, id 3 deleted
    _upgrade(db)
    assert _rows(db, query) == before


def test_notes_history_sequence_preserved(tmp_path: Path) -> None:
    db = _seeded_shape(tmp_path, "v13_live_after_hooks", V13_STAMP)
    assert _rows(db, "SELECT seq FROM sqlite_sequence WHERE name='notes_history'") == [(3,)]  # control
    _upgrade(db)
    assert _rows(db, "SELECT seq FROM sqlite_sequence WHERE name='notes_history'") == [(3,)]
    conn = sqlite3.connect(str(db))
    try:
        cur = conn.execute("INSERT INTO notes_history (job_id, notes) VALUES ('job-seed-1', 'next')")
        assert cur.lastrowid == 4
    finally:
        conn.close()


# ── jobs (0017) ──────────────────────────────────────────────────────────

_JOBS_COLS = [
    "id", "fingerprint", "loose_fingerprint", "url", "title", "company", "location", "source",
    "raw_jd_text", "relevance_score", "interview_likelihood", "strengths_alignment",
    "industry_sector", "comp_estimate", "ai_notes", "score_status", "score_flag_reason",
    "remote_status", "known_contacts", "stage", "stage_updated", "status", "apply_flag",
    "reject_reason", "prep_folder_path", "fit_score", "probability_score", "user_notes",
    "created_at", "updated_at", "dupe_of", "synthetic", "speculative_briefing_folder",
    "company_tier", "scored_by", "llm_relevance_score", "shadow_adjustment", "shadow_evidence",
    "archived_at", "archive_batch", "jd_clean_md", "jd_clean_key",
    "other_locations", "posted_at",
]  # fmt: skip
_JOBS_SHAPES = [("pre_m5_stamped_1", PRE_M5_STAMP), ("v13_live_after_hooks", V13_STAMP)]


def _old_jobs_stage_check(db: Path) -> None:
    """Give ``db`` the ``jobs`` an instance held before #358: the stage CHECK lacks
    ``withdrawn_fallback``. Rows are carried over, ``company_tier``/``scored_by`` too."""
    conn = sqlite3.connect(str(db))
    try:
        create_sql = conn.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='jobs'").fetchone()[0]
        index_sqls = [
            r[0]
            for r in conn.execute(
                "SELECT sql FROM sqlite_master WHERE type='index' AND tbl_name='jobs' AND sql IS NOT NULL"
            )
        ]
        old_sql = create_sql.replace("'withdrawn', 'withdrawn_fallback'", "'withdrawn'")
        assert old_sql != create_sql
        old_sql = old_sql.replace("CREATE TABLE jobs (", "CREATE TABLE jobs_old (", 1)
        assert "jobs_old" in old_sql
        cols = ",".join(r[1] for r in conn.execute("PRAGMA table_info(jobs)"))
        conn.execute(old_sql)
        conn.execute(f"INSERT INTO jobs_old ({cols}) SELECT {cols} FROM jobs")
        conn.execute("DROP TABLE jobs")
        conn.execute("ALTER TABLE jobs_old RENAME TO jobs")
        for sql in index_sqls:
            conn.execute(sql)
        conn.commit()
    finally:
        conn.close()


@pytest.mark.parametrize(("shape", "stamp"), _JOBS_SHAPES)
def test_jobs_matches_fresh_raw(tmp_path: Path, fresh_db: Path, shape: str, stamp: int) -> None:
    db = _seeded_shape(tmp_path, shape, stamp)
    _upgrade(db)
    assert _raw_master(db, "jobs") == _raw_master(fresh_db, "jobs")


def test_jobs_old_stage_check_matches_fresh_raw(tmp_path: Path, fresh_db: Path) -> None:
    db = _seeded_shape(tmp_path, "v13_live_after_hooks", V13_STAMP)
    _old_jobs_stage_check(db)
    _upgrade(db)
    assert _raw_master(db, "jobs") == _raw_master(fresh_db, "jobs")
    conn = sqlite3.connect(str(db))
    try:
        conn.execute(
            "INSERT INTO jobs (id, fingerprint, url, title, company, source, stage) "
            "VALUES ('wf', 'fp-wf', 'https://example.test/wf', 'T', 'C', 'test', 'withdrawn_fallback')"
        )
    finally:
        conn.close()


@pytest.mark.parametrize(("shape", "stamp"), _JOBS_SHAPES)
def test_jobs_drift_columns_dropped(tmp_path: Path, shape: str, stamp: int) -> None:
    """Columns outside the canonical 40 go: ``gdrive_folder_url`` and ``network_depth``
    (brought back by old rebuilds), ``company_signal`` and ``feedback_version``."""
    db = _seeded_shape(tmp_path, shape, stamp)
    before = {r[1] for r in sqlite3.connect(str(db)).execute("PRAGMA table_info(jobs)")}
    assert {"gdrive_folder_url", "network_depth"} <= before  # control
    _upgrade(db)
    assert [r[1] for r in sqlite3.connect(str(db)).execute("PRAGMA table_info(jobs)")] == _JOBS_COLS


@pytest.mark.parametrize(("shape", "stamp"), _JOBS_SHAPES)
def test_jobs_rows_preserved(tmp_path: Path, shape: str, stamp: int) -> None:
    """Every canonical column that existed before the upgrade keeps its value."""
    db = _seeded_shape(tmp_path, shape, stamp)
    before_cols = [r[1] for r in sqlite3.connect(str(db)).execute("PRAGMA table_info(jobs)")]
    keep = [c for c in _JOBS_COLS if c in before_cols]
    query = f"SELECT {', '.join(keep)} FROM jobs ORDER BY id"
    before = _rows(db, query)
    assert len(before) == 1  # control: seeded
    _upgrade(db)
    assert _rows(db, query) == before


@pytest.mark.parametrize("old_check", [False, True], ids=["current_check", "old_check"])
def test_jobs_tier_and_scorer_preserved(tmp_path: Path, old_check: bool) -> None:
    """``company_tier`` and ``scored_by`` keep their values (the old hooks copied rows
    before re-adding those columns, so a rebuild reset them)."""
    db = _seeded_shape(tmp_path, "v13_live_after_hooks", V13_STAMP)
    if old_check:
        _old_jobs_stage_check(db)
    assert _rows(db, "SELECT company_tier, scored_by FROM jobs") == [("target", "model-x")]  # control
    _upgrade(db)
    assert _rows(db, "SELECT company_tier, scored_by FROM jobs") == [("target", "model-x")]


def test_jobs_rebuild_leaves_no_foreign_key_violation(tmp_path: Path) -> None:
    db = _seeded_shape(tmp_path, "v13_live_after_hooks", V13_STAMP)
    _upgrade(db)
    assert _rows(db, "PRAGMA foreign_key_check") == []
    assert (
        _rows(db, "SELECT name FROM sqlite_master WHERE name LIKE 'jobs_new%' OR name LIKE '\\_jobs\\_%' ESCAPE '\\'")
        == []
    )


def test_needs_info_rows_block_upgrade(tmp_path: Path) -> None:
    """A DB with a ``needs_info`` row (the pre-#498 CHECK allowed it) is refused before
    the jobs rebuild: version 16, the row intact, the old CHECK still in place."""
    db = _seeded_shape(tmp_path, "pre_m5_stamped_1", PRE_M5_STAMP)
    conn = sqlite3.connect(str(db))
    try:
        conn.execute("UPDATE jobs SET score_status='needs_info' WHERE id='job-seed-1'")
        conn.commit()
        with pytest.raises(RuntimeError, match=r"1 job.*needs_info.*before upgrading or restoring"):
            apply_pending(conn)
    finally:
        conn.close()
    assert _rows(db, "SELECT value FROM _meta WHERE key='schema_version'") == [("16",)]
    assert _rows(db, "SELECT id, score_status FROM jobs") == [("job-seed-1", "needs_info")]
    assert "'needs_info'" in _sql_of(db, "jobs")
    assert _rows(db, "SELECT name FROM sqlite_master WHERE name = 'jobs_new'") == []


def test_dry_run_refuses_needs_info_rows_like_the_real_run(tmp_path: Path) -> None:
    """A dry run reports the same refusal and changes nothing."""
    db = _seeded_shape(tmp_path, "pre_m5_stamped_1", PRE_M5_STAMP)
    conn = sqlite3.connect(str(db))
    try:
        conn.execute("UPDATE jobs SET score_status='needs_info' WHERE id='job-seed-1'")
        conn.commit()
        with pytest.raises(RuntimeError, match=r"1 job.*needs_info.*before upgrading or restoring"):
            apply_pending(conn, dry_run=True)
    finally:
        conn.close()
    assert _rows(db, "SELECT value FROM _meta WHERE key='schema_version'") == [("1",)]


def test_dry_run_on_a_clean_db_lists_the_jobs_rebuild(tmp_path: Path) -> None:
    db = _seeded_shape(tmp_path, "pre_m5_stamped_1", PRE_M5_STAMP)
    conn = sqlite3.connect(str(db))
    try:
        pending = apply_pending(conn, dry_run=True)
    finally:
        conn.close()
    assert any(p.version == 17 and p.skipped for p in pending)


def test_failed_jobs_rebuild_rolls_back(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A statement that fails after the rebuild's own statements leaves ``jobs``,
    its indexes and the version exactly as they were."""
    import findajob.db.migrate as migrate_mod

    db = _seeded_shape(tmp_path, "v13_live_after_hooks", V13_STAMP)
    jobs_before = _raw_master(db, "jobs")
    rows_before = _rows(db, "SELECT * FROM jobs")
    real = next(path for v, _, path in migrate_mod._list_migrations() if v == 17)
    bad = tmp_path / real.name
    bad.write_text(
        real.read_text(encoding="utf-8") + "\nINSERT INTO no_such_table_1176 VALUES (1);\n", encoding="utf-8"
    )
    monkeypatch.setattr(migrate_mod, "_list_migrations", lambda: [(17, "rebuild_jobs", bad)])
    conn = sqlite3.connect(str(db))
    try:
        with pytest.raises(sqlite3.Error):
            apply_pending(conn)
    finally:
        conn.close()
    assert _rows(db, "SELECT name FROM sqlite_master WHERE name = 'jobs_new'") == []
    assert _raw_master(db, "jobs") == jobs_before
    assert _rows(db, "SELECT * FROM jobs") == rows_before
    assert _rows(db, "SELECT value FROM _meta WHERE key='schema_version'") == [("13",)]


def test_restore_reports_needs_info_refusal_without_old_version_advice(tmp_path: Path) -> None:
    """The restore error for a runner refusal names the fix, not "pull a newer image"."""
    from findajob.web.restore import _run_schema_migration

    db = _seeded_shape(tmp_path, "pre_m5_stamped_1", PRE_M5_STAMP)
    conn = sqlite3.connect(str(db))
    conn.execute("UPDATE jobs SET score_status='needs_info' WHERE id='job-seed-1'")
    conn.commit()
    conn.close()
    error = _run_schema_migration(db)
    assert error is not None
    assert "needs_info" in error
    assert "Pull a newer image" not in error
