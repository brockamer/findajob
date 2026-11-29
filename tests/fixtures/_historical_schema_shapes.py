"""Historical database shapes for the append-only migration tests (#1176).

Each shape is a database that a real instance could hold before the rebuild
migrations (0014 onward) run. A test builds one with :func:`build_shape`,
upgrades it with ``findajob.db.migrate.apply_pending`` and compares the result
with a ``fresh`` database. No shape depends on ``git`` at test time.

Shapes:

``fresh``
    An empty file taken to the head version by ``apply_pending``.
``pre_m5_stamped_1``
    An instance whose tables came from the pre-M5 ``scripts/init_db.py``
    (``PRE_M5_INIT_DDL``, from ``git show 2ed9ba3~1:scripts/init_db.py``) and
    carries the two drift columns ``company_signal`` and ``feedback_version``.
    ``0001_initial.sql`` never ran on it; the first M5 boot stamped it at
    version 1. Its CHECK lists predate every later edit.
``v13_live_after_hooks``
    Migrations 0001-0013 as shipped today, stamped 13, then the damage the old
    start-up hooks left behind: ``jobs`` rebuilt rename-first (so
    ``notes_history`` names a table that no longer exists) and the dropped
    ``gdrive_folder_url`` / ``network_depth`` columns back on ``jobs``.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

from findajob.db import migrate

SHAPE_NAMES: tuple[str, ...] = ("fresh", "pre_m5_stamped_1", "v13_live_after_hooks")

PRE_M5_STAMP = 1
V13_STAMP = 13

PRE_M5_INIT_DDL = """

CREATE TABLE IF NOT EXISTS jobs (
    id TEXT PRIMARY KEY,
    fingerprint TEXT UNIQUE NOT NULL,
    loose_fingerprint TEXT,
    url TEXT NOT NULL,
    title TEXT NOT NULL,
    company TEXT NOT NULL,
    location TEXT DEFAULT '',
    source TEXT NOT NULL,
    raw_jd_text TEXT,

    relevance_score INTEGER CHECK(relevance_score BETWEEN 1 AND 10),
    interview_likelihood INTEGER CHECK(interview_likelihood BETWEEN 1 AND 10),
    strengths_alignment TEXT,
    industry_sector TEXT,
    comp_estimate TEXT DEFAULT '',
    ai_notes TEXT,
    score_status TEXT CHECK(score_status IN ('scored', 'manual_review', 'needs_info')),
    score_flag_reason TEXT,
    remote_status TEXT DEFAULT 'Unknown',

    network_depth INTEGER DEFAULT 0,
    known_contacts TEXT DEFAULT '',
    stage TEXT DEFAULT 'discovered' CHECK(stage IN (
        'discovered', 'enriched', 'scored', 'manual_review',
        'prep_in_progress', 'materials_drafted', 'waitlisted', 'applied',
        'response_received', 'interview', 'offer', 'rejected', 'withdrawn'
    )),
    stage_updated TEXT,
    status TEXT DEFAULT 'active' CHECK(status IN (
        'active', 'manual_review', 'skipped', 'applied',
        'rejected', 'interviewing', 'offer'
    )),
    apply_flag INTEGER DEFAULT 0,
    reject_reason TEXT DEFAULT '',
    prep_folder_path TEXT,
    gdrive_folder_url TEXT,
    fit_score REAL,
    probability_score REAL,
    user_notes TEXT DEFAULT '',

    created_at TEXT DEFAULT (datetime('now')),
    updated_at TEXT DEFAULT (datetime('now')),
    dupe_of TEXT DEFAULT '',
    synthetic INTEGER NOT NULL DEFAULT 0,
    speculative_briefing_folder TEXT
);

CREATE INDEX IF NOT EXISTS idx_jobs_fingerprint ON jobs(fingerprint);
CREATE INDEX IF NOT EXISTS idx_jobs_loose_fingerprint ON jobs(loose_fingerprint);
CREATE INDEX IF NOT EXISTS idx_jobs_stage ON jobs(stage);
CREATE INDEX IF NOT EXISTS idx_jobs_apply_flag ON jobs(apply_flag);
CREATE INDEX IF NOT EXISTS idx_jobs_updated ON jobs(updated_at);

