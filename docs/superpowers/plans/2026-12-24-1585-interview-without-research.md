# Prepare for an interview on a job applied to without research (#1585)

**Summary.** The starting recommendation holds. "Interview scheduled" on an unresearched job records the stage and starts nothing. The Interviewing step then says that findajob must research the company first and what the click pays for, and offers one button. That button starts **one** run of the existing `interview_prep` task kind with a `--research` flag: research in memory, then save the briefing, then the existing notes run. It needs no new task kind, migration, stage claim or prep-queue place. Nothing touches the disk until the research is complete. The save uses exclusive-create files and one conditional `UPDATE`, so it cannot replace a file. Three things go beyond the recommendation:

- a three-way check (research is there / is not there / cannot tell), so an unreadable folder never leads to a second payment;
- the #1586 lock for this task kind, so a restart frees the job in about 10 minutes;
- re-reading the folder path at save time, because several actions can move the folder during a run.

I ran no tests; every claim comes from reading `eec22bf1`. References named `actions.py`, `orchestrator.py` and so on are under `src/findajob/`.

---

## 1. Goal and scope

**Goal.** A user with a job applied to without research can get interview notes, study guide, flashcards and podcast. The user is told about the cost before the click. Stage, applied day, no-reply wait and sent files do not change.

**Not in scope**
- #1584: run research again before drafts exist.
- #1589 in general: the job page's 500 when `companies/` is unreadable, and "Research it" on an unlistable folder. This plan only makes the new button and "Interview scheduled" safe.
- The budget gate that refuses "Interview scheduled" before the stage is recorded (`actions.py:3139-3142`). It affects every job today (question 2).
- Telling the cost before "Interview scheduled" or "Redo the prep pack" on a job that **is** researched.
- The two existing "We couldn't…" sentences (`actions.py:3100`). They break the "findajob" voice but are pinned, approved copy.
- Next steps cards. During the research part, the card says "findajob is writing your interview notes." (`next_steps.py:103`).
- Reusing half-finished research after a failure.

## 2. What the code does today

| Fact | Where |
|---|---|
| "Interview scheduled" launches without looking for a briefing | `actions.py:3113-3180` |
| The run ends with `no_prep_folder` or `no_briefing` and a jargon notice, and the task still reads `succeeded` | `interview/orchestrator.py`, `_run_interview_prep`, `_generate` |
| `rerun-interview-prep` on the older materials page calls the launcher directly, not `request_interview` | `web/routes/materials.py:1265-1323` |
| The pack offers "Write the study guide" and "Make flashcards" whenever a folder exists at `interview`, even without briefing or notes | `web/routes/jobs.py:_prep_pack` |
| "Redo the prep pack" shows at `interview` with no research | same, `can_redo` |
| Phase A deletes its folder on three failure paths, overwrites the undated `JD - ….txt`, moves same-prefix folders, and refuses any stage but `prep_in_progress` | `prep/orchestrator.py:461, 494, 757`; `prep_naming.py`; `_run_prep_phase_a` |
| `find_briefing` returns `None` for a folder that cannot be listed; `_run_can_read_briefing` turns every error into "no" | `prep/briefing.py`; `actions.py:3185` |
| `background_tasks.kind` has a CHECK list, so a new kind needs a table rebuild | `migrations/0019_paused_status.sql:18` |
| The watchdog's lock pass handles prep kinds only | `scripts/watchdog.py:_reap_ended_run` |

Phase A therefore cannot be reused as it is. Only its model calls and its merge step are extracted.

## 3. Design

### 3.1 Is the research there? Three answers

New `prep.briefing.research_state(stored, companies_root) -> "ready" | "missing" | "unknown"`. It lists the folder itself, because `os.path.isdir` and `glob` hide permission errors.

| Situation | Answer |
|---|---|
| No stored path | missing |
| Folder lists, no `*Briefing*.md` or `briefing.md` (a Word file alone does not count, as today) | missing |
| The briefing that readers would pick has text | ready |
| That briefing is empty and no other briefing file has content | missing |
| That briefing is empty but an older one has content | unknown |
| The briefing cannot be opened, or is not UTF-8 | unknown |
| The folder cannot be listed | unknown |
| The folder is gone, `companies/` lists normally, and no folder of that name is at its top level or in `_applied`, `_rejected`, `_waitlisted` or `.stale` | missing |
| The folder is gone, but `companies/` is missing or unreadable, or the name is found elsewhere (a move that stopped half-way) | unknown |

