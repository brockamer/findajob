-- 0018_scorer_shadow_loop.sql — three columns on jobs for the scorer's learning trial (#1337).
--
-- The change is additive and has no backfill. Rows scored before the upgrade keep
-- llm_relevance_score NULL; relevance_score is untouched. shadow_adjustment defaults
-- to 0 (no adjustment) and shadow_evidence is free text, NULL until the trial writes it.
--
-- A later rebuild of jobs must carry these three columns in its CREATE TABLE and its
-- INSERT ... SELECT. The runner wraps this file in a transaction, so it has no BEGIN,
-- COMMIT or PRAGMA. Comments stay outside the statements.

ALTER TABLE jobs ADD COLUMN llm_relevance_score INTEGER;
ALTER TABLE jobs ADD COLUMN shadow_adjustment INTEGER NOT NULL DEFAULT 0;
ALTER TABLE jobs ADD COLUMN shadow_evidence TEXT;
