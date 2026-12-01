# Plan: #1401, every job action on the job page (part of #1395, PR 3 of 9)

Branch `feature/1401-feat-web-every-job-action-on-the-job-page`, at `05a905eb`. The plan follows `docs/superpowers/README.md` § Plan structure. The coordinator's rulings apply: the brief's four strings and the rename are approved (no "pending" marks), #1401 lands before #1413, and #1137 is not touched.

## As built

This plan was written before the work. Where it disagrees with the code, the code wins; the docs describe the code: [`board-lifecycle.md`](../../architecture/board-lifecycle.md) § Gate functions and Job page routes, and [`web-frontend.md`](../../architecture/web-frontend.md) § Job page. What changed along the way:
- The rulings at the end of this file ("Rulings on the open questions" and "Rulings after the Task 5 review") override the plan body. Ruling Q2 voids the "Gate order" table except for the materials Redo budget check: each board route keeps its order through `refusals_first=True` on `request_continue_prep`, `request_regenerate` and `request_interview`.
- Research and Redo refuse a job at or after applied (`actions.APPLIED_ONWARD_STAGES`), ruled by the coordinator after the gate functions were built.
- "Hide jobs like this…" gained checks after the Task 7 review (rulings H1 to H4): the title writer refuses a pattern that breaks the combined filter or matches an empty span; a missing profile or Excluded Categories section says so and creates nothing; a duplicate hide counts as success; a different-job move carries the source job's reason, falling back to "Company passed", and the page never shows "Reattributed".
- Title drafting moved to `web/title_drafting.py` (the Task 5 review), and `DEFAULT_REJECT_REASONS` is public in `config_loader`.

## Goal + scope