`actions.interview_research_state(db, job)` wraps it and adds a fourth answer, **`speculative`**: an outreach job whose own state is "missing", but whose approved research can be read in `speculative_briefing_folder` or is stored in `speculative_requests.briefing_md`. That research is already paid for. If the speculative folder cannot be read, the answer is `unknown`.

`_run_can_read_briefing` becomes `research_state(...) == "ready"`.

### 3.2 Gates

**`request_interview`** (order otherwise unchanged). After the stage write:

1. Research `missing` or `unknown`:
   - an `interview_prep` task is running: `launch_note="already_running"`;
   - otherwise `launch_note="no_research"` or `"folder_unreadable"`. Nothing is launched.
2. `ready` or `speculative`: posting check, free mode and launch, as today.

The research answer comes before the posting answer, because it is the first thing missing.

**`request_interview_research(db, fingerprint)`** (new, for `POST /jobs/{fp}/interview-research`), in this order:

1. unknown job → `not_found`
2. stage is not `interview`, or the job is archived → `wrong_stage`
3. an `interview_prep` task is running → `already`
4. research `ready` or `speculative` → `already` (nothing is spent; the page now shows the notes button)
5. research `unknown` → `folder_unreadable`
6. real job with a missing posting → `posting_missing`
7. budget → `spend_ceiling`
8. free mode for `"interview_research"` → `free_refused`
9. `_launch_interview_prep_subprocess(db, job, research=True)`; `None` → `already`

It writes nothing but the task row. `ActionResult.outcome` gains `posting_missing` and `folder_unreadable`.

`free_mode.KIND_ROLES["interview_research"]` is the Phase A roles plus the `interview_prep` roles. The start is refused whole, so a run that is known to stop half-way never begins. This is a launch-gate key, not a task kind (`triage` and `discover` are precedents).

**Launcher.** The new keyword puts `--research` before the `--`. `positional_argv` returns only what follows `--`, so the job fields do not move.

### 3.3 The run

The flag is the only thing that lets the script pay for research. A run without it never does.

1. Take the #1586 lock (`scripts/interview_prep.py` calls `run_lock.hold(DB_PATH)`).
2. Read the job again and work out the research state.
   - `ready`: skip to step 7. Nothing is paid twice.
   - `speculative`: copy the approved text (step 6, no model call), then step 7.
   - `unknown`: plain notice, stop.
   - `missing` without the flag: plain notice, stop.
3. Before the first paid call, check that:
   - the job is still at `interview`, not archived, and this task is still `running`;
   - the posting is usable (outreach jobs exempt);
   - the profile and master résumé exist;
   - the target folder is writable.
4. Research, in memory: `company_researcher` → `briefing_writer` (one retry) → `fit_analyst` (one retry). An empty first answer stops here, so the writer never works from nothing.
5. Accept the text at 500 characters or more, the floor the notes already use. A missing recommendation or fit analysis does **not** discard it: the user has applied and paid.
6. Save (3.4), then make the Word copy. A failed Word copy is logged only.
7. For a run with the flag, repeat the stage, archived and task checks. If they fail, stop quietly; the research is kept.
8. Call the existing `_generate(...)` with the folder path just read.

Handled research failures send one notice and raise `SystemExit(1)`, so the task reads `failed`, as Phase A does.

### 3.4 Saving without replacing anything

One function, `interview/research.py:save_briefing`:

```
BEGIN IMMEDIATE
read stage, prep_folder_path; compute research_state
  prep_in_progress     -> rollback, stop (a new prep owns the job)
  ready                -> rollback, use the briefing that is there
  unknown              -> rollback, wait 1 s, try again (5 times), then fail
  missing, folder ok   -> target = that folder
  missing, no folder   -> target = create_prep_folder("companies/_applied", prefix, now)
choose a time stamp for which neither the .md nor the .docx name exists
open(final, "x")       -> reserves the name; an existing file raises
write a dot-named temp file, fsync, os.replace(temp, final)   # over our own empty file only
UPDATE jobs SET prep_folder_path=?, fit_score=COALESCE(?, fit_score),
       probability_score=COALESCE(?, probability_score)
 WHERE id=? AND prep_folder_path IS ? AND stage != 'prep_in_progress'
audit row
COMMIT
```

