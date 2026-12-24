-- 0034_prep_queue_agreed.sql — a queued Redo remembers what the user agreed to (#1584).
--
-- agreed is 'research' when the click was told that only the research is done again, and 'all' when it was
-- told that the drafts are deleted. NULL is a row of another action, or a Redo that a version without this
-- column put in the queue. findajob.prep_queue stays the only writer.
--
-- The change is additive: no row is rewritten, and the prep_queue_leave trigger names only job_id. No BEGIN,
-- COMMIT or PRAGMA belongs in this file, and comments stay outside the statements.

ALTER TABLE prep_queue ADD COLUMN agreed TEXT CHECK (agreed IN ('research', 'all'));
