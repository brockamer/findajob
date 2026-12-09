-- 0025_rapidapi_quota.sql — RapidAPI request quota guard state (#1094).
--
-- One row per RapidAPI host and key fingerprint (a short SHA-256 prefix of the key, never
-- the key). It holds the last quota headers seen, the time of the last 2xx answer, this
-- instance's request count for the current quota period and when that period ends, and
-- the once-per-period markers for the pause notice, the 80% warning and the daily usage
-- event. findajob.fetchers.rapidapi_quota_store reads and writes it; the rules live in
-- findajob.fetchers.rapidapi_quota. Times are naive UTC 'YYYY-MM-DD HH:MM:SS';
-- usage_logged_on is a local 'YYYY-MM-DD'.
--
-- A plain CREATE TABLE: a database at version 24 cannot already have this table. No
-- BEGIN, COMMIT or PRAGMA belongs in this file, and comments stay outside the statement.

CREATE TABLE rapidapi_quota (
    host                TEXT NOT NULL,
    key_fp              TEXT NOT NULL,
    hdr_limit           INTEGER,
    hdr_remaining       INTEGER,
    hdr_reset_at        TEXT,
    hdr_seen_at         TEXT,
    last_success_at     TEXT,
    period_started_at   TEXT,
    period_end          TEXT,
    period_count        INTEGER NOT NULL DEFAULT 0,
    period_refused      INTEGER NOT NULL DEFAULT 0,
    period_unfilled     INTEGER NOT NULL DEFAULT 0,
    paused_announced_at TEXT,
    warned_at           TEXT,
    usage_logged_on     TEXT,
    PRIMARY KEY (host, key_fp)
);
