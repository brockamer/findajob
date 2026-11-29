"""Versioned migration runner for the pipeline database.

Replaces the scattered migration logic that used to live in three places:

- Inline ``ALTER TABLE`` calls in ``scripts/init_db.py``.
- ``migrate_schema()`` in ``findajob.onboarding.session_store`` invoked at
  FastAPI startup from ``findajob.web.app``.
- The migration-arc commentary captured in ``tests/fixtures/_legacy_v0_10_setup.py``.

After M5 there is exactly one entry point: :func:`apply_pending`, called
from ``scripts/init_db.py`` at every container start (via
``ops/entrypoint.sh``). Schema state is tracked by ``_meta.schema_version``,
a single integer.

Algorithm:

1. Ensure the ``_meta`` table exists.
2. Read ``_meta.schema_version``.
   - If absent, run the **heuristic backfill** to determine the stack's
     starting state and stamp it. See :func:`_infer_baseline_version`.
3. Apply every numbered migration with version > current. Transaction
   control (``BEGIN``/``COMMIT``) is embedded in the script handed to
   ``executescript`` — not hand-rolled around it, which ``executescript``'s
   implicit pre-COMMIT silently defeats. The ``schema_version`` bump is
   written inside that same transaction, so a migration's statements and
   its version row commit (or roll back) as one unit and a half-applied
   migration can never leave the DB stamped at the later version.
4. Before version 17 (``0017_rebuild_jobs.sql``) runs, refuse to go on if any
   ``jobs`` row still has ``score_status='needs_info'``. See
   :func:`_refuse_needs_info_rows`.
5. Run the one post-apply step that cannot be a numbered file:
   :func:`_clear_onboarding_keys_if_needed` (it needs ``VACUUM``).

The heuristic exists because real production stacks have no ``_meta``
table on first contact with this runner. The migration runner bumps
every active deployment to the current minor; first boot under that
image hits the heuristic exactly once, then ``_meta.schema_version=1``
and all subsequent boots are no-ops.

Migration files live in ``{NNNN}_{slug}.sql`` under ``MIGRATIONS_DIR``, the
``migrations/`` directory inside the installed ``findajob`` package. Numbering
starts at 0001. The scheme is intentionally append-only: never rename or
edit an applied migration; ship a new numbered file instead.

Because the runner wraps each migration in a transaction (step 3), a ``.sql``
migration must NOT contain connection-level PRAGMAs: ``PRAGMA foreign_keys=...``
and ``PRAGMA journal_mode=...`` are silently ignored mid-transaction. The runner
itself switches ``foreign_keys`` off around the whole apply pass, outside any
transaction, checks that the switch took (it raises ``RuntimeError`` if not), and
restores the caller's setting afterwards. A CHECK, column-type or column-order
change is a numbered rebuild migration that creates a new table, copies the rows
by name, drops the old table and renames the new one into place; see
``src/findajob/migrations/README.md``. The runner reads no SQL out of migration
files: it applies them as written.
"""

from __future__ import annotations

import re
import sqlite3
from dataclasses import dataclass
from pathlib import Path

MIGRATIONS_DIR: Path = Path(__file__).resolve().parent.parent / "migrations"
"""Filesystem location of numbered migration SQL files.

Resolved relative to the installed ``findajob`` package — migrations
ship with the code, not with user-config BASE. This lets the runner
work identically against any BASE, including the scratch trees that
test fixtures set up via ``JSP_BASE``.
"""

_FILENAME_RE: re.Pattern[str] = re.compile(r"^(\d{4})_[a-z0-9_]+\.sql$")
"""``NNNN_slug.sql`` — four-digit zero-padded version + lowercase slug."""

# ── Heuristic markers — what columns/tables prove "equilibrium" shape ────
#
# These mirror the current ``init_db.py`` schema as of M5.E1. A stack
# satisfying every check is at version 1 already; no DDL needs to run.
# A stack failing any check is in legacy drift and requires the
# procedural backfill below before we stamp version=1.

_REQUIRED_JOBS_COLUMNS: tuple[str, ...] = (
    "loose_fingerprint",
    "synthetic",
    "speculative_briefing_folder",
)
_REQUIRED_ONBOARDING_SESSIONS_COLUMNS: tuple[str, ...] = (
    "user_openrouter_key",
    "user_rapidapi_key",
    "user_gemini_api_key",
    "cumulative_cost_usd",
)
_REMOVED_ONBOARDING_SESSIONS_COLUMNS: tuple[str, ...] = (
    "tester_google_key",
    "tester_openrouter_key",  # renamed to user_openrouter_key in 0006
    "tester_rapidapi_key",  # renamed to user_rapidapi_key in 0006
)
_REQUIRED_TABLES: tuple[str, ...] = ("notifications", "notes_history")
_REMOVED_TABLES: tuple[str, ...] = ("cost_calibration",)


