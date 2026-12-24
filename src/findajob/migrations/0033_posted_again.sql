-- 0033_posted_again.sql — a closed job comes back when a board lists it again (#1485).
--
-- posted_again_at is when findajob brought the job back from the archive; a later closing clears it.
-- text_is_older is 1 once the job took over a new posting address, because the stored posting text is
-- then of an earlier posting; it returns to 0 only when the user replaces that text.
-- findajob.posting_checks stays the only writer. Times are naive UTC 'YYYY-MM-DD HH:MM:SS'.
--
-- The change is additive: no row is rewritten. No BEGIN, COMMIT or PRAGMA belongs in this file, and
-- comments stay outside the statements.

ALTER TABLE posting_checks ADD COLUMN posted_again_at TEXT;
ALTER TABLE posting_checks ADD COLUMN text_is_older INTEGER NOT NULL DEFAULT 0;
