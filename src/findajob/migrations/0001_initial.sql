-- 0001_initial.sql — equilibrium schema as of M5.E1.
--
-- Captures the schema produced by every active stack (operator + 5 testers)
-- on :v0.20 as of 2026-05-08. After this migration runs against a fresh
-- DB, the result matches the post-init shape that ``scripts/init_db.py``
-- + ``findajob.onboarding.session_store.migrate_schema`` together produced
-- before M5.
--
-- This file is **append-only**. Never edit it after it has been applied
-- to any stack. Future schema changes ship as ``0002_*.sql``,
-- ``0003_*.sql``, etc.
--
-- ── Edit history (#1176) ──────────────────────────────────────────────────
--
-- The paragraph above was not honoured: this file was edited after it shipped,
-- four times, each time to change a CHECK list in the ``jobs`` table:
--
--   * ``ca64cb5`` added ``not_selected`` to the ``stage`` list;
--   * ``3fa1d4f`` added ``briefing_ready`` to the ``stage`` list;
--   * ``e6b4a6d`` removed ``needs_info`` from the ``score_status`` list;
--   * ``6e0dcbd`` added ``withdrawn_fallback`` to the ``stage`` list.
--
-- (``7bc0f69`` also edited this header, comments only.) Start-up hooks then
-- rebuilt live tables from this text, until #1176 replaced them with numbered
-- migrations. ``0017_rebuild_jobs.sql`` now defines the ``jobs`` table every
-- database ends with; the CHECK lists below hold only until 0017 runs. Do not
-- edit this file again: ship a new numbered migration
-- (see ``migrations/README.md``).
--
-- Idempotency: every CREATE statement uses ``IF NOT EXISTS`` so re-running
-- is safe (legacy stacks have already had these tables created via the
-- pre-M5 path, and the M5 heuristic stamps them at version 1 without
-- ever running this file). Fresh installs run this file exactly once.
--
-- ── Intentionally-absent columns (production drift, #560) ─────────────────
--
-- The operator's pre-M5 production stack's jobs table carries two columns
-- that this file deliberately omits because both are dead:
--
--   * ``company_signal TEXT DEFAULT ''``  — deprecated in commit ``bd59e3c``;
--     0 rows populated in production. Never re-introduced.
--   * ``feedback_version TEXT``           — soft-dead (196/~15k rows
--     populated historically; no current code path reads or writes it).
--
-- Both surfaced when M6 (#555) verified the operator's ``jobs.stage`` CHECK
-- against this file. ``git grep`` across ``src/``, ``scripts/``, ``tests/``
-- returns zero references for either name.
--
-- Treatment per #560 was to leave the columns in place on existing stacks and
-- document the drift here. #1176 reverses that (operator ruling, 2026-11-29):
-- ``0017_rebuild_jobs.sql`` copies an explicit list of the canonical columns, so
-- it drops ``company_signal`` and ``feedback_version`` from any database that
-- still has them. Fresh installs never had them. Anyone who wants the
-- ``feedback_version`` values must export them before upgrading.
--
-- If a future feature wants to revive either column, the right move is a
-- new numbered migration (``ALTER TABLE jobs ADD COLUMN ... IF NOT EXISTS``
-- via PRAGMA pre-check) — never edit this file.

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
    score_status TEXT CHECK(score_status IN ('scored', 'manual_review')),
    score_flag_reason TEXT,
    remote_status TEXT DEFAULT 'Unknown',

    network_depth INTEGER DEFAULT 0,
    known_contacts TEXT DEFAULT '',
    stage TEXT DEFAULT 'discovered' CHECK(stage IN (
        'discovered', 'enriched', 'scored', 'manual_review',
        'prep_in_progress', 'briefing_ready', 'materials_drafted', 'waitlisted', 'applied',
        'response_received', 'interview', 'offer', 'rejected',
        'not_selected', 'withdrawn', 'withdrawn_fallback'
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
    -- Per-tester credentials (#339).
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
