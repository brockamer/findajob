# Plan: interviews, offers and employer rejections feed the shadow scorer (#1338)

**Spec:** [`docs/superpowers/specs/2026-11-29-1337-scorer-learning-loop.md` §11](../specs/2026-11-29-1337-scorer-learning-loop.md). **Issue:** #1338.

## Findings against the code (from planning)

1. **`_learned_note.html` does not render `kind`.** It renders the examples from `turned_down_summary`, which keeps only `kind == "reject"` neighbours (`scoring_loop.py:735`). `weekly_summary` filters the same way (`:774`). A new kind would be silently dropped, not shown. Keeping `kind` in {"reject", "advance"} is still right.
2. **`changed_by` takes three values on employer rejections, not two.**
   - A manual Not Selected click passes `changed_by=None`, so the row gets the table default `'system'`.
   - The detector confirm and reattribute routes write `'gmail_rejection_detector'`.
   - `reattribute_from_archive` writes `'archive_reattribute'`. It calls `handle_not_selected` on a target in any stage, with no stage check (`board_actions.py:1679`), so `not_selected` can follow `withdrawn` or `rejected`.
   - Every caller of `handle_not_selected` is a web route an operator clicks. The rejection detector package writes nothing to `jobs`.
3. **Existing bug, outside #1338.** `un_interview_job` restores the `old_value` of the latest `→interview` row (`actions.py:838-844`). After un-not-selected, un-withdraw or promote-from-fallback has restored a job into interview, that row's `old_value` is `not_selected`, `withdrawn` or `withdrawn_fallback`. A later un-interview therefore puts the job back there instead of on its pre-interview stage. The outcome replay below handles it safely. I suggest filing a separate issue: the restore lookup should skip restore rows.
4. **The interview/offer/employer-rejection path has no `un_offer`.** The only way back from offer is clicking Interviewing again, which writes `offer→interview`. The `/interview` route checks only `stage != 'interview'`. Rule 10 below treats that row as cancelling the offer.
5. **Minor.** `_transition_stage` is at line 388, not about 396. `scoring.py:88`'s comment is about the prompt hint and stays accurate, so it needs no change.
6. **The version bump hits no released instance.** Migration 0018 is still under CHANGELOG `[Unreleased]` (latest tag v0.38.3), so no release has `reject-v1` rows. Only instances running main will see the one-time rewrite.

## Goal and scope

**Goal.** Feed interview, offer and employer-rejection outcomes into the #1337 shadow loop by weighting and re-dating each job's existing advance (spec §11). Add `findajob.outcomes.job_outcomes` as the single outcome reader, and bump `LOOP_VERSION` to `outcome-v1`.

