-- 0029_posting_checks.sql — what each company board still lists, for jobs already stored (#1485).
--
-- The daily search downloads each followed company board. posting_checks holds one row per job that
-- a board has listed: the board, when the job's current unbroken stay there started (first_seen_at),
-- when it was last seen there, when it was first missing (missed_at) and when it counted as closed
-- (closed_at). A sighting creates the row, clears both marks, and restarts the stay after a move to
-- another board or an absence. A job with no row was never seen on a board, so no miss counts for it.
-- These are observations: no row changes a job's stage or score. findajob.posting_checks is the only
-- writer. Times are naive UTC 'YYYY-MM-DD HH:MM:SS'.
--
-- The table is safe to lose: later searches rebuild it, though a posting that closed before the loss
-- gets no label. Plain CREATE TABLE: a database at version 28 cannot already have it. No BEGIN,
-- COMMIT or PRAGMA belongs in this file, and comments stay outside the statements.

CREATE TABLE posting_checks (
    job_id        TEXT PRIMARY KEY,
    board         TEXT NOT NULL,
    first_seen_at TEXT NOT NULL,
    last_seen_at  TEXT NOT NULL,
    missed_at     TEXT,
    closed_at     TEXT,
    CHECK (closed_at IS NULL OR missed_at IS NOT NULL)
);
CREATE INDEX idx_posting_checks_board ON posting_checks (board);
