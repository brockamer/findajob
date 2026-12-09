# Dead company boards: repair automatically, or tell the operator once — Implementation Plan (#1473)

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** When a Greenhouse, Lever or Ashby board in `config/feed_urls.txt` answers 404, triage finds its one verified new address and switches the line. A board it can't repair gets one operator line in the health check, and the user sees at most one plain line on Settings → Feed URLs.

**Architecture:** The dead/answered rule moves out of the health check into `findajob.fetchers.board_health`. A new shared resolver, `findajob.fetchers.board_resolver`, makes only public ATS GETs. A triage step, `findajob.fetchers.board_repair.repair_dead_boards`, keeps a small `dead_boards` table (migration 0027) up to date and rewrites one line under a sidecar lock. The health check and the Feed URLs page only read that table. This copies #1460: triage repairs, the health check tells the operator, and Settings tells the user.

**Tech Stack:** Python 3, SQLite (append-only migrations), `requests`, FastAPI + Jinja2, pytest.

**Spec:** `docs/superpowers/specs/2026-12-09-1473-dead-board-repair.md`. Every decision and every quoted sentence in it is settled.

## Goal and scope

**In scope.** Shared dead-board detection, including the Workday `site`. The shared slug resolver, which #1139 will reuse. The triage repair step with the `feed_urls.txt` sidecar lock, also taken by the `/config/` editor save and the onboarding injector. Migration 0027 and its store module. The health check NOTE and WARN lines, sent once, which replace the daily "N job boards not found" line. The user line on Settings → Feed URLs. Docs and CHANGELOG.

**Not in scope.**
- Workday and Gem repair: alert only. Retrying a Workday 422 on other `wdN` pods is #1534.
- Onboarding slug guessing, the feed-check repair panel and the inline-comment defect: #1139, which should cite `board_resolver`.
- An operator-only notification channel.
- Greenhouse EU boards as repair *targets*. A dead EU line is still detected and alerted.

## Global Constraints

- **Workspace:** the issue's worktree (`<worktree>` below), branch `feature/1473-fix-a-dead-company-board-automatically-or-tell-the`. Task 1 Step 0 runs `uv sync --extra dev` there. `uv run python -c "import findajob,sys;print(findajob.__file__)"` must print a path under `<worktree>/src`, not the main checkout (an editable install elsewhere can shadow it).
- **Tests:** run focused tests only: `uv run pytest tests/<file>.py -q`, optionally with `-k`. Never run the full suite, never use `-n`, never do mutation runs. CI's serial suite is the gate.
- **Checks before every commit,** on the touched files: `uv run ruff check <files>`, `uv run ruff format --check <files>` and `uv run mypy src/findajob/`.
- **Git:**
  - Add named files only. Never `git add -A`, never a glob `rm`.
  - Every commit message ends with these two lines:
    `Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>`
    `Claude-Session: https://claude.ai/code/session_01XwDyUBFNtDVeCnYQi7tNxE`
- **Public repo:** no real company, person, host or instance names. Use Acme, Example Corp, Widget Co. Tests moved in Task 2 lose their real slugs.
- **Network:** no RapidAPI request, no `RAPIDAPI_KEY`, no `rapidapi_quota`, and no LLM call anywhere in this feature. Tests never touch the network: patch `findajob.fetchers.board_resolver.requests.get`, and inject a fake resolver into `repair_dead_boards`.
- **New log events:** exactly `board_resolve`, `board_repaired` and `board_repair_failed`.
  - Only `board_repair_failed` may carry an `error` key. It always has `phase` and `error_type` too.
  - `board_resolve` never carries the company name. No new event has `exception` or `failed` keys or "error" in its name.
  - No other new event names. A lock failure in the `/config/` save is not logged (see Task 5).
- **Approved copy (verbatim).** `{…}` marks the interpolated value. Each line is one physical line with no wrapping.
  - Operator NOTE: `NOTE: findajob moved {company}'s job board to its new address, {repaired_to} (it was {address}). To undo it, put the old line back in config/feed_urls.txt.`
  - Operator WARN, named: `WARN: {company}'s job board at {address} was not found, and findajob couldn't find a new address for it, so no jobs from {company} come in. Correct or remove the line in config/feed_urls.txt.`
  - Operator WARN, no stated company: `WARN: The job board at {address} was not found, and findajob couldn't find a new address for it, so no jobs from it come in. Correct or remove the line in config/feed_urls.txt.`
  - User line, named rows only: `findajob can't reach {company}'s job board right now, so jobs from {company} may not show up for a while.`
  - `config_changes` summary: `Moved {company}'s job board from {old} to {new}`. The row uses `changed_by="board_repair"` and lever `feed_urls`.
- **Fixed values:**

  | Item | Value |
  |---|---|
  | Boards resolved per run | 5 |
  | Candidates per board | at most 6 |
  | Safe slug regex | `^[a-z0-9][a-z0-9-]{0,62}$` |
  | Legal suffixes | `inc llc ltd corp corporation co company plc gmbh` |
  | Descriptors | `technologies technology labs ai hq group holdings` |
  | Liveness GETs | at most 18 per board |
  | Timeout | 8 s |
  | User-Agent | `feed_probe._UA` |
  | Liveness endpoints | `feed_probe._PROBE_KINDS` templates |
  | Repair URLs | `https://boards.greenhouse.io/{slug}`, `https://jobs.lever.co/{slug}`, `https://jobs.ashbyhq.com/{slug}` |
  | Name URLs | Greenhouse `https://boards-api.greenhouse.io/v1/boards/{slug}` → JSON `name`; Lever `https://jobs.lever.co/{slug}` → `<title>`; Ashby `https://jobs.ashbyhq.com/{slug}` → `<title>` without a trailing ` Jobs` |
  | Lock file | `config/.feed_urls.txt.lock` |

- **Time:** stored times are naive UTC `YYYY-MM-DD HH:MM:SS`. `run_started_at` is `datetime.now(UTC).isoformat()`, the same format as `log_event`'s `ts`.
- **Transactions:** every store writer commits before it returns, so no write transaction is open during a resolver's network calls. The file lock is held only around the re-read and the write, never across a network call.
- **Fail-soft:** the resolver and the repair step never raise into triage. The health check's dead-board section never stops the health check.

## Review Focus

1. **A dead Workday board.** The adapter logs `workday_cxs_fetch` (count 0) right after `workday_cxs_list_skip` in the same attempt (`workday_cxs.py:131-169`). That board must stay dead, not answered. Pinned in Task 2: `test_workday_dead_board_from_real_adapter_is_not_answered`.
2. **File bytes around the rewrite.** A `feed_urls.txt` with CRLF endings, no trailing newline, blank lines and comment headings: the rewrite changes only the one line, keeps that line's own ending, and keeps the file mode. Task 4: `test_line_endings_and_mode_kept`.
3. **A live candidate whose name page times out or answers 5xx.** findajob does not switch, even when another candidate verified. The outcome is `unreachable` (retried, not alerted). Task 3: `test_failed_name_request_never_switches`.
4. **A provider name with a newline, `#`, an HTML entity or over 50 characters.** It is never written into `feed_urls.txt` or a NOTE, and the candidate counts as unverified. Task 3: `test_unsafe_provider_name_never_verifies`.
5. **`feed_urls.txt` or `pipeline.jsonl` missing or unreadable.** Triage, the health check and the Feed URLs page do not crash. With the file gone, unrepaired rows are cleared and no WARN goes out. Tests: Task 4 `test_missing_feed_file_and_log_do_not_raise`, Task 6 `test_missing_table_or_feed_file_does_not_stop_the_health_check`, Task 7 `test_database_trouble_shows_the_page_without_a_line`.

## File structure

| File | Responsibility |
|---|---|
| `src/findajob/migrations/0027_dead_boards.sql` (new) | The table |
| `src/findajob/fetchers/dead_boards_store.py` (new) | All SQL for `dead_boards`; every writer commits |
| `src/findajob/fetchers/board_health.py` (new) | Dead/answered rule from events; parsing `feed_urls.txt` lines to boards; `feed_urls_lock`; `events_since` |
| `src/findajob/fetchers/board_resolver.py` (new) | Candidates, normalization, parallel liveness and identity probes, `Resolution`, `board_resolve` event |
| `src/findajob/fetchers/board_repair.py` (new) | The triage step: table upkeep, cap of 5, locked one-line rewrite, `record_lever`, events |
| `src/findajob/triage/orchestrator.py` | Capture `run_started_at`; call the step after the drift scan when not offline |
| `src/findajob/web/routes/config.py`, `src/findajob/onboarding/injector.py` | Take `feed_urls_lock` around their `feed_urls.txt` write |
| `src/findajob/notifications/health_check.py` | Drop the daily line; NOTE and WARN from the table; post-send marks |
| `src/findajob/web/routes/settings_feed_urls.py`, `templates/settings/feed_urls.html` | The user line |