CREATE TABLE IF NOT EXISTS audit_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id TEXT NOT NULL,
    field_changed TEXT NOT NULL,
    old_value TEXT,
    new_value TEXT,
    changed_at TEXT DEFAULT (datetime('now')),
    changed_by TEXT DEFAULT 'system'
);

CREATE INDEX IF NOT EXISTS idx_audit_job_id ON audit_log(job_id);

CREATE TABLE IF NOT EXISTS cost_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id TEXT,
    operation TEXT NOT NULL,
    model TEXT NOT NULL,
    latency_ms INTEGER,
    success INTEGER DEFAULT 1,
    error_message TEXT,
    input_tokens INTEGER,
    output_tokens INTEGER,
    cost_usd REAL,
    logged_at TEXT DEFAULT (datetime('now'))
);

CREATE INDEX IF NOT EXISTS idx_cost_log_job_id ON cost_log(job_id);

CREATE TABLE IF NOT EXISTS feedback_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id TEXT NOT NULL,
    title TEXT NOT NULL,
    company TEXT NOT NULL,
    relevance_score INTEGER,
    reject_reason TEXT NOT NULL,
    jd_excerpt TEXT DEFAULT '',
    created_at TEXT DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS duplicate_groups (
    canonical_fingerprint TEXT NOT NULL,
    duplicate_job_id TEXT NOT NULL,
    detected_at TEXT DEFAULT (datetime('now')),
    PRIMARY KEY (canonical_fingerprint, duplicate_job_id)
);

CREATE TABLE IF NOT EXISTS speculative_requests (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    company TEXT NOT NULL,
    hint TEXT,
    personal_notes TEXT,
    status TEXT NOT NULL DEFAULT 'researching' CHECK(status IN (
        'researching', 'ready_for_review', 'approved', 'trashed', 'failed'
    )),
    error_message TEXT,
    briefing_md TEXT,
    role_cards_json TEXT,
    briefing_folder TEXT,
    submitted_at TEXT NOT NULL DEFAULT (datetime('now')),
    research_completed_at TEXT,
    approved_at TEXT,
    approved_role_count INTEGER,
    briefing_prompt_version TEXT,
    synth_prompt_version TEXT
);

CREATE INDEX IF NOT EXISTS idx_speculative_status ON speculative_requests(status);
CREATE INDEX IF NOT EXISTS idx_speculative_company_submitted ON speculative_requests(company, submitted_at);

