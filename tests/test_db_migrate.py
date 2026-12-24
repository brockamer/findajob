"""#552 — Tests for ``findajob.db.migrate.apply_pending``.

Verification approach (per advisor): assertions against observable
schema state (``_meta.schema_version`` + ``PRAGMA table_info``), not
against the runner's internal code shape. Mutation testing for a
behavior-change PR like this maps imperfectly onto "drop a flag, expect
a specific test failure" — instead each test snapshots the DB before
and after a runner call and asserts the expected delta.

Four scenarios:

1. **Fresh DB** — empty file. Runner stamps version=1 and runs
   ``0001_initial.sql``. Result: ``_meta.schema_version=1``,
   ``PRAGMA table_info(jobs)`` matches the schema.
2. **Already-at-1** — second run is a no-op. Idempotency.
3. **Legacy v0.10 fixture** — heuristic detects drift, runs the
   procedural backfill, stamps version=1. Result: schema matches
   fresh-baseline introspection.
4. **dry_run=True** — no DDL, no version row written.
"""

from __future__ import annotations

import ast
import sqlite3
from pathlib import Path

import pytest

from findajob.db.migrate import (
    MIGRATIONS_DIR,
    _list_migrations,
    apply_pending,
)
from tests.fixtures._legacy_v0_10_setup import write_v0_10_0_db

# Computed dynamically so future migrations don't require test edits —
# every new ``000N_*.sql`` lands cleanly without churning these tests.
HEAD_VERSION: int = max(version for version, _, _ in _list_migrations())


def _table_info(conn: sqlite3.Connection, table: str) -> list[tuple]:
    return list(conn.execute(f"PRAGMA table_info({table})").fetchall())


def _has_table(conn: sqlite3.Connection, name: str) -> bool:
    row = conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone()
    return row is not None


def _read_version(conn: sqlite3.Connection) -> int | None:
    row = conn.execute("SELECT value FROM _meta WHERE key='schema_version'").fetchone()
    return int(row[0]) if row is not None else None


def test_fresh_db_runs_initial_migration(tmp_path: Path) -> None:
    """A fresh DB picks up the head version and gets every table from
    every numbered migration."""
    db = tmp_path / "fresh.db"
    conn = sqlite3.connect(str(db))
    try:
        applied = apply_pending(conn)
    finally:
        conn.close()

    # Every numbered migration runs against a fresh DB.
    assert len(applied) == HEAD_VERSION
    assert applied[0].version == 1
    assert applied[0].name == "initial"
    assert applied[0].skipped is False
    # Last applied is the head migration.
    assert applied[-1].version == HEAD_VERSION

    conn = sqlite3.connect(str(db))
    try:
        assert _read_version(conn) == HEAD_VERSION
        for tbl in [
            "jobs",
            "audit_log",
            "cost_log",
            "feedback_log",
            "duplicate_groups",
            "speculative_requests",
            "onboarding_sessions",
            "notifications",
        ]:
            assert _has_table(conn, tbl), f"expected {tbl} after 0001_initial.sql"
        # Spot-check a few schema details that the M4 work depended on.
        jobs_cols = {row[1] for row in _table_info(conn, "jobs")}
        assert "loose_fingerprint" in jobs_cols
        assert "synthetic" in jobs_cols
        assert "speculative_briefing_folder" in jobs_cols
        sess_cols = {row[1] for row in _table_info(conn, "onboarding_sessions")}
        assert "user_openrouter_key" in sess_cols
        assert "user_rapidapi_key" in sess_cols
        assert "tester_openrouter_key" not in sess_cols
        assert "tester_rapidapi_key" not in sess_cols
        assert "cumulative_cost_usd" in sess_cols
        # #964 — network_depth dropped by 0010; sibling known_contacts retained.
        jobs_cols = {row[1] for row in _table_info(conn, "jobs")}
        assert "network_depth" not in jobs_cols
        assert "known_contacts" in jobs_cols
        # #1058 — recall_audit dropped by 0012; its 0007 sibling
        # config_changes and the jobs.scored_by / company_tier columns stay.
        assert not _has_table(conn, "recall_audit")
        assert _has_table(conn, "config_changes")
        assert {"scored_by", "company_tier"} <= jobs_cols
    finally:
        conn.close()