**Why 7 tasks, not 6:** the brief's Task 4 is split in two. The repair algorithm (Task 4) and the three callers that wire it in (Task 5: orchestrator, `/config/` editor, injector) can each be rejected while the other is approved.

---

### Task 1: Migration 0027 and the `dead_boards` store

**Files:**
- Create: `src/findajob/migrations/0027_dead_boards.sql`, `src/findajob/fetchers/dead_boards_store.py`, `tests/test_migration_0027_dead_boards.py`, `tests/test_dead_boards_store.py`
- Modify: `tests/test_migrations_append_only.py` (`_PINNED`, after the `0026` entry at L45), `tests/fixtures/schema_baseline_fresh.json` (regenerated), `tests/test_db_migrate.py` (~L127), `tests/test_onboarding_restore.py` (~L505-509), `CHANGELOG.md` (`## [Unreleased]`)

**Interfaces:**
- Produces, in `findajob.fetchers.dead_boards_store`:
  - `RESOLVABLE_KINDS: Final = frozenset({"greenhouse", "lever", "ashby"})`
  - `ALERTABLE_OUTCOMES: Final = ("none_found", "unverified", "ambiguous", "unsupported")`
  - `@dataclass(frozen=True) class DeadBoard` with fields in column order: `address: str, kind: str, company: str | None, first_dead_at: str, last_dead_at: str, last_resolve_at: str | None, resolve_outcome: str | None, alerted_at: str | None, repaired_to: str | None, repaired_at: str | None`
  - `store_now(now: datetime | None = None) -> str`: naive UTC `%Y-%m-%d %H:%M:%S`
  - `all_rows(conn) -> list[DeadBoard]`: ordered by `address`
  - `record_dead(conn, address: str, kind: str, company: str | None, now: str) -> None`: insert. `resolve_outcome='unsupported'` when `kind not in RESOLVABLE_KINDS`, else NULL. On conflict it sets **only** `last_dead_at`.
  - `prune(conn, *, answered: set[str], listed: set[str]) -> None`: deletes rows whose address is in `answered` or not in `listed`. **Never** deletes a row with `repaired_to` set (only the health check does).
  - `pick_to_resolve(conn, limit: int = 5) -> list[DeadBoard]`: kinds in `RESOLVABLE_KINDS`, `repaired_to IS NULL`. Order: `last_resolve_at IS NOT NULL, last_resolve_at, first_dead_at, address`.
  - `set_resolved(conn, address: str, outcome: str, now: str) -> None`: sets `resolve_outcome` and `last_resolve_at`.
  - `touch_resolved(conn, address: str, now: str) -> None`: sets `last_resolve_at` only.
  - `mark_repaired(conn, address: str, new_url: str, company: str, now: str) -> None`
  - `mark_alerted(conn, addresses: Iterable[str], now: str) -> None`: only where `alerted_at IS NULL AND repaired_to IS NULL`.
  - `delete_repaired(conn, pairs: Iterable[tuple[str, str]]) -> None`: `DELETE … WHERE address=? AND repaired_to=?`.

- [ ] **Step 0: Prepare the worktree**

Run: `cd <worktree> && uv sync --extra dev && uv run python -c "import findajob,sys;print(findajob.__file__)"`
Expected: `<worktree>/src/findajob/__init__.py`

- [ ] **Step 1: Write the failing migration tests**

Create `tests/test_migration_0027_dead_boards.py`, mirroring `tests/test_migration_0026_linkedin_company_waits.py`. `TABLE = "dead_boards"`.
- `test_0026_database_lacks_the_table`: after `_apply_files_through(conn, 26)`, the table is absent.
- `test_0027_adds_the_table_with_its_key`:
  - after `_apply_files_through(conn, 26)` then `apply_pending(conn)`, the primary key is `["address"]`;
  - the columns are `["address", "kind", "company", "first_dead_at", "last_dead_at", "last_resolve_at", "resolve_outcome", "alerted_at", "repaired_to", "repaired_at"]`;
  - `schema_version >= 27`.
- `test_fresh_database_has_the_table`: on an `init_test_db` database, inserting `('https://jobs.lever.co/acme', 'lever', '2026-12-09 00:00:00', '2026-12-09 00:00:00')` into `(address, kind, first_dead_at, last_dead_at)` works, and a second identical insert raises `sqlite3.IntegrityError`.

- [ ] **Step 2: Run it to see it fail**

Run: `uv run pytest tests/test_migration_0027_dead_boards.py -q`
Expected: 2 failed (table absent), 1 passed (the control test).

- [ ] **Step 3: Write `0027_dead_boards.sql`**

Header comment in the 0026 style, outside the statement. It names #1473 and `findajob.fetchers.dead_boards_store` as the only reader and writer. It lists the `kind` and `resolve_outcome` values, says `repaired_to` makes the row wait for the health check's NOTE, says times are naive UTC, says the table is safe to lose (the next triage rebuilds it), and says a version-26 database cannot already have the table (no BEGIN, COMMIT or PRAGMA). The statement is the spec's §4 DDL with its inline comments moved into the header:

```sql
CREATE TABLE dead_boards (
    address         TEXT PRIMARY KEY,
    kind            TEXT NOT NULL,
    company         TEXT,
    first_dead_at   TEXT NOT NULL,
    last_dead_at    TEXT NOT NULL,
    last_resolve_at TEXT,
    resolve_outcome TEXT,
    alerted_at      TEXT,
    repaired_to     TEXT,
    repaired_at     TEXT
);
```

- [ ] **Step 4: Pin the migration, regenerate the snapshot, and fix the two rollback tests**
  - `sha256sum src/findajob/migrations/0027_dead_boards.sql`, then add `"0027_dead_boards.sql": "<hash>",` to `_PINNED`.
  - `UPDATE_SCHEMA_SNAPSHOT=1 uv run pytest tests/test_schema_baseline_fresh.py -q`, then `git diff tests/fixtures/schema_baseline_fresh.json`. Only a `dead_boards` entry is added.
  - In `tests/test_db_migrate.py`, add `DROP TABLE dead_boards;` after `DROP TABLE linkedin_company_waits;` (~L127).
  - In `tests/test_onboarding_restore.py`, add `"DROP TABLE dead_boards; "` after the `linkedin_company_waits` drop (~L509), and extend the comment with `0027 adds dead_boards`. Without these two edits, both tests fail when they re-apply 0027.

- [ ] **Step 5: Write the failing store tests**

`tests/test_dead_boards_store.py` uses a fresh `init_test_db` connection.
- `test_record_dead_inserts_then_touches_only_last_dead_at`:
  - the first call (`"https://jobs.lever.co/acme", "lever", "Acme", "2026-12-09 00:00:00"`) gives `first_dead_at == last_dead_at == "2026-12-09 00:00:00"`, `company == "Acme"` and `resolve_outcome is None`;
  - a second call with company `"Other"` at `"2026-12-10 00:00:00"` changes only `last_dead_at`.
- `test_workday_and_gem_rows_start_unsupported`: `resolve_outcome == "unsupported"` for kinds `workday` and `gem`.
- `test_prune_deletes_answered_and_unlisted_but_keeps_waiting_repairs`: rows A (answered), B (not listed), C (listed), and D (not listed, with `repaired_to` set). After `prune(answered={A}, listed={C})`, the remaining addresses are `[C, D]`.
- `test_pick_to_resolve_untried_first_then_oldest`:
  - six lever rows (two untried, four with `last_resolve_at` `2026-12-0{1..4}`), one workday row and one repaired lever row;
  - `[r.address for r in pick_to_resolve(conn)]` is the two untried rows (by `first_dead_at`), then `…01`, `…02`, `…03`.
- `test_mark_alerted_only_touches_unalerted_unrepaired_rows`.
- `test_delete_repaired_needs_matching_repaired_to`: a pair with the wrong `repaired_to` deletes nothing.
- `test_every_writer_commits`: after each writer, `conn.in_transaction is False`.

- [ ] **Step 6: Run them to see them fail**

Run: `uv run pytest tests/test_dead_boards_store.py -q`
Expected: collection error, `ModuleNotFoundError: findajob.fetchers.dead_boards_store`.

- [ ] **Step 7: Implement `dead_boards_store.py`**

Module docstring in the `rapidapi_quota_store.py` style. Plain `conn.execute`, explicit column lists, index access (works with or without `sqlite3.Row`), and `conn.commit()` at the end of each writer.

- [ ] **Step 8: Run the Task 1 tests**

Run: `uv run pytest tests/test_migration_0027_dead_boards.py tests/test_dead_boards_store.py tests/test_migrations_append_only.py tests/test_schema_baseline_fresh.py tests/test_db_migrate.py tests/test_onboarding_restore.py -q`
Expected: all pass.

- [ ] **Step 9: CHANGELOG**

