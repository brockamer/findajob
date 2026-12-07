-- 0022_archive_flag.sql — two columns on jobs for the archive flag (#1465).
--
-- The change is additive and has no backfill. archived_at is NULL for a job that is not
-- archived; when set it holds an ISO-8601 UTC timestamp. archive_batch is NULL for a job
-- archived one at a time; the start-fresh sweep (#1466) writes one id shared by every job
-- it archives in a single run. Neither column has a default, and no stage, folder or other
-- column changes.
--
-- A later rebuild of jobs must carry these two columns in its CREATE TABLE and its
-- INSERT ... SELECT. The runner wraps this file in a transaction, so it has no BEGIN,
-- COMMIT or PRAGMA. Comments stay outside the statements.

ALTER TABLE jobs ADD COLUMN archived_at TEXT;
ALTER TABLE jobs ADD COLUMN archive_batch TEXT;