- For a folder that already exists, the stored path is written back unchanged.
- On an error it removes only the files it created, then calls `rmdir` on a folder it created (which fails if anything else is in it).
- No `rmtree`, no move, no quarantine.
- The write lock alone is not enough. Some movers commit the database first and move the folder second; `_move_folder_to_applied` (`actions.py:2116-2118`) moves first and commits after, and it is reachable (Undo interview, Undo apply, Applied again). A folder found elsewhere reads as "unknown", which is safe for either order. A folder that disappears between the check and the write raises `FileNotFoundError`; that is handled like "unknown": roll back, wait, read the path again, up to 5 tries. The missing folder is never made again at the old path. If the `UPDATE` matches no row, only this run's own file is removed and the save is tried again.
- A new folder's name must be free in `companies/`, `_applied`, `_rejected`, `_waitlisted` and `.stale`, not only in `_applied`: `create_prep_folder` checks one parent, and a later move onto an existing name would nest the folder.

**Why `companies/_applied/`:** the orphan sweep and `quarantine_stale_prep_folders` skip names that start with `_`, so neither can take the folder before it is linked. Later moves work unchanged: Undo apply, Pass from a backup and Undo pass use the folder's base name, and Apply again moves it onto itself.

### 3.5 The page

Computed only at `interview` and only when not archived. The first match wins.

| State | Interviewing step shows |
|---|---|
| Run going, research not there yet | S7 |
| Run going, research there | existing "findajob is writing your interview notes." |
| `unknown` | S6 |
| `missing`, posting missing (real job) | S5; the paste box is on an earlier step |
| `missing` | S2 (S4 first when the newest `interview_prep` task failed or paused) and button S3 |
| research there, no notes | S10 and button S11 → existing `/jobs/{fp}/interview` |
| research and notes there | as today, with "Redo the prep pack" |

"Write the study guide", "Make flashcards" and "Make this episode" show only when research **and** notes are there. Finished documents and episodes always show.

## 4. The required answers

### a. A second click while the research runs

| From | Result |
|---|---|
| Double click | The actions block's click lock does not cover the pack, so the button disables itself. If both posts arrive, `record_start_if_idle` lets one through |
| Another tab | `already`: 303 to the page, which shows S7. No second run |
| Another tab, after the research is saved | `already`, and the page shows the notes. A stale page cannot buy research twice |
| Board "Interviewing" (offered only off `interview`) | "already running" toast |
| Older materials page | `?interview_rerun_error=already_running`, as today |
| Redo | Refused: `interview_prep` is in `FOLDER_TASK_KINDS` |
| Study guide, flashcards, podcast | Not offered; a crafted post gets the existing "need to be ready first" sentence, or today's 404 when there is no folder |

### b. The job changes while the run is going

None of these actions checks for a running interview task, and this plan does not make them. Research that has started is finished and saved, because stopping half-way wastes what was paid. The notes are not started once the job has left `interview`.

| Change | Research | Notes |
|---|---|---|
| Withdrew, They passed, Offer, Undo interview | Saved; the folder does not move | Not started |
| Undo interview, then "Interview scheduled" again | Saved | Continue; the click answers "already running" |
| Undo apply (30 seconds, after Undo interview) moves `_applied/` → `companies/` | Path read at save time. The job then offers "Write my application" from it | Not started |
| … then "Research it" as well | A prep owns the job, so the result is dropped and logged. This is the one case that pays twice; it needs three clicks within 30 seconds of applying | Not started |
| Backup, then Pass, moves to `_rejected/` | Same path rule | Not started |
| Archived | Saved | Not started |

If a move lands after the notes have started, the notes run writes to the old path and fails. That exists today; the user gets N3 and the research is safe.

### c. A restart in the middle

| Killed during | On disk | A retry pays for |
|---|---|---|
| Research calls (nearly all the time) | Nothing | All the research again |
| The save (milliseconds) | At most an empty reserved briefing (reads as "missing"), a dot file, or an unlinked folder in `_applied/`. Never a half-written briefing | The research again |
| After the save | Complete briefing, linked | Only the notes |
| During study guide or podcast | Research and notes | Only what is missing |

