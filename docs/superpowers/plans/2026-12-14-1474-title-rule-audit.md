
# Check title rules against the jobs they hide (#1474) Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Each triage run sends a few jobs that a Stage-1 title rule hid to the job scorer. When a rule keeps hiding jobs the scorer rates as good matches, findajob says so on Next steps and on Learned. One click removes the rule and brings back the checked good matches.

**Architecture:**
- A new module, `findajob.title_rule_audit`, holds:
  - the constants and storage helpers;
  - candidate selection and picking;
  - the run step;
  - the flag query;
  - the restore.
- Migration 0028 adds `title_rule_checks` and `title_rule_decisions`.
- `findajob.scoring` gains `score_job_llm`, an entry point that skips the prefilter and the Stage 1.5 fallback. `score_job` is unchanged.
- The orchestrator runs the audit after the null-score retry, behind the same `paused`/`offline` flags.
- `findajob.user_rules.request_remove_title_rule` becomes the one gate for removing any title rule:
  - it delegates an `auto_added` rule that has an applied proposal to `filter_proposals.revert_proposal_count`;
  - both removal functions call `title_rule_audit.after_rule_removed`, which restores the good matches and records the decision;
  - `request_keep_title_rule` records "Keep hiding them".
- The web layer gets:
  - a Next steps card kind;
  - two plain-form routes under `/learned/title-rules/`;
  - flagged entries and new Undo copy on Learned;
  - a "Checking your rules" line on Spending.

**Tech Stack:** Python 3.12, SQLite migrations, FastAPI + Jinja2 (server-rendered, plain forms), pytest, ruff, mypy.

**Spec:** `docs/superpowers/specs/2026-12-14-1474-title-rule-audit-design.md`

---

## Goal + scope

**Built here.**
- A bounded check of Stage-1 title rejects with the job scorer, at most:
  - 5 per run on a paid scorer;
  - 5 per UTC day on a free scorer.
- Its storage (migration 0028).
- The flag rule: within 90 days and since the rule's latest decision, at least 2 good matches that make up at least a third of the checks.
- The flagged-rule card on Next steps, and flagged rules on Learned › Rules in use.
- **Show these jobs again**, which removes the rule through the widened gate and restores the checked good matches at no cost.
- **Keep hiding them.**
- New Undo copy when good matches would come back.
- The Spending label "Checking your rules".
- The docs.

**Not in scope.**
- Narrowing a rule instead of removing it: #1537 (Low).
- Re-scoring a removed rule's other hidden jobs. It would spend money on a click.
- Checking excluded-employer rejects, location-gate rejects or Stage-2 defaults.
- Any setting for the sample size, the threshold or the window.
- Any change to the All jobs routes or templates (`src/findajob/web/routes/all_jobs.py` and its templates). Another branch owns them. The one shared touch is two entries in `PLAIN_FORM_ROUTES`.

## Global Constraints

**Constants.** Module-level `Final` in `findajob.title_rule_audit`. No env var and no setting.
- `PAID_CHECKS_PER_RUN = 5`: up to 5 checks per run, at most 1 per rule.
- `FREE_CHECKS_PER_UTC_DAY = 5`: the free allowance is 5 minus the free-model calls the check made since 00:00 UTC (the day `free_mode.next_utc_midnight` resets on), never below 0. Every call counts, usable answer or not: the count reads `cost_log` rows with `operation = 'title_rule_audit'`, not stored checks (implementation decision, see Task 9).
- `WINDOW_DAYS = 90`.
- Flagging: `FLAG_MIN_GOOD = 2` and `FLAG_MIN_SHARE = Fraction(1, 3)`, meaning at least 2 checks scored at or above `DASHBOARD_SCORE_MIN` and those make up at least a third of the counted checks.
- `REST_AFTER_CHECKS = 6`: a rule with 6 or more checks in the window and no good match rests (is not picked).

**The score floor.** `DASHBOARD_SCORE_MIN` is imported from `findajob.actions` and never copied as `7`.

**Operation name.** `title_rule_audit` is the `cost_log.operation`. Spending labels it "Checking your rules".

**Events.**
- `title_rule_audit_stopped` carries `reason`, `job_id` and `checked`.
- `title_rule_audit_error` carries `job_id` (absent for an escaped error) and `error`.
- The stop event must not carry a key named `error`, `exception` or `failed`, because `notifications/health_check.py:414` counts such events as errors.

**Voice and copy.**
- findajob speaks as "findajob", never "We".
- No score, number out of ten, pattern or regex appears in UI text. Rule words come only from `learned.rule_words`.
- Every page test calls `assert_plain`.

**Test data.** PII-free and field-neutral. Rules are `\bshift\s+supervisor\b` and `\bfront\s+desk\b`. Titles are "Night Shift Supervisor" and "Shift Supervisor, Community Programs". Companies are "Example Corp" and "Lakeside Supply". Model ids are `openrouter:vendorx/paid-model` and `openrouter:vendorx/model-a:free`.

**Timestamps.** `title_rule_checks.checked_at` and `title_rule_decisions.decided_at` are naive UTC `YYYY-MM-DD HH:MM:SS` (`title_rule_audit.stamp`). "Newer than the latest decision" is a strict `>`.

**Calls go through the transport.** Every LLM call goes through `findajob.llm.openrouter.complete()` via `scoring.score_job_llm`. The cost goes through `log_call(..., operation="title_rule_audit", model=completion.model, cost_usd_override=..., input_tokens_override=..., output_tokens_override=..., success=True)`, the same three overrides and `success=True` as the Phase-2 score row.

**Import direction.**
- `title_rule_audit` imports neither `user_rules` nor `filter_proposals`.
- `user_rules` imports `filter_proposals` and `title_rule_audit`.
- `filter_proposals` imports `title_rule_audit`.
- Rule ids are computed in `user_rules`.

**Commands.**
- Focused tests for each task: `uv run pytest tests/<file>.py -q`.
- Lint and types: `uv run ruff check src/ scripts/ tests/`, `uv run ruff format --check src/ scripts/ tests/`, `uv run mypy src/findajob/`.
- The full suite is not run per task (see the Verification gate).

**Existing assertions.** If an existing assertion fails and this plan does not name it, stop and report it. Do not rewrite it.

**Commits.**
- Conventional Commits. The body says why and ends with `Refs #1474`, followed by:
  ```
  Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>
  Claude-Session: https://claude.ai/code/session_01XwDyUBFNtDVeCnYQi7tNxE
  ```
- Stage files by exact path. Never use `git add -A`.
- The PR body says `Closes #1474` and the PR gets the `migration-required` label.

## Review Focus

These are the five input classes most likely to bite. Each one has a test in the task that owns it.

1. **Which rows count as a title reject (Task 3, Task 4).**
   - The prefilter's title branch runs before the excluded-employer branch, so an excluded employer with a matching title *is* a title reject. It must be dropped by `passes_after_title`.
   - A Stage 1.5 fallback row has `scored_by='prefilter_stage1'` but a completion and different `ai_notes`.
   - Also dropped: synthetic rows, duplicate rows, and rows no longer at score 1 or `stage='scored'` when the audit reads them.
   - Tests: `test_find_candidates_drops_every_row_that_cannot_come_back` and `test_is_title_reject_only_for_the_title_branch` (Task 3), `test_audit_receives_only_title_branch_ids` (Task 4).
2. **Rule identity (Task 3, Task 6).**
   - The same pattern in two categories gives two matching rules, so the job is not a candidate, and removing one copy restores nothing.
   - A padded or repeated entry is one rule, keyed on stripped text but matched with the raw entry.
   - A context suppressor that matches hides the job from no rule.
   - Tests: `test_rules_hiding_identity_cases` (Task 3), `test_a_copy_in_another_category_keeps_the_job_hidden` (Task 6).
3. **The UTC day for free checks (Task 3, Task 4).**
   - A check at 23:59:59 UTC belongs to the previous day.
   - The stored model has an `openrouter:` prefix and a `:free` suffix.
   - Paid checks today do not count.
   - The allowance never goes below 0.
   - Two free runs in one UTC day: the second makes no call once 5 checks are used.
   - Tests: `test_free_allowance_counts_only_todays_free_checks` (Task 3), `test_two_free_runs_in_one_utc_day_spend_at_most_five` (Task 4).
4. **Restore preconditions and counting (Task 6).** None of these may be restored:
   - a job the user acted on;
   - a job hidden again by another rule or an excluded employer since the check;
   - a check below the floor;
   - a check older than the latest decision.

   Also: a job checked twice (the latest answer wins, counted once); an archived job (restored, not counted); and the good matches are read *before* the `removed` row is written. Test group: `test_restore_*` in `tests/test_title_rule_restore.py`.
5. **Answers that look usable but are not, and the stop path (Task 4).**
   - Unusable answers: `score_status='manual_review'` with a score, a bool score, 0, 11, a string, or a missing score.
   - Every `FreeModelsPaused` reason stops the audit, including `busy`, and so does `LLMSpendCeilingExceeded`. The stop event carries no error-like key.
   - Tests: `test_unusable_answers_store_nothing`, `test_any_pause_stops_the_audit` and `test_the_spend_ceiling_stops_the_audit`.

---

## Tasks

### Task 1: Migration 0028 and the storage helpers

**Files**
- Create: `src/findajob/migrations/0028_title_rule_audit.sql`, `src/findajob/title_rule_audit.py`, `tests/test_migration_0028_title_rule_audit.py`, `tests/test_title_rule_audit_store.py`, `tests/title_rule_seed.py` (a plain helper module, like `tests/job_page_seed.py`).
- Modify:
  - `tests/test_migrations_append_only.py` (`_PINNED`);
  - `tests/fixtures/schema_baseline_fresh.json` (regenerated);
  - `tests/test_db_migrate.py:124-128` and `tests/test_onboarding_restore.py:505-511` (add two `DROP TABLE` lines to each rewind; edit the comment at `test_onboarding_restore.py:505-506`);
  - `docs/architecture/data-ownership.md`, `docs/architecture.md` (table list near l.391), `docs/architecture/file-map.md`, `CHANGELOG.md`.