@dataclass(frozen=True)
class AppliedMigration:
    """Metadata about a single migration that ran (or would run, in dry_run)."""

    version: int
    name: str
    path: Path
    skipped: bool = False
    """True when ``dry_run`` is set: the migration was considered but not applied."""


def _table_exists(conn: sqlite3.Connection, name: str) -> bool:
    row = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name=?",
        (name,),
    ).fetchone()
    return row is not None


def _columns(conn: sqlite3.Connection, table: str) -> set[str]:
    if not _table_exists(conn, table):
        return set()
    return {row[1] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}


def _ensure_meta_table(conn: sqlite3.Connection) -> None:
    """Create ``_meta`` if absent. Idempotent."""
    conn.execute("CREATE TABLE IF NOT EXISTS _meta (key TEXT PRIMARY KEY, value TEXT)")


def _read_schema_version(conn: sqlite3.Connection) -> int | None:
    """Return current schema_version or None if the row doesn't exist yet."""
    row = conn.execute("SELECT value FROM _meta WHERE key='schema_version'").fetchone()
    if row is None:
        return None
    try:
        return int(row[0])
    except (TypeError, ValueError):
        return None


def _write_schema_version(conn: sqlite3.Connection, version: int) -> None:
    conn.execute(
        "INSERT INTO _meta(key, value) VALUES('schema_version', ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (str(version),),
    )


def _is_equilibrium(conn: sqlite3.Connection) -> bool:
    """True iff the schema already matches the head migration's shape.

    All five conditions must hold:
    1. ``jobs`` has every column in :data:`_REQUIRED_JOBS_COLUMNS`.
    2. ``onboarding_sessions`` has every column in
       :data:`_REQUIRED_ONBOARDING_SESSIONS_COLUMNS`.
    3. ``onboarding_sessions`` has none of the columns in
       :data:`_REMOVED_ONBOARDING_SESSIONS_COLUMNS`.
    4. Every table in :data:`_REQUIRED_TABLES` exists.
    5. No table in :data:`_REMOVED_TABLES` exists.
    """
    jobs_cols = _columns(conn, "jobs")
    if not jobs_cols:
        return False  # no jobs table → fresh DB, not equilibrium
    if not all(c in jobs_cols for c in _REQUIRED_JOBS_COLUMNS):
        return False
    sess_cols = _columns(conn, "onboarding_sessions")
    if not all(c in sess_cols for c in _REQUIRED_ONBOARDING_SESSIONS_COLUMNS):
        return False
    if any(c in sess_cols for c in _REMOVED_ONBOARDING_SESSIONS_COLUMNS):
        return False
    if not all(_table_exists(conn, t) for t in _REQUIRED_TABLES):
        return False
    if any(_table_exists(conn, t) for t in _REMOVED_TABLES):
        return False
    return True


def _bridge_legacy_to_v1(conn: sqlite3.Connection) -> None:
    """Bring a legacy-shape DB up to the v1 equilibrium.

    Only runs when ``_meta`` is absent AND the DB has tables (so it's
    legacy drift, not a fresh install) AND the equilibrium check failed.

    Each step is idempotent:
    - ``ALTER TABLE ... ADD COLUMN`` is wrapped with a PRAGMA-based
      pre-check so it never errors on a column that already exists.
    - ``DROP TABLE IF EXISTS`` is naturally idempotent.
    - ``DROP COLUMN`` requires SQLite 3.35+; we pre-check existence.

    This function is the durable handler for the v0.10 → v0.20 column
    drift documented in ``tests/fixtures/_legacy_v0_10_setup.py``.
    """
    jobs_cols = _columns(conn, "jobs")
    if "jobs" in {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}:
        if "loose_fingerprint" not in jobs_cols:
            conn.execute("ALTER TABLE jobs ADD COLUMN loose_fingerprint TEXT")
        if "synthetic" not in jobs_cols:
            conn.execute("ALTER TABLE jobs ADD COLUMN synthetic INTEGER NOT NULL DEFAULT 0")
        if "speculative_briefing_folder" not in jobs_cols:
            conn.execute("ALTER TABLE jobs ADD COLUMN speculative_briefing_folder TEXT")
        # A legacy ``stage`` CHECK that lacks newer values is replaced by
        # 0017_rebuild_jobs.sql in the apply pass that follows; nothing here rebuilds it.

    if _table_exists(conn, "cost_calibration"):
        conn.execute("DROP INDEX IF EXISTS idx_cost_calibration_polled_at")
        conn.execute("DROP TABLE cost_calibration")

    if _table_exists(conn, "onboarding_sessions"):
        sess_cols = _columns(conn, "onboarding_sessions")
        if "tester_openrouter_key" not in sess_cols:
            conn.execute("ALTER TABLE onboarding_sessions ADD COLUMN tester_openrouter_key TEXT DEFAULT NULL")
        if "tester_rapidapi_key" not in sess_cols:
            conn.execute("ALTER TABLE onboarding_sessions ADD COLUMN tester_rapidapi_key TEXT DEFAULT NULL")
        if "cumulative_cost_usd" not in sess_cols:
            conn.execute("ALTER TABLE onboarding_sessions ADD COLUMN cumulative_cost_usd REAL NOT NULL DEFAULT 0")
        if "tester_google_key" in sess_cols:
            conn.execute("ALTER TABLE onboarding_sessions DROP COLUMN tester_google_key")


