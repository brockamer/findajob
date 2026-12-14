-- 0028_title_rule_audit.sql — the scorer's spot checks of title-rule rejects (#1474).
--
-- A Stage-1 title rule hides jobs from the scorer. findajob sometimes sends a few of those jobs to
-- the LLM scorer anyway, to see whether a rule hides good matches. title_rule_checks holds one row
-- per completed check: the rule (category and stripped pattern), the score, and the scorer's whole
-- answer as JSON. title_rule_decisions holds one row per user decision on a rule (kept or removed);
-- only checks newer than a rule's latest decision count. findajob.title_rule_audit is the only
-- reader and writer. Nothing in scoring, the shadow loop or feedback_log reads either table.
-- Times are naive UTC 'YYYY-MM-DD HH:MM:SS'.
--
-- Both tables are safe to lose: a lost check only delays a flag, and a lost decision can ask again
-- about a rule the user kept. Plain CREATE TABLE: a database at version 27 cannot already have
-- them. No BEGIN, COMMIT or PRAGMA belongs in this file, and comments stay outside the statements.

CREATE TABLE title_rule_checks (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id       TEXT NOT NULL,
    category     TEXT NOT NULL,
    pattern      TEXT NOT NULL,
    audit_score  INTEGER NOT NULL CHECK (audit_score BETWEEN 1 AND 10),
    checked_at   TEXT NOT NULL,
    model        TEXT NOT NULL,
    audit_result TEXT NOT NULL
);
CREATE INDEX idx_title_rule_checks_rule ON title_rule_checks (category, pattern, checked_at);
CREATE INDEX idx_title_rule_checks_time ON title_rule_checks (checked_at);
CREATE TABLE title_rule_decisions (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    category   TEXT NOT NULL,
    pattern    TEXT NOT NULL,
    decision   TEXT NOT NULL CHECK (decision IN ('kept', 'removed')),
    decided_at TEXT NOT NULL
);
CREATE INDEX idx_title_rule_decisions_rule ON title_rule_decisions (category, pattern, decided_at);