**Interfaces**
- Consumes: nothing new.
- Produces, in `findajob.title_rule_audit`:
  - the constants in Global Constraints, plus `OPERATION = "title_rule_audit"` and `RESTORED_BY = "title_rule_restore"`;
  - `Rule = tuple[str, str]`, meaning (category, stripped pattern), and `Decision = Literal["kept", "removed"]`;
  - `@dataclass(frozen=True) class RuleCounts: checks: int; good: int`
  - `def stamp(moment: datetime) -> str`: a naive or aware datetime as naive UTC `YYYY-MM-DD HH:MM:SS`;
  - `def rule_key(category: str, pattern: str) -> Rule`
  - `def record_check(conn, *, job_id: str, rule: Rule, audit_score: int, model: str, audit_result: Mapping[str, object], now: datetime) -> None`: no commit;
  - `def record_decision(conn, rule: Rule, decision: Decision, *, now: datetime) -> None`: no commit;
  - `def rule_counts(conn, *, now: datetime) -> dict[Rule, RuleCounts]`: one statement. It counts checks with `checked_at >= stamp(now - WINDOW_DAYS)` that are newer than the rule's latest decision; `good` counts `audit_score >= DASHBOARD_SCORE_MIN`.
  - `def free_calls_today(conn, *, now: datetime) -> int`: one statement on `cost_log`. It counts rows with `operation = OPERATION`, `model LIKE '%:free'` and `logged_at >= stamp(next_utc_midnight(now) - 1 day)` (`logged_at` is the table's naive-UTC default, the same format as `stamp`). It counts every audit call, so an unusable free answer, which stores no check, still uses the allowance.

**Steps**
- [ ] Write the failing tests.

```python
# tests/test_migration_0028_title_rule_audit.py (style of test_migration_0027_dead_boards.py)
def test_0027_database_lacks_the_tables(tmp_path): ...  # _apply_files_through(conn, 27); neither table present

def test_0028_adds_both_tables(tmp_path):
    ...  # _apply_files_through(conn, 27); apply_pending(conn)
    assert cols("title_rule_checks") == ["id", "job_id", "category", "pattern", "audit_score",
                                          "checked_at", "model", "audit_result"]
    assert cols("title_rule_decisions") == ["id", "category", "pattern", "decision", "decided_at"]

def test_audit_score_and_decision_are_checked(tmp_path):
    with pytest.raises(sqlite3.IntegrityError):  # audit_score 0 and 11
        conn.execute("INSERT INTO title_rule_checks (job_id, category, pattern, audit_score, checked_at, model, "
                     "audit_result) VALUES ('j', 'c', 'p', 0, '2026-03-18 12:00:00', 'm', '{}')")
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("INSERT INTO title_rule_decisions (category, pattern, decision, decided_at) "
                     "VALUES ('c', 'p', 'maybe', '2026-03-18 12:00:00')")

def test_fresh_database_has_the_tables(tmp_path): ...  # init_test_db
```

```python
# tests/test_title_rule_audit_store.py
NOW = datetime(2026, 3, 18, 12, 0, tzinfo=UTC)
A = ("operator_added", r"\bshift\s+supervisor\b")
# Shared helpers (tests/title_rule_audit_helpers.py, imported by the Task 1, 3, 4 and 5 tests):
#   seed_check(conn, job_id, rule, audit_score, checked_at, model="openrouter:vendorx/paid-model") -> None
#   seed_decision(conn, rule, decision, decided_at) -> None
#   seed_cost(conn, operation, model, logged_at) -> None  # one cost_log row, logged_at as stamp(logged_at)

def test_stamp_is_naive_utc():
    assert tra.stamp(datetime(2026, 3, 18, 5, 0, tzinfo=ZoneInfo("America/Denver"))) == "2026-03-18 11:00:00"
    assert tra.stamp(datetime(2026, 3, 18, 11, 0)) == "2026-03-18 11:00:00"

def test_record_check_stores_the_whole_answer_as_json(conn):
    tra.record_check(conn, job_id="j1", rule=A, audit_score=8, model="openrouter:vendorx/paid-model",
                     audit_result={"relevance_score": 8, "scored_by": "llm"}, now=NOW)
    row = conn.execute("SELECT * FROM title_rule_checks").fetchone()
    assert json.loads(row["audit_result"]) == {"relevance_score": 8, "scored_by": "llm"}
    assert row["checked_at"] == "2026-03-18 12:00:00" and row["pattern"] == A[1]

def test_rule_counts_window_floor_and_decision_reset(conn):
    seed_check(conn, "j1", A, 8, NOW - timedelta(days=90))                       # on the edge: counts
    seed_check(conn, "j2", A, 9, NOW - timedelta(days=90, seconds=1))            # outside: ignored
    seed_check(conn, "j3", A, DASHBOARD_SCORE_MIN - 1, NOW - timedelta(days=1))  # counted, not good
    assert tra.rule_counts(conn, now=NOW)[A] == tra.RuleCounts(checks=2, good=1)
    seed_decision(conn, A, "kept", NOW - timedelta(days=1))  # same second as j3: strict >, j3 drops
    assert A not in tra.rule_counts(conn, now=NOW)
    seed_check(conn, "j4", A, 8, NOW)
    assert tra.rule_counts(conn, now=NOW)[A] == tra.RuleCounts(checks=1, good=1)

def test_a_changed_pattern_is_a_new_rule(conn): ...  # checks on r"\bshift\s+supervisors?\b" do not count for A

def test_free_calls_today_counts_free_audit_calls_since_utc_midnight(conn):
    # seed_cost(conn, operation, model, logged_at) inserts one cost_log row
    seed_cost(conn, "title_rule_audit", "openrouter:vendorx/model-a:free", datetime(2026, 3, 17, 23, 59, 59, tzinfo=UTC))
    seed_cost(conn, "title_rule_audit", "openrouter:vendorx/model-a:free", datetime(2026, 3, 18, 0, 0, 0, tzinfo=UTC))
    seed_cost(conn, "title_rule_audit", "openrouter:vendorx/paid-model", datetime(2026, 3, 18, 1, 0, 0, tzinfo=UTC))
    seed_cost(conn, "score", "openrouter:vendorx/model-a:free", datetime(2026, 3, 18, 1, 0, 0, tzinfo=UTC))
    assert tra.free_calls_today(conn, now=NOW) == 1
```

- [ ] Run `uv run pytest tests/test_migration_0028_title_rule_audit.py tests/test_title_rule_audit_store.py -q`. It should FAIL because the module and the tables are missing.
- [ ] Implement the migration with this exact DDL. The header comment says what the tables are for, that nothing in scoring reads them, and that they are safe to lose. It has no BEGIN, COMMIT or PRAGMA, and its comments stay outside the statements.

```sql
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
```

- [ ] Implement the storage helpers named above.
  - `rule_counts` is one statement: a `WITH last AS (SELECT category, pattern, MAX(decided_at) ...)` LEFT JOIN, grouped by rule.
  - `tests/title_rule_seed.py` gets `seed_check(conn, job_id, rule, score, at, *, model="openrouter:vendorx/paid-model", result=None)` and `seed_decision(conn, rule, decision, at)`, both of which commit.
- [ ] Add `DROP TABLE title_rule_checks; DROP TABLE title_rule_decisions;` to the two rewinds.
- [ ] Regenerate the snapshot with `UPDATE_SCHEMA_SNAPSHOT=1 uv run pytest tests/test_schema_baseline_fresh.py`. Confirm only the two new tables and their indexes differ.
- [ ] Add the `_PINNED` entry, using the hash printed by `sha256sum src/findajob/migrations/0028_title_rule_audit.sql`. Do not invent it.
- [ ] Update the docs:
  - `data-ownership.md`: two rows. Both tables are backed up with `pipeline.db`. Both are safe to lose: a lost check only delays a flag, and a lost decision can ask again about a rule you kept.
  - `docs/architecture.md`: two table-list rows.
  - `file-map.md`: one line for `title_rule_audit.py` and one for the migration.
  - `CHANGELOG.md` `## [Unreleased]` → `### Migration required`:
    ```
    - **Migration 0028 adds the `title_rule_checks` and `title_rule_decisions` tables.** It applies itself when the container starts and only adds tables, so there is no operator step. Back up `data/pipeline.db` first, as for any migration. (#1474)
    ```
- [ ] Run `uv run pytest tests/test_migration_0028_title_rule_audit.py tests/test_title_rule_audit_store.py tests/test_migrations_append_only.py tests/test_schema_baseline_fresh.py tests/test_db_migrate.py tests/test_onboarding_restore.py tests/test_migrations_canonical_shape.py -q`. It should PASS.
- [ ] Commit: `feat(db): add title rule check and decision tables (#1474)`. Body: the scorer's checks of title-rule rejects need a record that scoring never reads; migration 0028 is append-only.

### Task 2: An LLM-only scoring entry point

**Files**
- Modify: `src/findajob/scoring.py`, `src/findajob/scorer_prefilter.py`, `tests/test_scoring.py`.
- Doc: the `scoring.py` module docstring.

**Interfaces**
- Produces:
  - `scorer_prefilter.TITLE_REJECT_NOTE_PREFIX = "Pre-filter hard reject: title matched"`, used by the f-string at `prefilter_score`'s title branch. The text it produces does not change.
  - `scoring.score_job_llm(title: str, company: str, location: str, jd_text: str, candidate_profile: str = "") -> tuple[dict[str, object], int, CompletionResult | None]`
  - `scoring._score_with_llm(title, company, location, jd_text, candidate_profile, feedback_block, *, title_rule_fallback: bool) -> tuple[...]`, the body of today's Stage 3.
- Unchanged: `score_job`'s signature and behaviour. `complete`, `prefilter_score` and `_hard_reject_match` stay names in `findajob.scoring`, because tests patch them there.

**Steps**
- [ ] Write the failing tests in `tests/test_scoring.py`, reusing `_capture_complete`, `_llm_json` and `_USABLE_JD`.

```python
def test_score_job_still_prefilters_a_title_rule_without_the_llm(monkeypatch):
    captured = _capture_complete(monkeypatch)
    result, latency, completion = scoring.score_job("Software Engineer", "Acme", "Remote", _USABLE_JD, "P")
    assert result["scored_by"] == "prefilter_stage1" and result["relevance_score"] == 1
    assert result["ai_notes"].startswith(scorer_prefilter.TITLE_REJECT_NOTE_PREFIX)
    assert completion is None and captured == {}

def test_score_job_keeps_the_stage_1_5_fallback(monkeypatch):
    bad = MagicMock(text="not json", model="openrouter:test/scorer")
    monkeypatch.setattr("findajob.scoring.complete", lambda **kw: bad)
    monkeypatch.setattr("findajob.scoring.prefilter_score", lambda *a, **kw: (None, None))
    result, _, completion = scoring.score_job("Software Engineer", "Acme", "Remote", _USABLE_JD, "P")
    assert result["scored_by"] == "prefilter_stage1" and result["relevance_score"] == 1
    assert result["ai_notes"] == "LLM validation failed; hard-reject title pattern matched"
    assert completion is bad

def test_score_job_llm_skips_the_prefilter(monkeypatch):
    captured = _capture_complete(monkeypatch)
    result, _, completion = scoring.score_job_llm("Software Engineer", "Acme", "Remote", _USABLE_JD, "P")
    assert result["scored_by"] == "llm" and result["relevance_score"] == 7
    assert "CANDIDATE PROFILE:\nP" in captured["cached_prefix"]
    assert completion is not None

def test_score_job_llm_has_no_stage_1_5_fallback(monkeypatch):
    bad = MagicMock(text="not json", model="openrouter:test/scorer")
    monkeypatch.setattr("findajob.scoring.complete", lambda **kw: bad)
    result, _, _ = scoring.score_job_llm("Software Engineer", "Acme", "Remote", _USABLE_JD, "P")
    assert result["score_status"] == "manual_review" and result["scored_by"] == "llm"

def test_score_job_llm_gives_the_target_locations(tmp_path, monkeypatch):
    _denver_targets(tmp_path, monkeypatch)
    captured = _capture_complete(monkeypatch)
    scoring.score_job_llm("Product Manager", "Acme", "Seoul, South Korea", _USABLE_JD, "P")
    assert "Denver, CO" in captured["cached_prefix"]  # no location gate here, same prompt as real scoring
```

- [ ] Run `uv run pytest tests/test_scoring.py -q`. It should FAIL because `score_job_llm` and `TITLE_REJECT_NOTE_PREFIX` do not exist.
- [ ] Implement:
  - `_score_with_llm`: move lines ~186-302 verbatim. Guard the Stage 1.5 branch with `if title_rule_fallback and _hard_reject_match(title)`.
  - `score_job`: prefilter, then `_score_with_llm(..., title_rule_fallback=True)`.
  - `score_job_llm`: `_score_with_llm(..., feedback_block="", title_rule_fallback=False)`.
- [ ] Run `uv run pytest tests/test_scoring.py tests/test_scorer_prefilter.py tests/test_scorer_no_rejection_hint.py tests/test_rescore_all_cost_logging.py tests/test_triage_null_retry.py -q`. It should PASS.
- [ ] Commit: `refactor(scoring): add an LLM-only scoring entry for the title rule check (#1474)`. Body: the check must score a hidden job exactly as real scoring would, but without the prefilter or the fallback that would hide it again; `score_job` is unchanged.

### Task 3: Candidate selection and picking

**Files**
- Modify: `src/findajob/title_rule_audit.py`, `src/findajob/scorer_prefilter.py`.
- Create: `tests/test_title_rule_audit_pick.py`.

**Interfaces**
- Consumes:
  - Task 1: `Rule`, `RuleCounts`, `rule_key`, `rule_counts`, `free_calls_today`, `stamp`.
  - Task 2: `TITLE_REJECT_NOTE_PREFIX`.
  - `config_loader.title_pattern_matches`, `classification.jd_is_usable`, `model_resolver.resolve` and `parse_model_id`, `free_mode.next_utc_midnight`.
- Produces:
  - `scorer_prefilter.passes_after_title(company: str, location: str) -> bool`: true when neither the excluded-employer branch nor the location gate would decide the job.
  - In `title_rule_audit`:
    - `def is_title_reject(scored: Mapping[str, object], completion: object | None) -> bool`: `completion is None`, `scored_by == "prefilter_stage1"` and `ai_notes` starts with `TITLE_REJECT_NOTE_PREFIX`.
    - `def rules_hiding(title: str, rules: Sequence[tuple[str, str]], suppressors: Sequence[str]) -> list[Rule]`
    - `@dataclass(frozen=True) class Candidate: job_id: str; title: str; company: str; location: str; jd: str; rule: Rule`
    - `def find_candidates(conn, job_ids: Sequence[str], rules: Sequence[tuple[str, str]], suppressors: Sequence[str]) -> list[Candidate]`
    - `def allowance(conn, *, now: datetime) -> int`
    - `def is_resting(counts: RuleCounts) -> bool`
    - `def pick(candidates: Sequence[Candidate], counts: Mapping[Rule, RuleCounts], limit: int, rng: random.Random) -> list[Candidate]`

**Steps**
- [ ] Write the failing tests.

```python
SHIFT = r"\bshift\s+supervisor\b"
DESK = r"\bfront\s+desk\b"
RULES = [("operator_added", SHIFT), ("spam", DESK)]

def test_is_title_reject_only_for_the_title_branch():
    title_hit, _ = prefilter_score("Night Shift Supervisor", "Example Corp", True)  # fixture rules patched to RULES
    assert tra.is_title_reject(title_hit, None)
    assert not tra.is_title_reject({**title_hit, "ai_notes": 'Pre-filter excluded employer: "X"',
                                    "score_flag_reason": "excluded_employer"}, None)
    fallback = {"scored_by": "prefilter_stage1", "relevance_score": 1,
                "ai_notes": "LLM validation failed; hard-reject title pattern matched"}
    assert not tra.is_title_reject(fallback, object())
    assert not tra.is_title_reject({"scored_by": "llm", "relevance_score": 1, "ai_notes": ""}, object())

def test_rules_hiding_identity_cases():
    assert tra.rules_hiding("Night Shift Supervisor", RULES, []) == [("operator_added", SHIFT)]
    assert tra.rules_hiding("Night Shift Supervisor", RULES + [("auto_added", SHIFT)], []) == [
        ("operator_added", SHIFT), ("auto_added", SHIFT)]
    assert tra.rules_hiding("Night Shift Supervisor", [("operator_added", f"  {SHIFT} "),
                                                       ("operator_added", SHIFT)], []) == [("operator_added", SHIFT)]
    assert tra.rules_hiding("Night Shift Supervisor", RULES, [r"\bnight\b"]) == []
    assert tra.rules_hiding("Front Desk Shift Supervisor", RULES, []) == [("operator_added", SHIFT), ("spam", DESK)]

def test_find_candidates_drops_every_row_that_cannot_come_back(base, conn, monkeypatch):
    # every seeded row: title "Night Shift Supervisor", stage scored, relevance 1, scored_by prefilter_stage1, usable JD
    ok = seed(conn, "ok")
    seed(conn, "synthetic", synthetic=1)
    seed(conn, "dupe", dupe_of="ok")
    seed(conn, "short_jd", raw_jd_text="tiny")
    seed(conn, "excluded", company="Blocked Co")               # excluded_employers.yaml lists it (tmp file)
    seed(conn, "abroad", location="Seoul, South Korea")         # target_locations.txt: "Denver, CO" (tmp file)
    seed(conn, "two_rules", title="Front Desk Shift Supervisor")
    seed(conn, "acted", stage="rejected")
    seed(conn, "rescored", relevance_score=8, scored_by="llm")
    found = tra.find_candidates(conn, ["ok", "synthetic", "dupe", "short_jd", "excluded", "abroad",
                                       "two_rules", "acted", "rescored", "missing"], RULES, [])
    assert [c.job_id for c in found] == ["ok"] and found[0].rule == ("operator_added", SHIFT)

def test_passes_after_title_agrees_with_prefilter_score(tmp_path, monkeypatch):
    # with no title rule in force, prefilter_score(...) is (None, None) exactly when passes_after_title and the JD is usable
    for company, location in [("Example Corp", "Denver, CO"), ("Blocked Co", "Denver, CO"), ("Example Corp", "Seoul, South Korea")]:
        assert (prefilter_score("Night Shift Supervisor", company, True, location=location)[0] is None) == \
               scorer_prefilter.passes_after_title(company, location)

def test_paid_allowance_is_five_per_run(conn, monkeypatch):
    monkeypatch.setattr(tra.model_resolver, "resolve", lambda role: ResolvedModel(role, "vendorx/paid-model", "default"))
    seed_check(conn, "j1", RULES[0], 8, NOW, model="openrouter:vendorx/paid-model")
    assert tra.allowance(conn, now=NOW) == 5

def test_free_allowance_counts_only_todays_free_checks(conn, monkeypatch):
    monkeypatch.setattr(tra.model_resolver, "resolve", lambda role: ResolvedModel(role, "vendorx/model-a:free", "free_mode"))
    for at in [datetime(2026, 3, 17, 23, 59, 59, tzinfo=UTC)] + [NOW] * 3:
        seed_cost(conn, "title_rule_audit", "openrouter:vendorx/model-a:free", at)
    seed_cost(conn, "title_rule_audit", "openrouter:vendorx/paid-model", NOW)
    assert tra.allowance(conn, now=NOW) == 2
    for _ in range(4):
        seed_cost(conn, "title_rule_audit", "openrouter:vendorx/model-a:free", NOW)
    assert tra.allowance(conn, now=NOW) == 0  # never below 0

def test_pick_least_checked_first_one_per_rule_resting_skipped():
    rng = random.Random(7)
    a, b, c, d = (("operator_added", rf"\brule{i}\b") for i in range(4))
    cands = [cand("a1", a), cand("a2", a), cand("b1", b), cand("c1", c), cand("d1", d)]
    counts = {a: RuleCounts(1, 0), b: RuleCounts(0, 0), c: RuleCounts(6, 0), d: RuleCounts(6, 1)}
    picked = tra.pick(cands, counts, 5, rng)
    assert [p.rule for p in picked] == [b, a, d]   # c rests: 6 checks, no good match
    assert picked[1].job_id in {"a1", "a2"}
    assert len(tra.pick(cands, counts, 1, random.Random(7))) == 1

def test_pick_breaks_ties_with_the_injected_rng():
    # rules with equal counts: the same seed gives the same order twice, and the order is a permutation of the rules
```

- [ ] Run `uv run pytest tests/test_title_rule_audit_pick.py -q`. It should FAIL.
- [ ] Implement:
  - `passes_after_title`: `_excluded_employer_match(company) is None`, and the location gate (`load_targets()` / `location_mismatch`) does not fire, mirroring `prefilter_score`.
  - `rules_hiding`: test each raw entry with `config_loader.title_pattern_matches`, key it by `rule_key` and dedupe in order. Return `[]` when any suppressor matches (`title_pattern_matches(s, title)`). The title is stripped, as the prefilter strips it.
  - `find_candidates`: one SELECT by id with `COALESCE(synthetic,0)=0`, no dupe, `stage='scored'`, `relevance_score=1`, `scored_by='prefilter_stage1'`. Then keep rows where `len(rules_hiding(...)) == 1`, `jd_is_usable(raw_jd_text)` and `passes_after_title(company, location)`. Return them in input order.
  - `allowance`: `parse_model_id(resolve("job_scorer").api_id)`. If it is `None` or not free, return `PAID_CHECKS_PER_RUN`. Otherwise return `max(0, FREE_CHECKS_PER_UTC_DAY - free_calls_today(conn, now=now))`.
  - `is_resting`: `checks >= REST_AFTER_CHECKS and good == 0`.
  - `pick`: group by rule and drop resting rules. Order the rules with `rng.shuffle` and then a stable sort by `counts.get(rule, RuleCounts(0, 0)).checks`. Take `rng.choice(sorted-by-job_id group)` per rule until `limit`.
- [ ] Run `uv run pytest tests/test_title_rule_audit_pick.py tests/test_scorer_prefilter.py -q`. It should PASS.
- [ ] Commit: `feat(triage): pick a few title-rule rejects to check (#1474)`. Body: only a job that one rule alone hides, and that would reach the scorer without it, can show the rule is wrong; the free allowance is per UTC day.

### Task 4: The run step, orchestrator wiring, cost and Spending (MARK: spend-gate task; gets the Fable review)

**Files**
- Modify:
  - `src/findajob/title_rule_audit.py`, `src/findajob/triage/orchestrator.py`, `src/findajob/cost_rollups.py`, `src/findajob/web/spending.py`;
  - `tests/conftest.py`;
  - `tests/test_cost_rollups_spending.py:347-351` (the pin becomes `("score", "rescore", "posting_formatter", "title_rule_audit")`), `tests/test_spending.py`.
- Create: `tests/test_title_rule_audit_run.py`, `tests/test_triage_title_rule_audit.py`.
- Docs:
  - `AGENTS.md` § Hard Rejects are Code: one line.
  - `docs/architecture/models-and-paths.md:217`, the Pre-filter row.
  - `docs/architecture/find-prep-learn.md`: a triage-table row after "Learning pass", a Learn-table row, and the intro sentence at l.56.
  - `docs/getting-started/cost.md`: l.43 table row and the free-mode bullet at l.96.
  - `docs/usage.md:397`, the Spending paragraph.

**Interfaces**
- Consumes: Tasks 1 to 3, `scoring.score_job_llm`, `cost_tracking.log_call` and `role_model`, `FreeModelsPaused`, `LLMSpendCeilingExceeded`.
- Produces:
  - `title_rule_audit.usable_score(scored: Mapping[str, object]) -> int | None`: returns an `int` (not `bool`) between 1 and 10 when `score_status == "scored"` and `scored_by == "llm"`, otherwise `None`.
  - `title_rule_audit.run_audit(conn, candidate_profile: str, job_ids: Sequence[str], *, now: datetime | None = None, rng: random.Random | None = None) -> int`: returns the number of checks stored.
  - `orchestrator._run_title_rule_audit(conn, candidate_profile: str, job_ids: list[str]) -> None`: never raises.
  - `cost_rollups.NON_PREP_OPERATIONS` gains `"title_rule_audit"`, and so does `_SCORING_SIDE_SQL`.
  - In `spending`: `RULES_GROUP = "rules"`, `GROUP_WORDS["rules"] = "Checking your rules"`, `LINE_ORDER = ("scoring", "rules", "research", "application", "interview", "other")`. `operation_groups` maps `title_rule_audit` to `"rules"`, and `_job_rows` orders lines by `LINE_ORDER`.
  - `tests/conftest.py`:
    - an autouse `_title_rule_audit_off`, which patches `orchestrator._run_title_rule_audit` to a no-op unless `"title_rule_audit_on" in request.fixturenames`;
    - the opt-in fixture `title_rule_audit_on`.

**Steps**
- [ ] Write the failing tests. `tests/test_title_rule_audit_run.py` patches `tra.score_job_llm`, `tra.find_candidates` inputs via seeded rows, `tra.config_loader.load_hard_reject_patterns`, and `tra.model_resolver.resolve`.

```python
GOOD = {"score_status": "scored", "relevance_score": 8, "interview_likelihood": 7, "strengths_alignment": "x",
        "industry_sector": "", "comp_estimate": "", "ai_notes": "Looks right", "score_flag_reason": "",
        "remote_status": "Remote", "scored_by": "llm", "company_tier": "unknown"}
MANUAL_REVIEW = {**GOOD, "score_status": "manual_review", "relevance_score": None}  # usable_score -> None
PAID = CompletionResult(text="{}", prompt_tokens=10, completion_tokens=5, cached_tokens=0, cost_usd=0.0005,
                        generation_id=None, model="openrouter:vendorx/paid-model")

def test_run_audit_stores_a_check_and_a_cost_row_and_changes_no_job(conn, scorer):
    scorer.answer = (GOOD, 40, PAID)
    assert tra.run_audit(conn, "P", ["j1", "j2"], now=NOW, rng=random.Random(1)) == 2
    rows = conn.execute("SELECT job_id, audit_score, model, audit_result FROM title_rule_checks ORDER BY job_id").fetchall()
    assert [(r[0], r[1], r[2]) for r in rows] == [("j1", 8, PAID.model), ("j2", 8, PAID.model)]
    assert json.loads(rows[0][3]) == GOOD
    costs = conn.execute("SELECT operation, model, cost_usd, input_tokens, output_tokens, success FROM cost_log").fetchall()
    assert [tuple(c) for c in costs] == [("title_rule_audit", PAID.model, 0.0005, 10, 5, 1)] * 2
    assert conn.execute("SELECT DISTINCT relevance_score, scored_by, stage FROM jobs").fetchall() == [(1, "prefilter_stage1", "scored")]
    assert conn.execute("SELECT COUNT(*) FROM feedback_log").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM audit_log").fetchone()[0] == 0

@pytest.mark.parametrize("answer", [
    {**GOOD, "score_status": "manual_review"}, {**GOOD, "relevance_score": None}, {**GOOD, "relevance_score": True},
    {**GOOD, "relevance_score": 0}, {**GOOD, "relevance_score": 11}, {**GOOD, "relevance_score": "8"},
    {k: v for k, v in GOOD.items() if k != "relevance_score"}])
def test_unusable_answers_store_nothing(conn, scorer, answer):
    scorer.answer = (answer, 40, PAID)
    assert tra.run_audit(conn, "P", ["j1"], now=NOW, rng=random.Random(1)) == 0
    assert conn.execute("SELECT COUNT(*) FROM title_rule_checks").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM cost_log WHERE operation='title_rule_audit'").fetchone()[0] == 1

def test_an_unbilled_error_logs_an_explicit_zero(conn, scorer, monkeypatch):
    scorer.answer = ({**GOOD, "score_status": "manual_review", "relevance_score": None}, 3, None)
    monkeypatch.setattr(tra, "role_model", lambda role: "openrouter:vendorx/paid-model")
    tra.run_audit(conn, "P", ["j1"], now=NOW, rng=random.Random(1))
    assert conn.execute("SELECT cost_usd, input_tokens, output_tokens FROM cost_log").fetchone() == (0.0, 0, 0)

@pytest.mark.parametrize("reason", ["daily_cap", "model_unavailable", "busy", "no_credit"])
def test_any_pause_stops_the_audit(conn, scorer, events, reason):
    scorer.raises = {"j1": FreeModelsPaused(reason=reason, role="job_scorer")}
    tra.run_audit(conn, "P", ["j1", "j2"], now=NOW, rng=FIRST_J1)
    assert scorer.calls == ["j1"]
    [stop] = events("title_rule_audit_stopped")
    assert stop["reason"] == reason and not ({"error", "exception", "failed"} & stop.keys())

def test_the_spend_ceiling_stops_the_audit(conn, scorer, events):
    scorer.raises = {"j1": LLMSpendCeilingExceeded(ceiling_usd=10.0, current_sum_usd=10.5)}
    tra.run_audit(conn, "P", ["j1", "j2"], now=NOW, rng=FIRST_J1)
    assert scorer.calls == ["j1"] and events("title_rule_audit_stopped")[0]["reason"] == "spend_ceiling"

def test_another_error_moves_on(conn, scorer, events):
    scorer.raises = {"j1": RuntimeError("boom")}
    scorer.answer = (GOOD, 40, PAID)
    assert tra.run_audit(conn, "P", ["j1", "j2"], now=NOW, rng=FIRST_J1) == 1
    assert scorer.calls == ["j1", "j2"] and events("title_rule_audit_error")[0]["job_id"] == "j1"

def test_two_free_runs_in_one_utc_day_spend_at_most_five(conn, scorer, free_scorer):
    # 7 candidates, each hidden by its own rule; the scorer reports a :free model
    scorer.answer = (GOOD, 40, replace(PAID, model="openrouter:vendorx/model-a:free", cost_usd=0.0))
    assert tra.run_audit(conn, "P", SEVEN, now=NOW, rng=random.Random(1)) == 5
    assert tra.run_audit(conn, "P", SEVEN, now=NOW + timedelta(hours=6), rng=random.Random(2)) == 0
    assert len(scorer.calls) == 5
    assert tra.run_audit(conn, "P", SEVEN, now=NOW + timedelta(days=1), rng=random.Random(3)) == 5

def test_unusable_free_answers_still_use_the_day_allowance(conn, scorer, free_scorer):
    # the free model answers with no usable score: no check is stored, but each call is logged
    scorer.answer = (MANUAL_REVIEW, 40, replace(PAID, model="openrouter:vendorx/model-a:free", cost_usd=0.0))
    assert tra.run_audit(conn, "P", SEVEN, now=NOW, rng=random.Random(1)) == 0
    assert len(scorer.calls) == 5
    assert tra.run_audit(conn, "P", SEVEN, now=NOW + timedelta(hours=6), rng=random.Random(2)) == 0
    assert len(scorer.calls) == 5  # the second run makes no call

def test_two_paid_runs_check_five_each(conn, scorer): ...  # 5 then 5 on the same day

def test_no_ids_reads_nothing(conn, monkeypatch):
    monkeypatch.setattr(tra.config_loader, "load_hard_reject_patterns", lambda: pytest.fail("read"))
    assert tra.run_audit(conn, "P", [], now=NOW) == 0
```

`tests/test_triage_title_rule_audit.py` reuses the `_Harness` pattern from `tests/test_triage_free_mode.py` and requests `title_rule_audit_on`.

```python
def test_audit_receives_only_title_branch_ids(harness, title_rule_audit_on, monkeypatch):
    # three enriched jobs: a title reject, an excluded-employer reject, an LLM score
    seen = []
    monkeypatch.setattr(orchestrator.title_rule_audit, "run_audit", lambda conn, p, ids, **kw: seen.append(list(ids)) or 0)
    harness.run_real_score_job()   # real score_job for prefilter rows, fake complete for the LLM row
    assert seen == [["title-reject-id"]]

def test_audit_runs_after_the_null_retry(harness, title_rule_audit_on, monkeypatch): ...  # order of the two calls

@pytest.mark.parametrize("state", ["launch_refused", "offline", "paused_mid_run"])
def test_no_audit_while_paused_or_offline(harness, title_rule_audit_on, monkeypatch, state): ...  # run_audit never called

def test_an_escaped_error_is_logged_and_triage_completes(harness, title_rule_audit_on, monkeypatch):
    monkeypatch.setattr(orchestrator.title_rule_audit, "run_audit", lambda *a, **kw: (_ for _ in ()).throw(ValueError("x")))
    harness.run()
    assert "title_rule_audit_error" in harness.names() and "pipeline_complete" in harness.names()

def test_the_audit_is_off_unless_a_test_asks(monkeypatch):
    from findajob.triage import orchestrator
    assert orchestrator._run_title_rule_audit(None, "", ["x"]) is None  # the autouse guard's no-op
```

`tests/test_spending.py` and `tests/test_cost_rollups_spending.py`:

```python
def test_operation_groups_put_the_rule_check_on_its_own_line(tmp_path):
    groups = spending.operation_groups(_roles(tmp_path))
    assert groups["title_rule_audit"] == "rules" and spending.GROUP_WORDS["rules"] == "Checking your rules"

def test_a_researched_job_shows_checking_your_rules_after_checking_the_match(base, tmp_path):
    jid = seed_job(base, fingerprint="a")
    _cost(base, jid, "resume_tailor", 0.40); _cost(base, jid, "score", 0.01); _cost(base, jid, "title_rule_audit", 0.0005)
    labels = [g.label for g in _build(base, _roles(tmp_path)).jobs[0].groups]
    assert labels[:2] == ["Checking the match", "Checking your rules"]

def test_a_job_with_only_rule_check_spend_is_not_listed(...): ...  # recent_job_costs leaves it out
def test_rule_check_spend_sits_with_scoring_in_the_weekly_split(...): ...  # weekly_spend scoring_usd includes it
```

- [ ] Run `uv run pytest tests/test_title_rule_audit_run.py tests/test_triage_title_rule_audit.py tests/test_spending.py tests/test_cost_rollups_spending.py -q`. It should FAIL.
- [ ] Implement `run_audit`:
  - Return 0 for no ids.
  - Read `config_loader.load_hard_reject_patterns()`.
  - `find_candidates` → `rule_counts` → `allowance` → `pick` (`rng or random.Random()`, `now or datetime.now(UTC)`).
  - Then, one candidate at a time:
    - call `score_job_llm`;
    - `log_call` with the three overrides (`role_model("job_scorer")` and zeros with no completion) and `success=True`;
    - when `usable_score` is not `None`, `record_check(model=completion.model, audit_result=scored)`;
    - `conn.commit()`.
  - On `FreeModelsPaused` or `LLMSpendCeilingExceeded`: `title_rule_audit_stopped` and break.
  - On any other `Exception`: `title_rule_audit_error` and continue.
- [ ] Implement the orchestrator:
  - `title_rejects: list[str] = []` before Phase 2.
  - In the `as_completed` loop after `write_score`: `if title_rule_audit.is_title_reject(scored, completion): title_rejects.append(job_id)`.
  - Inside `if not paused and not offline:`, after the null retry: `_run_title_rule_audit(conn, candidate_profile, title_rejects)`.
  - The wrapper is `try/except Exception`: it rolls back and logs `title_rule_audit_error` with `error=f"{type(e).__name__}: {e}"`.
- [ ] Implement `cost_rollups` and `spending` as in Interfaces. Update the `NON_PREP_OPERATIONS` docstrings.
- [ ] Docs:
  - `AGENTS.md` § Hard Rejects are Code, add: "Each triage run sends up to 5 Stage-1 title rejects (5 a UTC day on a free scorer) to the scorer through `findajob.title_rule_audit` (#1474); the check never changes a score, a stage or `feedback_log`, and a rule that keeps hiding good matches is shown to the user."
  - `models-and-paths.md:217`: append "; `title_rule_audit.py` checks a few title-rule rejects with the scorer after each run (#1474)".
  - `find-prep-learn.md`: a triage row "Check title rules", Kind **LLM**, code `run_audit()`. A Learn row "Title rule check": changes scores only when you remove a flagged rule.
  - `cost.md`: a `title_rule_audit` row ("same as a score, up to 5 a run") and in free mode "up to 5 of the free daily allowance per UTC day".
  - `usage.md:397`: the "What it paid for" line names "Checking your rules".
- [ ] Run the focused set: `uv run pytest tests/test_title_rule_audit_run.py tests/test_triage_title_rule_audit.py tests/test_spending.py tests/test_cost_rollups_spending.py tests/test_web_spending.py tests/test_cost_rollups.py tests/test_triage_free_mode.py tests/test_triage_null_retry.py tests/test_triage_prefilter_cost_logging.py tests/test_triage_shadow_pass.py tests/test_triage_dedupe_lock.py tests/test_triage_archived_refetch.py tests/test_cost_log_model_is_called_model.py tests/test_interview_prep_free_mode.py tests/test_scorer_no_rejection_hint.py tests/test_triage_linkedin_company_waits.py tests/test_triage_adapter_isolation.py tests/test_onboarding_guards.py -q`. It should PASS.
- [ ] Commit: `feat(triage): check a few title-rule rejects with the scorer each run (#1474)`. Body: a wrong title rule hides wanted jobs forever; the check is bounded (5 a run, 5 a UTC day free), stops at the first pause or the spend ceiling, and never fails triage.

### Task 5: The flag query

**Files**
- Modify: `src/findajob/title_rule_audit.py`.
- Create: `tests/test_title_rule_audit_flag.py`.

**Interfaces**
- Consumes: Task 1 `rule_counts`, `rule_key`.
- Produces:
  - `def is_flagged(counts: RuleCounts) -> bool`: `good >= FLAG_MIN_GOOD and Fraction(good, checks) >= FLAG_MIN_SHARE`.
  - `@dataclass(frozen=True) class FlaggedRule: category: str; pattern: str; checks: int; good: int; titles: tuple[str, ...]`
  - `def flagged_rules(conn, rules: Sequence[tuple[str, str]], *, now: datetime | None = None) -> list[FlaggedRule]`. It runs two statements whatever the number of rules: `rule_counts`, plus one SELECT of good-match titles joined to `jobs`, newest first. It keeps only rules present in `rules` (after `rule_key`) and orders by `good` descending, then category, then pattern.

**Steps**
- [ ] Write the failing tests.

```python
@pytest.mark.parametrize("checks,good,flagged", [(6, 2, True), (7, 2, False), (1, 1, False), (3, 3, True), (2, 2, True), (9, 3, True)])
def test_both_thresholds(checks, good, flagged):
    assert tra.is_flagged(tra.RuleCounts(checks, good)) is flagged

def test_a_rule_no_longer_in_the_file_is_not_flagged(conn): ...  # two good checks, rules=[] -> []

def test_a_kept_rule_is_flagged_again_only_by_new_good_matches(conn):
    seed_good(conn, A, 2, NOW - timedelta(days=3)); seed_decision(conn, A, "kept", NOW - timedelta(days=2))
    assert tra.flagged_rules(conn, [A], now=NOW) == []
    seed_good(conn, A, 2, NOW - timedelta(days=1))
    [f] = tra.flagged_rules(conn, [A], now=NOW)
    assert (f.checks, f.good) == (2, 2)

def test_a_removed_rule_that_comes_back_starts_clean(conn): ...  # "removed" decision, then the same rule in the file again -> not flagged

def test_titles_are_the_good_matches_newest_first(conn):
    [f] = tra.flagged_rules(conn, [A], now=NOW)
    assert f.titles == ("Shift Supervisor, Community Programs", "Night Shift Supervisor")

def test_the_query_count_does_not_grow_with_rules(conn):
    # 3 rules vs 60 rules seeded with checks; conn.set_trace_callback counts statements; equal and <= 2
```

- [ ] Run `uv run pytest tests/test_title_rule_audit_flag.py -q`. It should FAIL.
- [ ] Implement `is_flagged` and `flagged_rules` as in Interfaces. The flag is computed on read and never stored.
- [ ] Run `uv run pytest tests/test_title_rule_audit_flag.py tests/test_title_rule_audit_store.py -q`. It should PASS.
- [ ] Commit: `feat(rules): flag a title rule that keeps hiding good matches (#1474)`. Body: at least 2 good matches making up a third of the rule's checks in 90 days, counted since the user's latest decision.

### Task 6: The widened removal gate and the restore (MARK: removal-gate task; gets the Fable review)

**Files**
- Modify:
  - `src/findajob/title_rule_audit.py`, `src/findajob/user_rules.py`, `src/findajob/filter_proposals.py`;
  - `src/findajob/config_loader.py` (docstrings of `_reset_cache` and `remove_prefilter_title_pattern` only);
  - `src/findajob/web/routes/learned.py:130` (`.status == "done"`);
  - `tests/test_user_rules.py`, lines 120, 134, 135, 136, 144, 156, 181, 186, 197, 208: `== "done"`/`"gone"` becomes `.status == ...`. Also rename `test_an_auto_added_rule_cannot_be_removed_through_the_gate` to `test_the_pattern_only_hash_of_an_auto_added_rule_is_not_its_id`, assertions unchanged.
- Create: `tests/test_title_rule_restore.py`, `tests/test_user_rules_any_category.py`.
- Docs:
  - `AGENTS.md:99-101` becomes: "Removing a title rule, any title rule, whatever wrote it, goes through `findajob.user_rules.request_remove_title_rule`, the one removal gate, from Learned, Next steps and the rules page."
  - `docs/architecture/board-lifecycle.md`: the l.58 row becomes "any title rule". Add a paragraph: on removal, the checked good matches are restored as a score change, with `audit_log changed_by='title_rule_restore'` and no stage change.
  - `docs/architecture/file-map.md:38` (`user_rules.py` line).

**Interfaces**
- Consumes: Tasks 1, 2 and 5; `scoring.write_score`; `audit.write_audit`; `scorer_prefilter.prefilter_score`; `classification.jd_is_usable`; `config_loader._reset_cache`.
- Produces, in `title_rule_audit`:
  - `def after_rule_removed(conn, category: str, pattern: str, *, now: datetime | None = None) -> int`. It does not commit. Order:
    1. `config_loader._reset_cache()`;
    2. read the good checks for `rule_key(category, pattern)` that are newer than the latest decision, joined to jobs with `relevance_score=1`, `scored_by='prefilter_stage1'`, `stage='scored'` and no dupe, keeping the latest check per job;
    3. for each job where `prefilter_score(title, company, jd_is_usable(jd), location=location) == (None, None)`: `write_score(conn, job_id, json.loads(audit_result))`, then `write_audit(conn, job_id, "relevance_score", 1, score, changed_by=RESTORED_BY, commit=False)`;
    4. `record_decision(..., "removed")`;
    5. return the number restored whose `archived_at IS NULL`.
  - `def pending_good_counts(conn) -> dict[Rule, int]`: one statement, with the same job conditions, `archived_at IS NULL`, and checks newer than the latest decision. Used by Task 8's confirm.
- Produces, in `filter_proposals`:
  - `def applied_proposal_id(conn, pattern: str) -> int | None`: the newest `status='applied'` row with `category='auto_added'` and `pattern = pattern.strip()`.
  - `def revert_proposal_count(conn, proposal_id: int) -> int | None`: today's body. Before the `config_changes` insert, it adds `restored = title_rule_audit.after_rule_removed(conn, "auto_added", prop["pattern"])`. It returns `None` when the proposal is not applied, and `restored` otherwise.
  - `def revert_proposal(conn, proposal_id: int) -> bool`: `return revert_proposal_count(conn, proposal_id) is not None`.
- Produces, in `user_rules`:
  - `@dataclass(frozen=True) class TitleRule: id: str; category: str; pattern: str`
  - `@dataclass(frozen=True) class TitleRuleRemoval: status: Literal["done", "gone"]; restored: int = 0`
  - `def rule_id(category: str, pattern: str) -> str`: `_rule_id(pattern)` for `operator_added`, so existing ids are unchanged. Otherwise `sha256(f"{category}\n{pattern}")[:16]`.
  - `def all_title_rules() -> list[TitleRule]`: every category, in file order, stripped, empty entries skipped, deduped per category.
  - `def request_remove_title_rule(conn, rule_id: str) -> TitleRuleRemoval`
    - Resolve the id among `all_title_rules()`; a `ConfigError` or a miss is `gone`.
    - For `auto_added` with an applied proposal: `revert_proposal_count`, which writes the `auto_tuner_revert` row; `None` means `gone`.
    - Otherwise:
      - `remove_prefilter_title_pattern(pattern, category)` (a `ConfigError` means `gone`);
      - then `after_rule_removed` inside `try/except sqlite3.Error` (on error: rollback, log `title_rule_restore_failed`, restored 0);
      - then `conn.commit()`;
      - then `_record(conn, "prefilter_rules", REMOVED_BY, summary)`. The summary is today's text for `operator_added` and `f"removed a {category} title rule: {pattern}"` otherwise.
  - `def request_keep_title_rule(conn, rule_id: str) -> Literal["done", "gone"]`: resolve the id, then `record_decision(..., "kept")` and commit.

**Steps**
- [ ] Write the failing tests.

```python
# tests/test_user_rules_any_category.py (fixtures copied from tests/test_user_rules.py)
def test_operator_added_ids_are_unchanged(rules):
    mine = {r.pattern: r.id for r in user_rules.title_rules()}
    assert {r.pattern: r.id for r in user_rules.all_title_rules() if r.category == "operator_added"} == mine

def test_a_setup_rule_is_removed_by_its_category_id(base, rules, conn):
    result = user_rules.request_remove_title_rule(conn, user_rules.rule_id("spam", SPAM))
    assert result == user_rules.TitleRuleRemoval("done", 0)
    assert SPAM not in rules.read_text()
    assert [(x["changed_by"], x["change_summary"]) for x in _changes(base)] == [
        ("user_rule_undo", f"removed a spam title rule: {SPAM}")]
    assert decisions(conn) == [("spam", SPAM, "removed")]

def test_an_auto_added_rule_with_a_proposal_goes_through_revert(base, rules, conn):
    pid = applied_proposal(conn, AUTO)
    assert user_rules.request_remove_title_rule(conn, user_rules.rule_id("auto_added", AUTO)).status == "done"
    assert conn.execute("SELECT status FROM filter_proposals WHERE id=?", (pid,)).fetchone()[0] == "reverted"
    assert [x["changed_by"] for x in _changes(base)] == ["auto_tuner_revert"]

def test_an_auto_added_rule_without_a_proposal_is_removed_directly(base, rules, conn): ...  # user_rule_undo row

def test_keep_records_a_decision_and_a_gone_id_is_gone(conn, rules):
    assert user_rules.request_keep_title_rule(conn, user_rules.rule_id("spam", SPAM)) == "done"
    assert decisions(conn) == [("spam", SPAM, "kept")]
    assert user_rules.request_keep_title_rule(conn, "0123456789abcdef") == "gone"
```

```python
# tests/test_title_rule_restore.py — rules file: operator_added [SHIFT]; jobs seeded as title rejects
def test_restore_writes_the_stored_answer_and_counts_it(conn, base):
    seed_reject(conn, "j1"); seed_check(conn, "j1", MINE, 8, NOW - timedelta(days=1), result=GOOD)
    result = user_rules.request_remove_title_rule(conn, user_rules.rule_id(*MINE))
    assert result == user_rules.TitleRuleRemoval("done", 1)
    row = conn.execute("SELECT relevance_score, llm_relevance_score, scored_by, ai_notes, stage FROM jobs WHERE id='j1'").fetchone()
    assert tuple(row) == (8, 8, "llm", "Looks right", "scored")
    assert conn.execute("SELECT field_changed, old_value, new_value, changed_by FROM audit_log").fetchall() == [
        ("relevance_score", "1", "8", "title_rule_restore")]
    assert conn.execute("SELECT COUNT(*) FROM feedback_log").fetchone()[0] == 0

def test_restore_skips_a_job_the_user_acted_on(conn): ...           # stage rejected -> untouched, restored 0
def test_restore_skips_a_check_below_the_floor(conn): ...           # audit_score DASHBOARD_SCORE_MIN - 1
def test_restore_skips_checks_older_than_the_latest_decision(conn): ...  # kept decision after the check
def test_a_copy_in_another_category_keeps_the_job_hidden(conn): ... # same pattern also in spam -> not restored
def test_an_employer_excluded_since_the_check_keeps_it_hidden(conn): ...  # excluded_employers.yaml written after the check
def test_a_job_checked_twice_takes_the_latest_answer_once(conn): ...  # answers 7 then 9 -> score 9, restored 1
def test_an_archived_job_is_restored_but_not_counted(conn): ...     # archived_at set -> score 8, restored 0
def test_the_removed_row_is_written_after_the_read(conn): ...       # one decision row; the job was restored
def test_the_suggested_rule_revert_restores_too(conn):
    pid = applied_proposal(conn, AUTO); seed_reject(conn, "j2", title="Front Desk Lead")
    seed_check(conn, "j2", ("auto_added", AUTO), 9, NOW - timedelta(days=1), result={**GOOD, "relevance_score": 9})
    assert filter_proposals.revert_proposal(conn, pid) is True
    assert conn.execute("SELECT relevance_score FROM jobs WHERE id='j2'").fetchone()[0] == 9
def test_a_failed_restore_still_answers_done(conn, monkeypatch): ...  # after_rule_removed raises sqlite3.OperationalError
def test_pending_good_counts_matches_what_would_come_back(conn): ...  # acted-on and archived jobs left out
```

- [ ] Run `uv run pytest tests/test_title_rule_restore.py tests/test_user_rules_any_category.py -q`. It should FAIL.
- [ ] Implement everything listed under Interfaces.
  - Amend the `_reset_cache` docstring: "Clears module-level caches and warning dedup. Tests call it; `title_rule_audit.after_rule_removed` calls it after a rule leaves the file, so its prefilter re-check reads the rules now on disk."
  - Amend `remove_prefilter_title_pattern`: "Like add, does NOT call `_reset_cache`; a caller that re-reads the rules in the same process resets it (the title-rule restore does)."
- [ ] Apply the ten named assertion edits in `tests/test_user_rules.py`, the rename, and `routes/learned.py:130`.
- [ ] Run `uv run pytest tests/test_title_rule_restore.py tests/test_user_rules_any_category.py tests/test_user_rules.py tests/test_web_user_rule_undo.py tests/test_filter_proposals_apply.py tests/test_routes_filter_proposals.py tests/test_web_learned.py -q`. It should PASS.
- [ ] Commit: `feat(rules): remove any title rule through the one gate and restore its good matches (#1474)`. Body: a flagged rule can come from any writer; one gate removes it, `revert_proposal` keeps a suggested rule's history straight, and the checked good matches return at no cost.

### Task 7: The Next steps card, the show/keep routes and the notices

**Files**
- Modify:
  - `src/findajob/web/learned.py` (shared words and `rule_notice`);
  - `src/findajob/web/next_steps.py`, `src/findajob/web/routes/next_steps.py`, `src/findajob/web/routes/learned.py`;
  - `src/findajob/web/return_to.py` (additive `n` keyword only);
  - `tests/test_web_htmx_guard.py` (two `PLAIN_FORM_ROUTES` entries);
  - `tests/test_web_learned.py:445-457`: the route test becomes `test_only_the_rule_forms_are_unsafe_under_learned`. It expects `[("POST", "/learned/my-rules/{rule_id}/undo"), ("POST", "/learned/title-rules/{rule_id}/keep"), ("POST", "/learned/title-rules/{rule_id}/show")]` (sorted), and the matching three paths plus `/learned/`.
  - `tests/test_web_next_steps_copy.py` (a `MARKERS` entry and two Variants).
- Create: `tests/test_web_title_rule_check.py`, plus card tests in `tests/test_next_steps.py`.
- Docs:
  - `docs/architecture/web-frontend.md`: l.213, the two routes, and the new card kind.
  - `docs/architecture/board-lifecycle.md`: two route rows.
  - `docs/usage.md:150-162`: a card row.

**Interfaces**
- Consumes: Task 5 `flagged_rules` and `FlaggedRule`; Task 6 `request_remove_title_rule`, `request_keep_title_rule`, `rule_id`.
- Produces:
  - In `return_to`: `learned_url(*, done=None, error=None, n: int | None = None)`, `rules_url(..., n=None)` and `next_url(..., n=None)`. `n` is kept only with `done` and only when `0 <= n <= MAX_N`.
  - In `learned`: the constants below, and `def rule_notice(done: str | None, n: int | None) -> str` for `rule_shown` and `rule_kept`. `page_notice(done, error, n: int | None = None)`; `DONE_CODES` gains `rule_shown` and `rule_kept`.
  - In `next_steps`:
    - `RULE_CHECK = "rule_check"`, with `_LOOK[RULE_CHECK] = ("?", "warn")`;
    - `def rule_check_steps(flagged: Sequence[FlaggedRule]) -> tuple[Step, ...]`;
    - `build(..., title_rules: Sequence[tuple[str, str]] = ())`, which puts the cards in `also` right after `rules`;
    - `page_notice(done, error, n: int | None = None)`. `NOTICES` gains `"rule_gone": learned.NOTICES["rule_gone"]`; `rule_shown` and `rule_kept` go through `learned.rule_notice`.
  - In `routes/learned.py`:
    - `SHOW_URL = "/learned/title-rules/{id}/show"` and `KEEP_URL = "/learned/title-rules/{id}/keep"`;
    - `def title_rule_patterns() -> list[tuple[str, str]]`: `load_hard_reject_patterns()[0]`, `[]` on `ConfigError`;
    - handlers `show_title_rule` and `keep_title_rule`. Each takes `rule_id` (16 hex, otherwise 404) and `next=Form("")`. `next=next` answers 303 to `next_url(...)`; anything else answers 303 to `learned_url(...)`. Show answers `done="rule_shown", n=result.restored`. Keep answers `done="rule_kept"`. A gone rule answers `error="rule_gone"`.
  - In `routes/next_steps.py`: `title_rule_patterns()` is read before the snapshot and passed as `title_rules=`. `GET /next/` reads `n: str = Query("")` and passes `return_to.parse_n(n)`.

Exact copy (`learned.py`):

```python
SHOW_AGAIN = "Show these jobs again"
KEEP_HIDING = "Keep hiding them"
SHOWN = "Done. New jobs like these will show again."
SHOWN_ONE = "Done. New jobs like these will show again, and the good match is back on your list."
SHOWN_MANY = "Done. New jobs like these will show again, and the {n} good matches are back on your list."
KEPT = "OK, they stay hidden. findajob will ask again only if more good matches turn up."
```

Exact copy (`next_steps.py`). `RULE_CHECK_SUMMARY` is the builder's wording, which the spec leaves to the builder. It uses `HAVE_A_LOOK` and links to `/learned/`.

```python
RULE_CHECK_TITLE = "A rule may be hiding jobs you'd want"
RULE_CHECK_LINE = "{words}. findajob checked a few jobs this rule hid, and {n} looked like good matches."
RULE_CHECK_LINE_ONE = "{words}. findajob checked a few jobs this rule hid, and 1 looked like a good match."
RULE_CHECK_SUMMARY = "{n} rules may be hiding jobs you'd want"
```

**Steps**
- [ ] Write the failing tests.

```python
# tests/test_next_steps.py
def test_a_flagged_rule_card_plural_and_singular():
    two = FlaggedRule("operator_added", SHIFT, 4, 2, ("Shift Supervisor, Community Programs", "Night Shift Supervisor"))
    one = replace(two, checks=3, good=1)  # not flagged in practice; the copy still has a singular form
    (card,) = next_steps.rule_check_steps([two])
    assert card.title == "A rule may be hiding jobs you'd want"
    assert card.line == ("Hides titles with “shift supervisor”. findajob checked a few jobs this rule hid, "
                         "and 2 looked like good matches.")
    assert next_steps.rule_check_steps([one])[0].line.endswith("and 1 looked like a good match.")
    rid = user_rules.rule_id("operator_added", SHIFT)
    assert [(a.label, a.href, a.kind, a.method, a.fields) for a in card.actions] == [
        ("Show these jobs again", f"/learned/title-rules/{rid}/show", "primary", "post", (("next", "next"),)),
        ("Keep hiding them", f"/learned/title-rules/{rid}/keep", "", "post", (("next", "next"),))]

def test_more_than_three_flagged_rules_is_one_summary_card():
    (card,) = next_steps.rule_check_steps([flag(i) for i in range(4)])
    assert card.title == "4 rules may be hiding jobs you'd want" and card.actions[0].href == "/learned/"
```

```python
# tests/test_web_title_rule_check.py
def test_show_from_next_steps_answers_with_the_count(base, rules_path, monkeypatch):
    monkeypatch.setattr(user_rules, "request_remove_title_rule", lambda db, rid: user_rules.TitleRuleRemoval("done", 2))
    r = _no_redirects(base).post(f"/learned/title-rules/{RID}/show", data={"next": "next"})
    assert r.status_code == 303 and r.headers["location"] == "/next/?done=rule_shown&n=2"

@pytest.mark.parametrize("n,text", [("2", "Done. New jobs like these will show again, and the 2 good matches are back on your list."),
                                    ("1", "Done. New jobs like these will show again, and the good match is back on your list."),
                                    ("0", "Done. New jobs like these will show again."),
                                    ("abc", "Done. New jobs like these will show again."),
                                    ("99999", "Done. New jobs like these will show again.")])
def test_the_show_notice_on_next_and_learned(client, n, text):
    for page in ("/next/", "/learned/"):
        body = visible_text(client.get(f"{page}?done=rule_shown&n={n}").text)
        assert text in body and "abc" not in body and "99999" not in body

def test_keep_records_the_decision_and_says_so(base, client, rules_path): ...  # 303 /next/?done=rule_kept; KEPT text
def test_a_gone_rule_says_it_was_already_undone(base, rules_path): ...  # well-formed unknown id -> action_error=rule_gone
def test_a_malformed_id_is_404(base): ...
def test_next_learned_and_garbage_next_go_to_learned(base, rules_path): ...
def test_the_card_on_the_page_is_plain_and_shows_no_pattern(base, client, rules_path):
    # rules file with SHIFT; two good checks seeded; GET /next/
    html = client.get("/next/").text
    assert "A rule may be hiding jobs you'd want" in visible_text(html)
    assert "\\b" not in html and "shift\\s" not in html and "We " not in visible_text(html)
    assert_plain(html)
```

  In `tests/test_web_next_steps_copy.py`, add `"rule_check": ("A rule may be hiding jobs you'd want", "Show these jobs again", "Keep hiding them")` to `MARKERS`. Add one Variant with two good matches (expects the plural line) and one with three flagged user rules worded singular and plural across cards, so both forms render.
- [ ] Run `uv run pytest tests/test_next_steps.py tests/test_web_title_rule_check.py tests/test_web_next_steps_copy.py tests/test_web_htmx_guard.py tests/test_web_learned.py -q`. It should FAIL.
- [ ] Implement the Interfaces. Add `("POST", "/learned/title-rules/{rule_id}/show")` and `("POST", "/learned/title-rules/{rule_id}/keep")` to `PLAIN_FORM_ROUTES` under the plain-form comment. `rule_check_steps` builds words with `learned.rule_words(pattern, titles)`, each card's key is the rule id, and the summary key is `"rule_check:all"`.
- [ ] Run `uv run pytest tests/test_next_steps.py tests/test_web_title_rule_check.py tests/test_web_next_steps_copy.py tests/test_web_next_steps.py tests/test_web_next_steps_in_place.py tests/test_web_htmx_guard.py tests/test_web_learned.py tests/test_web_user_rule_undo.py -q`. It should PASS. The `test_the_number_of_queries_does_not_grow_with_the_jobs` checks in `test_web_next_steps.py` must still pass.
- [ ] Commit: `feat(next): ask about a title rule that may be hiding good matches (#1474)`. Body: one card per flagged rule with Show these jobs again and Keep hiding them, plain forms to the one gate; the count crosses the redirect as a validated `n`.

### Task 8: Learned › Rules in use, the buttons and the Undo variants

**Files**
- Modify:
  - `src/findajob/web/learned.py`, `src/findajob/web/routes/learned.py`, `src/findajob/web/routes/filter_proposals.py` (the index uses `rules_card` and reads `n`; the words gain the show and keep URLs);
  - `src/findajob/web/templates/learned/learned.html`, `src/findajob/web/templates/learned/_undo_sheet.html` (`my_undo_sheet` reads `rule.undo_body`).
- Create: `src/findajob/web/templates/learned/_rule_check.html`, `tests/test_web_learned_rule_check.py`.
- Modify: `tests/test_web_user_rule_undo.py` (new tests only).
- Docs:
  - `docs/architecture/web-frontend.md:221,227,229`: the Rules in use row, the Undo copy, and `n`.
  - `docs/usage.md:374`.
  - `docs/architecture/file-map.md` (new template).
  - `CHANGELOG.md` `### Added`.

**Interfaces**
- Consumes: Task 5 `flagged_rules`, Task 6 `pending_good_counts` and `rule_id`, Task 7 words and `title_rule_patterns`.
- Produces in `learned`:
  - `RuleInUse` gains `flag: str = ""` and `check_id: str = ""`.
  - `UserRuleInUse` gains `flag: str = ""` and `undo_body: str = MY_UNDO_BODY`.
  - `@dataclass(frozen=True) class SetupRuleInUse: id: str; words: str; flag: str`
  - `@dataclass(frozen=True) class RulesCard: rules: list[RuleInUse]; mine: list[UserRuleInUse]; setup: list[SetupRuleInUse]; line: str`
  - `def flag_line(n: int) -> str`
  - `def undo_body(n: int) -> str`
  - `def rules_card(db, mine: Sequence[UserRule], *, title_rules: Sequence[tuple[str, str]], today: date | None = None, tz: str | None = None) -> RulesCard`. It runs a fixed number of statements: `rules_in_use`, `flagged_rules` and `pending_good_counts`.
    - A flagged `auto_added` rule with an applied proposal decorates its `RuleInUse`.
    - A flagged `operator_added` rule decorates its `UserRuleInUse`.
    - Any other flagged rule becomes a `SetupRuleInUse`. A setup rule appears only while it is flagged.
    - `line = rules_line(len(rules) + len(mine) + len(setup))`.
  - `page_notice`: `my_rule_undone` with `n` picks `UNDONE`, `UNDONE_ONE` or `UNDONE_MANY`.
- `routes/learned.py`:
  - `learned_page` reads `title_rule_patterns()` before the snapshot, calls `rules_card` inside it, and reads `n: str = Query("")`.
  - `undo_my_rule` redirects with `n=result.restored`.
  - `MY_UNDO_BODY = learned.MY_UNDO_BODY` stays, for its existing importers.
- Template macro: `rule_check_buttons(rule_id, t, next="learned")`, two plain forms to `t.SHOW_URL` and `t.KEEP_URL`.

Exact copy (`learned.py`):

```python
FLAG_LINE = "May be hiding jobs you'd want: {n} looked like good matches."
FLAG_LINE_ONE = "May be hiding jobs you'd want: 1 looked like a good match."
MY_UNDO_BODY = "findajob will show new jobs like this again. Jobs it already hid stay hidden."
MY_UNDO_BODY_ONE = ("findajob will show new jobs like this again. Jobs it already hid stay hidden, "
                    "except the 1 that looked like a good match: it comes back.")
MY_UNDO_BODY_MANY = ("findajob will show new jobs like this again. Jobs it already hid stay hidden, "
                     "except the {n} that looked like good matches: those come back.")
UNDONE = "Rule undone. New jobs like this will show again."
UNDONE_ONE = "Rule undone. New jobs like this will show again, and the good match is back on your list."
UNDONE_MANY = "Rule undone. New jobs like this will show again, and the {n} good matches are back on your list."
```

`NOTICES["my_rule_undone"]` stays equal to `UNDONE`. The suggested-rule text "Jobs it hid come back as they were." does not change.

**Steps**
- [ ] Write the failing tests.

```python
# tests/test_web_learned_rule_check.py
def test_a_flagged_user_rule_shows_its_line_and_both_buttons(base, client, rules_path):
    # operator_added [SHIFT]; three good checks
    html = client.get("/learned/").text; text = visible_text(html)
    assert "Hides titles with “shift supervisor”" in text
    assert "May be hiding jobs you'd want: 3 looked like good matches." in text
    rid = user_rules.rule_id("operator_added", SHIFT)
    assert f'action="/learned/title-rules/{rid}/show"' in html and f'action="/learned/title-rules/{rid}/keep"' in html
    assert "Show these jobs again" in text and "Keep hiding them" in text and "\\b" not in html
    assert_plain(html)

def test_the_singular_flag_line(...): ...  # good=2 of 2 then decorate with n=1 via learned.flag_line(1)
    assert learned.flag_line(1) == "May be hiding jobs you'd want: 1 looked like a good match."

def test_a_setup_rule_shows_only_while_flagged(base, client, rules_path):
    # spam [DESK] with two good checks -> listed with its words and buttons, rules line counts it
    # after POST keep -> not listed, count drops
def test_a_flagged_suggested_rule_keeps_its_undo_and_gains_the_buttons(...): ...

@pytest.mark.parametrize("pending,body", [(0, learned.MY_UNDO_BODY), (1, ONE_BODY), (3, MANY_BODY)])
def test_the_undo_confirm_says_what_comes_back(base, client, rules_path, pending, body):
    # ONE_BODY / MANY_BODY written out as literal strings from the table above (with 3 for {n})
    for page in ("/learned/", "/board/filter-proposals/"):
        assert body in visible_text(client.get(page).text)

@pytest.mark.parametrize("n,text", [("", "Rule undone. New jobs like this will show again."),
    ("0", "Rule undone. New jobs like this will show again."),
    ("1", "Rule undone. New jobs like this will show again, and the good match is back on your list."),
    ("4", "Rule undone. New jobs like this will show again, and the 4 good matches are back on your list.")])
def test_the_undo_done_notice(client, n, text): ...  # /learned/?done=my_rule_undone&n=...

def test_undo_redirect_carries_the_restored_count(base, rules_path): ...  # one restorable good match -> ?done=my_rule_undone&n=1
def test_the_number_of_queries_does_not_grow_with_flagged_rules(tmp_path, monkeypatch): ...  # 5 vs 60 flagged rules, equal
```

- [ ] Run `uv run pytest tests/test_web_learned_rule_check.py -q`. It should FAIL.
- [ ] Implement the Interfaces and the templates.
  - In `learned.html`, after each entry's words: `{% if rule.flag %}<p class="muted small">{{ rule.flag }}</p>{{ rule_check_buttons(rule.check_id or rule.id, t) }}{% endif %}`.
  - Add a loop over `setup_rules`.
  - The context keeps `rules`, `my_rules` and `rules_line` (filled from the card) and adds `setup_rules`.
- [ ] `CHANGELOG.md` `## [Unreleased]` → add `### Added`:
  ```
  - **findajob now checks a few of the jobs each title rule hides, and tells you when a rule seems to hide jobs you'd want.** Next steps and Learned say so in plain words; **Show these jobs again** removes the rule and brings back the good matches it hid, and **Keep hiding them** keeps it. The checks cost about the same as scoring 5 jobs a run, or use up to 5 of the free daily allowance on free models. (#1474)
  ```
- [ ] Run `uv run pytest tests/test_web_learned_rule_check.py tests/test_web_learned.py tests/test_learned.py tests/test_web_user_rule_undo.py tests/test_routes_filter_proposals.py tests/test_web_learned_spending_copy.py -q`. It should PASS.
- [ ] Commit: `feat(learned): show title rules that may hide good matches, and say what Undo brings back (#1474)`. Body: Learned keeps the record of every flagged rule whatever wrote it; the Undo confirm and its notice count the good matches that return.

### Task 9: Spec decisions and the docs check

**Files**
- Modify: `docs/superpowers/specs/2026-12-14-1474-title-rule-audit-design.md` (append a section). Read-check every docs file touched in Tasks 1 to 8.

**Steps**
- [ ] Append `## Decisions made during implementation`, one bullet each:
  - the gate returns `TitleRuleRemoval(status, restored)`, and `revert_proposal` wraps `revert_proposal_count`;
  - the count crosses the redirect as `n` (0..1000, `return_to.parse_n`);
  - the audit cost row uses `success=True`, as both score sites do;
  - Spending shows "Checking your rules" as its own line, which appears for a job that also has prep spend;
  - an archived job is restored but not counted as back on your list;
  - the summary card reads "{n} rules may be hiding jobs you'd want" with **Have a look**, which opens Learned;
  - routes are `/learned/title-rules/{id}/show` and `/keep`;
  - a test-wide guard keeps the audit off in triage tests that do not ask for it;
  - the free allowance counts every audit call in `cost_log` since 00:00 UTC, so an unusable free answer, which stores no check, still counts toward the 5.
- [ ] Run `grep -rn "operator_added pattern through\|only route with a method other than GET" docs/ AGENTS.md`. It should find nothing stale.
- [ ] Commit: `docs(spec): record the #1474 implementation decisions`.

---

## Documentation Impact

**Agent instructions and reference docs**
- `AGENTS.md`:
  - § Web is the Write Surface, l.99-101: the gate removes any title rule (Task 6).
  - § Hard Rejects are Code: one line on the check (Task 4).
- `docs/architecture/models-and-paths.md:217`, the Pre-filter row (Task 4).
- `docs/architecture/find-prep-learn.md`: a triage step row, a Learn-table row, and the l.56 sentence on what changes scores (Task 4).
- `docs/architecture/board-lifecycle.md`:
  - the l.58 row becomes "any title rule"; two new route rows (Task 7);
  - a paragraph: the restore is a score change on rule removal, `audit_log changed_by='title_rule_restore'`, no stage change, no `feedback_log` (Task 6).
- `docs/architecture/web-frontend.md` (Tasks 7 and 8):
  - l.213: the unsafe `/learned` routes are now three;
  - the Rules in use row at l.221;
  - the Undo paragraphs at l.227 and l.229 (confirm variants, `n`);
  - the Next steps card kind and the two routes.
- `docs/architecture/file-map.md`:
  - the `title_rule_audit.py` and migration lines (Task 1);
  - the `user_rules.py` line at l.38 (Task 6);
  - `templates/learned/_rule_check.html` and the new test files (Tasks 7 and 8).
- `docs/architecture/data-ownership.md`: two table rows (Task 1).
- `docs/architecture.md`: two rows in the table list near l.391 (Task 1).

**User docs**
- `docs/usage.md` (Tasks 4, 7 and 8):
  - the Next steps card table at l.150-162;
  - Learned › Rules in use at l.374;
  - the Spending "What it paid for" line at l.397.
- `docs/getting-started/cost.md`: the operation table row at l.43 and the free-mode allowance at l.96 (Task 4).

**Release notes and spec**
- `CHANGELOG.md`: `### Migration required` for 0028 (Task 1) and `### Added` (Task 8).
- The spec gets "Decisions made during implementation" (Task 9). Narrowing stays #1537.

**Code**
- Docstrings:
  - `config_loader._reset_cache` and `remove_prefilter_title_pattern` (Task 6);
  - the `cost_rollups` `NON_PREP_OPERATIONS` comment and docstrings (Task 4);
  - the module docstrings of `user_rules.py`, `routes/learned.py` and `next_steps.py`.
- The `tests/test_web_htmx_guard.py` inventory (Task 7).

**Unchanged**
- `README.md` and `docs/getting-started/README.md`: no install, stack or quick-start change.
- `CLAUDE.local.md`: none.

## Verification gate

- [ ] Every focused command in Tasks 1 to 8 passes on the final branch.
- [ ] `uv run ruff check src/ scripts/ tests/` and `uv run ruff format --check src/ scripts/ tests/` are clean.
- [ ] `uv run mypy src/findajob/` is clean.
- [ ] The schema snapshot and `_PINNED` are updated, and `tests/test_migrations_append_only.py` passes.
- [ ] Grep checks:
  - `grep -rn "DASHBOARD_SCORE_MIN\|>= 7\|>=7" src/findajob/title_rule_audit.py` shows only the imported name;
  - `grep -rn "\bWe\b" src/findajob/web/learned.py src/findajob/web/next_steps.py` finds nothing new.
- [ ] **The full suite is not run locally per task.** It needs a slot from the coordinator: `uv run pytest tests/ -q -n 2`, run once, in that slot. CI's serial run (`uv run pytest tests/ -v`) is the gate for the PR.
- [ ] Fable reviews Task 4 (the spend gate) and Task 6 (the removal gate) before the PR opens.
- [ ] The PR body says `Closes #1474`, gets the `migration-required` label, and ends with the PR attribution line.

## Self-review checklist

**Spec coverage**

| Spec section | Tasks |
|---|---|
| Intent, Goals | 3, 4, 5, 6, 7, 8 |
| Non-goals, Anti-goals (bounded free use, no internals in UI, one gate) | 3, 4 (allowance, stop on pause); 7, 8 (`assert_plain`, no pattern); 6 (one gate) |
| Constraints (`complete()`, `log_call`, 0028, `DASHBOARD_SCORE_MIN`, HTMX guard, scheduler-safe) | 2, 4; 1; 1, 5, 6; 7; 4 (wrapper never raises) |
| Approaches 1 to 4 (5 per run, remove only, restore checked matches, widen the gate) | 3, 6 |
| Which jobs are checked | 3 |
| When the check runs | 4 |
| The scorer call | 2, 4 |
| What is stored (0028) | 1 |
| When a rule is flagged | 5 |
| What "Show these jobs again" does | 6, 7 |
| What the user sees: Next steps card | 7 |
| What the user sees: Learned › Rules in use | 8 |
| What the user sees: Undo on Learned | 8 |
| What the user sees: Spending | 4 |
| Cost | 4 (caps), 8 (CHANGELOG) |
| Known limit | 9 (kept in spec; docs say the check finds rules the scorer disagrees with) |
| Left to the builder | 4 (rollups), 6 (`scored_by='llm'`, archived), 7 (kind, icon, routes, summary), 9 (recorded) |
| Decisions settled 1 to 5 | 3 and 6 (reach the LLM, re-check at click); 1 and 6 (`audit_result`); 6 (restore inside both removal functions); 3 and 4 (free cap per UTC day, two-run test); 1 and 5 (decision resets) |
| Documentation impact | 1, 4, 6, 7, 8, 9 |
| Follow-ups | #1537, named in Goal + scope |

**Placeholder scan.** No `TBD`, `TODO` or "fill in" appears.
- The `_PINNED` hash is computed by command in Task 1.
- `RULE_CHECK_SUMMARY` is an explicit builder string, recorded in Task 9.

**Type consistency.**
- `Rule` is always `tuple[str, str]` of (category, stripped pattern), built by `rule_key`.
- `rule_counts` returns `dict[Rule, RuleCounts]`. It is used by `pick` (Task 3) and `flagged_rules` (Task 5).
- `FlaggedRule` comes from Task 5 and is used in Tasks 7 and 8.
- `TitleRuleRemoval.restored` feeds `n` in Tasks 7 and 8.
- `revert_proposal_count` returns `int | None`, and `revert_proposal` returns `bool` (unchanged).
- `score_job_llm` has the same return tuple as `score_job`.
- `usable_score` returns `int | None`, and `record_check` takes `audit_score: int`.
- The `n` query value is parsed only by `return_to.parse_n` (0..1000) and rendered only through the fixed sentences.