**Goal.** The job page (`GET /jobs/{fingerprint}/`, #1400) gets every transition today's board offers. Each one is a plain form post to a new `/jobs/{fp}/…` route. The route calls one shared gate function in `findajob.actions`, and so does the matching board route (and the materials route, where one exists), so no gate is copied.

The PR also adds:
- the "Hide jobs like this…" sheet, which goes through the existing per-job exclusion path (#653);
- plain confirm sheets;
- the "Marked as applied" toast with Undo, inside the existing 30-second window;
- a line that names the button which resumes an interrupted prep;
- the label "findajob set this one aside" for rows triage closed by itself;
- a message when the inline editor cannot load a document;
- the default reason "Low Fit Score" renamed to "Not a good fit".

The board pages keep their responses (status codes, detail strings, row HTML, toasts), except for the gate-order edge cases listed in the table under "Gate order".

**Not in scope.**
- Links to the page, and retiring `/materials/`: #1406.
- The board status cell's "Continue prep": #1137, untouched. The board templates `_status_cell.html` and `_reject_cell.html` do not change.
- #1413's running-prep guard. This PR builds the single functions it will go into; see "Gate functions (for #1413)".
- #1164's broader move of the board tabs and `get_db`. This PR moves only what the gate functions need.
- Notes editing and "Re-run interview prep". #1400 deferred both to #1401, but the approved spec does not list them (open question 7).
- Dark mode: #1408.
- No migrations.

## Design decisions

1. **One gate function per action, in `findajob.actions`, with no FastAPI in it.**
   - Each function takes `(db, fingerprint, …)`, reads the row columns it needs itself, runs every gate in a fixed order, does the transition, and returns an `ActionResult`.
   - Each route set turns that result into its own response. The board keeps its row, toast, 402, 409 and 429 shapes; the job page redirects.
   - The functions sit on top of the existing primitives (`handle_rejection`, `handle_waitlist`, `un_apply_job`, …). Those stay as they are, because ingest, the watchdog, `rejections_review` and the prep orchestrator call them directly.
   - Because each function reads its own row, the row-shape problem of `handle_rejection` (see `actions.py:129-133`) cannot recur.
   - Imports of `spend_ceiling` and `llm.free_mode` are local to each function, as `actions.py:129` already does for `is_synthetic_job`. This avoids an import cycle, and the existing patches of `findajob.spend_ceiling.check_launch_gate` (`test_materials_briefing_gate.py:372-381`) keep working.

   ```python
   @dataclass(frozen=True)
   class ActionResult:
       outcome: Literal["done", "already", "not_found", "wrong_stage", "prep_running",
                        "queue_full", "lost_race", "spend_ceiling", "free_refused",
                        "undo_expired", "bad_target"]
       stage: str | None = None              # restored or new stage, for board toasts
       spend: LaunchGateRefusal | None = None  # the board's 402 text needs the amounts
       sentence: str | None = None           # free-mode sentence (board 409 detail)
       stage_changed: bool = False           # interview only
       launch_note: Literal["free_refused", "already_running"] | None = None  # interview only
   ```

2. **The prep plumbing moves into `findajob.actions`** (Task 1, a pure move). The gate functions need it, and `actions` must not import a route module. The old private names stay as aliases in `board_actions`: tests import or patch `_claim_prep_slot`, `MAX_CONCURRENT_PREPS`, `_move_folder_to_applied`, `_launch_interview_prep_subprocess`, `_POST_APPLICATION_STAGES`, `BASE` and `log_event` there. What moves:
   - `_claim_prep_slot` (`board_actions.py:103-168`);
   - `MAX_CONCURRENT_PREPS` (`:73`) and `_prep_in_flight` (`:92-93`);
   - `_launch_prep_subprocess` (`:171-220`) and `_launch_interview_prep_subprocess` (`:223-266`);
   - `_transition_stage` (`:396-419`);
   - `_move_folder_to_applied` (`:422-442`);
   - `_execute_regenerate` (`:582-622`);
   - the prep-running check in `board_actions.py` (`:950-970`), which becomes the read-only `actions.prep_is_running(db, job_id, stage) -> bool`.
   
   `materials.py:1186` (rerun-interview-prep) still looks up `board_actions._launch_interview_prep_subprocess` when it runs, so the patch at `test_materials_interview_rerun.py:95,135` keeps working through the alias. `board_actions.subprocess` is the shared `subprocess` module, so the existing `Popen` patches still apply.

3. **What the job page's routes return.**
   - Every new state-changing route is a plain `<form method="post">` target that answers **303 to `/jobs/{fp}/` + query + `#actions`**. That matches #1400's convention for the generate routes (`?podcast_error=`, `?study_materials_error=`; `jobs.py:58-77`) and AGENTS.md's rule that UI state lives in URL query parameters.
   - On success there is no parameter, except `?done=applied` (for the toast) and `?done=hidden`.
   - On a refusal the query is `?action_error=<code>`. Only the fixed codes in `job_actions.NOTICES` turn into text; any other value shows nothing and is never echoed.
   - Why not a cookie or flash session: the app has neither, and AGENTS.md rules out cookies for UI state.
   - Why not HTMX swaps: the page uses none for state changes. Its forms are plain, apart from the document editor's `hx-post` (`_doc.html:45-55`).
   - **Undo is the exception.** The toast macro's Undo is an `hx-post` that swaps into `closest .toast` (`ui/_components.html:122-139`), and a followed 303 would put a whole page inside the toast. So `POST /jobs/{fp}/undo-applied` carries `require_htmx`. It answers `200` with an empty body and `HX-Redirect: /jobs/{fp}/#actions`, or with `HX-Redirect: /jobs/{fp}/?action_error=undo_expired#actions`. The macro is not changed.
   - **Undo after a reload.** `?done=applied` survives a reload. The page draws Undo only while the server-side window is still open. That check moves out of `board_actions.py:844-852` into `actions.undo_apply_open(db, job_id) -> bool`, which both un-apply routes and the page call. `job_page.js` then removes `done` from the address bar with `history.replaceState` to the page's own URL; that is the same URL, so #1218's rule is kept.

4. **"Hide jobs like this…" goes through the existing per-job exclusion path, `routes/exclusion_rule.py` (#653).**
   - "Hide titles like '…'" calls `config_loader.add_prefilter_title_pattern(pattern)` (`config_loader.py:847`; it writes `hard_rejects.operator_added`). The pattern is drafted by `_draft_title_pattern` (`exclusion_rule.py:47-77`), and the user can edit it under **Advanced**.
   - "Describe what to avoid" calls `config_loader.append_profile_excluded_category(sentence)` (`:1018`).
   - Both are rules the user writes; this is not the rejection-mined auto-tuner. Nothing is applied without the user's click, and no Stage-1 regex is applied automatically.
   - Facts the plan states plainly:
     - The rule affects only jobs found from now on. `add_prefilter_title_pattern` re-scores nothing, unlike `filter_proposals.apply_proposal`.
     - There is no danger preview today (#653 has none either); see open question 5.
     - A one-word title drafts a one-word rule.
     - The quoted phrase in "Hide titles like '…'" is the words the drafted pattern matches, not the raw title (open question 6).
     - `ConfigError` text never reaches the page. The route checks for an empty value and compiles the pattern before calling, and maps failures to `hide_empty`, `hide_pattern` or `hide_failed`.

5. **Interrupted prep comes from a database-only signal**, because the page renders without a folder. In `web/job_actions.interrupted_prep(db, job_id, stage, has_briefing)`, take the newest `background_tasks` row with `kind IN PREP_TASK_KINDS` (`background_tasks.py:61`). If its `status` is `failed` or `paused` (the status values come from `migrations/0019_paused_status.sql:21`):
   - `stage == "briefing_ready"`, or `stage == "scored"` with a kept briefing, gives `"drafts"`. The line reads "Your drafts stopped before they finished." and the button is **Finish my drafts**, which calls continue-prep.
   - `stage == "scored"` with no briefing gives `"research"`. The line reads "Research stopped before it finished." and the button is **Research it**, which calls prep.
   - `prep_in_progress`, any other stage, or a newest task of `succeeded` or `running` gives `None`.
   
   This works because a failed Phase A resets to `scored` and clears the folder (`actions.py:410-449`), and a failed Phase B resets to `briefing_ready` (`:450-493`).

6. **"findajob set this one aside".** `changed_by` cannot tell a user's pass from triage's: `handle_rejection` writes the stage audit row without it (`actions.py:178`), and so does triage (`orchestrator.py:157,448,477,523`). The rule that holds is this: the newest audit row into `rejected` has `old_value IN ('discovered','enriched')`, and `dupe_of` is empty. Triage writes those rows only from those stages, and a user rejects from `scored` or later. The rule does not use `feedback_log`, so a synthetic job the user passed on (which has no `feedback_log` row) still reads "You passed". Task 5 tests both.

7. **The rename uses aliases at read time** (Task 4):
   - Add `REJECT_REASON_ALIASES = {"Low Fit Score": "Not a good fit"}`.
   - `load_reject_reasons()` adds the old label to `title_signal_reasons` when the new label is in that set and the old one is not a listed reason.
   - `load_scorer_scopes()` gives the old label the new label's scope under the same condition.
   - `cleanup_reject_reasons.py` treats alias keys as canonical.
   - Stored rows are never rewritten.

## Route inventory

All new routes live in `src/findajob/web/routes/jobs.py`. The router is already mounted with `dependencies=_guard` (`routes/__init__.py`, last line), so CSRF protection comes from `CrossSiteRequestMiddleware`. "Plain" means the route is listed in `PLAIN_FORM_ROUTES`; "HTMX" means it carries `require_htmx` on the route itself. ⚑ marks a gate-heavy row.

| State (pill) | Button (approved copy) | New route | Shared function (Task 2/3) | Board / materials callers | Gates, in order |
|---|---|---|---|---|---|
| New (`scored`, `discovered`, `enriched`) | **Research it** ⚑ | `POST /jobs/{fp}/research` (plain) | `request_prep` | `/board/jobs/{fp}/prep` | 404 → already (`prep_in_progress`, `materials_drafted`) → `resurface_briefing` (no spend) → spend → free(`prep`) → `claim_prep_slot(exclude)` → `apply_flag` → launch `--phase=a` |
| New, Briefing ready | Later | `POST /jobs/{fp}/later` (plain) | `request_waitlist` | `/board/…/waitlist` | 404 → already → `prep_is_running` → `handle_waitlist` |
| New, Briefing ready | Pass ▾ (reason chips) | `POST /jobs/{fp}/pass` (plain, `reason`) | `request_reject` | `/board/…/reject`, `/materials/{fp}/reject` | 404 → already → `prep_is_running` → `handle_rejection(reason or "Other")` (writes `feedback_log` unless synthetic) → `notify_waitlist_resurface` |
| Briefing ready (`briefing_ready`, or `scored` with a briefing) | **Write my application** ⚑ | `POST /jobs/{fp}/write` (plain) | `request_continue_prep(resurface_kept_briefing=True)` | `/board/…/continue-prep` (False), `/materials/{fp}/continue-prep` (True) | 404 → already → free(`prep_phase_b`) → resurface if flagged → stage must be `briefing_ready` → spend → claim → launch `--phase=b` |
| Interrupted Phase B | "Your drafts stopped before they finished." + **Finish my drafts** ⚑ | same `POST /jobs/{fp}/write` | same | same | same |
| Interrupted Phase A | "Research stopped before it finished." + **Research it** ⚑ | same `POST /jobs/{fp}/research` | `request_prep` | same | same |
| Drafts ready | **I applied** | `POST /jobs/{fp}/applied` (plain) | `request_apply` | `/board/…/apply` | 404 → already (`applied`) → `prep_is_running` → `transition_stage(changed_by = "outreach_button" if synthetic else "user")` → `move_folder_to_applied` |
| (toast) | Marked as applied · Undo | `POST /jobs/{fp}/undo-applied` (**HTMX**) | `request_un_apply` | `/board/…/un-apply` | 404 → stage must be `applied` → `undo_apply_open` (SQL `datetime('now','-30 seconds')`) → `un_apply_job` |
| Drafts ready | Redo my drafts… (confirm sheet) ⚑ | `POST /jobs/{fp}/redo-drafts` (plain) | `request_regenerate` | `/board/…/regenerate`, `/materials/{fp}/regenerate` | 404 → already (`prep_in_progress`) → spend → free(`prep`) → `execute_regenerate` (claim first, then `rmtree`, then launch) |
| Applied / Interviewing / Offer | Interview scheduled ⚑ | `POST /jobs/{fp}/interview` (plain) | `request_interview` | `/board/…/interview` | 404 → spend (refuses everything) → transition if stage ≠ `interview` → free(`interview_prep`) refuses only the launch → `launch_interview_prep_subprocess` (atomic in-flight gate) |
| Applied / Interviewing | Got an offer | `POST /jobs/{fp}/offer` (plain) | `request_offer` | `/board/…/offer` | 404 → transition if stage ≠ `offer` |
| Applied / Interviewing / Offer | They passed | `POST /jobs/{fp}/they-passed` (plain) | `request_not_selected` | `/board/…/not-selected` | 404 → already → stage in `POST_APPLICATION_STAGES` → `handle_not_selected(reason or "Company passed")` (never `feedback_log`) → notify → `board_not_selected` event |
| Applied / Interviewing / Offer | I withdrew | `POST /jobs/{fp}/withdrew` (plain) | `request_withdraw` | `/board/…/withdraw` | 404 → already → `transition_stage("withdrawn")` → notify |
| Applied / Interviewing / Offer | I withdrew — keep as a backup | `POST /jobs/{fp}/withdrew-backup` (plain) | `request_withdraw_as_fallback` | `/board/…/withdraw-as-fallback` | 404 → already → stage in post-application → `handle_withdraw_as_fallback("Better opportunity")` → notify |
| Interviewing | Undo interview | `POST /jobs/{fp}/undo-interview` (plain) | `request_un_interview` | `/board/…/un-interview` | 404 → stage must be `interview` → `un_interview_job` |
| Later | Bring back | `POST /jobs/{fp}/bring-back` (plain) | `request_reactivate` | `/board/…/reactivate` | 404 → stage must be `waitlisted` → `handle_reactivate` |
| Later | Bring back and research ⚑ | `POST /jobs/{fp}/bring-back-research` (plain) | `request_reactivate_and_prep` | `/board/…/reactivate-and-prep` | 404 → already → stage must be `waitlisted` → spend → free(`prep`) → claim(from `waitlisted`) → folder back → launch |
| Backup | Back in play | `POST /jobs/{fp}/back-in-play` (plain) | `request_promote_from_fallback` | `/board/…/promote-from-fallback` | 404 → stage must be `withdrawn_fallback` → `promote_from_fallback` |
| You passed | Undo pass (sheet: "findajob will forget why you passed. Undo?") | `POST /jobs/{fp}/undo-pass` (plain) | `request_un_reject` | `/board/…/un-reject` | 404 → stage must be `rejected` → `un_reject_job` (deletes `feedback_log`) |
| findajob set this one aside | Bring it back | same `POST /jobs/{fp}/undo-pass` | `request_un_reject` | same | same |
| You passed | Change reason (chips) | `POST /jobs/{fp}/pass-reason` (plain) | `request_change_reject_reason` | `/board/…/change-reject-reason` | 404 → stage must be `rejected` → `change_reject_reason` (keeps `feedback_log` in step) |
| They passed | Undo — they didn't pass | `POST /jobs/{fp}/undo-they-passed` (plain) | `request_un_not_selected` | `/board/…/un-not-selected` | 404 → stage must be `not_selected` → `un_not_selected_job` |
| They passed | Change reason (chips) | `POST /jobs/{fp}/they-passed-reason` (plain) | `request_change_not_selected_reason` (the UPDATE and audit move out of `board_actions.py:1380-1389`) | `/board/…/change-not-selected-reason` | 404 → stage must be `not_selected` → update and audit only when the reason changes |
| They passed | This rejection was for a different job… (sheet) | `POST /jobs/{fp}/different-job` (plain); search uses `GET /jobs/{fp}/other-jobs?q=` | `request_reattribute` (composition moves out of `board_actions.py:1697-1731`) | `/board/…/reattribute-from-archive` | blank target → `bad_target` → source 404 → source must be `not_selected` → target 404 → `un_not_selected_job` + `handle_not_selected(changed_by='archive_reattribute')` with shared `deferred_fs`, one commit, then the file operations |
| Withdrew | Undo withdraw | `POST /jobs/{fp}/undo-withdrew` (plain) | `request_un_withdraw` | `/board/…/un-withdraw` | 404 → stage must be `withdrawn` → `un_withdraw_job` |
| Withdrew | Keep as a backup | `POST /jobs/{fp}/keep-as-backup` (plain) | `request_mark_as_fallback` | `/board/…/mark-as-fallback` | 404 → already → stage must be `withdrawn` → `mark_as_fallback` |
| Check this one (`manual_review`) | "The posting was too short to judge." · Looks fine — keep it | `POST /jobs/{fp}/keep` (plain) | `request_promote` | `/board/…/promote` | 404 → stage in (`manual_review`, `scored`) → `promote_to_scored` |
| Pre-application and passed states | Hide jobs like this… (sheet) | `POST /jobs/{fp}/hide-like-this` (plain) | none: `config_loader.add_prefilter_title_pattern` or `append_profile_excluded_category`, the same calls `exclusion_rule.exclude_apply` makes (`exclusion_rule.py:128-152`) | `/board/jobs/{fp}/exclude` | 404 → choice in (`title`, `describe`) → empty check → `re.compile` → config write |

How outcomes become redirects on the job page:
- `done` gives no parameter. `request_apply` gives `?done=applied`, and the hide route gives `?done=hidden`.
- `already` and `lost_race` give no parameter; the page shows the current state.
- `not_found` gives 404.
- `wrong_stage` gives `?action_error=stale`.
- `prep_running` gives `prep_running`.
- `queue_full` gives `queue_full`.
- `spend_ceiling` gives `spend_ceiling`.
- `free_refused` gives `free_prep`, `free_drafts` or `free_interview`, by action.
- `undo_expired` gives `undo_expired`.
- `bad_target` gives `pick_job`.
- `request_interview` with `launch_note == "free_refused"` gives `?action_error=free_interview`. `already_running` needs no notice, because the page already says "findajob is writing your interview notes." (#1400, `_pack.html`).

## Gate functions (for #1413)

Each action has exactly one shared function in `findajob.actions`. Every route that performs the action calls it. #1413's running-prep guard (gaps 1 and 3) goes inside these functions and nowhere else; the job-page routes add no check of their own.

| Function | Callers after this PR | #1413 target |
|---|---|---|
| `claim_prep_slot` (moved from `board_actions._claim_prep_slot`) | `request_prep`, `request_continue_prep`, `request_reactivate_and_prep`, `execute_regenerate` | gap 3: a running-task predicate inside the conditional `UPDATE` |
| `prep_is_running` (the board's former prep-running check) | `request_apply`, `request_waitlist`, `request_reject`; the page uses it to hide buttons | gaps 1 and 2 |
| `request_prep` | board `/prep`, job `/research` | gap 3 (`/prep` claims from `briefing_ready`) |
| `request_continue_prep` | board `/continue-prep`, materials `/continue-prep`, job `/write` | gap 3 (a second Phase B into the same folder) |
| `request_regenerate` → `execute_regenerate` | board `/regenerate`, materials `/regenerate`, job `/redo-drafts` | gap 3 (deletes the folder of a live run) |
| `request_reactivate_and_prep` | board `/reactivate-and-prep`, job `/bring-back-research` | not listed by #1413; covered if it guards the claim |
| `request_apply` | board `/apply`, job `/applied` | gap 1 (conditional stage write, then the folder move) |
| `request_waitlist` | board `/waitlist`, job `/later` | gap 1 |
| `request_reject` | board `/reject`, materials `/reject`, job `/pass` | gap 1 |
| `request_un_apply`, `request_interview`, `request_offer`, `request_un_interview`, `request_withdraw`, `request_withdraw_as_fallback`, `request_not_selected`, `request_un_not_selected`, `request_change_not_selected_reason`, `request_un_withdraw`, `request_mark_as_fallback`, `request_promote_from_fallback`, `request_reactivate`, `request_un_reject`, `request_change_reject_reason`, `request_promote`, `request_reattribute` | the matching board route and job route | none in #1413 (no folder move during prep) |
| `undo_apply_open` (read-only) | `request_un_apply`, and the page | — |

**Callers that bypass these functions by design.** They call the primitives directly, and a #1413 guard in a `request_*` function will not cover them:
- `scripts/watchdog.py` (reaper resets);
- `findajob.ingest` (`reactivate_from_ingest`, `refresh_active_job`);
- `routes/rejections_review.py` (`handle_not_selected`, `changed_by='gmail_rejection_detector'`);
- `prep/orchestrator.py` (`reset_*`, `resurface_briefing` with `task_id`);
- `materials.py` `rerun-interview-prep` (`materials.py:1170-1223`), which keeps its own path and calls the moved launcher through the alias;
- `materials.py` `edit_save` (#1413 gap 3 lists it separately; this PR does not touch it).

**Where #1401 and #1413 would conflict in a merge.** #1401 lands first, so #1413 rebases onto it.
- The prep-running check at `board_actions.py:950-970` (now `actions.prep_is_running`) and the apply, waitlist and reject bodies (`:784-815`, `:973-987`, `:1277-1294`) shrink to calls of `request_*`. #1413's gap-1 conditional write belongs in `request_apply`, `request_waitlist` and `request_reject`, or in `transition_stage`, `handle_waitlist` and `handle_rejection` beneath them.
- `board_actions.py:452-533`, `:582-622` and `:704-781`, plus `materials.py:1131-1167` and `:1226-1308`, become calls. #1413's gap-3 guard belongs in `claim_prep_slot`, `request_continue_prep` and `execute_regenerate`.
- `_claim_prep_slot` now lives in `actions.py`. Any #1413 edit to the claim's SQL lands there; the alias in `board_actions` stays.
- `docs/architecture/board-lifecycle.md` (the routes table and the generator-subprocess section) and `AGENTS.md:200-204` (§ Board Routes, "The prep claim is atomic and first") are edited by both PRs.
- `CHANGELOG.md` `[Unreleased]`: both PRs add entries.
- The templates `_status_cell.html` and `_reject_cell.html`: #1413 edits them, this PR does not, so there is no conflict.

## Gate order: what changes for existing routes

The shared order is the board route's order, except where noted. A refusal in the new order still comes before any write.

| Route | Today | After | Combination that answers differently |
|---|---|---|---|
| board `/continue-prep` (`:726-761`) | spend → free → 404 → already → 409 → claim | 404 → already → free → 409 → spend → claim | An unknown fingerprint during a refusal now gets 404 (was 402 or 409). A `prep_in_progress` or `materials_drafted` row during a refusal now gets its row back (was 402 or 409). A non-`briefing_ready` row during a pause now gets 409 with the stage detail (was 409 with the sentence). `test_free_mode_launch_gate.py:405-420` uses claimable rows, so it is unaffected. |
| board `/regenerate` (`:542-571`) | spend → free → 404 → already → claim | 404 → already → spend → free → claim | An unknown fingerprint or a `prep_in_progress` row during a refusal. `test_routes_spend_ceiling_launch_gate.py:161-169` posts a `scored` row, so it is unaffected. |
| board `/interview` (`:864-893`) | spend → 404 → … | 404 → spend → … | An unknown fingerprint during a budget refusal. |
| materials `/regenerate` (`:1146-1167`) | 404 → already → free → claim (**no spend check**) | 404 → already → spend → free → claim | It now refuses when the budget is used up: 303 to `/materials/?regen_error=spend_ceiling`, plus one notice line in `materials/index.html` (open question 1). |
| materials `/continue-prep`, `/reject`; board `/prep`, `/reactivate-and-prep`, apply, waitlist, reject and the rest | — | unchanged | none |

Handlers that check no source stage today keep not checking: apply, interview, offer, withdraw, waitlist, reject and regenerate. The job page shows each button only in its listed states. Adding stage preconditions would change the board's behaviour (open question 3).

## New strings

The approved strings are used exactly as briefed: the button labels in the inventory table, "findajob will forget why you passed. Undo?", "Undo — they didn't pass", "This rejection was for a different job…", "Hide jobs like this…", "Hide titles like '<…>'", "Describe what to avoid", "Advanced", "Marked as applied" with Undo, "The posting was too short to judge.", "Looks fine — keep it", "Your drafts stopped before they finished.", "Finish my drafts", "Research stopped before it finished.", "findajob set this one aside", "Bring it back", "This document didn't load. Reload the page to try again.", and "Not a good fit".

Strings this plan adds still need sign-off. Where #1400 already has a sentence, it is reused first (`jobs.py:58-66`, `materials._free_mode_notice`).

| Code / place | Proposed text | Source |
|---|---|---|
| `spend_ceiling` | "Your monthly budget is used up." | reused from #1400 |
| `free_prep`, `free_drafts`, `free_interview` | the live sentence from `_free_mode_notice("free_mode_refused", kinds)`; nothing once the refusal has lifted | reused |
| `queue_full` | "findajob is already working on other jobs. Try again in a few minutes." | **new** (no number shown) |
| `prep_running` | "findajob is still working on this job. Try again when it finishes." | **new** |
| `undo_expired` | "It's too late to undo that here." | **new** |
| `stale` | "This job changed since the page loaded. Here's where it is now." | **new** |
| `pick_job` | "Choose the job this rejection was for." | **new** |
| `hide_empty`, `hide_pattern`, `hide_failed` | "Write what to hide first." / "findajob couldn't read that pattern." / "findajob couldn't save that. Try again." | **new** |
| `?done=hidden` | "findajob will hide jobs like this from now on." | **new** |
| Redo-drafts sheet | "findajob will delete these drafts and write new ones. Redo them?" with **Redo my drafts** and **Cancel** | **new** |
| Different-job sheet | the search box placeholder "Search your jobs", the empty result "No jobs match.", and **Move it** | **new** |
| Synthetic job (outreach) | **I sent it**, and the toast "Marked as sent." (the sample page already uses it, `ui/sample.html:79`) | **new** (open question 8) |

## Tasks

Each task is one implementer's unit. Every task runs test first, then code, then a focused run with `-rf`, then a commit. ⚑ marks a task that touches a gate and gets the deeper review.

### 1. ⚑ Move the prep plumbing into `findajob.actions` (no behaviour change)
- **Files:**
  - modify `src/findajob/actions.py` and `src/findajob/web/routes/board_actions.py`;
  - modify `tests/test_apply_snapshot.py` (also patch `findajob.actions.log_event`);
  - create `tests/test_actions_prep_plumbing.py`.
- **Steps:**
  - [ ] Test first: every alias in `board_actions` is the same object as its `actions` counterpart:
    - `board_actions._claim_prep_slot is actions.claim_prep_slot`;
    - `MAX_CONCURRENT_PREPS`, `_launch_prep_subprocess`, `_launch_interview_prep_subprocess`, `_transition_stage`, `_move_folder_to_applied`, `_execute_regenerate`;
    - `actions.prep_is_running` returns True for `prep_in_progress`, and for `briefing_ready` with a running `prep_phase_b` task;
    - `actions.undo_apply_open` is True for an audit row 10 seconds old and False for one 40 seconds old.
  - [ ] Move the functions listed in Design decision 2 into `actions.py` under a heading `# ── prep launch and gated transitions ──`. Keep their docstrings, the `#957` and `#958` comments, and the PID backfill.
  - [ ] Module-level imports: `record_start`, `record_start_if_idle`, `record_failed`, `TASK_ID_ENV_VAR` and `PREP_TASK_KINDS` from `background_tasks`, and `IMAGE_ROOT`, which is already imported.
  - [ ] `move_folder_to_applied` keeps resolving with `BASE` read at call time. Both test files already patch `board_actions.BASE` and `actions.BASE` (`test_board_actions.py:87-91`, `test_apply_snapshot.py:116-117`).
  - [ ] **Re-point every test patch in the same commit.** An alias keeps an import working, but a patch on the alias no longer reaches code that now lives in `actions.py`. Such a test then fails, or passes while it checks nothing. For each patch below, patch the `findajob.actions` name, or both names when the board module still reads its own copy:
    - `board_actions.BASE`: `test_routes_spend_ceiling_launch_gate.py:95,129`, `test_outcomes.py:297`, `test_briefing_window_e2e.py:88`, `test_routes_dashboard_first_triage_banner.py:82`, `test_free_mode_launch_gate.py:367`, `test_prep_folder_stale_prefix.py:56`, `test_board_actions.py:90`, `test_apply_snapshot.py:116`. If one of these is missed, a launcher writes into the real `BASE`.
    - `board_actions.log_event`: `test_apply_snapshot.py:135`.
    - `board_actions.write_audit`: `test_audit_atomicity.py:125`.
    - These become dead in Tasks 2 and 3, when the handler calls a `request_*` function; re-point them in those tasks: `board_actions._launch_interview_prep_subprocess` (`test_board_actions.py:1599`; `test_materials_interview_rerun.py:95,135` stays, because `materials.py` looks the name up on `board_actions` at call time) and `board_actions.handle_not_selected` (`test_board_actions.py:2567`).
    - Find any others with `grep -rnE "(patch|setattr)\(.*board_actions" tests`. `board_actions.subprocess` is the shared module object and needs no change.
    - The foreman grants one full-suite slot after Tasks 1–3, because a focused run cannot show a dead patch.
  - [ ] In `board_actions`, bind the old names to the moved objects. The board's prep-running check goes away: apply, waitlist and reject get the same refusal (and the same 409 detail) from `request_apply`, `request_waitlist` and `request_reject`, which call `actions.prep_is_running`. `un_apply` calls `request_un_apply`, which calls `actions.undo_apply_open`.
- **Verification:** `uv run pytest tests/test_actions_prep_plumbing.py tests/test_prep_atomic_claim.py tests/test_audit_atomicity.py tests/test_apply_snapshot.py tests/test_board_actions.py tests/test_materials_interview_rerun.py tests/test_prep_subprocess_failure.py -q -rf`. All pass, and no existing assertion is edited.
- **Commit:** `refactor(actions): move the prep claim, launchers and stage helpers into findajob.actions (#1401)`

### 2. ⚑ Shared gate functions for the five prep-launching actions
- **Files:**
  - modify `actions.py` (add `ActionResult`, `request_prep`, `request_continue_prep`, `request_regenerate`, `request_reactivate_and_prep`, `request_interview`);
  - rewire `board_actions.prep`, `continue_prep`, `regenerate`, `reactivate_and_prep`, `interview`;
  - rewire `materials.continue_prep_from_materials` and `regenerate_from_materials`;
  - `templates/materials/index.html`: one `{% if regen_error == 'spend_ceiling' %}` line using the existing banner markup;
  - create `tests/test_actions_gates_prep.py`.
- **Steps:**
  - [ ] Tests first, at the function level on an `init_test_db` database, with `subprocess.Popen` faked and the spend and free gates patched:
    - for each function and each outcome in the table: already, wrong stage, spend, free, queue full (seed three `prep_in_progress` rows), lost race, done;
    - on every refusal: stage unchanged, no `background_tasks` row, no `Popen` call;
    - `request_continue_prep(resurface_kept_briefing=True)` on `scored` with a briefing folder ends in `prep_in_progress`; with `False` it returns `wrong_stage`;
    - `request_interview` during a budget refusal makes no stage change; during a free refusal it changes the stage, returns `launch_note == "free_refused"`, and does not launch.
  - [ ] Implement, using the gate order in the inventory table. `source_event` is a keyword argument, so the board and materials keep their `log_event` names (`web_continue_prep_dispatched`, `web_continue_prep_dispatched_from_materials`, `web_regen_dispatched`, `web_regen_dispatched_from_materials`, `web_prep_dispatched`, `web_reactivate_and_prep_dispatched`).
  - [ ] Board routes map outcomes to today's responses:
    - `spend_ceiling` → the same 402 text built from `result.spend` (`board_actions.py:484-489`);
    - `free_refused` → `free_mode_refusal(result.sentence)`;
    - `queue_full` → `_prep_queue_full_response()`;
    - `already` and `lost_race` → the current row (`reactivate_and_prep` returns `""`);
    - `done` → the row, or `_row_leaves("flagged")`.
    - `interview` rebuilds today's toast text from `stage_changed` and `launch_note` (`:884-893`).
  - [ ] Materials routes map to their existing redirects (`materials.py:1153-1167`, `:1262-1308`), plus `regen_error=spend_ceiling`.
- **Verification:** `uv run pytest tests/test_actions_gates_prep.py tests/test_board_actions.py tests/test_routes_spend_ceiling_launch_gate.py tests/test_free_mode_launch_gate.py tests/test_materials_briefing_gate.py tests/test_briefing_window_e2e.py tests/test_prep_phase_split.py tests/test_materials_index_briefing_ready.py tests/test_web_board_company_history.py tests/test_outcomes.py -q -rf`. No existing assertion is edited; any test that pins an order in the "Gate order" table is reported to the foreman, not rewritten.
- **Commit:** `refactor(actions): one gate function per prep-launching action, shared by board and materials routes (#1401)`

### 3. ⚑ Shared gate functions for the folder-moving actions and the plain transitions
- **Files:**
  - modify `actions.py` (add the remaining `request_*` functions from the inventory table, plus `reattribute_candidates(db, q, exclude)`, moved from the SQL at `board_actions.py:1657-1665`);
  - rewire the corresponding `board_actions` handlers and `materials.reject_from_materials`;
  - create `tests/test_actions_gates_transitions.py`.
- **Steps:**
  - [ ] Tests first, with the folder-moving functions (`request_apply`, `request_un_apply`, `request_waitlist`, `request_reject`) in their own test class:
    - `prep_running` at `briefing_ready` with a running `prep_phase_b` task leaves the folder in place;
    - `already` is a no-op;
    - `done` moves the folder;
    - `request_reject` writes `feedback_log` for a real job and not for a synthetic one;
    - `request_not_selected` never writes `feedback_log`;
    - `request_un_apply` returns `undo_expired` for a 40-second-old row;
    - `request_reattribute` rolls back both rows when the target is missing.
    
    The plain transitions get one test each for wrong stage and done.
  - [ ] Implement. Board handlers keep their 404 and 409 detail strings and response bodies (toasts through `_stage_change_toast_html`, `_row_leaves`, the re-rendered cells). Each body becomes a lookup, a call, and a mapping of the result.
  - [ ] `jobs_search` keeps its template and calls `actions.reattribute_candidates`.
- **Verification:** `uv run pytest tests/test_actions_gates_transitions.py tests/test_board_actions.py tests/test_web_board_archive.py tests/test_web_board_waitlist.py tests/test_web_board_applied.py tests/test_web_board_not_selected.py tests/test_web_board_dashboard.py tests/test_web_row_fade.py tests/test_materials_briefing_gate.py tests/test_prep_folder_stale_prefix.py tests/test_outcomes.py tests/test_routes_rejections_review.py -q -rf`.
- **Commit:** `refactor(actions): one gate function per board transition (#1401)`

### 4. Rename "Low Fit Score" to "Not a good fit", keeping the old label as an alias
- **Files:**
  - `src/findajob/config_loader.py` (lines 39-51 and 473-484, `load_reject_reasons`, `load_scorer_scopes`);
  - `scripts/cleanup_reject_reasons.py`;
  - `config/reject_reasons.yaml.example`;
  - tests: `tests/test_config_loader.py`, `tests/test_cleanup_reject_reasons.py`, and a new case in `tests/test_eval_made_up_data.py` if needed.
- **Steps:**
  - [ ] Tests first:
    - with no file: `"Not a good fit"` takes position 8 in `load_reject_reasons()[0]`, and both labels are title-signal;
    - `load_scorer_scopes()["Low Fit Score"] == "role"`, and the keys now also include the alias (edit the assertion at `test_config_loader.py:596` to `set(_DEFAULT_REJECT_REASONS) | {"Low Fit Score"}`);
    - a file saved from the defaults, with "Not a good fit" as title-signal and an explicit `company` scope, gives the alias the same title-signal and `company`;
    - a file that lists "Low Fit Score" itself is left exactly as written;
    - the cleanup script leaves a stored "Low Fit Score" alone on a stack using the defaults.
  - [ ] Add `REJECT_REASON_ALIASES: dict[str, str] = {"Low Fit Score": "Not a good fit"}`. In the defaults, put `"Not a good fit"` in the reasons tuple; put both labels in the title-signal set and both in the scope map (old label commented as an alias).
  - [ ] Apply the alias when the files are read, in both loaders, only when the old label is not a listed reason.
  - [ ] Add `canonical |= frozenset(REJECT_REASON_ALIASES)` to the cleanup script.
  - [ ] Rename the label in all three places in the `.example` file, with a one-line comment about the alias.
  - [ ] Stored rows are not rewritten. `evals/learning_loop/templates.yaml` keeps "Low Fit Score" (an alias with the same scope); confirm `test_eval_made_up_data.py:306-307` still passes.
- **Verification:** `uv run pytest tests/test_config_loader.py tests/test_cleanup_reject_reasons.py tests/test_eval_made_up_data.py tests/test_routes_settings_reject_reasons.py -q -rf` (if that last file does not exist, use the file `grep -l reject-reasons tests/` names).
- **Commit:** `feat: the default reject reason "Low Fit Score" is now "Not a good fit"; stored rows keep their meaning (#1401)`

### 5. The page's action model: which buttons, interrupted prep, set aside, notices
- **Files:**
  - create `src/findajob/web/job_actions.py` (plain Python, no FastAPI);
  - modify `src/findajob/web/job_story.py` (`status_pill` and `end_step` get `set_aside: bool = False`);
  - create `tests/test_job_actions.py`; extend `tests/test_job_story.py`.
- **Contract (used by Tasks 6-7):**
  - `Button(label, route, kind, confirm: str | None, sheet: str | None)`.
  - `ActionPanel(heading: str | None, line: str | None, buttons: list[Button], pass_reasons: tuple[str, ...], change_reasons: tuple[str, ...], current_reason: str, hide_like_this: bool, different_job: bool)`.
  - `build_panel(*, stage, synthetic, dupe, has_briefing, interrupted, set_aside, prep_running, reasons) -> ActionPanel`. It follows the inventory table.
    - While `prep_running`, it returns no buttons that move the folder. `prep_in_progress` gives an empty panel.
    - Dupes ("Already listed") give an empty panel (open question 9).
    - Synthetic jobs get "I sent it" (open question 8).
  - `pass_reason_chips(reasons) -> tuple[str, ...]`: the user's `load_reject_reasons()` order, with "Not relevant" (case-insensitive) moved first when present.
  - `interrupted_prep(db, job_id, stage, has_briefing) -> Literal["research", "drafts"] | None`, per Design decision 5.
  - `set_aside_by_findajob(db, job_id, stage, dupe) -> bool`, per Design decision 6.
  - `NOTICES: dict[str, str]` for the fixed `action_error` codes, and `FREE_KINDS = {"free_prep": ("prep",), "free_drafts": ("prep_phase_b",), "free_interview": ("interview_prep",)}`. `notice(code)` returns `""` for anything else.
  - `hide_phrase(title) -> str`: the words `exclusion_rule._draft_title_pattern(title)` matches, joined by spaces.
- **Steps:**
  - [ ] Tests first:
    - a panel for every state in the inventory table (labels and routes exact);
    - interrupted-prep cases:
      - Phase A failed at `scored` with no briefing → `"research"`;
      - Phase B failed at `briefing_ready` → `"drafts"`;
      - Phase B paused → `"drafts"`;
      - `scored` with a kept briefing and a failed newest task → `"drafts"`;
      - newest task `succeeded` → `None`;
      - `running` → `None`;
    - set-aside cases:
      - blank-company triage reject (`old_value='discovered'`) → True;
      - user reject from `scored` → False;
      - synthetic user reject (no `feedback_log` row) → False;
      - dupe → False;
    - `status_pill("rejected", set_aside=True) == ("findajob set this one aside", "")`;
    - every label and notice passes `plain_copy_problems`;
    - `notice("<b>x</b>") == ""`.
  - [ ] Implement until green.
- **Verification:** `uv run pytest tests/test_job_actions.py tests/test_job_story.py -q -rf`.
- **Commit:** `feat(web): job page action model: buttons per state, interrupted prep, set aside (#1401)`

### 6. ⚑ The job-page routes, guard classification and the cross-site test
- **Files:**
  - modify `src/findajob/web/routes/jobs.py`;
  - modify `tests/test_web_htmx_guard.py` (`PLAIN_FORM_ROUTES`);
  - modify `tests/test_web_cross_site.py`;
  - create `tests/test_web_job_actions.py` (reusing `tests/job_page_seed.py`).
- **Steps:**
  - [ ] Tests first, in `test_web_job_actions.py`, one test per inventory row, posted **without** `HX-Request`:
    - each gives 303 to `/jobs/fp/…#actions` and the expected stage, with `Popen` faked;
    - `pass` writes `feedback_log`; `they-passed` does not;
    - each refusal code lands on its notice;
    - an unknown fingerprint gives 404;
    - `undo-applied` without `HX-Request` gives 403; with it, in the window, it gives 200 with `HX-Redirect`; after 30 seconds, `HX-Redirect` to `?action_error=undo_expired`.
  - [ ] Add one route per inventory row. Each looks up nothing itself beyond what a redirect needs, calls the `actions.request_*` function, and maps the result with one helper `_back(fp, *, done=None, error=None)`. The routes add no gate of their own.
  - [ ] `undo-applied` gets `dependencies=[Depends(require_htmx)]`.
  - [ ] Add `GET /jobs/{fp}/other-jobs?q=`, which returns `templates/jobs/_other_jobs.html`: `actions.reattribute_candidates` rows as radio inputs `target_fingerprint`, with labels from `status_pill` (never a stage code) and no Tailwind classes.
  - [ ] Add a `# job page (#1401): <form method="post">` block to `PLAIN_FORM_ROUTES` with every new plain route, including `hide-like-this` from Task 7. `undo-applied` is not listed.
  - [ ] Cross-site test: `test_every_job_page_post_rejects_cross_site`, parametrized over `(method, path)` collected from `create_app(...).routes` where the path starts with `/jobs/` and the method is unsafe.
    - Assert the collected set equals a literal `EXPECTED_JOB_ROUTES` (the inventory), so an empty or partial collection fails.
    - For each route: seed a job at a state where the action would succeed, post with `Origin: https://evil.example` and `Sec-Fetch-Site: cross-site`, and send `HX-Request: true` too for HTMX-gated routes so the 403 comes from the middleware.
    - Assert 403 with "cross-site" in the body; the row's `stage`, `reject_reason`, `updated_at` and `relevance_score` unchanged; no `feedback_log` row; `Popen` not called; `prefilter_rules.yaml` and `profile.md` unchanged.
- **Verification:** `uv run pytest tests/test_web_job_actions.py tests/test_web_htmx_guard.py tests/test_web_cross_site.py tests/test_web_job_page.py -q -rf`.
- **Commit:** `feat(web): every job action as a plain form post on the job page (#1401)`

### 7. Templates: the action panel, sheets, toast, Hide jobs like this, editor load failure
- **Files:**
  - create `templates/jobs/_actions.html` and `templates/jobs/_sheets.html`;
  - modify `templates/jobs/job.html`, `templates/jobs/_doc.html`, `static/job_page.js` and `static/ui.css` (`.job-actions`, `.chips` under the job-page section, using tokens only);
  - modify `routes/jobs.py` (page context, plus `POST /jobs/{fp}/hide-like-this`);
  - extend `tests/test_web_job_actions.py`.
- **Steps:**
  - [ ] Tests first: render each state and assert the exact button labels and form actions.
    - `?done=applied` inside the window shows "Marked as applied" and an Undo with `hx-post="/jobs/fp/undo-applied"`. Outside the window it shows no Undo and no toast.
    - Pass ▾ lists the chips with "Not relevant" first.
    - The hide sheet contains "Hide titles like '…'", "Describe what to avoid" and a `<details><summary>Advanced</summary>` holding the drafted pattern.
    - `hide-like-this` with `choice=title` calls `add_prefilter_title_pattern` (patched) with the edited pattern; `choice=describe` calls `append_profile_excluded_category`.
    - An invalid pattern gives `?action_error=hide_pattern`, and no `ConfigError` text appears.
    - `job_page.js` contains "This document didn't load. Reload the page to try again."
    - The visible text passes `assert_plain` in every state.
  - [ ] `_actions.html` (`id="actions"`, placed under the header):
    - the heading and line for "Check this one" and for an interrupted prep;
    - buttons as plain one-button forms (`button(label, kind, form=route)`);
    - Pass ▾ as a `<details class="menu">` of `<form method="post" action="/jobs/{fp}/pass">` chips, each with a hidden `reason`;
    - Change reason with the current reason marked `on`, plus the stored reason shown as written when it is not in the list;
    - confirm buttons as `sheet_trigger`.
  - [ ] `_sheets.html`, built with the `sheet` macro: the redo-drafts confirm, the undo-pass confirm, different-job (an `hx-get` search to `/jobs/{fp}/other-jobs` into the form, then submit), and Hide jobs like this.
  - [ ] Notices appear in a `role="status"` card from `job_actions.notice`.
  - [ ] The toast is drawn inline (not `oob`).
  - [ ] `_doc.html`: the Edit button's `.catch(() => {})` (line 20) becomes `.catch(() => { msg = jobPage.LOAD_FAILED })`. `job_page.js` defines `LOAD_FAILED`, which keeps the apostrophe out of the single-quoted Alpine attribute.
  - [ ] `job_page.js` strips `done` with `history.replaceState`.
  - [ ] Existing bug (the foreman ruled to fold it in): the materials continue-prep budget refusal redirects to `/materials/?continue_prep_error=spend_ceiling`, but `templates/materials/index.html` reads only `regen_error`, so nothing shows. Show the existing approved banner "Your monthly budget is used up." for `continue_prep_error == 'spend_ceiling'` too (reuse the markup at `index.html:30-33`), and add a route test. No new string, no code or number in the text.
  - [ ] Hide route: `choice`, `pattern`, `sentence`. It validates, then calls the same `config_loader` functions as `exclusion_rule.exclude_apply`, and redirects with `?done=hidden`. It is a plain form (already listed in Task 6).
- **Verification:** `uv run pytest tests/test_web_job_actions.py tests/test_web_job_page.py tests/test_routes_exclusion_rule*.py -q -rf` (use the existing exclusion-rule test file; find it with `grep -l "/exclude" tests/`).
- **Commit:** `feat(web): action buttons, sheets, undo toast and "Hide jobs like this" on the job page (#1401)`

### 8. Copy pin and documentation
- **Files:**
  - extend `tests/test_web_job_page_copy.py` (new variants: set aside, interrupted Phase A, interrupted Phase B, check this one, backup, later, each notice code);
  - the docs listed under Documentation Impact.
- **Steps:**
  - [ ] Each variant passes `assert_plain`. The visible text contains no "Low Fit", no stage code, and no "regex", "pattern" or "prefilter" outside `<details>` Advanced. Advanced may show the pattern, but its label must not say "regex".
  - [ ] Write the docs. Also update the stale location references from the Task 1 review: `docs/architecture/find-prep-learn.md:37` (`_claim_prep_slot` now lives in `findajob.actions` as `claim_prep_slot`), and the comments at `src/findajob/background_tasks.py:192` and `src/findajob/interview/orchestrator.py:120`.
- **Verification:** `uv run pytest tests/test_web_job_page_copy.py -q -rf`; `git diff --stat` touches only the test and the docs.
- **Commit:** `docs: job page actions, shared gate functions and the reason rename (#1401)`

## Documentation Impact
- **`AGENTS.md`**
  - § Web is the Write Surface (lines 88-94): every transition runs through a shared `request_*` gate function in `findajob.actions`, called by the board handler and the job-page route. The new rule: "add the gate function, then the web handlers".
  - § Board Routes (line 201): `board_actions._claim_prep_slot` becomes `findajob.actions.claim_prep_slot`, and every prep-launching gate function starts with it.
  - Line 82 (the authorization paragraph) is unchanged; the classification rule already covers the new routes.
- **`docs/architecture/board-lifecycle.md`**
  - Opening paragraph: describe the `request_*` layer.
  - Routes table: a "Job page" column, or a second table listing each `/jobs/{fp}/…` route and its shared function.
  - Note the materials regenerate budget check.
  - The gate-order changes from the table above.
  - Reject reasons: "Not a good fit" and the alias rule.
- **`docs/architecture/web-frontend.md`**
  - § Job page (#1400): replace "GET only, so it adds no entry to the HTMX-guard inventory" with the new routes. Add the `?done` and `?action_error` contract, the undo window rule, the interrupted-prep and set-aside rules, and the Hide jobs like this path.
  - § Free mode surfaces → Refused launches: add the job page's `free_*` codes.
- **`docs/architecture/file-map.md`:** add `web/job_actions.py`, `templates/jobs/_actions.html`, `_sheets.html` and `_other_jobs.html`, and the new tests. Amend the `actions.py` line (prep launch and gate functions) and the `board_actions.py` line (handlers delegate).
- **`docs/usage.md:222`:** item 8 becomes **Not a good fit**, in plain words. Add a sentence: older passes keep the label "Low Fit Score" and still teach findajob the same thing.
- **`config/reject_reasons.yaml.example`:** done in Task 4.
- **`CHANGELOG.md` `[Unreleased]`**
  - `### Changed`: the default reason rename (visible on today's board, where an old label shows "(legacy)" in the change-reason dropdown, `_change_reject_reason_cell.html:30-31`).
  - The materials-page "Redo" now refuses when the monthly budget is used up.
  - No Added entry for the job page actions, because the page is unlinked until #1406.
- **README, `docs/getting-started/*`, `docs/operations/config-reference.md`:** none. No new environment variable or config key; `REJECT_REASON_ALIASES` is code.
- **Specs:** no #1395 stage-2 spec file exists under `docs/superpowers/specs/`, so there is nothing to amend.

## Verification gate
- `uv run ruff check src/ scripts/ tests/`, `uv run ruff format --check src/ scripts/ tests/`, and `uv run mypy src/findajob/`.
- The focused runs from Tasks 1-8, in the foreground. CI's serial suite is the full gate.
- `git diff origin/main -- src/findajob/web/templates/board/` is empty, which confirms #1137 and the board cells are untouched.
- Screenshots at 1280 px and 390 px: New with Pass open, Drafts ready with the redo sheet, Applied with the toast, They passed with the different-job sheet, interrupted Phase B, and the Hide sheet with Advanced open.
- A manual check on a seeded stack: I applied, then Undo within 30 seconds, then a reload after 30 seconds shows no Undo.
- A deep review of Tasks 1, 2, 3 and 6 (the gate tasks), and one code review before the merge with every finding answered.

## Self-review checklist
- **Coverage:**
  - research, later, pass with reason: Tasks 2, 3, 5, 6, 7;
  - write application: Task 2 and Tasks 5-7;
  - I applied and undo: Tasks 3, 6, 7;
  - interview, offer, they passed, withdrew, backup, bring back, undo pass, change reason, different job: Tasks 3, 5-7;
  - Hide jobs like this: Task 7;
  - guard and cross-site: Task 6;
  - interrupted-prep button: Tasks 5 and 7;
  - rename: Task 4;
  - editor load failure: Task 7;
  - copy: Task 8.
- **Cross-task names:** `ActionResult` and `request_*` (Tasks 2-3, used in 6); `claim_prep_slot`, `prep_is_running` and `undo_apply_open` (Task 1); `job_actions.build_panel`, `interrupted_prep`, `set_aside_by_findajob`, `NOTICES`, `FREE_KINDS` and `hide_phrase` (Task 5); `REJECT_REASON_ALIASES` (Task 4).
- No placeholders, no migration, and no `cost_rollups` import in `routes/jobs.py`. Board responses are unchanged apart from the "Gate order" table.

## Open questions
1. **Materials "Redo" budget check.** One shared `request_regenerate` adds the spend gate the materials route lacks today (`materials.py:1131-1167`). That needs one banner line on the old materials page. Recommendation: accept it as a fix (the LLM transport already refuses mid-run).
2. **Gate-order edge cases** on board continue-prep, regenerate and interview (table above). These change only for an unknown fingerprint, or for an idempotent row while a refusal is active. Accept?
3. **No source-stage check today** in apply, interview, offer, withdraw, waitlist, reject and regenerate. The shared functions keep that; the page shows each button only in its listed states. Should a later issue add stage preconditions?
4. **"findajob set this one aside" scope.** As specified, it matches only rows triage rejected itself: the blank-company case (`orchestrator.py:470-477`), plus duplicates, which already read "Already listed". Rows the title rules set aside stay at `scored` with a weak match and read "New". Were those meant? If so, the rule would be "`scored` with a hard-reject note", with Bring it back = `promote_to_scored`.
5. **Hide jobs like this: no preview or danger check.** As with #653, the rule is written as entered and affects only future jobs. A Stage-1 rule skips the LLM, so a broad rule silently hides good jobs (AGENTS.md § Rejection-Driven Filter Proposals). Add a plain confirm that lists the active good matches it would also hide (reuse `filter_proposals._preview`)? It would need new copy.
6. **"Hide titles like '<title>'".** Should the quote show the job's title, or the shorter phrase the drafted pattern matches (seniority words dropped, first four words kept; `exclusion_rule.py:56-77`)? The plan shows the phrase. With the raw title, the words would not match what is hidden.
7. **Notes editing and "Re-run interview prep".** #1400 deferred both to #1401 (plan § Foreman rulings and Not in scope), but the approved spec does not list them. Are they in this PR or a follow-up? If in, notes gets `POST /jobs/{fp}/notes` through a shared `actions.save_notes`, extracted from `board_actions.py:1421-1436`.
8. **Synthetic (outreach) jobs.** The board says "Sent Outreach" (`_status_cell.html:52`). Is "I sent it" with "Marked as sent." right?
9. **Board actions the spec leaves out.**
   - Apply and Later at Briefing ready (`_status_cell.html:42-57`).
   - Pass and Later at Drafts ready.
   - Research from Check this one (`:37-39`).
   - Pass at Check this one, at Later (the Waitlist tab's reject cell) and at Backup.
   - What Offer shows (the plan: They passed, I withdrew, I withdrew — keep as a backup, Interview scheduled).
   - Duplicates ("Already listed"): no buttons in this plan.
   - `response_received`: treated like Applied, but not-selected refuses it (`board_actions.py:1265`).
   - "Looks fine — keep it" for weak `scored` rows (`_archive_actions_cell.html:20-24`).
10. **"Check this one" wording.** `manual_review` also holds rows whose scoring failed (`triage/null_score_retry.py`), so "The posting was too short to judge." is not always true. Show the sentence only when `raw_jd_text` is short, and otherwise show the heading alone?
11. **Showing a stored "Low Fit Score".** The page shows a stored reason as written, and "score" fails `assert_plain`. Show `REJECT_REASON_ALIASES[old]` on the new page only, without rewriting the row?
12. **Stale interrupted state.** A job whose last prep failed long ago, and which has since been passed on and brought back, still shows "Research stopped before it finished." Accept, or require the failed task to be newer than the newest stage change?
13. **New strings.** The table under "New strings" needs sign-off before Task 7.


## Rulings on the open questions (2026-11-30)

These override anything above that disagrees.

- **Rename (Task 4):** apply the alias when the files are read, and in `cleanup_reject_reasons.py`. No row is rewritten, there is no migration, and user files are untouched.
- **Q1:** accepted. The materials-page Redo gains the budget check, with the reused line "Your monthly budget is used up."
- **Q2:** each board route keeps its **current** gate order inside its shared function. Nothing changes on the old pages. The "Gate order" table above is void except for the materials Redo row (Q1). A shared function that serves routes with different orders takes the order from its caller (for example a keyword argument), or the route keeps its earlier checks before the call. Pick the simpler one per function and state it in the docstring.
- **Q3:** no stage preconditions here. That work belongs with #1413.
- **Q4:** keep the narrow meaning (rows triage closed by itself). Rows at `discovered` or `enriched` get **no buttons**, so a user pass cannot start from those stages, and the set-aside signal stays unambiguous.
- **Q5:** ship "Hide jobs like this…" as #653 does now, with no preview. The PR body says the rule affects new finds only. The preview idea goes in as a comment on the epic, not as scope here.
- **Q6:** quote the matched words, not the full title.
- **Q7:** notes editing and "Re-run interview prep" are out of scope. A comment on the epic records them.
- **Q8:** synthetic jobs: **I sent it**, with the toast "Marked as sent."
- **Q9:** add every board action the spec left out, with copy that is already approved:
  - at Briefing ready: I applied, Later;
  - at Drafts ready: Pass ▾, Later;
  - at Check this one: Research it, Pass ▾;
  - at Later and at Backup: Pass ▾;
  - Offer shows the post-application set.
  
  `response_received` reads like Applied, minus They passed (the handler refuses it there). Duplicates get no buttons.
- **Q10:** "The posting was too short to judge." shows only when the stored posting really is short. Otherwise only the heading shows.
- **Q11:** a stored "Low Fit Score" shows as "Not a good fit" on the new page only. The row is not rewritten.
- **Q12:** the interrupted-prep line shows only when the failed or paused task is newer than the job's last stage change (`stage_updated`).
- **Q13:** every string in the "New strings" table is approved as written.

### Rulings after the Task 5 review

- **R1:** add "Later" at Check this one (`manual_review`), and "Looks fine — keep it" at `scored`, but only for jobs the board counts as weak matches. Both use the board's own rules and only approved copy.
- **R2:** no "Interview scheduled" at Interviewing (as on the board). Re-running interview prep stays with #1406.
- **R3:** a user file that still lists "Low Fit Score" keeps that label; the user's own list wins. The PR body says so.
- **R4:** the #653 slash-in-title drafting gap is noted on #1406. No fix here.
- **Q12 detail:** "the last stage change" is the later of `stage_updated` and the job's newest `audit_log` stage row, because pass, undo, later and bring back do not write `stage_updated`.
- **PR body:** the full-suite result at 579da233 was 7264 passed. 59 failures came from a broken scratch venv in 4 files, which re-ran clean (167/167).
