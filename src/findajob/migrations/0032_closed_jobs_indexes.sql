-- 0032_closed_jobs_indexes.sql — two indexes for archiving the jobs whose posting closed (#1485).
--
-- Next steps asks on every load which closed jobs can be archived, and the archive lists ask which
-- batches still hold a job. A jobs row also holds the whole posting text, stored before the columns
-- those reads need, so reading the table for them is slow with a large database.
--
-- idx_jobs_closed holds every jobs column of actions.CLOSED_JOBS_SQL, by id. Without ANALYZE,
-- which the app never runs, SQLite prefers the unique index on id, so actions names this one with
-- INDEXED BY: do not drop it. A column that condition starts to use has to be added here (in a new
-- migration). It is not partial.
-- It cannot hold only the closed jobs: posting_checks has the closed mark, and an index sees one table.
-- Holding only the jobs that are not archived works for this read, but then SQLite also picks the index
-- for the All jobs lists and fetches every row through it in id order, which is slower than the scan.
-- idx_jobs_archive_batch holds only the jobs archived as part of a batch.
-- tests/test_migration_0032_closed_jobs_indexes.py checks the query plans.
--
-- The change is additive: no column or row changes. Creating the indexes reads the jobs table twice.
-- The runner wraps this file in a transaction, so it has no BEGIN, COMMIT or PRAGMA.

CREATE INDEX IF NOT EXISTS idx_jobs_closed ON jobs(id, stage, archived_at, dupe_of, synthetic);
CREATE INDEX IF NOT EXISTS idx_jobs_archive_batch ON jobs(archive_batch, archived_at) WHERE archive_batch IS NOT NULL;
