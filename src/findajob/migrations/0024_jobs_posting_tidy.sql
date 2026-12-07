-- 0024_jobs_posting_tidy.sql — two columns on jobs that cache a tidied copy of a posting (#1512).
--
-- The change is additive and has no backfill. jd_clean_md holds the Markdown a small model
-- laid out from raw_jd_text, and stays NULL until a user opens the posting. jd_clean_key holds
-- the cache key of the posting text that copy was made from (a format version and a hash of
-- raw_jd_text). A row whose key is current and whose jd_clean_md is NULL means a tidy was tried
-- and gave no usable result; it is not retried. A changed raw_jd_text no longer matches the key,
-- so no writer of raw_jd_text needs a change. Neither column has a default, and no stage,
-- folder or other column changes. raw_jd_text stays the single source for scoring and prep.
--
-- A later rebuild of jobs must carry these two columns in its CREATE TABLE and its
-- INSERT ... SELECT. The runner wraps this file in a transaction, so it has no BEGIN,
-- COMMIT or PRAGMA. Comments stay outside the statements.

ALTER TABLE jobs ADD COLUMN jd_clean_md TEXT;
ALTER TABLE jobs ADD COLUMN jd_clean_key TEXT;