**Not in scope:**
- any positive delta, or any `relevance_score` or `interview_likelihood` write (switch-on, §7.3);
- `calibration_bands` and the calibration report (#1339);
- the before/after eval harness (#1331);
- the `un_interview_job` restore bug (new issue, see the flag above);
- `scored_by` and eligibility changes (none).

**One PR. No `migration-required` label and no schema change.**

## Tasks

All test commands run with `PYTHONPATH=src`, after confirming that `findajob.__file__` points into the worktree.

### Task 1: move `parse_utc` to `timeutil`

- **Files:** `src/findajob/timeutil.py`, `src/findajob/scoring_loop.py`, `tests/test_scoring_loop_similarity.py`.
- **Failing test first.** Add `test_parse_utc_lives_in_timeutil`:
  - `from findajob.timeutil import parse_utc`
  - `assert sl.parse_utc is parse_utc`
  - `assert parse_utc("2026-11-29 12:30:05") == datetime(2026, 11, 29, 12, 30, 5, tzinfo=UTC)`
- **Change.** Cut the function into `timeutil` unchanged. In `scoring_loop`: `from findajob.timeutil import parse_utc`, and keep `"parse_utc"` in `__all__`.
- **Verify:** `uv run pytest tests/test_scoring_loop_similarity.py -q`, all passing.
- **Commit:** `refactor(timeutil): move parse_utc out of scoring_loop for the outcome reader (#1338)`

### Task 2: `findajob/outcomes.py` with the replay (hand-inserted rows)

- **Files:** new `src/findajob/outcomes.py`; new `tests/test_outcomes.py`.
- **Fixture.** `init_test_db` (as in `tests/test_scoring_loop_history.py`), plus two helpers:
  - `_job(conn, jid, stage, **cols)`
  - `_stage(conn, jid, old, new, at, by="system")`, which inserts `audit_log(job_id, field_changed='stage', old_value, new_value, changed_at, changed_by)`.
- **Failing tests first.** Titles "Widget Program Lead" and companies Acme or Globex throughout. Expected value = the `(kind, at, after_interview)` triples for the job.
  1. `applied→interview` (11-01) gives `[("interview", 11-01, False)]`.
  2. `applied→interview` (11-01), then `interview→applied` by `user` (11-02), gives `[]`.
  3. The cycle interview 11-01, un-interview 11-02, interview 11-03 gives the interview at 11-03.
  4. `interview→not_selected` (detector, 11-05) gives the interview at 11-01 plus `("employer_rejection", 11-05, True)`.
  5. `applied→not_selected` by `system` gives `[("employer_rejection", d, False)]`.
  6. Restore and the existing bug: interview 11-01, `interview→not_selected` 11-02, `not_selected→interview` by `user` 11-03, `interview→not_selected` by `user` 11-04.
     - Expected: no interview, and an employer rejection with `at=None, after_interview=False`. That comes from the stage fallback, with stage `not_selected`.
     - Also assert that after the 11-03 restore alone the interview date is 11-01, not 11-03.
  7. Offer correction: `applied→offer` 11-01, then `offer→interview` 11-02, gives the interview at 11-02 and no offer.
  8. `interview→withdrawn` keeps the interview.
  9. Same-second tie: interview and un-interview rows with identical `changed_at` and ascending ids give `[]`. The reverse id order keeps the interview.
  10. No audit rows: stage `interview` gives `("interview", None, False)`; stage `not_selected` gives `("employer_rejection", None, False)`.
  11. A synthetic job and a dupe job with interview rows give `[]`.
  12. Output is sorted by `(job_id, kind)` with one record per kind.
  13. The `archive_reattribute` tag counts like any other: `changed_by` is ignored.
- **Change.**
  - `REAL_JOB_SQL`
  - frozen `OutcomeRecord`
  - `PRE_INTERVIEW`
  - one SELECT (jobs `LEFT JOIN` stage audit rows, `ORDER BY j.id, a.changed_at, a.id`)
  - the per-job replay, rules 9 to 15 in spec §11.4
  - `__all__`
  - no logging; let `sqlite3.Error` propagate
- **Verify:** `uv run pytest tests/test_outcomes.py -q`.
- **Commit:** `feat(outcomes): job_outcomes reads interviews, offers and employer rejections from audit_log (#1338)`

### Task 3: real write paths into `job_outcomes`, and the writer guard

- **Files:** `tests/test_outcomes.py`.
- **Fixture.** A `client` fixture copied from `tests/test_board_actions.py:59-113`: fake Popen, `BASE` monkeypatches, `apply_pending`, `mark_complete`, `create_app`, `HX-Request` header. Seed `fp_w` "Widget Program Lead" at Acme at stage `applied`, plus a synthetic twin `fp_s` (`synthetic=1`).
- **Failing tests first.**
  1. POST `/board/jobs/fp_w/interview`, then `/un-interview`, then `/interview` gives one standing interview. This exercises shared-second ties on real rows.
  2. `/interview`, then POST `/board/jobs/fp_w/not-selected` gives an interview plus an employer rejection with `after_interview=True`. Then `/un-not-selected` gives only the interview.
  3. `/offer` from applied gives an offer.
  4. Detector path: insert a `rejection_suggestions` row (`matched_job_id='id_w'`, `match_status='matched'`, `confidence='high'`, `suggested_reason='Company passed'`, plus the required NOT NULL text columns), then POST `/board/rejections-review/{id}/confirm`. Expected: an employer rejection, and the audit row's `changed_by == 'gmail_rejection_detector'`.
  5. Synthetic: `/interview` on `fp_s` gives nothing for that job in `job_outcomes`, and nothing in `load_history(...).advances`.
  6. Guard: a text scan of `src/` and `scripts/` for `handle_not_selected(` (excluding its `def`). The calling files must be exactly `web/routes/board_actions.py` and `web/routes/rejections_review.py`, and no file under `src/findajob/rejection_detector/` contains `not_selected'` in an UPDATE.
- **Change:** none expected. Fix `outcomes.py` if a route reveals a gap.
- **Verify:** `uv run pytest tests/test_outcomes.py -q`.
- **Commit:** `test(outcomes): real board and rejections-review paths reach job_outcomes (#1338)`

### Task 4: outcome weights in `shadow_adjustment` (pure)

- **Files:** `src/findajob/scoring_loop.py`; new `tests/test_scoring_loop_outcomes.py`.
- **Fixtures.**
  - Corpus: `["Widget Program Lead", "Senior Widget Program Lead", "Gadget Analyst", "Sprocket Technician", "Field Service Technician", "Data Analyst", "Program Coordinator"]`.
  - Scopes: `{"Skills Mismatch": "role", "Company Not a Fit": "company"}`.
  - `NOW = 2026-11-29 UTC`; `J = ("Widget Program Lead", "Globex", 8)`.
  - Rejects: fresh, at Initech, Vandelay, Hooli, Wonka and so on.
  - `V1 = LoopParams(w_interview=1, w_offer=1, w_interview_rejected=1, date_by_outcome=False)`.
  - `O(job_id, kind, age, after=False)` builds an `OutcomeRecord`.
- **Failing tests first.** Each asserts the default result and the result with `params=V1` on the same history:

  | Case | Records | Default | `V1` |
  |---|---|---|---|
  | A | 4 rejects + `adv("a1", 360)` + `O("a1", "interview", 360)` | delta 0, below_threshold, role_a ≈ 0.5 | −1, would_lower |
  | B | 13 rejects + fresh `adv` + fresh interview | 0 | −1 |
  | C | 4 rejects + `adv(540)` + interview at 180 | 0 | −2 |
  | C′ | as C with `date_by_outcome=False` | −1 | — |
  | D | J "Data Analyst" at Acme; company rejects "Gadget Analyst" and "Sprocket Technician" at Acme; `adv("a2", "Field Service Technician", "Acme", 360)` + interview | company_c 0.0, delta 0 | company_c 1.0, −1 |

  Further tests:
  - **D with `interview_rejected`:** company_c 0.5, delta 0.
  - **E:** case A plus `O("a1", "employer_rejection", 300, after=True)` gives role_a ≈ 0.375 and delta 0.
  - **F:** case A minus the interview, plus `O("a1", "employer_rejection", 300, after=False)` gives −1 (same as V1). Without any advance it gives −2.
  - **G:** target text "Widget Program Lead\n" with case A gives 0 under both.
  - **H, precedence:** key Acme with `adv` 30 d, `rej("r9", "Widget Program Lead", "Acme")` 20 d, interview 10 d, plus 3 rejects elsewhere. Default: n == 3, delta 0. V1: n == 4, −2. With an operator reject at 5 d instead, n == 4 in both.
  - **Outcome with no matching advance** is ignored: the result equals the history without it.
  - **`exclude_job_id`** drops the job's outcomes too.
  - **Max level on one key:** plain repost advance at 5 d plus an interview on another job at 50 d, same key. role_a ≈ 2·decay(5).
  - **Determinism:** two same-time advances on one key with different levels, in both record orders, give equal `ShadowResult`.
  - **Monotonicity:** for every case above, `default.delta >= v1.delta`.
  - **Weight check:** `LoopParams(w_offer=0.5)` raises `ValueError`.
  - **Default constants** pinned: `w_interview == 2.0`, `w_offer == 3.0`, `w_interview_rejected == 1.5`, `date_by_outcome is True`.
- **Change.**
  - `LoopParams` gains the four fields and `__post_init__`.
  - Import `OutcomeRecord` from `findajob.outcomes`.
  - `FeedbackHistory.outcomes` and the keyword-only `from_records(..., *, outcomes=())`.
  - `_Act.weight` and `_Act.level` (defaulted); `_act_order` per spec §11.5 decision 4.
  - `_latest_per_key` carries the max advance weight and level per key.
  - In `shadow_adjustment`, build `{job_id: (level, w, d)}` from `history.outcomes` and apply §11.2 when making advance acts.
  - `role_a` and the company advance sum use `w · decay`.
- **Verify:** `uv run pytest tests/test_scoring_loop_outcomes.py tests/test_scoring_loop_evidence.py -q`. The existing evidence tests must pass unchanged at this step.
- **Commit:** `feat(scoring-loop): interviews and offers weigh more against lowering similar jobs (#1338)`

### Task 5: digest, evidence, version

- **Files:** `src/findajob/scoring_loop.py`, `tests/test_scoring_loop_outcomes.py`, `tests/test_scoring_loop_evidence.py`.
- **Failing tests first.**
  1. Case A digest with an interview differs from the same records without it, while both have delta 0 when a target cap is applied (use case G).
  2. Neighbour `outcome == "interview"` for the advance in case A, and `None` for rejects.
  3. `ev["v"] == "outcome-v1"`.
  4. Update the pinned tests:
     - `test_scoring_loop_evidence.py:368` becomes `"outcome-v1"`;
     - the neighbour key set at `:376` gains `"outcome"`.
- **Change.**
  - The digest string gets `|{level}` for advances with a level.
  - `Neighbor.outcome` (defaulted `None`), emitted in `evidence()`.
  - `LOOP_VERSION = "outcome-v1"`.
- **Verify:** `uv run pytest tests/test_scoring_loop_evidence.py tests/test_scoring_loop_outcomes.py -q`.
- **Commit:** `feat(scoring-loop): outcome level in evidence and digest; LOOP_VERSION outcome-v1 (#1338)`

### Task 6: `load_history` reads outcomes; end-to-end pass

- **Files:** `src/findajob/scoring_loop.py`, `tests/test_scoring_loop_history.py`, `tests/test_scoring_loop_pass.py`.
- **Failing tests first.**
  1. History: a job with `applied` and `interview` audit rows gives `_load(conn).outcomes == (OutcomeRecord(...interview...),)`.
  2. A synthetic interview job gives `outcomes == ()` and `advances == ()`.
  3. A failing outcome read (monkeypatch `scoring_loop.job_outcomes` to raise `sqlite3.OperationalError`) logs `shadow_history_unavailable` and raises.
  4. Pass, version churn: store evidence with `"v": "reject-v1"` on an eligible row. The first pass gives `written == 1`; the second gives `written == 0`.
  5. Pass, rewrite with the delta unchanged:
     - Setup: target text "Widget Program Lead\n", 4 rejects, one applied advance on the same title. First pass: delta 0.
     - Add an interview audit row for the advance job. Second pass: `written == 1`, same delta, stored neighbour `outcome == "interview"`.
  6. Pass, differs from reject-v1 on identical records, through real routes. Put this in `tests/test_outcomes.py` with the Task 3 client:
     - Seed 4 rejected "Widget Program Lead" jobs with `feedback_log.created_at` = now, and an eligible "Widget Program Lead" at Globex (`llm`, 8).
     - POST `/interview` on `fp_w`, then age its audit rows with `UPDATE audit_log SET changed_at = datetime(changed_at, '-360 days') WHERE job_id='id_w'`.
     - Run `run_shadow_pass(conn, load_history(conn, now=datetime.now(UTC), scopes=..., profile_text=""), params=V1)`: delta −1.
     - Run it again with default params: delta 0, status `below_threshold`, `written == 1`.
     - `shadow_pass_complete.outcome_records == 1`.
- **Change.**
  - In `load_history`, inside the existing `try`: `outcome_records = job_outcomes(conn)`, passed as `outcomes=`.
  - `run_shadow_pass` logs `outcome_records=len(history.outcomes)`.
- **Verify:**
  - `uv run pytest tests/test_scoring_loop_history.py -q`
  - `uv run pytest tests/test_scoring_loop_pass.py -q`
  - `uv run pytest tests/test_outcomes.py -q`
- **Commit:** `feat(scoring-loop): the shadow pass reads outcomes from findajob.outcomes (#1338)`

### Task 7: docs and docstrings

Files as in Documentation Impact. Verify with the repo's doc and PII checks per AGENTS.md § Commands. Commit: `docs: which outcomes feed the shadow scorer (#1338)`

## Documentation Impact

- **The spec.** Append §11 (Part A) and make the cross-reference edits listed after §11.5 (§3.5 steps 3 and 7, §3.5 version line, §4.3 neighbour `outcome`, §5.3 "built").
- **AGENTS.md § Board Routes & Stage Lifecycle (chosen section).** Replace the bullet at line 199 with:
  > **Scorer feedback: operator rejections in `feedback_log`, outcomes only through `findajob.outcomes`.** `POST …/reject` → `stage=rejected`, writes `feedback_log`, moves the folder to `_rejected/`. Interview, offer and company rejection (`not_selected`) never write `feedback_log`. They reach the shadow loop only through `findajob.outcomes.job_outcomes`, which scales the weight of the job's existing advance and never adds a reject. Waitlisted, `withdrawn_fallback` and synthetic rows feed neither.
  
  In § Synthetic Jobs, add `findajob.outcomes.job_outcomes` to the list of things enforced in code (two words).
- **`docs/architecture/board-lifecycle.md`.**
  - Line 68 and line 83: reword "must not contaminate the scorer's feedback loop" to "never writes `feedback_log`; read by the shadow loop only through `findajob.outcomes` (spec §11)".
  - Add one paragraph after the `scorer_scope` paragraph (line 71) on outcome weights: interview, offer, rejection after interview, rejection before interview; un-interview and un-not-selected cancel; `changed_by` is ignored.
- **`docs/architecture.md:116-131`.** The pass reads "jobs the operator advanced" and, from #1338, their outcomes. Add `outcome_records` to the event field list.
- **`docs/architecture/file-map.md`.** Add a line after line 26:
  > `<repo>/src/findajob/outcomes.py  # job_outcomes(conn): interview/offer/employer-rejection records from jobs.stage + audit_log, reversals cancelled, synthetic and dupes excluded (#1338); read by scoring_loop.load_history and #1339`
- **In-code docstrings:**
  - `actions.handle_not_selected` ("should not feed the scorer" becomes "never writes `feedback_log`; read only through `findajob.outcomes`");
  - the `board_actions.not_selected` route docstring, likewise;
  - the `scoring_loop` module docstring.
  - `scoring.py:88` needs no change: it is accurate about the hint.
- **CHANGELOG `[Unreleased]` → `### Changed`.** No Migration-required entry:
  > **findajob's learning trial now also counts your interviews, offers and company rejections** (#1338). A job that got you an interview or an offer now counts more against ranking similar jobs lower. A company rejection after an interview counts a little less than the interview did, and one before any interview changes nothing. Nothing changes in how jobs are scored or what any page shows. The first triage after the upgrade rewrites the trial's stored record for every job once. No migration is required.
- **Not touched:** README, getting-started, config-reference, `.env.example`. There is no new config or env var.

## Verification gate

- Every focused test file above passes: `test_outcomes`, `test_scoring_loop_outcomes`, and the existing `test_scoring_loop_*`, `test_board_actions` and `test_routes_rejections_review`.
- The repo's full suite, lint, mypy and PII scan run per AGENTS.md before the PR opens.
- `git diff --stat` shows no `src/findajob/migrations/` change and no schema-snapshot change.
- Case A and the route-path test show a delta that differs from `V1` on identical records.

## Self-review checklist

- **Spec coverage:**

  | Spec section | Tasks |
  |---|---|
  | §11.2 | 4 |
  | §11.3 cases | 4, 6 |
  | §11.4 | 2, 3 |
  | §11.5 decision 4 | 4 |
  | §11.5 decision 5 | 5, 6 |
  | §11.5 decision 6 | 5 |
  | §11.5 decision 8 | 1, 4 |
  | §11.5 decision 9 | 3, 6 |
  | §11.5 decision 12 | 6 |
  | §6 invariants | 3 |

- **No placeholders left.** The names are consistent across files: `OutcomeRecord`, `REAL_JOB_SQL`, `job_outcomes`, `w_interview`, `w_offer`, `w_interview_rejected`, `date_by_outcome`, `Neighbor.outcome`, `outcome-v1`.
- **No personal names, hosts, employers or field-locked titles** in any example.

### Critical Files for Implementation
- /home/brockamer/Code/findajob-1338/src/findajob/scoring_loop.py
- /home/brockamer/Code/findajob-1338/src/findajob/outcomes.py (new)
- /home/brockamer/Code/findajob-1338/src/findajob/actions.py (reversal semantics; docstring)
- /home/brockamer/Code/findajob-1338/tests/test_scoring_loop_evidence.py (pinned version and neighbour keys)
- /home/brockamer/Code/findajob-1338/docs/superpowers/specs/2026-11-29-1337-scorer-learning-loop.md