Under `## [Unreleased]`, add `### Migration required` with:
`- **Migration 0027 adds the \`dead_boards\` table.** It applies itself when the container starts and only adds a table, so there is no operator step. Back up \`data/pipeline.db\` first, as for any migration. (#1473)`

- [ ] **Step 10: Commit**

```bash
git add src/findajob/migrations/0027_dead_boards.sql src/findajob/fetchers/dead_boards_store.py tests/test_migration_0027_dead_boards.py tests/test_dead_boards_store.py tests/test_migrations_append_only.py tests/fixtures/schema_baseline_fresh.json tests/test_db_migrate.py tests/test_onboarding_restore.py CHANGELOG.md
git commit -m "feat(db): migration 0027 adds dead_boards and its store (#1473)"
```
The body says the table holds one row per dead `feed_urls.txt` line and that the store is the only SQL for it. End with the two trailer lines.

---

### Task 2: `board_health`, the shared dead/answered rule and line mapping

**Files:**
- Create: `src/findajob/fetchers/board_health.py`, `tests/test_board_health.py`
- Modify: `src/findajob/notifications/health_check.py`. Delete L124-190 (`_FETCH_SKIP_SUFFIX`, `_WORKDAY_LIST_SKIP`, `_GEM_BOARD_NOT_FOUND`, `_WORKDAY_DEAD_STATUSES`, `_detect_dead_slugs`), and change L494 (see Step 5).
- Modify: `tests/test_health_check_dead_slugs.py`. Move every class except `TestDeadSlugWarning` out of it; Task 6 deletes the file.

**Interfaces:**
- Consumes: `registry.active_sources_lock(path)`, a generic sidecar lock: `path.with_name("." + path.name + ".lock")`. Also `feed_probe.is_plausible_company_name`, the adapters' `_SLUG_RE`, and `findajob.audit.LOG_PATH`.
- Produces, in `findajob.fetchers.board_health`:
  - `@dataclass(frozen=True, order=True) class BoardRef: kind: str; slug: str; site: str | None = None`
    - `kind` is the event prefix (`greenhouse | lever | ashby | gem`) or `workday`; for Workday, `slug` is the tenant.
    - `.label -> str`: `"greenhouse/acme"`, or `"workday/acme/Careers"` for Workday.
  - `@dataclass(frozen=True) class FeedLine: index: int; address: str; comment: str | None; company: str | None; board: BoardRef`
  - `feed_urls_path(base: Path | None = None) -> Path`: `<base or paths.BASE>/config/feed_urls.txt`, with `BASE` read at call time.
  - `@contextmanager feed_urls_lock(path: Path | None = None) -> Iterator[None]`: delegates to `active_sources_lock(path or feed_urls_path())`, so the lock file is `config/.feed_urls.txt.lock`.
  - `stated_company(comment: str | None) -> str | None`: the stripped comment when it is non-empty and `is_plausible_company_name` accepts it, else `None`. Check non-empty first: the probe helper returns True for `None` and `""`.
  - `parse_feed_lines(lines: list[str]) -> list[FeedLine]`: in file order, every line that is not blank and not a `#` comment and whose URL part (text before `#`, stripped) matches. Greenhouse, Lever, Ashby and Gem match with their `_SLUG_RE`; Workday matches tenant (group 1) and site (group 3). The URL part only, as in `feed_probe`.
  - `first_lines(feed_lines: list[FeedLine]) -> dict[BoardRef, FeedLine]`: the first line per board, matching the adapters' first-occurrence-wins rule.
  - `listed_addresses(lines: list[str]) -> set[str]`: URL parts of every non-blank, non-comment line.
  - `detect_dead_boards(events: list[dict]) -> list[BoardRef]`: the moved #983/#1458 rule, unchanged except that Workday keeps `site`. Sorted and deduped. Same type guards.
  - `run_outcomes(events: list[dict]) -> tuple[set[BoardRef], set[BoardRef]]`: `(dead, answered)`, with `dead` already minus `answered`. Answered anywhere in the run wins, whatever the order.
  - `events_since(since: str, path: str | None = None) -> list[dict]`: reads `path or audit.LOG_PATH` (read at call time) and keeps `ts >= since`. A missing file gives `[]`; bad JSON lines are skipped.

**Answered rule.** The tests below don't fully determine this, so implement it exactly:

```text
<k>_fetch with str slug (k = greenhouse|lever|ashby|gem)  -> answered BoardRef(k, slug)
Workday, per (tenant, site) in log order:
  workday_cxs_list_skip | workday_cxs_list_error | workday_cxs_invalid_json  -> mark attempt failed
  workday_cxs_fetch: answered if count > 0 or the attempt was not marked failed; then clear the mark
Transient (429, 5xx, *_fetch_error, lever status "unexpected_format", gem_graphql_*) -> neither
```

- [ ] **Step 1: Move and retarget the detection tests, then write the new ones**

Move these classes into `tests/test_board_health.py`: `TestDetectDeadSlugs`, `TestDetectDeadWorkdayAndGem`, `TestDeadBoardsFromRealAdapterEvents` (with its `_http`, `_gem_list` and `_WORKDAY_422_BODY` helpers), and `TestDeadSlugsFromPipelineJsonl`, renamed `TestEventsSince`.
- Assertions become `[b.label for b in detect_dead_boards(events)]`.
- Replace the real slugs (`openai`, `huggingface`, `replicate`) with `acme`, `example-corp` and `widgetco`.
- Workday labels gain the site: `"workday/acme/Careers"`.
- `test_workday_tenant_with_two_dead_sites_listed_once` becomes `test_workday_tenant_with_two_dead_sites_is_two_boards` (two labels).
- `TestEventsSince` patches `audit.LOG_PATH` and calls `events_since(cutoff)`.

New tests:
- `test_board_answered_in_the_run_is_answered`: `greenhouse_fetch` with slug `acme` → `answered == {BoardRef("greenhouse", "acme")}`, `dead == set()`.
- `test_404_then_answer_in_the_same_run_is_answered`, and `test_answer_then_404_is_answered`.
- `test_transient_outcomes_are_neither`: 429, 503, `lever_fetch_error`, and `lever_fetch_skip` with `"unexpected_format"` → `(set(), set())`.
- `test_workday_dead_board_from_real_adapter_is_not_answered` (Review Focus 1): use the `events_for` fixture with a Workday 404 → `run_outcomes(events) == ({BoardRef("workday", "acme", "Careers")}, set())`.
- `test_workday_live_board_with_zero_postings_is_answered`: 200 with an empty `jobPostings` → it is in `answered`.
- `test_first_matching_line_wins`: lines `["https://boards.greenhouse.io/acme", "https://job-boards.greenhouse.io/acme  # Acme"]` → `first_lines(...)[BoardRef("greenhouse", "acme")]` has `index == 0`, `address == "https://boards.greenhouse.io/acme"` and `company is None`.
- `test_company_rule` (parametrized):
  - `"  # Acme Robotics"` → company `"Acme Robotics"`;
  - `"  #   "` → `None`;
  - `"  # see https://example.com for details"` → the comment is kept and company is `None`;
  - no comment → `None`.
- `test_workday_line_maps_by_tenant_and_site`: `"https://acme.wd5.myworkdayjobs.com/en-US/Careers  # Acme"` → `BoardRef("workday", "acme", "Careers")`, with `address` equal to the URL as written.
- `test_listed_addresses_skip_blank_and_comment_lines`: `["# Heading", "", "https://jobs.lever.co/acme  # Acme", "https://careers.example.com/jobs"]` → `{"https://jobs.lever.co/acme", "https://careers.example.com/jobs"}`.
- `test_feed_urls_lock_blocks_a_second_holder`: copy the threading pattern of `tests/test_retired_source_warning.py::test_the_swap_waits_for_a_save_holding_the_lock`. While the test holds `feed_urls_lock(p)`, a thread trying to take it is still alive after 0.3 s. `p.parent / ".feed_urls.txt.lock"` exists.

- [ ] **Step 2: Run them to see them fail**

Run: `uv run pytest tests/test_board_health.py -q`
Expected: collection error, `ModuleNotFoundError: findajob.fetchers.board_health`.

- [ ] **Step 3: Implement `board_health.py`**

Move `_detect_dead_slugs`'s body and docstring over, adding `site` for Workday. Import the adapters' `_SLUG_RE` (`feed_probe` already does). The module docstring states the no-drift rule and that #1473's repair step and the health check both read from here.

- [ ] **Step 4: Run them to see them pass**

Run: `uv run pytest tests/test_board_health.py -q`
Expected: all pass.

- [ ] **Step 5: Temporary health-check shim**

Task 6 removes this. In `health_check.py`, import `detect_dead_boards` from `findajob.fetchers.board_health`. Change L494 to `_dead_slug_warning([b.label for b in detect_dead_boards(events)])`. Leave `_dead_slug_warning` and the `TestDeadSlugWarning` class (still in `tests/test_health_check_dead_slugs.py`, importing only `_dead_slug_warning`) unchanged.

