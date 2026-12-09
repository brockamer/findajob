# LinkedIn Company Waits Implementation Plan (#1529)

> **Amended after the whole-branch review (lead rulings, 2026-12-09).** Triage iterates the fresh rows first and the waiting snapshot after them (`[*raw_jobs, *waiting]`), skipping a waiting row whose waits row a fresh insert already cleared. The retry pass stops for the run after the first get that comes back `account_error` or `refused`. A waiting row also matches a fresh blank-company row by LinkedIn job id. Where D3, Task 4 and the quoted docs text below say the waiting rows go first or "one get per row per run", the code and `docs/architecture/` are the current truth.

> **For agentic workers:** REQUIRED SUB-SKILL: use superpowers:subagent-driven-development. Steps use checkbox (`- [ ]`) syntax for tracking.

**Process rules (binding for this branch)**
- **Who builds and reviews:**
  - Sonnet subagents implement, one task at a time, in order.
  - Each task gets one Opus review before the next task starts.
  - After Task 5, one Fable review covers the whole branch, because the change touches the live triage path and the RapidAPI gate.
- **The full suite runs only in a slot the foreman grants.** Implementers and reviewers run only the focused pytest files named in each task, in the foreground, one pytest process at a time.
- **Deleting files:**
  - Implementers and reviewers delete nothing outside their own named scratch directory.
  - Nobody runs `rm` with a glob.
  - The one reverting command allowed is `git checkout -- <exact path>`, for a file the same task changed.
- **Staging:** never `git add -A` or `git add .`. Add files by exact path.
- **Branch check:** before each commit, run `git branch --show-current` and confirm it starts with `feature/1529`.
- **Existing assertions:** if one fails and this plan does not name it, stop and report it. Do not rewrite it.

**Goal:** stop losing LinkedIn job-alert rows that arrive from Gmail with no company when the LinkedIn get cannot supply one. Such a row waits in a new side table, and each daily triage run asks again. It is rejected as today only after 3 answers about the row, or 45 days.

**Architecture:**
- New table `linkedin_company_waits`, added by additive migration 0026.
- New small module `findajob.triage.company_waits`. It holds the constants, the database helpers and one decision function, `settle()`. Every helper commits before it returns.
- `fetch_linkedin_job_data` keeps its exact return dict. A new sibling, `fetch_linkedin_job_result`, returns the same fields plus an `outcome`. `fetch_jd` caches that outcome on the job dict as `_linkedin_outcome`, next to the `_linkedin_company` and `_linkedin_title` it already caches.
- The orchestrator calls `fetch_jd` *before* the insert for a blank-company `gmail_linkedin` row. It reuses the JD it got, so there is no second get.
- Waiting rows are put at the front of the ingest list as a retry pass, so they follow the same dedup, insert, enrich and score path as fresh rows.

**Tech stack:** Python 3.12, SQLite (`findajob.db.connect`), pytest, ruff, mypy.

**Design source:** the approved design and its rulings are in the **Decisions** section of issue #1529. There is no separate spec file.

---

## Goal + scope

**Built here**
- Migration 0026, which creates `linkedin_company_waits`.
- `findajob.triage.company_waits`:
  - the constants `MAX_TRIES = 3`, `MAX_AGE_DAYS = 45` and `COUNTED_OUTCOMES`;
  - the database helpers;
  - the pure give-up rule;
  - `settle()`.
- `fetch_linkedin_job_result` and its outcome (`ok`, `no_company`, `row_error`, `account_error` or `refused`). `fetch_linkedin_job_data` becomes a wrapper that returns exactly today's dict.
- `fetch_jd` caches `_linkedin_outcome` for `gmail_linkedin` rows.
- In the orchestrator:
  - waiting rows are added to the owed-descriptions count before the searches;
  - a retry pass runs after the fetch;
  - the get runs before the insert for blank-company `gmail_linkedin` rows;
  - a company that resolves gets a second dedup with the real company;
  - the old post-insert blank-company block is removed, and the `dupe_after_enrichment` event with it.
- Tests for every case the issue lists, the CHANGELOG entry, and the reference docs.

