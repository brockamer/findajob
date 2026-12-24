# #1485 PR 2: "Archive them", archive the jobs whose posting closed

## Goal + scope

When at least one job not yet applied to has a closed posting, Next steps shows one quiet card under "Also". It has a link to see exactly which jobs and a button that archives them in one batch ("Archive it" for one job, "Archive them" for several). Undo is in the notice afterwards and stays on the Archived chip of All jobs. The batch id records that the jobs were archived because their posting closed.

**Not in scope** (later work under #1485):
- bringing a job back when its posting reopens or is posted again
- archiving without a click, a schedule or a setting
- a new check of any posting, a Workday report
- a change to the "Closed" pill or the job page

Bringing jobs back when a posting reopens stays under #1485.

Migration 0032 adds two indexes. **No** stage change, score change, folder move, `feedback_log` row, outside request or AI call.

## Findings

**Archiving today**
- **F1.** `archive_jobs` and `unarchive_jobs` (`src/findajob/actions.py`) do one conditional UPDATE per id plus one `audit_log` row (`archived`). With `commit=False` the caller owns the transaction. Bringing a job back clears `archive_batch`.
- **F2.** `request_archive_sweep` and `request_undo_archive_sweep` each hold their own copy of the `BEGIN IMMEDIATE`, select, write, commit body. A third and fourth copy would follow without a shared helper.
- **F3.** Archiving one job, or many through the bulk bar, leaves `archive_batch` NULL.

**Readers of a sweep batch**

| Reader | Matches | Effect of a `closed-…` batch |
|---|---|---|
| `actions.archive_sweeps` | `LIKE 'sweep-%'` and `SWEEP_BATCH_RE` | not listed; needs its own lister |
| `actions.request_undo_archive_sweep` | `SWEEP_BATCH_RE` | `not_found`; needs its own gate |
| `routes/settings_archive_old.py` (result, undo route) | `SWEEP_BATCH_RE` | nothing shown, 404. Correct, no behavior change |
| `web/accept_offer.py` `parse_result` | `SWEEP_BATCH_RE` | result refused. Correct, no change |
| `routes/all_jobs.py` `_sweep_lines` | through `archive_sweeps` | must also read the new lister |

So `SWEEP_BATCH_RE` and `archive_sweeps` keep their meaning, and the new prefix must not start with `sweep-`.

**The rule**
- **F4.** `posting_state.row_pill` uses a private stage set in `findajob.web`. `actions` imports nothing from `findajob.web`, so the shared set must live in `actions`.
- **F5.** The pill also shows at `prep_in_progress`. `claim_prep_slot` commits that stage before the task row exists, so a running-task check alone leaves a gap. `prep_is_running` already treats the stage itself as running.
- **F6.** `posting_checks` has no index on `closed_at`, and #1593 just made this page cheaper. On an empty, simplified copy of the schema (SQLite 3.46.1), `jobs.id IN (SELECT …)` with `+jobs.stage` looked jobs up by primary key. Without the `+` it read every job in those stages. On a migrated database with the current SQLite the lookup by id holds with or without it, so the `+` is a guard for older planners. With `EXISTS` and the `+` it scanned the whole table.

**Seeing which jobs**
- **F7.** All jobs has no filter for closed. A chip cannot do it: the status chips must not overlap. `people` and `docs` are plain yes/no filters on `ListState`, outside the filter registry, and are the pattern to copy.
- **F8.** The search form carries only `view`, `sort`, `show` and `rows` as hidden fields. A filter without a tick box in the Filters sheet would be lost on the next search.

**Next steps and routes**
- **F9.** `next_steps.digest` covers each card's kind, key, title and line, not its form fields. If one closed job replaced another, the count would stay, the poll would answer 204, and the page would keep an old digest in the form.
- **F10.** `rule_result` is the pattern for a notice with Undo: read from the database, shown only while true, above `#next-body` so the poll leaves it.
- **F11.** Tests pin that no unsafe route lives under `/next` (two tests), and exactly two each under `/jobs/` (list) and `/settings/archive-old/`.
- **F12.** `findajob.web.return_to` imports nothing from findajob.

## Decisions

- **D1. Reason.** `archive_batch = "closed-" + 32 hex digits`, and `audit_log.changed_by = "archive_closed"` for the archive and its undo. No new column.
- **D2. One rule, in `actions`.** `CLOSED_JOBS_SQL` is used by the card, the All jobs filter and the click. It means: closed posting, not yet applied to, not archived, not a duplicate, not synthetic, not at `prep_in_progress`, no running prep task, not waiting in the prep queue. It includes Later (saved), researched and drafted jobs, as the pill does. A job in research can wear the pill and be missing from the list; it joins when the research ends. A waiting job (#1523) is left out too: archiving it would take it out of the queue (trigger `prep_queue_leave`) and Undo could not put it back. It joins when it leaves the queue.
- **D3. Shared write body.** Two private helpers do the locked archive and the locked undo. The sweep functions keep their signatures, results and events.
- **D4. Refuse a changed set** (nothing is archived and the page says so). The digest is compared inside the write lock.
- **D5. Routes.** A new router `routes/archive_closed.py`: `POST /archive-closed/` and `POST /archive-closed/undo/{batch}`. No existing route pin changes. Both are plain forms behind the onboarding guard, and both answer 303 to `/next/`, also from the Archived chip. Existing sweep undo likewise lands on its own page.
- **D6. List.** `closed=1` on `ListState`. The card links to `/jobs/?view=all&closed=1`.
- **D7. Card.** Last in Also, neutral, no primary button. It does not change "n things today". Its key contains the digest, which fixes F9.
- **D8. Words on the Archived list.** The closed-jobs line's button says "Undo". The sweep lines keep "Undo this sweep", so the template takes a label per line.

### What the later PR reads

```sql
SELECT id, archived_at FROM jobs WHERE archived_at IS NOT NULL AND archive_batch LIKE 'closed-%'
```

- Check each batch with `CLOSED_BATCH_RE`. A NULL or `sweep-` batch means another reason, so the job stays archived.
- The reason is on the job row, so it survives a restart, a backup and the loss of `posting_checks`.
- The daily search still records sightings for archived jobs. A sighting clears `closed_at` and sets `last_seen_at`, and `first_seen_at` becomes the start of the new stay. A cleared `closed_at` alone is not a sighting: the same-role rule clears it too.
- `archived_at` is ISO with an offset, while `posting_checks` times are naive UTC. Compare them through `parse_utc`.
- Bringing a job back clears the batch. The `archive_closed` audit rows keep the history.

## What the user sees

New strings:

| # | Place | One | More |
|---|---|---|---|
| 1 | Next steps card, title | `1 job you haven't applied to has closed` | `{n} jobs you haven't applied to have closed` |
| 2 | Next steps card, line | `Its posting is gone. You can archive it, and undo that later.` | `Their postings are gone. You can archive them, and undo that later.` |
| 3 | Next steps card, button | `Archive it` | `Archive them` |
| 4 | Next steps card, link | `See it` | `See them` (exists) |
| 5 | Notice, set changed | `Nothing was archived. The closed jobs have changed since this page loaded. Check them and try again.` | same |
| 6 | Notice, none left (also a double click) | `No closed jobs are left to archive. Any you archived are in the Archived list on All jobs.` | same |
| 7 | Notice after Undo | `Undone. The job is back in your lists.` | `Undone. The jobs are back in your lists.` |
| 8 | All jobs, Archived chip | `1 closed job archived on {date}` | `{n} closed jobs archived on {date}` |
| 9 | All jobs, Filters sheet and active filter | `Posting closed` | same |

Reused unchanged:
- `Archived 1 job. It's in the Archived list on All jobs.` / `Archived {n} jobs. They're in the Archived list on All jobs.`, with `Undo`
- `Nothing to undo. Those jobs are already back in your lists.`
- `findajob is busy right now. Try again in a minute.`
- `Undo this sweep` on the Archived chip

## Races and failures

| Between page and click | Result |
|---|---|
| A job is applied to, passed on, archived, reopened, or its research starts | set differs: nothing archived, string 5, fresh card |
| Another job closes | same |
| Every closed job is gone from the set | string 6 |
| Double click | the second post finds nothing: string 6, which says where the jobs are |
| Another writer holds the database past the busy timeout | nothing written, busy notice |
| An error midway | everything rolled back and raised |
| Undo after one job was brought back alone | only the rest come back |
| Undo twice | "Nothing to undo…" |

## Tasks

Run from the repo root. Write each task's tests first and see them fail. For each guard named "break check", remove it once, see its test fail, and restore it. Do no wider mutation runs.

### Task 1: The rule, the gates and the reason

**Files:** modify `src/findajob/actions.py`, `src/findajob/web/posting_state.py`; create `tests/test_actions_archive_closed.py`.

```python
NOT_YET_APPLIED_STAGES: tuple[str, ...]   # the eight stages of posting_state._NOT_YET_APPLIED
CLOSED_CHANGED_BY = "archive_closed"
CLOSED_BATCH_RE = re.compile(r"^closed-[0-9a-f]{32}\Z")
CLOSED_JOBS_SQL: str                      # a condition on ``jobs``, no bound params

def closed_job_ids(db) -> list[str]: ...
def request_archive_closed(db, seen: str) -> SweepResult: ...
def request_undo_archive_closed(db, batch: str) -> SweepResult: ...
def closed_archives(db) -> list[tuple[str, int, str]]: ...   # same shape as archive_sweeps
```

**Steps**
- [ ] Move the stage set to `actions`; `posting_state` imports it.
- [ ] Build `CLOSED_JOBS_SQL` from D2:
  ```sql
  jobs.id IN (SELECT pc.job_id FROM posting_checks pc WHERE pc.closed_at IS NOT NULL)
  AND +jobs.stage IN (<the set without prep_in_progress>)
  AND jobs.archived_at IS NULL AND <_SWEEP_NOT_DUPLICATE_SQL> AND jobs.synthetic = 0
  AND NOT <running_prep_sql('jobs.id')> AND NOT <prep_queue.queued_sql('jobs.id')>
  ```
  Comment why the `+` is there (F6).
- [ ] Extract `_archive_batch(...)` (open-transaction check, lock, select, optional digest check, `archive_jobs(commit=False)`, commit, busy and rollback handling, event) and `_undo_batch(...)`. Move both sweep functions onto them. Keep the sweep's order of checks: days, open transaction, empty lists.
- [ ] Extract the grouped query of `archive_sweeps` into one helper that takes the prefix and the regex.
- [ ] Add outcome `"changed"` to `SweepResult`. `request_archive_closed` returns `nothing` for no ids, then `changed` when `list_digest(ids) != seen`, then writes.
- [ ] Events: `archive_closed` and `archive_closed_undone`, each with `batch` and `count`.

**Tests**
- [ ] For every stage, crossed with synthetic, duplicate, archived and closed or not: the SQL agrees with `row_pill`, except `prep_in_progress`.
- [ ] A running `prep` or `prep_phase_b` task excludes the job; a finished one does not. **Break check.**
- [ ] The batch matches `CLOSED_BATCH_RE` and not `SWEEP_BATCH_RE`. The audit row is `("0", "1", "archive_closed")`.
- [ ] Stage, times, folder, `feedback_log`, stage history and `posting_checks` are unchanged.
- [ ] A wrong or empty digest gives `changed` and writes nothing. **Break check.** Cover one job applied to, one reopened, one archived, one newly closed.
- [ ] Busy writer, open transaction, failure midway and a second call, in the style of `tests/test_actions_archive_sweep.py`.
- [ ] Undo restores exactly its batch. Each undo gate refuses the other's batch with no query. **Break check.**
- [ ] `archive_sweeps` never lists a closed batch, and `closed_archives` never lists a sweep.
- [ ] A job waiting in the prep queue, in line or held, is not counted, listed or archived, and joins when it leaves the queue. **Break check.**
- [ ] On a large made-up database (thousands of jobs, few closed), the query plan of `closed_job_ids` looks jobs up by id with no scan of `jobs`, and the SQLite step count does not grow with the number of jobs. No wall-clock limit. `posting_checks` is read once, so this holds its size fixed.

**Verify:** `uv run pytest tests/test_actions_archive_closed.py tests/test_actions_archive_sweep.py tests/test_actions_archive.py tests/test_actions_accept_offer.py tests/test_posting_state.py -q && uv run mypy src/findajob/`. Expected: all pass, with no existing assertion changed.

**Commit:** `feat: archive jobs whose posting closed as one batch, with undo (#1485)`

### Task 2: See which jobs, a filter on All jobs

**Files:** modify `src/findajob/web/all_jobs.py`, `templates/all_jobs/_filters_sheet.html`; extend `tests/test_all_jobs_state.py`, `tests/test_web_all_jobs.py`, `tests/test_web_all_jobs_copy.py`.

**Steps**
- [ ] `ListState.closed: bool = False`. Parse only `"1"`. In `pairs()` place it right after `docs`.
- [ ] `_state_clauses`: append `AND (CLOSED_JOBS_SQL)`. `list_query`, `counts` and `view_fingerprints` then follow.
- [ ] `active_filters`: "Posting closed" after "Has documents". Add the tick box after "Has documents" in the sheet.

**Tests**
- [ ] Round trip, `without("closed")`, `cleared()`; `closed=yes` is ignored.
- [ ] `/jobs/?view=all&closed=1` lists exactly `closed_job_ids`, and the All count equals its length. **Break check:** replace the clause with only `closed_at IS NOT NULL`.
- [ ] The filter survives the cold-load redirect, "Show more", the row-choices form and the trip to a job page and back.
- [ ] Bulk Archive from this list leaves `archive_batch` NULL.

**Verify:** `uv run pytest tests/test_all_jobs_state.py tests/test_all_jobs.py tests/test_web_all_jobs.py tests/test_web_all_jobs_copy.py tests/test_web_all_jobs_bulk.py tests/test_web_all_jobs_prefs.py -q`. Expected: all pass; only the filter-label lists gain an entry.

**Commit:** `feat(web): filter All jobs by closed postings (#1485)`

### Task 3: The routes and the notices

**Files**
- Create `src/findajob/web/routes/archive_closed.py`, `tests/test_web_archive_closed.py`.
- Modify `routes/__init__.py`, `web/return_to.py`, `web/next_steps.py`, `web/job_story.py`, `routes/next_steps.py`, `routes/settings_archive_old.py`, `templates/next_steps/next.html`, `tests/test_web_htmx_guard.py`, `tests/test_web_cross_site.py`.

**Steps**
- [ ] `POST /archive-closed/` reads `seen` (missing or not text is `""`) and runs the gate through `run_in_threadpool`. `POST /archive-closed/undo/{batch}` answers 404 unless `CLOSED_BATCH_RE` matches.
- [ ] Mount with `dependencies=_guard`. Add both routes to `PLAIN_FORM_ROUTES`. No `require_htmx`.
- [ ] `next_url(batch=…)`: kept only with a `done`, and only when it passes the 1 to 64 letters, digits, `_`, `-` check.
- [ ] Outcomes:

  | Outcome | Answer |
  |---|---|
  | archived | `done=closed_archived&batch=…` |
  | none left | `action_error=closed_none` |
  | changed | `action_error=closed_changed` |
  | busy, either route | `action_error=save_busy` (exists in `job_actions`) |
  | undone | `done=closed_undone&n=…` |
  | nothing to undo | `action_error=closed_undo_none` |

- [ ] `next_steps.closed_result(db, done, raw_batch)`, modelled on `rule_result`: count from `closed_archives`, `None` when the batch is malformed or empty. `next.html` renders both results through one block.
- [ ] Word `closed_undone` by `n`, with the plural form when `n` is missing or over the `next_url` cap.
- [ ] Move the "Archived … on All jobs." pair to constants in `job_story`, read here and by `settings_archive_old.py`.

**Tests**
- [ ] Post, notice, Undo, notice gone on reload. One job and several.
- [ ] Changed, none left, double post, busy, undo twice: the exact string and unchanged rows.
- [ ] Bad batch is 404. Crafted `done`, `batch` and `n` show nothing extra and are not echoed.
- [ ] Before onboarding is complete, both posts answer 307 to `/onboarding/` and write nothing. **Break check.**
- [ ] Cross-site, both posts answer 403 with no `Location` and an unchanged `jobs` and `audit_log`. Pin that exactly two unsafe routes start with `/archive-closed/`.
- [ ] The two `/next` route pins stay as they are.

**Verify:** `uv run pytest tests/test_web_archive_closed.py tests/test_web_htmx_guard.py tests/test_web_cross_site.py tests/test_web_next_steps.py tests/test_web_next_steps_in_place.py tests/test_web_archive_sweep.py tests/test_web_import_order.py -q`. Expected: all pass.

**Commit:** `feat(web): routes to archive closed jobs and undo it (#1485)`

### Task 4: The card and the lasting Undo

**Files:** modify `src/findajob/web/next_steps.py`, `routes/all_jobs.py`; extend `tests/test_next_steps.py`, `tests/test_web_next_steps.py`, `tests/test_web_next_steps_copy.py`, `tests/test_web_archive_sweep_list.py`.

**Steps**
- [ ] Kind `CLOSED = "closed"`, with a neutral `_LOOK` entry.
- [ ] `closed_step(db)`: one `closed_job_ids` call, `None` when empty. Key `closed:<digest>`. Actions in order: the link from `ListState(closed=True).url()`, then the post with `fields=(("seen", digest),)`. Neither is primary.
- [ ] Put it last in `also` in `build`. It runs inside the page's snapshot.
- [ ] `_sweep_lines`: merge `archive_sweeps` and `closed_archives`, newest first. Closed lines use string 8, a button that says "Undo" and post to `/archive-closed/undo/{batch}`. The template takes the label from each line.

**Tests**
- [ ] No closed job, no card. One and several: exact words, link and form. The heading count does not change.
- [ ] The card's number equals the All count of its link.
- [ ] Swapping one closed job for another changes the page digest, and the poll answers 200, not 204. **Break check:** use a fixed key.
- [ ] After the click the card is gone; after Undo it is back.
- [ ] The statement count does not grow with the number of closed jobs.
- [ ] Copy file: a `MARKERS` entry for `closed` and one variant each for one and several, words written out literally.
- [ ] Archived chip: a sweep and a closed batch in date order, each with its own undo address; the closed line goes after Undo.

**Verify:** `uv run pytest tests/test_next_steps.py tests/test_web_next_steps.py tests/test_web_next_steps_copy.py tests/test_web_next_steps_in_place.py tests/test_web_archive_sweep_list.py tests/test_web_archive_closed.py -q`. Expected: all pass.

**Commit:** `feat(web): offer to archive closed jobs on Next steps (#1485)`

### Task 5: Docs

**Files:** those in Documentation Impact, plus the docstrings of `routes/next_steps.py`, `routes/all_jobs.py` and `web/next_steps.py`.

**Verify:** `git diff --check && uv run pytest tests/test_web_htmx_guard.py tests/test_migrations_append_only.py -q`. Expected: no whitespace errors, all pass.

**Commit:** `docs: archiving jobs whose posting closed (#1485)`

## Documentation Impact

| File | Change |
|---|---|
| `CHANGELOG.md` | `### Added`: "**Archive the jobs whose posting has closed.** When a job you haven't applied to has closed, Next steps offers to archive it and shows which jobs first. Undo is on the result and in the Archived list on All jobs. findajob never archives them by itself. No migration is required. (#1485)" |
| `docs/usage.md` | The card; the "Posting closed" filter in the Filters list; Undo; under "whether a posting is still open", that saved jobs are included and that Archive in the bulk bar does not record that the posting closed |
| `docs/architecture/board-lifecycle.md` | Archive section: the two gates, the shared helpers, the `closed-` prefix and what it means, and why a waiting job is left out. Closed postings section: link to it |
| `docs/architecture/web-frontend.md` | Next steps: the card, its key, the notice codes; its buttons no longer all post to routes that existed before. All jobs: the `closed` param and the closed lines on Archived. The new URL group |
| `docs/architecture/file-map.md` | The new route file and two new test files; updated entries for `next_steps.py` and `all_jobs.py` |
| `docs/architecture.md` | The `archive_batch` comment: a sweep or closed-postings batch id, else NULL |
| `src/findajob/migrations/0022_archive_flag.sql` | None: shipped files are pinned |
| `README.md`, `docs/getting-started/`, `docs/operations/config-reference.md`, `AGENTS.md` | None: no setup, setting or agent rule changes |

## Verification gate

- [ ] `uv run ruff check src/ scripts/ tests/`
- [ ] `uv run ruff format --check src/ scripts/ tests/`
- [ ] `uv run mypy src/findajob/`
- [ ] `uv run pytest tests/ -q -n 2`
- [ ] `git diff origin/main --stat -- src/findajob/migrations/` shows only the new 0032 file.
- [ ] Every new string matches the table.
- [ ] In a local app with seeded rows, desktop, phone width and dark: card, list, click, Undo from the notice, Undo from the Archived chip.
- [ ] The `migration-required` label is set.

## Risks

- **A wrong "Closed" label** now leads to an archive offer. The user sees the list first, and Undo restores it.
- **Later jobs are included.** The Archive old jobs page leaves Later alone by default. Here a closed Later job is archived, because the rule is "not yet applied to".
- **A set that changes often** makes the click refuse. Closed marks change only during a search, so this should be rare.
- **Going back to an older version** keeps the jobs archived and Bring back works, but the batch Undo is not shown.

## Self-review checklist

- [ ] D1 to D4 → Task 1. D6 → Task 2. D5 → Task 3. D7 and D8 → Task 4.
- [ ] Card, link and click all use `CLOSED_JOBS_SQL`; no second copy exists.
- [ ] Every row of the string table and the race table has a test.
- [ ] Names match across tasks: `closed_job_ids`, `request_archive_closed`, `request_undo_archive_closed`, `closed_archives`, `closed_result`, `closed_step`.
- [ ] No `TBD` or `TODO`. No real company, person or host.
