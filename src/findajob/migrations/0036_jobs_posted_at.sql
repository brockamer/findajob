-- 0036_jobs_posted_at.sql — when a job was posted, as its source says (#1135).
--
-- jobs.created_at stays the time findajob found the job. posted_at is a naive UTC
-- "YYYY-MM-DD HH:MM:SS", as findajob.posted.stamp writes it. NULL is a job whose source gives no
-- posting date, or one found before this column.
--
-- The change is additive: no row is rewritten and there is no backfill. A later rebuild of jobs must
-- carry this column in its CREATE TABLE and its INSERT ... SELECT. No BEGIN, COMMIT or PRAGMA belongs
-- in this file, and comments stay outside the statements.

ALTER TABLE jobs ADD COLUMN posted_at TEXT;