The bug: a blank-company alert row whose get fails today is rejected permanently. Gmail reads mail by incremental position, so the email is never read again. The RapidAPI quota guard (#1094) makes that failure window up to a month long.

**Not in scope**
- Anything the user sees: no new text, no health-check line, no Next steps card, no setting.
- A per-run cap on retries.
- An operator summary line such as "N alerts are waiting". It is a separate proposal; its wording would need approval first.
- A `blank_company_resolved` event. It is not built (see F9).
- Re-running the aggregator noise filter after a company resolves. Today's code does not run it either.
- Unifying `scripts/backfill_jd.py`'s private `extract_job_id` with `findajob.cleaning.extract_linkedin_job_id`. This branch reads the stored `api_id` and does not touch that script.
- The pre-existing dedup property that a blank-company alert matches an older blank-company row with the same title (see F7).

## Global Constraints

- **Run every command from the worktree root:** `cd "$(git rev-parse --show-toplevel)"`, the `findajob-1529` worktree. The venv's editable install points at the main checkout, so every pytest, mypy and python command is prefixed `PYTHONPATH=$PWD/src`. The repo is public, so this plan writes no absolute home path.
- **Focused test command form:** `cd "$(git rev-parse --show-toplevel)" && PYTHONPATH=$PWD/src uv run pytest <files> -q`.
- **Lint and type commands:** `uv run ruff check src/ scripts/ tests/`, `uv run ruff format --check src/ scripts/ tests/`, `PYTHONPATH=$PWD/src uv run mypy src/findajob/`.
- **Constants** (module-level `Final` in `company_waits`; no env var and no setting):
  - `MAX_TRIES = 3`
  - `MAX_AGE_DAYS = 45`
  - `COUNTED_OUTCOMES = frozenset({"no_company", "row_error"})`
- **Outcome vocabulary.** `LinkedInOutcome = Literal["ok", "no_company", "row_error", "account_error", "refused"]` lives in `findajob.fetchers`.

  | Outcome | When |
  |---|---|
  | `ok` | 2xx with a company |
  | `no_company` | 2xx with no company field |
  | `row_error` | 2xx whose body has `hasError`; or HTTP 404 (LinkedIn answered that this posting is not found; lead ruling 2026-12-09) |
  | `account_error` | no key or no job id (no request sent); any exception, including every non-2xx other than 404 (401, 403, 5xx, and a 429 after its one retry), which reaches the handler through `raise_for_status`; a timeout; a JSON decode error |
  | `refused` | the gate raised `RapidAPIQuotaPaused` |

  Only `COUNTED_OUTCOMES` count as a try. A job dict with no `_linkedin_outcome` (for example a test stub of `fetch_jd`) is treated as `account_error`, which never counts.
- **Timestamps:**
  - Waits-table columns are naive UTC `YYYY-MM-DD HH:MM:SS`, written from the `company_waits._now()` seam (`datetime.now(UTC)`) and read back with `findajob.timeutil.parse_utc`.
  - A jobs row written by `company_waits` uses `_now().isoformat()`, as every other jobs write in the orchestrator does.
- **Commits (#1236):**
  - Every `company_waits` helper that writes commits before it returns, except `remove(..., commit=False)`, which exists only so the orchestrator can join the delete to the jobs insert's commit.
  - No write transaction may be open when a get runs. The gate takes `BEGIN IMMEDIATE` on its own connection to `pipeline.db`; an open triage write would turn every get into a gate fault.
- **Events** (`log_event` imported at module level in `company_waits`, so tests patch `company_waits.log_event`):
  - `blank_company_waiting`: `title` (first 80 chars), `api_id`, `outcome`, `tries`, `retry` (bool).
  - `blank_company_rejected`:
    - `title` (first 80 chars), `source="gmail_linkedin"`, `give_up` (`"tries"`, `"age"` or `"no_api_id"`), `tries`;
    - `job_id` of the row written, or `dupe_of` when a row with the same fingerprint already existed and no row was written.
  - No event key is named `error`, `exception` or `failed`, and no event name contains `error`. `health_check` matches on key names and event names only, so the value `outcome="row_error"` is safe.
  - Never written to `feedback_log`.
- **Test data:**
  - Hosts and titles are synthetic: `https://www.linkedin.com/jobs/view/4000000001/` and up, `Example Corp`, `Senior Widget Engineer`.
  - A test that needs a scored row uses the fixture prefilter title `Senior Software Engineer`, which `tests/fixtures/config/prefilter_rules.yaml` hard-rejects to score 1 with no LLM call.
  - HTTP is always mocked, and `RAPIDAPI_KEY=test-key`.
- **Commit messages:**
  - Conventional Commits. The body says why and ends with the line `Refs #1529`.
  - The trailer block follows that line:
    ```
    Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>
    Claude-Session: https://claude.ai/code/session_01XwDyUBFNtDVeCnYQi7tNxE
    ```
  - The PR body says `Closes #1529` and gets the `migration-required` label.

## Builder decisions and flagged points

**Decisions (pinned by tests)**

- **D1. The legacy dict is kept.** `fetch_linkedin_job_data` returns exactly `{"description", "company", "title"}`, plus `quota_paused: True` only when the outcome is `refused`. The new `fetch_linkedin_job_result` carries the outcome. These existing exact-equality assertions therefore pass with no edit:
  - `tests/test_auth_header_hardening.py:326` and `:570`;
  - the no-key and two success cases in `tests/test_fetchers_legacy_key_resolution.py`;
  - `test_429_twice_returns_no_description` and `test_paused_get_returns_none_fields_and_logs_nothing` in `tests/test_fetchers_linkedin_rate_limit.py`.

  `scripts/backfill_jd.py` and `scripts/backfill_linkedin_titles.py` are unchanged.
- **D2. The outcome travels on the job dict.** `fetch_jd` sets `job["_linkedin_outcome"]` for `gmail_linkedin` rows that have an `api_id`. The orchestrator keeps calling `fetch_jd` (now earlier), so the `_linkedin_title` cache used by `_resolve_degenerate_linkedin_title` (#656) keeps working. The existing test stubs `lambda job: "…"` keep working too: a missing outcome counts as no try.
- **D3. One retry list.** `company_waits.waiting_jobs(conn)` returns job dicts marked `_wait_retry: True`. The orchestrator iterates `[*waiting, *raw_jobs]`, so a waiting row whose company resolves goes through the normal dedup, insert, enrich and score path.
  - `jobs_fetched` and `adapters` are logged before the list is built and never see these rows.
  - The pass is skipped when the run is `offline` (see F2).
- **D4. Order inside `settle()`:**
  1. A fresh row whose URL is already waiting: refresh `title` and `location` only (never `first_seen_at` or `tries`), commit, return `"waiting"`. No get.
  2. No `api_id`: reject at once (`give_up="no_api_id"`) and return `"rejected"`. No get.
  2b. A retry row (`_wait_retry`): read its `tries` and `first_seen_at`; if `give_up_reason(tries, first_seen_at, now)` returns a reason, reject it with that reason and return `"rejected"`. **No get** (lead ruling 2026-12-09: the age limit exists to stop spending, so it never spends).
  3. Get through `fetch(job)` and store the JD as `job["_prefetched_jd"]`.
  4. A company came back: set `job["company"]` and return `"resolved"`. The waits row is **not** deleted here (see D5).
  5. Otherwise upsert the answer, adding 1 to `tries` only for a counted outcome, and commit.
  6. If `give_up_reason(tries, first_seen_at, now)` returns a reason, reject the row and return `"rejected"`. Otherwise log `blank_company_waiting` and return `"waiting"`.

  The give-up check runs **before** the get for a retry row (step 2b), and again after a counted answer (step 6). A row past 45 days is rejected with no get (see F3).
- **D5. Where a retried row leaves the waits table:**
  - in the same commit as its jobs insert (`company_waits.remove(conn, url, commit=False)` before the INSERT's `conn.commit()`), so a crash can neither lose nor double the alert;
  - with its own commit when it turns out to be a duplicate, at the first dedup or after its company resolves; losing a duplicate is harmless;
  - inside `_reject` at give-up, in the same commit as the jobs row.
- **D6. Duplicates found after the company resolves.** They are buffered with `(resolved_fp, url)` in `pending_duplicates` like any duplicate. A run-local `resolved_dupes: dict[str, str]` (URL to fingerprint) makes a later row in the same run with that URL a buffered duplicate with no second get. The `dupe_after_enrichment` event and its rejected-with-`dupe_of` row are removed.
- **D7. Give-up rows keep today's shape.**
  - One jobs row: `stage='rejected'`, `status='rejected'`, `reject_reason='Other'`, `company=''`, `source='gmail_linkedin'`, `fingerprint(title, "", location)`, `loose_fingerprint(title, "")`, and `stage_updated`, `created_at` and `updated_at` all set to now.
  - Two audit rows, as today: `stage None → discovered`, then `discovered → rejected`, both written with `commit=False` and committed together. `SET_ASIDE_SQL` (`web/job_actions.py:507`) needs the newest move into `rejected` to come from `discovered`, so the row keeps the label "findajob set this one aside". A single `None → rejected` audit row would make it read "You passed".
  - A no-`api_id` row uses the same helper, so its database result matches today's.
- **D8. Fingerprint guard at give-up.** `jobs.fingerprint` is `UNIQUE`. Before the INSERT, `_reject` looks for an existing row with that fingerprint. On a hit it writes no jobs row and no audit row, deletes the waits row, commits, and logs `blank_company_rejected` with `dupe_of=<that id>`. In the triage flow, the first dedup in the same iteration normally catches this case first, but the helper must not raise when called alone.
- **D9. Owed count.**
  - `rapidapi_quota.add_owed_descriptions(company_waits.count_waiting(conn))` is called once, after `conn` opens and before `for attempt in …`. Inside the loop, a fetch retry would add it again.
  - Each retry get is a `linkedin_get` with `retry=False`, so it pays one off.
- **D10. Logging.** `company_waits` logs its own two events through its module-level `log_event`. Tests capture them by patching `company_waits.log_event`. `_run_triage` captures only `orchestrator.log_event`.

**Flagged for the lead and the reviewers**

- **F1. Ruled 2026-12-09 (lead): a 404 counts as a try (`row_error`).** LinkedIn answered about that row, so a deleted posting stops after 3 gets instead of one paid get a day for 45 days. A 5xx is still `account_error` (never a try).
- **F2.** The retry pass is skipped when triage gives up offline (`offline = not raw_jobs and network_down`). The gate reserves before it sends, so each timed-out get would still use up quota. Waiting rows are retried on the next run that is online.
- **F3. Ruled 2026-12-09 (lead): no last get at the age limit.** A retry row past 45 days is rejected before any get, because the age limit exists to stop spending.
- **F4.** `blank_company_rejected.give_up` has a third value, `"no_api_id"`, beside `"tries"` and `"age"`, for the reject-at-once path.
- **F5.** Each account-wide failure of a waiting row's get still logs the existing `linkedin_get_error` event from `fetch_linkedin_job_result`. Its name contains `error`, so the health check's error-event alert counts it, as it does today for fresh rows. With a dead key and N waiting rows, that is up to N such events per run. No change is made.
- **F6.** No `blank_company_waiting` event is logged for a repeat email of a URL already waiting (the refresh). This keeps the log quiet.
- **F7.** Unchanged from today: a Gmail row's location is blank, which counts as coarse. The loose tier therefore matches any jobs row with the same title and a blank company, including earlier give-up rows. A waiting row can be absorbed as a duplicate of such a row.
- **F8.** Unchanged from today: the aggregator filter is not re-run after the company resolves.
- **F9.** No `blank_company_resolved` event is logged. A row that resolves on retry shows up as a normal new job or duplicate. Adding the event is one line if the lead wants it.

## Review Focus (for every Opus review and the Fable review)

1. **No write transaction is open across a get or across loop iterations.** Every `company_waits` writer commits. The probe tests in Tasks 3 and 4 assert that `BEGIN IMMEDIATE` succeeds from a second connection inside the get.
2. **No double get.** There is at most one get per URL per run:
   - a waiting URL seen again;
   - the same URL twice in one batch;
   - a retry that resolves to a duplicate and is then seen fresh;
   - a retry that resolves to a new job (the URL dedup catches the fresh copy).
3. **Try accounting.** Only `no_company` and `row_error` count. Refused, 429 after its retry, 401, 403, timeout, a missing key and a missing outcome never count.
4. **Give-up rows read "findajob set this one aside".** Check the two audit rows. There is no `feedback_log` row.
5. **The `fingerprint UNIQUE` constraint** can never raise inside triage (D8).
6. **The #656 degenerate-title swap** still works for a blank-company row that resolves.

## File Structure

| Path | Change | Responsibility |
|---|---|---|
| `src/findajob/migrations/0026_linkedin_company_waits.sql` | Create | `linkedin_company_waits` table |
| `src/findajob/fetchers/__init__.py` | Modify | `LinkedInOutcome`, `LinkedInJobResult`, `fetch_linkedin_job_result`; `fetch_linkedin_job_data` wraps it; `fetch_jd` caches `_linkedin_outcome` |
| `src/findajob/triage/company_waits.py` | Create | Constants, DB helpers, `give_up_reason`, `settle` |
| `src/findajob/triage/orchestrator.py` | Modify | Owed count, retry pass, `_existing_job` / `_buffer_duplicate` helpers, blank-company branch before the insert, old block removed |
| `tests/test_migration_0026_linkedin_company_waits.py` | Create | Migration |
| `tests/test_migrations_append_only.py`, `tests/fixtures/schema_baseline_fresh.json` | Modify | Pin and snapshot |
| `tests/test_db_migrate.py`, `tests/test_onboarding_restore.py` | Modify | Their schema-rewind scripts also drop the new table |
| `tests/test_fetchers_linkedin_outcome.py` | Create | Outcome mapping, legacy dict, `_linkedin_outcome` cache |
| `tests/test_company_waits.py` | Create | Module unit tests |
| `tests/test_triage_linkedin_company_waits.py` | Create | End-to-end triage tests |
| Docs (see Documentation Impact) | Modify | — |

## Tasks

### Task 1: Migration 0026 and the schema pins

**Files**
- Create: `src/findajob/migrations/0026_linkedin_company_waits.sql`, `tests/test_migration_0026_linkedin_company_waits.py`
- Modify:
  - `tests/test_migrations_append_only.py` (`_PINNED`);
  - `tests/fixtures/schema_baseline_fresh.json` (regenerated);
  - `tests/test_db_migrate.py` (the rewind script at about L124-126);
  - `tests/test_onboarding_restore.py` (the rewind script and its comment at about L505-511).

**Steps**
- [ ] **Confirm the worktree is the code under test.**
  - Run `cd "$(git rev-parse --show-toplevel)" && PYTHONPATH=$PWD/src uv run python -c "import findajob; print(findajob.__file__)"`.
  - Expected: a path ending `findajob-1529/src/findajob/__init__.py`. Otherwise stop and report.
- [ ] **Write the failing migration test** `tests/test_migration_0026_linkedin_company_waits.py`, modelled line for line on `tests/test_migration_0025_rapidapi_quota.py`, with `TABLE = "linkedin_company_waits"`:
  - `test_0025_database_lacks_the_table`: `_apply_files_through(conn, 25)`, and the table is absent.
  - `test_0026_adds_the_table_with_its_key`:
    - `_apply_files_through(conn, 25)`, then `apply_pending(conn)`;
    - the PK columns are `["url"]`;
    - the column names in order are `["url", "title", "location", "api_id", "first_seen_at", "tries", "last_try_at", "last_outcome"]`;
    - `schema_version >= 26`.
  - `test_fresh_database_has_the_table`:
    - `init_test_db`;
    - `INSERT INTO linkedin_company_waits (url, title, api_id, first_seen_at) VALUES ('https://www.linkedin.com/jobs/view/4000000001/', 'Senior Widget Engineer', '4000000001', '2026-12-09 00:00:00')` succeeds, and `tries` reads back `0` and `location` reads back `''`;
    - a second insert of the same URL raises `sqlite3.IntegrityError`.
- [ ] Run `PYTHONPATH=$PWD/src uv run pytest tests/test_migration_0026_linkedin_company_waits.py -q`. Expected: FAIL, because there is no table.
- [ ] **Create `0026_linkedin_company_waits.sql`** with exactly this content:
  ```sql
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
  ```
- [ ] **Fix the two rewind scripts**, which drop later tables before re-applying migrations:
  - `tests/test_db_migrate.py`: after `DROP TABLE rapidapi_quota;` add `DROP TABLE linkedin_company_waits;`.
  - `tests/test_onboarding_restore.py`:
    - after `"DROP TABLE rapidapi_quota; "` add `"DROP TABLE linkedin_company_waits; "`;
    - change the comment to `(0022 and 0024 add jobs columns, 0025 adds rapidapi_quota, 0026 adds linkedin_company_waits).`
- [ ] **Pin the migration and regenerate the snapshot.**
  - Run `sha256sum src/findajob/migrations/0026_linkedin_company_waits.sql` and add `"0026_linkedin_company_waits.sql": "<that hash>"` to `_PINNED`.
  - Run `UPDATE_SCHEMA_SNAPSHOT=1 PYTHONPATH=$PWD/src uv run pytest tests/test_schema_baseline_fresh.py -q`.
  - Run `git diff --stat tests/fixtures/schema_baseline_fresh.json` and confirm that only `linkedin_company_waits` was added.
- [ ] **Verification.**
  - Run `PYTHONPATH=$PWD/src uv run pytest tests/test_migration_0026_linkedin_company_waits.py tests/test_migration_0025_rapidapi_quota.py tests/test_migrations_append_only.py tests/test_schema_baseline_fresh.py tests/test_schema_baseline_legacy.py tests/test_migrations_canonical_shape.py tests/test_init_db_schema.py tests/test_db_migrate.py tests/test_onboarding_restore.py -q`. Expected: PASS.
  - Run ruff check and ruff format check on `tests/`. Expected: clean.
- [ ] **Commit** `feat(db): add linkedin_company_waits table (migration 0026)`.
  - Body: a blank-company LinkedIn alert row whose company lookup fails needs somewhere to wait that is not a jobs row, so no list or stage sees it. The change is additive: a plain CREATE TABLE with no backfill.
  - Body ends `Refs #1529`, then the trailers.

### Task 2: An outcome for the LinkedIn get

**Files**
- Modify: `src/findajob/fetchers/__init__.py`: `fetch_linkedin_job_data` (about L154-217) and the LinkedIn branch of `fetch_jd` (about L265-283).
- Create: `tests/test_fetchers_linkedin_outcome.py`

**Interfaces** (produced; used by Tasks 3 and 4)
```python
LinkedInOutcome = Literal["ok", "no_company", "row_error", "account_error", "refused"]

@dataclass(frozen=True)
class LinkedInJobResult:
    description: str | None
    company: str | None
    title: str | None
    outcome: LinkedInOutcome

def fetch_linkedin_job_result(job_id) -> LinkedInJobResult      # today's body; never raises
def fetch_linkedin_job_data(job_id) -> dict                      # wrapper; exactly today's dict
```

**Behaviour**
- `fetch_linkedin_job_result` takes today's body of `fetch_linkedin_job_data` unchanged: throttle sleep, gate call, 429 retry with `retry=True`, `_linkedin_rate_limit_stats`, the `linkedin_get_error` events, and cleaning. Only the returns change:
  - no key or no `job_id`: `(None, None, None, "account_error")`, with no sleep and no request;
  - `RapidAPIQuotaPaused`: `"refused"`, with no event;
  - HTTP 404 (checked on the final response, before `raise_for_status`): the `linkedin_get_error` event with `error="HTTPError"` (the same event a 404 logs today), and `"row_error"`;
  - any other exception: the `linkedin_get_error` event with `error=type(e).__name__` as today, and `"account_error"`;
  - `hasError`: the `linkedin_get_error` event with `errors=…` as today, and `"row_error"`;
  - success: `"ok"` when the cleaned company is truthy, else `"no_company"`.
- `fetch_linkedin_job_data(job_id)` builds `{"description": r.description, "company": r.company, "title": r.title}` and adds `"quota_paused": True` only when `r.outcome == "refused"`. Its docstring names the new function.
- `fetch_jd`:
  - The LinkedIn branch calls `fetch_linkedin_job_result(api_id)` and reads attributes.
  - For `source == "gmail_linkedin"` it also sets `job["_linkedin_outcome"] = result.outcome`, beside the existing `_linkedin_company` and `_linkedin_title` caches.
  - The rest is unchanged: a description is returned; a refused get returns the placeholder with no event; otherwise `linkedin_jd_missing` is logged and the placeholder returned.
  - `jobsapi_linkedin` rows get no cache keys.
  - Update the docstring.

**Steps**
- [ ] **Write the failing tests** in `tests/test_fetchers_linkedin_outcome.py`.
  - Fixtures (autouse):
    - `monkeypatch.setenv("RAPIDAPI_KEY", "test-key")`;
    - `monkeypatch.setattr(fetchers, "_LINKEDIN_GET_THROTTLE_SEC", 0)`;
    - `monkeypatch.setattr(fetchers, "time", MagicMock())`, so the Retry-After sleep is skipped.
  - Responses are `MagicMock`s:
    - `status_code` set;
    - `headers` a real dict;
    - `json.return_value` set;
    - `raise_for_status` either a no-op or `side_effect=requests.HTTPError("…")`.
  - Patch `requests.get` with `monkeypatch.setattr(requests, "get", MagicMock(...))`; the gate looks it up at call time.
  - Tests:
    - `test_ok_with_company`: 200 with `{"data": {"description": "A real job description, long enough.", "companyName": "Example Corp", "title": "Senior Widget Engineer"}}` gives `outcome == "ok"` and `company == "Example Corp"`.
    - `test_no_company`: 200 with a description and no company keys gives `"no_company"` and `company is None`.
    - `test_has_error_is_row_error`: 200 with `{"hasError": True, "errors": ["x"]}` gives `"row_error"`.
    - `@pytest.mark.parametrize("status", [401, 403, 500])` `test_non_2xx_is_account_error`.
    - `test_404_is_row_error`: a 404 response gives `"row_error"`, one `linkedin_get_error` event with `error == "HTTPError"`, and the legacy dict from `fetch_linkedin_job_data` is `{"description": None, "company": None, "title": None}`.
    - `test_429_after_its_retry_is_account_error`: two 429 responses; the second's `raise_for_status` raises. Gives `"account_error"` and exactly 2 `requests.get` calls.
    - `test_timeout_is_account_error`: `side_effect=requests.Timeout()`.
    - `test_no_key_is_account_error_without_a_request`: `monkeypatch.delenv("RAPIDAPI_KEY")` and `delenv("JOBS_API14_KEY", raising=False)`. `requests.get` is not called.
    - `test_refused_by_gate`: patch `rapidapi_quota.rapidapi_get` to raise `RapidAPIQuotaPaused(host="example.com", purpose="linkedin_get", reopens_on=date(2027, 1, 3), success_this_period=True)`. Gives `"refused"`, and no `linkedin_get_error` event (capture `fetchers.log_event`).
    - `test_legacy_dict_shape_per_outcome`, parametrized over the scenarios above:
      - `set(fetch_linkedin_job_data("4000000001"))` is `{"description", "company", "title"}`;
      - for refused it is that set plus `"quota_paused"`.
    - `test_fetch_jd_caches_outcome_for_gmail_linkedin`: a `gmail_linkedin` job with `api_id` and a no-company 200 gives `job["_linkedin_outcome"] == "no_company"` and no `_linkedin_company` key.
    - `test_fetch_jd_caches_ok_with_company`: `_linkedin_outcome == "ok"` and `_linkedin_company == "Example Corp"`.
    - `test_fetch_jd_no_outcome_for_jobsapi_linkedin`: `"_linkedin_outcome" not in job`.
    - `test_fetch_jd_no_outcome_without_api_id`: a `gmail_linkedin` job with no `api_id` gives the placeholder, no key, and no request.
- [ ] Run `PYTHONPATH=$PWD/src uv run pytest tests/test_fetchers_linkedin_outcome.py -q`. Expected: FAIL with `ImportError` on `fetch_linkedin_job_result`.
- [ ] **Implement** as specified. Add `from dataclasses import dataclass` and `from typing import Literal`.
- [ ] **Verification.**
  - Run `PYTHONPATH=$PWD/src uv run pytest tests/test_fetchers_linkedin_outcome.py tests/test_fetchers_linkedin_rate_limit.py tests/test_fetchers_linkedin_title.py tests/test_fetchers_legacy_key_resolution.py tests/test_auth_header_hardening.py tests/test_rapidapi_gate_inventory.py tests/test_job_url_safety.py tests/test_triage_linkedin_title_resolution.py -q`.
  - Expected: PASS, with **no edit** to any existing test (D1).
  - Run ruff check, ruff format check and `PYTHONPATH=$PWD/src uv run mypy src/findajob/`. Expected: clean.
- [ ] **Commit** `feat(fetchers): LinkedIn get reports whether LinkedIn answered about the row`.
  - Body: triage must tell an answer about one posting (no company, or `hasError`) from a failure of the whole account (refused by the quota guard, 401/403, 429 after its retry, timeout, no key), so that only real answers use up a waiting row's tries. `fetch_linkedin_job_data` keeps its exact dict for the backfill scripts and existing callers. `fetch_jd` caches the outcome next to the company and title it already caches.
  - Body ends `Refs #1529`, then the trailers.

### Task 3: `findajob.triage.company_waits`

**Files**
- Create: `src/findajob/triage/company_waits.py`, `tests/test_company_waits.py`

**Interfaces** (produced; used by Task 4)
```python
MAX_TRIES: Final = 3
MAX_AGE_DAYS: Final = 45
COUNTED_OUTCOMES: Final = frozenset({"no_company", "row_error"})
Verdict = Literal["resolved", "waiting", "rejected"]
GiveUp = Literal["tries", "age", "no_api_id"]

def _now() -> datetime                                     # datetime.now(UTC); test seam
def count_waiting(conn: sqlite3.Connection) -> int
def waiting_jobs(conn: sqlite3.Connection) -> list[dict[str, Any]]
    # ORDER BY first_seen_at, url; each dict:
    # {"title", "company": "", "url", "location", "source": "gmail_linkedin", "api_id", "_wait_retry": True}
def remove(conn: sqlite3.Connection, url: str, *, commit: bool = True) -> None
def give_up_reason(tries: int, first_seen_at: str | None, now: datetime) -> Literal["tries", "age"] | None
    # "tries" if tries >= MAX_TRIES; else "age" if parse_utc(first_seen_at) is None
    #   or now - first >= timedelta(days=MAX_AGE_DAYS); else None
def settle(conn: sqlite3.Connection, job: dict[str, Any], fetch: Callable[[dict[str, Any]], str]) -> Verdict
# private: _is_waiting, _refresh, _record_answer -> tuple[int, str], _reject(conn, job, *, give_up: GiveUp, tries: int)
```

**Behaviour**
- `settle` follows D4 exactly. It is called only for a `gmail_linkedin` job with a blank company that the first dedup did not match.
- `_record_answer(conn, job, outcome)`:
  - `INSERT INTO linkedin_company_waits (url, title, location, api_id, first_seen_at, tries, last_try_at, last_outcome) VALUES (?,?,?,?,?,?,?,?) ON CONFLICT(url) DO UPDATE SET tries = tries + excluded.tries, last_try_at = excluded.last_try_at, last_outcome = excluded.last_outcome`;
  - `excluded.tries` is `1` when `outcome in COUNTED_OUTCOMES` else `0`; `first_seen_at` and `last_try_at` are both `_now()` formatted as `%Y-%m-%d %H:%M:%S`;
  - then `SELECT tries, first_seen_at`, commit, and return them.
- `_refresh`: `UPDATE linkedin_company_waits SET title=?, location=? WHERE url=?`, then commit.
- `_reject`: D7 and D8. It runs the fingerprint lookup, then the INSERT and the two `write_audit(..., commit=False)` calls, then `DELETE FROM linkedin_company_waits WHERE url=?` and one commit, then logs `blank_company_rejected`.
- Rows are read by position, never by column name, so the helpers work with or without `sqlite3.Row`.
- No I/O at import.
- The module docstring says:
  - what waits and why: Gmail is not re-read;
  - that a waiting row is not a job;
  - the outcome rule and the two limits;
  - that every writer commits, so no write is open when a get runs.

**Steps**
- [ ] **Write the failing tests** in `tests/test_company_waits.py`.
  - Each test uses `init_test_db(tmp_path / "pipeline.db")` and a `conn` with `row_factory = sqlite3.Row`, as the orchestrator has.
  - Patch `company_waits.log_event` into a list, and `company_waits._now` to a fixed `NOW = datetime(2026, 12, 9, 12, 0, tzinfo=UTC)`.
  - Helpers:
    - `_job(url_n=1, title="Senior Widget Engineer", api_id=True, retry=False)` builds the dict.
    - `_seed_wait(conn, url, tries=0, first_seen="2026-12-01 00:00:00")`.
    - `_fetch(conn, *, company=None, outcome="no_company", calls)` returns a fake. It appends `job["url"]` to `calls`. It asserts that a second connection with `timeout=0` can `BEGIN IMMEDIATE` (then rolls back), proving no write is open. It sets `_linkedin_outcome` (`"ok"` when a company is given), sets `_linkedin_company` when a company is given, and returns `"A usable job description. " * 10`.
  - Tests:
    - `test_give_up_reason_rules`:
      - `(2, "2026-12-01 00:00:00")` gives `None`;
      - `(3, …)` gives `"tries"`;
      - `(0, "2026-10-25 12:00:00")` (45 days before `NOW`) gives `"age"`;
      - `(0, "2026-10-25 12:00:01")` gives `None`;
      - `(0, None)` and `(0, "garbage")` give `"age"`;
      - `(5, "2026-01-01 00:00:00")` gives `"tries"`.
    - `@pytest.mark.parametrize("outcome", ["refused", "account_error"])` `test_account_wide_failure_waits_without_a_try`:
      - verdict `"waiting"`; the waits row has `tries == 0`, `last_outcome == outcome` and `first_seen_at == "2026-12-09 12:00:00"`;
      - `SELECT COUNT(*) FROM jobs` and `FROM audit_log` are both 0;
      - one `blank_company_waiting` event with `outcome`, `tries == 0` and `retry is False`.
    - `test_missing_outcome_counts_no_try`: the fake sets no `_linkedin_outcome`. Gives tries 0 and `last_outcome == "account_error"`.
    - `@pytest.mark.parametrize("outcome", ["no_company", "row_error"])` `test_answer_about_the_row_counts_a_try`: gives tries 1.
    - `test_retry_adds_to_tries_and_keeps_first_seen`: seed tries 1, then a `retry=True` job with `no_company`. Gives tries 2, `first_seen_at` unchanged, and `retry is True` in the event.
    - `test_resolved_sets_company_and_jd_and_keeps_the_waits_row`: a retry job resolving `Example Corp` gives verdict `"resolved"`, `job["company"] == "Example Corp"` and `job["_prefetched_jd"]` set. The waits row is still present (D5), and no event is logged.
    - `test_repeat_url_refreshes_without_a_get`: seed tries 1. A fresh job with the same URL and title `Senior Widget Engineer II`, location `Remote`, gives verdict `"waiting"` and `calls == []`. Title and location are updated; tries and `first_seen_at` are unchanged; `conn.in_transaction is False`; no event.
    - `test_give_up_by_tries`: seed tries 2. A retry with `no_company` gives verdict `"rejected"` and:
      - one jobs row with `(stage, status, reject_reason, company, source) == ("rejected", "rejected", "Other", "", "gmail_linkedin")` and `fingerprint == fingerprint("Senior Widget Engineer", "", "")`;
      - audit rows `[(None, "discovered"), ("discovered", "rejected")]`, ordered by id;
      - `findajob.web.job_actions.set_aside_by_findajob(conn, job_id, "rejected", False) is True`;
      - `SELECT COUNT(*) FROM feedback_log` is 0;
      - the waits row is gone;
      - the event `blank_company_rejected` has `give_up == "tries"`, `tries == 3` and `job_id` equal to the row id.
    - `test_give_up_by_age_without_a_get`: seed `first_seen="2026-10-20 00:00:00"`, tries 0, and a resolving fake. `calls == []` (F3: no get at the age limit). Gives verdict `"rejected"` and `give_up == "age"`, with the same row and audit shape as the tries test.
    - `test_row_inside_the_age_limit_still_gets_its_get`: seed `first_seen="2026-10-25 12:00:01"` (just inside 45 days), tries 0, and a resolving fake. `calls` has one URL; verdict `"resolved"`.
    - `test_no_api_id_rejected_at_once`: a fresh job without `api_id` gives `"rejected"`, `calls == []`, no waits row, the same row and audit shape as the tries test (set aside True), and `give_up == "no_api_id"`, `tries == 0`.
    - `test_give_up_with_existing_fingerprint_writes_no_second_row`:
      - seed a jobs row with `fingerprint("Senior Widget Engineer", "", "")`, then seed a waits row with tries 2 for a different URL;
      - a retry with `no_company` raises nothing; the jobs count is unchanged; no new audit row; the waits row is gone;
      - the event has `dupe_of` equal to the seeded id and no `job_id`.
    - `test_count_and_waiting_jobs`: two seeded rows give `count_waiting == 2`; `waiting_jobs` returns them in `first_seen_at` order with exactly the dict keys in the interface.
    - `test_remove_without_commit_joins_the_callers_transaction`: `remove(conn, url, commit=False)` leaves `conn.in_transaction is True`; after `conn.rollback()` the row is still there.
    - `test_no_helper_leaves_a_transaction_open`: after each of `settle` (all verdicts), `remove(...)` and `_refresh`, `conn.in_transaction is False`.
    - `test_events_have_no_error_shaped_keys`: over every event captured in this file's scenarios (collect them in a module-level list, or re-run three scenarios), no key is in `{"error", "exception", "failed"}` and no name contains `error`.
- [ ] Run `PYTHONPATH=$PWD/src uv run pytest tests/test_company_waits.py -q`. Expected: FAIL with `ModuleNotFoundError`.
- [ ] **Implement** `company_waits.py`. Imports: `findajob.audit.log_event` and `write_audit`, `findajob.cleaning.fingerprint` and `loose_fingerprint`, `findajob.timeutil.parse_utc`.
- [ ] **Verification.**
  - Run `PYTHONPATH=$PWD/src uv run pytest tests/test_company_waits.py tests/test_triage_import_safety.py tests/test_job_actions.py -q`. Expected: PASS.
  - Run ruff check, ruff format check and `PYTHONPATH=$PWD/src uv run mypy src/findajob/`. Expected: clean.
- [ ] **Commit** `feat(triage): company_waits module for LinkedIn alerts with no company`.
  - Body:
    - one place decides whether a blank-company alert row resolves, waits or is given up;
    - tries count only answers about the row;
    - give-up writes the same rejected row and audit shape as before, so it still reads as set aside by findajob;
    - every write commits before a get can run.
  - Body ends `Refs #1529`, then the trailers.

### Task 4: Triage wiring

**Files**
- Modify: `src/findajob/triage/orchestrator.py`
- Create: `tests/test_triage_linkedin_company_waits.py`

**Changes** (line numbers are at `39b4989e`)
1. Add the import `from findajob.triage import company_waits`.
2. Add two module-level helpers next to `_flush_duplicate_groups`.
   - `_existing_job(conn, job, fp, lfp)`:
     - signature `(conn: sqlite3.Connection, job: dict, fp: str, lfp: str) -> sqlite3.Row | None`;
     - it moves L370-396 verbatim: the fingerprint lookup, then the URL fallback, then the loose tier with its `dedupe_loose_match` event.
   - `_buffer_duplicate(conn, pending, fp, url)`:
     - signature `(conn: sqlite3.Connection, pending: list[tuple[str, str]], fp: str, url: str) -> None`;
     - it moves L399-402: append, then flush at `DUPLICATE_FLUSH_BATCH`.
3. After `log_unknown_sources()` (L219) and before `network_down = False`, add:
   ```python
   # Waiting LinkedIn alert rows each get one LinkedIn get this run (#1529); count them as owed
   # before any search, and only once: the fetch loop below can run more than one attempt.
   rapidapi_quota.add_owed_descriptions(company_waits.count_waiting(conn))
   ```
4. After `offline = …` (L317), add:
   ```python
   # Blank-company LinkedIn alert rows still waiting for their company go first (#1529). They are
   # not fetched rows, so jobs_fetched (logged above) never counts them. Offline, a get would only
   # spend quota on a timeout, so they wait for the next run.
   waiting = [] if offline else company_waits.waiting_jobs(conn)
   resolved_dupes: dict[str, str] = {}  # url -> fingerprint of a blank-company row that resolved to a duplicate this run
   ```
5. Change `for job in raw_jobs:` to `for job in [*waiting, *raw_jobs]:`.
6. Replace L367-404 (fingerprints, dedup and the duplicate branch) with:
   ```python
   fp = fingerprint(job["title"], job.get("company", ""), job.get("location", ""))
   lfp = loose_fingerprint(job["title"], job.get("company", ""))
   if _existing_job(conn, job, fp, lfp):
       if job.get("_wait_retry"):
           company_waits.remove(conn, job["url"])
       _buffer_duplicate(conn, pending_duplicates, fp, job.get("url", ""))
       dupe_count += 1
       continue

   # A LinkedIn alert row with no company (#1529): ask LinkedIn for it before storing anything.
   # Resolved: dedup again with the real company. Otherwise the row waits in linkedin_company_waits
   # (no jobs row) or, past its limits or with no job id, is rejected by company_waits.
   jd_text: str | None = None
   if job.get("source") == "gmail_linkedin" and not job.get("company"):
       if job["url"] in resolved_dupes:
           _buffer_duplicate(conn, pending_duplicates, resolved_dupes[job["url"]], job["url"])
           dupe_count += 1
           continue
       if company_waits.settle(conn, job, fetch_jd) != "resolved":
           continue
       jd_text = job.pop("_prefetched_jd")
       fp = fingerprint(job["title"], job["company"], job.get("location", ""))
       lfp = loose_fingerprint(job["title"], job["company"])
       if _existing_job(conn, job, fp, lfp):
           if job.get("_wait_retry"):
               company_waits.remove(conn, job["url"])
           resolved_dupes[job["url"]] = fp
           _buffer_duplicate(conn, pending_duplicates, fp, job["url"])
           dupe_count += 1
           continue
   ```
   `settle` receives the module-global `fetch_jd`, looked up at call time, so the tests' `monkeypatch.setattr(orchestrator, "fetch_jd", …)` reaches it.
7. Join the waits delete to the jobs insert's commit. In the INSERT block (L409-430), between `conn.execute(INSERT…)` and `conn.commit()`, add:
   ```python
   if job.get("_wait_retry"):
       company_waits.remove(conn, job["url"], commit=False)  # leaves the waits table in the insert's commit
   ```
8. Change `jd_text = fetch_jd(job)` (L434) to `if jd_text is None: jd_text = fetch_jd(job)`. The comment says a resolved blank-company row already has its JD from the one get.
9. Delete L436-495, the old post-insert blank-company block, including the `dupe_after_enrichment` event. Leave `_resolve_degenerate_linkedin_title` and everything after it unchanged.

**Steps**
- [ ] **Write the failing tests** in `tests/test_triage_linkedin_company_waits.py`.
  - **Harness.** Reuse `_run_triage` and `_WorkingAdapter` from `tests/test_triage_adapter_isolation.py`. Local helpers:
    - `_seed(tmp_path)`: `init_test_db(tmp_path / "pipeline.db")` and return a connection. `_run_triage` re-inits idempotently.
    - `_seed_wait(conn, n, *, title="Senior Widget Engineer", tries=0, first_seen=<now-1d naive>)`:
      - URL `https://www.linkedin.com/jobs/view/40000000{n:02d}/`, `api_id` the digits;
      - commit.
    - `_GmailAlerts(rows)`: an adapter with `name = "gmail"` whose `fetch` returns copies of `rows`. Each row is `{"title", "company": "", "location": "", "url", "source": "gmail_linkedin", "api_id"}`.
    - `_triage(tmp_path, monkeypatch, adapters, fetch)`:
      - wraps `orchestrator.main` so that `orchestrator.fetch_jd` is set to `fetch` just before the real `main` runs, as in `test_fetch_jd_runs_with_no_write_lock_held`;
      - patches `company_waits.log_event` into the same list `_run_triage` returns (append and call through);
      - returns the events.
    - `_fake_fetch(calls, *, company=None, outcome="no_company", title=None)`: records `job["url"]`, sets `_linkedin_outcome`, `_linkedin_company` and `_linkedin_title` as given, and returns `"A usable job description. " * 10`.
    - For the real-fetch tests:
      - `monkeypatch.setenv("RAPIDAPI_KEY", "test-key")`;
      - `monkeypatch.setattr(fetchers, "_LINKEDIN_GET_THROTTLE_SEC", 0)`;
      - `monkeypatch.setattr(fetchers, "time", MagicMock())`;
      - `fetch=fetchers.fetch_jd`.
  - **Tests:**
    - `test_refused_get_waits_without_a_try`. Real `fetch_jd`; `rapidapi_quota.rapidapi_get` is patched to raise `RapidAPIQuotaPaused(...)`; one fresh alert. Then:
      - no jobs row and no audit row;
      - the waits row has tries 0 and `last_outcome == "refused"`;
      - one `blank_company_waiting` event with `outcome == "refused"`;
      - no `blank_company_rejected`.
    - `test_429_after_its_retry_waits_without_a_try`. Real `fetch_jd`; `requests.get` returns a 429 (headers `{"Retry-After": "1"}`) twice, and the second's `raise_for_status` raises `requests.HTTPError`. Then:
      - `requests.get.call_count == 2`;
      - no jobs row;
      - tries 0 and `last_outcome == "account_error"`.
    - `test_no_company_answer_counts_a_try`. Real `fetch_jd`; 200 with a description and no company. Then tries 1 and `last_outcome == "no_company"`.
    - `test_retry_resolves_to_a_duplicate`. Seed jobs row `("Senior Widget Engineer", "Example Corp", "", "https://example.com/widget/1", stage "scored")` and a waits row (n=1). The fake resolves `Example Corp`; no adapters return rows. Then:
      - the waits table is empty;
      - the jobs count is unchanged (1);
      - `duplicate_groups` holds `(fingerprint("Senior Widget Engineer", "Example Corp", ""), <wait url>)`;
      - `pipeline_complete.dupes == 1`;
      - no `dupe_after_enrichment` event;
      - `calls` has 1 URL.
    - `test_retry_resolves_to_a_new_job_that_is_scored`. Waits row titled `Senior Software Engineer`; the fake resolves `Example Corp`. Then:
      - one jobs row with company `Example Corp` and `raw_jd_text == "A usable job description. " * 10`;
      - `stage == "scored"` and `relevance_score == 1`;
      - `len(calls) == 1` (no second get);
      - the waits table is empty;
      - `pipeline_complete.new == 1`.
    - `test_give_up_by_tries_through_triage`. Seed tries 2; the fake gives `no_company`. Then:
      - a rejected `Other` row; `set_aside_by_findajob` is True;
      - no `feedback_log` row;
      - the event has `give_up == "tries"`;
      - the waits table is empty.
    - `test_give_up_by_age_through_triage`. Seed `first_seen` 46 days ago and tries 0; the fake gives `refused`. Then:
      - `len(calls) == 0` (no get at the age limit, F3);
      - a rejected row; `give_up == "age"`.
    - `test_repeat_email_for_a_waiting_url`. Seed tries 1 for n=1. The Gmail alert has the same URL with title `Senior Widget Engineer II`; the fake gives `no_company`. Then:
      - `calls == [url]` (the retry's get only);
      - tries 2; title `Senior Widget Engineer II`;
      - no jobs row.
    - `test_same_url_twice_in_one_batch_gets_once`. No seed; two identical fresh alerts; `no_company`. Then `len(calls) == 1`, one waits row, tries 1.
    - `test_resolved_duplicate_seen_again_gets_once`. As the duplicate test, plus a fresh Gmail alert with the wait's URL. Then:
      - `len(calls) == 1`;
      - `pipeline_complete.dupes == 2`;
      - the waits table is empty.
    - `test_retry_resolved_new_then_seen_fresh_is_a_url_duplicate`. As the new-job test, plus a fresh alert with the same URL. Then `len(calls) == 1`, one jobs row, `dupes == 1`.
    - `test_no_api_id_rejected_at_once`. A fresh alert with URL `https://www.linkedin.com/jobs/search/?keywords=widget` and no `api_id`. Then:
      - `calls == []`;
      - one rejected `Other` row with set aside True;
      - no waits row;
      - `give_up == "no_api_id"`.
    - `test_owed_count_includes_waiting_rows`. Seed 2 waits rows; a probe adapter records `rapidapi_quota.owed_descriptions()` inside `fetch`, as `test_gmail_linkedin_rows_add_owed` does. Then `seen == [2]`.
    - `test_jobs_fetched_counts_only_fetched_rows`. Seed 2 waits rows; adapters `[_WorkingAdapter()]`; the fake gives `no_company`. The single `jobs_fetched` event has `count == 1` and `adapters == {"working": 1}`.
    - `test_degenerate_title_still_resolved`. A fresh alert whose title is its URL, with blank company; the fake resolves `Example Corp` with `title="Senior Software Engineer"`. Then the stored title is `Senior Software Engineer` and `linkedin_title_autofix` is logged.
    - `test_gets_run_with_no_write_lock_held`. Seed one waits row and one fresh alert. The fake opens `sqlite3.connect(db, timeout=0)` and runs `BEGIN IMMEDIATE`, then rolls back. Then `probed == ["free", "free"]`.
- [ ] Run `PYTHONPATH=$PWD/src uv run pytest tests/test_triage_linkedin_company_waits.py -q`. Expected: FAIL.
- [ ] **Implement** changes 1 to 9.
- [ ] **Verification.**
  - Run `PYTHONPATH=$PWD/src uv run pytest tests/test_triage_linkedin_company_waits.py tests/test_company_waits.py tests/test_fetchers_linkedin_outcome.py tests/test_triage_adapter_isolation.py tests/test_triage_rapidapi_quota.py tests/test_triage_dedupe_lock.py tests/test_triage_dedup_tier2.py tests/test_triage_linkedin_title_resolution.py tests/test_triage_zero_fetch.py tests/test_triage_with_multiple_adapters.py tests/test_triage_free_mode.py tests/test_triage_shadow_pass.py tests/test_triage_prefilter_cost_logging.py tests/test_triage_archived_refetch.py tests/test_triage_import_safety.py tests/test_triage_pure.py tests/test_cost_log_model_is_called_model.py tests/test_web_board_rejected.py -q`. Expected: PASS.
  - Run `grep -n "dupe_after_enrichment" src/ scripts/ -r`. Expected: no output.
  - Run ruff check, ruff format check and `PYTHONPATH=$PWD/src uv run mypy src/findajob/`. Expected: clean.
- [ ] **Commit** `fix(triage): a LinkedIn alert with no company waits instead of being rejected`.
  - Body:
    - triage now asks LinkedIn for a blank company before storing the row;
    - a row with no answer waits in `linkedin_company_waits` and is retried once each run through the quota gate, counted as owed before the searches;
    - it is rejected as before only after 3 answers about the row or 45 days;
    - a duplicate found after the company resolves is buffered like any other, so the `dupe_after_enrichment` rejected row is gone;
    - waiting rows are not counted in `jobs_fetched`.
  - Body ends `Refs #1529`, then the trailers.

### Task 5: Docs and CHANGELOG

**Files**
- Modify: `CHANGELOG.md`, `docs/architecture/board-lifecycle.md`, `docs/architecture/data-ownership.md`, `docs/architecture/file-map.md`, `docs/architecture/models-and-paths.md`, `docs/architecture.md`.

**Steps**
- [ ] **Make each change** under Documentation Impact, exactly as written there.
- [ ] **Check:**
  - Run `grep -rn "dupe_after_enrichment\|blank_company_rejected" docs/ README.md AGENTS.md | grep -v docs/superpowers/`. The only hits are the new text and the historical CHANGELOG entry for #445, which is left as is.
  - Run `PYTHONPATH=$PWD/src uv run pytest tests/test_role_prompt_neutrality.py -q`, plus any docs test present (`ls tests | grep -i doc`).
  - Run `git diff --check`.
  - Expected: PASS and no output.
- [ ] **Commit** `docs: LinkedIn alerts waiting for their company and migration 0026`.
  - Body: the waiting state is not a stage, which table holds it and why it must be backed up, the two events, the owed count, and the migration note.
  - Body ends `Refs #1529`, then the trailers.

## Documentation Impact

- **`CHANGELOG.md` `[Unreleased]`:**
  - Under `### Migration required`, after the 0025 bullet: "**Migration 0026 adds the `linkedin_company_waits` table.** It applies itself when the container starts and only adds a table, so there is no operator step. Back up `data/pipeline.db` first, as for any migration. (#1529)"
  - A new `### Fixed` section after `### Added`: "**A LinkedIn job alert that arrives without its company is no longer thrown away when findajob can't look the company up.** findajob keeps it aside and tries again on the next daily runs, and once the company is known the job shows up like any other new match. (#1529)"
- **`docs/architecture/board-lifecycle.md`:** add a paragraph after "**Stage `rejected` with `dupe_of` set:**" (about L164):
  > **A LinkedIn alert waiting for its company (#1529) is not a stage.** A LinkedIn job alert from Gmail can give a title with no company. After the usual dedup checks find nothing, triage asks the LinkedIn get for the company before it stores the job. With a company, the row is checked for duplicates again and stored as a normal new job, using the description from that same get. Without one, the row goes to the `linkedin_company_waits` table instead of `jobs`, so no list, count, card or stage sees it, and each triage run asks again (one get per row per run, through the quota gate). A try counts only when LinkedIn answered about that row (no company, an error about the row, or not found); a refused, rate-limited, unauthorized or timed-out get never counts. After 3 counted tries, or 45 days after the alert was first seen (checked before the get, so the age limit spends nothing), triage writes the job at `stage='rejected'`, `status='rejected'`, `reject_reason='Other'` with the audit rows `None → discovered` and `discovered → rejected`, so it reads "findajob set this one aside". It logs `blank_company_rejected` and writes no `feedback_log`. A URL with no LinkedIn job id cannot be asked about and is rejected at once the same way. A duplicate found once the company is known is buffered like any other duplicate; it is no longer written as a rejected row with `dupe_of`.
- **`docs/architecture/data-ownership.md`:** add a row after `data/pipeline.db`:
  `| `linkedin_company_waits` (a table in `data/pipeline.db`, #1529) | Pipeline-generated (LinkedIn alerts from Gmail still waiting for their company) | **Yes** — backed up and restored with `data/pipeline.db`; nothing else to copy | **No** — Gmail reads each email once, so a waiting alert that is lost never comes back |`
- **`docs/architecture/file-map.md`:**
  - Append to the migrations line: `; 0026 adds `linkedin_company_waits` (LinkedIn alerts waiting for their company, #1529)`.
  - Add `<repo>/src/findajob/triage/company_waits.py # LinkedIn alerts with no company (#1529): the `linkedin_company_waits` helpers, the try and age limits, and `settle` (resolve, wait or give up); every write commits before a get` after the `rapidapi_quota_store.py` entry.
  - Add these test entries near the other triage and migration tests:
    - `tests/test_migration_0026_linkedin_company_waits.py` (migration 0026);
    - `tests/test_fetchers_linkedin_outcome.py` (the LinkedIn get's outcome and the unchanged legacy dict);
    - `tests/test_company_waits.py` (the waits module);
    - `tests/test_triage_linkedin_company_waits.py` (triage: wait, retry, resolve, give up, owed count, `jobs_fetched`).
- **`docs/architecture/models-and-paths.md`, § RapidAPI quota guard:**
  - In **The owed count**, append: "Triage also adds the number of rows in `linkedin_company_waits` (#1529) once, before the searches run, because each of those rows gets one LinkedIn get in that run."
  - After the events table, add a paragraph:
    > **LinkedIn alerts with no company (#1529).** `fetch_linkedin_job_result` returns the get's `outcome`: `ok`, `no_company`, `row_error` (`hasError` or a 404), `account_error` (no key, any other non-2xx including a 429 after its retry, a timeout or another exception) or `refused` (the guard). `fetch_linkedin_job_data` keeps its old dict, and `fetch_jd` caches the outcome as `_linkedin_outcome`. Only `no_company` and `row_error` use up one of a waiting row's 3 tries. Events: `blank_company_waiting` (`title`, `api_id`, `outcome`, `tries`, `retry`) and `blank_company_rejected` (`job_id` or `dupe_of`, `title`, `source`, `give_up` = `tries`, `age` or `no_api_id`, `tries`). See [`board-lifecycle.md`](../../architecture/board-lifecycle.md) for the waiting state.
- **`docs/architecture.md` § Supporting tables:** add the row `| `linkedin_company_waits` | LinkedIn alerts from Gmail with no company yet; triage asks again each run and gives up after 3 answers or 45 days (#1529) |`.
- **In-code docstrings:**
  - `fetch_linkedin_job_result` (the outcome rule);
  - `fetch_linkedin_job_data` (wrapper, unchanged dict);
  - `fetch_jd` (`_linkedin_outcome`);
  - the module docstring of `company_waits`;
  - the comments at the new orchestrator branch, the retry pass and the owed count.
- **No change needed, with the reason:**
  - `docs/architecture/web-frontend.md`: the set-aside label is unchanged, because the audit shape is today's.
  - `docs/troubleshooting.md`: it has no entry on blank-company rows.
  - `docs/operations/config-reference.md` and `data/.env.example`: no setting.
  - `AGENTS.md`: no new rule. § LinkedIn JD Fetch still holds.
  - `README.md` and `docs/getting-started/*`: nothing the user sees.
  - `docs/architecture/scripts.md`: the backfill scripts are unchanged.
  - Spec: none. The design is recorded in #1529's Decisions. If the lead wants D1 to D10 and F1 to F9 recorded, append them to the issue, not to a new file.

## Verification gate

Run from the worktree root (`cd "$(git rev-parse --show-toplevel)"`):

- [ ] `PYTHONPATH=$PWD/src uv run python -c "import findajob; print(findajob.__file__)"` prints a path inside `findajob-1529/src`.
- [ ] `uv run ruff check src/ scripts/ tests/` and `uv run ruff format --check src/ scripts/ tests/` report nothing.
- [ ] `PYTHONPATH=$PWD/src uv run mypy src/findajob/` reports no errors.
- [ ] The focused tests pass:
  ```
  PYTHONPATH=$PWD/src uv run pytest -q \
    tests/test_migration_0026_linkedin_company_waits.py tests/test_migrations_append_only.py \
    tests/test_schema_baseline_fresh.py tests/test_schema_baseline_legacy.py tests/test_migrations_canonical_shape.py \
    tests/test_init_db_schema.py tests/test_db_migrate.py tests/test_onboarding_restore.py \
    tests/test_fetchers_linkedin_outcome.py tests/test_fetchers_linkedin_rate_limit.py tests/test_fetchers_linkedin_title.py \
    tests/test_fetchers_legacy_key_resolution.py tests/test_auth_header_hardening.py tests/test_rapidapi_gate_inventory.py \
    tests/test_company_waits.py tests/test_triage_linkedin_company_waits.py tests/test_triage_adapter_isolation.py \
    tests/test_triage_rapidapi_quota.py tests/test_triage_dedupe_lock.py tests/test_triage_dedup_tier2.py \
    tests/test_triage_linkedin_title_resolution.py tests/test_triage_zero_fetch.py tests/test_triage_with_multiple_adapters.py \
    tests/test_job_actions.py tests/test_web_board_rejected.py
  ```
- [ ] `grep -rn "dupe_after_enrichment" src/ scripts/` gives no output.
- [ ] **Full suite:** only in a slot the foreman grants, never during the tasks. The command is `PYTHONPATH=$PWD/src uv run pytest tests/ -q -n 2`. CI runs it serially.
- [ ] **Fable review** of the whole branch has passed, and its findings are addressed.
- [ ] **PR:**
  - the body says `Closes #1529` and ends with the Claude Code line from the session's attribution;
  - the `migration-required` label is added when the PR opens.
- [ ] **After deploy, outside this PR:**
  - On an instance, `blank_company_waiting` events appear for alert rows that would have been `blank_company_rejected` before.
  - Within a few runs, some waiting rows become jobs or duplicates (the waits table shrinks). Note the counts on #1529, with no instance names.

## Self-review checklist

**Spec coverage (design sections and rulings to tasks)**

| Design point / ruling | Task |
|---|---|
| 1. Side table, additive migration 0026; a waiting row is not a jobs row | 1, 3 |
| 2. Today's noise filters and dedup run first; then the waits-URL check (refresh, no get) | 3 (`settle` step 1), 4 (order in the loop) |
| 2. Get before insert; resolved → dedup again → buffered duplicate or insert with the JD already fetched | 4 (changes 6 to 8) |
| 2. No company → waits; no jobs row, no audit row; `blank_company_waiting` | 3 |
| 2. No job id in the URL → rejected at once | 3, 4 |
| 2. `dupe_after_enrichment` removed; the duplicate is buffered normally | 4 (change 9), D6 |
| 3. Retry pass after the fetch, before fresh rows; not in `jobs_fetched` or adapter counts | 4 (changes 4 and 5), D3 |
| 3. Added to the owed count; one get per row per run through the gate; no cap | 4 (change 3), D9 |
| 3. Success → waits row removed; normal new row (dedup, insert, enrich, score) | 4 (changes 6 and 7), D5 |
| 4. A try counts only for an answer about the row; account-wide failures never count | 2, 3 |
| 4. `outcome` from the LinkedIn get without breaking callers | 2, D1, D2 |
| 4. 3 tries or 45 days, module constants | 3 |
| 4. Give-up: rejected/`Other` row, audit, `blank_company_rejected` with `give_up`, no `feedback_log`, waits row deleted | 3, D7, D8 |
| 5. Nothing the user sees; no settings; no health-check line | none added (checked in review) |
| 6. Migration label, CHANGELOG, board-lifecycle, data-ownership | 1, 5 |
| The issue's test list: refused, 429, no-company counted, retry dup, retry new scored, give-up by tries and by age, repeat email, no `api_id`, owed count, `jobs_fetched` | 4 (end to end), 3 (unit), 2 (outcome mapping) |
| Same URL twice in one run; retry-resolved URL seen fresh | 4, D6 |
| Age check on naive-UTC timestamps | 3 (`give_up_reason` boundary test) |

**Placeholder scan.** No step leaves a "TBD" or "TODO". The only value computed at run time is the migration's SHA-256, which Task 1 computes and pastes.

**Contract consistency**
- `LinkedInOutcome` values are identical in Task 2, `COUNTED_OUTCOMES` in Task 3, and the docs.
- The job-dict keys:
  - `_linkedin_outcome`, set by `fetch_jd` in Task 2 and read by `settle` in Task 3;
  - `_prefetched_jd`, set by `settle` in Task 3 and popped by the orchestrator in Task 4;
  - `_wait_retry`, set by `waiting_jobs` in Task 3 and read by `settle` and the orchestrator in Task 4.
- `settle(conn, job, fetch) -> Verdict` is used with the orchestrator's module-global `fetch_jd`.
- `remove(conn, url, *, commit=True)` is called with `commit=False` only inside the insert block.
- `blank_company_rejected.give_up` is `tries`, `age` or `no_antml:api_id` in Task 3, Task 4 and the docs (F4). Read that last value as `no_api_id`; it is the same value everywhere.
- The audit shape `None → discovered`, then `discovered → rejected`, is the same in Task 3, Task 4 and board-lifecycle.md.

### Critical Files for Implementation
- src/findajob/triage/orchestrator.py
- src/findajob/triage/company_waits.py (new)
- src/findajob/fetchers/__init__.py
- src/findajob/migrations/0026_linkedin_company_waits.sql (new)
- src/findajob/web/job_actions.py (read only: `SET_ASIDE_SQL` fixes the give-up audit shape)