Run: `uv run pytest tests/test_health_check_dead_slugs.py tests/test_board_health.py tests/test_health_check_triage_timeout.py tests/test_health_check_skipped_sources.py -q`
Expected: all pass.

- [ ] **Step 6: Commit**

```bash
git add src/findajob/fetchers/board_health.py tests/test_board_health.py src/findajob/notifications/health_check.py tests/test_health_check_dead_slugs.py
git commit -m "refactor(fetchers): move the dead-board rule to board_health and map boards to their feed lines (#1473)"
```
The body notes that Workday now keeps `site`, and that `workday_cxs_fetch` after a list skip in the same attempt is not "answered". End with the trailers.

---

### Task 3: `board_resolver`, the shared slug resolver

**Files:**
- Create: `src/findajob/fetchers/board_resolver.py`, `tests/test_board_resolver.py`

**Interfaces:**
- Consumes: `feed_probe._PROBE_KINDS` (liveness templates by kind), `feed_probe._UA`, `feed_probe._DEFAULT_TIMEOUT` (8.0), `feed_probe._DEFAULT_MAX_WORKERS` (8), `feed_probe.is_plausible_company_name`, `audit.log_event`.
- Produces, in `findajob.fetchers.board_resolver`:
  - `Outcome = Literal["repaired", "none_found", "unverified", "ambiguous", "unreachable"]`
  - `@dataclass(frozen=True) class Resolution: outcome: Outcome; kind: str | None = None; slug: str | None = None; url: str | None = None; name: str | None = None; requests: int = 0`
  - Constants: `LEGAL_SUFFIXES`, `DESCRIPTORS`, `MAX_CANDIDATES = 6`, `SAFE_SLUG_RE`, `TARGET_KINDS = ("greenhouse", "lever", "ashby")`, `REPAIR_URLS: dict[str, str]`, `NAME_URLS: dict[str, str]`. Values are in Global Constraints. Document each list in a comment.
  - `normalize_name(name: str) -> str`
  - `candidates(company: str | None, dead_slug: str) -> list[str]`
  - `resolve(company: str | None, dead_kind: str, dead_slug: str, *, exclude: frozenset[tuple[str, str]] = frozenset(), timeout: float = 8.0, max_workers: int = 8) -> Resolution`. Never raises. The docstring says #1139 reuses it. `exclude` holds `(kind, slug)` targets the operator undid (U1, Task 4). They are never probed, so they never count toward "exactly one".

**Rules the tests below pin:**
- **`normalize_name`:** lowercase, alphanumeric tokens via `re.findall(r"[^\W_]+", ...)`, drop *trailing* legal-suffix tokens while more than one token remains, then join with no separator.
- **`candidates`:** lowercase the dead slug.
  - Named mode: `[dead, joined, hyphenated]`, plus joined and hyphenated without the last token when it is a descriptor and more than one token remains.
  - Slug-only mode (`company is None`): `[dead, re.sub(r"[^a-z0-9]+", "-", dead).strip("-"), re.sub(r"[^a-z0-9]", "", dead)]`.
  - In both modes, keep only `SAFE_SLUG_RE` matches, dedupe in order, cap at 6.
- **Identity key:** `normalize_name(company)` in named mode, `normalize_name(dead_slug)` in slug-only mode.
- **Probe:**
  - Each candidate × `TARGET_KINDS`, skipping `(kind == dead_kind and cand == dead_slug.lower())` and every `(kind, cand)` in `exclude`.
  - Liveness: `requests.get(template, headers={"User-Agent": _UA}, timeout=timeout, stream=True)`, closed at once. Live means 200. A request *failed* when it raised `requests.RequestException`, or answered 429 or 5xx.
  - Identity, one GET per live candidate (not streamed). Greenhouse: `.json()["name"]`. Lever: `<title>`. Ashby: `<title>` with `.removesuffix(" Jobs")`.
  - Display name: `html.unescape`, then `None` when it holds `\n`, `\r` or `#`, is empty after stripping, or fails `is_plausible_company_name`; otherwise whitespace is collapsed.
  - Identity is *unknown* when the request failed (as defined above). It is *no match* for any other non-200, a missing or unusable name, or a name whose `normalize_name` differs from the key.
  - All GETs run on one `ThreadPoolExecutor(max_workers)`, liveness first, then names. `requests` counts every GET sent.
- **Outcome precedence.** Pin this order; it is the anti-goal rule:

```text
verified >= 2                                   -> ambiguous
any live candidate with unknown identity        -> unreachable   (never switch on incomplete evidence)
verified == 1                                   -> repaired(kind, slug, REPAIR_URLS[kind], display name)
live >= 1                                       -> unverified
requests > 0 and every liveness request failed  -> unreachable
otherwise (no candidates, or 404s)              -> none_found
```

- **Event:** exactly one `log_event("board_resolve", kind=dead_kind, slug=dead_slug, outcome=..., requests=n, mode="named"|"slug_only")` per call, also on the never-raises path. Any unexpected exception becomes `Resolution("unreachable", requests=n)`.

- [ ] **Step 1: Write the failing tests**

`tests/test_board_resolver.py` has a `web` fixture that patches `findajob.fetchers.board_resolver.requests.get` with a function. The function looks the URL up in a dict of `{url: (status, body) | Exception}`: unknown URLs answer 404 with `text="<title>Jobs</title>"`. It records `(url, kwargs)`. `body` is a dict (served by `.json()`) or a str (`.text`). The fixture also patches `audit.LOG_PATH` to a tmp file.
- `test_normalize_name`:
  - `"Acme Robotics, Inc."` → `"acmerobotics"`;
  - `"Acme Co. Ltd"` → `"acme"`;
  - `"Company"` → `"company"`;
  - `""` → `""`.
- `test_candidates_named`:
  - `candidates("Acme Robotics, Inc.", "acme-old") == ["acme-old", "acmerobotics", "acme-robotics"]`;
  - `candidates("Acme Robotics Labs", "acmelabs") == ["acmelabs", "acmeroboticslabs", "acme-robotics-labs", "acmerobotics", "acme-robotics"]`.
- `test_candidates_slug_only`:
  - `candidates(None, "Acme_Robotics") == ["acme-robotics", "acmerobotics"]`;
  - `candidates(None, "acme") == ["acme"]`.
- `test_candidates_keep_only_safe_slugs_and_cap_at_six`: names with non-ASCII letters and a 70-character name. Every result matches `SAFE_SLUG_RE` and `len(...) <= 6`.
- `test_one_verified_board_is_repaired`:
  - company `"Acme Robotics"`, dead `("lever", "acme-old")`;
  - `api.ashbyhq.com/posting-api/job-board/acmerobotics` answers 200, and `https://jobs.ashbyhq.com/acmerobotics` answers 200 with `"<title>Acme Robotics Jobs</title>"`;
  - → `Resolution("repaired", "ashby", "acmerobotics", "https://jobs.ashbyhq.com/acmerobotics", "Acme Robotics", requests=<len(calls)>)`;
  - `https://api.lever.co/v0/postings/acme-old` was never requested.
- `test_live_board_with_another_name_is_unverified`: company `"Acme"`; Greenhouse `acme` is live with name `"Acme Bank"` → `"unverified"`.
- `test_two_verified_boards_are_ambiguous`: Greenhouse and Lever `acme` are both live and both named `"Acme"`.
- `test_every_request_failing_is_unreachable`: every URL raises `requests.ConnectionError` → `"unreachable"`, `requests > 0`.
- `test_no_live_candidate_is_none_found`: everything 404 → `"none_found"`.
- `test_failed_name_request_never_switches` (Review Focus 3): A is live and verified; B is live but its name URL answers 503 → `"unreachable"`.
- `test_excluded_target_is_never_probed`: the Ashby `acme` and Greenhouse `acme-robotics` boards both verify; `exclude={("ashby", "acme")}` → no GET goes to either Ashby `acme` URL, and the outcome is `repaired` to Greenhouse `acme-robotics` (not `ambiguous`).
- `test_slug_only_verifies_against_the_slug_and_probes_only_slug_forms`: company `None`, dead `("greenhouse", "acme-robotics")`.
  - Every liveness URL requested holds `acme-robotics` or `acmerobotics`.
  - Lever `acmerobotics` is live with title `"Acme Robotics"` → `repaired`, `name == "Acme Robotics"`.
- `test_ashby_404_page_titled_jobs_never_verifies`: the Ashby API answers 200 and the page answers 404 with `"<title>Jobs</title>"` → `"unverified"`.
- `test_unsafe_provider_name_never_verifies` (Review Focus 4), parametrized over these Lever titles: `"Acme\n# Robotics"`, `"Acme &#35; Robotics"` and `"Acme Robotics " + "x" * 60` → `"unverified"`.
- `test_requests_are_bounded_and_use_the_probe_headers`:
  - six candidates → at most 18 liveness calls;
  - every call has `headers["User-Agent"] == feed_probe._UA` and `timeout == 8.0`;
  - liveness calls have `stream=True`.
