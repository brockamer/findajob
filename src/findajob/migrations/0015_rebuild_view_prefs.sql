-- 0015_rebuild_view_prefs.sql — one canonical view_prefs for every DB (#1176).
--
-- 0005 was edited after it shipped to add the ``fallback`` tab to the CHECK,
-- and a start-up hook rebuilt live tables from the edited text. That hook is
-- gone; every database, fresh or old, runs these statements and ends with the
-- same table, ``cols_ordered`` (0013) included. A later change to the CHECK
-- needs a new numbered migration (see ``migrations/README.md``), never an edit
-- of this file.
--
-- SQLite cannot alter a CHECK, so the table is rebuilt in the documented order:
-- create the new table, copy the rows by name, drop the old table, rename the
-- new one into place. The NEW table is renamed, never the old one. The runner
-- switches foreign_keys off around the whole pass; a PRAGMA inside this
-- transaction does nothing. No BEGIN, COMMIT or PRAGMA belongs in this file.
-- Comments stay outside the statements, since SQLite stores comments inside a
-- statement in sqlite_master. The table has no indexes beyond its primary key
-- and no AUTOINCREMENT counter to carry.

CREATE TABLE view_prefs_new (
    tab TEXT PRIMARY KEY CHECK (tab IN (
        'dashboard','applied','review','waitlist','fallback',
        'rejected','not_selected','archive'
    )),
    query_string TEXT NOT NULL,
    updated_at TEXT NOT NULL DEFAULT (datetime('now')),
    cols_ordered INTEGER NOT NULL DEFAULT 0
);

INSERT INTO view_prefs_new (tab, query_string, updated_at, cols_ordered)
    SELECT tab, query_string, updated_at, cols_ordered FROM view_prefs;

DROP TABLE view_prefs;
ALTER TABLE view_prefs_new RENAME TO view_prefs;
