-- 0016_notes_history_job_id_text.sql — notes_history.job_id is TEXT, its FK names jobs (#1176).
--
-- ``jobs.id`` is TEXT, but 0004 declared the referencing ``job_id`` as INTEGER.
-- Under INTEGER affinity a numeric-looking id such as '0123' is stored as the
-- integer 123, which no longer equals the job's id. Every id the app writes is
-- non-numeric text today, so no stored value should have been coerced; this
-- migration makes the column match its parent anyway.
--
-- Separately, the old start-up hooks rebuilt ``jobs`` by renaming it away first.
-- Since SQLite 3.26 a rename rewrites other tables' REFERENCES clauses, so a live
-- ``notes_history`` can name a dropped alias such as "_jobs_pre_withdrawn_fallback"
-- instead of ``jobs``. This rebuild re-points the reference at ``jobs``.
--
-- Rebuild order, per SQLite's documented procedure: create the new table, copy
-- the rows by name with job_id cast to TEXT (lossless for text values), carry the
-- AUTOINCREMENT counter, drop the old table, rename the new one into place,
-- recreate the index. The NEW table is renamed, never the old one. The runner
-- switches foreign_keys off around the whole pass; a PRAGMA inside this
-- transaction does nothing. No BEGIN, COMMIT or PRAGMA belongs in this file.
-- Comments stay outside the statements, since SQLite stores comments inside a
-- statement in sqlite_master.

CREATE TABLE notes_history_new (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id TEXT NOT NULL REFERENCES jobs(id),
    notes TEXT,
    updated_at TEXT NOT NULL DEFAULT (datetime('now')),
    author TEXT NOT NULL DEFAULT 'operator'
);

INSERT INTO notes_history_new (id, job_id, notes, updated_at, author)
    SELECT id, CAST(job_id AS TEXT), notes, updated_at, author FROM notes_history;

-- Carry the AUTOINCREMENT counter: it can be ahead of max(id) after deletes.
DELETE FROM sqlite_sequence WHERE name = 'notes_history_new';
INSERT INTO sqlite_sequence (name, seq)
    SELECT 'notes_history_new', seq FROM sqlite_sequence WHERE name = 'notes_history';

DROP TABLE notes_history;
ALTER TABLE notes_history_new RENAME TO notes_history;

CREATE INDEX idx_notes_history_job_updated ON notes_history(job_id, updated_at DESC);
