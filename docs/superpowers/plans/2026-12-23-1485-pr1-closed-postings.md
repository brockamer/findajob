# #1485 PR 1: record which postings closed, and show it

## Goal + scope

The daily search already downloads each followed company board. This PR keeps what those downloads say about jobs already stored. When a job's posting has gone from its own company's board, All jobs shows "Closed" on the row and the job page says so. It makes no new outside request and no AI call.

**Not in scope** (later work under #1485):
- a button, a schedule or a setting
- archiving or bringing back a job
- repost handling
- a Next steps card
- a LinkedIn lookup or a page check
- Workday boards: matching a stored job to the board's list needs a recorded sample of a real `externalUrl` next to its list path. Until then Workday makes no report, so its jobs show nothing
- a line for jobs findajob cannot check: they show nothing until a check on demand exists

Two product questions are open: what happens to a closed job, and what happens when an archived one reopens. Nothing here depends on them. This PR never writes `jobs`, `audit_log`, `feedback_log`, a stage or a score.

## Findings (read in the tree at `89b2eddc`)

**How results travel**
- **F1.** `JobSourceAdapter.fetch()` returns only `list[dict]` (`src/findajob/fetchers/adapters/base.py:60-79`). Triage extends `raw_jobs` with it (`src/findajob/triage/orchestrator.py:337-356`). A board failure never reaches triage as data. The adapter logs an event and moves on (`greenhouse.py:74-93`, `lever.py:58-81`, `ashby.py:54-85`, `workday_cxs.py:125-145`, `gem.py:126-136`). `board_health.py` reads those events back from the log.
- **F2.** `iter_configured_adapters()` builds a fresh instance on every call (`registry.py:458-486`), so state on an instance lasts one fetch attempt.
- **F3.** An adapter that raises loses all its rows, and the run continues (`orchestrator.py:337-349`). The fetch loop can run three times, and `raw_jobs` is reset on each attempt.
- **F4.** Existing triage fakes have only `name` and `fetch` (`tests/test_triage_adapter_isolation.py`). The invariants test uses `isinstance(instance, JobSourceAdapter)`. A new member on that Protocol would break the RapidAPI adapters.

**What a board list contains**
- **F5.** Greenhouse, Lever and Ashby make one GET per board. Rows are built inside the loop, so an exception midway leaves partial rows.
- **F6.** Workday's list has only `externalPath`. The stored URL is the detail call's `externalUrl`, or the shared list address when that is missing (`workday_cxs.py:146-158`). Paging stops on an error, a non-200, bad JSON, no postings, a short page or the 500 cap. A 200 without `jobPostings` looks like a normal end (`:143-145`). Detail calls run between pages, so the list can shift while it is read.
- **F7.** Gem returns the list in one call and then cuts it at 500 (`gem.py:144`). `_graphql` returns `data` even when the answer also has `errors` (`gem.py:113-116`), so a partial list can look whole.

**URLs**
- **F8.** `jobs.url` is the adapter's string, stored unchanged (`orchestrator.py:529-541`). Cleaning touches title and company only. No `UPDATE` of `jobs.url` was found in `src/` or `scripts/`. `/ingest/` only strips whitespace (`ingest.py:206`).
- **F9.** Tracking parameters therefore stay in the stored URL. The same board sends the same string each day, so they match. A URL from another source may not match.
- **F10.** `jobs.url` has no index and is not unique. `url`, `source` and `fingerprint` come before `raw_jd_text` in the table, while `synthetic` comes after it (0017). Filtering on `source` avoids reading the long posting text.
- **F11.** Synthetic jobs have `source='web_speculative'` and a `speculative://` URL (`speculative/approver.py:73`). No `DELETE FROM jobs` was found.

**Clock**
- **F12.** Triage runs at `0 0 * * *` in the container's `TZ` (`ops/scheduled-jobs.yaml:27-31`), and Search now starts a real run. A 23:50 manual run and the midnight run have different dates ten minutes apart. `timeutil.today_local` and `parse_utc` are the shared helpers.

**Migrations**
- **F13.** `apply_pending` skips `version <= current` and then sets `current = version` (`db/migrate.py`). A second `0029_*` file would silently never run. If 0030 shipped first, a later 0029 would never run on those databases. No test checks for duplicates or gaps.

**Pages**
- **F14.** `all_jobs.list_query` already uses scalar subqueries per row (`APPLIED_AT_SQL`). `RowView(` is built in one place (`web/all_jobs.py:742`). `tests/test_web_all_jobs.py:877` checks that the query count does not grow with rows.
- **F15.** `actions.applied_entry_times(db, [job_id])` gives the current application's start and survives an undo (#1544).

## Decisions

- **D1. Report channel.** Add a frozen `BoardReport(board, urls, complete)` and a second `runtime_checkable` Protocol, `BoardReporter`, with one attribute `board_reports: list[BoardReport]`. Both go in `adapters/base.py`. `JobSourceAdapter` does not change. Triage collects reports by `isinstance(adapter, BoardReporter)`, never by adapter name.
- **D2. Complete** means all of these:
  - the whole list was read without a failure
  - it is not empty
  - every posting had a usable address, and no address came twice
  - the answer came without a redirect
  - no cap was reached
  - any total the board gives is a number and matches the count

  A failed board makes no report. An incomplete report can prove a job is there, never that it is gone.
- **D3. Matching.** Compare `posting_key(url)` on both sides:
  - **Greenhouse:** the posting number, from `gh_jid=` or `/jobs/<digits>` on a `greenhouse.io` host.
  - **An address with exactly one UUID path segment** (Lever and Ashby use this form)**:** that id, whatever the host or company part.
  - **Everything else:** the exact URL.

  A company that edits a title or changes its careers address keeps the same key.
- **D4. Which job a board speaks for.** Any non-synthetic job whose key is in a board's list, whatever its `source`. The evidence is always the board's own list. A dedup hit from another source records nothing.
- **D5. Store observations, not a state.** One row per job holds the first sighting, last sighting, first miss and closed time. A row is created only by a sighting. No row means no miss can count. Pages work out the words, so "Still open" expires by itself.
- **D6. Clock.** The run's start time, stored in UTC. A second miss closes the job only when its local date is later **and** at least 18 hours have passed since the first miss. The gap also handles a date change just after midnight and a timezone change.
- **D7. When a miss does not count:**
  - The board has no complete report this run. This covers failed, empty, capped, dead, removed and paused.
  - Any followed board carries a posting with the same strict fingerprint in this run, under any address. The role is still offered, so the job gets no label: clear any miss or closed mark. This only holds back a label; it stores no new link.
  - Too many jobs went at once. For an absent job last seen at time L, take the board's open jobs whose current stay on it began at or before L. `first_seen_at` is the start of that unbroken stay: it starts again when a job comes back after an absence, or moves to another board. If the board has at least 5 open jobs in all and more than half of this group, or more than half of the whole board, are absent, count nothing for that job and log the board. Jobs that arrive or come back later never change this group, so a wrong list stays ignored for as long as it lasts. The cost: a job that really closed on the day of a wrong list, when all its neighbours came back later, never gets the label.
- **D8. Placement.** After `_flush_duplicate_groups` (`orchestrator.py:615`) and before scoring. One short transaction, with no fetch inside it. A wrapper catches everything, so it can never stop triage.
- **D9. Crash or timeout.** Before the step, nothing is recorded, the same as a day with no search. During it, the transaction rolls back.
- **D10. Overlapping runs.** Skip a job whose stored times are not older than this run's start.
- **D11. "May be closed" has no source in this PR.** The only candidate is a single miss. The two-day rule exists because one miss is not enough, so a job with one miss shows nothing. It must not read "Still open" either.
- **D12. "Still open" lasts two local days** after the last sighting. After that the page says nothing.
- **D13. Migration number: 0029.** This change merges first and keeps 0029; later branches take the next free number. Do not take 0030 now (F13). Task 1 adds a test that fails on a duplicate or a gap.

## What the user sees

Every exact string:

| Where | String | When |
|---|---|---|
| All jobs row, full and compact | `Closed` (pill, `warn` tone) | closed, and not yet applied |
| Job page, under "Open the posting" | `This posting has closed.` | closed, and not yet applied |
| Job page | `Still open. Checked today.` / `Still open. Checked yesterday.` / `Still open. Checked 2 days ago.` | seen within two days, no miss, not yet applied |
| Job page | `The posting has closed since you applied.` | applied or later, closed, and the first miss is after the applied time |

| Job | Recorded? | Row pill | Job page line |
|---|---|---|---|
| Not yet applied (including Later and Check this one) | yes | yes | yes |
| Applied or later (`APPLIED_ONWARD_STAGES`) | yes | never | only the "since you applied" line |
| Passed on, duplicate, archived | yes | none | none |
| Synthetic | never | none | none |
| Board job with no record yet, one miss, or not seen for over two days | yes | none | none |

If the first miss is before the applied time, or the applied time is unknown, the applied line does not show. "May be closed" appears nowhere.

## Tasks

Run commands from the repo root. Write each task's tests first and see them fail.

### Task 1: Table and numbering guard

**Files**
- Create `src/findajob/migrations/0029_posting_checks.sql` and `tests/test_migration_0029_posting_checks.py`.
- Modify `tests/test_migrations_append_only.py`, `tests/fixtures/schema_baseline_fresh.json`, `tests/test_db_migrate.py:123-130`, `tests/test_onboarding_restore.py:504-516`, `src/findajob/migrations/README.md` and `CHANGELOG.md`.

```sql
CREATE TABLE posting_checks (
    job_id       TEXT PRIMARY KEY,
    board        TEXT NOT NULL,
    first_seen_at TEXT NOT NULL,
    last_seen_at TEXT NOT NULL,
    missed_at    TEXT,
    closed_at    TEXT,
    CHECK (closed_at IS NULL OR missed_at IS NOT NULL)
);
CREATE INDEX idx_posting_checks_board ON posting_checks (board);
```

Put a header comment above the statements, in the style of 0028: what a row means, times are naive UTC `YYYY-MM-DD HH:MM:SS`, safe to lose. No `BEGIN`, `COMMIT` or `PRAGMA`.

**Steps**
- [ ] Write the migration test in the style of `test_migration_0027_dead_boards.py`:
  - absent at version 28, present after `apply_pending`
  - the columns match
  - a second row for one job fails
  - `closed_at` without `missed_at` fails
- [ ] In `test_migrations_append_only.py`, add `test_versions_have_no_duplicate_and_no_gap`: `[v for v, _, _ in _list_migrations()] == list(range(1, n + 1))`.
- [ ] Add the SQL file, then its hash from `sha256sum` to `_PINNED`.
- [ ] Add `DROP TABLE posting_checks;` to both rollback scripts. Name 0029 in the restore test's comment.
- [ ] Regenerate the snapshot. Check that only `posting_checks` was added.
- [ ] README: two files must never share a number, a number must never be skipped, and the branch that merges second renumbers.
- [ ] CHANGELOG `### Migration required`: "**Migration 0029 adds the `posting_checks` table.** It applies itself when the container starts. (#1485)"

**Verify**
```
UPDATE_SCHEMA_SNAPSHOT=1 uv run pytest tests/test_schema_baseline_fresh.py -q
uv run pytest tests/test_schema_baseline_fresh.py tests/test_migration_0029_posting_checks.py tests/test_migrations_append_only.py tests/test_db_migrate.py tests/test_onboarding_restore.py -q
```
Expected: all pass.

**Commit:** `feat(db): posting_checks table, and a guard on migration numbers (#1485)`

### Task 2: Board reports from Greenhouse, Lever and Ashby

**Files**
- Modify `src/findajob/fetchers/adapters/base.py`, `greenhouse.py`, `lever.py` and `ashby.py`.
- Test in `tests/test_adapter_base.py` and the three adapter test files.

```python
@dataclass(frozen=True)
class BoardReport:
    board: str            # "<source_label>/<slug>"
    urls: frozenset[str]  # every posting address received, before any cap, filter or detail call
    complete: bool        # only a complete list can show that a posting is gone

@runtime_checkable
class BoardReporter(Protocol):
    board_reports: list[BoardReport]

def build_board_report(board: str, urls: Sequence[object], *, whole: bool = True) -> BoardReport:
    """``urls`` holds one entry per posting received, blank or None when it had no address."""
    usable = [u for u in urls if isinstance(u, str) and is_http_url(u)]
    return BoardReport(board, frozenset(usable), whole and bool(usable) and len(usable) == len(urls))
```

**Steps**
- [ ] Each adapter sets `self.board_reports = []` in `__init__` and again at the start of `fetch()`.
- [ ] Append the report as the last statement inside the per-board `try`, after the `*_fetch` event. An exception or a `continue` then leaves no report.
- [ ] Greenhouse: when `meta.total` is an int and differs from the number of jobs, pass `whole=False`.
- [ ] Do not change the rows or the existing events. `board_health` reads them.

**Tests, per adapter**
- a good board gives one complete report with the raw URLs
- 404, 500, timeout and bad JSON give no report
- an empty board is incomplete
- a posting with no URL makes the list incomplete but keeps the others
- a malformed posting midway gives no report
- one failed board does not affect the next
- a second `fetch()` starts clean

Also test that a RapidAPI adapter is not a `BoardReporter`, and that Greenhouse with `meta.total` above the count is incomplete.

**Verify:** `uv run pytest tests/test_adapter_base.py tests/test_adapter_protocol_invariants.py tests/test_greenhouse_adapter.py tests/test_lever_adapter.py tests/test_ashby_adapter.py tests/test_board_health.py -q`. Expected: all pass, with no existing assertion changed.

**Commit:** `feat(fetchers): Greenhouse, Lever and Ashby report the postings each board lists (#1485)`

### Task 3: Board reports from Gem

**Files:** modify `gem.py`; test in `tests/test_gem_adapter.py`.

**Gem steps**
- [ ] Split `_graphql` so the list call can also see whether the item had `errors`. `_graphql` keeps its signature and behavior for the detail call.
- [ ] Build the report from the full `postings` before the cap slice. Pass `whole=False` when there were `errors` or `len(postings) > _PER_BOARD_CAP`.
- [ ] Append it before the detail loop. A missing board or `data is None` makes no report.

**Tests**
- Gem: a normal board is complete.
- Gem: over the cap is incomplete but holds every URL.
- Gem: `errors` beside `data` is incomplete.
- Gem: a missing board makes no report.

**Verify:** `uv run pytest tests/test_gem_adapter.py tests/test_board_health.py -q`. Expected: all pass.

**Commit:** `feat(fetchers): Gem reports the postings each board lists (#1485)`

### Task 4: The rules (`findajob.posting_checks`)

**Files:** create `src/findajob/posting_checks.py` and `tests/test_posting_checks.py`.

```python
MIN_GAP = timedelta(hours=18)
BIG_DROP_MIN = 5   # open tracked jobs on a board before the "more than half gone" rule applies

BOARD_SOURCES: frozenset[str]   # source_label of the four adapters that report boards, read from the classes

def posting_key(url: str) -> str: ...
def record_run(conn, reports: Sequence[BoardReport], rows: Sequence[dict], *,
               run_at: datetime, tz: str | None = None) -> RunCounts: ...
def load(conn, job_id: str) -> PostingCheck | None: ...
```

`RunCounts` has `seen`, `missed`, `closed`, `held` and `boards_ignored` (a list of board keys).

**`posting_key`**
- Greenhouse: `greenhouse:<id>`.
- Any other host: the URL unchanged.

**`record_run`, in order**
1. Return at once when there are no reports.
2. Map each key to the boards that list it. Note which boards are complete.
3. Build `same_role`: a set of `fingerprint(title, company, location)` from `rows` whose source is in `BOARD_SOURCES`. Skip rows with no title.
4. `SELECT id, url, fingerprint FROM jobs WHERE source != 'web_speculative'`, once. Match in Python. Never build an `IN (...)` list of URLs.
5. `conn.commit()`, then `BEGIN IMMEDIATE`. Load `posting_checks` into a dict. Skip rows that D10 excludes.
6. **Seen in any report:** insert or update `last_seen_at`, and clear `missed_at` and `closed_at`. Keep the stored `board` if it still lists the job, else use one that does.
7. **Not seen, and the stored board is complete:** apply D7 first, comparing `same_role` with the job's stored fingerprint. Then set `missed_at`, or `closed_at` when D6 holds. Leave a closed row alone. The big-drop group holds rows that are not already closed, as D7 describes.
8. Write with `executemany`, commit, and return the counts. Roll back and re-raise on any exception.

**Tests** (use `init_test_db`, fictional companies, a fixed `run_at` and an explicit `tz`)
- [ ] Seen, then missed on two days: closed only on the second.
- [ ] Never seen: absent for ten days makes no row.
- [ ] No count: no report, incomplete report, or board removed. A miss, a failed week, then a second miss does close.
- [ ] 23:50 then 00:00 local is one miss. 00:00 then 19:00 the same day is one miss. 00:00 then 00:00 the next day closes, including a 23-hour daylight-saving day.
- [ ] Seen again after one miss, and after closed: both marks clear.
- [ ] The same URL on two boards: seen if either lists it.
- [ ] A row from another source with the same job changes nothing.
- [ ] Same role under a new address on the same board: no miss, and an existing closed mark clears. The same role on another followed board holds it back too; a row from any other source does not.
- [ ] Big drop: 6 tracked with 4 gone counts nothing and names the board. 6 tracked with 2 gone counts. 3 tracked with 3 gone counts. A wrong list that repeats for ten days and adds its own jobs never closes one.
- [ ] Greenhouse address style change: still seen.
- [ ] A synthetic job never gets a row. Passed-on, duplicate, archived and applied jobs do.
- [ ] An older run finishing late changes nothing.
- [ ] Full dumps of `jobs`, `audit_log` and `feedback_log` are identical before and after.
- [ ] An exception inside the write leaves the table as it was.
- [ ] 20,000 jobs against 20 boards of 2,000 URLs: the number of SELECT statements is fixed (`set_trace_callback`).

**Verify:** `uv run pytest tests/test_posting_checks.py -q && uv run mypy src/findajob/`. Expected: pass, no type errors.

**Commit:** `feat: decide when a posting has closed from its own board's list (#1485)`

### Task 5: Wire it into triage

**Files:** modify `src/findajob/triage/orchestrator.py`; create `tests/test_triage_posting_checks.py`.

**Steps**
- [ ] Inside the attempt loop, beside `raw_jobs`, start `board_reports: list[BoardReport] = []`. After a successful `fetch()`, extend it when `isinstance(adapter, BoardReporter)`. The existing `continue` on an exception drops that adapter's reports.
- [ ] Add `_record_posting_checks(conn, reports, rows, run_at)` in the style of `_run_title_rule_audit` (`:98-107`): catch, roll back, log `posting_checks_error`.
- [ ] Call it right after `_flush_duplicate_groups(conn, pending_duplicates)`, unless `offline`. Pass the run's start, parsed from `run_started_at`.
- [ ] On success with reports, log `posting_checks_recorded` with the `RunCounts` fields plus `boards` and `boards_complete`. Use no key named `error`, `failed` or `exception`: the health check counts those as errors (`health_check.py:514`).

**Tests** (reuse the `_run_triage` pattern from `test_triage_adapter_isolation.py`)
- a job new in this run has a sighting row after it
- a second run on a later day without it records one miss
- an adapter that raises after filling `board_reports` records nothing
- a fake with no `board_reports` still works
- a forced failure in `record_run` still reaches `pipeline_complete`
- no write transaction is open during any `fetch()`
- an offline run records nothing

**Verify:** `uv run pytest tests/test_triage_posting_checks.py tests/test_triage_adapter_isolation.py tests/test_triage_dedupe_lock.py tests/test_triage_zero_fetch.py tests/test_triage_with_multiple_adapters.py -q`. Expected: all pass.

**Commit:** `feat(triage): record which stored postings each board still lists (#1485)`

### Task 6: Show it, and the docs

**Files**
- Create `src/findajob/web/posting_state.py` and `tests/test_posting_state.py`.
- Modify `src/findajob/web/all_jobs.py`, `templates/all_jobs/_row.html`, `routes/jobs.py` and `templates/jobs/job.html`.
- Extend `tests/test_all_jobs.py`, `tests/test_web_all_jobs.py` and `tests/test_web_job_page.py`.
- Update the docs listed in Documentation Impact.

**Steps**
- [ ] `posting_state.py` holds every string and two pure functions. `row_pill(...)` returns `"Closed"` or `""`. `job_line(...)` returns one sentence or `""`. Both follow the tables in "What the user sees" and take `today` and `tz` for tests. Use `job_story.days_ago` for the day words.
- [ ] `list_query`: add these two scalar columns to the SELECT, not a join. Leave `view_fingerprints` and `counts` alone.
  ```sql
  (SELECT pc.closed_at FROM posting_checks pc WHERE pc.job_id = jobs.id) AS posting_closed_at,
  (jobs.archived_at IS NOT NULL) AS is_archived
  ```
- [ ] `RowView`: add `posting_pill: str = ""` as the last field. `_row.html` shows it right after the status pill, outside the `not compact` condition.
- [ ] `job_page`: call `posting_checks.load` once. Call `applied_entry_times(db, [id])` only when the job is applied or later and closed. Pass `posting_line` to the template and show it as `<p class="muted">` after "Open the posting".
- [ ] Update the docs and CHANGELOG.

**Tests**
- [ ] `test_posting_state.py`: one case per table row, plus closed before applied, unknown applied time, one miss, and last seen 2 and 3 days ago.
- [ ] A closed New job shows the pill in full and compact rows. Applied, passed-on and archived rows do not.
- [ ] The existing query-count and five-thousand-job tests still pass.
- [ ] Each job page sentence appears where it should, and exactly one shows. No page contains "May be closed" or the word "listing" in the new text. The new text passes `tests.plain_copy.assert_plain`.
- [ ] `GET /jobs/` and the job page write nothing.

**Verify:** `uv run pytest tests/test_posting_state.py tests/test_all_jobs.py tests/test_all_jobs_state.py tests/test_web_all_jobs.py tests/test_web_job_page.py -q`. Expected: all pass.

**Commit:** `feat(web): show when a job's posting has closed (#1485)`

## Documentation Impact

| File | Change |
|---|---|
| `CHANGELOG.md` | `### Added` entry (Task 6) and `### Migration required` (Task 1). Say that "Closed" needs at least three daily searches: one that sees the posting and two that don't |
| `docs/usage.md` | All jobs: the "Closed" pill. The job page: the lines |
| `docs/architecture/web-frontend.md` | All jobs Rows bullet and job page Sections bullet: `posting_state`, and which jobs show nothing |
| `docs/architecture/board-lifecycle.md` | Short section: closed is an observation, not a stage; it writes no stage, score or `feedback_log` |
| `docs/architecture/data-ownership.md` | `posting_checks` row: backed up with `data/pipeline.db`; safe to lose, because later searches rebuild it, but a posting that closed before the loss gets no label |
| `docs/architecture/models-and-paths.md` | Job ingestion row: board adapters also report their raw list |
| `docs/architecture/file-map.md` | `posting_checks.py`, `web/posting_state.py` |
| `AGENTS.md` | "Source Adapters are Pluggable": a company-board adapter also implements `BoardReporter` (Workday does not yet); only a complete list can show a posting is gone |
| `src/findajob/migrations/README.md` | The numbering rule (Task 1) |
| `README.md`, `docs/operations/config-reference.md` (twice), `docs/operations/internet-exposure.md` | Not about this feature, a small correction in the same docs pass: see "Waiting before the sign-in check" below |
| `docs/getting-started/` | None: no setup or setting changes |

### Waiting before the sign-in check

After a start, restart or upgrade the app can take up to two minutes to answer. The docs say "5 to 7 seconds" and "a few seconds". Replace that with: wait first, then run `verify_auth` once.

- Request a page without signing in until the app answers, for up to 120 seconds. Do not run `verify_auth` yet.
- An answer other than `401`, or no answer after 120 seconds: take the stack down.
- Then run `verify_auth` once. Any non-zero exit, `5` included: take the stack down.

`internet-exposure.md` holds the steps with this command; the other two pages say it in a sentence and link there:

```
end=$((SECONDS+120)); code=000
while [ "$code" = 000 ] && [ $SECONDS -lt $end ]; do
  code=$(curl -s -m 5 -o /dev/null -w '%{http_code}' http://127.0.0.1:8090/next/)   # your published port
  [ "$code" = 000 ] && sleep 2
done
echo "$code"   # must be 401
```

Keep "any other exit means the gate is not what it should be, so take the stack down" as it stands. Reword the exit `5` bullet, which now says to run the check again: "`5`: the probe could not reach the app." Leave `AGENTS.md` "Auth Gate Must Be Verified Post-Deploy" unchanged; the new text must agree with it.

## Backup and restore

- The table travels inside `data/pipeline.db`. No backup code changes.
- Restoring a backup from before 0029 runs the migration and starts empty.
- Restoring one with old sightings is safe. "Still open" expires after two days, and a miss still needs a complete list.

## Verification gate

- [ ] Fetch `origin/main` and list its migrations. If 0029 is taken, rename the file, its test, the `_PINNED` entry and the CHANGELOG text to 0030. Then regenerate the snapshot. Repeat this just before merge.
- [ ] `uv run ruff check src/ scripts/ tests/`
- [ ] `uv run ruff format --check src/ scripts/ tests/`
- [ ] `uv run mypy src/findajob/`
- [ ] `uv run pytest tests/ -q -n 2`
- [ ] `git diff origin/main -- src/ | grep -E '^\+.*requests\.(get|post)'` prints nothing new.
- [ ] Look at All jobs (full, compact, phone width, dark) and the job page in a local app with seeded rows.
- [ ] Label the PR `migration-required`.

## Risks

- **A clock that jumps a day ahead** between two runs could count as two days. Stored times cannot show this.
- **A job listed on two followed boards** is stored under one. If that board drops it while the other one's download fails on both days, it closes.
- **A wrong "Closed".** Covered by the complete-list rule, two misses at least 18 hours apart, posting ids, the same-role rule and the big-drop rule. A board with fewer than 5 open tracked jobs has no big-drop protection, also when it shrank to that or its jobs moved to another board. A wrong list that still holds at least half of the jobs seen together is counted. In both cases the label clears when the job is listed again.
- **One request may not be the whole board.** The current code assumes that Greenhouse, Lever, Ashby and Gem return everything in one answer. The tree cannot prove it. Only Greenhouse gets a cross-check, when its total is present.
- **A real mass closure stays unlabeled** under the big-drop rule. This is deliberate. Those jobs stay open in the table, so while they make up more than half of a board, later closures there get no label either. The same goes for jobs held back because the role is still offered. If the log shows boards ignored for weeks, that needs its own fix. `boards_ignored` in the log shows how often it happens.
- **A run that times out before the recording step** records nothing that day.

## Self-review checklist

- [ ] D1, D2 → Tasks 2, 3. D3 to D7, D10 → Task 4. D8, D9 → Task 5. D11, D12 → Task 6. D13 → Task 1 and the gate.
- [ ] Every string in "What the user sees" has a test, and no other new user-facing text exists.
- [ ] Every "does not count" case in D2 and D7 has a test.
- [ ] Names match across tasks: `BoardReport`, `BoardReporter`, `board_reports`, `record_run`, `posting_checks`, `posting_pill`, `posting_line`.
- [ ] No `TBD` or `TODO`. No real company, person or host in the plan, code or tests.
