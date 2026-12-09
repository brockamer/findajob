-- 0027_dead_boards.sql — one row per dead feed_urls.txt line (#1473).
--
-- A company job board line in config/feed_urls.txt can stop answering. Triage records each
-- dead line here, tries to find the company's new board address, and either repairs the line
-- or tells the operator once. findajob.fetchers.dead_boards_store is the only reader and
-- writer of this table.
--
-- address is the URL part of the feed_urls.txt line as written (the text before any '#'
-- comment, stripped) and the key. kind is the board kind taken from that URL: greenhouse,
-- lever, ashby, workday or gem. company is the line's inline comment when it is a plausible
-- company name, or NULL when the line has none; a repair replaces it with the verified
-- provider name (mark_repaired). resolve_outcome is NULL until a
-- resolve has run, then one of: none_found, unverified, ambiguous, unreachable, unsupported
-- (a kind findajob cannot resolve, set when the row is first recorded). repaired_to is the new
-- board URL once the line was rewritten; a row with repaired_to set waits for the health
-- check's NOTE and is not pruned until then. alerted_at is when the operator was told.
-- Times are naive UTC 'YYYY-MM-DD HH:MM:SS'.
--
-- The table is safe to lose: the next triage run records every dead line again. A plain
-- CREATE TABLE: a database at version 26 cannot already have this table. No BEGIN, COMMIT or
-- PRAGMA belongs in this file, and comments stay outside the statement.

CREATE TABLE dead_boards (
    address         TEXT PRIMARY KEY,
    kind            TEXT NOT NULL,
    company         TEXT,
    first_dead_at   TEXT NOT NULL,
    last_dead_at    TEXT NOT NULL,
    last_resolve_at TEXT,
    resolve_outcome TEXT,
    alerted_at      TEXT,
    repaired_to     TEXT,
    repaired_at     TEXT
);
