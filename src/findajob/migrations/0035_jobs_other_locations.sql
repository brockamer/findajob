-- 0035_jobs_other_locations.sql — the other places a job is open in (#1637).
--
-- jobs.location stays the first place a board lists. The fingerprint is made from it, so it never
-- holds more. other_locations holds the rest, one place per line, as findajob.places.pack writes them.
-- NULL is a job with one place, or one found before this column. Code that decides whether two
-- postings are the same job never reads this column.
--
-- The change is additive: no row is rewritten and there is no backfill. A later rebuild of jobs must
-- carry this column in its CREATE TABLE and its INSERT ... SELECT. No BEGIN, COMMIT or PRAGMA belongs
-- in this file, and comments stay outside the statements.

ALTER TABLE jobs ADD COLUMN other_locations TEXT;