- `test_board_resolve_event_has_no_company_or_error_keys`: company `"Example Corp Robotics"`, dead slug `"widgetco"`.
  - Exactly one `board_resolve` line in the log, with keys `{"ts", "event", "kind", "slug", "outcome", "requests", "mode"}`.
  - `"Example Corp" not in line`, `"error" not in event["event"]`, and no `error`, `exception` or `failed` key.
- `test_resolve_never_raises`: `requests.get` raises `ValueError` → outcome `"unreachable"`, and one `board_resolve` event is logged.

- [ ] **Step 2: Run them to see them fail**

Run: `uv run pytest tests/test_board_resolver.py -q`
Expected: `ModuleNotFoundError: findajob.fetchers.board_resolver`.

- [ ] **Step 3: Implement `board_resolver.py`** following the rules above.

- [ ] **Step 4: Run them to see them pass**

Run: `uv run pytest tests/test_board_resolver.py tests/test_feed_probe.py -q`
Expected: all pass.

- [ ] **Step 5: Commit**

```bash
git add src/findajob/fetchers/board_resolver.py tests/test_board_resolver.py
git commit -m "feat(fetchers): board_resolver finds a dead board's one verified new address (#1473)"
```
End with the trailers.

---

### Task 4: `board_repair.repair_dead_boards`, the triage step

**Files:**
- Create: `src/findajob/fetchers/board_repair.py`, `tests/test_board_repair.py`
- Modify: `src/findajob/metrics/config_changes.py` (`record_lever`: keyword-only `diff_summary`), and the existing `record_lever` tests (grep `tests/` for `record_lever`)

**Interfaces:**
- Consumes:
  - from Task 1: `store.record_dead`, `prune`, `pick_to_resolve`, `set_resolved`, `touch_resolved`, `mark_repaired`, `store_now`;
  - from Task 2: `events_since`, `run_outcomes`, `parse_feed_lines`, `first_lines`, `listed_addresses`, `feed_urls_path`, `feed_urls_lock`, `BoardRef`;
  - from Task 3: `resolve`, `Resolution`;
  - `record_lever(conn, "feed_urls", changed_by=..., change_summary=..., base=..., diff_summary=...)`. This task adds the keyword-only `diff_summary: str | None = None` to `findajob.metrics.config_changes.record_lever`, written to the existing, so far unused, `config_changes.diff_summary` column. Callers that leave it out are unchanged.
- Produces, in `findajob.fetchers.board_repair`:
  - `MAX_RESOLVES_PER_RUN: Final = 5`, `REPAIRED_BY: Final = "board_repair"`
  - `repair_dead_boards(conn: sqlite3.Connection, run_started_at: str, *, base: Path | None = None, resolver: Callable[..., Resolution] = resolve, log_path: str | None = None) -> list[tuple[str, str]]`. Returns the `(old_address, new_url)` pairs written. Never raises. The resolver is called as `resolver(company, kind, slug, exclude=...)`.
  - `undone_targets(conn: sqlite3.Connection, address: str) -> frozenset[tuple[str, str]]`: the `(kind, slug)` of every earlier repair *from* `address`. It reads `config_changes` rows with `lever='feed_urls' AND changed_by='board_repair'` and `json.loads(diff_summary)` == `{"old": address, "new": <url>}`, and maps `<url>` to a board with Task 2's parser. A row whose `diff_summary` is missing or is not that JSON is skipped. The summary text is never parsed. (Foreman ruling U1, 2026-12-09: the dead address is listed again, so the operator put the old line back; findajob never repeats that repair.)

**Flow** (spec §3). Each failure logs `board_repair_failed(phase=…, error_type=…, error=str(exc)[:500])` and the step goes on or returns:
1. `events_since(run_started_at, log_path)` → `run_outcomes`. Phase `read_log`.
2. Read `feed_urls_path(base)`. A missing file means `lines = []`; an `OSError` or `UnicodeDecodeError` returns with phase `read_feeds`.
3. `record_dead` for each dead board that has a first line. Then `prune(answered=<addresses of answered boards' first lines>, listed=listed_addresses(lines))`. Phase `update`.
4. `pick_to_resolve(conn, 5)`. For each row, find its `FeedLine` by address; skip the row if it has none. `res = resolver(row.company, board.kind, board.slug, exclude=undone_targets(conn, row.address))`; an exception logs phase `resolve` and the loop moves on. If the outcome is not `repaired`, call `set_resolved(outcome)`.
5. For `repaired`, take `feed_urls_lock(path)` (phase `lock`). Re-read the file with `splitlines(keepends=True)`. If no line with this URL part still maps to the dead board, call `touch_resolved` and continue. Otherwise:
   - replace the first such line with `f"{res.url}  # {comment}"` plus that line's own ending. `comment` is the old comment text when non-empty, else `res.name`;
   - drop that line instead when `BoardRef(res.kind, res.slug)` is already on another line;
   - drop every later line mapping to the dead board;
   - write `path.with_suffix(".txt.repair.tmp")`, `shutil.copymode`, `os.replace`; on `OSError`, unlink the temp file and log phase `write`.
6. After a write, outside the lock:
   - `record_lever(conn, "feed_urls", changed_by=REPAIRED_BY, change_summary=f"Moved {company}'s job board from {old} to {new}", base=path.parent.parent, diff_summary=json.dumps({"old": old, "new": new}))` (phase `record`);
   - `log_event("board_repaired", old=…, new=…, company=…)`;
   - `mark_repaired(conn, address, res.url, company, now)`.
   - Here `company = row.company or res.name`.

- [ ] **Step 1: Write the failing tests**

The `stack` fixture:
- base `tmp_path / "base"` with a `config/` folder; `feed = base/config/feed_urls.txt`;
- `init_test_db(tmp_path / "pipeline.db")`, with `conn` opened with `check_same_thread=False`;
- `audit.LOG_PATH` patched to `tmp_path / "pipeline.jsonl"`;
- `RUN_START = "2026-12-09T00:00:00+00:00"`;
- `_log_run(*events)` writes the events with `ts` after `RUN_START`;
- `_resolver(results)` returns a fake that records `(company, kind, slug)` and returns `results[slug]`, defaulting to `Resolution("none_found")`.

Tests:
- `test_auto_repair_rewrites_one_line_and_records_it`:
  - feed is `"# Boards\nhttps://boards.greenhouse.io/widgetco  # Widget Co\nhttps://jobs.lever.co/acme  # Acme\n"`, mode `0o640`; a `lever_fetch_skip` 404 for `acme`; the resolver gives `repaired ashby acme "https://jobs.ashbyhq.com/acme" "Acme"`.
  - The return value is `[("https://jobs.lever.co/acme", "https://jobs.ashbyhq.com/acme")]`.
  - The file is `"# Boards\nhttps://boards.greenhouse.io/widgetco  # Widget Co\nhttps://jobs.ashbyhq.com/acme  # Acme\n"`, with mode `0o640`.
  - One `config_changes` row: `('feed_urls', 'board_repair', "Moved Acme's job board from https://jobs.lever.co/acme to https://jobs.ashbyhq.com/acme")`.
  - One `board_repaired` event `{old, new, company: "Acme"}`.
  - The row has `repaired_to == "https://jobs.ashbyhq.com/acme"`, `company == "Acme"`, and `repaired_at` set.
- `test_uncommented_line_gets_the_provider_name`:
  - feed `"https://boards.greenhouse.io/acme\n"`; the resolver is called with `(None, "greenhouse", "acme")` and gives a Lever repair named `"Acme Robotics"`;
  - → the line is `"https://jobs.lever.co/acme  # Acme Robotics\n"` and the row's company is `"Acme Robotics"`.
- `test_junk_comment_is_kept_but_the_row_uses_the_provider_name`: comment `"see https://example.com for details"` → the rewritten line keeps that comment, and the row's company is the provider name.
- `test_line_edited_during_resolve_is_not_overwritten`: the fake resolver rewrites the file to `"https://jobs.lever.co/acme-new  # Acme\n"` before it returns `repaired`.
  - The file is unchanged after that edit; there are no `config_changes` rows and no `board_repaired` event.
  - The row has `repaired_to is None` and `last_resolve_at` set.