CREATE TABLE IF NOT EXISTS onboarding_sessions (
    id TEXT PRIMARY KEY,
    history_json TEXT NOT NULL,
    captured_blocks_json TEXT NOT NULL DEFAULT '{}',
    started_at TEXT NOT NULL,
    last_turn_at TEXT NOT NULL,
    completed_at TEXT,
    error_state TEXT,
    -- Per-tester credentials (#339). Older DBs back-fill via session_store.migrate_schema().
    tester_openrouter_key TEXT DEFAULT NULL,
    tester_rapidapi_key   TEXT DEFAULT NULL,
    -- Running interview cost (2026-05-02). Sum of OpenRouter's per-turn `usage.cost`.
    cumulative_cost_usd REAL NOT NULL DEFAULT 0
);

CREATE INDEX IF NOT EXISTS idx_onboarding_sessions_completed ON onboarding_sessions(completed_at);

CREATE TABLE IF NOT EXISTS notifications (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    sent_at TEXT NOT NULL DEFAULT (datetime('now')),
    kind TEXT NOT NULL,
    title TEXT NOT NULL,
    body TEXT NOT NULL,
    priority TEXT NOT NULL DEFAULT 'default',
    tags TEXT,
    delivery_status TEXT NOT NULL DEFAULT 'sent' CHECK(delivery_status IN (
        'sent', 'failed', 'in_app_only'
    )),
    delivery_error TEXT,
    cta_url TEXT,
    read_at TEXT
);

CREATE INDEX IF NOT EXISTS idx_notifications_sent_at ON notifications(sent_at DESC);
CREATE INDEX IF NOT EXISTS idx_notifications_unread ON notifications(read_at) WHERE read_at IS NULL;
CREATE INDEX IF NOT EXISTS idx_notifications_kind ON notifications(kind);
"""


def _apply_files_through(conn: sqlite3.Connection, last_version: int) -> None:
    """Run migration files 0001..``last_version`` in order, as the runner would,
    without the runner's hooks. Stamps ``_meta`` at ``last_version``."""
    migrate._ensure_meta_table(conn)
    for version, _slug, path in migrate._list_migrations():
        if version > last_version:
            break
        conn.executescript(path.read_text(encoding="utf-8"))
    migrate._write_schema_version(conn, last_version)
    conn.commit()


def _rebuild_jobs_rename_first(conn: sqlite3.Connection) -> None:
    """Rebuild ``jobs`` the way the old hooks did: rename the old table away,
    create the new one, copy, drop the alias.

    Since SQLite 3.26 the rename rewrites ``notes_history``'s reference to
    ``jobs`` so that it names the alias; dropping the alias leaves it dangling.
    """
    create_sql = conn.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='jobs'").fetchone()[0]
    index_sqls = [
        row[0]
        for row in conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='index' AND tbl_name='jobs' AND sql IS NOT NULL"
        )
    ]
    cols = ",".join(row[1] for row in conn.execute("PRAGMA table_info(jobs)"))
    conn.execute("PRAGMA foreign_keys=OFF")
    conn.execute("ALTER TABLE jobs RENAME TO _jobs_pre_withdrawn_fallback")
    conn.execute(create_sql)
    conn.execute(f"INSERT INTO jobs ({cols}) SELECT {cols} FROM _jobs_pre_withdrawn_fallback")
    conn.execute("DROP TABLE _jobs_pre_withdrawn_fallback")
    for sql in index_sqls:
        conn.execute(sql)
    conn.commit()


def build_shape(db_path: Path, name: str) -> None:
    """Create the database file ``db_path`` in the shape ``name``.

    No rows are inserted; see :func:`seed_rows`. For every shape but ``fresh``
    the stamped version is the one a real instance of that shape carried
    (:data:`PRE_M5_STAMP`, :data:`V13_STAMP`).
    """
    conn = sqlite3.connect(str(db_path))
    try:
        if name == "fresh":
            migrate.apply_pending(conn)
        elif name == "pre_m5_stamped_1":
            conn.executescript(PRE_M5_INIT_DDL)
            conn.execute("ALTER TABLE jobs ADD COLUMN company_signal TEXT DEFAULT ''")
            conn.execute("ALTER TABLE jobs ADD COLUMN feedback_version TEXT")
            migrate._ensure_meta_table(conn)
            migrate._write_schema_version(conn, PRE_M5_STAMP)
            conn.commit()
        elif name == "v13_live_after_hooks":
            _apply_files_through(conn, V13_STAMP)
            _rebuild_jobs_rename_first(conn)
            conn.execute("ALTER TABLE jobs ADD COLUMN gdrive_folder_url TEXT")
            conn.execute("ALTER TABLE jobs ADD COLUMN network_depth INTEGER DEFAULT 0")
            conn.commit()
        else:
            raise ValueError(f"unknown shape {name!r}; known: {SHAPE_NAMES}")
    finally:
        conn.close()


def _table_exists(conn: sqlite3.Connection, table: str) -> bool:
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone() is not None