- **#1586.** `run_lock.hold` works for this task as it is; it records no claim, unless a prep claims the job just before the lock is taken. The watchdog therefore resets a job for a prep kind only. `_reap_ended_run` must accept the kind. It then fails the task and resets no job. A dead run is cleared in about 10 minutes instead of up to 40. This also helps ordinary notes runs.
- **Age limit.** `KIND_TIMEOUT_MINUTES["interview_prep"]` goes from 30 to 60. Up to five research calls at up to 5 minutes each, plus notes, guide, cards and podcast, can pass 30. Past that limit the page would offer the button while the run is still spending. Killed runs no longer wait for it.
- **No place under the cap of 3, no queue.** A place *is* the `prep_in_progress` stage (`_prep_in_flight`), which this run must never set. Queue rows allow only four actions (CHECK in 0031) and are deleted on a stage change. Each start needs its own click on an interviewing job, and one run per job is guaranteed. Notes runs are uncapped today.

### d. "Never replaces or removes a file"

By construction, see 3.4. Tested by comparing the whole `companies/` tree (names, SHA-256, mtimes) before and after:

- success with a folder holding sent files, `.applied-` snapshots, an undated JD file and an empty briefing;
- failure at each model call, pause at each call, budget stop, failed save, failed Word copy;
- a forced name collision;
- a folder moved during the run.

Every old file must be identical, and the new names must be exactly the expected ones. One deliberate break (`"x"` → `"w"`) must fail the collision test.

### e. Money

- **When:** only after a click on S3 (research and pack) or S11 (notes and pack). "Interview scheduled" on an unresearched job spends nothing.
- **Told before:** S2 lists everything the click pays for.
- **Figure: none.** The approved rule is that the job page shows no cost, and it is pinned (`tests/test_web_job_page.py:219`, `test_web_job_page_copy.py:347`, plus a test that `routes/jobs.py` does not import `cost_rollups`). An honest total is also not available:
  - `role_use_estimate` says that it leaves out web-search charges and repeated calls;
  - a figure needs 30 days of history for up to seven roles on their current models, plus the podcast voice. Users of this button are the least likely to have that.
- With no history, the page says the same thing: it costs money, and what for. Spending shows real amounts afterwards.

### f. One half works and the other does not

| Case | Kept | User sees | Next click |
|---|---|---|---|
| Research done, notes fail | Briefing | N3; page S10 | S11, no research cost |
| Research done, budget ends | Briefing | N4; page S10 | S11, once there is budget |
| Research done, free models pause | Briefing | Existing paused notice; page S10 | S11 |
| Free models pause during research | Nothing | Existing paused notice; page S4 | S3, pays again |
| Research fails | Nothing | N1 or N2; page S4 | S3, pays again |
| Research done, save fails | Nothing | N8; page S4 | S3, pays again |

"Notes without research" cannot happen.

### g. Every entry point

"Posting ok" is assumed unless named.

| Entry point | Missing | Cannot tell |
|---|---|---|
| Job page "Interview scheduled" (applied, reply received, offer) | Records the stage, S1 | Records the stage, S6 |
| Job page, Interviewing step | S2 + S3, or S5 | S6, no button |
| `POST /jobs/{fp}/interview` at `interview` | Launches nothing, S1b | Launches nothing, S6 |
| "Redo the prep pack" | Hidden | Hidden |
| Study guide, flashcards, podcast buttons | Hidden (new); routes refuse as today | Same |
| Paste box | Shows, with new words | Hidden |
| Board "Interviewing" | Records the stage, toast S1t | Records the stage, toast S6 |
| Older materials page, re-run | Button replaced by S12; the post redirects to `no_research` | Same, with S6 |
| `interview_prep.py` started without the flag | Notice N6 | Notice N7 |
| Archived job | Nothing offered | Nothing offered |
| Other applied-onward stages | Nothing offered (as today) | Nothing offered |

**Outreach jobs.** With approved research, "Interview scheduled" behaves as for a researched job: the run copies the research into a new folder at no cost and writes the notes. This fixes today's `no_prep_folder` failure for a message sent from the approved research alone (#1548). With no research anywhere, they get S2 and S3; no posting is needed.

**Unreadable parent folder.** The gates refuse and no money is spent. The page itself still answers 500 until #1589.

### h. Database writes

| Written | Not written |
|---|---|
| `jobs.prep_folder_path`, only when a new folder is made | `stage`, `stage_updated`: the no-reply wait reads the second (`next_steps.py`, `_STAGE_AT`) |
| `fit_score`, `probability_score`, only when parsed (as Phase A) | `updated_at`: `daily_stats.py:51` reads it |
| One `audit_log` row, `field_changed='company_research'`, new value = folder name, `changed_by='user'` | `audit_log` with `field_changed='stage'`: calibration and undo read it |
| `background_tasks`, `cost_log`, `notifications` as usual | `feedback_log`, `apply_flag`, `relevance_score`, `prep_queue`, `raw_jd_text` |