- `test_target_already_listed_drops_the_dead_line`: feed `"https://jobs.lever.co/acme  # Acme\nhttps://jobs.ashbyhq.com/acme  # Acme\n"` with an Ashby `acme` repair → file `"https://jobs.ashbyhq.com/acme  # Acme\n"`.
- `test_later_duplicate_dead_lines_are_dropped`: feed `"https://boards.greenhouse.io/acme  # Acme\nhttps://job-boards.greenhouse.io/acme\n"` → only the rewritten first line is left.
- `test_cap_of_five_with_six_dead_boards`: six Lever 404s → the resolver is called 5 times. The sixth row has `last_resolve_at is None` and `resolve_outcome is None`.
- `test_workday_and_gem_are_never_resolved`: a Workday 404 and `gem_board_not_found` → both rows are `unsupported`, and the resolver is never called.
- `test_404_then_answer_in_the_same_run_clears_the_row`: a row already exists, then `lever_fetch_skip` 404 and then `lever_fetch` for the same slug → the row is gone and the resolver was not called.
- `test_removed_line_clears_the_row_but_a_waiting_repair_stays`.
- `test_failed_outcome_is_stored`: `none_found` → `resolve_outcome == "none_found"`, `last_resolve_at` set.
- `test_line_endings_and_mode_kept` (Review Focus 2): feed `"# B\r\n\r\nhttps://jobs.lever.co/acme  # Acme\r\nhttps://boards.greenhouse.io/widgetco"` (CRLF, no final newline), mode `0o600`. The only change is that line becoming `"https://jobs.ashbyhq.com/acme  # Acme\r\n"`; the last line still has no newline; the mode is `0o600`.
- `test_missing_feed_file_and_log_do_not_raise` (Review Focus 5): no feed and no log, plus one existing unrepaired row → `[]`, the row is deleted, and there is no `board_repair_failed`.
- `test_failed_write_keeps_the_file_and_logs`: patch `board_repair.os.replace` to raise `OSError` → the file is byte-identical; one `board_repair_failed` with `phase == "write"` and an `error` key; `repaired_to is None`.
- `test_a_raising_resolver_is_logged_and_the_rest_go_on`: two dead boards, the first resolver call raises → one `board_repair_failed` with phase `resolve`, and the second board is still resolved.
- `test_repair_waits_for_a_save_holding_the_lock`: the threading pattern from `test_retired_source_warning.py:276`. While the test holds `feed_urls_lock(feed)`, the worker is alive after 0.3 s; the test writes the "page save" content; after release, the repair applies to the saved content.
- `test_undone_repair_is_not_repeated` (U1): a `board_repair` row already records `{"old": "https://jobs.lever.co/acme", "new": "https://jobs.ashbyhq.com/acme"}`, and the Lever line is listed and dead again → the resolver gets `exclude == frozenset({("ashby", "acme")})`. Its `none_found` is stored, and the file is unchanged.
- `test_repair_diff_summary_format_is_locked`: after a repair, the row's `diff_summary` is exactly `'{"old": "https://jobs.lever.co/acme", "new": "https://jobs.ashbyhq.com/acme"}'`, and `undone_targets` reads it back as `{("ashby", "acme")}`. A row with `diff_summary` NULL or `"not json"` is skipped without raising.
- `test_record_lever_without_diff_summary_is_unchanged` (in the existing `record_lever` test file): the old call shape still writes `diff_summary` NULL.
- `test_board_repaired_event_is_not_a_health_check_error`: no `error`, `exception` or `failed` keys, and `"error" not in` the name.

- [ ] **Step 2: Run them to see them fail**

Run: `uv run pytest tests/test_board_repair.py -q`
Expected: `ModuleNotFoundError: findajob.fetchers.board_repair`.

- [ ] **Step 3: Implement `board_repair.py`** following the flow above. The lock and write block copies `registry.replace_retired_sources` L367-415.

- [ ] **Step 4: Run them to see them pass**

Run: `uv run pytest tests/test_board_repair.py tests/test_board_health.py tests/test_dead_boards_store.py -q`
Expected: all pass.

- [ ] **Step 5: Commit**

```bash
git add src/findajob/fetchers/board_repair.py tests/test_board_repair.py src/findajob/metrics/config_changes.py <the record_lever test file>
git commit -m "feat(triage): repair_dead_boards switches a dead board line to its verified new address (#1473)"
```
End with the trailers.

---

### Task 5: Wiring: the triage hook, and the lock in the `/config/` save and the injector

**Files:**
- Modify: `src/findajob/triage/orchestrator.py` (import near L42; capture before `log_event("pipeline_started")` at L235; the hook after the drift scan at L377-380)
- Modify: `src/findajob/web/routes/config.py` (`config_save`, L89-110)
- Modify: `src/findajob/onboarding/injector.py` (import at L32; commit at L524)
- Create: `tests/test_triage_board_repair_hook.py`
- Modify: `tests/test_web_config_editor.py`, `tests/test_onboarding_picker_emission.py`

**Interfaces:**
- Consumes: `repair_dead_boards` (Task 4), `feed_urls_lock` (Task 2), `resolve_editable` (already used by `config.py`).
- Produces: orchestrator module attributes `repair_dead_boards` (patchable) and `run_started_at`; module-level `feed_urls_lock` names in `findajob.web.routes.config` and `findajob.onboarding.injector` (patchable).

**Decisions:**
- **Hook placement.** The hook goes **after** `detect_and_record(..., "pre-triage drift scan")`. That way a manual edit made before the run is recorded as `manual` first, and the repair's `record_lever` records only its own change.
- **Hook code:** `if not offline:` call `repair_dead_boards(conn, run_started_at, base=Path(BASE))` inside `try/except Exception`, logging `board_repair_failed(phase="run", error_type=..., error=str(exc)[:500])`.
- **`/config/` save.** Take the lock only when `resolved == resolve_editable("config/feed_urls.txt", base_root)`. Use `contextlib.ExitStack`. An `OSError` while taking the lock means the save goes ahead unlocked, as before the lock existed. Nothing is logged, because no new event names are allowed.
- **Injector.** The commit loop becomes `with active_sources_lock(...), feed_urls_lock(base_root / "config" / "feed_urls.txt"):`. That order is fixed. Triage never holds both locks, so this cannot deadlock.

- [ ] **Step 1: Write the failing tests**

`tests/test_triage_board_repair_hook.py` reuses `_Harness` from `tests/test_triage_free_mode.py` and `_zero_fetch` from `tests/test_triage_zero_fetch.py`. A recorder patched as `orchestrator.repair_dead_boards` appends `("repair", run_started_at, base)` to `h.events`.
- `test_repair_runs_once_after_the_fetch_with_the_run_start`:
  - the event names in order have `"jobs_fetched"` < `"repair"` < `"scoring_started"`;
  - `datetime.fromisoformat(run_started_at).tzinfo is not None`;
  - `base == tmp_path`.
- `test_offline_run_skips_repair`: `_zero_fetch(h, monkeypatch, probe="000")` → the recorder was never called.
- `test_a_raising_repair_does_not_stop_triage`: the recorder raises `RuntimeError("boom")` → `h.event("board_repair_failed") == [{"phase": "run", "error_type": "RuntimeError", "error": "boom"}]`, and the jobs are scored (no stage left `enriched`).

In `tests/test_web_config_editor.py`, patch `findajob.web.routes.config.feed_urls_lock` with a recording context manager (the `_lock` pattern from `test_onboarding_picker_emission.py:261-266`):
- `test_feed_urls_save_holds_the_feed_urls_lock`: a POST of `config/feed_urls.txt` with `content="https://jobs.lever.co/acme  # Acme\n"` → `seen == ["lock feed_urls.txt", "unlock, file='https://jobs.lever.co/acme  # Acme\\n'"]`.
- `test_other_files_do_not_take_the_feed_urls_lock`: a POST of `config/jsearch_queries.txt` → `seen == []`.
- `test_a_lock_failure_still_saves`: the patched lock raises `OSError` on enter → 200, and the file holds the new content.

In `tests/test_onboarding_picker_emission.py`:
- `test_inject_commits_feed_urls_under_its_lock`: the emission is `_emission_with_no_source()` plus `"\n<<<FILE: feed-urls.txt>>>\nhttps://jobs.lever.co/acme  # Acme\n<<<END FILE: feed-urls.txt>>>\n"`, with `inj.feed_urls_lock` patched → `seen[0] == "lock feed_urls.txt"`, and `seen[1]` holds `jobs.lever.co/acme`.

- [ ] **Step 2: Run them to see them fail**

Run: `uv run pytest tests/test_triage_board_repair_hook.py tests/test_web_config_editor.py tests/test_onboarding_picker_emission.py -q`
Expected: the new tests fail (`AttributeError: ... has no attribute 'repair_dead_boards'` / `'feed_urls_lock'`). The existing tests pass.

- [ ] **Step 3: Implement the three edits** as described under Decisions.

- [ ] **Step 4: Run them, plus the triage harness files, to see them pass**

Run: `uv run pytest tests/test_triage_board_repair_hook.py tests/test_web_config_editor.py tests/test_onboarding_picker_emission.py tests/test_triage_free_mode.py tests/test_triage_zero_fetch.py tests/test_triage_linkedin_company_waits.py tests/test_triage_adapter_isolation.py tests/test_triage_shadow_pass.py -q`
Expected: all pass.