# Every copied column of a rebuilt table gets a distinct, non-default, non-NULL
# value, so a rebuild that swaps or drops two columns changes a seeded row.
_JOB_SEED: dict[str, object] = {
    "id": "job-seed-1",
    "fingerprint": "fp-seed-1",
    "loose_fingerprint": "loose-fp-seed-1",
    "url": "https://example.test/1",
    "title": "Seed Title",
    "company": "Seed Co",
    "location": "Seed City",
    "source": "seed-source",
    "raw_jd_text": "seed raw jd text",
    "relevance_score": 7,
    "interview_likelihood": 6,
    "strengths_alignment": "seed strengths",
    "industry_sector": "seed sector",
    "comp_estimate": "seed comp",
    "ai_notes": "seed ai notes",
    "score_status": "scored",
    "score_flag_reason": "seed flag reason",
    "remote_status": "Hybrid",
    "known_contacts": "seed contacts",
    "stage": "applied",
    "stage_updated": "2026-03-04 05:06:07",
    "status": "interviewing",
    "apply_flag": 2,
    "reject_reason": "seed reject reason",
    "prep_folder_path": "seed/prep/folder",
    "fit_score": 0.75,
    "probability_score": 0.25,
    "user_notes": "seed user notes",
    "created_at": "2026-01-02 03:04:05",
    "updated_at": "2026-02-03 04:05:06",
    "dupe_of": "seed-dupe-of",
    "synthetic": 1,
    "speculative_briefing_folder": "seed/briefing/folder",
    "company_tier": "target",
    "scored_by": "model-x",
    # Drift columns the rebuild drops; they exist on some shapes.
    "gdrive_folder_url": "https://example.test/gdrive",
    "network_depth": 3,
    "company_signal": "seed signal",
    "feedback_version": "seed-fv",
}


def seed_rows(conn: sqlite3.Connection, stamp: int) -> None:
    """Insert rows that are valid for a database stamped at ``stamp``.

    Every column the table has at that stamp gets a distinct, non-default,
    non-NULL value (see ``_JOB_SEED`` and the literals below).

    - ``jobs``: one row, ``job-seed-1``, with every column present on the shape.
    - ``background_tasks`` ids 1-3 with id 3 deleted when ``stamp`` >= 2, so
      ``sqlite_sequence`` holds 3 while ``max(id)`` is 2.
    - ``notes_history`` ids 1-3 with id 3 deleted, when ``stamp`` >= 4.
    - ``view_prefs``: one row with ``cols_ordered=1`` when ``stamp`` >= 13.

    The foreign-key pragma stays off, so a dangling ``notes_history`` reference
    does not block the inserts.
    """
    present = {row[1] for row in conn.execute("PRAGMA table_info(jobs)")}
    values = {col: val for col, val in _JOB_SEED.items() if col in present}
    names = ", ".join(values)
    marks = ", ".join("?" for _ in values)
    conn.execute(f"INSERT INTO jobs ({names}) VALUES ({marks})", tuple(values.values()))
    if stamp >= 2:
        for n, kind, status, err in (
            (1, "prep", "succeeded", "bg error one"),
            (2, "interview_prep", "failed", "bg error two"),
            (3, "prep", "running", "bg error three"),
        ):
            conn.execute(
                "INSERT INTO background_tasks (job_id, kind, started_at, finished_at, status, error_message, pid) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (f"job-seed-{n}", kind, f"2026-04-0{n} 01:02:03", f"2026-05-0{n} 04:05:06", status, err, 1000 + n),
            )
        conn.execute("DELETE FROM background_tasks WHERE id = 3")
    if stamp >= 4:
        for n in (1, 2, 3):
            conn.execute(
                "INSERT INTO notes_history (job_id, notes, updated_at, author) VALUES ('job-seed-1', ?, ?, ?)",
                (f"note {n}", f"2026-06-0{n} 07:08:09", f"seed-author-{n}"),
            )
        conn.execute("DELETE FROM notes_history WHERE id = 3")
    if stamp >= 13:
        conn.execute(
            "INSERT INTO view_prefs (tab, query_string, updated_at, cols_ordered) "
            "VALUES ('applied', 'sort=title', '2026-07-08 09:10:11', 1)"
        )
    conn.commit()
