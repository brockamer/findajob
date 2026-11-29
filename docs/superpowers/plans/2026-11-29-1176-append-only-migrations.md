# Plan: #1176 — Make the migrations append-only in practice

> **Review amendments (one Fable design review, 2026-11-29; verdict: ship with changes).** These override the task text below where they conflict.
>
> 1. **Operator step 6:** never run `sqlite3` on the live DB as root. A `-readonly` open of a WAL DB with no other connection creates `-shm`/`-wal` sidecars, and root-owned ones block the app's writes. Read `schema_version` on a fresh backup copy, or `docker compose exec -u <puid>:<pgid>`.
> 2. **Task 1:** no strict-xfail scaffolding. Many parameters already pass today, and strict mode would report them as failures. Each rebuild task adds its own table's convergence, row and sequence tests, written first so they fail first.
> 3. **Shapes:** keep only `fresh`, `pre_m5_stamped_1`, `v13_live_after_hooks` and the existing v0.10 legacy test. The rebuild does not depend on the old CHECK list, and in-app backups (2026-05-24) postdate the `needs_info` tighten (05-20).
> 4. **The `needs_info` guard** is one direct function call before 0014, not a `_PRE_APPLY_CHECKS` registry. Its message must suit both boot and restore.
> 5. **Task 7 (`schema_diff.py`, introspect move) is dropped.** It goes to the follow-up issue on drift in other tables. The operator dry-run checks row counts and version 17 instead, and the CHANGELOG text drops the `schema_diff.py` mention.
> 6. **The runner reads `PRAGMA foreign_keys` back** after setting it OFF, and raises if it is not 0. The PRAGMA is silently ignored inside an open transaction.
> 7. **Hash pin:** add `src/findajob/migrations/*.sql -text` to `.gitattributes`. The README and the pin-failure message describe the comment-only-edit procedure: update the pin in the same commit and prove `sqlite_master` is unchanged (precedent `3baa282`).
> 8. **Inventory corrections:** `ca64cb5` also edited 0001 (`not_selected`), so 0001 has four DDL edits and five revisions. `3baa282` edited comments in 0003 and 0011. Correct the Goal and the 0001 header note.
> 9. **Operator section:** the tarball path is `state/data/pipeline.db`. `restart: unless-stopped` means a failed migration loops, and `init_db` stdout goes to `/dev/null`, so only errors show. Add a preflight query for leftover tables (`jobs_new`, `_jobs_pre_%`, …), triggers and views.
> 10. **Docs:** add one line to `AGENTS.md` pointing at `src/findajob/migrations/README.md`.
> 11. **Dropping `company_signal`/`feedback_version`** reverses #560 (today's hooks already drop them on any rebuild). It is an irreversible deletion, so it is recorded as an operator ruling in #1176 `## Decisions` before Task 2 runs.
> 12. **Order and numbering (foreman, 2026-11-29).** Ruling 11 is pending, so `jobs` goes LAST. The numbering is now **0014 `background_tasks`, 0015 `view_prefs`, 0016 `notes_history`, 0017 `jobs`**, and the `needs_info` check runs before 0017. Execution order:
>     - Batch 1: the runner FK-off plus readback, the three shapes, 0014-0016 with their hooks deleted, then the README, SHA pins, `.gitattributes`, and the 0002/0005/0007 header notes.
>     - Batch 2 (after the ruling): 0017 `jobs`, the `needs_info` check, deletion of the jobs hooks and both regex helpers, the AST acceptance test, the 0001 header note, the 0017 pin, and docs and CHANGELOG.
>
>     If the ruling is **no**, 0017 keeps `company_signal`/`feedback_version` when present (design to be settled then). Where the task text says 0014/0015/0016/0017, map it by table name.

## Goal + scope

**Goal.** The project says migrations are append-only, but three shipped files were edited afterwards to change CHECK lists: `0001_initial.sql` three times, `0002_background_tasks.sql` three times, `0005_view_prefs.sql` once. Live databases were then brought into line by start-up hooks in `src/findajob/db/migrate.py`. On every start, those hooks pull DDL out of the migration files with regular expressions and rebuild the table. The rebuild renames the old table away first, copies rows, then drops it.

This work replaces the hooks with four numbered migrations:
- `0014_rebuild_jobs.sql`
- `0015_rebuild_background_tasks.sql`
- `0016_rebuild_view_prefs.sql`
- `0017_notes_history_job_id_text.sql`

Each one rebuilds its table unconditionally from hand-written DDL, following SQLite's documented 12-step ALTER order. Every database — fresh, live at 0013, restored from an old backup, or legacy without `_meta` — goes through the same statements, so the four tables end up with identical `sqlite_master` text. The work also:
- fixes `notes_history.job_id` (INTEGER → TEXT) and its foreign key;
- corrects the 0007 comment;
- records the edit history in comment-only header notes;
- pins every migration file's hash so a future edit fails CI.

**Acceptance criterion:** `src/findajob/db/migrate.py` contains no regular expression over migration SQL. `_FILENAME_RE` over file names stays.

**Not in scope.**
- **Turning on foreign-key enforcement app-wide** (`PRAGMA foreign_keys=ON` in `findajob.db.connect`). The FK is made correct here, but not enforced. File a follow-up if wanted.
- **Rebuilding tables the hooks never touched** (`cost_log`, `audit_log`, `onboarding_sessions`, `notifications`, …). On live instances these can still differ from fresh in column order or stored text, because pre-M5 `migrate_*.py` scripts and `migrate_schema()` used `ALTER TABLE ADD COLUMN`. This plan guarantees raw identity only for the four rebuilt tables. For the rest it ships a read-only diff tool and an operator check (Task 7, operator section). If any instance shows a semantic difference (type, default, NOT NULL, CHECK, a missing column or index), file a follow-up issue to rebuild that table the same way.
- **Restoring `company_tier` / `scored_by` values already reset by past hook runs** (see the inventory). They can't be recovered except from an older backup.
- **Removing `jobs.status`.** That belongs to #1177 (details in Ties).

---

## Inventory: the start-up hooks (as of `76cf780`)

All line numbers refer to `src/findajob/db/migrate.py` (755 lines). The hooks run after the apply loop on every start (`apply_pending`, lines 738-753), and also on every in-app restore (`src/findajob/web/restore.py:383-391` calls `apply_pending`).