"Interview scheduled" itself still moves the stage, as it does today.

## 5. Wording (agreed 2026-12-24)

| # | Text | Where and when |
|---|---|---|
| S1 | Marked as interviewing. findajob hasn't researched this company yet, so it hasn't started your interview notes. | Job page notice, stage moved |
| S1b | findajob hasn't researched this company yet, so it hasn't started your interview notes. | Same, stage already set |
| S1t | S1 + " Open the job to go on." | Board toast |
| S2 | findajob has to research this company before it can prepare you for the interview. This costs money. One click pays for the research, your interview notes, a study guide and flashcards. | Interviewing step |
| S2p | Same, ending "… a study guide, flashcards and a podcast episode." | When a podcast would be made |
| S2f | findajob has to research this company before it can prepare you for the interview. One click does the research, your interview notes, a study guide and flashcards. | Instead of S2 when the click costs nothing (free models, no podcast) |
| S3 | Research the company and write my notes | The button |
| S3g | Starting… | The button after the click |
| S4 | The last try stopped before it finished. A new try does the research from the start and costs money again. | Above S2, after a failed, paused or killed run |
| S4f | The last try stopped before it finished. A new try does the research from the start. | Instead of S4 when the click costs nothing |
| S5 | findajob has to research this company before it can prepare you for the interview. It needs the job description first. Paste it above. | Interviewing step, no usable posting |
| S6 | findajob can't open this job's folder, so it can't tell whether the research is already done. It started nothing, so you don't pay twice. | Step, notice, toast ("Marked as interviewing. " in front when the stage moved) |
| S7 | findajob is researching this company. After that, it writes your interview notes. | Step, while researching |
| S8a | No job description saved. findajob needs it to research this company for an interview. Paste it here. | Paste box, unresearched, no text |
| S8b | The saved job description is missing or too short. findajob needs the full one to research this company for an interview. Paste it here. | Paste box, unresearched, short text |
| S9 | Job description saved. | After pasting on an unresearched job |
| S10 | Your research is saved, but your interview notes aren't written yet. Writing them costs money. You don't pay for the research again. | Step: research there, no notes |
| S10f | Your research is saved, but your interview notes aren't written yet. | Instead of S10 when the click costs nothing |
| S11 | Write my interview notes | Button for S10 |
| S12 | findajob hasn't researched this company yet. Open the job's page to go on. | Older materials page, linked |
| N1 | The company research stopped because of an error, so your interview notes weren't started. Open the job to try again. A new try costs money again. | Notification |
| N2 | The company research stopped because you reached your monthly AI spending cap. Raise the cap in Settings or wait until next month, then open the job to try again. A new try costs money again. | Notification |
| N3 | Your interview notes couldn't be written because of an error. Your research is kept. Open the job to try again. | Notification; replaces `empty_or_short_output…` |
| N4 | Your interview notes stopped because you reached your monthly AI spending cap. Your research is kept. Raise the cap in Settings or wait until next month, then open the job to try again. | Notification |
| N5 | Your interview notes couldn't start because your profile or your master résumé is missing. Add it under Your profile and search files, then open the job to try again. | Notification; replaces `missing_files…` |
| N6 | Your interview notes couldn't start because findajob hasn't researched this company yet. Open the job to go on. | Backstop; replaces `no_prep_folder…` and `no_briefing…` |
| N7 | Your interview notes couldn't start because findajob can't open this job's folder. Nothing was spent. | Notification |
| N8 | The company research couldn't be saved in this job's folder, so your interview notes weren't started. Open the job to try again. A new try costs money again. | Notification |
| N1f, N8f | N1 and N8 without "A new try costs money again." | When the click costs nothing |

Reused unchanged: "Your monthly budget is used up.", the free-mode sentences, the paused notice, and the notification titles.

## 6. Files

