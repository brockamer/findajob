-- 0017_rebuild_jobs.sql — one canonical jobs table for every DB (#1176).
--
-- 0001 was edited four times after it shipped to change the ``stage`` and
-- ``score_status`` CHECK lists (``not_selected`` and ``briefing_ready`` and
-- ``withdrawn_fallback`` added, ``needs_info`` removed), and start-up hooks
-- rebuilt live tables from the edited
-- text. Those hooks are gone. Every database, fresh or old, runs the statements
-- below and ends with the same table. The CHECK lists below are the canonical
-- ones; a later change to them needs a new numbered migration (see
-- ``migrations/README.md``), never an edit of this file.
--
-- The old hooks left damage that this rebuild also repairs:
--   * ``notes_history`` could name a dropped alias instead of ``jobs``
--     (repaired by 0016, which runs first);
--   * ``gdrive_folder_url`` and ``network_depth`` (dropped by 0009 and 0010) were
--     added back by a late hook rebuild; the column list below leaves them out;
--   * ``company_signal`` and ``feedback_version``, two columns from before the
--     migration runner that no code reads, are left out the same way. This
--     reverses the #560 note in 0001's header (operator ruling, 2026-11-29).
--
-- A database that still holds a ``needs_info`` score_status is refused before this
-- file runs (``findajob.db.migrate._refuse_needs_info_rows``): the canonical CHECK
-- rejects the value, and mapping it would silently change scoring state (#498).
--
-- Rebuild order, per SQLite's documented procedure: create the new table, copy the
-- rows by name, drop the old table, rename the new one into place, recreate the
-- indexes. The NEW table is renamed, never the old one. The runner switches
-- foreign_keys off around the whole pass; a PRAGMA inside this transaction does
-- nothing. No BEGIN, COMMIT or PRAGMA belongs in this file. Comments stay outside
-- the statements, since SQLite stores comments inside a statement in sqlite_master.
-- ``jobs`` has no AUTOINCREMENT counter to carry.

CREATE TABLE jobs_new (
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
    fit_score REAL,
    probability_score REAL,
    user_notes TEXT DEFAULT '',
    created_at TEXT DEFAULT (datetime('now')),
    updated_at TEXT DEFAULT (datetime('now')),
    dupe_of TEXT DEFAULT '',
    synthetic INTEGER NOT NULL DEFAULT 0,
    speculative_briefing_folder TEXT,
    company_tier TEXT DEFAULT 'unknown',
    scored_by TEXT DEFAULT ''
);

INSERT INTO jobs_new (id, fingerprint, loose_fingerprint, url, title, company, location, source, raw_jd_text, relevance_score, interview_likelihood, strengths_alignment, industry_sector, comp_estimate, ai_notes, score_status, score_flag_reason, remote_status, known_contacts, stage, stage_updated, status, apply_flag, reject_reason, prep_folder_path, fit_score, probability_score, user_notes, created_at, updated_at, dupe_of, synthetic, speculative_briefing_folder, company_tier, scored_by)
    SELECT id, fingerprint, loose_fingerprint, url, title, company, location, source, raw_jd_text, relevance_score, interview_likelihood, strengths_alignment, industry_sector, comp_estimate, ai_notes, score_status, score_flag_reason, remote_status, known_contacts, stage, stage_updated, status, apply_flag, reject_reason, prep_folder_path, fit_score, probability_score, user_notes, created_at, updated_at, dupe_of, synthetic, speculative_briefing_folder, company_tier, scored_by FROM jobs;

DROP TABLE jobs;
ALTER TABLE jobs_new RENAME TO jobs;

CREATE INDEX idx_jobs_fingerprint ON jobs(fingerprint);
CREATE INDEX idx_jobs_loose_fingerprint ON jobs(loose_fingerprint);
CREATE INDEX idx_jobs_stage ON jobs(stage);
CREATE INDEX idx_jobs_apply_flag ON jobs(apply_flag);
CREATE INDEX idx_jobs_updated ON jobs(updated_at);
CREATE INDEX idx_jobs_company_tier ON jobs(company_tier);
CREATE INDEX idx_jobs_scored_by ON jobs(scored_by);
