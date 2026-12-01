# Plan: #1413, close the prep-guard gaps

Branch `feature/1413-…`, base `origin/main` at `906941d5`. The plan follows [`docs/superpowers/README.md` § Plan structure](../README.md#plan-structure). The foreman ruled that every scope item below is in. Line references are to `906941d5`.

## Goal + scope

**Goal.** No user action and no watchdog step moves, deletes or rewrites a prep folder while a prep run still writes into it. Every job action refuses a source stage that no page offers it from. Four mechanisms do this:

1. The watchdog stops a reaped prep run whatever stage its job is at, and a run whose task is no longer `running` never writes to the database. A task that is not `running` then means that no prep process writes for that job (A).
2. The stage write of apply, waitlist, reject, offer, withdraw, interview and reactivate is one conditional `UPDATE` with two conditions: the stage the function read, and no running `prep` or `prep_phase_b` task for the job. The folder moves only for the caller whose write landed (B). The prep claim (`claim_prep_slot`) uses the same two conditions from the other side (C).
3. Continue prep, Redo (regenerate), Research from a later stage and the file editor refuse while a prep task of the job runs. The board cells and the materials page hide the buttons the server would refuse (C).
4. Each `request_*` function accepts the union of the stages where the board, the job page or the materials page shows its button. Every other source stage returns `wrong_stage` before any write (D).

Also in scope:
- the OpenRouter callback address comes from `FINDAJOB_WEB_URL` when it is set (E);
- a test that fails if the `_LEAVES_APPLIED` change is reverted (F);
- the docs and CHANGELOG (G).

**Not in scope.**
- `ops/entrypoint.sh`'s `--forwarded-allow-ips="*"` (listed in the issue as "pre-existing, noted for triage"). It is not touched here.
- Inserting the task row in the claim transaction (the known residual at `board-lifecycle.md:155`). That belongs to #1164.
- Retiring `/materials/` (#1406). Until then this plan counts the materials page as a UI that shows buttons.
- The job page's panel logic (`web/job_actions.build_panel`). It already hides folder-moving buttons while prep runs (`job_actions.py:315-319`). This plan only adds tests that pin that.
- No migration, no new environment variable, no new config key. `FINDAJOB_WEB_URL` exists already; its meaning widens (Task 6).

## Global constraints (every task)

- **The repo is PUBLIC.** No host names, deployment paths, people or instance names in code, comments, docs, test data or commit messages. Use `example.org` / `example.com` hosts in tests. Comments state intent, not history ("refuses while a prep task runs", not "fixed the bug where…").
- **User-facing strings.** Any new or changed string the user can see must already be listed verbatim in [User-facing strings](#user-facing-strings). If a task finds it needs another one, stop and report; do not invent copy.
- **Setup, once per worktree:** from the worktree root (`cd "$(git rev-parse --show-toplevel)"`), run `uv sync --extra dev`.
- **Venv trap.** Before trusting any test result, run `uv run python -c "import findajob; print(findajob.__file__)"`. It must print a path under the worktree's own `src/`. If it does not, run pytest with `PYTHONPATH="$(git rev-parse --show-toplevel)/src"` and check again.
- **Testing.** Run focused tests only: `uv run pytest tests/test_x.py -q -rf`. Run one pytest process at a time, in the foreground. **Never run the full suite**; it needs a slot from the coordinator (see the Verification gate). `uv run ruff check src/ scripts/ tests/`, `uv run ruff format --check src/ scripts/ tests/` and `uv run mypy src/findajob/` are always fine.
- **Existing tests.** If a focused run shows an existing assertion that this plan deliberately inverts, the task names it, and you update it as described. Any other failing existing test must be reported, not rewritten.
- **Git.** Add named files only (`git add path/a path/b`), never `git add -A` or `git add .`. Delete nothing by glob. Before each commit, run `git branch --show-current` and check that it starts with `feature/1413`. Every commit message ends with these two lines:

  ```
  Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>
  Claude-Session: https://claude.ai/code/session_01XwDyUBFNtDVeCnYQi7tNxE
  ```
- **Migrations are append-only.** Nothing here needs one. If a task seems to need a schema change, stop and report.

## Design decisions

### D1. The watchdog stops the run; a failed task never writes (A)

Today `stop_prep_process` (`scripts/watchdog.py:78-108`) signals only when the job's stage is `prep_in_progress`. A `--phase=all` run (launched by `/regenerate` and `/reactivate-and-prep`) records `kind='prep'` but runs its Phase B with the row at `briefing_ready`.
- At 60 minutes, `reap_prep` fails that run's task and leaves the process running.
- `actions.prep_is_running` then returns False, and Apply, Waitlist or Reject moves the folder while Phase B still writes into it.
- The orchestrator does this on purpose: Phase B of a `--phase=all` run passes `require_running=False` to `prep_run_guard` (`src/findajob/prep/orchestrator.py:1083`, `:1230`), so a reaped run keeps its result.

New rule:
- **The stage no longer gates the stop.** `stop_prep_process` signals the recorded PID's process group when three things hold:
  - (a) the PID leads its own group;
  - (b) its `/proc` argv runs `prep_application.py` for this job id (both unchanged);
  - (c) **no newer `prep` or `prep_phase_b` task exists for the job**. A newer task means a newer run owns the job, and its process must never be signalled through an old PID.
- **A run whose task is not `running` never writes.** Both orchestrator sites pass `require_running=True`.
  - A `--phase=all` run that the watchdog reaped in Phase B is killed, and its result is never written.
  - The job stays at `briefing_ready` with the briefing kept. Its newest task is `failed`, so the job page shows "Your drafts stopped before they finished." and **Finish my drafts** (`job_actions.interrupted_prep`).
- **The stop can fail.** It cannot be sent when no PID was recorded (`prep_pid_backfill_failed`), when the PID no longer matches, or when the signal raises `PermissionError`. The task is still failed, and the run token then refuses every database write from that run. Its file writes are not stopped. This is the residual, and it is documented.
  - The orchestrator installs no SIGTERM handler (checked: no `signal.` use under `src/findajob/prep/` or in `scripts/prep_application.py`), so the default action ends the process at once. `reap_prep` signals before it calls `record_failed`.

### D1b. A live `--phase=all` run in Phase B gets more time, up to a hard cap (foreman ruling, keeps #1319)

#1319 chose to keep the result of a `--phase=all` run that passes 60 minutes in its Phase B. D1 alone would kill that run and lose its paid drafts. Instead:
- In `reap_prep`, a stuck `kind='prep'` row is **left `running` and not signalled** when all of these hold:
  - the job's stage is `briefing_ready` (the run is in Phase B);
  - the run is younger than `PREP_PHASE_ALL_HARD_CAP_MINUTES = 120` (new constant in `src/findajob/background_tasks.py`, next to `KIND_TIMEOUT_MINUTES`);
  - `_is_this_jobs_prep(pid, job_id)` passes and the PID leads its own group (the same checks the stop uses);
  - no newer `prep`/`prep_phase_b` task exists for the job.
  Log `watchdog_prep_extended` (job_id, task_id, pid, age_minutes) once per sweep for that row.
- The job stays blocked (the task is `running`, so every guard refuses), and the run's own writes land, so its result is kept.
- Past the cap, or when any check fails (dead or reused PID, no PID), D1 applies: stop, fail the task, refuse later writes.
- Liveness only ever **extends** the block. It never frees the folder early, so a wrong liveness reading cannot move a folder under a live run. PID reuse is bounded by the cap.
- Out of scope: a Phase A run at `prep_in_progress` and a `prep_phase_b` task keep the 60-minute stop.

### D2. Gap 2: accept the false refusal, bounded by the reaper (recommendation)

A task row stays `running` with no live process only after a hard kill: an OOM kill, a container restart during a run, or SIGKILL. Until the watchdog reaps it, every guard below treats the job as busy:
- Apply, Waitlist and Reject;
- after this plan, also Continue prep, Redo and the file editor.

The wait is at most about 70 minutes: the 60-minute ceiling plus the 10-minute sweep. Both pages say so plainly ("findajob is still working on this job…"), and the board shows "Prep…".

**Recommendation: keep the reap rule and document the wait.** Reasons:
- A false "still working" is safe and clears itself. An early reap that misjudges a live run would reopen the folder-move hazard this issue closes.
- The only early-reap signal available is `/proc/<pid>`. It means something only when the watchdog shares the web app's PID namespace. That is true in today's single container, but nothing documents or tests it, and a run started by another process tree would look dead.
- Only a hard kill reaches this state, and every recovery path still works once the row is reaped. The cost is the recovery clicks (Continue, Redo) waiting up to about 70 minutes on that one job.

A possible follow-up, not in this plan: fail every `running` prep task when the container starts, since a restart kills every child.

### D3. One "a prep task of this job is running" predicate (B, C)

Add `running_prep_sql(job_ref: str) -> str` to `src/findajob/background_tasks.py`, next to `prep_run_guard` (`:112-138`). It returns
`EXISTS (SELECT 1 FROM background_tasks WHERE job_id = <job_ref> AND status = 'running' AND kind IN ('prep', 'prep_phase_b'))`. The kinds come from `PREP_TASK_KINDS` (`:61`), written in the same way as `prep_run_guard` (`:132`). Callers:
- `actions.prep_is_running` (`actions.py:1516-1534`): keep the `prep_in_progress` short-circuit, then `SELECT <running_prep_sql('?')>` with `(job_id,)`;
- the guarded stage writes (D4) and the claim (D5): `AND NOT <running_prep_sql('jobs.id')>`;
- the dashboard row SELECTs (Task 4): `<running_prep_sql('jobs.id')> AS prep_running`.

### D4. The guarded stage write (B)

- Add `class StageMoved(Exception)` to `actions.py`, with the docstring "A guarded stage write matched no row: the stage changed, or a prep run started, since the caller read the row."
- Add a keyword-only `expect_stage: str | None = None` to three primitives:
  - `_transition_stage` (`actions.py:1376-1399`);
  - `handle_rejection` (`:110-198`, the stage `UPDATE` at `:133-135`);
  - `handle_waitlist` (`:271-328`, the `UPDATE` at `:285`);
  - `handle_reactivate` (`:331-380`, the `UPDATE`s at `:360-363` and `:367`). Task 2 wires it into `request_reactivate`.
- When `expect_stage` is given:
  - the primitive's first stage `UPDATE` adds `AND stage=? AND NOT <running_prep_sql('jobs.id')>`, with `expect_stage` as the parameter;
  - if `cur.rowcount == 0`, it calls `conn.commit()` (releasing the no-op transaction, as `reset_prep_to_scored` does at `:451-453`) and raises `StageMoved`. Nothing else has been written at that point.
- With `expect_stage=None`, behaviour and SQL are unchanged. The primitives' other callers (watchdog, ingest, rejections review, orchestrator) do not pass it.
- `expect_stage` is used only with `deferred_fs=None`. Assert that at the top of `handle_rejection` and `handle_waitlist`: `assert expect_stage is None or deferred_fs is None`.
- Add `_missed_write(db, job_id, target) -> ActionResult`. It re-reads `stage`, then returns:
  - `prep_running` (with the current stage) when `prep_is_running` is now true;
  - `already` when the stage is now `target`;
  - otherwise `wrong_stage` with the current stage.
- `request_apply`, `request_waitlist` and `request_reject` pass `expect_stage=job["stage"]` and catch `StageMoved` → `_missed_write`. The folder move (`_move_folder_to_applied`, or the move inside the primitive) runs only after a write that landed. Task 5 does the same for `request_offer`, `request_withdraw` and `request_interview`.

### D5. The prep claim, made consistent (C)

`claim_prep_slot` (`actions.py:1210-1275`) gets two more conditions in its one `UPDATE`:
- `AND stage = ?`, bound to `audit_old_value`. Every caller already passes the stage it read: `request_prep` (`:1697`), `request_continue_prep` (`:1770`), `_execute_regenerate` (`:1482`) and `request_reactivate_and_prep` (`:1864`). Checked. A claim can then never succeed from a stage the caller did not see, and its audit row's `old_value` is always true. Without it, a reject that commits between `request_prep`'s read and its claim would be pulled into prep while the reject's folder move runs (the claim's `exclude=True` list does not contain `rejected` or `waitlisted`).
- `AND NOT <running_prep_sql('jobs.id')>`.

On a miss, the disambiguation becomes:
1. `"prep_running"` when `running_prep_sql` is true for the job;
2. else `"queue_full"` at the cap;
3. else `"invalid_stage"`.

`_claim_outcome` (`:1621-1641`) maps `"prep_running"` to `ActionResult("prep_running")`. The docstring's return list gains the new value.

### D6. Allowed source stages (D)

The rule: each set is the union of the stages where any page shows the button today (board, job page, materials page), plus a repeat click on the target stage, which stays idempotent. Every other stage gets `wrong_stage` before any write. The constants go in `actions.py` next to `APPLIED_ONWARD_STAGES` (`:1645-1653`).

| Function (constant) | Board shows it at | Job page (`build_panel`) shows it at | Materials page | Allowed source stages | Same-stage repeat |
|---|---|---|---|---|---|
| `request_prep` (`PREP_FROM`) | `scored`, `manual_review` (`_status_cell.html:37-39`) | `scored` without a briefing, `manual_review` ("Research it", `job_actions.py:259-283`) | — | `scored`, `manual_review` | `prep_in_progress`, `briefing_ready`, `materials_drafted` → `already` (`briefing_ready` is new here: research is done, so a stale "Research it" is a no-op, not an error) |
| `request_apply` (`APPLY_FROM`) | `briefing_ready`, `materials_drafted` (`:50-56`) | `scored` with a briefing, `briefing_ready`, `materials_drafted` (`:263-275`) | — | `scored`, `briefing_ready`, `materials_drafted` | `applied` → `already` (unchanged) |
| `request_waitlist` (`WAITLIST_FROM`) | dashboard stages except `prep_in_progress` (`:45-47`); Review tab `manual_review` (`:94-99`) | `scored`, `briefing_ready`, `materials_drafted`, `manual_review` ("Later") | — | `scored`, `manual_review`, `briefing_ready`, `materials_drafted` | `waitlisted` → `already` |
| `request_reject` (`REJECT_FROM`) | reject cell on Dashboard, Review, Waitlist and Fallback tabs (`_job_row.html:21-23`, `_reject_cell.html:19-24`); Archive `scored` (`_archive_actions_cell.html:20-49`) | all of `_PRE_APPLICATION` plus `withdrawn_fallback` ("Pass", `job_actions.py:256-321`) | briefing gate: `briefing_ready`, `scored` with a briefing (`folder.html:62-100`) | `scored`, `manual_review`, `briefing_ready`, `materials_drafted`, `waitlisted`, `withdrawn_fallback` | `rejected` → `already` |
| `request_interview` (`INTERVIEW_FROM`) | Applied tab `applied`, `offer` (`_status_cell.html:79`) | `applied`, `response_received`, `offer` (`job_actions.py:323-337`) | (re-run uses its own route) | `applied`, `response_received`, `interview`, `offer` | `interview` stays allowed: it is the documented #1171 refresh, pinned by `tests/test_board_actions.py:1534-1622` |
| `request_offer` (`OFFER_FROM`) | `applied`, `interview` (`:81`) | `applied`, `interview`, `response_received` | — | `applied`, `response_received`, `interview` | `offer` → `done`, no write (unchanged, `actions.py:2077-2079`) |
| `request_withdraw` (`WITHDRAW_FROM`) | `applied`, `interview`, `offer` (`:82`) | `applied`, `response_received`, `interview`, `offer` | — | `applied`, `response_received`, `interview`, `offer` | `withdrawn` → `already` |
| `request_regenerate` | `materials_drafted` (`:40-42`; `prep_in_progress` → `already`) | `materials_drafted` | **every stage with a folder except `prep_in_progress`** (`folder.html:187-202`) | unchanged: everything but `prep_in_progress` and `APPLIED_ONWARD_STAGES` | `prep_in_progress` → `already` |

The other `request_*` functions already check their source stage (continue prep, reactivate, un-*, withdraw as fallback, not selected, promote, mark as fallback, promote from fallback, change-reason, reattribute) and do not change.

Why the materials page counts: it still offers Redo at every non-prep stage and the briefing gate's Continue and Reject. The ruling's invariant ("nothing a user can click today starts failing") would break if it were left out. As a result, D adds no stage refusal to `request_regenerate`; gap 3's running-prep refusal still applies to it. See Open question 1.

### D7. Gate order after this plan

A refusal still comes before any write.
- **Apply, Waitlist, Reject:** not found → already → prep running → wrong stage (D6) → guarded write (D4) → folder move. Prep running comes before wrong stage so that a `prep_in_progress` row keeps today's `prep_running` answer (`tests/test_actions_gates_transitions.py:184-197`).
- **Offer:** not found → `offer` is `done` → wrong stage → guarded write.
- **Withdraw:** not found → already → wrong stage → guarded write → notify.
- **Interview:**
  - default order: not found → wrong stage → spend → guarded move to `interview` if needed → free → launch;
  - board order (`refusals_first=True`): spend → not found → wrong stage → the rest.
- **Prep:** not found → already (`prep_in_progress`, `briefing_ready`, `materials_drafted`) → wrong stage (applied onward, or not in `PREP_FROM`) → resurface → spend → free → claim (`from_stages=PREP_FROM`, inclusive).
- **Continue prep:** prep running comes right after `already`, in both orders.
- **Regenerate:** prep running comes right after `already`, in both orders, before applied onward.
- The claim repeats the running-prep check (D5), so a run that starts after the early check still loses.

## User-facing strings

These go to the operator for approval before any commit that uses them. Nothing else visible changes.

**Reused sentences, shown in a new place**

1. **Board toast** when Continue prep or Regenerate is refused because a prep run of the job is still going. The text is the job page's approved `NOTICES["prep_running"]`, sent as the 409 `detail` with `TOAST_DETAIL_HEADER`, so `htmx_errors.js` shows it:
   > findajob is still working on this job. Try again when it finishes.

**Existing labels, shown in more states (no new words)**

2. **Board Dashboard status cell**, when a prep task of the job is running at any stage (today: only at `prep_in_progress`):
   - it shows the existing **Prep…** label instead of the "📋 Briefing ready" link;
   - it hides **Flag for Prep**, **Waitlist** and **Applied** / **Sent Outreach**.
3. **Board reject cell**: in the same state it shows the existing inert "—" with the existing title "Prep is running — reject after it finishes."
4. **Materials page** (`/materials/{fp}`): in the same state it shows the existing disabled **⟳ Prep in progress…** button instead of **⟳ Regenerate**, and hides the briefing gate's Continue and Reject forms.

**New board refusal sentence (approved by the foreman 2026-12-01; supersedes seven per-action details in an earlier draft).** One sentence for every board `wrong_stage` refusal from Apply, Waitlist, Reject, Offer, Withdraw, Interviewing, and Flag for Prep (at a stage that is not applied-onward), sent as the 409 `detail` with `TOAST_DETAIL_HEADER` so `htmx_errors.js` shows it. A stale page or a direct POST is the only way to reach it:

5. > This job has changed since the page loaded. Reload the page to see what you can do now.

Define it once as `WRONG_STAGE_TOAST` in `src/findajob/web/routes/board_actions.py` (next to the other toast text) and use it at every `wrong_stage=` site below. The applied-onward Flag for Prep case keeps "Not available after the job is marked applied".

**Unchanged**

- The job page needs no new string: `wrong_stage` → the existing "This job changed since the page loaded. Here's where it is now.", and `prep_running` → the existing sentence in item 1.
- The file editor's 409 keeps its existing detail, "prep is regenerating this folder; try again in a few minutes".
- The materials routes answer with redirects, not text.

## Tasks

Run each task as: test first, then code, then the focused run with `-rf`, then the commit. Tasks 1-5 (scope A-D) touch concurrency and locking and are reviewed together (see the Verification gate). Run the tasks in order.

### Task 1. The watchdog stops a reaped prep run in any stage, and a failed task never writes (A)

**Hand over with this task:** Give the implementer this task plus [Global constraints](#global-constraints-every-task), [D1](#d1-the-watchdog-stops-the-run-a-failed-task-never-writes-a) and [D1b](#d1b-a-live---phaseall-run-in-phase-b-gets-more-time-up-to-a-hard-cap-foreman-ruling-keeps-1319).

**D1b overrides the first test bullet below.** Do NOT invert `test_reap_prep_leaves_a_phase_all_run_in_its_phase_b_running`: under D1b a live run under the cap is still left running. Keep it (make its age explicit, e.g. 61 minutes, and assert the task is still `running` and nothing was signalled). Instead add:
- `test_reap_prep_stops_a_phase_all_run_past_the_hard_cap`: same setup at age 121 minutes → `signalled == [4242]`, task `failed`, stage still `briefing_ready`.
- `test_reap_prep_fails_a_phase_all_run_whose_process_is_gone`: same setup at 61 minutes with no matching argv (or `pid=None`) → nothing signalled, task `failed`.
- `test_reap_prep_extends_only_at_briefing_ready`: a live matching run at `prep_in_progress`, 61 minutes → stopped and reset to `scored` exactly as today.
- `test_reap_prep_does_not_extend_when_a_newer_run_exists`: a live matching old `prep` task at `briefing_ready`, 61 minutes, plus a newer `prep_phase_b` task → old task `failed`, nothing signalled.
In `reap_prep`, read the stage and the task's age (`started_at`, naive UTC) and apply D1b before calling `stop_prep_process`. Log `watchdog_prep_extended` as D1b says. `reap_prep_phase_b` is unchanged by D1b.

**Files**
- modify `scripts/watchdog.py`
- modify `src/findajob/prep/orchestrator.py`
- modify `src/findajob/background_tasks.py` (docstring, plus the `PREP_PHASE_ALL_HARD_CAP_MINUTES = 120` constant from D1b)
- modify `tests/test_watchdog.py`
- modify `tests/test_prep_phase_split.py`

**Steps**
- [ ] Tests first, in `tests/test_watchdog.py`. Use the existing helpers `_insert_job`, `record_start(..., pid=4242)`, `_backdate_task` and `_fake_process`; see `test_reap_prep_signals_nothing_unless_the_pid_is_this_jobs_prep` at `:760-776`.
  - ~~Invert `test_reap_prep_leaves_a_phase_all_run_in_its_phase_b_running`~~ — superseded by D1b (see the box at the top of this task): keep that test, and add the four D1b tests instead.
  - New `test_reap_prep_phase_b_stops_its_run_at_briefing_ready`: a `prep_phase_b` task past `KIND_TIMEOUT_MINUTES["prep_phase_b"]`, row at `briefing_ready`, matching argv. The group is signalled and the task fails. The row stays `briefing_ready`: the reset's `stage='prep_in_progress'` guard misses.
  - New `test_reap_prep_never_signals_through_an_old_pid_when_a_newer_run_exists`: an old `prep` task with pid 4242 past the timeout, a newer `prep_phase_b` task for the same job, and a matching argv for 4242. Expect `signalled == []`.
  - Existing tests that must still pass unchanged: `:760-806` and `test_reap_prep_leaves_a_newer_runs_claim`.
- [ ] Tests first, in `tests/test_prep_phase_split.py`:
  - **Invert** `test_phase_all_phase_b_write_lands_after_the_watchdog_failed_its_task` (`:1612-1636`). Rename it to `test_phase_all_phase_b_write_is_refused_after_the_watchdog_failed_its_task`. The same setup must now end at `stage == "briefing_ready"`, with `"materials_drafted" not in _stage_audit_targets(db_path)`, and with no "Drafts ready" ntfy (use the `_capture_ntfy(monkeypatch)` pattern from `test_phase_all_phase_b_write_is_dropped_after_flag_for_prep_resumes_the_briefing`, `:1577-1609`).
  - The inverted test calls `_run_prep_phase_b` inside `pytest.raises(PrepNotApplied)`, as `test_phase_all_phase_b_write_is_dropped_after_flag_for_prep_resumes_the_briefing` does: the refused final write raises `PrepNotApplied("prep_result_discarded", …)` (`orchestrator.py:1093-1096`).
  - Add `test_phase_all_phase_b_failure_reset_is_refused_once_its_task_failed`: seed the job at `briefing_ready` with a `prep` task, then `record_failed` it. Call `orch._handle_phase_b_failure(conn, JOB_ID, COMPANY, TITLE, "validation_failed", expected_stage="briefing_ready", task_id=old_task)` with `ntfy` captured. It must return `False`, write no audit row and send no `prep_failure` ntfy. Today it returns `True`, writes a `briefing_ready → briefing_ready` audit row and sends the notice (`orchestrator.py:1230-1245`).
- [ ] `scripts/watchdog.py`:
  - Extract the argv check into `_is_this_jobs_prep(pid: int, job_id: str) -> bool` (from `:98-100`).
  - Change `stop_prep_process(conn, pid, job_id)` to `stop_prep_process(conn, pid, job_id, task_id)`:
    - drop the stage read (`:95-97`);
    - return False when `SELECT 1 FROM background_tasks WHERE job_id=? AND kind IN (<PREP_TASK_KINDS>) AND id > ?` finds a row;
    - keep the argv, pgid and exception handling.
  - Pass `row["id"]` from `reap_prep` (`:126`) and `reap_prep_phase_b` (`:151`).
  - Rewrite the docstring: the stop no longer depends on the stage; a newer run's task blocks it; the run token covers a stop that could not be sent.
  - Update the module docstring line `:11-12` to match.
- [ ] `src/findajob/prep/orchestrator.py`:
  - change `require_running=(entry_stage == "prep_in_progress")` at `:1083` to `require_running=True`;
  - change `require_running=(old_stage == "prep_in_progress")` at `:1230` to `require_running=True`;
  - update the comments at `:1076-1082` and in `_handle_phase_b_failure`'s docstring (`:1196-1210`): a reaped run is stopped and its writes are refused.
- [ ] `src/findajob/background_tasks.py`: in the `prep_run_guard` docstring (`:126-128`), replace the sentence that says Phase B of a `--phase=all` run passes `False` with: every orchestrator write passes `True`, and the watchdog's own resets pass `False`.
- [ ] Grep for other pins of the old rule and report any you find: `grep -rn "require_running=False\|phase=all.*keeps\|leaves.*running" tests src scripts`. The watchdog's own `require_running=False` calls (`watchdog.py:132`, `:158`) stay.

**Verification**
- `uv run pytest tests/test_watchdog.py tests/test_prep_phase_split.py tests/test_background_tasks.py -q -rf` (`test_background_tasks.py` holds the `prep_run_guard` tests).
- All pass, and only the two named tests changed.

**Commit message**
```
fix(watchdog): stop a reaped prep run whatever its stage; a failed task never writes (#1413)

A --phase=all run in its Phase B sits at briefing_ready, so the watchdog
failed its task and left it running; Apply, Waitlist and Reject then moved
the folder under it. The stop now depends on the run token (no newer prep
task for the job), not on the stage, and every orchestrator write requires
its task to be running, so a reaped run's result is never written.
```

### Task 2. Guarded stage writes for Apply, Waitlist and Reject (B)

**Hand over with this task:** Give the implementer this task plus [Global constraints](#global-constraints-every-task), [D3](#d3-one-a-prep-task-of-this-job-is-running-predicate-b-c) and [D4](#d4-the-guarded-stage-write-b), and string items 5-7 of [User-facing strings](#user-facing-strings).

**Files**
- modify `src/findajob/background_tasks.py` (add `running_prep_sql`)
- modify `src/findajob/actions.py`
- modify `src/findajob/web/routes/board_actions.py`
- modify `src/findajob/web/routes/materials.py` (only `reject_from_materials`)
- modify `tests/test_actions_gates_transitions.py`
- modify `tests/test_actions.py` (primitive-level tests)

**Steps**
- [ ] Tests first, in `tests/test_actions_gates_transitions.py`, class `TestFolderMovingGates`. Use the file's own `_job`, `_seed_running_phase_b` (`:111-113`) and `_assert_untouched` (`:116-126`) helpers. Each test is parametrized over the three calls, as in `:156-163`, with the target stages `applied`, `waitlisted` and `rejected`.
  - `test_a_prep_run_that_starts_after_the_check_wins`. Seed the job at `briefing_ready` with a folder. Then `monkeypatch.setattr(actions, "prep_is_running", racing)`, where `racing` calls the real function, then `_seed_running_phase_b(db, job_id)`, then returns the real answer. Expect `ActionResult("prep_running", stage="briefing_ready")`, and `_assert_untouched(db, stage="briefing_ready", folder=folder)`.
  - `test_a_claim_that_lands_after_the_check_wins`. `racing` instead runs `UPDATE jobs SET stage='prep_in_progress'` and commits. Expect `outcome == "prep_running"`, stage `prep_in_progress`, the folder in place, no `feedback_log` row, and no audit row.
  - `test_a_concurrent_same_action_is_already`. `racing` sets the stage to the call's target. Expect `ActionResult("already", stage=<target>)`, the folder in place, and no audit row.
  - `test_a_concurrent_other_move_is_wrong_stage`. `racing` sets the stage to `withdrawn_fallback`. Expect `ActionResult("wrong_stage", stage="withdrawn_fallback")`, with nothing written.
- [ ] Tests first, in `tests/test_actions.py`, next to the `handle_rejection` and `handle_waitlist` tests (`:83`, `:688`):
  - `test_handle_rejection_with_expect_stage_raises_on_a_moved_row`;
  - `test_handle_waitlist_with_expect_stage_raises_while_a_prep_task_runs`.
  - Each raises `actions.StageMoved` and leaves no `feedback_log`, audit or folder change.
  - Add one test that without `expect_stage` the old unconditional write still happens.
- [ ] Implement D3 (`running_prep_sql`, with `prep_is_running` rewritten on top of it) and D4 (`StageMoved`, `expect_stage` on the three primitives, `_missed_write`).
  - Wire `request_apply` (`actions.py:1984-2005`), `request_waitlist` (`:2028-2042`) and `request_reject` (`:2045-2064`).
  - In `request_apply`, call `_move_folder_to_applied` only after `_transition_stage` returned.
  - In `request_reject`, call `notify_waitlist_resurface` only after `handle_rejection` returned.
  - Update each docstring's gate order.
- [ ] Map the new outcome in every caller. `wrong_stage` can now come back from a missed write.
  - Board `apply` (`board_actions.py:418-444`), `waitlist` (`:541-552`) and `reject` (`:745-758`): add `wrong_stage=WRONG_STAGE_TOAST` (see User-facing strings item 5) to each `_raise_for` call, sent with `TOAST_DETAIL_HEADER` so the toast shows the sentence. Check how `_raise_for` builds its `HTTPException`; if it cannot attach the header, extend it once (all later `wrong_stage` sites in Task 5 reuse it). Without them `_raise_for` raises `RuntimeError` (a 500), and board `apply` would render the undo toast.
  - Materials `reject_from_materials` (`materials.py:1271-1295`): `wrong_stage` → `RedirectResponse(url=f"/materials/{fingerprint}", status_code=303)`. `already` keeps the redirect to `/materials/`.
  - Job page (`routes/jobs.py:439-464`): no change. `_OUTCOME_CODES` already maps `wrong_stage` → `stale` and `prep_running` → `prep_running`.
- [ ] **Reactivate.** `handle_reactivate` (`actions.py:331-380`) writes `waitlisted` → `scored` / `materials_drafted` unconditionally, so a plain Reactivate that lands just after a Reactivate-and-prep claim (both are buttons on the Waitlist tab) would pull a job out of `prep_in_progress` and move its folder under the new run.
  - Give it the same `expect_stage` keyword. Both of its `UPDATE`s (`:360-363`, `:367`) get the two conditions.
  - `request_reactivate` (`actions.py:2245-2258`) passes `expect_stage="waitlisted"`, and on `StageMoved` returns `ActionResult("wrong_stage", stage=<current>)`, not `_missed_write`. The board route's existing detail "Job is not waitlisted" and the job page's `stale` then cover it, and no new string is needed.
  - Test in `tests/test_actions_gates_transitions.py`: `racing` patches `actions._transition_job` to return the row, then sets the stage to `prep_in_progress`. The result is `wrong_stage`, the stage stays `prep_in_progress`, and the folder is still under `_waitlisted/`.
- [ ] Route tests:
  - in `tests/test_board_actions.py`, board `POST /board/jobs/{fp}/apply` where `actions.prep_is_running` is patched to race (as above) answers 409, not 500, and renders no toast;
  - in `tests/test_materials_briefing_gate.py`, materials reject on a race that moved the stage to `withdrawn_fallback` answers 303 to `/materials/{fp}`.

**Verification**
- `uv run pytest tests/test_actions_gates_transitions.py tests/test_actions.py tests/test_board_actions.py tests/test_materials_briefing_gate.py tests/test_web_job_page.py tests/test_audit_atomicity.py -q -rf`
- `uv run mypy src/findajob/`

**Commit message**
```
fix(actions): Apply, Waitlist and Reject write the stage only if it is still the one they read and no prep task runs (#1413)

The running-prep check and the stage write were separate, so a prep run
that started in between was not seen. Each stage write is now one
conditional UPDATE (same stage, no running prep or prep_phase_b task);
the folder moves only for the caller whose write landed.
```

### Task 3. Continue prep, Redo and the editor refuse while prep runs; the claim checks the same things (C, server side)

**Hand over with this task:** Give the implementer this task plus [Global constraints](#global-constraints-every-task), [D3](#d3-one-a-prep-task-of-this-job-is-running-predicate-b-c), [D5](#d5-the-prep-claim-made-consistent-c), [D7](#d7-gate-order-after-this-plan) and item 1 of [User-facing strings](#user-facing-strings).

**Files**
- modify `src/findajob/actions.py`
- modify `src/findajob/web/routes/board_actions.py`
- modify `src/findajob/web/routes/materials.py`
- modify `tests/test_prep_atomic_claim.py`
- modify `tests/test_actions_gates_prep.py`
- modify `tests/test_board_actions.py`
- modify `tests/test_materials_edit.py`
- modify `tests/test_materials_briefing_gate.py`

**Steps**
- [ ] Tests first, in `tests/test_prep_atomic_claim.py`, using its `_claim_prep_slot` calls (`:77-135`):
  - `test_claim_refused_while_a_prep_task_runs`: a job at `briefing_ready` with a running `prep_phase_b` task. `claim(from_stages=("briefing_ready",), audit_old_value="briefing_ready") == "prep_running"`, the stage stays the same, and no audit row is written.
  - `test_claim_requires_the_stage_the_caller_read`: a job now at `rejected`, read as `scored`. A claim with `exclude=True`, `from_stages=("prep_in_progress", "materials_drafted")` and `audit_old_value="scored"` returns `"invalid_stage"`, and the stage stays `rejected`.
  - The existing tests stay unchanged and must pass. Their `audit_old_value` equals the seeded stage; checked for `:77-135`.
- [ ] Tests first, in `tests/test_actions_gates_prep.py`, with that file's fixtures (fake `Popen`, spend and free gates patched):
  - `request_continue_prep(db, fp)` at `briefing_ready` with a running `prep` task → `ActionResult("prep_running")`, no `Popen` call and no new task row. Test both `refusals_first=False` and `True`.
  - `request_regenerate(db, fp)` at `briefing_ready` with a running `prep` task and a folder → `prep_running`. The folder is intact and there is no `Popen` call.
  - A race test for each of the two: patch `actions._spend_refusal` so that it seeds a running `prep_phase_b` task and returns `None`. The claim then misses and the result is `prep_running`, with no `Popen` and no `rmtree`.
  - `request_prep` race: patch `actions.resurface_briefing` to set the stage to `rejected` and return `False`. The result is `lost_race`, the stage stays `rejected`, no claim audit row is written and there is no `Popen` call.
- [ ] Implement D5 in `claim_prep_slot` and `_claim_outcome`.
  - In `request_continue_prep` (`actions.py:1715-1776`), after the `already` check, add `if prep_is_running(db, job["id"], job["stage"]): return ActionResult("prep_running", stage=job["stage"])`.
  - Do the same in `request_regenerate` (`:1779-1833`), after the `already` check and before the applied-onward check.
  - Update both docstrings.
  - `_execute_regenerate` (`:1456-1513`) passes `"prep_running"` through unchanged.
- [ ] Map `prep_running` in every caller of the four prep-launching functions:
  - board `continue_prep` (`board_actions.py:384-415`) and `regenerate` (`:280-301`): `raise HTTPException(status_code=409, detail=NOTICES["prep_running"], headers={TOAST_DETAIL_HEADER: "1"})`. Import `NOTICES` from `findajob.web.job_actions`, next to `SENT_KEPT` (`:30`). This is User-facing string 1.
  - board `prep` (`:261-277`): `prep_running` → render the current row (an explicit branch, beside `lost_race`).
  - board `reactivate_and_prep` (`:566-590`): `prep_running` → `HTMLResponse("")` (explicit).
  - materials `regenerate_from_materials` (`materials.py:1154`): add `"prep_running"` to the tuple that redirects to `/materials/{fingerprint}`.
  - materials `continue_prep_from_materials` (`:1221-1268`): `prep_running` → `RedirectResponse(url=f"/materials/{fingerprint}", status_code=303)`.
  - Job page: no change (`_OUTCOME_CODES`).
- [ ] `edit_save` (`materials.py:1440-1445`). It has no `request_*` function above it; it is the one handler that serves both the materials page and the job page's editor (`jobs/_doc.html:48`). So it keeps a handler-level check, which now asks the shared predicate:
  - select `id, stage`;
  - refuse when `actions.prep_is_running(db, row["id"], row["stage"])`;
  - keep the existing detail string;
  - update the docstring bullet at `:1407-1408`.
- [ ] Route tests:
  - board `POST …/continue-prep` and `POST …/regenerate` on a `briefing_ready` row with a running task → 409, header `X-Findajob-Toast-Detail: 1`, and `detail` equal to `NOTICES["prep_running"]`;
  - materials continue and regenerate → 303 to `/materials/{fp}`;
  - in `tests/test_materials_edit.py`, a save at `briefing_ready` with a running `prep_phase_b` task → 409 with the file unchanged, and the same save with no task → 200.
- [ ] Find tests that seed a running prep task and then expect a claim to succeed, and report any you find: `grep -rn "status) VALUES (.*'running')\|record_start(.*kind=\"prep" tests`.

**Verification**
- `uv run pytest tests/test_prep_atomic_claim.py tests/test_actions_gates_prep.py tests/test_board_actions.py tests/test_board_gate_order_routes.py tests/test_materials_edit.py tests/test_materials_briefing_gate.py tests/test_free_mode_launch_gate.py tests/test_routes_spend_ceiling_launch_gate.py tests/test_prep_phase_split.py -q -rf`

**Commit message**
```
fix(actions): Continue prep, Redo and the editor wait while a prep run of the job is still going (#1413)

The prep claim now requires the stage the caller read and no running prep
or prep_phase_b task for the job, in its one conditional UPDATE, so it
cannot claim a row another writer just moved or a run still owns. A miss
for that reason is a new "prep_running" outcome; the board shows the job
page's sentence, the materials page returns to the job.
```

### Task 4. The board cells and the materials page hide what the server refuses (C, templates)

**Hand over with this task:** Give the implementer this task plus [Global constraints](#global-constraints-every-task), [D3](#d3-one-a-prep-task-of-this-job-is-running-predicate-b-c) and items 2-4 of [User-facing strings](#user-facing-strings).

**Files**
- modify `src/findajob/web/routes/board.py` (`_dashboard_query`, `:151-163`)
- modify `src/findajob/web/routes/board_actions.py` (`_DASHBOARD_ROW_SQL`, `:126-131`)
- modify `src/findajob/web/templates/board/_status_cell.html`
- modify `src/findajob/web/templates/board/_reject_cell.html`
- modify `src/findajob/web/routes/materials.py` (the folder view, `:585-600` and the context at `:655-670`)
- modify `src/findajob/web/templates/materials/folder.html` (`:62`, `:187`, `:202`)
- modify `tests/test_web_board_dashboard.py`
- modify `tests/test_materials_briefing_gate.py`
- modify `tests/test_web_job_page.py`

**Steps**
- [ ] Tests first:
  - **Dashboard**, a `briefing_ready` row with a running `prep_phase_b` task:
    - its row HTML has no `<option value="apply">`, `value="waitlist"` or `value="prep"`;
    - it shows `Prep…`, not `Briefing ready`;
    - its reject cell is the inert "—" with the title "Prep is running — reject after it finishes.";
    - the same row with no task (or a `succeeded` one) still shows Applied, Waitlist and the reject dropdown.
  - **Re-render path:** the same assertions hold for `GET /board/jobs/{fp}/regenerate/cell` and for a row re-rendered by `POST …/prep` (both use `_DASHBOARD_ROW_SQL`).
  - **Review and Waitlist tabs:** their SELECTs have no `prep_running` column, so they still show Waitlist and Reject. This confirms that a missing key on a `sqlite3.Row` renders as falsy in Jinja.
  - **Materials page:** at `briefing_ready` with a running task, `/materials/{fp}` shows the disabled "⟳ Prep in progress…" button, no `action="/materials/{fp}/continue-prep"` form and no `action="/materials/{fp}/reject"` form.
  - **Job page:** `GET /jobs/{fp}/` at `briefing_ready` with a running task shows none of "I applied", "Later", "Pass", "Write my application" and "Finish my drafts". This pins `build_panel`'s existing `_FOLDER_ROUTES` filter at route level; do not change `job_actions.py`.
- [ ] SQL: in both dashboard SELECTs, append `, <running_prep_sql('jobs.id')> AS prep_running` after `prep_folder_path`. Build `_DASHBOARD_ROW_SQL` with an f-string at import.
- [ ] `_status_cell.html`:
  - after `{% set stage = row.stage %}` (`:9`), add `{% set prep_busy = stage == 'prep_in_progress' or row.prep_running %}`;
  - use `prep_busy` for the `Prep…` label (`:17`), and add `and not prep_busy` to Flag for Prep (`:37`), Waitlist (`:45`) and Applied (`:50`);
  - rewrite the comments at `:43-49`: these options hide while a prep run owns the job, because the server refuses them.
- [ ] `_reject_cell.html:21`: `{% elif row.stage == 'prep_in_progress' or row.prep_running %}`. Update the comment at `:22`.
- [ ] Materials:
  - in the folder view, compute `prep_running = row is not None and actions.prep_is_running(db, row["id"], stage)`;
  - set `is_briefing_gate = (stage == BRIEFING_GATE_STAGE or reset_with_briefing) and not prep_running`;
  - pass `"prep_running": prep_running` in the context;
  - in `folder.html:187`, use `{% if stage == 'prep_in_progress' or prep_running %}`, and at `:202`, `{% if stage != 'prep_in_progress' and not prep_running %}`.

**Verification**
- `uv run pytest tests/test_web_board_dashboard.py tests/test_web_board_waitlist.py tests/test_board_actions.py tests/test_materials_briefing_gate.py tests/test_materials_index_briefing_ready.py tests/test_web_job_page.py tests/test_web_row_fade.py -q -rf`

**Commit message**
```
fix(board): hide Applied, Waitlist and Reject while a prep run owns the job, not only at prep_in_progress (#1413)

The dashboard rows carry a prep_running flag from the same predicate the
server checks, so a briefing_ready row whose drafts are still being
written no longer offers a click that answers 409. The materials page
does the same for Regenerate and the briefing gate.
```

### Task 5. Each action accepts only the stages a page offers it from (D)

**Hand over with this task:** Give the implementer this task plus [Global constraints](#global-constraints-every-task), [D4](#d4-the-guarded-stage-write-b), the [D6 table](#d6-allowed-source-stages-d), [D7](#d7-gate-order-after-this-plan) and items 8-11 of [User-facing strings](#user-facing-strings).

**Files**
- modify `src/findajob/actions.py`
- modify `src/findajob/web/routes/board_actions.py`
- modify `tests/test_actions_gates_transitions.py`
- modify `tests/test_actions_gates_prep.py`
- modify `tests/test_job_actions.py`
- modify `tests/test_board_actions.py`

**Steps**
- [ ] Tests first, in `tests/test_actions_gates_transitions.py`, new class `TestSourceStages`:
  - for each of `request_apply`, `request_waitlist`, `request_reject`, `request_offer`, `request_withdraw` and `request_interview`, parametrized over **every** stage in its constant → `outcome == "done"`;
  - each also gets one disallowed stage → `ActionResult("wrong_stage", stage=<it>)` plus `_assert_untouched`. The disallowed stages:
    - apply at `waitlisted`;
    - waitlist at `applied`;
    - reject at `applied` (this one would have written `feedback_log`);
    - offer at `scored`;
    - withdraw at `scored`;
    - interview at `scored`, with no `Popen` call.
  - **Invert** `test_withdraw_does_not_check_the_source_stage` (`:460-463`). Rename it to `test_withdraw_refuses_a_job_never_applied_to`; it now expects `wrong_stage`.
  - Keep `test_offer_on_an_offer_is_done_without_a_second_audit_row` (`:454-458`) as it is.
  - A race test for offer, withdraw and interview in the style of Task 2: `racing` patches `actions._transition_job` to return the row, then moves the stage. The result is `wrong_stage` or `already`, with no audit row.
- [ ] Tests first, in `tests/test_actions_gates_prep.py`:
  - `request_prep` at `briefing_ready` → `ActionResult("already", stage="briefing_ready")`, no `Popen`;
  - at `waitlisted` → `wrong_stage`;
  - at `scored` and `manual_review` → `done`.
- [ ] Tests first, in `tests/test_job_actions.py`: `test_every_job_page_button_is_a_stage_its_action_accepts`.
  - For every stage in the schema's stage list (use the values from `job_actions._PRE_APPLICATION | _APPLIED_GROUP` plus `rejected`, `not_selected`, `withdrawn`, `withdrawn_fallback`), build the panel with `prep_running=False` and with `has_briefing` both ways.
  - Assert that each button route's action accepts the stage. Use the map `{"research": PREP_FROM, "applied": APPLY_FROM, "later": WAITLIST_FROM, "pass": REJECT_FROM, "interview": INTERVIEW_FROM, "offer": OFFER_FROM, "withdrew": WITHDRAW_FROM}`.
- [ ] Implement:
  - add the D6 constants (`PREP_FROM`, `APPLY_FROM`, `WAITLIST_FROM`, `REJECT_FROM`, `INTERVIEW_FROM`, `OFFER_FROM`, `WITHDRAW_FROM`) after `APPLIED_ONWARD_STAGES`, under one comment: "Source stages each action accepts: the stages where the board, the job page or the materials page shows its button (#1413)";
  - apply the D7 orders to `request_apply`, `request_waitlist`, `request_reject`, `request_offer`, `request_withdraw`, `request_interview` and `request_prep`;
  - `request_offer`, `request_withdraw` and `request_interview` pass `expect_stage=job["stage"]` to `_transition_stage` and catch `StageMoved` → `_missed_write`;
  - `request_prep`: `already` gains `briefing_ready`; refuse `stage in APPLIED_ONWARD_STAGES or stage not in PREP_FROM` with `wrong_stage`; claim with `from_stages=PREP_FROM` (no `exclude`);
  - replace the comment at `actions.py:1946-1948` ("No function here checks a source stage…") with one line pointing at the constants;
  - update every touched docstring's gate order.
- [ ] Board routes:
  - `offer` (`board_actions.py:497-506`): `_raise_for(result, wrong_stage=WRONG_STAGE_TOAST)`;
  - `withdraw` (`:526-538`): `wrong_stage=WRONG_STAGE_TOAST`;
  - `interview` (`:469-494`): after `_refusal_error`, `_raise_for(result, wrong_stage=WRONG_STAGE_TOAST)`. Without it, a `wrong_stage` result falls through to the success toast;
  - `prep` (`:261-277`): `wrong_stage` with `result.stage in APPLIED_ONWARD_STAGES` keeps the existing detail and header; any other stage → `HTTPException(409, detail=WRONG_STAGE_TOAST, headers=<TOAST_DETAIL_HEADER>)`.
  - Every one of these sends `TOAST_DETAIL_HEADER` (via the `_raise_for` support added in Task 2), so the user sees the sentence, not the generic "Request failed" toast.
- [ ] Route tests in `tests/test_board_actions.py`:
  - `POST /board/jobs/{fp}/reject` at `applied` → 409, and no `feedback_log` row;
  - `POST …/interview` at `scored` → 409, no `Popen`;
  - `POST …/prep` at `waitlisted` → 409 with no toast header;
  - in `tests/test_web_job_page.py`, `POST /jobs/{fp}/applied` at `waitlisted` → 303 with `action_error=stale`.
- [ ] Grep for existing tests that post an action from a stage now refused, and report each one: `grep -rnE "_job\(db, \"(scored|discovered|enriched)\".*\)|stage='(scored|discovered)'" tests/test_board_actions.py tests/test_web_board_*.py`, then read the tests that post `/withdraw`, `/offer`, `/interview` or `/reject`. Where a test is not about the source stage, its fixture stage may move to an allowed one. List every such edit in the commit body.

**Verification**
- `uv run pytest tests/test_actions_gates_transitions.py tests/test_actions_gates_prep.py tests/test_job_actions.py tests/test_board_actions.py tests/test_board_gate_order_routes.py tests/test_web_job_page.py tests/test_web_board_applied.py tests/test_web_board_waitlist.py tests/test_web_board_archive.py tests/test_materials_briefing_gate.py tests/test_outcomes.py -q -rf`

**Commit message**
```
feat(actions): each job action refuses a stage no page offers it from (#1413)

apply, waitlist, reject, offer, withdraw, interview and research now
accept exactly the stages where the board, the job page or the materials
page shows the button (a repeat on the target stage stays a no-op);
anything else is wrong_stage before any write. Their stage writes are
conditional on the stage they read.
```

### Task 6. The OpenRouter callback uses `FINDAJOB_WEB_URL` when it is set (E)

**Hand over with this task:** Give the implementer this task plus [Global constraints](#global-constraints-every-task).

**Files**
- modify `src/findajob/paths.py`
- modify `src/findajob/notifications/ntfy.py`
- modify `src/findajob/web/routes/onboarding_openrouter.py`
- modify `tests/test_onboarding_openrouter_routes.py`
- modify `docs/architecture/web-frontend.md:13`
- modify `docs/operations/config-reference.md` (the `data/.env` block, `:373-389`)
- modify `docs/operations/install-docker.md:58`
- modify `ops/stack.env.example:36-41`

**Steps**
- [ ] Tests first, in `tests/test_onboarding_openrouter_routes.py`:
  - add an autouse fixture `monkeypatch.delenv("FINDAJOB_WEB_URL", raising=False)` so the existing tests stay hermetic;
  - `FINDAJOB_WEB_URL=https://jobs.example.org/` in `<base>/data/.env` → `POST /onboarding/openrouter/start` puts `callback_url == "https://jobs.example.org/onboarding/openrouter/callback"` in the OpenRouter URL and in the stored record. This holds even with `X-Forwarded-Host: other.example.com`. A callback to that state then succeeds (`connect=ok`);
  - the same with the value only in the environment (`monkeypatch.setenv`);
  - the shipped placeholder `https://findajob-handle.example.com` → the request-derived `CALLBACK` (`"http://testserver/onboarding/openrouter/callback"`, `:30`);
  - parametrize over `"not a url"`, `"ftp://jobs.example.org"`, `"https://user@jobs.example.org"`, `"https://jobs.example.org/?x=1"` and `"  "` → the request-derived value;
  - unit tests for `paths.configured_web_url`: the `data/.env` value wins over the environment, a trailing `/` is stripped, a path is kept (`https://example.org/findajob` gives `https://example.org/findajob`), and an unreadable `.env` falls back to the environment.
- [ ] `src/findajob/paths.py`: add `WEB_URL_PLACEHOLDERS = frozenset({"https://findajob-handle.example.com"})` and `configured_web_url(env_path: str | os.PathLike[str] | None = None) -> str | None`.
  - It reads `parse_env_file(env_path or f"{BASE}/data/.env")` (`OSError` → `{}`), then `os.environ`, in the same precedence `ntfy._runtime` uses (`ntfy.py:61`).
  - It must not mutate `os.environ`, so it does not call `load_env`.
  - It strips the value and any trailing `/`.
  - It returns `None` when the value is empty, a placeholder, or fails `urllib.parse.urlsplit`: the scheme must be `http` or `https`, there must be a hostname, and there may be no `@` in the netloc and no query or fragment.
- [ ] `ntfy._runtime` (`ntfy.py:49-71`): keep `load_env()` for the topic, and replace the `web_url` read at `:61` with `paths.configured_web_url()`. Its fly and localhost fallbacks stay. A placeholder or invalid value now falls back like an unset one.
- [ ] `_callback_url` (`onboarding_openrouter.py:56-67`): first `configured = configured_web_url(Path(request.app.state.base_root) / "data" / ".env")`. If set, return `f"{configured}{_CALLBACK_PATH}"`; otherwise keep the current code. Update the comment: the configured address wins, because it does not depend on headers a client can send.
- [ ] Docs, in the same commit:
  - `web-frontend.md:13`: replace "(the scheme follows `X-Forwarded-Proto` under `--proxy-headers`, the host is the request's `Host` header)" with "(`FINDAJOB_WEB_URL` when it is set to an http(s) address; otherwise the scheme follows `X-Forwarded-Proto` under `--proxy-headers` and the host is the first `X-Forwarded-Host` when it is a plain `host[:port]`, else the request's own host)";
  - `config-reference.md`: add a commented `FINDAJOB_WEB_URL=` line to the `data/.env` block, saying that notification links and the Connect OpenRouter return address use it;
  - `install-docker.md:58`: add that Connect OpenRouter sends the browser back to this address, so it must be the one you type;
  - `ops/stack.env.example`: widen the comment above `FINDAJOB_WEB_URL` the same way.

**Verification**
- `uv run pytest tests/test_onboarding_openrouter_routes.py tests/test_onboarding_connect_render.py tests/test_openrouter_connect_store.py tests/test_openrouter_connect_exchange.py -q -rf`
- `grep -rln "ntfy" tests | head`, then run the ntfy test file(s) it names.
- `uv run mypy src/findajob/`

**Commit message**
```
feat(onboarding): the OpenRouter return address comes from FINDAJOB_WEB_URL when it is set (#1413)

The address no longer depends on forwarded headers when the instance's
own address is configured. An unset, placeholder or malformed value keeps
the request-derived address. One helper, findajob.paths.configured_web_url,
now reads the variable for notifications and onboarding.
```

### Task 7. A test that fails when the `_LEAVES_APPLIED` change is reverted (F)

**Hand over with this task:** Give the implementer this task plus [Global constraints](#global-constraints-every-task).

**Files**
- modify `tests/test_calibration_reader.py`

**Background.** Commit `1708259e` changed `src/findajob/calibration.py:265` from `PRE_INTERVIEW - {"applied"}` to `PRE_INTERVIEW - {"applied", "response_received"}`. As a result, a stage row into `response_received` no longer ends the application in flight, and the job keeps its first applied date.

**Steps**
- [ ] Add `test_a_reply_received_does_not_redate`, modelled on `test_restore_into_applied_does_not_redate` (`:162-168`):
  - `_job(conn, "j1", "applied")`;
  - `_stage(conn, "j1", "materials_drafted", "applied", _ago(60))`;
  - `_stage(conn, "j1", "applied", "response_received", _ago(50))`;
  - `_stage(conn, "j1", "response_received", "applied", _ago(5))`;
  - assert `_decided(conn) == [("j1", "no_interview")]` and `_waiting(conn) == []`.
- [ ] **Validate the instrument.**
  - Edit `calibration.py:265` back to `PRE_INTERVIEW - {"applied"}` and run the test. It must fail: `j1` is waiting, dated 5 days ago.
  - Restore the line with `git checkout -- src/findajob/calibration.py` and run the test again; it must pass.
  - Report both results in the commit body.
- [ ] `git diff --stat` touches only the test file.

**Verification**
- `uv run pytest tests/test_calibration_reader.py -q -rf`

**Commit message**
```
test(scoring): a reply received keeps the job's first applied date (#1413)

Pins the response_received exclusion in calibration._LEAVES_APPLIED:
with the exclusion reverted this test fails (the job dates from the
return to applied and counts as waiting).
```

### Task 8. Docs and CHANGELOG (G)

**Hand over with this task:** Give the implementer this task plus [Global constraints](#global-constraints-every-task), D1-D7 and [User-facing strings](#user-facing-strings); the docs describe them.

**Files**
- modify `docs/architecture/board-lifecycle.md`
- modify `AGENTS.md`
- modify `CHANGELOG.md`

**Steps**
- [ ] `board-lifecycle.md`:
  - **Gate functions (`:57-76`).** Add a paragraph, "Source stages (#1413)", holding the D6 table:
    - constant names, allowed stages, the same-stage repeat rule;
    - that the sets are the union of the board, the job page and the materials page;
    - that anything else is `wrong_stage` before any write;
    - that the board answers 409 with an internal detail, the job page shows "This job changed since the page loaded", and the materials reject returns to `/materials/{fp}`.
  - **Gate functions.** Add a paragraph, "Stage writes are conditional (#1413)":
    - D4 and D5 in two or three sentences: same stage, and no running `prep` or `prep_phase_b` task, in the same `UPDATE`;
    - the folder moves only for the winner;
    - a miss is `prep_running`, `already` or `wrong_stage`.
  - **Gate-order table (`:65-70`).** Add the prep-running step to the `request_continue_prep` and `request_regenerate` rows, the stage step to `request_interview`, and the `briefing_ready` already to `request_prep`.
  - **`:153`.** Rewrite the guard paragraph's last third:
    - Continue prep, Redo, Research (via D6) and the file editor also refuse while a prep task runs;
    - the dashboard status and reject cells and the materials page hide those buttons in the same state (replacing "The dashboard status and reject cells hide these options for `prep_in_progress` only; a `briefing_ready` click gets the `409`");
    - the stop paragraph: the stop no longer depends on the stage; it needs no newer prep task for the job, as well as the argv and group checks;
    - the residual when no signal can be sent.
  - **`:153`, gap 2.** State it as a decision. A task with no live process (after a hard kill) keeps the job "still working" until the watchdog reaps it, up to about 70 minutes. This now also blocks Continue prep and Redo. The wait is accepted because a false refusal is safe and clears itself, while an early reap that misjudged a live run would move a folder under it. Liveness from `/proc` is trusted only for the stop, not for the reap.
  - **`:155`.** Delete "It does not apply to Phase B of a `--phase=all` run, which the watchdog fails at 60 minutes but leaves running, so that run keeps its result unless a newer run has claimed the job." and the "A newer run counts even if it later failed…" example's premise where it refers to a still-running reaped run. Say instead that every orchestrator write requires its own task to be `running`, and state D1b: a live `--phase=all` run in its Phase B is left running past 60 minutes (the job stays blocked and the run keeps its result) until 120 minutes, after which it is stopped and its result is dropped.
  - **Routes table.** Rows for Applied (`:26`), Waitlist (`:28`), Reject (`:29`), Interviewing (`:30`), Offer (`:35`), Withdrew (`:36`) and Flag for Prep (`:20`): one clause each naming the accepted stages (link the new paragraph). Continue prep (`:21`, `:22`) and Regenerate (`:24`, `:25`): add "refuses while a prep run of the job is still going".
  - **`:61`.** The `edit_save` mention: it checks `actions.prep_is_running` itself, as the one handler with no gate function above it.
- [ ] `AGENTS.md`:
  - `:205`: add one sentence. The claim also requires the stage the caller read and no running prep task for the job, and the folder-moving actions write their stage under the same two conditions;
  - `:206`: add that the watchdog stops a reaped run whatever its stage, except a live `--phase=all` run in Phase B, which it leaves running until a 120-minute cap.
- [ ] `CHANGELOG.md` `[Unreleased]`:
  - **`### Fixed`** (create the heading after `### Changed` if absent):
    - "A prep run that went past an hour is now stopped even when it had reached the drafting step. Before, it kept writing while **Applied**, **Waitlist** or **Reject** moved its folder, and its result could still land. Its drafts are not kept; **Finish my drafts** starts them again from the briefing (#1413)."
    - "**Applied**, **Waitlist** and **Reject** can no longer slip in just as a prep run of the same job starts, and **Continue prep**, **Regenerate** and saving an edited file now wait while a prep run of the job is still going. The board hides those choices while it runs, and the board, the job page and the materials page say findajob is still working on the job (#1413)."
  - **`### Changed`:**
    - "Each job action now refuses a job at a stage where no page offers it, for example **Reject** on a job you have applied to, or **Withdrew** on one you never applied to. Only a stale page or a direct request could reach these (#1413)."
    - "With `FINDAJOB_WEB_URL` set, **Connect OpenRouter** sends OpenRouter back to that address instead of the one the request came in on. Check that it is the address you type in a browser. A placeholder or malformed value is ignored. Notification links now also ignore the shipped placeholder value (#1413)."
  - State "No migration is required: no schema, config, crontab, mount or compose change." once, under the last entry.
- [ ] Check the docs and comments for words this plan retired: `grep -rn "leaves it running\|left running\|keeps its result" docs src scripts AGENTS.md`. Fix any hits that describe the old rule.

**Verification**
- `git diff --stat` touches only the three files.
- `uv run pytest tests/test_web_docs.py -q -rf` (the `/docs/` renderer still serves the edited pages).

**Commit message**
```
docs: the prep guard, accepted source stages and the watchdog stop (#1413)
```

## Documentation Impact

- **`docs/architecture/board-lifecycle.md`** (Task 8):
  - the source-stage table;
  - conditional stage writes and the claim's two new conditions;
  - the gate-order table;
  - the guard paragraph (`:153`): the new refusals, the hidden buttons, the watchdog stop and the gap-2 decision;
  - the run-token paragraph (`:155`): the reaped `--phase=all` Phase B is stopped and never writes;
  - routes-table clauses;
  - the `edit_save` sentence (`:61`).
- **`AGENTS.md`** § Board Routes & Stage Lifecycle (`:205-206`) (Task 8).
- **`docs/architecture/web-frontend.md:13`**: the OpenRouter callback address rule (Task 6).
- **`docs/operations/config-reference.md`** `data/.env` block: `FINDAJOB_WEB_URL` and both of its uses (Task 6). It has no entry today.
- **`docs/operations/install-docker.md:58`** and **`ops/stack.env.example:36-41`**: `FINDAJOB_WEB_URL` also sets the Connect OpenRouter return address (Task 6).
- **`CHANGELOG.md` `[Unreleased]`**: Fixed ×2 and Changed ×2 (Task 8). No `### Migration required` entry: no schema, config, crontab, mount or compose change.
- **In-code docstrings:**
  - `stop_prep_process` and the watchdog module docstring;
  - `prep_run_guard`;
  - the orchestrator comments at `:1076-1082`;
  - `_handle_phase_b_failure`;
  - `claim_prep_slot`, `_claim_outcome`, `prep_is_running`;
  - every touched `request_*` docstring;
  - `edit_save`;
  - the `actions.py:1938-1948` section comment;
  - `_callback_url`.
- **`docs/architecture/file-map.md`**: none. No file is added, renamed or retired, and every new test goes into an existing test file.
- **README, `docs/getting-started/*`, `docs/usage*`**: none. No new workflow; the visible changes are hidden options and existing sentences.
- **Specs:** none amended. #1401's plan (`2026-11-30-1401-job-page-actions.md`) recorded that #1413 would add these guards; it is not edited.

## Verification gate

Before the PR opens:

- `uv run ruff check src/ scripts/ tests/`, `uv run ruff format --check src/ scripts/ tests/` and `uv run mypy src/findajob/`, all clean.
- Every task's focused run passes in the foreground, run after the `findajob.__file__` check.
- **One full-suite slot from the coordinator after Task 5**, before the reviews. Task 5 refuses stages that board and route fixtures across the suite may post from, and only a full run can show that. Run `uv run pytest tests/ -q -n 2` once in that slot. Report any failure; do not rerun it. After fixes, run focused tests only; CI's serial suite is the final gate.
- **Reviews:**
  - Tasks 1-5 (scope A-D: watchdog signalling, conditional writes, the claim, refusal ordering) get **one combined Fable review** of their diff, since they are concurrency and locking work. Fixes after it get a scoped Opus re-look, not a second Fable pass.
  - Tasks 6-8 get one Opus review.
  - The diff to review is `git diff 906941d5..HEAD`, read against this plan's D1-D7.
- **Manual check, on a local run of the app with a seeded database** (no deployed stack):
  - seed a `briefing_ready` job with a `running` `prep_phase_b` task;
  - confirm that the dashboard row shows "Prep…" with no Applied, Waitlist or Reject;
  - confirm that a crafted `POST /board/jobs/{fp}/continue-prep` shows the toast "findajob is still working on this job. Try again when it finishes.";
  - confirm that the job page shows no Apply, Later or Pass.
- `git diff origin/main --stat` lists only the files named in the tasks, and `git log origin/main..HEAD` has eight commits, each ending with the two attribution lines.
- The User-facing strings list was approved before the commits that use it (Tasks 3, 4, 5).

## Self-review checklist

- **Scope coverage:**

  | Scope item | Where |
  |---|---|
  | A: watchdog stop | Task 1 (D1) |
  | Gap 2 | D2 (recommendation), Task 8 (doc) |
  | B: conditional write, race test, consistent claim | Task 2 (D3, D4), Task 3 (D5) |
  | C: Continue prep and Redo refuse while prep runs | Task 3 |
  | C: Research from `briefing_ready` | Task 5 (D6 makes it `already`) plus the Task 3 claim guard |
  | C: file editor | Task 3 |
  | C: template cells and the job page | Task 4 |
  | D: source stages | Task 5 (D6, D7), with one allowed and one disallowed test per action plus the job-page union test |
  | E: callback from `FINDAJOB_WEB_URL` | Task 6, with the `web-frontend.md:13` fix |
  | F: `_LEAVES_APPLIED` | Task 7, with a revert check |
  | G: docs | Tasks 6 and 8 |

- **Placeholder scan:** no `TBD` or `TODO`. Every string is in the User-facing strings list. The test names are exact.
- **Cross-task names:**
  - `running_prep_sql` (Task 2) is used in Tasks 3 and 4;
  - `StageMoved`, `expect_stage` and `_missed_write` (Task 2) are used in Task 5;
  - the claim result `"prep_running"` (Task 3) is mapped by `_claim_outcome` and every route in Task 3;
  - the `*_FROM` constants (Task 5) are used by the Task 5 job-page union test and the Task 8 doc;
  - `configured_web_url` (Task 6) is used by `ntfy._runtime` and `_callback_url`.
- **Outcome mapping completeness.** The new outcomes are `wrong_stage` from apply, waitlist, reject, offer, withdraw and interview, and `prep_running` from prep, continue prep, regenerate and reactivate-and-prep. Each has a mapping in the board route, the materials route (where one exists) and the job page (`_OUTCOME_CODES`), with a route test. `_raise_for`'s `RuntimeError` path cannot fire for them.
- **Behaviour deliberately inverted, with the named tests:**
  - `test_watchdog.py:808` (kept under D1b, age made explicit; the past-the-cap case is a new test);
  - `test_prep_phase_split.py:1612` (renamed);
  - `test_actions_gates_transitions.py:460` (renamed).
- **No migration, no new env var, no `git add -A`.**

## Open questions

1. **The materials page in the D union.** The ruling names the board and the job page. `/materials/{fp}` still offers Redo at every stage with a folder except `prep_in_progress`, plus the briefing gate's Continue and Reject. The plan counts it, so `request_regenerate` gets no new stage refusal; it gets only the running-prep refusal. If the foreman wants Redo limited to `materials_drafted` now, the materials page's Redo must hide at other stages in the same task, or a visible click would start failing.
2. **Interview at `interview`.** No page shows "Interviewing" at `interview`. Its re-click refresh is documented (`board-lifecycle.md:12`) and pinned by five tests (`test_board_actions.py:1534-1622`). The plan keeps it allowed as a same-stage repeat, as `offer` at `offer` is. Refusing it would retire the #1171 refresh path, leaving only the materials page's Re-run interview prep.
3. **A discards paid drafts.** `require_running=(entry_stage == "prep_in_progress")` was introduced with the run token (#1319, commit `767a6da2`), on purpose: a `--phase=all` run reaped at 60 minutes kept its drafts. D1 stops that run and discards its Phase B result. The briefing is kept, and **Finish my drafts** re-runs Phase B at Phase B's cost. The alternative keeps the run alive and its task `running` past 60 minutes for a job at `briefing_ready`, which only moves the hazard to a later ceiling. The plan takes the stop; the foreman should confirm that trade.