- [ ] **Step 5: Commit**

```bash
git add src/findajob/triage/orchestrator.py src/findajob/web/routes/config.py src/findajob/onboarding/injector.py tests/test_triage_board_repair_hook.py tests/test_web_config_editor.py tests/test_onboarding_picker_emission.py
git commit -m "feat(triage): run board repair after the fetch; editor and onboarding take the feed_urls lock (#1473)"
```
End with the trailers.

---

### Task 6: Health check: NOTE and WARN once, drop the daily line

**Files:**
- Modify: `src/findajob/notifications/health_check.py`. Delete `_dead_slug_warning` (L193-203) and the L487-496 section. Add the new section after `conn = db_connect()` (L546). Change the final `send` (L675).
- Create: `tests/test_health_check_dead_boards.py`
- Delete: `git rm tests/test_health_check_dead_slugs.py` (only `TestDeadSlugWarning` was left in it)

**Interfaces:**
- Consumes: `dead_boards_store.all_rows`, `mark_alerted`, `delete_repaired`, `store_now`, `ALERTABLE_OUTCOMES`, `DeadBoard`; `board_health.listed_addresses`.
- Produces: `_dead_board_lines(rows: list[DeadBoard], listed: set[str]) -> tuple[list[str], list[tuple[str, str]], list[str]]`, returning `(lines, repaired_pairs_to_delete, addresses_to_mark_alerted)`.
  - It emits a NOTE for every row with `repaired_to` set, listed or not.
  - It emits a WARN for each row with `repaired_to is None`, `alerted_at is None`, `resolve_outcome in ALERTABLE_OUTCOMES` and `address in listed`. The named or unnamed form depends on `company`.
  - NOTEs come first, then WARNs, each in address order. The copy is verbatim from Global Constraints.

**Connection lifecycle (pinned):**
- After `conn = db_connect()`, the section reads the rows with that `conn`. It reads `listed` from `os.path.join(BASE, "config", "feed_urls.txt")`; a missing file gives an empty set.
- It catches `(sqlite3.Error, OSError, UnicodeDecodeError)` and skips silently, as the `/proc/meminfo` section does. It adds no copy and no event, so the existing harness DBs without the table keep working.
- `row_id = send(...)` at the end. When `row_id is not None` and there is something to mark, open a **new** `db_connect()`, run `delete_repaired` and `mark_alerted(…, store_now())`, and close it. Catch `sqlite3.Error` there too.
- A stack whose only issue is a board that has already been alerted has `issues == []` and sends nothing (the existing early return).

- [ ] **Step 1: Write the failing tests**

`tests/test_health_check_dead_boards.py`:
- Unit tests of `_dead_board_lines`:
  - `test_repaired_row_gives_the_approved_note`: row `address="https://jobs.lever.co/acme"`, `repaired_to="https://jobs.ashbyhq.com/acme"`, `company="Acme"` → lines equal exactly `["NOTE: findajob moved Acme's job board to its new address, https://jobs.ashbyhq.com/acme (it was https://jobs.lever.co/acme). To undo it, put the old line back in config/feed_urls.txt."]`, and the pairs are `[(address, repaired_to)]`.
  - `test_unrepairable_named_row_gives_the_approved_warn` → `["WARN: Acme's job board at https://jobs.lever.co/acme was not found, and findajob couldn't find a new address for it, so no jobs from Acme come in. Correct or remove the line in config/feed_urls.txt."]`.
  - `test_unrepairable_unnamed_row_gives_the_approved_variant` (`address="https://boards.greenhouse.io/acme"`, `company=None`) → `["WARN: The job board at https://boards.greenhouse.io/acme was not found, and findajob couldn't find a new address for it, so no jobs from it come in. Correct or remove the line in config/feed_urls.txt."]`.
  - `test_each_alertable_outcome_warns`, parametrized over `none_found`, `unverified`, `ambiguous` and `unsupported`.
  - `test_unreachable_waiting_alerted_and_unlisted_rows_say_nothing`: outcomes `unreachable`, `None`, an already-alerted row and an unlisted row → `([], [], [])`.
  - `test_old_daily_line_is_gone`: `not hasattr(health_check, "_dead_slug_warning")` and `not hasattr(health_check, "_detect_dead_slugs")`.
- End-to-end tests with a file DB from `init_test_db`:
  - `health_check.db_connect` is patched to open a new `sqlite3.Row` connection each call;
  - `BASE` is `tmp_path` with `companies/` and `config/feed_urls.txt`;
  - `registry._active_sources_path` points at tmp;
  - `recent_log_events` returns `[]`;
  - the fake `send` records the body and returns `7`, or `None` when the test sets that.
- The end-to-end tests:
  - `test_unrepairable_board_alerts_once_and_not_the_next_day`: run 1 has the WARN in the body and `alerted_at` set; run 2's body (if one is sent) lacks the WARN.
  - `test_board_that_answers_then_dies_again_alerts_once_more`:
    - after the alert, `repair_dead_boards` with an answered event (fake resolver) leaves no row;
    - a later run with a 404 and a fake `none_found` resolver gives a fresh row;
    - the health check WARNs again.
  - `test_note_is_sent_once_and_its_row_deleted`: run 1 has the NOTE and the row is gone; run 2 has no NOTE.
  - `test_send_returning_none_changes_nothing`: `alerted_at` stays `None` and the repaired row stays.
  - `test_waiting_behind_the_cap_or_unreachable_is_not_alerted`.
  - `test_missing_table_or_feed_file_does_not_stop_the_health_check` (Review Focus 5): use the in-memory harness from `tests/test_health_check_triage_timeout.py::_run_health_check` (no `dead_boards` table) with a `pipeline_terminated` event → the body still holds `"ERROR: triage was terminated"`.

- [ ] **Step 2: Run them to see them fail**

Run: `uv run pytest tests/test_health_check_dead_boards.py -q`
Expected: `ImportError: cannot import name '_dead_board_lines'`.

- [ ] **Step 3: Implement** the section, the post-send marks, the deletions, and `git rm tests/test_health_check_dead_slugs.py`.

- [ ] **Step 4: Run the new tests and every `cmd_health_check` harness file**

Run: `uv run pytest tests/test_health_check_dead_boards.py tests/test_health_check_triage_timeout.py tests/test_health_check_skipped_sources.py tests/test_notify_health_split.py tests/test_speculative_folder_protection.py tests/test_notify_archived.py tests/test_prep_folder_stale_prefix.py tests/test_board_health.py -q`
Expected: all pass.

- [ ] **Step 5: Commit**

```bash
git add src/findajob/notifications/health_check.py tests/test_health_check_dead_boards.py tests/test_health_check_dead_slugs.py
git commit -m "feat(health): tell the operator once about a repaired or unrepairable board (#1473)"
```
The body says the daily "N job boards not found" line is gone. End with the trailers.

---

### Task 7: Settings → Feed URLs user line, docs, CHANGELOG, spec decisions

**Files:**
- Modify: `src/findajob/web/routes/settings_feed_urls.py` (also its module docstring, L1-12), `src/findajob/web/templates/settings/feed_urls.html`, `tests/test_routes_settings_feed_urls.py`
- Modify docs (see Documentation Impact): `docs/operations/config-reference.md`, `docs/architecture/scripts.md`, `docs/architecture/data-ownership.md`, `docs/architecture.md`, `docs/architecture/file-map.md`, `docs/architecture/web-frontend.md`, `docs/architecture/board-lifecycle.md`, `docs/troubleshooting.md`, `src/findajob/fetchers/feed_probe.py` (module docstring L9-12), `CHANGELOG.md`, `docs/superpowers/specs/2026-12-09-1473-dead-board-repair.md`

**Interfaces:**
- Consumes: `dead_boards_store.all_rows`, `board_health.listed_addresses`, `findajob.db.connect(db_path, ro=True, timeout=5)`.
- Produces:
  - `_down_companies(request: Request, lines: list[str]) -> list[str]`: the companies of rows with `repaired_to is None`, a non-empty `company` and `address in listed_addresses(lines)`, deduped in order. Returns `[]` on `sqlite3.Error`, as `_swap_notices` does.
  - The template context gains `down_companies`.
- **Template:** the approved sentence is template text and only `{{ name }}` is interpolated, so Jinja's autoescape cannot turn `'` into `&#39;`. Place it above the `<ul>`:

```jinja
{% if down_companies %}
<div class="mb-4 space-y-1" data-testid="board-down-notice">
  {% for name in down_companies %}
  <p class="text-sm text-amber-800">findajob can't reach {{ name }}'s job board right now, so jobs from {{ name }} may not show up for a while.</p>
  {% endfor %}
</div>
{% endif %}
```

