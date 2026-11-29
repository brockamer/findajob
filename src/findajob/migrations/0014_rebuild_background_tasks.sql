-- 0014_rebuild_background_tasks.sql — one canonical background_tasks for every DB (#1176).
--
-- 0002 was edited after it shipped to widen the ``kind`` CHECK (``prep_phase_b``,
-- ``podcast``, ``study_guide``, ``flashcards``), and start-up hooks rebuilt live
-- tables from the edited text. This migration replaces those hooks: every
-- database, fresh or old, runs the same statements and ends with the same table.
-- The CHECK list below is the canonical one. A later change to it needs a new
-- numbered migration (see ``migrations/README.md``), never an edit of this file.
--
-- SQLite cannot alter a CHECK, so the table is rebuilt in the documented order:
-- create the new table, copy the rows by name, carry the AUTOINCREMENT counter,
-- drop the old table, rename the new one into place, recreate the indexes. The
-- NEW table is renamed, never the old one: renaming an old table away would
-- rewrite other tables' references to it. The runner switches foreign_keys off
-- around the whole pass, because a PRAGMA inside this transaction does nothing.
-- No BEGIN, COMMIT or PRAGMA belongs in this file. Comments stay outside the
-- statements, since SQLite stores comments inside a statement in sqlite_master.

CREATE TABLE background_tasks_new (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id TEXT NOT NULL,
    kind TEXT NOT NULL CHECK(kind IN ('prep', 'prep_phase_b', 'interview_prep', 'speculative_research', 'podcast', 'study_guide', 'flashcards')),
    started_at TEXT NOT NULL DEFAULT (datetime('now')),
    finished_at TEXT,
    status TEXT NOT NULL DEFAULT 'running' CHECK(status IN ('running', 'succeeded', 'failed')),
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
