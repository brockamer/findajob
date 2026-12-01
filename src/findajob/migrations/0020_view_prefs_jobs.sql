-- 0020_view_prefs_jobs.sql — view_prefs accepts the ``jobs`` key (#1403).
--
-- The All jobs list at /jobs/ remembers the row choices of each chip ("Show on
-- each row" and Compact) in one view_prefs row keyed ``jobs``. The tab CHECK
-- lists the board's eight tabs and nothing else, so it gains ``jobs``. Every
-- existing row is copied unchanged.
--
-- SQLite cannot alter a CHECK, so the table is rebuilt in the documented order
-- (the same recipe as 0015, see ``migrations/README.md``): create the new table,
-- copy the rows by name, drop the old table, rename the new one into place. The
-- NEW table is renamed, never the old one. The runner switches foreign_keys off
-- around the whole pass; a PRAGMA inside this transaction does nothing. No
-- BEGIN, COMMIT or PRAGMA belongs in this file. Comments stay outside the
-- statements, since SQLite stores comments inside a statement in sqlite_master.
-- The table has no indexes beyond its primary key and no AUTOINCREMENT counter
-- to carry.

CREATE TABLE view_prefs_new (
    tab TEXT PRIMARY KEY CHECK (tab IN (
        'dashboard','applied','review','waitlist','fallback',
        'rejected','not_selected','archive','jobs'
    )),
    query_string TEXT NOT NULL,
    updated_at TEXT NOT NULL DEFAULT (datetime('now')),
    cols_ordered INTEGER NOT NULL DEFAULT 0
);

INSERT INTO view_prefs_new (tab, query_string, updated_at, cols_ordered)
    SELECT tab, query_string, updated_at, cols_ordered FROM view_prefs;

DROP TABLE view_prefs;
ALTER TABLE view_prefs_new RENAME TO view_prefs;