| Function (lines) | Table | What it repairs | Why it exists (commit) |
|---|---|---|---|
| `_extract_table_ddl` (216-243) | — | Pulls `CREATE TABLE <t>` (`create_re`, line 232) and every `CREATE INDEX … ON <t>` (`index_re`, 238-241) out of a migration file and strips `IF NOT EXISTS`. | Shared helper for rebuilds; introduced in the M6 era (`ca64cb5`, #554). |
| `_rebuild_table_with_indexes` (246-375) | any | Turns FKs off, renames the old table to an alias, creates it from the regex-extracted DDL, copies the intersection of columns, checks the row count, drops the alias, recreates indexes. It then scans every migration at or below the stamped version for `ALTER TABLE <t> ADD COLUMN` (`_later_add_col_re`, 306-309) and `CREATE INDEX … ON <t>` (`_later_index_re`, 310-313) and re-runs them. A `re.search(r"ADD\s+COLUMN\s+(\w+)")` (363) gives an "already present" skip. Finally it **forces `PRAGMA foreign_keys=ON`** (375). | Drift tolerance and atomicity added in `eb4e834` (#723); the later-migration pass in `4151b81` (#229, with 0007). |
| `_relax_jobs_stage_check_if_needed` (378-394) | `jobs` | Adds `not_selected` to the stage CHECK. Called **only** from `_bridge_legacy_to_v1` (line 198), i.e. for DBs with no `_meta`. | `ca64cb5` (#554, M6): the operator's pre-M5 stage CHECK lacked `not_selected`. |
| `_add_briefing_ready_stage_if_needed` (397-418) | `jobs` | Adds `briefing_ready` to the stage CHECK. | `3fa1d4f` (#691, 2026-05-17); 0001 edited in the same commit. |
| `_tighten_score_status_check_if_needed` (421-470) | `jobs` | Removes `needs_info` from the score_status CHECK. Refuses with a specific message if any row still has it. | `e6b4a6d` (#498, 2026-05-20); 0001 edited. |
| `_add_prep_phase_b_kind_if_needed` (473-495) | `background_tasks` | Adds `prep_phase_b`. | `3fa1d4f` (#691); 0002 edited. |
| `_add_podcast_kind_if_needed` (498-517) | `background_tasks` | Adds `podcast`. | `e9a6a4c` (#879, 2026-05-27); 0002 edited. |
| `_add_study_materials_kinds_if_needed` (520-541) | `background_tasks` | Adds `study_guide`, `flashcards`. | `dfb7332` (#873, 2026-06-01); 0002 edited. |
| `_add_withdrawn_fallback_stage_if_needed` (544-562) | `jobs` | Adds `withdrawn_fallback`. | `6e0dcbd` (#358, 2026-05-26); 0001 edited. |
| `_add_fallback_tab_to_view_prefs_if_needed` (565-582) | `view_prefs` | Adds the `fallback` tab. | `6e0dcbd` (#358); 0005 edited. |
| `_clear_onboarding_keys_if_needed` (585-614) | `onboarding_sessions` | Nulls stored API keys and VACUUMs. | `8a2e9bc` (#1215). **No regex, needs VACUUM outside a transaction — it stays.** |

**Database shapes the hooks exist to repair:**
1. **Pre-M5 DBs with no `_meta`** (v0.10 shape): stage CHECK without `not_selected`/`briefing_ready`/`withdrawn_fallback`, score_status with `needs_info`. Handled by the bridge (171-213), then the apply loop.
2. **DBs stamped at version 1 without ever running 0001.** These are the live instances at their first M5 boot in May 2026. Their tables were built by pre-M5 `scripts/init_db.py` (see `git show 2ed9ba3~1:scripts/init_db.py`), and their CHECKs predate every edit.
3. **DBs created fresh from an older revision of 0001/0002/0005.** Four 0001 revisions (`2ed9ba3`, `3fa1d4f`, `e6b4a6d`, `6e0dcbd`), four 0002 revisions (`ca64cb5`, `3fa1d4f`, `e9a6a4c`, `dfb7332`), two 0005 revisions (`e0cb70d`, `6e0dcbd`). No single "original" exists.

**Can a pre-repair shape still meet the new code? Yes.**
- **In-app restore** (`restore.py:383-391`) runs `apply_pending` on whatever backup is uploaded. A backup made since #841 can be stamped anywhere from 1 to 13, with CHECKs from any revision.
- **Legacy no-`_meta` DBs** still reach the bridge.
- **An instance that skipped images.**

So the new migrations must rebuild unconditionally. They can't probe for a shape.

**Defects in the current hooks, each reproduced in memory against this tree:**
1. **Dangling FK in `notes_history`.** The hook renames `jobs` away first. Since SQLite 3.26 that rewrites other tables' FK references to the alias. After a restored-v1-backup simulation, `notes_history` read `job_id INTEGER NOT NULL REFERENCES "_jobs_pre_score_status_tighten"(id)`. `notes_history` landed 2026-05-17, and jobs hooks fired on 2026-05-20 and 2026-05-26, so live instances most likely hold a dangling reference (probably `"_jobs_pre_withdrawn_fallback"`). Because the hook leaves `foreign_keys=ON` on its connection, an insert into `notes_history` on that connection then fails with `no such table: main._jobs_pre_score_status_tighten`. That was observed.
2. **Dropped columns come back.** The rebuild reuses 0001's text, which still has `gdrive_folder_url` and `network_depth`, and the later pass re-applies only ADD COLUMN and indexes, never 0009/0010's `DROP COLUMN`. Restoring a v1 backup today ends at v13 with both columns back (observed).
3. **Later-added column values are reset.** The copy (line 344) runs before the later ADD COLUMN re-apply (360-367). Every `company_tier`/`scored_by` value is reset to `'unknown'`/`''`, and every `view_prefs.cols_ordered` to 0. Reproduced: `('target','model-x')` became `('unknown','')`. On live instances the 2026-05-26 `withdrawn_fallback` rebuild ran after 0007 (2026-05-24), so those values were very likely reset then.
4. **Drift columns are dropped silently.** `company_signal` and `feedback_version` go on any rebuild (#723), which contradicts the #560 note in 0001's header.
5. **AUTOINCREMENT counters move back.** `sqlite_sequence` for `background_tasks` is reset to `max(id)`, so ids can be reused after deletes.

**`notes_history.job_id` affinity.** Every `jobs.id` writer since the first commit produces non-numeric text: `str(uuid.uuid4())` in `triage/orchestrator.py:363` and `speculative/approver.py`, `manual-{hex8}` in `scripts/manual_prep.py:71`, `{source}-{fp}` in `ingest.py:177`. INTEGER affinity keeps such values as TEXT, so no stored id should have been coerced. An id that looks numeric would be coerced, lossily: tested, `'0123'` was stored as integer `123`. Don't assume; verify per instance with the operator query below. 0017 copies `CAST(job_id AS TEXT)`, which is lossless for text values.

---

## Design decisions

1. **One unconditional rebuild migration per table, written out by hand, in 12-step order.**
   - Order: create `<t>_new` with the full canonical DDL; `INSERT INTO <t>_new (<explicit canonical columns>) SELECT <same> FROM <t>`; carry the `sqlite_sequence` value over for AUTOINCREMENT tables; `DROP TABLE <t>`; `ALTER TABLE <t>_new RENAME TO <t>`; `CREATE INDEX` each index.
   - Renaming the new table, not the old one, is what avoids defect 1. Prototyped: a fresh DB and a restored-v1 DB (with the dangling FK present) end with identical `sqlite_master` rows. The rename succeeds with the dangling reference present, `PRAGMA foreign_key_check` is empty, and `sqlite_sequence` is preserved across delete gaps.
   - After the rename SQLite stores the name quoted (`CREATE TABLE "jobs" (`). That is expected, and the snapshot is regenerated.
   - The explicit column list drops any column not in the canonical schema: `gdrive_folder_url`/`network_depth` if they came back, `company_signal`/`feedback_version` if present. This reverses #560's "leave them in place". Keeping arbitrary columns would need dynamic DDL, which is what this issue removes. The hooks already dropped them on every rebuild since #723, so they are most likely gone already; the operator preflight lists them so data can be exported first.
   - A DB missing a canonical column makes the migration fail and roll back. No supported path produces one at v13 (v0.10 has every 0001 column; the bridge adds the three it lacked). The preflight checks it.
2. **Transactions.** The runner already wraps each file in `BEGIN; … ; <schema_version stamp>; COMMIT;` inside `executescript` and calls `conn.rollback()` on `sqlite3.Error` (`apply_pending`, 711-734, #954). A failed rebuild leaves the table, its indexes and the version untouched. Migrations before it stay committed; each is atomic on its own.
3. **Foreign keys are handled by the runner, not the SQL.** A PRAGMA inside the runner's `BEGIN` is a no-op. In `apply_pending`, outside any transaction and before the loop:

   ```python
   fk_was_on = conn.execute("PRAGMA foreign_keys").fetchone()[0]
   conn.execute("PRAGMA foreign_keys=OFF")
   try:
       ...  # apply loop
   finally:
       if fk_was_on:
           conn.execute("PRAGMA foreign_keys=ON")
   ```

   This applies only when not `dry_run`. It replaces the hook's unconditional `foreign_keys=ON` (line 375).
4. **The `needs_info` guard becomes a pre-apply check keyed to version 14.**
   - `_PRE_APPLY_CHECKS: dict[int, Callable[[sqlite3.Connection], None]] = {14: _refuse_needs_info_rows}`, called just before `executescript` for that version. The message is the one from line 461-464.
   - We refuse rather than map the value: mapping would silently change scoring state, and #498 chose refusal.
   - No live v13 instance can hold such rows: the tighten hook has already tightened their CHECK. Only restores and legacy DBs can hit the guard. A restore then unwinds through `restore.py`'s rollback.
   - On boot under `set -eu` (`ops/entrypoint.sh:32`) the container stops, as the hook did before.
5. **0001/0002/0005 keep their current CHECK text.** Only comment-only header notes are added. Reasoning:
   - There is no single "original" to revert to (four, four and two revisions).
   - Reverting is itself another edit.
   - Nothing reads the 0001-era CHECK on a fresh DB before 0014 replaces it: the loop runs 0001→0017 back to back with no inserts in between.
   - Reverting would change the transient fresh-DB shape for no gain.
   - After this PR the canonical definitions are 0014-0017.
   - Then `tests/test_migrations_append_only.py` pins the SHA-256 of every file, so no later edit gets through.
6. **The legacy bridge stops rebuilding.** Delete the `_relax_jobs_stage_check_if_needed` call (line 198 and comment 194-197); 0014 fixes the stage CHECK for v0.10 DBs. The column-adding parts of `_bridge_legacy_to_v1` use no regex and stay.
7. **Rolling back to the previous image is safe; verified in memory.** A DB rebuilt with 0014-0017-style DDL and stamped 17 was passed to this tree's `apply_pending`. It returned `[]`, and `sqlite_master` was unchanged. The old runner skips versions ≤ current, and every old hook probe finds its value already present.

---

## Tasks

Run the four CI commands from `AGENTS.md` § Commands at the end of every task. Use `uv run pytest tests/ -q -n 2`.

The hooks' tests break as soon as a rebuild migration for their table exists. `_rebuild_table_with_indexes` would re-run the new file's `CREATE INDEX … ON <t>` and fail with "index already exists". So **each rebuild task deletes that table's hooks and rewrites their tests in the same commit.**

### Task 1 — Historical-shape fixtures and convergence tests (strict xfail)

**Files:**
- Create `tests/fixtures/_historical_schema_shapes.py`
- Create `tests/test_migrations_canonical_shape.py`

**Steps:**
- [ ] In the fixture module, store literal CHECK lists (never call `git show` at test time):
  - `JOBS_STAGE_M5` (no `briefing_ready`, no `withdrawn_fallback`)
  - `JOBS_STAGE_PRE_358` (`briefing_ready`, no `withdrawn_fallback`)
  - `JOBS_SCORE_STATUS_M5` (with `needs_info`)
  - `BG_KIND_M5` (`prep`, `interview_prep`, `speculative_research`)
  - `BG_KIND_PRE_879` (+ `prep_phase_b`)
  - `BG_KIND_PRE_873` (+ `podcast`)
  - `VIEW_PREFS_TAB_PRE_358` (no `fallback`)
  - `PRE_M5_INIT_DDL`: the literal `executescript` body of `git show 2ed9ba3~1:scripts/init_db.py`, as with `_legacy_v0_10_setup.py`.
- [ ] `build_shape(db_path: Path, name: str) -> None` builds a DB as follows:
  - Read package migration files 0001..N from `findajob.db.migrate.MIGRATIONS_DIR`.
  - Substitute the CHECK list per shape with `str.replace`, asserting exactly one replacement each.
  - `executescript` each file in order.
  - Create `_meta` with `findajob.db.migrate._ensure_meta_table` and stamp with `_write_schema_version`, so `_meta`'s stored text matches the runner's.
  - Apply the shape's post-steps.
- [ ] Define these shapes:
  - `pre_m5_stamped_1`: `PRE_M5_INIT_DDL`, plus `ALTER TABLE jobs ADD COLUMN company_signal TEXT DEFAULT ''` and `feedback_version TEXT`; stamp 1 (0001 never ran).
  - `restored_v1_backup`: 0001 with the M5 stage and score_status lists; stamp 1.
  - `v5_pre_358`: 0001 (pre-358 stage), 0002 (`BG_KIND_PRE_879`), 0005 (pre-358 tabs); files 0001-0005; stamp 5.
  - `v13_old_kind_check`: current 0001-0013 except 0002 with `BG_KIND_PRE_873`; stamp 13.
  - `v13_live_after_hooks`: current 0001-0013, then post-steps that reproduce hook damage:
    1. Rebuild `jobs` rename-first in the old style, which makes the `notes_history` FK dangle.
    2. `ALTER TABLE jobs ADD COLUMN gdrive_folder_url TEXT` and `network_depth INTEGER DEFAULT 0`.
    3. Stamp 13.
- [ ] `seed_rows(conn, stamp)` inserts rows valid for the stamp:
  - a `jobs` row with `company_tier='target', scored_by='model-x'` when stamp ≥ 7;
  - `background_tasks` ids 1-3 with id 3 deleted, when stamp ≥ 2;
  - `notes_history` rows with a deleted last row, when stamp ≥ 4;
  - a `view_prefs` row with `cols_ordered=1` when stamp ≥ 13.
- [ ] Write these tests in `tests/test_migrations_canonical_shape.py`, parametrized over shapes plus `fresh`. Give each a per-table marker `pytest.mark.xfail(strict=True, reason="#1176 task N")`, removed by the task that fixes that table:
  - `test_rebuilt_tables_match_fresh_raw[shape][table]`: raw `SELECT type,name,tbl_name,sql FROM sqlite_master WHERE tbl_name=?` (autoindexes included) equals a fresh `apply_pending` DB.
  - `test_whole_schema_matches_fresh_normalized[shape]`: `tests._schema_introspect.introspect` equality.
  - `test_rows_preserved[shape][table]`: canonical-column `SELECT … ORDER BY pk` before equals after.
  - `test_autoincrement_sequence_preserved[shape][table]`, for `background_tasks` and `notes_history`.
  - `test_notes_history_fk_targets_jobs[shape]`: `PRAGMA foreign_key_list(notes_history)` names `jobs`, `PRAGMA foreign_key_check` is `[]`, and `typeof(job_id)='text'`.
- [ ] Add one non-xfail sanity test: `test_shapes_build_as_described`. It checks that `pre_m5_stamped_1` lacks `briefing_ready` in the jobs SQL, and that `v13_live_after_hooks` has `_jobs` in `notes_history`'s SQL.

**Verification:** `uv run pytest tests/test_migrations_canonical_shape.py -q` passes, with the xfails reported as xfailed.

**Commit message:**

```
test(migrate): historical schema shapes for #1176

Fixtures build every DB shape the start-up hooks repaired — pre-M5
stamped at 1, old 0001/0002/0005 revisions, and a v13 DB with hook
damage (dangling notes_history FK, resurrected columns). Convergence
tests are strict-xfail per table until the rebuild migrations land.
```

### Task 2 — `0014_rebuild_jobs.sql`, the `needs_info` pre-apply check, FK handling; jobs hooks removed

**Files:**
- Create `src/findajob/migrations/0014_rebuild_jobs.sql`
- Modify `src/findajob/db/migrate.py`
- Modify `tests/test_db_migrate.py`
- Modify `tests/test_migrations_canonical_shape.py`
- Modify `tests/fixtures/schema_baseline_fresh.json`

**Steps:**
- [ ] Tests first, in `tests/test_migrations_canonical_shape.py`:
  - `test_needs_info_rows_block_upgrade`: `restored_v1_backup` plus one `score_status='needs_info'` row. `apply_pending` raises `RuntimeError` matching `needs_info`; `schema_version` is 13; the row is intact; the jobs SQL still contains `'needs_info'`; there is no `jobs_new`.
  - `test_failed_jobs_rebuild_rolls_back`: shape `v13_live_after_hooks`. Monkeypatch `migrate._list_migrations` to return `[(14, "rebuild_jobs", tmp_copy)]`, where the copy has `INSERT INTO no_such_table_1176 VALUES (1);` appended, as in `test_failing_migration_leaves_nothing_applied` (line 184). Assert `sqlite3.Error`, no `jobs_new`, jobs SQL unchanged, version 13.
  - `test_upgrade_with_foreign_keys_on`: a connection with `PRAGMA foreign_keys=ON` and `notes_history` child rows (shape `v5_pre_358`). `apply_pending` succeeds and `PRAGMA foreign_keys` reads 1 afterwards.
  - `test_jobs_drift_columns_dropped`: shapes `pre_m5_stamped_1` and `v13_live_after_hooks`. `PRAGMA table_info(jobs)` names equal the 35 canonical columns.
- [ ] Write 0014. Header comment first (comments go outside statements, because SQLite stores in-statement comments). Then:

```sql
CREATE TABLE jobs_new (
    id TEXT PRIMARY KEY,
    fingerprint TEXT UNIQUE NOT NULL,
    loose_fingerprint TEXT,
    url TEXT NOT NULL,
    title TEXT NOT NULL,
    company TEXT NOT NULL,
    location TEXT DEFAULT '',
    source TEXT NOT NULL,
    raw_jd_text TEXT,
    relevance_score INTEGER CHECK(relevance_score BETWEEN 1 AND 10),
    interview_likelihood INTEGER CHECK(interview_likelihood BETWEEN 1 AND 10),
    strengths_alignment TEXT,
    industry_sector TEXT,
    comp_estimate TEXT DEFAULT '',
    ai_notes TEXT,
    score_status TEXT CHECK(score_status IN ('scored', 'manual_review')),
    score_flag_reason TEXT,
    remote_status TEXT DEFAULT 'Unknown',
    known_contacts TEXT DEFAULT '',
    stage TEXT DEFAULT 'discovered' CHECK(stage IN (
        'discovered', 'enriched', 'scored', 'manual_review',
        'prep_in_progress', 'briefing_ready', 'materials_drafted', 'waitlisted', 'applied',
        'response_received', 'interview', 'offer', 'rejected',
        'not_selected', 'withdrawn', 'withdrawn_fallback'
    )),
    stage_updated TEXT,
    status TEXT DEFAULT 'active' CHECK(status IN (
        'active', 'manual_review', 'skipped', 'applied',
        'rejected', 'interviewing', 'offer'
    )),
    apply_flag INTEGER DEFAULT 0,
    reject_reason TEXT DEFAULT '',
    prep_folder_path TEXT,
    fit_score REAL,
    probability_score REAL,
    user_notes TEXT DEFAULT '',
    created_at TEXT DEFAULT (datetime('now')),
    updated_at TEXT DEFAULT (datetime('now')),
    dupe_of TEXT DEFAULT '',
    synthetic INTEGER NOT NULL DEFAULT 0,
    speculative_briefing_folder TEXT,
    company_tier TEXT DEFAULT 'unknown',
    scored_by TEXT DEFAULT ''
);
INSERT INTO jobs_new (<the 35 columns above, in order>) SELECT <same> FROM jobs;
DROP TABLE jobs;
ALTER TABLE jobs_new RENAME TO jobs;
CREATE INDEX idx_jobs_fingerprint ON jobs(fingerprint);
CREATE INDEX idx_jobs_loose_fingerprint ON jobs(loose_fingerprint);
CREATE INDEX idx_jobs_stage ON jobs(stage);
CREATE INDEX idx_jobs_apply_flag ON jobs(apply_flag);
CREATE INDEX idx_jobs_updated ON jobs(updated_at);
CREATE INDEX idx_jobs_company_tier ON jobs(company_tier);
CREATE INDEX idx_jobs_scored_by ON jobs(scored_by);
```

  The column order is the current fresh snapshot's `PRAGMA table_info(jobs)` order. The file contains no `BEGIN`/`COMMIT`/`PRAGMA`.
- [ ] Changes to `migrate.py`:
  - Add `_refuse_needs_info_rows` and `_PRE_APPLY_CHECKS`, and call the check in the apply loop before `executescript` when not `dry_run`.
  - Add the FK save / force-OFF / restore around the loop (design decision 3).
  - Delete `_relax_jobs_stage_check_if_needed`, `_add_briefing_ready_stage_if_needed`, `_tighten_score_status_check_if_needed` and `_add_withdrawn_fallback_stage_if_needed`, their calls (746, 747, 751), and the bridge call and comment (194-198).
  - Update `apply_pending`'s `Raises:` to add `RuntimeError`.
- [ ] Changes to `tests/test_db_migrate.py`:
  - Keep `test_fresh_db_accepts_briefing_ready_stage` (485), `test_fresh_db_rejects_needs_info_score_status` (1067) and `test_fresh_db_accepts_withdrawn_fallback` (1227).
  - Delete the helper-specific tests now covered by Task 1/2's tests: 501, 583, 634, 711, 1083, 1145, 1198, 1237, 1322.
  - Extend `test_dead_columns_absent_from_0001` (408) to check 0014 as well, and update its comment block (395-404) to say 0014 drops these columns.
- [ ] Remove the `jobs` xfail markers.
- [ ] Regenerate the snapshot: `UPDATE_SCHEMA_SNAPSHOT=1 uv run pytest tests/test_schema_baseline_fresh.py`.

**Verification:**
- `uv run pytest tests/test_migrations_canonical_shape.py tests/test_db_migrate.py tests/test_schema_baseline_fresh.py tests/test_schema_baseline_legacy.py -q` passes.
- Snapshot gate: compare `git show HEAD:tests/fixtures/schema_baseline_fresh.json` with the working copy in a short Python snippet. Only the `sql` of `table jobs` changes; no `columns` entry and no index entry changes.

**Commit message:**

```
feat(migrate): 0014 rebuilds jobs from hand-written DDL (#1176)

Every DB, fresh or old, now reaches the canonical jobs table through
one numbered migration in SQLite's 12-step order (new table, copy
named columns, drop, rename, indexes). Replaces four start-up hooks
that regex-parsed 0001 and renamed jobs away first, which left
notes_history's FK naming a dropped table, re-added 0009/0010's
dropped columns on late rebuilds and reset company_tier/scored_by.
The needs_info refusal moves to a pre-apply check for version 14. The
runner turns foreign_keys off around the apply loop and restores it.
```

### Task 3 — `0015_rebuild_background_tasks.sql`; its hooks removed

**Files:**
- Create `src/findajob/migrations/0015_rebuild_background_tasks.sql`
- Modify `src/findajob/db/migrate.py`, `tests/test_db_migrate.py`, `tests/test_migrations_canonical_shape.py`, the snapshot

**Steps:**
- [ ] Remove the `background_tasks` xfail markers; the tests fail.
- [ ] Write 0015:

```sql
CREATE TABLE background_tasks_new (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id TEXT NOT NULL,
    kind TEXT NOT NULL CHECK(kind IN ('prep', 'prep_phase_b', 'interview_prep', 'speculative_research', 'podcast', 'study_guide', 'flashcards')),
    started_at TEXT NOT NULL DEFAULT (datetime('now')),
    finished_at TEXT,
    status TEXT NOT NULL DEFAULT 'running' CHECK(status IN ('running', 'succeeded', 'failed')),
    error_message TEXT,
    pid INTEGER
);
INSERT INTO background_tasks_new (id, job_id, kind, started_at, finished_at, status, error_message, pid)
    SELECT id, job_id, kind, started_at, finished_at, status, error_message, pid FROM background_tasks;
DELETE FROM sqlite_sequence WHERE name = 'background_tasks_new';
INSERT INTO sqlite_sequence (name, seq) SELECT 'background_tasks_new', seq FROM sqlite_sequence WHERE name = 'background_tasks';
DROP TABLE background_tasks;
ALTER TABLE background_tasks_new RENAME TO background_tasks;
CREATE INDEX idx_background_tasks_job_id ON background_tasks(job_id);
CREATE INDEX idx_background_tasks_status_kind ON background_tasks(status, kind);
```

  DROP removes the old table's `sqlite_sequence` row, and RENAME renames the new one; verified in memory.
- [ ] Delete `_add_prep_phase_b_kind_if_needed`, `_add_podcast_kind_if_needed` and `_add_study_materials_kinds_if_needed`, and their calls (748-750).
- [ ] In `tests/test_db_migrate.py`, keep the fresh tests (835, 941). Delete 847, 909, 954 and 1019; Task 1's shapes cover them.
- [ ] Regenerate the snapshot.

**Verification:** as in Task 2. The snapshot gate allows only `table background_tasks` `sql` to change.

**Commit message:**

```
feat(migrate): 0015 rebuilds background_tasks (#1176)

Replaces three start-up hooks that regex-parsed 0002. The rebuild
keeps the AUTOINCREMENT counter, which the hooks reset to max(id).
```

### Task 4 — `0016_rebuild_view_prefs.sql`; remove the last rebuild hook, both regex helpers and `import re`'s other uses

**Files:**
- Create `src/findajob/migrations/0016_rebuild_view_prefs.sql`
- Modify `src/findajob/db/migrate.py`, `tests/test_db_migrate.py`, `tests/test_migrations_canonical_shape.py`, the snapshot

**Steps:**
- [ ] Test first: `test_runner_has_no_regex_over_migration_sql` in `tests/test_db_migrate.py`. Parse `migrate.py` with `ast`. Every `ast.Attribute` whose `value` is `Name('re')` must have `attr in {"compile", "Pattern"}`, and there must be exactly one `re.compile` call, the one assigned to `_FILENAME_RE`. Also assert that the names `_extract_table_ddl` and `_rebuild_table_with_indexes` are absent. The test fails now.
- [ ] Remove the `view_prefs` xfail markers.
- [ ] Write 0016:

```sql
CREATE TABLE view_prefs_new (
    tab TEXT PRIMARY KEY CHECK (tab IN (
        'dashboard','applied','review','waitlist','fallback',
        'rejected','not_selected','archive'
    )),
    query_string TEXT NOT NULL,
    updated_at TEXT NOT NULL DEFAULT (datetime('now')),
    cols_ordered INTEGER NOT NULL DEFAULT 0
);
INSERT INTO view_prefs_new (tab, query_string, updated_at, cols_ordered)
    SELECT tab, query_string, updated_at, cols_ordered FROM view_prefs;
DROP TABLE view_prefs;
ALTER TABLE view_prefs_new RENAME TO view_prefs;
```

- [ ] Delete `_add_fallback_tab_to_view_prefs_if_needed` and its call (752), then `_extract_table_ddl` (216-243) and `_rebuild_table_with_indexes` (246-375). Only `_clear_onboarding_keys_if_needed` is called after the loop now; rewrite the comment block at 738-745.
- [ ] Regenerate the snapshot.

**Verification:** as in Task 2 (gate: only `table view_prefs` `sql`), plus `grep -n "re\." src/findajob/db/migrate.py`, which should show only the `_FILENAME_RE` lines and `.match` calls.

**Commit message:**

```
feat(migrate): 0016 rebuilds view_prefs; runner reads no DDL (#1176)

The last regex-driven start-up rebuild and both DDL-scraping helpers
are gone. The runner applies numbered files and nothing else; the
API-key clearing hook (VACUUM) is the one remaining post-apply step.
```

### Task 5 — `0017_notes_history_job_id_text.sql`

**Files:**
- Create `src/findajob/migrations/0017_notes_history_job_id_text.sql`
- Modify `tests/test_migrations_canonical_shape.py`, the snapshot

**Steps:**
- [ ] Remove the `notes_history` xfail markers.
- [ ] Add `test_integer_job_id_cast_to_text`: on `v5_pre_358`, insert `notes_history(job_id)` value `123`, which is stored as an integer. After upgrade, `typeof` is `'text'` and the value is `'123'`.
- [ ] Write 0017. Its header explains the INTEGER affinity against TEXT `jobs.id`, and that the FK was left dangling by the old hooks.

```sql
CREATE TABLE notes_history_new (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id TEXT NOT NULL REFERENCES jobs(id),
    notes TEXT,
    updated_at TEXT NOT NULL DEFAULT (datetime('now')),
    author TEXT NOT NULL DEFAULT 'operator'
);
INSERT INTO notes_history_new (id, job_id, notes, updated_at, author)
    SELECT id, CAST(job_id AS TEXT), notes, updated_at, author FROM notes_history;
DELETE FROM sqlite_sequence WHERE name = 'notes_history_new';
INSERT INTO sqlite_sequence (name, seq) SELECT 'notes_history_new', seq FROM sqlite_sequence WHERE name = 'notes_history';
DROP TABLE notes_history;
ALTER TABLE notes_history_new RENAME TO notes_history;
CREATE INDEX idx_notes_history_job_updated ON notes_history(job_id, updated_at DESC);
```

- [ ] Regenerate the snapshot.

**Verification:**
- The full suite passes, with no xfail left in `tests/test_migrations_canonical_shape.py` (`grep -c xfail` returns 0).
- Snapshot gate: only `table notes_history` `sql` changes, plus its `columns[1].type` going `INTEGER` → `TEXT`.

**Commit message:**

```
fix(schema): notes_history.job_id is TEXT, FK names jobs (#1176)

jobs.id is TEXT; 0004 declared the referencing column INTEGER, so a
numeric-looking id would be coerced. The rebuild casts stored values
to TEXT, re-points the FK at jobs (old hook rebuilds left it naming a
dropped alias) and keeps the AUTOINCREMENT counter.
```

### Task 6 — Comment-only header notes, migrations README, hash pin

**Files:**
- Modify the comments in `0001_initial.sql`, `0002_background_tasks.sql`, `0005_view_prefs.sql` and `0007_tuning_loop_phase1.sql`
- Create `src/findajob/migrations/README.md`
- Create `tests/test_migrations_append_only.py`

**Steps:**
- [ ] **0001:** after the append-only paragraph (lines 9-11), add an "Edit history (#1176)" block. It says the file was edited after it shipped (`3fa1d4f` added `briefing_ready`, `e6b4a6d` removed `needs_info`, `6e0dcbd` added `withdrawn_fallback`), and that start-up hooks rebuilt live tables from this text until #1176. `0014_rebuild_jobs.sql` now defines the jobs table every DB ends with, and the CHECK lists here hold only until 0014 runs. Do not edit again. Also correct the #560 block (lines 18-41): 0014 drops `company_signal`/`feedback_version` if present. Comment lines only.
- [ ] **0002 and 0005:** add the same kind of note, naming 0015 and 0016 and their edit commits.
- [ ] **0007 lines 3-4:** replace with: "The CREATE statements use IF NOT EXISTS. The two ADD COLUMN statements are not idempotent: the runner applies this file once, inside a transaction, and a duplicate-column error fails the migration and rolls it back."
- [ ] Verify the four edits are comment-only. For each file, compare `executescript` of the old and new text into two `:memory:` DBs and check that `sqlite_master` is identical, then run the full suite.
- [ ] **`README.md`** (ignored by `_list_migrations`, since it doesn't match `_FILENAME_RE`):
  - The append-only rule.
  - The rebuild recipe for any CHECK, type or column-order change: copy the latest rebuild file's DDL into a new numbered file; use explicit column lists; preserve `sqlite_sequence`; recreate indexes; no PRAGMA or BEGIN in the file.
  - Regenerate the snapshot and add a shape to `tests/fixtures/_historical_schema_shapes.py`.
  - Why the new table is renamed and never the old one.
- [ ] **`test_migrations_append_only.py`:** `_PINNED: dict[str, str]` mapping file name to the SHA-256 of the raw bytes, for 0001-0017. Two tests: every file in `_list_migrations()` is pinned, and every hash matches. The failure message says: "shipped migrations are append-only — add a new numbered file (see migrations/README.md)".

**Verification:** `uv run pytest tests/test_migrations_append_only.py tests/test_schema_baseline_fresh.py -q` passes. Changing one character in 0001 makes the pin test fail; revert the change afterwards.

**Commit message:**

```
docs(migrations): record edit history, fix 0007 comment, pin hashes (#1176)

Comment-only notes in 0001/0002/0005 say which commits edited them
and that 0014-0016 now define those tables. 0007's header claimed the
runner tolerates duplicate-column errors; it rolls back. A hash pin
makes any further edit to a shipped migration fail CI.
```

### Task 7 — Read-only schema diff tool for operators

> **Dropped by amendment 5.** The `schema_diff.py` material in this plan (this task and the mentions below) is not built; it moves to the follow-up issue on drift in other tables.

**Files:**
- Move `tests/_schema_introspect.py` → `src/findajob/db/introspect.py`, and update the imports in `tests/test_schema_baseline_fresh.py`, `tests/test_schema_baseline_legacy.py` and `tests/test_migrations_canonical_shape.py`
- Create `scripts/diag/schema_diff.py`
- Create `tests/test_diag_schema_diff.py`

**Steps:**
- [ ] Test first: run the script via `subprocess` with `sys.executable`.
  - A fresh `init_db.py` DB in `tmp_path` exits 0 and prints `no differences`.
  - A `v13_live_after_hooks` shape exits 1 and names `jobs` (extra columns) and `notes_history`.
- [ ] Script behaviour, for `python3 scripts/diag/schema_diff.py DB_PATH`:
  - Opens `DB_PATH` with `findajob.db.connect(path, ro=True)`.
  - Builds a fresh DB in `:memory:` with `apply_pending`.
  - Compares `introspect()` output and prints `diff_summary`.
  - Also prints missing and extra columns per table on separate lines.
  - Exits 0 if identical, 1 if not. It never writes.

**Verification:** the new test passes, and `uv run mypy src/findajob/` is clean.

**Commit message:**

```
feat(diag): schema_diff.py compares a DB with the head schema (#1176)

Read-only: lists per-table column, index and normalized-DDL
differences against a fresh in-memory DB. Used by operators before and
after the 0014-0017 upgrade.
```

### Task 8 — Docs, CHANGELOG, docstrings

**Files:**
- `CHANGELOG.md`
- `src/findajob/db/migrate.py` (module docstring, lines 15-45)
- `tests/test_schema_baseline_legacy.py` (docstring and failure message)
- `docs/architecture.md:280`
- `docs/architecture/file-map.md`
- `docs/architecture/scripts.md:103-107` and `§ Diag scripts`
- `docs/status.md:65`
- `docs/operations/restore.md`

**Steps:** make each change listed under Documentation Impact.

**Verification:**
- `grep -rn "_if_needed\|_rebuild_table_with_indexes\|0001_initial.sql's CHECK" docs/ src/ tests/` returns only `_clear_onboarding_keys_if_needed`.
- The pre-commit PII hook passes.

**Commit message:**

```
docs: migrations 0014-0017 and the hook-free runner (#1176)
```

---

## Documentation Impact

- **`CHANGELOG.md` `[Unreleased]`:** add a new `### Migration required` subsection placed first, with this text:
  > - **Migrations `0014`–`0017` rebuild four tables, and start-up no longer repairs the schema** (#1176). On the first start after the upgrade, `init_db` rebuilds `jobs`, `background_tasks`, `view_prefs` and `notes_history` from table definitions written out in those migrations. It copies every row, keeps each table's id counter and recreates the indexes. Each table is rebuilt in its own transaction, so a failure leaves that table as it was and stops the container. After this, every database has the same definition of these tables whether it was created fresh, upgraded or restored from an older backup. `notes_history.job_id` becomes `TEXT` like `jobs.id`, and its reference points at `jobs` again: earlier start-up repairs could leave it naming a table that no longer exists. Columns that are not part of the current `jobs` table are dropped: `gdrive_folder_url` and `network_depth` if an earlier repair brought them back, and the unused `company_signal` and `feedback_version` if present. The upgrade, and a restore of an older backup, stops with an error if any job still has `score_status='needs_info'`. Before you upgrade, make a backup at `/settings/backup/` and have free disk space of at least twice the size of `pipeline.db`. To check a database before or after the upgrade, run `scripts/diag/schema_diff.py` (see `docs/architecture/scripts.md`). Rolling back to the previous image after the upgrade works: it skips migrations above its own and its start-up repairs find nothing to do.
- **`src/findajob/migrations/README.md` (new):** the policy and the rebuild recipe (Task 6).
- **Migration headers:** comment-only notes in 0001, 0002 and 0005; the 0007 comment fix (Task 6).
- **`src/findajob/db/migrate.py` docstrings:**
  - Module lines 35-45: drop "do it in a Python hook around the apply pass". Say instead that the runner turns `foreign_keys` off around the loop and that a CHECK change is a numbered rebuild migration (see README).
  - Add step 4 (pre-apply checks) to the algorithm.
  - `apply_pending` `Raises:` gains `RuntimeError`.
- **`docs/architecture.md:280`:** "full enum in 0001_initial.sql's CHECK" becomes "full enum in `0014_rebuild_jobs.sql`'s CHECK". The paraphrase on lines 281-284 is left to #1110.
- **`docs/architecture/file-map.md`:** add entries for `src/findajob/db/migrate.py` (runner: numbered files, pre-apply checks, key-clearing hook), `src/findajob/db/introspect.py`, `src/findajob/migrations/` (+ `README.md`) and `scripts/diag/schema_diff.py`.
- **`docs/architecture/scripts.md`:**
  - `init_db.py` (line 107): "Safe to re-run — uses `CREATE TABLE IF NOT EXISTS`" becomes "Safe to re-run — a no-op once the DB is at the newest migration".
  - (Dropped, amendment 5.) Add a `schema_diff.py` entry under § Diag scripts with its manual-run command.
- **`docs/status.md:65`:** append "A CHECK, type or column change ships as a numbered rebuild migration (see `src/findajob/migrations/README.md`)."
- **`docs/operations/restore.md`:** one sentence. Restoring a backup from an older version brings its database to the current schema; a restore fails and rolls back if the backup has any `score_status='needs_info'` rows.
- **`docs/architecture/data-ownership.md`:** none — backup classification is unchanged.
- **`README.md`, `docs/getting-started/*`, `AGENTS.md`, `CONTRIBUTING.md`:** none.
- **Spec:** none; there is no spec for this issue.
- **PR label:** `migration-required`.

---

## Verification gate

- [ ] The four CI commands are clean: ruff check, ruff format --check, mypy and the full pytest suite.
- [ ] `tests/test_migrations_canonical_shape.py` has no xfail, and every shape passes.
- [ ] `tests/test_schema_baseline_legacy.py` (v0.10) passes against the regenerated snapshot.
- [ ] Snapshot gate: comparing the regenerated `schema_baseline_fresh.json` with `origin/main`'s shows only the `sql` of the four tables and `notes_history.columns[1].type` changing.
- [ ] `grep -n "re\.\(search\|finditer\|sub\|findall\)" src/findajob/db/migrate.py` is empty, and the AST test passes.
- [ ] ~~Manual check~~ (dropped, amendment 5): `python3 scripts/init_db.py <tmp>/a.db` twice, then `python3 scripts/diag/schema_diff.py <tmp>/a.db` exits 0.
- [ ] Rollback check, a throwaway snippet not committed: take a DB at v17 from this branch, check out `origin/main`'s `src/findajob/db/migrate.py` into a scratch copy, run its `apply_pending`, and confirm `sqlite_master` is unchanged.

---

## Operator step at deploy

Pre-upgrade checks run on a **copy**, never on the live file. Use placeholders: `<stack-dir>`, `<scratch-dir>`, `<new-tag>`.

1. **Back up.** Download a backup from `/settings/backup/`. It uses the SQLite backup API, which is safe while the app writes. Extract `data/pipeline.db` from the tarball into `<scratch-dir>/`.
2. **Check disk space.** Free space on the volume holding `<stack-dir>/state/data/` should be at least twice the size of `pipeline.db`.
3. **Run the read-only checks** on the copy:
   `docker run --rm --entrypoint sqlite3 -v <scratch-dir>:/scratch ghcr.io/brockamer/findajob:<new-tag> -readonly /scratch/pipeline.db "<query>"`

   | Query | Expect |
   |---|---|
   | `SELECT value FROM _meta WHERE key='schema_version';` | `13` |
   | `SELECT COUNT(*) FROM jobs WHERE score_status='needs_info';` | `0`; otherwise the upgrade stops. Resolve those rows first. |
   | `SELECT typeof(job_id), COUNT(*) FROM notes_history GROUP BY 1;` | only `text`. Any `integer` rows were already coerced, and the migration can't restore a leading zero; note the count. |
   | `SELECT COUNT(*) FROM notes_history WHERE job_id NOT IN (SELECT id FROM jobs);` | informational: orphaned notes. They are copied as they are. |
   | `SELECT sql FROM sqlite_master WHERE name='notes_history';` | informational: a `REFERENCES "_jobs_…"` shows the dangling FK this fixes. |
   | `SELECT name FROM pragma_table_info('jobs');` | 35 canonical names, plus any of `gdrive_folder_url`, `network_depth`, `company_signal`, `feedback_version`, which will be dropped. If `feedback_version` is listed, run `SELECT COUNT(*) FROM jobs WHERE feedback_version IS NOT NULL;` and export those values first if you want them. If any canonical column is missing, **stop**: the upgrade would fail. |
   | `SELECT (SELECT COUNT(*) FROM jobs),(SELECT COUNT(*) FROM background_tasks),(SELECT COUNT(*) FROM view_prefs),(SELECT COUNT(*) FROM notes_history);` | record the four counts |
   | `PRAGMA integrity_check;` | `ok` |

4. **Dry-run the upgrade on the copy:**
   `docker run --rm --entrypoint python3 -v <scratch-dir>:/scratch ghcr.io/brockamer/findajob:<new-tag> scripts/init_db.py /scratch/pipeline.db`
   It should exit 0 and print `applied 0014_rebuild_background_tasks` through `applied 0017_rebuild_jobs`. Then:
   - Re-run the count query: the four counts match.
   - `schema_version` is `17`.
   - (Dropped, amendment 5.) Run `docker run --rm --entrypoint python3 -v <scratch-dir>:/scratch ghcr.io/brockamer/findajob:<new-tag> scripts/diag/schema_diff.py /scratch/pipeline.db`. Differences in `jobs`, `background_tasks`, `view_prefs` or `notes_history` mean a bug: stop and report it. Differences in other tables are expected on older instances; note them for the follow-up described under scope.
5. **Upgrade:** `docker compose pull && docker compose up -d`. If the container exits, `docker compose logs` shows the migration error; the failed table is unchanged.
6. **Verify after the upgrade:**
   - `python -m findajob.web.verify_auth` inside the container (the AGENTS.md rule).
   - `schema_version` is `17`: read it on a fresh backup copy (`?immutable=1`), never with `sqlite3` as root on the live DB (amendment 1).
   - The board loads, and notes can be edited.
7. **Rollback:** pinning the previous image tag is safe. Restoring the step-1 backup returns the data to its pre-upgrade state.

---

## Risks

- **A live table missing a canonical column** makes the explicit `INSERT … SELECT` fail. Mitigations: rollback, a container that stops (not one that corrupts), and preflight step 3 / dry-run step 4.
- **Tables outside the four may differ from fresh** on old instances. This is not fixed here; it is surfaced by `schema_diff.py`, and a follow-up handles it.
- **Data dropped from drift columns** (`feedback_version`). Preflight lists it, and the backup holds it.
- **Rebuild time and disk.** `jobs` holds full JD text, so the rebuild needs about twice the table size, temporarily in the DB file or WAL. It is a one-time cost of seconds to a minute at the expected sizes.
- **Migration-number collision** with another open PR adding `0014`. Renumber at rebase, and update the `_PRE_APPLY_CHECKS` key and the hash pins.
- **Restoring a backup with `needs_info` rows** now fails with the specific message before 0017 runs, after 0002-0016 have been committed on the staging copy. `restore.py` unwinds the swap, so the operator's live data is untouched.

## Ties

- **#1110 (architecture.md and file map refresh):** nothing needs folding in. This PR changes one pointer at `docs/architecture.md:280` and adds the file-map entries for files it creates. #1110 should rebase over it and keep the "0014" pointer.
- **#1177 (correctness nits):** nothing needs folding in. Its proposed removal of `jobs.status` must ship as a new numbered migration after 0017. A column-level CHECK doesn't block `ALTER TABLE jobs DROP COLUMN status`. It must regenerate the snapshot, and it must **not** edit `0001_initial.sql:73-76` as its file list suggests: the hash pin will fail.

---

## Self-review checklist

- **Issue → tasks:**
  - Constraint changes as numbered migrations → Tasks 2-4.
  - Explicit SQL instead of regex scraping → Tasks 2-4, with the AST test in Task 4.
  - 0004 column type → Task 5.
  - 0007 comment → Task 6.
  - Acceptance criterion (no regex over migration SQL) → the Task 4 test.
  - Safe live upgrade and fresh equivalence → Task 1 shapes, the Task 2 rollback and FK tests, the verification gate and the operator section.
- **Placeholders:** no `TBD`/`TODO`. The `<…>` tokens appear only in operator commands, following the AGENTS.md topology rule.
- **Consistency:**
  - Migration names 0014-0017 are the same in the tasks, CHANGELOG, README, hash pins and `_PRE_APPLY_CHECKS`.
  - The 35-column `jobs` list matches `tests/fixtures/schema_baseline_fresh.json`'s current `table_info` order.
  - Index names and column lists match the snapshot.
  - No `.sql` file contains PRAGMA or BEGIN.

### Critical Files for Implementation
- <repo>/src/findajob/db/migrate.py
- <repo>/src/findajob/migrations/0001_initial.sql
- <repo>/tests/test_db_migrate.py
- <repo>/tests/fixtures/schema_baseline_fresh.json
- <repo>/src/findajob/web/restore.py
