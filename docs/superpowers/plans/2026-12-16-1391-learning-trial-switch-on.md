# Switch on the scorer's learning trial (#1391) Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Spec:** [`docs/superpowers/specs/2026-11-29-1337-scorer-learning-loop.md`](../specs/2026-11-29-1337-scorer-learning-loop.md). §7.3 "What it must add" sets the scope.

## 0. Rulings and amendments (read first; they override the body where they differ)

Rulings (2026-12-16):

- **Switch on: build it.** §7.3 entry criteria are recorded on #1391. The in-instance review is met before roll-out, not before build.
- **Tier 1 (§8.2 item 2): never lower a Tier 1 target-company job below 6.** It errs toward not lowering, like the target-title cap.
- **Mode:** `FINDAJOB_LEARNED_ADJUSTMENT` keeps `shadow` as its default. `on` is set per instance in `data/.env`. An upgrade changes no score.
- **Strings approved as written:**
  - tag: "Ranked lower: looks like jobs you passed on"
  - button: "No, this one's fine"
  - notice after the tap: "Back at its original score."
  - weekly sentence when on: `findajob ranked N new jobs lower because they look like ones you passed on for "<reason>".`
  - the job-page sentence is unchanged.
- **The old prompt hint stays dropped** (#1394).

Amendments by the coordinator. They take precedence over the body below.

- **M1, the Tier 1 source (replaces A1's use of `jobs.company_tier`).**
  - The floor uses the same Tier 1 list the scorer's prompt promises the floor for: the profile's Target Companies section (`config/roles/job_scorer.md`, "TIER 1 COMPANY EXCEPTION").
  - Do **not** use `jobs.company_tier` (`config/companies_of_interest.txt`) or `config/target_companies.md`. They are separate lists, and either can be absent while the prompt still applies the floor.
  - Add `findajob.profile.target_company_names(profile_text) -> list[str]`, built on `extract_section(profile_text, "Target Companies / Organizations", "Target Companies")`. It returns one name per list item, with markdown bullets and emphasis stripped, and drops anything after an em dash, a colon or an opening parenthesis.
  - Match through a word-boundary, blank-guarded matcher, per AGENTS.md § company_match() Discipline. Reuse `scoring_loop.company_matches` if it meets both rules; otherwise use `find_contacts.company_match`.
  - `recompute()` / `run_shadow_pass` receive the list (`tier1_companies`) from the caller, which already reads the profile text. A profile with no such section means no floor, which matches the prompt's "If no such list is present".
  - The eval (T10) passes the made-up candidate's profile section the same way.
- **M2, the base score (D2) is accepted.** Record it as a decision in the spec. It keeps §7.3's intent: filter-proposal and mining reads see the AI's score, not a rule-hidden 1 or a stale LLM value.
- **M3, A5 and A6 are accepted.** A job lowered below 7 leaves Next steps; that is the intended effect. The job-page sentence stays after "fine".
- **M4, the eval.**
  - T10 does the free replay, re-run with the Tier 1 floor.
  - A paid re-run (the role file changed since the published run) needs a separate spend ruling. If approved, the coordinator runs it, not an implementer, and records the spend first.
  - The paid re-run happened on 2026-12-17 (approved; $1.31, loop version outcome-v2). It is published as `evals/learning_loop/results/2026-12-17.json` and `docs/evals.md`: the learning trial 1,169 of 1,256 (93%), no history 89%, the old hint 82%, hint plus trial 84%.
- **M5, test runs.** Implementers run only the focused `pytest` commands their task names, plus `ruff` and `mypy` on the files they touched. The full suite runs once, on the finished PR, in CI. Delete nothing outside your own named scratch files. No glob `rm`.
- **M6, as shipped (final review, 2026-12-16).** Where the body below differs, these win:
  - The notice after the tap is "Back to how findajob first ranked it." (the body's "Back at its original score." in §0 and Task 6 is superseded).
  - `restored` is on `learned_recompute_complete` (with `mode`, `at`, `lowered`, `score_writes`, `ranked_lower`, `evidence`); `shadow_pass_complete` gains `mode`, `at`, `lowered`, `score_writes`, `moved_down` and `moved_up` (D6 is superseded on this point).
  - The command prints one line: `Ranked lower: N. Put back: N. Still ranked lower: N.` (prefixed `Dry run, nothing saved. ` with `--dry-run`).
  - In `on`, a pass re-reads its ranking inputs under `BEGIN IMMEDIATE` (history without the clock, scopes, profile-derived lines, Tier 1 names: `ranking_inputs`) and writes only if they equal the ones it ranked from; otherwise it writes nothing and ranks again (three tries, each reading the profile and scopes again, then `learned_recompute_stale`). A commit that changes none of the inputs never forces a re-rank. Its writes commit once. Holding the write lock for the whole pass was ruled out: the pass takes seconds at a realistic size. See the race table in §4.
  - `off` reads neither the profile nor the scorer scopes, and `shadow` restores before it reads them.
  - "No, this one's fine" answers `wrong_stage` for a row no longer AI-scored (re-scored or hidden by a rule since the page loaded), except its own earlier tap (`already`), and `busy` for a lock at the commit as at `BEGIN IMMEDIATE`.
  - When the trial is on, the score-check page's band for a lowered job is its lowered score (§3, Calibration).

## 1. Goal and scope

**Goal.** Add an opt-in `on` value to `FINDAJOB_LEARNED_ADJUSTMENT`.
- With it set, the learning trial's would-score becomes the job's `relevance_score`, and every change is audited.
- The score is recomputed whenever the trial's history changes in a way that can raise a score, and at the start and end of each triage run.
- A lowered job carries a plain tag with a one-tap "No, this one's fine".
- Every place that treats `relevance_score` as the AI's opinion reads the base score instead.
- Rollback is documented as off, then restart, then recompute, then image swap.
- The trial result is re-published in `docs/evals.md`.

**Not in scope:**
- Bringing back the prompt hint.
- Positive deltas, and any effect on `interview_likelihood`.
- A `level` scope (§8.2 item 3).
- Tuning `LoopParams` (§8.2 item 1).
- A tag on the classic pages (`FINDAJOB_CLASSIC_PAGES` is removed by #1407).
- Speeding up the in-request recompute (see Risks).

## 2. Decisions

- **A1, the Tier 1 floor.** A would-score never lowers a Tier 1 job below 6, and the floor never raises a score: `would = max(would, min(base, 6))`. **The Tier 1 source is M1.**
  - The floor goes into the pure function as `LoopParams.tier1_floor = 6`.
  - `LOOP_VERSION` moves from `"outcome-v1"` (`src/findajob/scoring_loop.py:67`) to `"outcome-v2"`.
  - Every eligible row's evidence is rewritten once (shadow columns only; the same precedent as §11.5 decision 5).
- **A2, the mode.**
  - The default stays `shadow`, and `on` is set per stack in `data/.env`.
  - In `off` and `shadow`, any row still lowered is put back at its AI score; this is the rollback.
  - It is an optional override that defaults off, so it needs **no `migration-required` label** (`docs/maintainers/release-process.md`). The CHANGELOG says "No migration required."
- **A3, the hint.** It stays dropped. `src/findajob/scoring.py:167-168` stays as it is.
- **A4, the strings.** As ruled.
  - Keep the singular handling that already exists: `_p(count, 'new job')` and "it looks"/"they look" (`src/findajob/notifications/feedback_review.py:84-88`).
  - A known wording difference is left as it is: the new job page says "passed on" (`templates/jobs/_learned.html:5`), the materials page "turned down" (`templates/materials/_learned_note.html:6`).
- **A5, where the tag shows.** All jobs rows, the Next steps deck card and the job page.
  - The button is on the job page only, because a row is one link.
  - A job lowered below 7 leaves Next steps and the deck (`src/findajob/web/new_matches.py:81`). It shows in All jobs' "5–6" and "below 5" views (`src/findajob/web/all_jobs.py:144,150`) and on its own page.
- **A6.** After "fine", the job page still shows "Similar to N jobs…".
- **D1, the "fine" mark needs no migration.**
  - The tap writes `jobs.scored_by='operator'`.
  - It also writes two `audit_log` rows, both `changed_by='user'`: field `relevance_score` (old value to the AI score), and field `learned_adjustment` (`'lowered'` to `'kept'`).
  - `audit_log` has no CHECK on `field_changed` (`src/findajob/migrations/0001_initial.sql:115-123`). Every `audit_log` reader in the web and notification code filters `field_changed='stage'` (for example `web/job_story.py:125-126`, `web/routes/board.py:377-378`, `actions.py:1134-1135`).
  - The mark itself excludes the row from eligibility, not only `scored_by`. `write_score` resets `scored_by` to `llm` from `title_rule_audit` (`src/findajob/title_rule_audit.py:400`) and from `rescore_all --include-operator`.
- **D2, the base score.**
  - The rule: `base_score = max(llm_relevance_score or 0, relevance_score or 0)` when `scored_by='llm'`; otherwise `relevance_score`; `None` when both are NULL.
  - Why not a plain max: applying a filter proposal sets `relevance_score=1, scored_by='prefilter_stage1'` and leaves a stale `llm_relevance_score` (`src/findajob/filter_proposals.py:185`).
- **D3, the tag and the undo are driven by row state, not by the env.**
  - "Lowered" means `scored_by='llm' AND llm_relevance_score IS NOT NULL AND relevance_score < llm_relevance_score`.
  - Why not the env: the web process reads `data/.env` only at start (`ops/entrypoint.sh:153-160`), while cron jobs and scripts re-read it on every run (`src/findajob/paths.py:79-95`).
- **D4, extra recompute triggers.** Besides un-reject, reason edit, scope edit and triage start and end, the recompute also runs:
  - after "fine", because it adds counter-evidence;
  - after the ingest un-reject path (`src/findajob/ingest.py:115-116`).
  - A new reject waits for the next triage: it can only lower further.
- **D5, writes by mode and caller:**

  | Mode | Triage start | Triage end | Web hooks (D4) | `scripts/recompute_learned_scores.py` |
  |---|---|---|---|---|
  | `off` (or invalid) | restore | restore | nothing | restore |
  | `shadow` | restore | restore, then evidence | nothing | restore, then evidence |
  | `on` | apply | apply | apply (when the web process's env says `on`) | apply |

  - **Restore:** an eligible lowered row gets `relevance_score = llm_relevance_score`, plus an audit row.
  - **Evidence:** today's shadow write.
  - **Apply:** compute the would-score (with the floor) and write `relevance_score`, `shadow_adjustment` and `shadow_evidence`. A row is written when its evidence changed **or** its `relevance_score` differs from the would-score.
  - The loop's writes never touch `updated_at` or `stage_updated` (`daily_stats` counts "new today" by `updated_at`, `notifications/daily_stats.py:44-50`).
- **D6, events.**
  - `shadow_pass_complete` keeps its name and gains `mode`, `at` (`start`, `end`, `web` or `command`), `lowered` and `restored`.
  - A web-hook failure logs `learned_recompute_failed`.
  - A triage failure keeps `shadow_pass_failed` and rolls back.

## 3. Readers that change to the base score

| Reader | file:line | Change |
|---|---|---|
| `feedback_log` write on reject | `src/findajob/actions.py:181-186` | Read `relevance_score, llm_relevance_score, scored_by` in the helper's own post-UPDATE SELECT (`actions.py:175`) and write `base_score` |
| False-positive mining | `src/findajob/analyze_feedback.py:95-104`, `:212` | No SQL change (`feedback_log` now holds the base score) |
| High-score rejections | `analyze_feedback.py:135-141` | `BASE_SCORE_SQL >= 7` |
| Source totals, score 7+ | `analyze_feedback.py:178-184` | `BASE_SCORE_SQL >= 7` |
| Danger check, preview | `src/findajob/filter_proposals.py:35-45`, `:57`, `:59` | Select `llm_relevance_score`; danger and the shown score use `base_score` |
| Danger check, apply | `filter_proposals.py:163`, `:169` | Same. The `old_score` saved for revert (`:179`) stays the live `relevance_score`. |
| Target-company mis-score check | `src/findajob/notifications/health_check.py:583-595` | `BASE_SCORE_SQL BETWEEN 3 AND 6` |
| `rescore_all --min-score` and its order | `scripts/rescore_all.py:85-91` | `BASE_SCORE_SQL` |
| Calibration | `src/findajob/calibration.py:244`, `:357-358` | None. Document that, when on, the "relevance" band is the lowered score. |

Readers left on the **live** score on purpose:
- the board floor (`web/routes/board.py:114,132`) and `new_matches.py:81`;
- the All jobs views (`all_jobs.py:144,150`);
- `apply_reminder.py:37` and `daily_stats.py:16,47`;
- `is_weak_match` (`actions.py:2563-2570`) and `match_mark`.

## 4. Concurrency (compare-and-set)

SQLite serialises writers. Each UPDATE is one statement, and its audit rows go in the same transaction.

- **Apply:**
  - `UPDATE jobs SET relevance_score=:would, shadow_adjustment=:delta, shadow_evidence=:ev WHERE id=:id AND stage='scored' AND score_status='scored' AND scored_by='llm' AND llm_relevance_score=:base AND relevance_score IS :read_rel AND <no_operator_stage_clause('jobs')> AND <no_kept_mark('jobs')>`.
  - Then, only when `rowcount==1` and `:would != :read_rel`: `write_audit(..., 'relevance_score', read_rel, would, changed_by='scorer_loop', commit=False)`.
- **Restore:** the same WHERE, plus `relevance_score < llm_relevance_score`; set `relevance_score=llm_relevance_score`; audit `changed_by='scorer_loop'`.
- **"Fine":**
  - `BEGIN IMMEDIATE`, then re-read and check the row.
  - Then `UPDATE jobs SET relevance_score=llm_relevance_score, scored_by='operator' WHERE id=? AND stage='scored' AND scored_by='llm' AND llm_relevance_score IS NOT NULL AND relevance_score < llm_relevance_score`.
  - Write both audit rows and commit. The pattern is at `src/findajob/web/all_jobs.py:835-847`.
- **Reject:** unchanged (`_stage_guard`, `actions.py:116-135`). The `feedback_log` score is read after the UPDATE, inside the transaction.

| Race | Outcome |
|---|---|
| Reject, then apply or restore | Misses on `stage` |
| Apply, then reject | `feedback_log` gets `base_score` |
| "Fine", then apply | Misses on `scored_by` and on the mark |
| Apply, then "fine" | "Fine" restores to the AI score; if already restored, the gate answers `already` |
| `write_score` re-score between compute and write | Misses on `llm_relevance_score` and `relevance_score` |
| Operator stage round trip between compute and write | Misses on `no_operator_stage_clause` |
| "Fine", then reject | The reject is the later act on that key and wins (`_latest_per_key`, `scoring_loop.py:342-369`) |
| An un-reject (or another change to the ranking inputs) between the pass's history read and its writes | The `on` pass re-reads its inputs under `BEGIN IMMEDIATE`, finds them changed, writes nothing and ranks again (M6); an unrelated commit (view state, a cost row) changes no input and the pass writes |

## 5. File map

| File | Change |
|---|---|
| `src/findajob/profile.py` | `target_company_names` (M1) |
| `src/findajob/scoring_loop.py` | `on` mode; `base_score`, `BASE_SCORE_SQL`, `is_lowered`, `LOWERED_SQL`; Tier 1 floor; `LOOP_VERSION`; kept mark in `ELIGIBLE_SQL` and `_ADVANCES_SQL`; apply/restore; `recompute()` |
| `src/findajob/triage/orchestrator.py` | Pass at start and end, with rollback |
| `scripts/recompute_learned_scores.py` (new) | One-shot command |
| `src/findajob/actions.py` | `feedback_log` base score; `request_keep_learned_score`; `recompute_learned_scores` hook |
| `src/findajob/ingest.py`, `src/findajob/web/routes/settings_reject_reasons.py` | Hook calls |
| `src/findajob/filter_proposals.py`, `src/findajob/analyze_feedback.py`, `src/findajob/notifications/health_check.py`, `scripts/rescore_all.py` | Base-score reads |
| `src/findajob/web/routes/jobs.py`, `src/findajob/web/job_actions.py`, `templates/jobs/job.html`, `templates/ui/_components.html`, `src/findajob/web/all_jobs.py`, `templates/all_jobs/_row.html`, `src/findajob/web/routes/decide.py`, `templates/decide/_card.html` | Tag, button, notice |
| `src/findajob/notifications/feedback_review.py`, `src/findajob/web/routes/materials.py` | Mode gates and wording |
| `src/findajob/evals/learning_loop.py`, `src/findajob/evals/report.py`, `docs/evals.md`, `evals/learning_loop/results/` | Tier 1 input, page strings, republish |

## 6. Tasks

Order: T1 → T2 → T3 → T4 → T5 → T6 → T7 → T8 → T9 → T10 → T11. Tasks marked **[Fable review]** touch a live delivery path, concurrency or irreversible writes; they get their verdict in the one final whole-branch Fable review.

### Task 1: The `on` mode and the base-score helpers
- **Files:** `src/findajob/scoring_loop.py`, `tests/test_scoring_loop_pass.py`, new `tests/test_scoring_loop_base_score.py`.
- [ ] `learned_adjustment_mode()` (`scoring_loop.py:700-713`) returns `"on"` for `on`. Unknown values still give `off` and log the event. Update the docstring and `__all__`.
- [ ] Add `base_score(relevance, llm, scored_by) -> int | None` (D2) and `BASE_SCORE_SQL(alias)`: `CASE WHEN a.scored_by='llm' THEN MAX(COALESCE(a.relevance_score,0), COALESCE(a.llm_relevance_score,0)) ELSE a.relevance_score END`. Both NULL must give NULL, matching Python's `None`; handle this explicitly.
- [ ] Add `is_lowered(relevance, llm, scored_by) -> bool` and `LOWERED_SQL(alias)` (D3).
- [ ] In `tests/test_scoring_loop_pass.py:303`, drop `"on"` from the invalid set and add a test that `on` is valid.
- [ ] Tests:
  - NULL base (`llm=None`) gives `relevance`; both NULL give `None`;
  - lowered 6/8 gives 8;
  - a `prefilter_stage1` 1/8 row gives 1;
  - an operator 8/5 row gives 8;
  - the SQL and Python forms agree on a seeded table.
- [ ] **Break check:** replace the `scored_by` branch with a plain max; the `prefilter_stage1` test must fail.
- **Verify:** `uv run pytest tests/test_scoring_loop_pass.py tests/test_scoring_loop_base_score.py -q`
- **Commit:** `feat(scoring_loop): accept FINDAJOB_LEARNED_ADJUSTMENT=on and add the base-score helpers (#1391)`

### Task 2: The Tier 1 floor (A1 + M1)
- **Files:** `src/findajob/profile.py`, `src/findajob/scoring_loop.py`, `tests/test_scoring_loop_evidence.py`, a profile test.
- [ ] Add `profile.target_company_names` (M1), with tests:
  - both heading aliases;
  - bullets and emphasis stripped;
  - text after a dash, colon or parenthesis dropped;
  - a missing section gives `[]`.
- [ ] Add `LoopParams.tier1_floor: int = 6`.
- [ ] Add a `tier1: bool = False` keyword to `shadow_adjustment`. After the `high_base` guard (`scoring_loop.py:537-541`): `if tier1: would = max(would, min(base_score, p.tier1_floor))`. Delta and status are computed after it, so a fully floored row reads `below_threshold`.
- [ ] Add `tier1_floor` (bool, whether it fired) to the result and the evidence. `evidence(computed_at, *, mode)` writes the real mode in place of the hard-coded `"shadow"` (`:296`).
- [ ] `LOOP_VERSION = "outcome-v2"`.
- [ ] Add a helper `is_tier1(company, tier1_companies) -> bool`, word-boundary and blank-guarded (M1).
- [ ] Tests:
  - Tier 1 base 7 with −2 gives 6; base 8 with −2 gives 6;
  - Tier 1 base 5 stays 5;
  - non-Tier 1 base 7 with −2 gives 5;
  - a blank company is never Tier 1;
  - "Apple" does not match "GreenApple";
  - `V1_EQUIVALENT` parity still holds with `tier1=False`.
- [ ] **Break check:** drop `min(base_score, …)`; the base-5 test must fail.
- **Verify:** `uv run pytest tests/test_scoring_loop_evidence.py tests/test_scoring_loop_outcomes.py tests/test_profile*.py -q`
- **Commit:** `feat(scoring_loop): never lower a Tier 1 job below 6 (#1391)`

### Task 3: Apply and restore in the pass [Fable review]
- **Files:** `src/findajob/scoring_loop.py`, `tests/test_scoring_loop_pass.py`.
- [ ] Add `KEPT_FIELD = "learned_adjustment"` and `no_kept_mark_clause(alias)`: `NOT EXISTS (SELECT 1 FROM audit_log m WHERE m.job_id = {alias}.id AND m.field_changed = 'learned_adjustment')`. AND it into `ELIGIBLE_SQL`.
- [ ] `run_shadow_pass(conn, history, *, params, mode="shadow", tier1_companies=())`:
  - the SELECT adds `j.relevance_score`;
  - pass `tier1=is_tier1(company, tier1_companies)`;
  - in `on`, write when `_evidence_changed(...) or relevance != would`, with the apply UPDATE (§4) and an audit row when the score moved;
  - in `shadow`, the current UPDATE;
  - batches of 100, with audits inside the batch.
- [ ] Add `restore_llm_scores(conn) -> int`: SELECT `ELIGIBLE_SQL AND LOWERED_SQL('j')`, then the restore UPDATE and audit, committed in batches of 100.
- [ ] `ShadowPassSummary` gains `lowered` and `score_writes`. The events follow D6.
- [ ] Tests:
  - on: the first pass lowers 8→7 with one `scorer_loop` audit row; a second pass writes nothing;
  - shadow→on with unchanged evidence still lowers (**break check:** drop `relevance != would`);
  - a reject between compute and write leaves the row alone (**break check:** drop `stage='scored'`);
  - a `write_score` re-score between compute and write is left alone;
  - a kept-marked row with `scored_by` reset to `llm` is never touched (**break check:** drop `no_kept_mark_clause`);
  - restore puts lowered rows back, with audits;
  - upgrade no-op: shadow over rows where `relevance == llm` writes zero scores and zero audits;
  - `updated_at` and `stage_updated` are unchanged;
  - the invariant `relevance == llm + shadow_adjustment` holds after an on pass.
- **Verify:** `uv run pytest tests/test_scoring_loop_pass.py tests/test_scoring_loop_history.py -q`
- **Commit:** `feat(scoring_loop): apply the would-score when on, and restore AI scores otherwise (#1391)`

### Task 4: Recompute entry point, triage start and end, and the one-shot command [Fable review]
- **Files:** `src/findajob/scoring_loop.py`, `src/findajob/triage/orchestrator.py`, new `scripts/recompute_learned_scores.py`, `tests/test_triage_shadow_pass.py`, new `tests/test_recompute_learned_scores.py`.
- [ ] `recompute(conn, *, mode, profile_text, scopes, now, at, evidence=True) -> RecomputeSummary` implements D5:
  - it derives `tier1_companies` from `profile_text` (M1);
  - in `on` (and shadow-with-evidence) it loads the history before the first write;
  - in `off` and `shadow` it calls `restore_llm_scores` first.
- [ ] Orchestrator: replace `_run_shadow_pass` (`orchestrator.py:67-80`) with `_run_learning_pass(conn, profile, at)`:
  - it runs in every mode; in shadow, the start pass is restore-only (`evidence=False`);
  - on an exception it calls `conn.rollback()` and logs `shadow_pass_failed` with `at`;
  - call it after the profile is read (before fetch) with `at="start"`, and at the old site with `at="end"`.
- [ ] The script:
  - `load_env()`, `connect(DB_PATH, timeout=30)`, `recompute(..., at="command")`;
  - it prints in plain words how many jobs were ranked lower, put back, and are still ranked lower;
  - `--dry-run` computes and prints, with no write;
  - exit code 0, or 1 on error.
- [ ] Tests:
  - the start pass runs before scoring;
  - with `on`, a lowering lands before `pipeline_complete`;
  - `off` at start restores;
  - a raising pass still lets triage finish, and its partial batch is rolled back;
  - the dry run writes nothing;
  - in `off`, the script restores and prints "0 … still ranked lower".
- **Verify:** `uv run pytest tests/test_triage_shadow_pass.py tests/test_recompute_learned_scores.py -q`
- **Commit:** `feat(triage): recompute learned scores at the start and end of each run, plus a one-shot command (#1391)`

### Task 5: Base-score readers [Fable review]
- **Files:** the §3 files, and `tests/test_filter_proposals_apply.py`, `tests/test_filter_proposals_generate.py`, `tests/test_analyze_feedback.py`, `tests/test_board_actions.py`, `tests/test_rescore_all_writes.py`, and the health-check test that covers `TARGET_LOWSCORE_DAYS`.
- [ ] Make each change in the §3 table.
- [ ] Tests:
  - rejecting a lowered 8→6 job writes `feedback_log.relevance_score=8`, read from the database row (**break check:** use the caller's `job[...]`);
  - a NULL-base row writes `relevance_score`;
  - the danger check counts a lowered 8→6 job and not a `prefilter_stage1` 1/8 job (**break check:** plain max);
  - the preview sample shows the base score;
  - `analyze` counts the lowered rejected job in `n_rejected_high_score`;
  - `--min-score 7` selects a lowered 8→6 row;
  - the health check does not list a lowered Tier 1 8→6 row.
- **Verify:** `uv run pytest tests/test_filter_proposals_apply.py tests/test_filter_proposals_generate.py tests/test_analyze_feedback.py tests/test_rescore_all_writes.py tests/test_board_actions.py -q`
- **Commit:** `fix(learning): filter proposals, feedback and checks read the AI's score, not the lowered one (#1391)`

### Task 6: "No, this one's fine": the gate, the counter-evidence and the route [Fable review]
- **Files:** `src/findajob/actions.py`, `src/findajob/scoring_loop.py` (`_ADVANCES_SQL`), `src/findajob/web/routes/jobs.py`, `src/findajob/web/job_actions.py`, `tests/test_web_htmx_guard.py`, new `tests/test_keep_learned_score.py`.
- [ ] Add `request_keep_learned_score(db, fingerprint) -> ActionResult`:
  - outcomes `not_found` | `wrong_stage` | `already` | `done`;
  - the "fine" sequence from §4;
  - writes **no** `feedback_log` row;
  - logs `learned_score_kept`.
- [ ] `_ADVANCES_SQL`: a job also counts as an advance when it has a `learned_adjustment`/`kept` row. Its date is one `MIN(changed_at)` over `(field_changed='stage' AND new_value IN …) OR (field_changed='learned_adjustment' AND new_value='kept')`.
- [ ] Route `POST /jobs/{fingerprint}/score-fine`, a plain form:
  - `done` or `already` → `_back(fp, done="score_restored")`; otherwise `_error_code`;
  - `"score_restored": "Back at its original score."` goes into `DONE_NOTICES` (`web/job_actions.py:97-101`);
  - add the route to `PLAIN_FORM_ROUTES` (`tests/test_web_htmx_guard.py`).
- [ ] Tests:
  - done: score = AI score, `scored_by='operator'`, two audit rows, zero `feedback_log` rows;
  - a second tap gives `already`;
  - after a reject it gives `wrong_stage` with no write;
  - after "fine", a neighbour's role A counts the kept job and its delta rises (**break check:** remove the `_ADVANCES_SQL` clause);
  - synthetic jobs are never read as kept advances;
  - the htmx inventory passes (**break check:** remove the `PLAIN_FORM_ROUTES` entry).
- **Verify:** `uv run pytest tests/test_keep_learned_score.py tests/test_web_htmx_guard.py tests/test_scoring_loop_history.py -q`
- **Commit:** `feat(jobs): "No, this one's fine" puts a lowered job back and teaches the trial (#1391)`

### Task 7: Web recompute hooks [Fable review]
- **Files:** `src/findajob/actions.py`, `src/findajob/ingest.py`, `src/findajob/web/routes/settings_reject_reasons.py`, new `tests/test_learned_recompute_hooks.py`.
- [ ] Add `actions.recompute_learned_scores(db) -> None`:
  - it does nothing unless `learned_adjustment_mode() == "on"`;
  - otherwise it calls `scoring_loop.recompute(..., at="web")` with the profile text and `load_scorer_scopes()`;
  - on any exception it rolls back and logs `learned_recompute_failed`; it never raises.
- [ ] Call it **after** the gate's commit:
  - `request_un_reject` on `done`;
  - `request_change_reject_reason` only when the change applied;
  - `request_keep_learned_score` on `done`;
  - `ingest.py`, after the un-reject branch succeeds;
  - the settings save, after `save_reject_reasons` succeeds.
- [ ] Tests:
  - with `on`, un-rejecting the only rejected neighbour restores a lowered neighbour in the same request;
  - a reason edit to a `none`-scope reason restores it;
  - a scope edit restores it;
  - in shadow, nothing writes a score;
  - a raising recompute still returns `done` and logs the event (**break check:** remove the `try`).
- **Verify:** `uv run pytest tests/test_learned_recompute_hooks.py tests/test_ingest.py tests/test_settings_reject_reasons.py -q`
- **Commit:** `feat(learning): un-reject, reason and scope edits re-rank learned scores at once (#1391)`

### Task 8: The tag and its renderer
- **Files:** `templates/ui/_components.html`, `src/findajob/web/all_jobs.py`, `templates/all_jobs/_row.html`, `src/findajob/web/routes/jobs.py`, `templates/jobs/job.html`, `src/findajob/web/routes/decide.py`, `templates/decide/_card.html`, and the job page, All jobs and deck tests.
- [ ] Add a new `lowered_tag()` macro. `Kind.SCORE` and `match_mark` are not touched. Text from A4; no number.
- [ ] Add `llm_relevance_score, scored_by` to `_LIST_COLUMNS` (`all_jobs.py`), `_COLUMNS` (`jobs.py`) and `_COLUMNS` (`decide.py`).
- [ ] Add `RowView.lowered`, plus the card and job-page context values, from `scoring_loop.is_lowered`.
- [ ] Render the tag after the mark in `_row.html`, `job.html` and `_card.html`. On the job page, add a `<form method="post" action="/jobs/{fp}/score-fine">` with the button.
- [ ] Copy tests:
  - the tag shows only for a lowered row;
  - it carries no digit, no "shadow/loop/evidence/score", and no signed number;
  - it shows when the env is `shadow` but the row is lowered (D3);
  - the button posts to the T6 route;
  - the done notice renders.
- **Verify:** `uv run pytest tests/test_web_job_page.py tests/test_web_job_page_copy.py tests/test_web_all_jobs*.py tests/test_web_decide*.py -q`
- **Commit:** `feat(web): tag a job the trial ranked lower and offer one tap to undo it (#1391)`

### Task 9: Sentences when on [Fable review]
- **Files:** `src/findajob/notifications/feedback_review.py`, `src/findajob/web/routes/jobs.py`, `src/findajob/web/routes/materials.py`, `tests/test_notify_dejargon.py`, `tests/test_web_job_page.py`, `tests/test_materials_learned_note.py`.
- [ ] The gates change from `== "shadow"` to `in ("shadow", "on")`.
- [ ] When `on`, the weekly sentence reads `findajob ranked {_p(n,'new job')} lower because {it looks|they look} like ones you passed on for "<reason>".`, with no "isn't acting" clause. The shadow wording is unchanged.
- [ ] Tests for both modes and for N=1 versus N>1. The banned-word and no-signed-number checks extend to the new sentence.
- **Verify:** `uv run pytest tests/test_notify_dejargon.py tests/test_web_job_page.py tests/test_materials_learned_note.py -q`
- **Commit:** `feat(notify): say what the trial did, not what it would do, when it is on (#1391)`

### Task 10: Eval: Tier 1 input, page strings and a free republish
- **Files:** `src/findajob/evals/learning_loop.py`, `src/findajob/evals/report.py`, `tests/test_eval_learning_loop.py`, `tests/test_eval_report.py`, `docs/evals.md`, `evals/learning_loop/results/<date>-replay.json`.
- [ ] `code_arm(..., tier1_companies=())` passes `tier1=` per job. `_run` and `_replay` take the list from the made-up candidate's profile (M1).
- [ ] Change the stale string in `report.py`: "findajob runs this alongside its real scores today without changing any of them." becomes "findajob runs this alongside its real scores and changes them only on an instance where it has been switched on."
- [ ] Tests.
- [ ] Free republish: `uv run python scripts/eval_learning_loop.py --replay evals/learning_loop/results/2026-11-30.json`. The paid run is M4.
- **Verify:** `uv run pytest tests/test_eval_learning_loop.py tests/test_eval_report.py -q`
- **Commit:** `feat(evals): replay the trial with the Tier 1 floor and republish (#1391)`

### Task 11: Docs, CHANGELOG and spec amendments
- Every file in §8.
- **Verify:** `uv run pytest tests/test_role_prompt_neutrality.py -q`, then a grep for "there is no `on`" and "No `on` value" across `docs/`. The grep must return nothing stale.
- **Commit:** `docs(learning): document switching the trial on and rolling it back (#1391)`

## 7. Verification gate (before the PR opens)

- The four CI commands from `AGENTS.md` § Commands. The full suite runs in CI, not locally (M5).
- **Manual check, on a scratch database only:**
  1. Run the command with `on`: N jobs are lowered, with audit rows.
  2. In the UI the tag shows; tap it, the notice shows, and the tag is gone.
  3. Un-reject a neighbour: the job is restored at once.
  4. Set `off` and run the command: it prints "0 … still ranked lower".
  5. A shadow pass writes no scores.

## 8. Documentation Impact

- **`docs/operations/config-reference.md` and `data/.env.example`:**
  - the `on` value, and a restart after a change;
  - the rollback order: **set `off` → restart the stack → run the recompute command and see "0 … still ranked lower" → swap the image → run `python -m findajob.web.verify_auth`**;
  - why the order matters: an older image reads `on` as invalid and leaves lowered rows with no tag or undo;
  - jobs the operator acted on while lowered keep their score.
- **`docs/operations/README.md`:** the weekly sentence in both modes.
- **`docs/architecture.md`:**
  - the pass at triage start and end, the modes, apply and restore, the events;
  - `shadow_adjustment` "applied when on";
  - `feedback_log` stores the base score;
  - Key Design Decisions: switch-on and the Tier 1 floor;
  - Data Model: `changed_by='scorer_loop'` and the `learned_adjustment` audit rows.
- **`docs/architecture/find-prep-learn.md`:** "Changes score? No" becomes "Only when on", with the Tier 1 floor.
- **`docs/architecture/board-lifecycle.md`:**
  - "No, this one's fine" (`request_keep_learned_score`, `scored_by='operator'`, counter-evidence, no `feedback_log`);
  - the recompute after un-reject, reason edit and scope edit;
  - `feedback_log` stores the base score.
- **`docs/architecture/web-frontend.md`:**
  - the tag (All jobs, deck card, job page), the button, and the route `POST /jobs/{fingerprint}/score-fine` (plain form);
  - the done notice;
  - lowered jobs below 7 appear in the 5–6 view.
- **`docs/architecture/scripts.md`:**
  - the new `recompute_learned_scores.py`;
  - `rescore_all.py --min-score` reads the base score, and a re-score clears a lowering until the next recompute;
  - the replay applies the Tier 1 floor.
- **`docs/architecture/file-map.md`:** `scoring_loop.py`, plus the new script.
- **`docs/architecture/models-and-paths.md`:** the loop can now change `relevance_score` (no LLM call, no cost row).
- **`AGENTS.md`:**
  - § Web is the Write Surface: `request_keep_learned_score` is the gate for "No, this one's fine";
  - § Rejection-Driven Filter Proposals: the danger check and mining read the base score.
- **`docs/evals.md`:** regenerated (T10).
- **The spec:**
  - §3.5 precedence: the Tier 1 decision (M1 source);
  - §3.7 mode table: adds `on`;
  - §3.9: the base-score reads;
  - §7.3: "Built (#1391)";
  - §8.2 item 2: resolved;
  - "Decisions made during implementation" gains D1–D6, A5, A6 and M1.
- **`CHANGELOG.md`** under `[Unreleased]`:
  - **Added:** opt-in `FINDAJOB_LEARNED_ADJUSTMENT=on`, the tag and the undo; the default is unchanged, so an upgrade changes no scores; no migration required.
  - **Changed:** filter proposals, the feedback review and the target-company check judge a job by the AI's own score; the trial never lowers a target-company job below 6; stored learning records are rewritten once after upgrade.

## 9. Risks

- **The recompute runs inside web requests.** It is O(eligible × history). `shadow_pass_complete.duration_ms` with `at="web"` measures it. If a request is too slow, the follow-up is a cache or a background task.
- **Stale web env.** Changing `.env` without a restart leaves the web hooks on the old mode. The rollback runbook restarts first, and the tag reads row state.
- **The Tier 1 floor depends on the profile's Target Companies section** (M1). Without that section, it protects nothing, which is the same as the prompt.
- **Old `feedback_log` rows** keep the score that was shown. Nothing was lowered before this PR, so there is no backfill.
- **`rescore_all`** writes AI scores, so a lowering disappears until the next recompute. Documented.
- **The evidence rewrite after upgrade** writes once per eligible row, in batches of 100, shadow columns only.