_JOBS_REBUILD_VERSION = 17
"""Version of ``0017_rebuild_jobs.sql``. :func:`_refuse_needs_info_rows` runs just before it."""


def _refuse_needs_info_rows(conn: sqlite3.Connection) -> None:
    """Refuse to rebuild ``jobs`` while any row has ``score_status='needs_info'``.

    The canonical ``score_status`` CHECK dropped ``needs_info`` (#498), so the
    copy into the rebuilt table would fail on such a row with a generic CHECK
    error. Mapping the value would silently change scoring state, so the runner
    stops with a specific message instead. The message names no caller: it
    reaches the operator at boot (the container stops) and at an in-app restore
    (the restore rolls back).
    """
    if "score_status" not in _columns(conn, "jobs"):
        return  # no jobs table yet (a dry run on an empty DB): nothing to refuse
    count = conn.execute("SELECT COUNT(*) FROM jobs WHERE score_status='needs_info'").fetchone()[0]
    if count > 0:
        raise RuntimeError(
            f"the database has {count} job(s) with score_status='needs_info', which the current schema rejects. "
            "Resolve them (re-score, or set 'scored' or 'manual_review') before upgrading or restoring; see #498."
        )


def _clear_onboarding_keys_if_needed(conn: sqlite3.Connection) -> None:
    """Remove API keys that an older version stored in ``onboarding_sessions``.

    Onboarding used to keep the user's API keys in three columns of this table.
    The keys now live only in ``data/.env`` and nothing writes the columns.
    When the cheap probe finds a stored key, ``clear_stored_keys`` sets the
    columns to NULL with ``secure_delete`` on and VACUUMs, so the old bytes
    leave the file too. This is a hook, not a numbered ``.sql`` migration,
    because each migration file runs inside a transaction and VACUUM cannot.
    Idempotent: once cleared, the probe finds nothing and nothing runs.
    """
    try:
        row = conn.execute(
            """SELECT 1 FROM onboarding_sessions
               WHERE user_openrouter_key IS NOT NULL
                  OR user_rapidapi_key IS NOT NULL
                  OR user_gemini_api_key IS NOT NULL
               LIMIT 1"""
        ).fetchone()
    except sqlite3.OperationalError:
        return  # no table (or no key columns): nothing to clear
    if row is None:
        return
    if conn.in_transaction:
        conn.commit()
    # Imported here: session_store is an onboarding module, and the migration
    # runner must stay importable without it at module load.
    from findajob.onboarding import session_store

    session_store.clear_stored_keys(conn)


def _infer_baseline_version(conn: sqlite3.Connection) -> int:
    """Infer the starting schema_version when no ``_meta`` row exists.

    Returns:
        - ``0`` if the DB has no ``jobs`` table — a fresh install. The
          apply pass will run 0001 from scratch.
        - ``1`` if the DB is already at equilibrium — every active
          deployment circa 2026-05-08. No DDL runs.
        - ``0`` after running :func:`_bridge_legacy_to_v1` for legacy
          drift. The bridge fixes existing-table column drift but
          doesn't create missing tables (e.g. ``notifications`` is
          absent on v0.10). Returning 0 lets the apply pass run 0001 —
          its ``CREATE TABLE IF NOT EXISTS`` statements fill in missing
          tables without disturbing what the bridge already aligned.
    """
    if not _table_exists(conn, "jobs"):
        return 0
    if _is_equilibrium(conn):
        return 1
    _bridge_legacy_to_v1(conn)
    return 0


