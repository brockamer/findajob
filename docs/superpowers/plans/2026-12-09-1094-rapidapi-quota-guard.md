# RapidAPI Quota Guard Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** findajob stops sending RapidAPI requests before a plan that bills overage starts charging extra. When searches pause it sends the user one plain notice, and it writes the plan's usage as log events for whoever runs the instance.

**Architecture:** One gate module, `findajob.fetchers.rapidapi_quota`, sends every billed RapidAPI request. For each request it reserves room in one SQLite write transaction on a new `rapidapi_quota` table (migration 0025), sends the request, and stores the quota headers from the response. The fits rules are pure functions over a `QuotaRow` dataclass. Every call site handles `RapidAPIQuotaPaused` as "no rows". An inventory test fails when any other module sends a RapidAPI request.

**Tech Stack:** Python 3.12, `requests`, SQLite (`findajob.db.connect`, `BEGIN IMMEDIATE`), FastAPI + Jinja (feed-config page), pytest, ruff, mypy.

**Spec:** `docs/superpowers/specs/2026-12-08-1094-rapidapi-quota-guard.md`

---

## Goal + scope

**Built here.**
- Migration 0025 adds the `rapidapi_quota` table, with a small store module over it.
- The gate's rules: settings, key fingerprint, quota period and reset, the fits rule, the descriptions still owed, header recording, the last 2xx answer, and fault handling.
- The three jobs-api14 adapters send `fetch`, retries and `live_test` through the gate.
- The LinkedIn get (`fetch_linkedin_job_data`) goes through the gate, so `fetch_jd` and both manual backfill scripts do too.
- Triage resets the run state, adds the owed count for Gmail rows, and writes a per-run summary.
- The onboarding key check gets a third outcome, "unchecked", and the #1460 source swap treats it as not ready.
- The feed setup page shows a plain sentence while searches are paused.
- One user notice per period at the first refusal.
- The dead-feed health check stays quiet during a pause.
- An inventory test, the docs, and a CHANGELOG entry with `### Migration required`.

The point is that a plan which bills overage never charges extra because findajob kept calling, even when several instances share one key.