| File | Change |
|---|---|
| `src/findajob/prep/briefing.py` | `research_state` |
| `src/findajob/prep/orchestrator.py` | Extract the model calls and merge as `research_company(...)` (no file or job write); Phase A calls it |
| `src/findajob/interview/research.py` | New: checks, `save_briefing`, speculative copy |
| `src/findajob/interview/orchestrator.py` | Flag, order of steps, plain notices |
| `src/findajob/actions.py` | States, gates, launcher flag, paste rule |
| `src/findajob/background_tasks.py` | Timeout 60; `LOCKED_TASK_KINDS` |
| `src/findajob/web/cron_registry.py`, `ops/scheduled-jobs.yaml` | Descriptions that say "interview prep > 30 min" become 60 |
| `src/findajob/llm/free_mode.py` | `KIND_ROLES["interview_research"]` |
| `scripts/interview_prep.py`, `scripts/watchdog.py` | Hold the lock; accept the kind |
| `src/findajob/web/job_actions.py`, `web/routes/jobs.py`, `templates/jobs/_pack.html` | Words, route, states |
| `web/routes/board_actions.py`, `web/routes/materials.py`, `templates/materials/folder.html` | Refusals |

**Shared with open PR #1610** (build on `main` after it merges):

- `src/findajob/actions.py`
- `CHANGELOG.md`
- `docs/architecture.md`, `docs/architecture/{board-lifecycle,file-map,web-frontend}.md`
- `docs/usage.md`
- `tests/test_web_cross_site.py`, `tests/test_web_htmx_guard.py`

In `actions.py`, the hunks I read rewrite the archive section around lines 634-840; ours are around 2013 and 3083-3315. The conflict risk is low there, and higher in the "Gate functions" list of `board-lifecycle.md`.

**Migration:** none. #1610 takes 0032, so the next free number is 0033.

## 7. Tasks

Each task: write the named tests, see them fail, implement, see them pass, commit. Run `uv run pytest <files> -q`, expecting all to pass.

**Task 1. Tell "not there" from "cannot tell"** (`prep/briefing.py`)
- [ ] New `tests/test_research_state.py`: `test_each_folder_state` (every row of 3.1), `test_an_unlistable_folder_is_unknown`, `test_a_folder_found_elsewhere_is_unknown`, `test_a_missing_companies_folder_is_unknown`, `test_a_moved_layout_still_resolves`. Fake the `OSError`, because CI may run as root.
- Commit: `feat(interview): tell missing research from research that cannot be read (#1585)`

**Task 2. Extract the research calls** (`prep/orchestrator.py`)
- [ ] First pin Phase A in new `tests/test_research_company.py`: `test_phase_a_calls_the_same_roles_in_order`, `test_phase_a_writes_the_same_briefing`, for real and outreach jobs.
- [ ] Extract. Add `test_it_touches_no_file_and_no_job`, `test_empty_sources_stop_before_the_writer` (new callers only), `test_a_missing_fit_analysis_keeps_the_briefing`.
- [ ] `run_role` stays a name in this module, because existing tests patch it there. All existing prep tests pass unedited.
- Commit: `refactor(prep): make the company research callable without a prep (#1585)`

**Task 3. Save a briefing safely** (`interview/research.py`)
- [ ] New `tests/test_interview_research_save.py`: `test_a_new_folder_is_made_under_applied`, `test_an_existing_folder_gains_only_the_briefing`, `test_no_existing_file_changes`, `test_a_name_collision_takes_the_next_second`, `test_a_moved_folder_is_followed`, `test_a_folder_moved_before_its_commit_is_followed`, `test_a_folder_that_disappears_during_the_save_is_retried`, `test_a_new_name_is_free_in_every_holding_folder`, `test_an_unreadable_folder_saves_nothing`, `test_a_new_prep_wins`, `test_a_failed_update_removes_only_its_own_files`, `test_only_the_allowed_columns_change`, `test_the_watchdog_and_quarantine_leave_the_folder`, `test_undo_apply_and_pass_can_move_it`.
- Commit: `feat(interview): save research without touching existing files (#1585)`

**Task 4. The run** (`interview/orchestrator.py`, `interview/research.py`, launcher)
- [ ] New `tests/test_interview_research_run.py`: `test_research_then_notes`, `test_without_the_flag_nothing_is_researched`, `test_existing_research_is_not_bought_again`, `test_missing_candidate_files_stop_before_any_call`, `test_an_unwritable_folder_stops_before_any_call`, `test_research_failure_is_failed_with_one_notice`, `test_notes_failure_keeps_the_research`, `test_budget_stop_in_each_half`, `test_a_pause_in_each_half`, `test_a_job_that_left_interviewing_gets_no_notes` (each change in 4b), `test_approved_outreach_research_is_copied_at_no_cost`, `test_stage_and_dates_do_not_change`, `test_notices_are_plain`.
- [ ] Update `test_interview_prep_free_mode.py`, the registry in `test_free_mode_callers.py`, and any test pinning the old notice bodies.
- Commit: `feat(interview): research the company first when asked to (#1585)`