def _list_migrations() -> list[tuple[int, str, Path]]:
    """Discover migration files. Returns ``[(version, slug, path), ...]`` sorted by version.

    Files that don't match ``NNNN_slug.sql`` are silently ignored — keep
    READMEs and notes in the directory without breaking discovery.
    """
    if not MIGRATIONS_DIR.is_dir():
        return []
    found: list[tuple[int, str, Path]] = []
    for entry in MIGRATIONS_DIR.iterdir():
        if not entry.is_file():
            continue
        m = _FILENAME_RE.match(entry.name)
        if not m:
            continue
        version = int(m.group(1))
        slug = entry.stem.split("_", 1)[1]
        found.append((version, slug, entry))
    found.sort(key=lambda t: t[0])
    return found


def apply_pending(conn: sqlite3.Connection, *, dry_run: bool = False) -> list[AppliedMigration]:
    """Bring the connected DB up to the head migration version.

    Args:
        conn: Open SQLite connection. The runner uses ``conn`` for both
            schema reads and DDL writes; pass a writable connection.
        dry_run: When True, walks the work that would be done without
            mutating the DB. Returns the same shape with ``skipped=True``
            on each entry.

    Returns:
        List of :class:`AppliedMigration` records describing every
        migration considered. Empty list when the DB is already at the
        head version (the common case after deployments update).

    Raises:
        sqlite3.OperationalError: any error inside a migration's
            transaction; the migration's transaction is rolled back, no
            ``schema_version`` write occurs.
        RuntimeError: ``PRAGMA foreign_keys`` could not be switched off
            before the apply pass, so a table rebuild would run with
            foreign keys enforced.
            Also raised, in a dry run too, when a ``jobs`` row still has
            ``score_status='needs_info'`` and version 17 is pending.
    """
    applied: list[AppliedMigration] = []

    if not dry_run:
        _ensure_meta_table(conn)
        conn.commit()

    # Read version. ``_meta`` may be absent under dry_run (we don't
    # create it) or absent on a fresh DB before the heuristic runs.
    if _table_exists(conn, "_meta"):
        current = _read_schema_version(conn)
    else:
        current = None

    if current is None:
        if dry_run:
            # Predict what the heuristic would record without mutating.
            # Equilibrium → 1, otherwise (fresh OR legacy) → 0.
            current = 1 if _table_exists(conn, "jobs") and _is_equilibrium(conn) else 0
        else:
            current = _infer_baseline_version(conn)
            _write_schema_version(conn, current)
            conn.commit()

    # Foreign keys must be OFF while a rebuild migration drops and renames
    # tables, and a PRAGMA inside a migration's own BEGIN is silently ignored.
    # So the runner switches them off here, outside any transaction, checks
    # that the switch took, and puts the caller's setting back afterwards.
    fk_was_on = False
    if not dry_run:
        fk_was_on = bool(conn.execute("PRAGMA foreign_keys").fetchone()[0])
        conn.execute("PRAGMA foreign_keys=OFF")
        if conn.execute("PRAGMA foreign_keys").fetchone()[0] != 0:
            raise RuntimeError(
                "could not switch PRAGMA foreign_keys off before applying migrations "
                "(SQLite ignores the PRAGMA inside an open transaction); refusing to rebuild tables"
            )
    try:
        for version, slug, path in _list_migrations():
            if version <= current:
                continue
            # Read-only, so a dry run refuses exactly where the real run would.
            if version == _JOBS_REBUILD_VERSION:
                _refuse_needs_info_rows(conn)
            if dry_run:
                applied.append(AppliedMigration(version=version, name=slug, path=path, skipped=True))
                continue
            sql = path.read_text(encoding="utf-8")
            # ``executescript`` issues an implicit COMMIT before running, so a
            # hand-rolled ``conn.execute("BEGIN")`` is committed away to nothing
            # and the statements then run in autocommit — a partial apply cannot
            # be rolled back. The fix is to put transaction control *inside* the
            # script ``executescript`` runs, where SQLite honors it. The
            # ``schema_version`` stamp is folded into the same transaction so the
            # version bump and the migration's statements commit (or roll back)
            # as one unit — no window where the schema advanced but the version
            # row didn't. On failure the transaction is left open; ``rollback``
            # discards every statement, including the version stamp.
            script = (
                "BEGIN;\n"
                f"{sql}\n"
                "INSERT INTO _meta(key, value) "
                f"VALUES('schema_version', '{int(version)}') "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value;\n"
                "COMMIT;\n"
            )
            try:
                conn.executescript(script)
            except sqlite3.Error:
                conn.rollback()
                raise
            applied.append(AppliedMigration(version=version, name=slug, path=path, skipped=False))
            current = version

        # The one step that cannot be a numbered file: clearing stored API keys
        # needs VACUUM, which cannot run inside a migration's transaction.
        # Idempotent: it probes first and does nothing once the keys are gone.
        if not dry_run:
            _clear_onboarding_keys_if_needed(conn)
    finally:
        if fk_was_on:
            conn.execute("PRAGMA foreign_keys=ON")

    return applied