**Not in scope.**
- Routing operator detail to a separate operator ntfy topic: #1482.
- Watching upstream plan or price changes: #1521.
- One snapshot row per endpoint group. It is needed only if the first live header reading after deploy shows that headers differ by endpoint. It would be a follow-up issue filed then, not built here.
- Detecting a hard-limited plan from headers. No reliable signal has been verified, so only the setting exists.
- The retired JSearch adapter (#1095). It is unregistered, and the inventory test allowlists it with a reason.
- A scheduled refill of `[LinkedIn JD unavailable …]` rows. The spec accepts the placeholder.

## Global Constraints

- Env var `FINDAJOB_RAPIDAPI_GUARD`, default `on`. Only `off` (case-insensitive, trimmed) turns refusals off. Counting continues either way.
- Env var `FINDAJOB_RAPIDAPI_PLAN_BILLS_OVERAGE`, default `yes`. Only `no` means a hard-limited plan, which always fits.
- Env var `FINDAJOB_RAPIDAPI_FLOOR_PERCENT`, default `5`. It accepts an integer from 0 to 100.
- Env var `FINDAJOB_RAPIDAPI_MONTHLY_LIMIT` is unset by default. It accepts a positive integer and is used only when the headers give no limit.
- Any unreadable setting value falls back to its safe default and logs `rapidapi_quota_setting_invalid` with `setting` and `value`. No setting value can turn the guard off except `FINDAJOB_RAPIDAPI_GUARD=off`.
- Built-in monthly limit when nothing else is known: `150` (`BUILTIN_MONTHLY_LIMIT`).
- `page_rows`: `linkedin_search` 10, `bing_search` 18, `indeed_search` 0. Every other purpose reserves 1 and adds no owed count.
- Warning threshold: 80% of the limit (`WARNING_PERCENT = 80`), once per period, only when the plan bills overage.
- Events:
  - `rapidapi_quota_guard_tripped`
  - `rapidapi_quota_refused` (the per-run summary)
  - `rapidapi_quota_usage`
  - `rapidapi_quota_warning`
  - `rapidapi_quota_guard_fault`
  - `rapidapi_quota_setting_invalid`
- No guard event name contains `error`. No guard event has a key named `error`, `exception` or `failed`.
- Notification kind: `rapidapi_quota_paused`, added to `NOTIFICATION_KINDS` in `src/findajob/notifications/ntfy.py`.
- String A, the ntfy notice, verbatim:
  - Title: `A job search service is paused`
  - Body: `findajob has paused one of its job search services until <date> so it isn't charged extra. Nothing for you to do.`
- String B, the feed setup page, verbatim: `One of the job search services is paused until <date> so it isn't charged extra. Nothing for you to do.`
- `<date>` is the local reopening day in the stack's time zone (`findajob.timeutil.local_tz()`), as the month name and the day without zero padding, for example `January 3`. Build it as `f"{d:%B} {d.day}"` and never with `%-d`.
- No new user-facing text other than strings A and B. Two borderline cases are under Flagged points: the notification badge label and the swap-skip wording.
- Never log, store or render the API key. The key fingerprint is `sha256(key).hexdigest()[:16]`. It is stored as `key_fp` and never logged.
- Fail closed for RapidAPI only: a gate fault refuses that one request. Triage and every non-RapidAPI source continue.
- The gate sends with `requests.get(url, headers=…, params=…, timeout=…)`, looked up as an attribute of the `requests` module at call time. Every adapter keeps `import requests`, so existing patches such as `patch("findajob.fetchers.adapters.jobs_api14.requests.get")` and `patch("requests.get")` still intercept the call.
- Paths come from `findajob.paths.BASE`. Tests use `tmp_path` and no absolute paths. HTTP is always mocked, with no live RapidAPI call. Hosts and names in tests are synthetic (`example.com`, `test-key`).
- The repo is public: no host names, deployment paths, instance names or people in code, tests, docs or commit messages.
- **Run every command from the worktree root**: `cd "$(git rev-parse --show-toplevel)"`, the `findajob-1094` worktree. The venv's editable install points at the main checkout, so every pytest and mypy command is `PYTHONPATH=src uv run …`.
- **Testing:** run only the focused test files named in a task, in the foreground, one pytest process at a time.
  - Never run the full suite, mutation runs, `rm` by glob, or `git add -A`/`git add .`. Add files by exact path.
  - Before each commit, run `git branch --show-current` and confirm it starts with `feature/1094`.
  - If an existing assertion fails and this plan does not name it, report it. Do not rewrite it.
- **Commits:** Conventional Commits with `(#1094)` and a body that says why. Every message ends with:
  ```
  Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>
  Claude-Session: https://claude.ai/code/session_01XwDyUBFNtDVeCnYQi7tNxE
  ```

## Review Focus

1. **Time-zone boundaries, pinned in Task 2.** A `reset_at` of `2027-01-01 03:00Z` on an `America/Los_Angeles` stack reopens on **December 31**. `2026-12-31T23:30-08:00` (`2027-01-01T07:30Z`) is still the December calendar period. Both tests are in `tests/test_rapidapi_quota_rules.py`.
2. **Header parsing, pinned in Tasks 2 and 3.** Only digit strings count. `MagicMock` headers, `"abc"`, `"-1"` and `"1.5"` are absent. An epoch-like reset value above 40 days is ignored. A 401 or 403 with no quota headers leaves a good snapshot unchanged.
3. **Concurrent reservation from two processes, pinned in Task 3.** Two connections race over a row with exactly 2 slots left, and exactly 2 requests are sent. A new key mid-period gets a fresh row and never inherits a pause.
4. **Fault, pinned in Tasks 3 and 5.** Each of these refuses only that request, logs `rapidapi_quota_guard_fault`, and triage keeps running: a locked DB, a missing DB file (never created), a crash after the send. Triage calls `fetch_jd` with no write transaction open on `pipeline.db`. An open one would turn every LinkedIn get into a fault.
5. **Owed count, pinned in Task 3.** It never goes below zero. It resets at triage start. A retry or a refused get never pays one off. A search that would eat the room owed for descriptions is refused at the exact boundary.

## Builder decisions and flagged points

These are the points the spec leaves to the builder. Task 9 appends them to the spec as "Decisions made during implementation".

- **D1. Atomic reservation.** Each reservation is one `BEGIN IMMEDIATE` write transaction:
  - load the row;
  - `roll_period`;
  - `decide` (pure);
  - save;
  - `COMMIT`.

  SQLite's write lock serialises it across processes, which gives the guarantee the spec's "one atomic UPDATE" names. Task 3 pins it with two connections.
- **D2. Period.**
  - The row stores `period_end`. The count resets only when `now >= period_end`.
  - `period_end` is the latest header reset when one is known, or the first instant of next month in the stack's time zone.
  - A response that carries a reset sets `period_end` to it.
  - The jitter in a computed reset never resets the count early, because the reset is compared as a time and never used as a key.
- **D3. Need.** A search needs `1 + page_rows + owed`. A get, `live_test` or `key_check` needs `1`. A retry passes `retry=True`: it reserves as usual but never pays off an owed description.
- **D4. Guard off, or a plan that does not bill overage.** The request always fits, even on a DB fault. The fault is logged and that request goes uncounted.
- **D5. Fault.** `RapidAPIQuotaPaused(reopens_on=None)` is raised with no notice and no tripped event. The fault event is logged once per process per phase. The per-run summary counts faults.
- **D6. Per-run summary.** `emit_run_summary()` runs at the end of triage and of both backfill scripts. It writes:
  - `rapidapi_quota_refused` when anything was refused this run;
  - `rapidapi_quota_usage` once per local day per row of the current key.

  The dead-feed check is quiet when either `rapidapi_quota_guard_tripped` or `rapidapi_quota_refused` falls in its window. Tripped fires once per period, so on day 2 of a pause only the summary is still in the window.
- **D7. Key check.** `verify_rapidapi_key` returns `tuple[bool | None, str | None]`, where `(None, None)` means unchecked. This keeps the existing two-tuple fakes valid, and both callers test `is False` and `is None` explicitly.
- **D8. Feed page.** A paused `live_test` returns the new bucket `"paused"` with `ok=True` and `paused_until`. The route neither saves the key to `.env` nor removes it from the process environment. A fault returns bucket `"server"`.
- **D9. Rows without a description.** The count of LinkedIn rows stored without a description is the number of refused `linkedin_get` reservations with `retry=False` this period (`period_unfilled`).
- **D10. The key check's transport.** `rapidapi_smoke` moves from `urllib` to the gate (`requests`). Every message is unchanged except the network-failure parenthesis, which shows `type(e).__name__` instead of urllib's `reason`.

**Flagged, for the reviewer.**
- **F1. Notification badge.** The in-app notification list renders `kind_label`. Without an entry it would show "Rapidapi Quota Paused", which is a technical word. The plan sets the label to the approved title, `A job search service is paused`, so no new copy is added. A shorter label needs sign-off.
- **F2. Swap-skip wording.** `successor_ready` returns reason `unchecked`. `_source_issues` in the health check has no branch for it and falls back to the existing "triage has not tried yet" wording. No new health-check text is added.
- **F3. A 200 that reports an error.** A 200 response whose body says `hasError: true` counts as a 2xx success, as the spec says literally. While paused, the key check would then say "works" for that key. A test pins this.
- **F4. Gmail runs after the searches.** `REGISTERED_ADAPTERS` runs Gmail after the jobs-api14 searches, so the owed count added for Gmail rows affects only a fetch retry attempt in the same run. It is built as the spec says anyway.

## File Structure

| Path | Change | Responsibility |
|---|---|---|
| `src/findajob/migrations/0025_rapidapi_quota.sql` | Create | `rapidapi_quota` table |
| `src/findajob/fetchers/rapidapi_quota_store.py` | Create | `QuotaRow`; open, begin-write, load, save and list rows; no rules |
| `src/findajob/fetchers/rapidapi_quota.py` | Create | The gate: settings, rules, `rapidapi_get`, owed count, events, notice, strings A and B |
| `src/findajob/fetchers/adapters/jobs_api14.py` | Modify | LinkedIn search and `live_test` through the gate; adds owed rows |
| `src/findajob/fetchers/adapters/jobs_api14_indeed.py` | Modify | Indeed search and `live_test` through the gate |
| `src/findajob/fetchers/adapters/jobs_api14_bing.py` | Modify | Bing search, get and `live_test` through the gate |
| `src/findajob/fetchers/adapters/base.py` | Modify | `LiveTestBucket` gains `"paused"`; `LiveTestResult.paused_until` |
| `src/findajob/fetchers/__init__.py` | Modify | `fetch_linkedin_job_data` through the gate; `fetch_jd` handles a paused get quietly |
| `src/findajob/triage/orchestrator.py` | Modify | Reset run state; Gmail owed count; end-of-run summary |
| `src/findajob/onboarding/rapidapi_smoke.py` | Modify | Key check through the gate; tri-state result |
| `src/findajob/web/routes/onboarding.py` | Modify | Unchecked key is saved with no error |
| `src/findajob/fetchers/adapters/registry.py` | Modify | `successor_ready`: unchecked means not ready |
| `src/findajob/web/routes/onboarding_feed_config.py` | Modify | Paused result: no save, no rollback, string B |
| `src/findajob/web/templates/onboarding_feed_config/_live_test_result.html` | Modify | `paused` branch |
| `src/findajob/notifications/ntfy.py` | Modify | Kind `rapidapi_quota_paused` |
| `src/findajob/web/routes/notifications.py` | Modify | Badge label (F1) |
| `src/findajob/notifications/health_check.py` | Modify | Dead-feed check skips RapidAPI sources during a pause |
| `scripts/backfill_jd.py` | Modify | LinkedIn get through `fetch_linkedin_job_data`; summary at end |
| `scripts/backfill_linkedin_titles.py` | Modify | Summary at end |
| `tests/conftest.py` | Modify | Autouse gate isolation (tmp DB, notice recorder, run-state reset) |
| `tests/test_migration_0025_rapidapi_quota.py` | Create | Migration |
| `tests/test_rapidapi_quota_store.py` | Create | Store |
| `tests/test_rapidapi_quota_rules.py` | Create | Pure rules, strings |
| `tests/test_rapidapi_quota_gate.py` | Create | `rapidapi_get`, concurrency, faults, events, notice |
| `tests/test_triage_rapidapi_quota.py` | Create | Orchestrator wiring |
| `tests/test_rapidapi_gate_inventory.py` | Create | No RapidAPI request outside the gate |
| `tests/test_migrations_append_only.py`, `tests/fixtures/schema_baseline_fresh.json` | Modify | Pin and snapshot |
| Existing tests extended (named per task) | Modify | See tasks |
| Docs (see Documentation Impact) | Modify | See there |

## Tasks

### Task 1: Migration 0025 and the quota store

**Files**
- Create: `src/findajob/migrations/0025_rapidapi_quota.sql`, `src/findajob/fetchers/rapidapi_quota_store.py`
- Modify: `tests/test_migrations_append_only.py` (`_PINNED`), `tests/fixtures/schema_baseline_fresh.json` (regenerated)
- Test: `tests/test_migration_0025_rapidapi_quota.py`, `tests/test_rapidapi_quota_store.py`

**Interfaces.** This task consumes `findajob.db.connect` and `findajob.timeutil.parse_utc`. It produces the following in `findajob.fetchers.rapidapi_quota_store`:

```python
@dataclass(frozen=True)
class QuotaRow:
    host: str
    key_fp: str
    hdr_limit: int | None = None
    hdr_remaining: int | None = None
    hdr_reset_at: datetime | None = None      # aware UTC
    hdr_seen_at: datetime | None = None
    last_success_at: datetime | None = None
    period_started_at: datetime | None = None
    period_end: datetime | None = None
    period_count: int = 0
    period_refused: int = 0
    period_unfilled: int = 0
    paused_announced_at: datetime | None = None
    warned_at: datetime | None = None
    usage_logged_on: str | None = None        # local YYYY-MM-DD

def open_quota_db(path: Path, timeout: float) -> sqlite3.Connection   # FileNotFoundError if path absent (never creates); isolation_level=None
def begin_write(conn: sqlite3.Connection) -> None                      # executes "BEGIN IMMEDIATE"
def load_row(conn: sqlite3.Connection, host: str, key_fp: str) -> QuotaRow   # absent → QuotaRow(host, key_fp)
def save_row(conn: sqlite3.Connection, row: QuotaRow) -> None           # INSERT … ON CONFLICT(host, key_fp) DO UPDATE SET every column
def rows_for_key(conn: sqlite3.Connection, key_fp: str) -> list[QuotaRow]
```

Datetimes are stored as naive UTC `YYYY-MM-DD HH:MM:SS` and read back with `parse_utc`.

**Steps**

- [ ] **Confirm the worktree is the code under test.**
  - Run `cd "$(git rev-parse --show-toplevel)" && PYTHONPATH=src uv run python -c "import findajob; print(findajob.__file__)"`.
  - Expected: a path ending `findajob-1094/src/findajob/__init__.py`.
  - If it names any other checkout, stop and report.
- [ ] **Write the failing migration test** in `tests/test_migration_0025_rapidapi_quota.py`. Model it on `tests/test_migration_0023_company_title_index.py` and use `_apply_files_through` from `tests/fixtures/_historical_schema_shapes.py`:
  ```python
  def test_0024_database_lacks_the_table(tmp_path): ...  # _apply_files_through(conn, 24); "rapidapi_quota" not in sqlite_master names
  def test_0025_adds_the_table_with_its_key(tmp_path):
      conn = sqlite3.connect(tmp_path / "pre.db"); _apply_files_through(conn, 24); apply_pending(conn)
      pk = [r[1] for r in sorted(conn.execute("PRAGMA table_info(rapidapi_quota)"), key=lambda r: r[5]) if r[5]]
      assert pk == ["host", "key_fp"]
      assert int(conn.execute("SELECT value FROM _meta WHERE key='schema_version'").fetchone()[0]) >= 25
  def test_fresh_database_has_the_table(tmp_path): ...  # init_test_db; INSERT (host, key_fp) twice → sqlite3.IntegrityError
  ```
- [ ] Run `PYTHONPATH=src uv run pytest tests/test_migration_0025_rapidapi_quota.py -q`. Expected: FAIL, because there is no table.
- [ ] **Create `0025_rapidapi_quota.sql`** with exactly this content (header comment, then the statement):
  ```sql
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
  ```
- [ ] **Pin the migration and regenerate the schema snapshot.**
  - Run `sha256sum src/findajob/migrations/0025_rapidapi_quota.sql`.
  - Add `"0025_rapidapi_quota.sql": "<that hash>"` to `_PINNED`.
  - Run `UPDATE_SCHEMA_SNAPSHOT=1 PYTHONPATH=src uv run pytest tests/test_schema_baseline_fresh.py -q`.
  - Check with `git diff --stat tests/fixtures/schema_baseline_fresh.json` that only `rapidapi_quota` was added.
- [ ] **Write the failing store tests** in `tests/test_rapidapi_quota_store.py`. Each uses `init_test_db(tmp_path / "p.db")`.
  - `test_load_missing_row_returns_empty_row`: the loaded row equals `QuotaRow("h.example", "fp")`.
  - `test_save_then_load_round_trips_every_field`: every field is set. Datetimes are aware UTC at whole seconds, and the reloaded row compares equal.
  - `test_open_refuses_missing_file`: `pytest.raises(FileNotFoundError)`, and afterwards `not (tmp_path / "absent.db").exists()`.
  - `test_begin_write_blocks_second_writer`: conn A runs `begin_write`. Conn B, opened with `timeout=0.05`, gets `sqlite3.OperationalError` from `begin_write`.
  - `test_rows_for_key_filters_by_fingerprint`: two hosts for `fp1` and one for `fp2`. `rows_for_key(conn, "fp1")` returns exactly the two `fp1` rows.
- [ ] Run `PYTHONPATH=src uv run pytest tests/test_rapidapi_quota_store.py -q`. Expected: FAIL with `ModuleNotFoundError`.
- [ ] **Implement `rapidapi_quota_store.py`** with the signatures above.
  - `open_quota_db` checks `path.exists()` before `connect(path, timeout=timeout)`, then sets `conn.isolation_level = None`.
  - The module does no I/O at import.
- [ ] Run `PYTHONPATH=src uv run pytest tests/test_migration_0025_rapidapi_quota.py tests/test_rapidapi_quota_store.py tests/test_migrations_append_only.py tests/test_schema_baseline_fresh.py tests/test_schema_baseline_legacy.py tests/test_migrations_canonical_shape.py tests/test_init_db_schema.py -q`. Expected: PASS.
- [ ] **Commit** `feat(fetchers): add rapidapi_quota table and store (migration 0025) (#1094)`.
  - Body: one row per host and key fingerprint holds the last quota headers, this instance's count for the period and the once-per-period markers. It lives in `pipeline.db` so a reservation is one write transaction shared by triage and the web app.
  - End with the trailers.

### Task 2: Gate rules (pure): settings, fingerprint, period and reset, fits rule, headers, strings

**Files**
- Create: `src/findajob/fetchers/rapidapi_quota.py` (rules part)
- Test: `tests/test_rapidapi_quota_rules.py`

**Interfaces.** This task consumes `QuotaRow` and `findajob.timeutil.local_tz` and `local_zoneinfo`. It produces the following in `findajob.fetchers.rapidapi_quota`. This is the gate's public API, used unchanged from here on:

```python
JOBS_API14_HOST: Final = "jobs-api14.p.rapidapi.com"
LINKEDIN_GET_URL: Final = "https://jobs-api14.p.rapidapi.com/v2/linkedin/get"
BUILTIN_MONTHLY_LIMIT: Final = 150
WARNING_PERCENT: Final = 80
MAX_RESET_SECONDS: Final = 40 * 86400
Purpose = Literal["linkedin_search", "indeed_search", "bing_search", "bing_get", "linkedin_get", "live_test", "key_check"]
PAGE_ROWS: Final[Mapping[str, int]] = {"linkedin_search": 10, "bing_search": 18, "indeed_search": 0}
NOTICE_TITLE: Final = "A job search service is paused"

class RapidAPIQuotaPaused(Exception):
    def __init__(self, *, host: str, purpose: str, reopens_on: date | None, success_this_period: bool) -> None: ...
    # attributes of the same names; reopens_on is None only on a gate fault

@dataclass(frozen=True)
class GuardSettings:
    guard_on: bool; plan_bills_overage: bool; floor_percent: int; monthly_limit: int | None

Rule = Literal["off", "no_overage", "headers", "counter"]

@dataclass(frozen=True)
class Decision:
    fits: bool; rule: Rule; limit: int; floor: int; remaining: int | None; count: int

def load_settings() -> GuardSettings
def key_fingerprint(api_key: str) -> str
def need_for(purpose: Purpose, owed: int) -> int
def floor_for(limit: int, floor_percent: int) -> int
def known_limit(row: QuotaRow, settings: GuardSettings) -> int
def next_local_month_start(now: datetime, tz: str | None = None) -> datetime
def headers_fresh(row: QuotaRow, now: datetime, tz: str | None = None) -> bool
def roll_period(row: QuotaRow, now: datetime, tz: str | None = None) -> QuotaRow
def decide(row: QuotaRow, settings: GuardSettings, need: int, now: datetime, tz: str | None = None) -> Decision
def used_this_period(row: QuotaRow, settings: GuardSettings, now: datetime, tz: str | None = None) -> tuple[int, int]  # (used, limit)
def apply_response(row: QuotaRow, headers: object, status: object, now: datetime) -> QuotaRow
def reopens_on(row: QuotaRow, now: datetime, tz: str | None = None) -> date
def success_this_period(row: QuotaRow) -> bool
def format_day(d: date) -> str
def notice_body(d: date) -> str
def paused_search_test_message(d: date) -> str
def pause_notice_kwargs(d: date) -> dict[str, object]
```

**The arithmetic.** `decide` must implement exactly this:

```text
need_for(p, owed) = 1 + PAGE_ROWS[p] + max(owed, 0)   if p in PAGE_ROWS
                  = 1                                 otherwise
known_limit       = row.hdr_limit if not None
                    else settings.monthly_limit if not None
                    else 150
floor_for(L, pct) = (L * pct + 99) // 100            # ceil, integers only
decide:
  guard off              → fits, rule "off"
  plan does not bill     → fits, rule "no_overage"
  headers_fresh(row)     → fits iff row.hdr_remaining - need >= floor      rule "headers"
  else                   → fits iff row.period_count + need <= L - floor   rule "counter"
used_this_period         → (L - hdr_remaining) when headers_fresh else period_count; warn iff used*100 >= L*80
```

**The period and reset math.** It must be exactly this. `zi = local_zoneinfo(tz)`.

```text
next_local_month_start(now): local = now.astimezone(zi); first day of the next local month at 00:00 in zi, returned as UTC
headers_fresh(row): False if hdr_remaining or hdr_seen_at is None
                    if hdr_reset_at is not None: now < hdr_reset_at
                    else (seen.astimezone(zi).year, .month) == (now.astimezone(zi).year, .month)
roll_period(row): unchanged if period_end is not None and now < period_end
                  else replace(period_started_at=now,
                               period_end = hdr_reset_at if hdr_reset_at and hdr_reset_at > now else next_local_month_start(now),
                               period_count=0, period_refused=0, period_unfilled=0, paused_announced_at=None, warned_at=None)
apply_response(row, headers, status, now):
    vals = quota headers, read case-insensitively only when isinstance(headers, Mapping);
           a value counts only when it is a str of ASCII digits (after strip) or a non-bool int ≥ 0;
           reset counts only when ≤ MAX_RESET_SECONDS
    if "limit" in vals or "remaining" in vals:
        hdr_limit/hdr_remaining = new value or previous; hdr_seen_at = now
        hdr_reset_at = now + reset seconds if "reset" in vals else None
        if "reset" in vals: period_end = hdr_reset_at
    if isinstance(status, int) and not bool and 200 <= status < 300: last_success_at = now
reopens_on(row) = (period_end if period_end and period_end > now else next_local_month_start(now)).astimezone(zi).date()
success_this_period(row) = last_success_at is not None and period_started_at is not None and last_success_at >= period_started_at
```

The header names are `x-ratelimit-requests-limit`, `x-ratelimit-requests-remaining` and `x-ratelimit-requests-reset`.

**Steps**

- [ ] **Write the failing tests** in `tests/test_rapidapi_quota_rules.py`. Build rows with `QuotaRow("jobs-api14.p.rapidapi.com", "fp")` and pass explicit `now` and `tz`; no DB.
  ```python
  DEFAULT = GuardSettings(guard_on=True, plan_bills_overage=True, floor_percent=5, monthly_limit=None)
  NOW = datetime(2026, 12, 10, 12, 0, tzinfo=UTC)

  def test_floor_rounds_up():
      assert [floor_for(150, 5), floor_for(100, 5), floor_for(10, 5), floor_for(150, 0)] == [8, 5, 1, 0]

  def test_counter_rule_boundary():
      ok = decide(replace(EMPTY, period_count=141), DEFAULT, 1, NOW, "UTC")
      no = decide(replace(EMPTY, period_count=142), DEFAULT, 1, NOW, "UTC")
      assert (ok.fits, ok.rule, ok.limit, ok.floor) == (True, "counter", 150, 8)
      assert no.fits is False

  def test_header_rule_boundary():
      fresh = replace(EMPTY, hdr_limit=150, hdr_remaining=9, hdr_seen_at=NOW, hdr_reset_at=NOW + timedelta(days=5))
      assert decide(fresh, DEFAULT, 1, NOW, "UTC").fits is True
      assert decide(replace(fresh, hdr_remaining=8), DEFAULT, 1, NOW, "UTC").fits is False

  def test_need_for_searches_includes_page_rows_and_owed():
      assert [need_for("linkedin_search", 3), need_for("bing_search", 0), need_for("indeed_search", 5),
              need_for("linkedin_get", 5), need_for("live_test", 5), need_for("key_check", 5), need_for("bing_get", 9)] \
          == [14, 19, 6, 1, 1, 1, 1]

  def test_reopen_date_uses_stack_tz():
      row = replace(EMPTY, period_end=datetime(2027, 1, 1, 3, 0, tzinfo=UTC))
      assert reopens_on(row, NOW, "America/Los_Angeles") == date(2026, 12, 31)

  def test_calendar_period_follows_stack_tz_not_utc():
      seen = datetime(2027, 1, 1, 4, 0, tzinfo=UTC)          # Dec 31 20:00 in LA
      row = replace(EMPTY, hdr_limit=150, hdr_remaining=50, hdr_seen_at=seen)
      assert headers_fresh(row, datetime(2027, 1, 1, 7, 30, tzinfo=UTC), "America/Los_Angeles") is True
      assert headers_fresh(row, datetime(2027, 1, 1, 8, 30, tzinfo=UTC), "America/Los_Angeles") is False

  def test_approved_strings_verbatim():
      d = date(2027, 1, 3)
      assert NOTICE_TITLE == "A job search service is paused"
      assert notice_body(d) == ("findajob has paused one of its job search services until January 3 "
                                "so it isn't charged extra. Nothing for you to do.")
      assert paused_search_test_message(d) == ("One of the job search services is paused until January 3 "
                                               "so it isn't charged extra. Nothing for you to do.")
  ```
  Also write these, each with a real assertion:
  - `test_counter_uses_monthly_limit_setting`: `monthly_limit=1000` gives floor 50 and cap 950. Count 949 fits with need 1; count 950 does not.
  - `test_counter_prefers_last_header_limit_when_stale`: a stale `hdr_limit=500` gives cap 475.
  - `test_guard_off_always_fits` and `test_no_overage_always_fits`: rules `"off"` and `"no_overage"`, with count 10_000.
  - `test_headers_stale_after_reset_at`.
  - `test_roll_period_zeroes_count_only_at_period_end`:
    - before the end, the row is returned unchanged;
    - at the end, the count, refused, unfilled and both markers are cleared and `period_started_at == now`;
    - the new end is `hdr_reset_at` when it is in the future, else `next_local_month_start`.
  - `test_next_local_month_start_rolls_the_year`: `now = 2026-12-15` in LA gives `datetime(2027, 1, 1, 8, 0, tzinfo=UTC)`.
  - `test_apply_response_overwrites_snapshot`: headers `{"X-RateLimit-Requests-Limit": "150", "x-ratelimit-requests-remaining": "40", "x-ratelimit-requests-reset": "86400"}` give limit 150, remaining 40, `reset_at == now + 1 day`, `period_end == reset_at` and `seen_at == now`.
  - `test_apply_response_ignores_junk`: none of these changes the row: `MagicMock()` as headers, `"abc"`, `"-1"`, `"1.5"`, a reset of `"1767225600"`.
  - `test_401_without_headers_keeps_snapshot`: `apply_response(good_row, {}, 401, NOW) == good_row`.
  - `test_2xx_sets_last_success_and_429_does_not`. Also, a `MagicMock()` status changes nothing.
  - `test_success_this_period`.
  - `test_format_day_has_no_zero_padding`: gives `"January 3"` and `"December 31"`.
  - `test_pause_notice_kwargs`: equals `{"title": NOTICE_TITLE, "body": notice_body(d), "priority": "default", "tags": None, "kind": "rapidapi_quota_paused", "cta_url": None}`.
  - `test_settings_defaults`: with every env var unset, the settings equal `DEFAULT`.
  - `test_settings_unreadable_values_fall_back_and_log`. Capture `rapidapi_quota.log_event` via monkeypatch.
    - `GUARD=maybe` gives on.
    - `PLAN=sometimes` gives True.
    - `FLOOR=five` and `FLOOR=101` give 5.
    - `LIMIT=-3` gives None.
    - One `rapidapi_quota_setting_invalid` event is logged per bad setting, and no setting value except `off` turns the guard off.
  - `test_key_fingerprint_is_short_sha256_prefix`: `key_fingerprint("k") == hashlib.sha256(b"k").hexdigest()[:16]`, and the result is not `"k"`.
- [ ] Run `PYTHONPATH=src uv run pytest tests/test_rapidapi_quota_rules.py -q`. Expected: FAIL with an import error.
- [ ] **Implement the rules part of `rapidapi_quota.py`** with the signatures and the two pinned blocks above.
  - `log_event` is imported at module level from `findajob.audit`, so tests can patch it.
  - Settings are read from `os.environ` on each call. The invalid-value log is deduped per `(setting, value)` in a module-level set.
  - The module does no I/O at import.
- [ ] Run `PYTHONPATH=src uv run pytest tests/test_rapidapi_quota_rules.py -q` and `PYTHONPATH=src uv run mypy src/findajob/fetchers/rapidapi_quota.py`. Expected: PASS.
- [ ] **Commit** `feat(fetchers): RapidAPI quota guard rules (#1094)`.
  - Body: the fits rule, the period and reset arithmetic and the two approved strings are pure functions, so every boundary is pinned without a database.
  - End with the trailers.

### Task 3: `rapidapi_get`: reserve, send, record; owed count; faults; events; notice

**Files**
- Modify: `src/findajob/fetchers/rapidapi_quota.py`, `src/findajob/notifications/ntfy.py` (add `"rapidapi_quota_paused"` to `NOTIFICATION_KINDS`), `src/findajob/web/routes/notifications.py` (`_KIND_LABELS["rapidapi_quota_paused"] = "A job search service is paused"`, see F1), `tests/conftest.py`
- Test: `tests/test_rapidapi_quota_gate.py`. Extend `tests/test_notify_persistence.py` and `tests/test_notify_import_safety.py` (add the kind to both expected sets), `tests/test_web_notifications.py` (label), and `tests/test_auth_header_hardening.py` (add `"findajob.fetchers.rapidapi_quota"` to `_LOG_EVENT_MODULES`).

**Interfaces.** This task consumes Tasks 1 and 2. It produces:

```python
def rapidapi_get(url: str, *, api_key: str, params: Mapping[str, str], timeout: float,
                 purpose: Purpose, retry: bool = False) -> requests.Response   # raises RapidAPIQuotaPaused; requests exceptions propagate
def add_owed_descriptions(count: int) -> None      # negatives ignored
def owed_descriptions() -> int
def reset_run_state() -> None                      # owed=0, run refusal/fault counters cleared, fault-log dedupe cleared
def emit_run_summary() -> None                     # never raises
# seams (module attributes, patched in tests):
_DB_TIMEOUT_S: float = 10.0
def _db_path() -> Path                             # Path(BASE) / "data" / "pipeline.db"
def _now() -> datetime                             # datetime.now(UTC)
def _send_pause_notice(reopens: date) -> None      # ntfy.send(**pause_notice_kwargs(reopens)), lazy import
```

Request headers sent: `{"x-rapidapi-host": <url host>, "x-rapidapi-key": api_key, "Content-Type": "application/json"}`. The call is `requests.get(url, headers=…, params=dict(params), timeout=timeout)`.

**`rapidapi_get` order** (D1, D3 to D5, D9):
1. Compute host from `urlsplit(url).hostname`, `fp = key_fingerprint(api_key)`, `settings = load_settings()`, `need = need_for(purpose, owed)` and `now = _now()`.
2. **Reserve.** Run `open_quota_db(_db_path(), _DB_TIMEOUT_S)` → `begin_write` → `load_row` → `roll_period` → `decide`.
   - **Fits:** `period_count += 1` and `hdr_remaining -= 1` when it is not None. Mark `warned_at = now` when `settings.plan_bills_overage`, `warned_at is None` and `used*100 >= limit*80` after the increment.
   - **Refused:** `period_refused += 1`, and `period_unfilled += 1` when `purpose == "linkedin_get" and not retry`. The request is the first trip when `paused_announced_at` is None; set it to `now`.
   - `save_row` and `COMMIT`, then close.
   - Any exception means: roll back, close, log the fault (phase `reserve`), count it, and then:
     - guard off or no overage: send unreserved (D4);
     - otherwise: raise `RapidAPIQuotaPaused(reopens_on=None, success_this_period=False)`.
3. **Refused:** add 1 to the run's refusal count for `purpose` and remember `reopens_on` and `period_unfilled`.
   - On the first trip, log `rapidapi_quota_guard_tripped` with `host`, `purpose`, `rule`, `remaining` (header rule) or `count` (counter rule), `limit`, `reopens_on` (ISO local date) and `linkedin_rows_without_description`.
   - Then call `_send_pause_notice(reopens)` in try/except. A failure logs a fault with phase `notice`.
   - Raise `RapidAPIQuotaPaused(host=…, purpose=…, reopens_on=…, success_this_period=success_this_period(row))`.
4. **Fits:** if the warning was marked, log `rapidapi_quota_warning` with the usage fields. If `purpose == "linkedin_get" and not retry`, pay off one owed description, floored at 0.
5. **Send.** Exceptions propagate to the caller's existing handling.
6. **Record.** In a new write transaction: `load_row` → `apply_response(row, response.headers, response.status_code, _now())` → `save_row`. Any exception logs a fault with phase `record`. The response is returned either way.

A fault is logged as `rapidapi_quota_guard_fault` with `phase`, `reason=type(exc).__name__`, `host` and `purpose`, once per process per phase until `reset_run_state()`.

**`emit_run_summary`.** Wrapped whole in try/except; a failure logs a fault with phase `summary`.
1. If anything was refused this run, log `rapidapi_quota_refused` with `count`, `by_purpose`, `faults`, `reopens_on` and `linkedin_rows_without_description`.
2. Resolve the key with a lazy `from findajob.fetchers.adapters._keys import resolve_rapidapi_key` and `resolve_rapidapi_key("RAPIDAPI_KEY", "JOBS_API14_KEY")`.
3. For each row in `rows_for_key(fp)` whose `usage_logged_on != today_local()`, log `rapidapi_quota_usage` and save `usage_logged_on`. Its fields:
   - `host`;
   - `period` (ISO of `reopens_on`);
   - `count`;
   - `limit`, `remaining` and `reset_at`, each only when known;
   - `plan_bills_overage`.

**Steps**

- [ ] **Add the autouse fixture to `tests/conftest.py`** first, so no existing test touches the real DB:
  ```python
  @pytest.fixture(scope="session")
  def _quota_db_template(tmp_path_factory) -> Path:
      path = tmp_path_factory.mktemp("quota") / "pipeline.db"
      init_test_db(path)
      return path

  @pytest.fixture(autouse=True)
  def rapidapi_quota_notices(monkeypatch, tmp_path, _quota_db_template) -> list:
      """Point the quota gate at a per-test copy of a migrated DB (copied on first use) and record notices."""
      from findajob.fetchers import rapidapi_quota
      target = tmp_path / "quota-pipeline.db"
      def _path() -> Path:
          if not target.exists():
              shutil.copyfile(_quota_db_template, target)
          return target
      notices: list = []
      monkeypatch.setattr(rapidapi_quota, "_db_path", _path)
      monkeypatch.setattr(rapidapi_quota, "_send_pause_notice", notices.append)
      rapidapi_quota.reset_run_state()
      yield notices
      rapidapi_quota.reset_run_state()
  ```
- [ ] **Write the failing gate tests** in `tests/test_rapidapi_quota_gate.py`.
  - Patch `findajob.fetchers.rapidapi_quota.requests.get` with a `MagicMock` that returns a response whose `headers` is a real dict.
  - Capture `rapidapi_quota.log_event` into a list.
  - Seed rows with `save_row` on `rapidapi_quota._db_path()`.
  ```python
  URL = "https://jobs-api14.p.rapidapi.com/v2/linkedin/search"

  def test_refusal_sends_nothing_and_raises_paused(seed, get_mock, events):
      seed(period_count=142)                                   # cap 142 under defaults
      with pytest.raises(RapidAPIQuotaPaused) as exc:
          rapidapi_get(URL, api_key="test-key", params={}, timeout=5, purpose="live_test")
      assert get_mock.call_count == 0
      assert exc.value.reopens_on is not None and exc.value.success_this_period is False

  def test_two_connections_cannot_both_pass_cap(seed, get_mock):
      seed(period_count=140)                                   # exactly 2 slots
      def worker():
          for _ in range(3):
              with contextlib.suppress(RapidAPIQuotaPaused):
                  rapidapi_get(URL, api_key="test-key", params={}, timeout=5, purpose="live_test")
      threads = [threading.Thread(target=worker) for _ in range(2)]
      [t.start() for t in threads]; [t.join() for t in threads]
      assert get_mock.call_count == 2

  def test_locked_db_fails_closed(seed, get_mock, events, monkeypatch):
      seed()
      monkeypatch.setattr(rapidapi_quota, "_DB_TIMEOUT_S", 0.05)
      holder = open_quota_db(rapidapi_quota._db_path(), 1.0); begin_write(holder)
      with pytest.raises(RapidAPIQuotaPaused) as exc:
          rapidapi_get(URL, api_key="test-key", params={}, timeout=5, purpose="linkedin_get")
      holder.rollback(); holder.close()
      assert exc.value.reopens_on is None and get_mock.call_count == 0
      fault = [f for e, f in events if e == "rapidapi_quota_guard_fault"]
      assert fault and fault[0]["phase"] == "reserve" and not {"error", "exception", "failed"} & set(fault[0])
  ```
  Also write these, each with real assertions:
  - `test_fit_counts_and_records_headers`:
    - after one call with headers limit 150, remaining 40 and reset 86400, the row has `period_count == 1`, `hdr_remaining == 40` and `period_end == hdr_reset_at`;
    - the call kwargs are `headers["x-rapidapi-key"] == "test-key"`, `params` and `timeout` as passed.
  - `test_reservation_lowers_remaining_until_next_response`: the response mock raises inside `requests.get`. The stored `hdr_remaining` goes from 40 to 39, and the count is 1.
  - `test_retry_is_a_second_reservation`: two calls with `retry=True` on the second give count 2.
  - `test_401_without_headers_keeps_good_snapshot`: a 401 with `headers={}` leaves `hdr_limit`, `hdr_remaining`, `hdr_reset_at` and `last_success_at` unchanged.
  - `test_missing_db_file_fails_closed_without_creating_it`: `_db_path` points at `tmp_path / "nope.db"`. The call raises `RapidAPIQuotaPaused` and the file does not exist afterwards.
  - `test_guard_off_still_sends_on_fault` (D4).
  - `test_record_failure_returns_response`: `save_row` raises on the second transaction. The response is returned and a `phase == "record"` fault is logged.
  - `test_new_key_is_not_paused_by_old_key`: the row for `fp(old)` is at 142, and a call with `new-key` sends.
  - `test_owed_count_rules`:
    - `add_owed_descriptions(10)`, then one passing `linkedin_get` leaves 9;
    - a `retry=True` get leaves 9;
    - a refused get leaves 9;
    - `add_owed_descriptions(-5)` leaves 9;
    - ten more gets leave 0, never below;
    - `reset_run_state()` leaves 0.
  - `test_search_refused_when_owed_leaves_no_room`: count 120 and owed 11 give need 22. A `linkedin_search` fits (120 + 22 = 142). With owed 12 it is refused.
  - `test_first_refusal_trips_once_and_sends_one_notice`:
    - two refusals give exactly one `rapidapi_quota_guard_tripped` and `rapidapi_quota_notices == [reopen_date]`;
    - the tripped fields are exactly `{host, purpose, rule, count, limit, reopens_on, linkedin_rows_without_description}`.
  - `test_notice_again_next_period`: move `_now` past `period_end`, refuse again, and the second notice arrives.
  - `test_paused_reports_success_this_period`: a 200 followed by a pause gives `success_this_period is True`.
  - `test_warning_once_per_period_only_when_overage_billed`: the 80% crossing logs one warning. With `PLAN_BILLS_OVERAGE=no` it logs none.
  - `test_emit_run_summary`:
    - the usage event is logged once per local day, with no `remaining` key when it is unknown;
    - `rapidapi_quota_refused` is logged only after a refusal, with `count` and `by_purpose`.
  - `test_no_guard_event_looks_like_an_error_or_leaks_the_key`: over every event captured in the scenarios above, no name contains `error`, no key is in `{error, exception, failed}`, and `repr(events)` contains neither `test-key` nor `key_fingerprint("test-key")`.
- [ ] **Update the kind and label tests.**
  - Add `"rapidapi_quota_paused"` to the expected sets in `tests/test_notify_persistence.py:150-175` and `tests/test_notify_import_safety.py:122-155`.
  - In `tests/test_web_notifications.py` add `test_quota_paused_label_is_plain`: `_humanize_kind("rapidapi_quota_paused") == "A job search service is paused"`.
- [ ] Run `PYTHONPATH=src uv run pytest tests/test_rapidapi_quota_gate.py tests/test_notify_persistence.py tests/test_notify_import_safety.py tests/test_web_notifications.py -q`. Expected: FAIL.
- [ ] **Implement** `rapidapi_get`, the run state (a module-level `threading.Lock` guards owed and the counters), `emit_run_summary`, `_send_pause_notice`, the kind and the label.
- [ ] Run the same command, plus `tests/test_rapidapi_quota_rules.py tests/test_auth_header_hardening.py tests/test_spend_ceiling_alerts.py`. Expected: PASS.
- [ ] **Commit** `feat(fetchers): RapidAPI quota gate reserves before every request (#1094)`.
  - Body: each request reserves in one write transaction before it is sent, so a retry or a parallel web check cannot pass the cap. Headers from any response overwrite the snapshot. A gate fault refuses only that request. One plain notice is sent per period.
  - End with the trailers.

### Task 4: The three jobs-api14 adapters through the gate

**Files**
- Modify: `src/findajob/fetchers/adapters/jobs_api14.py` (`fetch` L68-113, `live_test` L115-195, `_call_with_retry` L217-251), `jobs_api14_indeed.py` (L60-83, L85-167, L190-211), `jobs_api14_bing.py` (L81-119, L121-206, L231-266, L286-287), `src/findajob/fetchers/adapters/base.py`
- Test: extend `tests/test_jobs_api14_adapter.py`, `tests/test_jobs_api14_indeed_adapter.py`, `tests/test_jobs_api14_bing_adapter.py`

**Interfaces.** This task consumes `rapidapi_quota.rapidapi_get`, `add_owed_descriptions` and `RapidAPIQuotaPaused`. Each adapter imports the module as `from findajob.fetchers import rapidapi_quota` and calls `rapidapi_quota.rapidapi_get(...)`, so tests can patch one attribute.

It produces these changes to `base.py`:
- `LiveTestBucket` adds `"paused"`. Its comment reads "searches paused by the quota guard; connection not tested".
- `LiveTestResult` gains `paused_until: date | None = None` as its last field.

Adapter changes:
- Each `_headers()` helper is deleted. The gate builds the headers.
- Each `_call_with_retry` takes `api_key: str, purpose: Purpose` in place of `headers`. The 429 retry calls the gate with `retry=True`.
- Purposes:

  | Adapter | `fetch` | `live_test` |
  |---|---|---|
  | LinkedIn | `linkedin_search` | `live_test` |
  | Indeed | `indeed_search` | `live_test` |
  | Bing | `bing_search` and `bing_get` | `live_test` |

**Behaviour**
- `RapidAPIQuotaPaused` is not a `RequestException`, so it passes through `_call_with_retry`. Each `fetch()` wraps its whole loop and, on `RapidAPIQuotaPaused`, returns the rows gathered so far. It must never raise, because the orchestrator's `except Exception` would log an `error` key.
- Bing keeps the detail rows composed before a paused get: they are `rows.extend(detail_rows)` before the return.
- `JobsApi14Adapter.fetch` calls `rapidapi_quota.add_owed_descriptions(len(new_rows))` after each parsed page.
- `live_test`: on `RapidAPIQuotaPaused` with `reopens_on`, return `LiveTestResult(ok=True, bucket="paused", per_query=per_query, auth_error=None, paused_until=exc.reopens_on)`. With `reopens_on is None` (a fault), return `LiveTestResult(ok=False, bucket="server", per_query=[], auth_error=None)`.
- The existing 403, `hasError`, 5xx and unrecognized-envelope handling and its events are unchanged.

**Steps**

- [ ] **Write the failing tests** in each adapter test file:
  - LinkedIn:
    - `test_fetch_goes_through_gate_with_purpose`: spy on `rapidapi_quota.rapidapi_get`. A 429 then a 200 give calls with `(purpose, retry)` of `[("linkedin_search", False), ("linkedin_search", True)]`.
    - `test_search_adds_owed_descriptions_per_row`: one 10-row page gives `owed_descriptions() == 10`.
  - Indeed: `test_fetch_goes_through_gate_with_purpose` (`indeed_search`), and `owed_descriptions() == 0` after a page.
  - Bing: `test_fetch_purposes`: one search with 2 hints gives `["bing_search", "bing_get", "bing_get"]`.
  - All three:
    - `test_fetch_returns_rows_so_far_when_paused`: the gate succeeds once, then raises `RapidAPIQuotaPaused`. `fetch()` returns the first page's rows, raises nothing, and makes no further gate call.
    - `test_live_test_paused_returns_paused_bucket`: `result.bucket == "paused"`, `result.ok is True` and `result.paused_until == date(2027, 1, 3)`.
    - `test_live_test_gate_fault_is_server_bucket`.
  - Bing: `test_paused_during_gets_keeps_composed_rows`.
- [ ] Run `PYTHONPATH=src uv run pytest tests/test_jobs_api14_adapter.py tests/test_jobs_api14_indeed_adapter.py tests/test_jobs_api14_bing_adapter.py -q`. Expected: the new tests FAIL. The existing ones still pass at this point.
- [ ] **Implement** the adapter and `base.py` changes. Keep `import requests` in all three adapters for `requests.RequestException`.
- [ ] Run the same command plus `tests/test_adapter_registry.py tests/test_fetchers_date_posted.py`. Expected: PASS.
  - The existing tests that patch `…jobs_api14.requests.get` and assert `kwargs["headers"]["x-rapidapi-key"] == "test-key"` must pass unchanged.
- [ ] **Commit** `feat(fetchers): jobs-api14 searches go through the quota gate (#1094)`.
  - Body: every search, Bing get, retry and live test reserves first. A pause ends the fetch with the rows gathered so far, so the other sources still run. A LinkedIn search counts the descriptions it will owe.
  - End with the trailers.

### Task 5: LinkedIn get, `fetch_jd`, triage wiring, backfill scripts

**Files**
- Modify: `src/findajob/fetchers/__init__.py`. In `fetch_linkedin_job_data` (L150-200), use `LINKEDIN_GET_URL` from the gate and drop the local URL and host literals; in `fetch_jd`, change the LinkedIn branch (L248-264).
- Modify: `src/findajob/triage/orchestrator.py`:
  - after `reset_linkedin_rate_limit_stats()` (L194), call `rapidapi_quota.reset_run_state()`;
  - after `rows = adapter.fetch(queries)` (L254), when `adapter.name == "gmail"`, call `rapidapi_quota.add_owed_descriptions(sum(1 for r in rows if r.get("source") == "gmail_linkedin"))`;
  - just before `pipeline_complete` (L674), call `rapidapi_quota.emit_run_summary()`.
- Modify: `scripts/backfill_jd.py`. `fetch_linkedin_jd` returns `(r["description"], r["company"])` from `fetch_linkedin_job_data(api_id)`. Remove its `requests` and header code and the `resolve_rapidapi_key` import if unused. Call `emit_run_summary()` at the end of `main()`.
- Modify: `scripts/backfill_linkedin_titles.py`. Call `emit_run_summary()` at the end of `main()`.
- Test: extend `tests/test_fetchers_linkedin_rate_limit.py`. Create `tests/test_triage_rapidapi_quota.py`, which reuses `_run_triage` from `tests/test_triage_adapter_isolation.py`.

**Interfaces.** This task consumes `rapidapi_get(LINKEDIN_GET_URL, api_key=…, params={"id": str(job_id)}, timeout=15, purpose="linkedin_get", retry=…)`.
- On a pause, `fetch_linkedin_job_data` returns `{"description": None, "company": None, "title": None, "quota_paused": True}`. Every other return shape is unchanged.
- `fetch_jd` returns the unchanged placeholder `"[LinkedIn JD unavailable — no api_id or get request failed]"` for a paused row and logs nothing for that row.

**Steps**

- [ ] **Write the failing tests.**
  - In `tests/test_fetchers_linkedin_rate_limit.py`:
    - `test_linkedin_get_retry_is_a_second_gate_call`: spy on `rapidapi_quota.rapidapi_get`. A 429 then a 200 give `[(purpose, retry)] == [("linkedin_get", False), ("linkedin_get", True)]`.
    - `test_paused_get_returns_none_fields_and_logs_nothing`: capture `fetchers.log_event`. The result has `quota_paused is True`, and there is no `linkedin_get_error` event.
    - `test_fetch_jd_paused_keeps_placeholder_without_per_row_event`: returns the placeholder, with no `linkedin_jd_missing` event.
  - In `tests/test_triage_rapidapi_quota.py`:
    - `test_run_state_reset_at_start_and_summary_at_end`: pre-set owed 50. Spy on `rapidapi_quota.reset_run_state` and `emit_run_summary`. Each is called once, the reset happens before any adapter fetch, and the summary happens before `pipeline_complete`.
    - `test_gmail_linkedin_rows_add_owed`: a fake adapter named `gmail` returns 3 `gmail_linkedin` rows and 1 `gmail_indeed` row. With `fetch_jd` stubbed, `owed_descriptions() == 3` after the fetch loop. Capture it from a later fake adapter's `fetch`.
    - `test_fetch_jd_runs_with_no_write_lock_held`: the stub `fetch_jd` opens `sqlite3.connect(db, timeout=0)`. It asserts `BEGIN IMMEDIATE` succeeds (no other writer), then rolls back.
    - `test_gate_fault_leaves_other_sources_running`:
      - the adapters are a real `JobsApi14Adapter` plus `_WorkingAdapter`, with `RAPIDAPI_KEY` set;
      - `jobs_api14.read_target_locations` is patched to `["United States"]`;
      - `rapidapi_quota._db_path` points at a missing file;
      - `requests.get` is patched to fail the test if it is called.
      - Assert: the working adapter's row is in `jobs`, there is no `adapter_failed` event, and a `rapidapi_quota_guard_fault` event is logged.
- [ ] Run `PYTHONPATH=src uv run pytest tests/test_fetchers_linkedin_rate_limit.py tests/test_triage_rapidapi_quota.py -q`. Expected: FAIL.
- [ ] **Implement.**
  - In `fetch_linkedin_job_data`, put `except RapidAPIQuotaPaused:` before the broad `except Exception`.
  - In `fetch_jd`, check `result.get("quota_paused")` before `log_event("linkedin_jd_missing", …)`.
- [ ] Run the files above plus `tests/test_fetchers_linkedin_title.py tests/test_fetchers_legacy_key_resolution.py tests/test_triage_linkedin_title_resolution.py tests/test_triage_adapter_isolation.py tests/test_triage_zero_fetch.py tests/test_triage_with_multiple_adapters.py tests/test_restore_gate.py`. Expected: PASS.
- [ ] **Commit** `feat(triage): LinkedIn gets and backfill scripts go through the quota gate (#1094)`.
  - Body: each LinkedIn get pays off one owed description. A paused get keeps today's placeholder and logs nothing per row. Triage resets the run state, counts Gmail LinkedIn rows as owed, and writes a per-run summary.
  - End with the trailers.

### Task 6: Key check tri-state, source swap, feed page string B

**Files**
- Modify: `src/findajob/onboarding/rapidapi_smoke.py`. Rewrite `verify_rapidapi_key` over the gate with `purpose="key_check"` and `timeout=SMOKE_TIMEOUT_S`. Drop `urllib`. Update the module docstring.
- Modify: `src/findajob/web/routes/onboarding.py` L389-399: `if rapid_ok is False:` gives the existing error; `True` and `None` both save.
- Modify: `src/findajob/fetchers/adapters/registry.py` `successor_ready` L292-314: `ok is None` returns `(False, "unchecked")`.
- Modify: `src/findajob/web/routes/onboarding_feed_config.py` L124-130 and the template `onboarding_feed_config/_live_test_result.html`.
- Test:
  - rewrite the mocks in `tests/test_onboarding_rapidapi_smoke.py` from `urllib.request.urlopen` to `findajob.fetchers.rapidapi_quota.requests.get`;
  - update the two smoke tests in `tests/test_auth_header_hardening.py` (L230-259) to the same patch target;
  - extend `tests/test_onboarding_keys_route.py`, `tests/test_retired_source_warning.py` and `tests/test_onboarding_feed_config_route.py`.

**Interfaces.**

```python
def verify_rapidapi_key(api_key: str) -> tuple[bool | None, str | None]
#   (True, None) works · (False, message) failed · (None, None) unchecked
```

- **Paused:** `RapidAPIQuotaPaused` with `success_this_period` returns `(True, None)`. Otherwise, including a fault, it returns `(None, None)`.
- **Status mapping:** the existing messages stay verbatim for 401, 403 (body excerpt from `response.text[:200]`), 429, 5xx, other non-2xx, non-JSON and `hasError`.
- **Transport errors:** `requests.ConnectionError` and `requests.Timeout` return the existing "Could not reach RapidAPI (…)" message with `type(e).__name__` in the parentheses (D10). Any other exception logs `onboarding_rapidapi_smoke_transport_error` and returns `MSG_CHECK_FAILED`.

Feed route:
- `bucket == "paused"`: no `set_vars` and no `os.environ.pop`.
- Context gains `paused_message = paused_search_test_message(result.paused_until)` for that bucket, else `None`.
- The template gains `{% elif result.bucket == "paused" %}` before the failure branch. It shows `{{ paused_message }}` in one paragraph and the existing Finish onboarding form, and no other new text.

**Steps**

- [ ] **Write the failing tests.**
  - `tests/test_onboarding_rapidapi_smoke.py`. Keep every existing message assertion, rebuilt on `MagicMock` responses with `status_code`, `text`, `json()` and `headers={}`. Add:
    - `test_key_check_goes_through_gate_as_key_check`: spy on the purpose.
    - `test_paused_key_with_success_this_period_works`: `(True, None)` and `requests.get` is not called.
    - `test_paused_key_without_success_is_unchecked`: `(None, None)`.
    - `test_gate_fault_is_unchecked`.
    - `test_has_error_200_counts_as_success_for_a_later_pause` (F3): a 200 with `hasError` returns `(False, msg)`, but a later paused check returns `(True, None)`.
  - `tests/test_auth_header_hardening.py`: change the patch target to `findajob.fetchers.rapidapi_quota.requests.get`. The assertions are unchanged: `assert_not_called` for an unsendable key; for a header error, the message starts with "Couldn't check the key right now." and contains neither the marker nor the type name.
  - `tests/test_onboarding_keys_route.py`: `test_post_rapidapi_unchecked_saves_key_without_error`. `verify_rapidapi_key` is patched to `(None, None)`. Expect a 303 to `/onboarding/`, the key saved, and no "rejected" text.
  - `tests/test_retired_source_warning.py`:
    - `test_successor_ready_unchecked_is_not_ready`: gives `(False, "unchecked")`.
    - `test_replace_skips_swap_when_key_unchecked`: the file is unchanged, and `adapter_replace_skipped` has `reason == "unchecked"`.
  - `tests/test_onboarding_feed_config_route.py`: `test_post_paused_live_test_shows_plain_sentence_and_keeps_key_state`.
    - `live_test` is patched to `LiveTestResult(ok=True, bucket="paused", paused_until=date(2027, 1, 3))`.
    - The response contains `"One of the job search services is paused until January 3 so it isn't charged extra. Nothing for you to do."` and `/finish`.
    - `data/.env` is unchanged.
    - The env var is still the posted key.
    - `"quota"` is not in `resp.text.lower()`.
- [ ] Run `PYTHONPATH=src uv run pytest tests/test_onboarding_rapidapi_smoke.py tests/test_auth_header_hardening.py tests/test_onboarding_keys_route.py tests/test_retired_source_warning.py tests/test_onboarding_feed_config_route.py -q`. Expected: FAIL.
- [ ] **Implement.**
- [ ] Run the same files plus `tests/test_triage_adapter_isolation.py tests/test_onboarding_keys_module.py`. Expected: PASS.
- [ ] **Commit** `feat(onboarding): key check and feed test respect the quota pause (#1094)`.
  - Body: a paused key is never called. The check trusts only a success from this period, and otherwise reports unchecked, which onboarding saves quietly and the source swap treats as not ready. The feed page shows the approved sentence.
  - End with the trailers.

### Task 7: Health check stays quiet during a pause

**Files**
- Modify: `src/findajob/notifications/health_check.py`. Change `_detect_dead_feeds` (L51-82) and its call (L427); add `_quota_paused_sources`.
- Test: extend `tests/test_health_check_dead_feeds.py`.

**Interfaces.**

```python
def _detect_dead_feeds(window_events: list[dict], baseline_events: list[dict],
                       quiet_sources: frozenset[str] = frozenset()) -> list[str]   # names in quiet_sources are never returned
def _quota_paused_sources(events: list[dict]) -> frozenset[str]
#   empty unless an event named rapidapi_quota_guard_tripped or rapidapi_quota_refused is in `events`;
#   then {cls.name for cls in REGISTERED_ADAPTERS if str(getattr(cls, "_HOST", "")).endswith(".p.rapidapi.com")}  (lazy registry import)
```

`cmd_health_check` passes `quiet_sources=_quota_paused_sources(events)`, the 25h window. The error rule (L394-396) is unchanged; Task 3's test already proves no guard event matches it.

**Steps**

- [ ] **Write the failing tests:**
  - `test_paused_rapidapi_source_is_not_dead`: `jobs-api14` is 0 in the window and 12 in the baseline, with a tripped event in the window. It is not returned.
  - `test_day_three_of_pause_is_quiet_via_refused_summary`: the window holds only `rapidapi_quota_refused`, with no tripped event. Still quiet.
  - `test_non_rapidapi_source_still_flagged_during_pause`: `greenhouse` at 0 is still returned.
  - `test_quota_paused_sources_names_the_three_jobs_api14_adapters`: equals `{"jobs-api14", "jobs-api14-indeed", "jobs-api14-bing"}`.
- [ ] Run `PYTHONPATH=src uv run pytest tests/test_health_check_dead_feeds.py -q`. Expected: FAIL.
- [ ] **Implement.**
- [ ] Run `PYTHONPATH=src uv run pytest tests/test_health_check_dead_feeds.py tests/test_health_check_skipped_sources.py tests/test_notify_health_split.py -q`. Expected: PASS.
- [ ] **Commit** `feat(health): no dead-feed warning for a source the quota guard paused (#1094)`.
  - Body: a paused RapidAPI source returns zero by design. Either the trip or the per-run refusal summary quiets the check, so it stays quiet past day one of a pause.
  - End with the trailers.

### Task 8: Inventory test

**Files**
- Create: `tests/test_rapidapi_gate_inventory.py`

**Interfaces.** This task consumes the tree under `src/findajob/` and `scripts/` (`*.py`), plus `REGISTERED_ADAPTERS` and `RETIRED_ADAPTERS`.

**Rules.** The constants are pinned in the test; paths are relative to the repo root.
- `GATE = "src/findajob/fetchers/rapidapi_quota.py"`.
- `ALLOWLIST = {"src/findajob/fetchers/adapters/jsearch.py": "retired (#1095), not in REGISTERED_ADAPTERS; re-registering it must route it through the gate"}`.
- **Rule A.** The regex `(?i)["']x-rapidapi-key["']`, a quoted header literal, matches no file except `GATE` and `ALLOWLIST`. Docstrings that name the header unquoted, in `_keys.py` and `key_validation.py`, are not matched.
- **Rule B.** A file containing `.p.rapidapi.com` contains no HTTP client call matching `\brequests\.(get|post|put|request|Session)\b|\breq\.(get|post)\b|\burlopen\(|\bhttpx\b|\burllib3\b`, except `GATE` and `ALLOWLIST`.

**Steps**

- [ ] **Write the tests:**
  - `test_no_rapidapi_key_header_outside_the_gate`: the offenders list is `[]`.
  - `test_no_http_client_call_beside_a_rapidapi_host`: the offenders list is `[]`.
  - `test_allowlist_entries_are_still_needed`: each allowlisted file still matches rule A, so a stale entry fails.
  - `test_jsearch_allowlist_holds_only_while_retired`: `JSearchAdapter in RETIRED_ADAPTERS` and `JSearchAdapter not in REGISTERED_ADAPTERS`.
  - `test_gate_module_holds_the_header`: rule A matches `GATE`, a control so the scan is not vacuous.
- [ ] Run `PYTHONPATH=src uv run pytest tests/test_rapidapi_gate_inventory.py -q`. Expected: PASS once Tasks 3 to 6 are in.
  - Prove it can fail: temporarily add `"x-rapidapi-key"` to a scratch line in `scripts/backfill_jd.py`, run the test (expected FAIL), then revert with `git checkout -- scripts/backfill_jd.py`.
- [ ] **Commit** `test(fetchers): no RapidAPI request outside the quota gate (#1094)`.
  - Body: a new call site that builds the key header or calls an HTTP client beside a RapidAPI host fails here, the same idea as `PLAIN_FORM_ROUTES`.
  - End with the trailers.

### Task 9: Docs, CHANGELOG, spec amendment

**Files**
- Modify these: `docs/getting-started/api-keys.md`, `docs/operations/config-reference.md`, `data/.env.example`, `docs/architecture/models-and-paths.md`, `docs/architecture/file-map.md`, `docs/architecture/board-lifecycle.md`, `docs/troubleshooting.md`, `AGENTS.md`, `CHANGELOG.md`, `docs/superpowers/specs/2026-12-08-1094-rapidapi-quota-guard.md`.

**Steps**

- [ ] **Make each change** listed under Documentation Impact, exactly as written there.
- [ ] **Check the docs.**
  - Run `PYTHONPATH=src uv run pytest tests/test_role_prompt_neutrality.py -q`, plus any docs link test present (`ls tests | grep -i doc`).
  - Run `git diff --check`.
  - Expected: PASS and no output.
- [ ] **Commit** `docs: RapidAPI quota guard settings, events and migration 0025 (#1094)`.
  - Body: the operator settings, the events monitoring reads, the gate rule for new adapters, and the migration note.
  - End with the trailers.

## Documentation Impact

- `docs/getting-started/api-keys.md`:
  - In § Supported feeds and the plan table, add a column "Billed past the quota". Mark MEGA as **yes**, which is the spec's fact. Every other row says findajob treats the plan as billed past its quota unless `FINDAJOB_RAPIDAPI_PLAN_BILLS_OVERAGE=no`. Do not state other tiers' billing as fact.
  - Add a new subsection, "### What findajob does near the limit":
    - it stops calling before the plan's limit (5% kept unused) and sends one plain notice;
    - it opens again when the plan's month turns;
    - the four settings, set by whoever runs the instance.
- `docs/operations/config-reference.md`: add four lines to the `data/.env` block with defaults and meaning, plus one paragraph:
  - unreadable values fall back to the safe default and log `rapidapi_quota_setting_invalid`;
  - only `off` turns refusals off.
- `data/.env.example`: add these commented lines:
  ```
  # RapidAPI quota guard (#1094). Set by whoever runs this instance; the defaults are safe.
  # FINDAJOB_RAPIDAPI_GUARD=on                 # off stops refusals; counting continues
  # FINDAJOB_RAPIDAPI_PLAN_BILLS_OVERAGE=yes   # no for a plan that stops at its quota instead of billing extra
  # FINDAJOB_RAPIDAPI_FLOOR_PERCENT=5          # share of the plan's monthly limit kept unused
  # FINDAJOB_RAPIDAPI_MONTHLY_LIMIT=           # the plan's monthly limit, used only when RapidAPI sends none (built-in 150)
  ```
- `docs/architecture/models-and-paths.md`:
  - Add a new section, "## RapidAPI quota guard":
    - every RapidAPI request goes through `findajob.fetchers.rapidapi_quota.rapidapi_get`, including the two manual backfill scripts;
    - the fits rule and the period as pinned in Task 2;
    - the owed count;
    - fail closed;
    - an events table: tripped, refused, usage, warning, fault and setting_invalid, with their fields and the note that they never carry the key or its fingerprint.
  - Under § Onboarding key check, add one sentence on the RapidAPI tri-state.
  - In the Job ingestion row of § Pipeline plumbing, add a pointer to the new section.
- `docs/architecture/file-map.md`:
  - entries for `fetchers/rapidapi_quota.py`, `fetchers/rapidapi_quota_store.py` and the six new test files;
  - append "0025 adds `rapidapi_quota` (RapidAPI quota guard state, #1094)" to the migrations line.
- `docs/architecture/board-lifecycle.md` L215, the health-check list: after "a source that returned 0 jobs …", add "(a RapidAPI source is skipped while the quota guard has paused it)". This doc is affected because it lists the health checks; the stage lifecycle itself is not affected.
- `docs/troubleshooting.md`:
  - L61, RapidAPI causes: add "or the quota guard paused searches (`rapidapi_quota_guard_tripped` in `logs/pipeline.jsonl`); they open again when the plan's month turns."
  - L171, the dead-feed row: note that paused RapidAPI sources are not flagged.
- `AGENTS.md` § Source Adapters are Pluggable: add one line: "A RapidAPI adapter sends every request through `findajob.fetchers.rapidapi_quota.rapidapi_get` (#1094); `tests/test_rapidapi_gate_inventory.py` fails otherwise."
- `CHANGELOG.md` `[Unreleased]`:
  - `### Added`: "findajob stops calling a paid job search service before its plan would bill extra, and tells you once when searches pause. (#1094)"
  - `### Migration required`: "Migration 0025 adds the `rapidapi_quota` table. It applies itself when the container starts. Back up `data/pipeline.db` first. Four new optional settings (`FINDAJOB_RAPIDAPI_GUARD`, `FINDAJOB_RAPIDAPI_PLAN_BILLS_OVERAGE`, `FINDAJOB_RAPIDAPI_FLOOR_PERCENT`, `FINDAJOB_RAPIDAPI_MONTHLY_LIMIT`); the defaults need no change. (#1094)"
- Spec `docs/superpowers/specs/2026-12-08-1094-rapidapi-quota-guard.md`: append "## Decisions made during implementation" listing D1 to D10 and F1 to F4 from this plan, one line each.
- In-code docstrings: the gate and store module docstrings, the `rapidapi_smoke` docstring (no longer stdlib-only; tri-state), `LiveTestBucket` (`paused`), and `fetch_linkedin_job_data` (`quota_paused`).
- No change needed in these, with the reason:
  - `docs/architecture/data-ownership.md`: the table lives in `data/pipeline.db`, which is already backed up and restored, and restore applies migrations.
  - `docs/architecture/web-frontend.md`: no route added, and the feed-config page is not described there.
  - `docs/architecture/scripts.md`: neither backfill script has its own entry; the models-and-paths section covers them.
  - `README.md`: nothing changes.
  - `CLAUDE.local.md`: not in the repo.

## Verification gate

Run from the worktree root (`cd "$(git rev-parse --show-toplevel)"`):

- [ ] `PYTHONPATH=src uv run python -c "import findajob; print(findajob.__file__)"` prints a path inside `findajob-1094/src`.
- [ ] `uv run ruff check src/ scripts/ tests/` and `uv run ruff format --check src/ scripts/ tests/` give no findings.
- [ ] `PYTHONPATH=src uv run mypy src/findajob/` gives no errors.
- [ ] Focused tests pass:
  ```
  PYTHONPATH=src uv run pytest -q \
    tests/test_migration_0025_rapidapi_quota.py tests/test_rapidapi_quota_store.py \
    tests/test_rapidapi_quota_rules.py tests/test_rapidapi_quota_gate.py \
    tests/test_triage_rapidapi_quota.py tests/test_rapidapi_gate_inventory.py \
    tests/test_jobs_api14_adapter.py tests/test_jobs_api14_indeed_adapter.py tests/test_jobs_api14_bing_adapter.py \
    tests/test_fetchers_linkedin_rate_limit.py tests/test_fetchers_linkedin_title.py tests/test_fetchers_legacy_key_resolution.py \
    tests/test_triage_adapter_isolation.py tests/test_triage_linkedin_title_resolution.py tests/test_triage_zero_fetch.py \
    tests/test_onboarding_rapidapi_smoke.py tests/test_auth_header_hardening.py tests/test_onboarding_keys_route.py \
    tests/test_retired_source_warning.py tests/test_onboarding_feed_config_route.py tests/test_health_check_dead_feeds.py \
    tests/test_notify_persistence.py tests/test_notify_import_safety.py tests/test_web_notifications.py
  ```
- [ ] The migration applies on a fresh DB and on the pinned shapes: `PYTHONPATH=src uv run pytest -q tests/test_migrations_append_only.py tests/test_schema_baseline_fresh.py tests/test_schema_baseline_legacy.py tests/test_migrations_canonical_shape.py tests/test_init_db_schema.py`.
- [ ] **Full suite:** not run during the tasks. Run it once here, when the maintainer allows a full run: `PYTHONPATH=src uv run pytest tests/ -q -n 2`. CI runs it serially (`uv run pytest tests/ -v`).
- [ ] **The PR** gets the `migration-required` label.
- [ ] **After deploy, outside this PR:** the first `rapidapi_quota_usage` event on an instance with a working key settles the header facts. Record them on #1094. If the headers differ by endpoint, or none arrive, open the follow-up named in the spec's Header facts.

## Self-review checklist

**Spec coverage**

| Spec section | Task |
|---|---|
| The gate: reserve, send, record headers, retry as a second call | 2, 3 |
| Inventory test | 8 |
| State (migration 0025): host, key_fp, header snapshot, last 2xx, count and period, announce marker | 1 |
| When a request fits: guard off, no overage, fresh headers, stale counter, `known_limit`, 150 | 2 |
| Headroom and owed descriptions; page_rows 10/18/0; Gmail owed; get pays off | 2, 3, 4, 5 |
| A get that does not fit keeps the placeholder; rows counted | 3 (D9), 5 |
| Un-pausing at reset or month turn | 2 (`roll_period`, `reopens_on`) |
| Key check while paused: works or unchecked; swap not ready | 6 |
| Feed-page search test, string B | 4, 6 |
| Health check quiet: dead-feed skip, no error-shaped events, no per-row LinkedIn event | 7, 3, 5 |
| Failure mode: fault fails closed, triage continues | 3, 5 |
| Events and notices: tripped, later refusals summary, notice string A once per period, usage daily, warning 80% | 3, 5 |
| Settings table and unreadable values | 2, 9 |
| Documentation impact | 9 |
| Anti-goals: no half-done search, a new key is never blocked, reopen without calls, fault never crashes, no technical words | 4, 3, 2, 3/5, 3/6 (F1) |

**Placeholder scan.** No step leaves a "TBD" or "TODO". The only value computed at run time is the migration's SHA-256, which Task 1 has the implementer compute and paste.

**Contract consistency.**
- Two things are the same in every task: the `rapidapi_get(url, *, api_key, params, timeout, purpose, retry=False)` signature and the `Purpose` names.
- So are the `RapidAPIQuotaPaused` attributes: `reopens_on` is None only on a fault, and `success_this_period` is always set.
- `verify_rapidapi_key` returns `tuple[bool | None, str | None]` in Task 6 and in both callers.
- `LiveTestResult.paused_until` is set only for bucket `"paused"`.
- `_detect_dead_feeds(..., quiet_sources=...)` defaults to empty, so the existing tests are unchanged.

### Critical Files for Implementation

- `src/findajob/fetchers/rapidapi_quota.py`
- `src/findajob/fetchers/rapidapi_quota_store.py`
- `src/findajob/migrations/0025_rapidapi_quota.sql`
- `src/findajob/fetchers/__init__.py`
- `src/findajob/onboarding/rapidapi_smoke.py`