def test_0012_drops_recall_audit_on_existing_stack(tmp_path: Path) -> None:
    """#1058 — a stack at schema version 11 that still holds ``recall_audit``
    (with rows) loses the table on the next boot. ``config_changes`` rows —
    the filter-proposals audit log — survive untouched."""
    db = tmp_path / "at_0011.db"
    conn = sqlite3.connect(str(db))
    try:
        apply_pending(conn)
        # Rebuild the pre-0012 state: the 0007 table + index, one audit row,
        # one config_changes row, version stamped at 11. Later migrations'
        # changes are undone too, since a version-11 stack lacks them (0013).
        conn.executescript(
            """
            DROP TABLE gmail_credential_links;
            DROP TABLE rapidapi_quota;
            DROP TABLE linkedin_company_waits;
            DROP TABLE dead_boards;
            DROP TABLE title_rule_checks;
            DROP TABLE title_rule_decisions;
            DROP TRIGGER prep_queue_leave;
            DROP TABLE prep_queue;
            DROP TABLE posting_checks;
            ALTER TABLE view_prefs DROP COLUMN cols_ordered;
            CREATE TABLE recall_audit (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                job_id TEXT NOT NULL,
                audited_at TEXT DEFAULT (datetime('now')),
                original_score INTEGER,
                original_scored_by TEXT,
                auditor_model TEXT NOT NULL,
                audited_score INTEGER,
                upgraded INTEGER DEFAULT 0,
                audit_notes TEXT
            );
            CREATE INDEX idx_recall_audit_time ON recall_audit (audited_at);
            INSERT INTO recall_audit (job_id, auditor_model, audited_score) VALUES ('fp-1', 'm', 7);
            INSERT INTO config_changes (lever, changed_by) VALUES ('prefilter_rules', 'auto_tuner');
            UPDATE _meta SET value = '11' WHERE key = 'schema_version';
            """
        )
        conn.commit()
    finally:
        conn.close()

    conn = sqlite3.connect(str(db))
    try:
        applied = apply_pending(conn)
    finally:
        conn.close()

    assert [(m.version, m.name) for m in applied if not m.skipped][0] == (12, "drop_recall_audit")

    conn = sqlite3.connect(str(db))
    try:
        assert _read_version(conn) == HEAD_VERSION
        assert not _has_table(conn, "recall_audit")
        idx = conn.execute("SELECT name FROM sqlite_master WHERE name = 'idx_recall_audit_time'").fetchone()
        assert idx is None
        rows = conn.execute("SELECT lever, changed_by FROM config_changes").fetchall()
        assert rows == [("prefilter_rules", "auto_tuner")]
    finally:
        conn.close()


def test_idempotent_second_run_is_noop(tmp_path: Path) -> None:
    """A second ``apply_pending`` against an already-migrated DB does no work."""
    db = tmp_path / "idem.db"
    conn = sqlite3.connect(str(db))
    try:
        apply_pending(conn)
    finally:
        conn.close()

    conn = sqlite3.connect(str(db))
    try:
        applied = apply_pending(conn)
        assert applied == []
        assert _read_version(conn) == HEAD_VERSION
    finally:
        conn.close()


