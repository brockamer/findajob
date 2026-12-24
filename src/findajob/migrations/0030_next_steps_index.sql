-- 0030_next_steps_index.sql — one index that holds what the slow Next steps reads need (#1593).
--
-- Next steps counts the jobs behind each All jobs chip, finds the scored jobs that keep a briefing,
-- and builds the queue of new matches. The first two read a few short columns of very many rows, and
-- a jobs row also holds the whole posting text, so SQLite went through most of the file. This index
-- holds every column those two reads need from each job, so they scan the index and not the table.
-- One part of the counts still reads table rows: the check of a good match against jobs with the same
-- company and title, which goes through idx_jobs_company_title_norm (0023). The queue uses the first
-- two columns to go straight to the matches.
--
-- A column those scans start to use has to be added here (in a new migration), or SQLite goes back to
-- the table. tests/test_migration_0030_next_steps_index.py checks the query plans.
--
-- The change is additive: no column or row changes. SQLite also picks this index for other queries on
-- stage, so a query whose row order matters needs its own ORDER BY. Creating the index reads the jobs table
-- once. The runner wraps this file in a transaction, so it has no BEGIN, COMMIT or PRAGMA.

CREATE INDEX IF NOT EXISTS idx_jobs_next_steps ON jobs(stage, relevance_score, dupe_of, archived_at, prep_folder_path, fingerprint, id, company, title);
