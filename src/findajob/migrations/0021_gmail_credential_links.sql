-- 0021_gmail_credential_links.sql — single-use links for entering a Gmail app password (#1077).
--
-- One row per link the operator creates. A mailbox owner opens the link and enters their
-- own app password, so the operator never sees it. The table stores a SHA-256 hash of the
-- token (never the token), the sender allowlist the link will install, and the link's
-- state: used_at (redeemed), revoked_at with revoked_reason (cancelled), expires_at, and
-- two counters for the attempt caps (attempts = every password check, failed_attempts =
-- rejected passwords only). The valid revoked_reason values are checked in Python
-- (findajob.gmail_credential_links), not by a CHECK, so adding a reason never needs a
-- table rebuild.
--
-- A plain CREATE TABLE: a database at version 20 cannot already have this table. No
-- BEGIN, COMMIT or PRAGMA belongs in this file, and comments stay outside the statement.

CREATE TABLE gmail_credential_links (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    token_hash       TEXT NOT NULL UNIQUE,
    sender_allowlist TEXT NOT NULL,
    created_at       TEXT NOT NULL DEFAULT (datetime('now')),
    expires_at       TEXT NOT NULL,
    used_at          TEXT,
    revoked_at       TEXT,
    revoked_reason   TEXT,
    attempts         INTEGER NOT NULL DEFAULT 0,
    failed_attempts  INTEGER NOT NULL DEFAULT 0
);
