-- #1523: preps waiting for a free slot, one row per job. A row with no hold_reason is in
-- line, a row with one is held until the user starts it. id is the order. The trigger takes
-- a job's row out when the job changes stage or is archived, in the writer's own
-- transaction; manual_review to scored is exempt because research is valid from both.
-- A migration that rebuilds jobs or prep_queue must handle the trigger (see README.md).
CREATE TABLE prep_queue (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id      TEXT NOT NULL UNIQUE,
    action      TEXT NOT NULL CHECK (action IN ('research', 'write', 'redo', 'bring_back')),
    queued_at   TEXT NOT NULL DEFAULT (datetime('now')),
    hold_reason TEXT CHECK (hold_reason IN ('budget', 'credit'))
);
CREATE TRIGGER prep_queue_leave AFTER UPDATE OF stage, archived_at ON jobs
WHEN NEW.archived_at IS NOT NULL
  OR (NEW.stage IS NOT OLD.stage AND NOT (OLD.stage = 'manual_review' AND NEW.stage = 'scored'))
BEGIN
    DELETE FROM prep_queue WHERE job_id = NEW.id;
END;