**Task 5. Restart and age limit** (`background_tasks.py`, `scripts/interview_prep.py`, `scripts/watchdog.py`, `run_lock.py` docstring)
- [ ] `tests/test_watchdog_ended_prep.py`: `test_an_ended_interview_run_is_failed_and_moves_no_job`, `test_a_live_interview_run_is_left_alone`. Change `test_a_task_of_another_kind_is_not_touched` (line 514) to use `podcast`.
- [ ] `tests/test_prep_run_lock.py`: `test_the_interview_script_holds_the_lock_before_any_paid_call`.
- Commit: `fix(interview): free a run that a restart stopped within minutes (#1585)`

**Task 6. Gates** (`actions.py`, `free_mode.py`)
- [ ] `tests/test_actions_gates_prep.py`: `test_interview_without_research_records_the_stage_only`, `test_interview_with_an_unreadable_folder_launches_nothing`, `test_outreach_with_approved_research_launches`, `test_interview_research_gate_order` (each refusal in 3.2), `test_a_second_research_click_starts_nothing`, `test_two_connections_start_one_run`. Existing launch tests need a seeded briefing.
- [ ] `tests/test_free_mode_launch_gate.py`: `test_interview_research_covers_both_halves`.
- [ ] `tests/test_routes_spend_ceiling_launch_gate.py`: seed briefings where needed.
- [ ] `tests/test_paste_posting.py`: update `test_the_box_shows_only_when_the_run_reaches_the_model` (`none`, `gone`, `no_briefing`, `empty_briefing` now show the box; `not_text` does not), `test_a_folder_error_means_no_box_and_the_page_still_loads`, `test_the_interview_notice_names_the_box_only_when_it_shows`.
- Commit: `feat(interview): start research for an interview only on its own click (#1585)`

**Task 7. Job page and route** (`job_actions.py`, `routes/jobs.py`, `_pack.html`)
- [ ] New `tests/test_web_interview_research.py`: `test_each_state_of_the_step` (every row of 3.5), `test_the_cost_is_said_with_the_button`, `test_no_generate_button_without_notes`, `test_the_click_starts_one_run_and_keeps_the_origin`, `test_each_refusal_has_its_sentence`, `test_an_archived_job_offers_nothing`, `test_a_get_starts_nothing`. Run `assert_plain` on every state.
- [ ] Inventories for the new unsafe route: `PLAIN_FORM_ROUTES` in `tests/test_web_htmx_guard.py`; `JOB_ROUTE_STAGES` (`"interview-research": "interview"`) and `EXPECTED_JOB_ROUTES` in `tests/test_web_cross_site.py`. The default seed (usable posting, no folder) is already a job the route would accept.
- [ ] `FREE_KINDS["free_interview_research"]` in `job_actions.py`, and its pin in `tests/test_job_actions.py:820`. Update pack tests in `test_web_job_page.py` that seed no notes.
- Commit: `feat(job-page): offer research for an interview, with its cost said first (#1585)`

**Task 8. Board and older materials page**
- [ ] `tests/test_board_actions.py`: `test_interview_without_research_toasts_and_launches_nothing`.
- [ ] `tests/test_materials_interview_rerun.py`: `test_rerun_without_research_launches_nothing`, `test_the_button_is_replaced_without_research`; seed briefings in its launch tests.
- Commit: `fix(interview): the older pages no longer start a run that cannot work (#1585)`

**Task 9. Docs** (section 8). Commit: `docs: interview prep for a job applied to without research (#1585)`

**Task-kind registries.** No kind is added, so nothing new to register. Had we added one: the CHECK constraint (table rebuild), `KIND_TIMEOUT_MINUTES`, the list at `tests/test_background_tasks.py:309-322`, `FOLDER_TASK_KINDS`, a watchdog reaper, the job page poller, `next_steps._IN_FLIGHT_KINDS`, the schema fixtures.

## 8. Documentation Impact

