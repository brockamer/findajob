-- 0023_jobs_company_title_index.sql — an expression index on jobs for the sibling rule (#1461).
--
-- DASHBOARD_BASE_WHERE (web/new_matches.py) hides a job when an applied, interview, offer or
-- not_selected job has the same company and title. It compares LOWER(TRIM(company)) and
-- LOWER(TRIM(title)) for every candidate row, so SQLite scanned the whole stage list for each
-- one. This index lets it look the pair up instead. The two expressions must be written exactly
-- as the query writes them (LOWER(TRIM(<column>)), in this order), or SQLite does not use the
-- index. tests/test_migration_0023_company_title_index.py checks the query plan.
--
-- The change is additive: no column, row or query changes. The runner wraps this file in a
-- transaction, so it has no BEGIN, COMMIT or PRAGMA. Comments stay outside the statements.

CREATE INDEX IF NOT EXISTS idx_jobs_company_title_norm ON jobs(LOWER(TRIM(company)), LOWER(TRIM(title)));
