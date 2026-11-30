-- 0019_paused_status.sql — background_tasks and speculative_requests can be 'paused' (#1355).
--
-- Work stopped by the free daily limit is recorded as paused, not failed: it
-- resumes later and nothing in it is lost. Only the ``status`` CHECK lists
-- change. The ``kind`` list of background_tasks is carried over exactly as 0014
-- left it, and every column of speculative_requests is carried over by name.
--
-- SQLite cannot alter a CHECK, so each table is rebuilt in the documented order
-- (see ``migrations/README.md``): create the new table, copy the rows by name,
-- carry the AUTOINCREMENT counter, drop the old table, rename the new one into
-- place, recreate the indexes. The NEW table is renamed, never the old one. The
-- runner switches foreign_keys off around the pass. No BEGIN, COMMIT or PRAGMA
-- belongs in this file, and comments stay outside the statements.

CREATE TABLE background_tasks_new (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id TEXT NOT NULL,
    kind TEXT NOT NULL CHECK(kind IN ('prep', 'prep_phase_b', 'interview_prep', 'speculative_research', 'podcast', 'study_guide', 'flashcards')),
    started_at TEXT NOT NULL DEFAULT (datetime('now')),
    finished_at TEXT,
    status TEXT NOT NULL DEFAULT 'running' CHECK(status IN ('running', 'succeeded', 'failed', 'paused')),
    error_message TEXT,
    pid INTEGER
);

INSERT INTO background_tasks_new (id, job_id, kind, started_at, finished_at, status, error_message, pid)
    SELECT id, job_id, kind, started_at, finished_at, status, error_message, pid FROM background_tasks;

-- Carry the AUTOINCREMENT counter: it can be ahead of max(id) after deletes.
DELETE FROM sqlite_sequence WHERE name = 'background_tasks_new';
INSERT INTO sqlite_sequence (name, seq)
    SELECT 'background_tasks_new', seq FROM sqlite_sequence WHERE name = 'background_tasks';

DROP TABLE background_tasks;
ALTER TABLE background_tasks_new RENAME TO background_tasks;

CREATE INDEX idx_background_tasks_job_id ON background_tasks(job_id);
CREATE INDEX idx_background_tasks_status_kind ON background_tasks(status, kind);

CREATE TABLE speculative_requests_new (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    company TEXT NOT NULL,
    hint TEXT,
    personal_notes TEXT,
    status TEXT NOT NULL DEFAULT 'researching' CHECK(status IN (
        'researching', 'ready_for_review', 'approved', 'trashed', 'failed', 'paused'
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

INSERT INTO speculative_requests_new (id, company, hint, personal_notes, status, error_message, briefing_md, role_cards_json, briefing_folder, submitted_at, research_completed_at, approved_at, approved_role_count, briefing_prompt_version, synth_prompt_version)
    SELECT id, company, hint, personal_notes, status, error_message, briefing_md, role_cards_json, briefing_folder, submitted_at, research_completed_at, approved_at, approved_role_count, briefing_prompt_version, synth_prompt_version FROM speculative_requests;

-- Carry the AUTOINCREMENT counter: it can be ahead of max(id) after deletes.
DELETE FROM sqlite_sequence WHERE name = 'speculative_requests_new';
INSERT INTO sqlite_sequence (name, seq)
    SELECT 'speculative_requests_new', seq FROM sqlite_sequence WHERE name = 'speculative_requests';

DROP TABLE speculative_requests;
ALTER TABLE speculative_requests_new RENAME TO speculative_requests;

CREATE INDEX idx_speculative_status ON speculative_requests(status);
CREATE INDEX idx_speculative_company_submitted ON speculative_requests(company, submitted_at);