| File | Change |
|---|---|
| `docs/architecture/board-lifecycle.md` | Generator list (30/40-minute text, lock); Interviewing and re-run rows; gate list, order table and job-page route table; #1575 section (box also for unresearched jobs); new section on this run |
| `docs/architecture/web-frontend.md` | Interviewing step states, new route |
| `docs/architecture/file-map.md` | New module and test files |
| `docs/architecture/find-prep-learn.md` | The company research step names `research_company()` |
| `docs/usage.md` | "What you can do with a job"; "Interview prep" paragraph (line 437) |
| `CHANGELOG.md` | New entry. Also correct the unreleased #1575 entry, which says such a job has no paste box |
| Docstrings | `run_lock.py`, `scripts/watchdog.py`, `scripts/interview_prep.py`, `actions.py` |
| `README.md`, `AGENTS.md`, `docs/getting-started/` | None |

## 9. Acceptance criteria

| Criterion | Tasks |
|---|---|
| Design agreed before building | Sections 3 to 5, before Task 1 |
| Such a job can get notes, study guide, flashcards and podcast | 4, 6, 7 |
| No money spent without the user having been told | 4 (flag), 6, 7 |
| Stage, applied day, no-reply wait unchanged | 3, 4 |
| Sent materials never changed or removed | 3, 4 |
| The page does not offer interview prep before it is possible | 7, 8 |
| Wording agreed, docs in the same PR | Section 5; 9 |

## 10. Verification gate

- [ ] The four CI commands in `AGENTS.md` pass.
- [ ] The deliberate breaks fail a test: `"x"` → `"w"`; `unknown` treated as `missing`; path read at start instead of at save; launch without the flag still researching; the second state check removed.
- [ ] On a test instance with a small budget, on fictional jobs: applied from New → Interview scheduled (no spend) → button → research and notes. Then a restart during the research, a second click, and an unreadable folder.
- [ ] Screenshots of each state in 3.5, light and dark.
- [ ] `git diff origin/main --stat -- src/findajob/migrations/` is empty.

**Self-review checklist:** every row of 4g has a test; no string outside section 5; no placeholder text; new `ActionResult` outcomes are handled by the job page's `_OUTCOME_CODES` and by the board.

## 11. Decisions (2026-12-24)

1. No amount is shown.
2. The word "cost" is allowed on the job page in S2, S4 and S10 only. "$" stays banned in every state, and "cost" in every other state; both are pinned.
3. "Interview scheduled" refused when the budget is used up is a separate issue.
4. Research is not offered at Applied, before an interview exists.
5. The 60-minute limit is reasoned from call time limits, not measured, and the docs say so.
6. The one case that pays twice (4b) is accepted and named in the PR text.

## 12. Not verified

- How long a full run takes in practice; the 60-minute limit is reasoned from call timeouts.
- How the board's error helpers treat the new `launch_note` values (Task 8 covers it).
- The other open PR, #1609, was not checked for shared files.
- The exact set of existing tests that need a seeded briefing.

## 13. What was checked after the design was written, and what changed

Read in the code at eec22bf1, no tests run: the lock (`run_lock.hold` works for a job that is not at a prep claim and records no claim of its own, so the watchdog fails the task and resets no job); `_reap_ended_run` and its kind check; `create_prep_folder`; `positional_argv`; the task time limits; the interview run and launch gate; the paste rule; the movers named in 3.4; the cost-word tests; the sweeps' skip of `_` folders. Every string in section 5 passes `tests/plain_copy.py`. The other claims are the plan agent's and are checked again in each task; section 12 stands, except that #1609 is now checked: it shares only `CHANGELOG.md`.

**13.1 Free mode.** "This costs money" is false when every model the click uses is free and no podcast would be made. The free texts (S2f, S4f, S10f, N1f, N8f) then show. When any part is paid, or findajob cannot tell, the paid text shows. The test reads the roles of `free_mode.KIND_ROLES["interview_research"]` (or `"interview_prep"` for S10) and `gemini_key_usable()`, through one small public helper in `free_mode`. Tests: `test_free_models_say_nothing_about_cost`, `test_a_paid_podcast_or_an_unknown_model_says_it_costs_money` (Tasks 4, 6, 7).

**13.2 The word "cost" on the job page is allowed in the new states.** The rule is that the job page shows no cost (`tests/test_web_job_page_copy.py:349`, `tests/test_web_job_page.py`). S2, S4 and S10 are an exception for the new states only: the sentence is allowed, a "$" figure is not. The rule stays for every other state. The existing `_interviewing` test job has research and notes, so its ban still holds unedited.