def test_failing_migration_leaves_nothing_applied(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Per-migration atomicity (#954): a migration whose second statement
    fails must leave *none* of its statements applied and must not advance
    ``schema_version``.

    Regresses the ``executescript`` footgun — it issues an implicit COMMIT
    before running, so the hand-rolled ``conn.execute("BEGIN")`` was
    committed away and the ``except: rollback()`` could not undo a
    statement that had already run in autocommit.
    """
    db = tmp_path / "atomic.db"
    conn = sqlite3.connect(str(db))
    try:
        apply_pending(conn)  # bring the DB to HEAD_VERSION first
    finally:
        conn.close()

    # First statement is valid (creates a canary table); second is
    # malformed, so the migration must fail partway through.
    bad_sql = tmp_path / f"{HEAD_VERSION + 1:04d}_canary.sql"
    bad_sql.write_text(
        "CREATE TABLE canary_954 (id INTEGER);\nINSERT INTO no_such_table_954 VALUES (1);\n",
        encoding="utf-8",
    )

    import findajob.db.migrate as migrate_mod

    monkeypatch.setattr(
        migrate_mod,
        "_list_migrations",
        lambda: [(HEAD_VERSION + 1, "canary", bad_sql)],
    )

    conn = sqlite3.connect(str(db))
    try:
        with pytest.raises(sqlite3.Error):
            apply_pending(conn)
    finally:
        conn.close()

    conn = sqlite3.connect(str(db))
    try:
        assert not _has_table(conn, "canary_954"), (
            "migration's first statement leaked despite the second failing — "
            "executescript committed it away from the BEGIN guard (#954)"
        )
        assert _read_version(conn) == HEAD_VERSION, "schema_version must not advance when a migration fails mid-apply"
    finally:
        conn.close()


def test_legacy_v0_10_bridges_to_equilibrium(tmp_path: Path) -> None:
    """v0.10 fixture has missing columns + missing tables + cost_calibration
    + tester_google_key. The runner's heuristic detects drift, runs the
    procedural backfill (fixes column drift on existing tables), then
    returns 0 so the apply pass runs 0001_initial.sql — its
    ``CREATE TABLE IF NOT EXISTS`` clauses fill in missing tables like
    ``notifications`` without disturbing what the bridge aligned."""
    db = tmp_path / "legacy.db"
    write_v0_10_0_db(db)

    conn = sqlite3.connect(str(db))
    try:
        applied = apply_pending(conn)
    finally:
        conn.close()

    # Bridge ran (column drift fixed), then every numbered migration
    # ran in order from 0 → HEAD_VERSION. The 0001 IF-NOT-EXISTS
    # creates filled in missing tables; subsequent migrations stack
    # additively.
    assert len(applied) == HEAD_VERSION
    assert applied[0].version == 1

    conn = sqlite3.connect(str(db))
    try:
        assert _read_version(conn) == HEAD_VERSION
        # Cost calibration table dropped.
        assert not _has_table(conn, "cost_calibration")
        # Notifications table is part of equilibrium — the bridge does NOT
        # create it; that's what 0001_initial.sql is for. v0.10 fixture
        # already includes the post-init shape because init_db.py was
        # historically the entry point. The runner is a no-op here.
        # Onboarding columns added.
        sess_cols = {row[1] for row in _table_info(conn, "onboarding_sessions")}
        assert "user_openrouter_key" in sess_cols
        assert "user_rapidapi_key" in sess_cols
        assert "tester_openrouter_key" not in sess_cols
        assert "tester_rapidapi_key" not in sess_cols
        assert "cumulative_cost_usd" in sess_cols
        # #964 — network_depth dropped by 0010; sibling known_contacts retained.
        jobs_cols = {row[1] for row in _table_info(conn, "jobs")}
        assert "network_depth" not in jobs_cols
        assert "known_contacts" in jobs_cols
        assert "tester_google_key" not in sess_cols
        # Jobs columns added.
        jobs_cols = {row[1] for row in _table_info(conn, "jobs")}
        assert "loose_fingerprint" in jobs_cols
        assert "synthetic" in jobs_cols
        assert "speculative_briefing_folder" in jobs_cols
    finally:
        conn.close()


def test_dry_run_does_not_mutate(tmp_path: Path) -> None:
    """``dry_run=True`` reports what would happen but writes nothing."""
    db = tmp_path / "dry.db"
    conn = sqlite3.connect(str(db))
    try:
        applied = apply_pending(conn, dry_run=True)
    finally:
        conn.close()

    # Reports every would-be migration as skipped.
    assert len(applied) == HEAD_VERSION
    assert applied[0].version == 1
    assert all(m.skipped for m in applied)

    # No state written: _meta wasn't created (we don't ensure it under
    # dry_run), no tables created.
    conn = sqlite3.connect(str(db))
    try:
        assert not _has_table(conn, "jobs")
        assert not _has_table(conn, "_meta")
    finally:
        conn.close()


def test_migrations_dir_lives_inside_package() -> None:
    """The runner reads migrations from inside the installed
    ``findajob`` package (``src/findajob/migrations/``), not from a
    user-config BASE. This test asserts the path resolves to a real
    directory containing 0001_initial.sql."""
    assert MIGRATIONS_DIR.is_dir(), f"expected {MIGRATIONS_DIR} to exist"
    assert (MIGRATIONS_DIR / "0001_initial.sql").is_file()


def test_init_db_script_uses_runner(tmp_path: Path) -> None:
    """End-to-end: invoking ``scripts/init_db.py`` against a fresh path
    produces a migrated DB. Mirrors what ``ops/entrypoint.sh`` does at
    every container start."""
    import subprocess
    import sys

    db = tmp_path / "via_script.db"
    repo_root = Path(__file__).resolve().parent.parent
    init_db = repo_root / "scripts" / "init_db.py"

    result = subprocess.run(
        [sys.executable, str(init_db), str(db)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, f"init_db.py failed: {result.stderr}"

    conn = sqlite3.connect(str(db))
    try:
        assert _read_version(conn) == HEAD_VERSION
        assert _has_table(conn, "jobs")
    finally:
        conn.close()


def test_corrupt_meta_treated_as_missing(tmp_path: Path) -> None:
    """If ``_meta.schema_version`` exists but is non-numeric, the runner
    re-runs the heuristic. Catches a corrupted-row scenario without
    crashing."""
    db = tmp_path / "corrupt.db"
    conn = sqlite3.connect(str(db))
    try:
        conn.execute("CREATE TABLE _meta (key TEXT PRIMARY KEY, value TEXT)")
        conn.execute("INSERT INTO _meta VALUES ('schema_version', 'not-a-number')")
        conn.commit()
    finally:
        conn.close()

    conn = sqlite3.connect(str(db))
    try:
        applied = apply_pending(conn)
        # Heuristic fires (no jobs table → version=0), then every
        # numbered migration runs in sequence.
        assert len(applied) == HEAD_VERSION
        assert _read_version(conn) == HEAD_VERSION
    finally:
        conn.close()


@pytest.mark.parametrize(
    "filename,should_match",
    [
        ("0001_initial.sql", True),
        ("0042_add_thing.sql", True),
        ("9999_z.sql", True),
        ("README.md", False),
        ("0001.sql", False),  # no slug
        ("0001-initial.sql", False),  # hyphen, not underscore
        ("001_short.sql", False),  # 3 digits, not 4
        ("0001_Mixed_Case.sql", False),  # uppercase in slug
    ],
)
def test_migration_filename_pattern(filename: str, should_match: bool) -> None:
    """File-discovery regex: enforce ``NNNN_lowercase_slug.sql``."""
    from findajob.db.migrate import _FILENAME_RE

    matched = _FILENAME_RE.match(filename) is not None
    assert matched is should_match, f"{filename}: expected match={should_match}, got {matched}"


# ── #560: documented-dead column drift tripwires ────────────────────────────
#
# ``company_signal`` and ``feedback_version`` are columns that exist in some
# pre-M5 stacks but are absent from ``0001_initial.sql``. Both are dead (no
# current code references them). ``0017_rebuild_jobs.sql`` drops them from any DB
# that still has them (operator ruling, 2026-11-29); 0001's header records the
# history in its §"Intentionally-absent columns" block.
#
# These tests are tripwires: if ``src/`` or ``scripts/`` add a reference to
# either name, OR if 0001 or 0017 silently grows the column, the introducer
# must revisit the drift decision.

_DOCUMENTED_DEAD_COLUMNS: tuple[str, ...] = ("company_signal", "feedback_version")


@pytest.mark.parametrize("filename", ["0001_initial.sql", "0017_rebuild_jobs.sql"])
def test_dead_columns_absent_from_jobs_ddl(filename: str) -> None:
    """Neither ``0001_initial.sql`` nor ``0017_rebuild_jobs.sql`` lists a documented-dead column.

    Fresh installs never had the columns; 0017 drops them from DBs that did.
    Adding them to either file's DDL would invalidate the drift documentation
    in the file's header.
    """
    sql = (MIGRATIONS_DIR / filename).read_text(encoding="utf-8")
    # Strip comment lines so the documentation block in the header doesn't
    # false-positive — only DDL bodies matter.
    ddl_only = "\n".join(line for line in sql.splitlines() if not line.lstrip().startswith("--"))
    for col in _DOCUMENTED_DEAD_COLUMNS:
        assert col not in ddl_only, (
            f"Documented-dead column {col!r} appeared in {filename} DDL. "
            f"See the §'Intentionally-absent columns' block in 0001_initial.sql (#560)."
        )


def test_dead_columns_absent_from_tracked_code() -> None:
    """No tracked Python file in ``src/findajob`` or ``scripts`` references
    either documented-dead column.

    If a future feature wants to revive one, this test fires. The right
    fix is then either: (a) ship a numbered migration that adds the column
    via ``ALTER TABLE ... ADD COLUMN IF NOT EXISTS``, OR (b) explain in
    the issue/PR why the dead-status documentation is wrong.
    """
    repo_root = Path(__file__).resolve().parent.parent
    found: list[str] = []
    for root in (repo_root / "src" / "findajob", repo_root / "scripts"):
        for py in root.rglob("*.py"):
            text = py.read_text(encoding="utf-8")
            for col in _DOCUMENTED_DEAD_COLUMNS:
                if col in text:
                    found.append(f"{py.relative_to(repo_root)}: {col!r}")
    assert not found, (
        "Documented-dead column references found in tracked code (#560):\n"
        + "\n".join(f"  {f}" for f in found)
        + "\nSee migrations/0001_initial.sql §'Intentionally-absent columns'."
    )


# ── #691: briefing-first gate — new ``briefing_ready`` stage value ─────────
#
# The gate splits ``_run_prep`` into Phase A (briefing only) + Phase B
# (continue-prep). The interstitial state is a new ``jobs.stage`` value
# ``'briefing_ready'``. SQLite can't ALTER a CHECK constraint in place, so
# ``0017_rebuild_jobs.sql`` rebuilds ``jobs`` for every DB (#1176); the
# old-instance cases are in tests/test_migrations_canonical_shape.py.


def _stage_check_accepts(conn: sqlite3.Connection, stage_value: str) -> bool:
    """True iff an INSERT of a job row with ``stage=stage_value`` succeeds."""
    try:
        conn.execute(
            "INSERT INTO jobs (id, fingerprint, url, title, company, source, stage) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                f"probe-{stage_value}",
                f"fp-probe-{stage_value}",
                "https://x.test/",
                "Probe",
                "Probe Co",
                "test",
                stage_value,
            ),
        )
        conn.execute("DELETE FROM jobs WHERE id=?", (f"probe-{stage_value}",))
        conn.commit()
        return True
    except sqlite3.IntegrityError:
        conn.rollback()
        return False


def test_fresh_db_accepts_briefing_ready_stage(tmp_path: Path) -> None:
    """A fresh DB migrated through ``apply_pending`` accepts ``briefing_ready``
    as a ``jobs.stage`` value — the 0001_initial.sql CHECK constraint
    includes it.
    """
    db = tmp_path / "fresh_briefing.db"
    conn = sqlite3.connect(str(db))
    try:
        apply_pending(conn)
        assert _stage_check_accepts(conn, "briefing_ready"), (
            "fresh DB must accept stage='briefing_ready' after apply_pending"
        )
    finally:
        conn.close()


# ── #691: background_tasks.kind gains 'prep_phase_b' ──────────────────────
#
# Phase B is dispatched as a distinct ``background_tasks.kind`` so the
# watchdog can reap stuck Phase B runs into ``briefing_ready`` (preserving
# the briefing folder) instead of ``scored``. Mirror the briefing_ready
# stage-CHECK migration. Since #1176, 0014 rebuilds ``background_tasks`` for
# every DB; the old-instance cases live in tests/test_migrations_canonical_shape.py.


def _kind_check_accepts(conn: sqlite3.Connection, kind_value: str) -> bool:
    """True iff an INSERT of a background_tasks row with this kind succeeds."""
    try:
        conn.execute(
            "INSERT INTO background_tasks (job_id, kind) VALUES (?, ?)",
            (f"probe-{kind_value}", kind_value),
        )
        conn.execute("DELETE FROM background_tasks WHERE job_id=?", (f"probe-{kind_value}",))
        conn.commit()
        return True
    except sqlite3.IntegrityError:
        conn.rollback()
        return False


def test_fresh_db_accepts_prep_phase_b_kind(tmp_path: Path) -> None:
    """A fresh DB migrated through ``apply_pending`` accepts
    ``kind='prep_phase_b'`` as a ``background_tasks.kind`` value."""
    db = tmp_path / "fresh_phase_b.db"
    conn = sqlite3.connect(str(db))
    try:
        apply_pending(conn)
        assert _kind_check_accepts(conn, "prep_phase_b"), "fresh DB must accept kind='prep_phase_b' after apply_pending"
    finally:
        conn.close()


# ── #873: background_tasks.kind gains 'study_guide' + 'flashcards' ────────
#
# On-demand study-guide / flashcard generation from the materials page needs
# the same double-submit + concurrency guard the podcast path uses (#879):
# a background_tasks row keyed by kind. Mirror the prep_phase_b / podcast
# migration. Since #1176, 0014 rebuilds ``background_tasks`` for every DB; the
# old-instance cases live in tests/test_migrations_canonical_shape.py.


def test_fresh_db_accepts_study_materials_kinds(tmp_path: Path) -> None:
    """A fresh DB migrated through ``apply_pending`` accepts both
    ``study_guide`` and ``flashcards`` as ``background_tasks.kind`` values."""
    db = tmp_path / "fresh_study_materials.db"
    conn = sqlite3.connect(str(db))
    try:
        apply_pending(conn)
        assert _kind_check_accepts(conn, "study_guide"), "fresh DB must accept kind='study_guide'"
        assert _kind_check_accepts(conn, "flashcards"), "fresh DB must accept kind='flashcards'"
    finally:
        conn.close()


# ── #498: tighten jobs.score_status CHECK — drop dead 'needs_info' value ───
#
# ``needs_info`` left the ``score_status`` CHECK in #498. A DB that still holds
# such a row is refused before the jobs rebuild (see
# ``test_needs_info_rows_block_upgrade``); a fresh DB rejects the value.


def _score_status_check_accepts(conn: sqlite3.Connection, value: str) -> bool:
    """True iff an INSERT of a job row with ``score_status=value`` succeeds."""
    try:
        conn.execute(
            "INSERT INTO jobs (id, fingerprint, url, title, company, source, score_status) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (f"probe-ss-{value}", f"fp-probe-ss-{value}", "https://x.test/", "Probe", "Probe Co", "test", value),
        )
        conn.execute("DELETE FROM jobs WHERE id=?", (f"probe-ss-{value}",))
        conn.commit()
        return True
    except sqlite3.IntegrityError:
        conn.rollback()
        return False


def test_fresh_db_rejects_needs_info_score_status(tmp_path: Path) -> None:
    """A fresh DB through ``apply_pending`` has the tightened CHECK from
    0001_initial.sql — ``needs_info`` is no longer accepted."""
    db = tmp_path / "fresh_score_status.db"
    conn = sqlite3.connect(str(db))
    try:
        apply_pending(conn)
        assert _score_status_check_accepts(conn, "scored"), "fresh DB must still accept 'scored'"
        assert _score_status_check_accepts(conn, "manual_review"), "fresh DB must still accept 'manual_review'"
        assert not _score_status_check_accepts(conn, "needs_info"), (
            "fresh DB must reject 'needs_info' — CHECK should be tightened"
        )
    finally:
        conn.close()


# ── #358: withdrawn_fallback stage ───────────────────────────────────────


def test_fresh_db_accepts_withdrawn_fallback(tmp_path: Path) -> None:
    db = tmp_path / "fresh_wf.db"
    conn = sqlite3.connect(str(db))
    try:
        apply_pending(conn)
        assert _stage_check_accepts(conn, "withdrawn_fallback")
    finally:
        conn.close()


# ── Legacy onboarding API keys are cleared on upgrade ───────────────────

_LEGACY_SECRETS = (b"LEGACY-OR-SECRET", b"LEGACY-RAPID-SECRET", b"LEGACY-GEM-SECRET")


def _raw_db_bytes(db_path: Path) -> bytes:
    wal = db_path.with_name(db_path.name + "-wal")
    return db_path.read_bytes() + (wal.read_bytes() if wal.exists() else b"")


def _seed_legacy_keys(db_path: Path) -> None:
    from tests.conftest import init_test_db, seed_stored_keys

    init_test_db(db_path)
    # Padded so the key lives on an overflow page: a short row's shrunken cell overwrites
    # the old one, so only an overflow page shows whether the clear removed the bytes.
    seed_stored_keys(
        db_path,
        openrouter="sk-or-v1-LEGACY-OR-SECRET" + "x" * 6000,
        rapidapi="LEGACY-RAPID-SECRET",
        gemini="LEGACY-GEM-SECRET",
    )


def test_byte_check_detects_a_plain_update(tmp_path: Path) -> None:
    """Control for the next test: on this SQLite build, a plain UPDATE with
    secure_delete OFF leaves the old bytes in the file, so the byte assertion
    below is able to fail. If this control fails, the next test proves nothing."""
    db = tmp_path / "pipeline.db"
    _seed_legacy_keys(db)
    conn = sqlite3.connect(db)
    try:
        conn.execute("PRAGMA secure_delete = OFF")
        conn.execute(
            "UPDATE onboarding_sessions SET user_openrouter_key = NULL, "
            "user_rapidapi_key = NULL, user_gemini_api_key = NULL"
        )
        conn.commit()
    finally:
        conn.close()
    assert any(s in _raw_db_bytes(db) for s in _LEGACY_SECRETS)


def test_apply_pending_clears_legacy_onboarding_keys_columns_and_bytes(tmp_path: Path) -> None:
    db = tmp_path / "pipeline.db"
    _seed_legacy_keys(db)
    assert all(s in _raw_db_bytes(db) for s in _LEGACY_SECRETS)  # control: seeded
    conn = sqlite3.connect(db)
    try:
        apply_pending(conn)
        rows = conn.execute(
            "SELECT user_openrouter_key, user_rapidapi_key, user_gemini_api_key FROM onboarding_sessions"
        ).fetchall()
    finally:
        conn.close()
    assert rows == [(None, None, None)]  # the row stays; only the keys go
    assert not any(s in _raw_db_bytes(db) for s in _LEGACY_SECRETS)


def test_clear_keys_hook_is_noop_when_nothing_stored(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import findajob.onboarding.session_store as ss

    calls: list[int] = []
    db = tmp_path / "pipeline.db"
    _seed_legacy_keys(db)
    conn = sqlite3.connect(db)
    try:
        apply_pending(conn)  # first run clears
        monkeypatch.setattr(ss, "clear_stored_keys", lambda c: calls.append(1))
        apply_pending(conn)  # second run: nothing stored, no clear, no VACUUM
    finally:
        conn.close()
    assert calls == []


def test_clear_keys_hook_tolerates_missing_table() -> None:
    from findajob.db.migrate import _clear_onboarding_keys_if_needed

    conn = sqlite3.connect(":memory:")
    try:
        _clear_onboarding_keys_if_needed(conn)  # must not raise
    finally:
        conn.close()


# ── #1176: the runner owns the foreign_keys pragma ──────────────────────
#
# A PRAGMA inside a migration's BEGIN is silently ignored, so a rebuild
# migration cannot switch foreign keys off itself. ``apply_pending`` switches
# them off outside any transaction, checks that the switch took, and puts the
# caller's setting back.


def _v13_db_with_notes(tmp_path: Path) -> Path:
    from tests.fixtures._historical_schema_shapes import V13_STAMP, build_shape, seed_rows

    db = tmp_path / "v13.db"
    build_shape(db, "v13_live_after_hooks")
    conn = sqlite3.connect(str(db))
    try:
        seed_rows(conn, V13_STAMP)
    finally:
        conn.close()
    return db


def test_apply_pending_restores_foreign_keys_on(tmp_path: Path) -> None:
    """A connection with foreign_keys=ON and ``notes_history`` child rows
    upgrades, keeps its rows, and still has foreign_keys=ON afterwards."""
    db = _v13_db_with_notes(tmp_path)
    conn = sqlite3.connect(str(db))
    try:
        conn.execute("PRAGMA foreign_keys=ON")
        before = conn.execute("SELECT COUNT(*) FROM notes_history").fetchone()[0]
        assert before == 2  # control: child rows exist
        apply_pending(conn)
        assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM notes_history").fetchone()[0] == before
    finally:
        conn.close()


def test_apply_pending_leaves_foreign_keys_off_when_caller_had_them_off(tmp_path: Path) -> None:
    """An upgrade that runs the whole apply pass (here, from a pre-M5 DB) used to
    leave foreign_keys ON for the caller. The caller's OFF setting must survive."""
    from tests.fixtures._historical_schema_shapes import build_shape

    db = tmp_path / "pre_m5.db"
    build_shape(db, "pre_m5_stamped_1")
    conn = sqlite3.connect(str(db))
    try:
        assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 0
        apply_pending(conn)
        assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 0
    finally:
        conn.close()


def test_migrations_run_with_foreign_keys_off(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A migration body observes foreign_keys=0 even when the caller had it ON."""
    db = tmp_path / "probe.db"
    conn = sqlite3.connect(str(db))
    try:
        apply_pending(conn)
    finally:
        conn.close()

    probe = tmp_path / f"{HEAD_VERSION + 1:04d}_fk_probe.sql"
    probe.write_text(
        "CREATE TABLE fk_probe_1176 (v INTEGER);\n"
        "INSERT INTO fk_probe_1176 SELECT foreign_keys FROM pragma_foreign_keys;\n",
        encoding="utf-8",
    )
    import findajob.db.migrate as migrate_mod

    monkeypatch.setattr(migrate_mod, "_list_migrations", lambda: [(HEAD_VERSION + 1, "fk_probe", probe)])
    conn = sqlite3.connect(str(db))
    try:
        conn.execute("PRAGMA foreign_keys=ON")
        apply_pending(conn)
        assert conn.execute("SELECT v FROM fk_probe_1176").fetchall() == [(0,)]
        assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
    finally:
        conn.close()


def test_apply_pending_raises_when_foreign_keys_stay_on(tmp_path: Path) -> None:
    """If the OFF switch does not take (SQLite ignores the PRAGMA inside an
    open transaction), the runner refuses to rebuild tables with FKs enforced."""

    class _IgnoresFkOff:
        def __init__(self, inner: sqlite3.Connection) -> None:
            self._inner = inner

        def execute(self, sql: str, *args: object):  # type: ignore[no-untyped-def]
            if sql.strip().lower().replace(" ", "") == "pragmaforeign_keys=off":
                return self._inner.execute("SELECT 1")
            return self._inner.execute(sql, *args)

        def __getattr__(self, name: str):  # type: ignore[no-untyped-def]
            return getattr(self._inner, name)

    db = tmp_path / "fk_stuck.db"
    inner = sqlite3.connect(str(db))
    try:
        inner.execute("PRAGMA foreign_keys=ON")
        with pytest.raises(RuntimeError, match="foreign_keys"):
            apply_pending(_IgnoresFkOff(inner))  # type: ignore[arg-type]
        assert inner.execute("PRAGMA foreign_keys").fetchone()[0] == 1
    finally:
        inner.close()


# ── #1176: the runner reads no DDL ──────────────────────────────────────


def test_runner_has_no_regex_over_migration_sql() -> None:
    """The runner applies numbered files and parses none of their SQL.

    The only use of ``re`` in ``migrate.py`` is the one ``re.compile`` that
    matches migration *file names* (``_FILENAME_RE``), plus its ``re.Pattern``
    annotation. The two helpers that scraped DDL out of migration files are gone.
    """
    import findajob.db.migrate as migrate_mod

    tree = ast.parse(Path(migrate_mod.__file__).read_text(encoding="utf-8"))

    re_uses = [
        node.attr
        for node in ast.walk(tree)
        if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and node.value.id == "re"
    ]
    assert set(re_uses) <= {"compile", "Pattern"}, f"unexpected re.* use in migrate.py: {sorted(set(re_uses))}"

    compiles = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and isinstance(node.func.value, ast.Name)
        and node.func.value.id == "re"
        and node.func.attr == "compile"
    ]
    assert len(compiles) == 1, "migrate.py must hold exactly one re.compile: the file-name pattern"
    assigned = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and node.target.id == "_FILENAME_RE"
    ]
    assert len(assigned) == 1 and assigned[0].value is compiles[0]

    defined = {node.name for node in ast.walk(tree) if isinstance(node, ast.FunctionDef)}
    assert not {"_extract_table_ddl", "_rebuild_table_with_indexes"} & defined