- [ ] **Step 1: Write the failing route tests** (they reuse the `client` and `feed_urls_path` fixtures; rows are inserted with `dead_boards_store.record_dead` on `tmp_path / "pipeline.db"`)
  - `test_down_board_shows_the_user_line`: feed `"https://jobs.lever.co/acme  # Acme\n"`, row company `"Acme"` → `"findajob can't reach Acme's job board right now, so jobs from Acme may not show up for a while." in resp.text` and `'data-testid="board-down-notice"' in resp.text`.
  - `test_repaired_unnamed_and_unlisted_rows_show_nothing`: a repaired row, a `company=None` row and an unlisted row → `"can't reach" not in resp.text`.
  - `test_database_trouble_shows_the_page_without_a_line` (Review Focus 5): patch `dead_boards_store.all_rows` to raise `sqlite3.OperationalError` → 200 and no line.

- [ ] **Step 2: Run them to see them fail**

Run: `uv run pytest tests/test_routes_settings_feed_urls.py -q`
Expected: the 3 new tests fail; the existing ones pass.

- [ ] **Step 3: Implement the route and template changes.**

- [ ] **Step 4: Run them to see them pass**

Run: `uv run pytest tests/test_routes_settings_feed_urls.py tests/test_web_htmx_guard.py -q`
Expected: all pass. No new unsafe route, so `PLAIN_FORM_ROUTES` is unchanged.

- [ ] **Step 5: Docs and CHANGELOG** (the edits listed in Documentation Impact). Under `## [Unreleased]` add `### Changed`:
`- **findajob now repairs a company job board that stops answering when it can find the board's one new address, and tells whoever runs findajob once about a board it can't repair, instead of listing every dead board in the health check every day.** Settings → Feed URLs shows one plain line for a board that is down. (#1473)`

- [ ] **Step 6: Record the spec decisions.** Append `## Decisions made during implementation` to the spec, one line each:
  - the Workday "answered" rule;
  - answered anywhere in the run wins;
  - a live candidate with an unknown name means `unreachable`;
  - provider-name sanitization;
  - `prune` never deletes a repaired row;
  - the hook runs after the drift scan;
  - the health-check section skips silently on database or file errors;
  - a `/config/` lock failure saves unlocked without an event.

- [ ] **Step 7: Commit**

```bash
git add src/findajob/web/routes/settings_feed_urls.py src/findajob/web/templates/settings/feed_urls.html tests/test_routes_settings_feed_urls.py src/findajob/fetchers/feed_probe.py docs/operations/config-reference.md docs/architecture/scripts.md docs/architecture/data-ownership.md docs/architecture.md docs/architecture/file-map.md docs/architecture/web-frontend.md docs/architecture/board-lifecycle.md docs/troubleshooting.md CHANGELOG.md docs/superpowers/specs/2026-12-09-1473-dead-board-repair.md
git commit -m "feat(settings): Feed URLs shows a plain line for a down board; docs for board repair (#1473)"
```
End with the trailers.

---

## Documentation Impact

| Surface | Change |
|---|---|
| `docs/operations/config-reference.md` § `config/feed_urls.txt` | findajob may rewrite a dead Greenhouse, Lever or Ashby line by itself (one verified new address), keeping the comment. A `config_changes` row with `changed_by='board_repair'` records it. To undo, put the old line back. |
| `docs/architecture/scripts.md` § `triage.py` | The repair step runs after the fetch and the drift scan, not when offline, up to 5 boards. Add `board_resolve`, `board_repaired` and `board_repair_failed` to the key events. |
| `docs/architecture/data-ownership.md` | Add a `dead_boards` row: pipeline-generated, backed up with `pipeline.db`, safe to lose (the next triage rebuilds it; a lost row can re-alert once). |
| `docs/architecture.md` (~L391 table list) | Add a `dead_boards` row. |
| `docs/architecture/file-map.md` | Add `board_health.py`, `board_resolver.py` (notes that #1139 reuses it), `board_repair.py`, `dead_boards_store.py`, the 0027 note on the migrations line, and the new test files. Remove `test_health_check_dead_slugs.py` if it is listed. Update the `feed_probe.py` line's "#983/#1458 … separate path" clause. |
| `docs/architecture/board-lifecycle.md` L217 | Replace "job boards not found in the last search …" with the once-only repaired NOTE and the not-repairable WARN read from `dead_boards`. |
| `docs/architecture/web-frontend.md` (`/settings/feed-urls/` entry) | The page shows one plain line per down board that has a stated company and is unrepaired and still listed. No button. |
| `docs/troubleshooting.md` L64 and L172 | Replace the old WARN text and row with the NOTE and WARN behaviour and the approved wording. |
| `src/findajob/fetchers/feed_probe.py`, `src/findajob/web/routes/settings_feed_urls.py` docstrings | Point at `board_health` / `board_repair` instead of "the health check reads logged fetch outcomes". |
| `CHANGELOG.md` `[Unreleased]` | `### Migration required` (0027) and `### Changed` entries (Tasks 1 and 7). |
| Spec | Append "Decisions made during implementation" (Task 7 Step 6). |
| `README.md`, `docs/getting-started/*`, `AGENTS.md` | None. No install, quick-start or agent-rule change. |
| #1139 | When #1139 is planned, it cites `findajob.fetchers.board_resolver.resolve`. Nothing to edit here. |

## Verification gate (before the PR opens)

1. Run: `uv run pytest tests/test_migration_0027_dead_boards.py tests/test_dead_boards_store.py tests/test_board_health.py tests/test_board_resolver.py tests/test_board_repair.py tests/test_triage_board_repair_hook.py tests/test_health_check_dead_boards.py tests/test_routes_settings_feed_urls.py tests/test_web_config_editor.py tests/test_onboarding_picker_emission.py tests/test_migrations_append_only.py tests/test_schema_baseline_fresh.py tests/test_db_migrate.py tests/test_onboarding_restore.py -q`. Expected: all pass. Do not run the full suite locally.
2. `uv run ruff check src/ scripts/ tests/` and `uv run ruff format --check src/ scripts/ tests/`: clean. `uv run mypy src/findajob/`: `Success`.
3. Run: `uv run python -c "from findajob.fetchers.board_resolver import candidates; print(candidates('Acme Robotics, Inc.', 'acme-old'))"`. Expected: `['acme-old', 'acmerobotics', 'acme-robotics']`.
4. Run: `git grep -n "_detect_dead_slugs\|_dead_slug_warning\|not found in the last search" -- src docs tests`. Expected: no output. The plan and spec under `docs/superpowers/` may still mention them; check that any hit is only there.
5. Open the PR with the `migration-required` label. CI's serial suite is the gate.

## Self-review

**Spec coverage map:**

| Spec section | Task |
|---|---|
| §1 Shared detection (rule moved, Workday `site`, answered, first line, company) | 2 |
| §2 Resolver (candidates, probes, identity, slug-only, outcomes, event) | 3 |
| §3 Steps 1-4 (events since the run start, table upkeep, cap of 5, unsupported, locked rewrite, duplicates, `record_lever`, `board_repaired`) | 4 |
| §3 Step 5 (editor and injector lock), hook not offline, fail-soft | 5 |
| §4 Migration and README checklist | 1 |
| §5 NOTE, WARN (named and unnamed), `unreachable` not alerted, marks after `send()` returns a row id, old line removed | 6 |
| §6 User line (named, unrepaired, listed only) | 7 |
| Constraints (public GETs only, bounded cost, never raise, no instance detail) | Global Constraints and Tasks 3, 4 and 6 |
| Testing (acceptance), every bullet | 3, 4, 6, 7 |
| Documentation impact | Task 7 and the section above |

- **Placeholder scan:** no TBD or TODO. Every test has a name and assertions, and every exact string comes from the spec.
- **Type consistency:**
  - `BoardRef`, `FeedLine`, `Resolution`, `DeadBoard` and the store function names are the same in every Interfaces block.
  - `resolve(company, dead_kind, dead_slug)` matches the spec signature.
  - `repair_dead_boards(conn, run_started_at, *, base, resolver, log_path)` is the same in Tasks 4, 5 and 6.
- **Requirements with no task:** none.
- **Undo gap, resolved (foreman ruling U1, 2026-12-09):** findajob never repeats a repair that the operator undid. The repair row stores `{"old", "new"}` as JSON in the existing `config_changes.diff_summary` column. `undone_targets` reads that JSON, and the summary text is never parsed. The resolver's `exclude` keeps those targets out of the "exactly one" count. The approved NOTE and WARN (b) keep their exact words, and the user sees nothing new. Task 3 and Task 4 hold the tests.

### Critical Files for Implementation
- `src/findajob/notifications/health_check.py`
- `src/findajob/fetchers/adapters/registry.py` (`active_sources_lock`, `replace_retired_sources`: the precedent)
- `src/findajob/fetchers/feed_probe.py`
- `src/findajob/triage/orchestrator.py`
- `src/findajob/fetchers/adapters/workday_cxs.py` (event order behind Review Focus 1)
