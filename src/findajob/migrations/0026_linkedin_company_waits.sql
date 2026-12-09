-- 0026_linkedin_company_waits.sql — LinkedIn alert rows waiting for their company (#1529).
--
-- A LinkedIn job-alert email can give a row with a title but no company. Triage asks the
-- LinkedIn get for the company before it stores such a row. When the get gives no company,
-- the row waits here instead of being rejected, and each later triage run asks again. A
-- waiting row is not a job: no list, count or stage reads this table.
-- findajob.triage.company_waits reads and writes it. url is the alert's job URL; api_id is
-- the LinkedIn job id taken from that URL. tries counts only the answers LinkedIn gave
-- about this row (no company, an error about the row, or not found); last_outcome is the outcome of
-- the last get. Times are naive UTC 'YYYY-MM-DD HH:MM:SS'.
--
-- A plain CREATE TABLE: a database at version 25 cannot already have this table. No
-- BEGIN, COMMIT or PRAGMA belongs in this file, and comments stay outside the statement.

CREATE TABLE linkedin_company_waits (
    url           TEXT PRIMARY KEY,
    title         TEXT NOT NULL,
    location      TEXT NOT NULL DEFAULT '',
    api_id        TEXT NOT NULL,
    first_seen_at TEXT NOT NULL,
    tries         INTEGER NOT NULL DEFAULT 0,
    last_try_at   TEXT,
    last_outcome  TEXT
);
