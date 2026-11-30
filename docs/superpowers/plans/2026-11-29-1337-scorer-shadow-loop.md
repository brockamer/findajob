# Scorer learning loop, PR 1 (precursor fixes) and PR 2 (shadow loop): implementation plan (#1337)

**Spec:** `docs/superpowers/specs/2026-11-29-1337-scorer-learning-loop.md`, as revised in commit `1775b6f` (plain-language UI). This plan builds §7.1 (PR 1) and §7.2 (PR 2). Implementers do not need to read the spec: every rule, constant, formula and sentence of user-facing copy a task needs is written into that task.

## Goal + scope

**What is built, and why.** Today the operator's reject reasons reach the scorer only as a prompt hint. No code acts on them, nothing records whether they changed a score, and nothing measures the effect.

- **PR 1** fixes what a learning loop would read and write:
  - operator-set scores become distinguishable (`scored_by='operator'`);
  - one shared score writer (`findajob.scoring.write_score`) replaces three that disagreed;
  - synthetic jobs stop leaking into `feedback_log` and `analyze_feedback`;
  - editing a reject reason now also updates `feedback_log`;
  - the prompt-hint formatter splits into a pure `format_feedback_block`, which #1331's harness needs.
- **PR 2** adds a deterministic code loop in **shadow**. At the end of each triage run it computes, for each eligible scored job, the score it *would* give and stores that with its evidence. It never changes `relevance_score` or `interview_likelihood`.
- **What the user sees in PR 2** is plain language only, and none of it shows how the loop computed anything:
  - one weekly sentence in the Sunday feedback push;
  - one sentence on a job's page, with a "Why?" list;
  - a plain question per reason on the settings page.

**Out of scope:**
- **Switch-on** (spec §7.3; a future, unnumbered issue): an `on` value, writing `relevance_score`, the "Ranked lower" tag, the one-tap "No, this one's fine" correction, recompute on web acts, the Tier 1 decision.
- **Outcome evidence and `findajob.outcomes.job_outcomes`** (#1338).
- **`calibration_bands` and its report** (#1339).
- **The made-up evaluation harness and its arms** (#1331).
- **Surfaces that do not change:** the board, the job rows, the filter-proposals panel and its copy, the daily-stats message, the prompt hint's wording, `_feedback_clusters`, the prefilter, the `filter_proposals` danger checks and `Kind.SCORE`.

**Known limit of the job-page sentence.**
- `/materials/{fp}` returns 404 when a job has no prep folder.
- Every job that is still eligible (spec §3.6) has no folder: flagging for prep writes the stage audit row that ends eligibility, and synthetic rows are never eligible.
- So the job-page sentence only ever shows on rows that carry **frozen** evidence, saved at the moment the operator acted.
- Live results reach the user only through the weekly sentence.
- Task 18 builds the job-page sentence as specified and tests it with a foldered row that carries frozen evidence. Task 17 records the limit in the spec.

**Two PRs, two branches.**

| PR | Branch | Base | Label | Tasks |
|---|---|---|---|---|
| PR 1 | `feature/1337-design-how-the-scorer-learns-from-reject-reasons-a` (already carries the spec and this plan) | `origin/main` | none | 1–9 |
| PR 2 | `feature/1337-scorer-shadow-loop` | `origin/main` **after PR 1 merges** | `migration-required` | 10–18 |

**Conventions for every task:**
- **TDD.** Write the named tests first, run them and see them fail for the stated reason, then implement.
- **Targeted tests only:** `uv run pytest <files> -q -n 2`. The full suite runs only in the Verification gate.
- **Per-task gates.** All three must be clean:
  - `uv run ruff check src/ scripts/ tests/` → `All checks passed!`
  - `uv run ruff format --check src/ scripts/ tests/` → no file would be reformatted
  - `uv run mypy src/findajob/` → `Success: no issues found`
- **Made-up test data, mixed across fields.** Mix titles (Grant Writer, Field Service Technician, Special Education Teacher, Data Analyst, Charge Nurse) with invented companies (Riverbend Clinic, Copperline Utilities, Maple Grove Schools, Northwind Analytics). Never use a real employer, person or place.
- **Commits.** Messages use Conventional Commits with `(#1337)`. When committing, append the attribution trailers your session requires. They are deliberately not written into this public file.
- **`CompletionResult` needs `model`.** It now has a required `model` field (#1169), so any test that builds one must pass `model="openrouter:test/model"`.

---

# PR 1: precursor fixes (no migration, no label)

## Task 1: Split out `format_feedback_block` and log `feedback_block_unavailable`

**Files**
- Modify `src/findajob/scoring.py`: `_build_feedback_block`, plus a new `format_feedback_block`.
- Modify `tests/test_scoring.py`.

**Steps**
- [ ] Write the tests first, in `tests/test_scoring.py`:
  - `test_format_feedback_block_pins_todays_text`:
    ```python
    clusters = {"Skills Mismatch": ["Grant Writer", "Grant Writer", "Nurse Manager"], "Not relevant": ["Electrician"]}
    assert scoring.format_feedback_block(clusters) == (
        "\n---\n\nUSER REJECTION HISTORY (from manual feedback — consider when scoring similar jobs):\n"
        '- 2x "Skills Mismatch": Grant Writer, Nurse Manager\n'
        '- 1x "Not relevant": Electrician\n'
        "If this job closely matches rejected patterns above, reduce your score by 2-3 points. "
        "The user has explicitly rejected similar jobs. Minimum score is always 1."
    )
    ```
  - `test_format_feedback_block_empty_is_blank`: `format_feedback_block({}) == ""`.
  - `test_format_feedback_block_truncates_after_six`: 8 unique titles under one reason. The line ends `, ... (+2 more)`, and each title is cut to 40 characters.
  - `test_build_feedback_block_equals_format_of_clusters`: point `scoring.DB_PATH` at a `tests.conftest.init_test_db` database with two `feedback_log` rows, each with a matching `jobs` row. Assert `_build_feedback_block() == format_feedback_block(_feedback_clusters(conn))`.
  - `test_build_feedback_block_logs_unavailable`: monkeypatch `findajob.audit.LOG_PATH` to a tmp file, and `scoring.DB_PATH` to a tmp path whose file has no tables (an empty file created by `sqlite3.connect`). Assert the function returns `""` and the log holds one `feedback_block_unavailable` event with an `error` field.
- [ ] Run the tests. They fail with `AttributeError` or `ImportError`: there is no `format_feedback_block` yet.
- [ ] Add `def format_feedback_block(clusters: dict[str, list[str]]) -> str:`. Move into it, byte for byte, the body that today follows `if not clusters:` in `_build_feedback_block`. An empty dict returns `""`.
- [ ] Reduce `_build_feedback_block` to: open, `_feedback_clusters(conn)`, close, `return format_feedback_block(clusters)`.
- [ ] In its `except Exception as e:`, call `log_event("feedback_block_unavailable", error=f"{type(e).__name__}: {e}")` before `return ""`.
- [ ] Update the `score_job` docstring's `feedback_block` line to name `format_feedback_block`.
- [ ] Do not touch `_feedback_clusters`, the prompt text or `score_job`.

Note: `scripts/rescore_all.py` calls `_build_feedback_block()` at import. When a checkout has no usable `data/pipeline.db`, importing the script now writes one `feedback_block_unavailable` line to the event log. This is expected; do not move the call.

**Verification**
- `uv run pytest tests/test_scoring.py tests/test_feedback_clusters.py tests/test_triage_import_safety.py -q -n 2` → all pass.
- Gates clean.

**Commit:** `refactor(scorer): split format_feedback_block out of the hint builder (#1337)`. Body:
- The pure formatter gives #1331 a seam that needs no database.
- Its output is pinned byte for byte.
- A read failure now logs `feedback_block_unavailable` and still returns an empty block.

## Task 2: `handle_rejection` reads `synthetic` from its own row

**Files**
- Modify `src/findajob/actions.py`: `handle_rejection`.
- Modify `tests/test_actions.py` and `tests/test_board_actions.py`.

**Steps**
- [ ] Write the tests first:
  - **`tests/test_board_actions.py`, class `TestReject`:** `test_synthetic_reject_writes_no_feedback_log`.
    - Use the `client` fixture.
    - Insert `_insert_job(conn, fingerprint="fp_spec_teacher", stage="scored", title="[SPEC] Special Education Teacher", company="Maple Grove Schools")`, then run `UPDATE jobs SET synthetic=1, source='web_speculative'`.
    - Post `/board/jobs/fp_spec_teacher/reject` with `{"reason": "Skills Mismatch"}`.
    - Assert 200, `_fetch_stage(...) == "rejected"` and `_fetch_feedback(client, "fp_spec_teacher") == []`.
  - **`tests/test_actions.py`:** `test_handle_rejection_reads_synthetic_from_db_row`.
    - Use the `db` fixture. Insert a job with `insert_job(...)` and set `synthetic=1`.
    - Call `actions.handle_rejection(db, row_without_synthetic, "Skills Mismatch")`, where `row_without_synthetic = db.execute("SELECT id, title, company, stage, relevance_score FROM jobs WHERE id=?", ...)`.
    - Assert no `feedback_log` row is written.
- [ ] Run. Both fail: a `feedback_log` row is written, because the caller's row lacks `synthetic` and `is_synthetic_job` returns `False`.
- [ ] In `handle_rejection`, extend the existing `SELECT raw_jd_text, prep_folder_path FROM jobs WHERE id=?` to `SELECT raw_jd_text, prep_folder_path, synthetic FROM jobs WHERE id=?`.
- [ ] Guard the insert with `if not (jd is not None and is_synthetic_job(jd)):`, so the check runs on the helper's own row, not on the caller's `job`.
- [ ] Leave the callers' SELECTs (`board_actions._fetch_rejection_job`, `materials.reject_from_materials`) unchanged.

**Verification**
- `uv run pytest tests/test_actions.py tests/test_board_actions.py -q -n 2 -k "reject or Reject or synthetic"` → all pass, including the existing `test_handle_rejection_skips_feedback_log_for_synthetic`.
- Gates clean.

**Commit:** `fix(board): synthetic rejects never write feedback_log on the web path (#1337)`. Body:
- Both web callers select the row without `synthetic`, and `is_synthetic_job` read the missing key as `False`.
- The helper now reads the flag from its own row.

## Task 3: `analyze_feedback` reads `feedback_log` INNER JOINed to non-synthetic jobs

**Files**
- Modify `src/findajob/analyze_feedback.py`: the three `feedback_log` queries in `analyze`.
- Modify every test that seeds `feedback_log` rows with no `jobs` row; the INNER JOIN drops them:
  - `tests/test_analyze_feedback.py`
  - `tests/test_filter_proposals_generate.py`
  - `tests/test_filter_proposals_target_role_guard.py`
  - `tests/test_feedback_review_generates_proposals.py`

**Steps**
- [ ] Write the tests first, in `tests/test_analyze_feedback.py`:
  - `test_analyze_excludes_synthetic_feedback`: two feedback rows with matching `jobs` rows, one with `synthetic=1`, both at score 9. Assert `total_feedback == 1` and `false_positives == 1`.
  - `test_analyze_excludes_orphan_feedback`: one feedback row with no `jobs` row. Assert `total_feedback == 0`.
- [ ] Update the existing seeds in `tests/test_analyze_feedback.py`:
  - Add `synthetic INTEGER NOT NULL DEFAULT 0` to both hand-rolled `jobs` DDLs: the `conn` fixture and `test_main_notify_calls_ntfy_send_with_feedback_review_kind`.
  - Add a `_seed_feedback(conn, job_id, title, company, score, reason, *, synthetic=0)` helper. It inserts the `jobs` row (`stage='rejected'`, same score) and the `feedback_log` row.
  - Use the helper everywhere a test inserts into `feedback_log`:
    - `test_analyze_with_rejections_returns_documented_shape`
    - `test_format_report_renders_without_error`
    - `test_section3_keywords_come_from_loader_not_hardcoded`
    - `test_section6_fp_word_freq_not_field_locked`
    - the `main` test's script
- [ ] Update the other seeds:
  - **`_seed_rejection` in both filter-proposal test files.** Also run `INSERT INTO jobs (id, fingerprint, url, title, company, source, stage, relevance_score) VALUES (?, ?, 'https://example.test/x', ?, 'Acme', 'test', 'rejected', ?)` with `id=f"id-{title}"` and `fingerprint=f"fp-{title}"`.
  - **`tests/test_feedback_review_generates_proposals.py`.** Insert the matching `jobs` row (id `t`) inside its loop.
- [ ] Run. The new tests fail: synthetic and orphan rows are counted.
- [ ] Change `analyze`:
  - **Rejection breakdown:** `SELECT f.reject_reason AS reject_reason, COUNT(*) AS n FROM feedback_log f JOIN jobs j ON j.id = f.job_id WHERE j.synthetic = 0 GROUP BY f.reject_reason ORDER BY n DESC`.
  - **False positives:** change `LEFT JOIN` to `JOIN` and add `AND j.synthetic = 0`.
  - **Score distribution:** `SELECT f.relevance_score AS relevance_score, COUNT(*) AS n FROM feedback_log f JOIN jobs j ON j.id = f.job_id WHERE j.synthetic = 0 AND f.relevance_score IS NOT NULL GROUP BY f.relevance_score ORDER BY f.relevance_score DESC`.
- [ ] Leave the queries that read only `jobs` unchanged.

**Verification**
- `uv run pytest tests/test_analyze_feedback.py tests/test_filter_proposals_generate.py tests/test_filter_proposals_target_role_guard.py tests/test_feedback_review_generates_proposals.py tests/test_routes_filter_proposals.py -q -n 2` → all pass.
- Gates clean.

**Commit:** `fix(feedback): analyze_feedback ignores synthetic and orphan feedback rows (#1337)`

## Task 4: `findajob.actions.change_reject_reason` keeps `feedback_log` in step

**Files**
- Modify `src/findajob/actions.py`: a new helper.
- Modify `src/findajob/web/routes/board_actions.py`: the `change_reject_reason` route.
- Modify `tests/test_actions.py` and `tests/test_board_actions.py` (`TestChangeRejectReason`).

**Steps**
- [ ] Write the tests first:
  - `TestChangeRejectReason.test_feedback_log_follows_reason_edit`: `_seed_user_rejected_job(client, "fp_user_rej")` seeds the feedback reason `Wrong domain`. Post `change-reject-reason` with `Skills Mismatch`. Assert `_fetch_feedback(client, "fp_user_rej") == [("Skills Mismatch", "Senior Ops")]`.
  - `TestChangeRejectReason.test_reason_edit_without_feedback_row_succeeds`: with `with_feedback=False`. Expect 200 and an updated `jobs.reject_reason`.
  - `tests/test_actions.py::TestChangeRejectReasonHelper`:
    - one commit writes `jobs`, `feedback_log` and an audit row (`changed_by='user'`);
    - the helper returns `True` on change, and `False` with no audit row when the reason is unchanged.
- [ ] Run. They fail: the route never touches `feedback_log`, and `actions.change_reject_reason` does not exist.
- [ ] Add the helper:
  ```python
  def change_reject_reason(conn: sqlite3.Connection, job: Any, new_reason: str, *, changed_by: str = "user") -> bool:
  ```
  - It reads `old = job["reject_reason"] or ""`.
  - It returns `False` when `new_reason == old`.
  - Otherwise it runs, in order:
    - `UPDATE jobs SET reject_reason=?, updated_at=datetime('now') WHERE id=?`
    - `UPDATE feedback_log SET reject_reason=? WHERE job_id=?`
    - `write_audit(conn, job["id"], "reject_reason", old, new_reason, changed_by=changed_by, commit=False)`
    - `conn.commit()`
    - `return True`
- [ ] Change the route:
  - The route function is already named `change_reject_reason`, so import the helper **under an alias** to avoid shadowing: add `change_reject_reason as change_reject_reason_action,` to the `from findajob.actions import (...)` list.
  - The route keeps its 404, its 409 and its blank-becomes-`Other` rule, then calls `change_reject_reason_action(db, row, new_reason)`. This replaces the inline UPDATE, `write_audit` and commit.
  - Update the route docstring: it no longer says "no feedback_log touch".
- [ ] Leave `change_not_selected_reason` alone; it has no `feedback_log` row to update.

**Verification**
- `uv run pytest tests/test_board_actions.py tests/test_actions.py -q -n 2 -k "ChangeRejectReason or change_reject"` → all pass.
- Gates clean.

**Commit:** `fix(board): editing a reject reason updates feedback_log too (#1337)`. Body:
- The inline route updated only `jobs.reject_reason`, so the scorer hint kept seeing the old reason.
- The edit is now an actions helper that writes both tables and the audit row in one transaction.
- Rows already stale get no backfill.

## Task 5: Operator-set scores carry `scored_by='operator'`

**Files**
- Modify `src/findajob/actions.py`: `promote_to_scored`, `un_reject_job`, `reactivate_from_ingest`, `refresh_active_job`.
- Modify `tests/test_board_actions.py`, `tests/test_actions_resurface.py` and `tests/test_web_ingest.py`.
- Modify `tests/test_ingest.py` (schema only).

**Steps**
- [ ] Add `scored_by TEXT DEFAULT ''` to the hand-rolled `jobs` DDL in three files: `tests/test_actions_resurface.py` (`SCHEMA`), `tests/test_ingest.py` and `tests/test_web_ingest.py` (`SCHEMA`). Without it they fail with `no such column: scored_by`.
- [ ] Write the tests first:
  - **Routes:**
    - `TestPromote.test_promote_sets_scored_by_operator`, through `/board/jobs/fp_manual/promote`.
    - `TestUnReject.test_un_reject_sets_scored_by_operator`, through `_seed_user_rejected_job`.
  - **Helpers, in `tests/test_actions_resurface.py`:**
    - `TestReactivateFromIngest.test_sets_scored_by_operator`.
    - `TestRefreshActiveJob.test_sets_scored_by_operator_even_without_score_change`: score 9, stage `scored`, starting `scored_by='llm'`. Afterwards it is `'operator'`.
  - **Ingest route, in `tests/test_web_ingest.py`:** `test_duplicate_low_scored_marks_operator`, through `/ingest/manual` with `_insert_existing_job(stage="scored", score=3)`.
- [ ] Run. They fail.
- [ ] Implement:
  - `promote_to_scored`: add `scored_by='operator'` to its UPDATE.
  - `un_reject_job` and `reactivate_from_ingest`: append `"scored_by='operator'"` to `set_parts`.
  - `refresh_active_job`: append `"scored_by='operator'"` to `set_parts` **unconditionally**, on every call.
  - Add a docstring sentence to each: the operator's act makes the score operator-set, so `rescore_all` and the shadow loop leave the row alone.

**Verification**
- `uv run pytest tests/test_actions.py tests/test_actions_resurface.py tests/test_board_actions.py tests/test_ingest.py tests/test_web_ingest.py -q -n 2` → all pass.
- Gates clean.

**Commit:** `fix(board): promote, un-reject, reactivate and refresh mark the score operator-set (#1337)`

## Task 6: One shared score writer, `findajob.scoring.write_score`, for the orchestrator and `rescore_all`

**Files**
- Modify `src/findajob/scoring.py`: a new `write_score`.
- Modify `src/findajob/triage/orchestrator.py`: the Phase 2 scoring UPDATE.
- Modify `scripts/rescore_all.py`: its scoring UPDATE.
- Modify `tests/test_scoring.py` and `tests/test_triage_persists_phase1_columns.py`.

**Steps**
- [ ] Write the tests first, in `tests/test_scoring.py`, on an `init_test_db` database with one `enriched` job:
  - `test_write_score_llm_row`: calls `write_score` with `score_status='scored'`, `scored_by='llm'`, `company_tier='tier_1'`.
    - It returns `"scored"`.
    - The row has `stage='scored'`, `status='active'`, the score fields, `scored_by` and `company_tier`.
    - `stage_updated` and `updated_at` are set.
  - `test_write_score_manual_review_row`: it returns `"manual_review"`, with `status='manual_review'` and `relevance_score` NULL.
  - `test_write_score_does_not_commit`: after `conn.rollback()` the row is unchanged.
  - `test_write_score_writes_no_audit`: the `audit_log` count is unchanged.
- [ ] Rewrite `tests/test_triage_persists_phase1_columns.py`. Today it greps the orchestrator source for the UPDATE text, which moves out of the orchestrator. The new version asserts:
  - `"write_score("` is in the orchestrator source;
  - `inspect.getsource(findajob.scoring.write_score)` contains `scored_by=?` and `company_tier=?`.
- [ ] Run. They fail.
- [ ] Implement:
  ```python
  def write_score(conn: sqlite3.Connection, job_id: str, scored: Mapping[str, object], *, now: str | None = None) -> str:
  ```
  - It owns only the UPDATE. It never commits, never writes `audit_log` and never calls `log_call`.
  - `stage = "manual_review" if scored.get("score_status") == "manual_review" else "scored"`.
  - `status = "manual_review" if stage == "manual_review" else "active"`.
  - `now = now or datetime.now(UTC).isoformat()`.
  - The UPDATE sets today's orchestrator columns: `relevance_score, interview_likelihood, strengths_alignment, industry_sector, comp_estimate, ai_notes, score_status, score_flag_reason, remote_status, scored_by, company_tier, stage, stage_updated, status, updated_at`. Keep the same `.get` defaults as today (`""`, `"manual_review"`, `"Unknown"`, `"unknown"`).
  - It returns `stage`.
- [ ] In the orchestrator's Phase 2 loop, replace the `now`, `stage` and `status` lines and the UPDATE `conn.execute` with `stage = write_score(conn, job_id, scored)`.
  - Keep the `conn.commit()`, the `write_audit(conn, job_id, "stage", "enriched", stage)`, the `log_call` block and the `print`.
  - Add `write_score` to the `from findajob.scoring import ...` line.
- [ ] In `rescore_all.main`, do the same: `new_stage = write_score(conn, job_id, scored)`. Keep the commit, the conditional `write_audit`, `log_call` and the counters.
- [ ] Do **not** touch `src/findajob/triage/null_score_retry.py` here; that is Task 9.

**Verification**
- `uv run pytest tests/test_scoring.py tests/test_triage_persists_phase1_columns.py tests/test_rescore_all_writes.py tests/test_rescore_all_cost_logging.py tests/test_triage_prefilter_cost_logging.py tests/test_triage_import_safety.py -q -n 2` → all pass.
- Gates clean.

**Commit:** `refactor(scorer): one write_score for every scorer result (#1337)`

## Task 7: `rescore_all` skips operator rows; `backfill_scored_by` leaves them alone

**Files**
- Modify `scripts/rescore_all.py` and `scripts/backfill_scored_by.py`.
- Modify `tests/test_rescore_all_writes.py` and `tests/test_backfill_phase1.py`.

**Steps**
- [ ] Write the tests first:
  - `test_rescore_skips_operator_rows`: seed an `operator` row at score 8 and an `llm` row, with `score_job` patched to return 2. The operator row stays at 8; the llm row becomes 2.
  - `test_rescore_include_operator_rescores_them`: with `sys.argv = ["rescore_all.py", "--include-operator"]`, both rows become 2.
  - In `tests/test_backfill_phase1.py`:
    - add a `j4` row to `seeded_db` with `scored_by='operator'`, title "Charge Nurse" and company "Riverbend Clinic";
    - extend `test_backfill_scored_by` to assert `rows["j4"] == "operator"`.
- [ ] Run. They fail.
- [ ] Change `rescore_all`:
  - Add `parser.add_argument("--include-operator", action="store_true", help="Also rescore jobs whose score the operator set (scored_by='operator')")`.
  - Unless `args.include_operator`, append `" AND COALESCE(scored_by, '') != 'operator'"` to the query.
  - Add the flag to the module docstring's usage lines.
- [ ] Change `backfill_scored_by.main`:
  - Use `SELECT id, score_flag_reason, ai_notes FROM jobs WHERE COALESCE(scored_by, '') != 'operator'`.
  - Add a docstring line saying so.

**Verification**
- `uv run pytest tests/test_rescore_all_writes.py tests/test_rescore_all_cost_logging.py tests/test_backfill_phase1.py -q -n 2` → all pass.
- Gates clean.

**Commit:** `fix(scripts): rescore_all and backfill_scored_by keep operator-set scores (#1337)`

## Task 8: PR 1 documentation

**Files**
- Modify `docs/architecture/board-lifecycle.md`, `docs/architecture.md`, `docs/architecture/scripts.md`, `AGENTS.md` and `CHANGELOG.md`.
- Append to the spec.

**Steps**
- [ ] `docs/architecture/board-lifecycle.md`:
  - The "Change reject reason" row in Routes now names `findajob.actions.change_reject_reason`, which also updates `feedback_log.reject_reason`.
  - § Reject reasons: promote, un-reject, reactivate-from-ingest and refresh (on every call) set `scored_by='operator'`.
- [ ] `docs/architecture.md`, the `scored_by` line in Data Model: `-- scorer provenance: llm | prefilter_* | operator (score set by an operator act)`.
- [ ] `docs/architecture/scripts.md`:
  - § `rescore_all.py`: document `--include-operator` and the skip. Scores the operator set before this release still carry `llm` and are not protected.
  - Add a § `backfill_scored_by.py` section: it is run manually, classifies heuristically, and leaves `operator` rows alone.
- [ ] `AGENTS.md` § Synthetic Jobs Convention: the enforcement list says `handle_rejection` reads `synthetic` from its own database row, and `analyze_feedback` reads `feedback_log` INNER JOINed to non-synthetic jobs.
- [ ] `CHANGELOG.md`, under `## [Unreleased]` → `### Fixed`, one bullet titled `**Reject-reason edits, synthetic jobs and operator-set scores now reach the scorer correctly** (#1337)`. It covers:
  - the exact phrase **"editing a reject reason now updates what the scorer sees"**. Then: an edited reject can move between hint buckets, so later scores can change; rows already stale get no backfill.
  - Synthetic rejects no longer write `feedback_log`, and filter-proposal mining ignores synthetic and orphan rows.
  - Promote, un-reject, reactivate and refresh mark the score operator-set.
  - `scripts/rescore_all.py` skips those rows unless `--include-operator` is given. This is a behaviour change.
  - `scripts/backfill_scored_by.py` leaves those rows alone.
  - "No migration is required: no schema, config, crontab, mount or compose change."
- [ ] Spec: append `## Decisions made during implementation`:
  - (a) `write_score(conn, job_id, scored, *, now=None) -> str` returns the stage.
  - (b) The helper is `change_reject_reason(conn, job, new_reason, *, changed_by="user") -> bool`, imported into the route as `change_reject_reason_action`.

**Verification**
- `uv run pytest tests/test_web_docs.py -q -n 2` → all pass.
- `grep -n "editing a reject reason now updates what the scorer sees" CHANGELOG.md` → one hit.

**Commit:** `docs: reason-edit sync, operator scores and script guards (#1337)`

## Task 9: `null_score_retry` uses `write_score` (last in PR 1; coordination constraint)

> **Rebase onto main first**, then re-read `src/findajob/triage/null_score_retry.py` and `tests/test_triage_null_retry.py` in full. Another PR (#1169) changed both and has merged. The function now:
> - unpacks `scored, latency_ms, completion = score_job(`;
> - has a guarded `try: log_call(...); conn.commit()` / `except Exception as e:` cost block just before the `now = datetime.now(UTC)` score-writing section.
>
> **Replace only the score-writing UPDATE.** Never touch the `score_job` call, the cost `try/except`, `conn.commit()`, `write_audit` or `rescored += 1`.

**Files**
- Modify `src/findajob/triage/null_score_retry.py`.
- Modify `tests/test_triage_null_retry.py`.
- Modify `CHANGELOG.md`.

**Steps**
- [ ] Run `git fetch && git rebase origin/main`, then re-read both files.
- [ ] In `MINIMAL_SCHEMA`'s `jobs` table, add `scored_by TEXT DEFAULT ''` and `company_tier TEXT DEFAULT 'unknown'` after the `remote_status` column line.
- [ ] Write the test first: `test_retry_writes_tier_scored_by_and_status`.
  - Patch `score_job` to return `{**GOOD_SCORE, "scored_by": "llm", "company_tier": "tier_1"}`.
  - Assert the row has `scored_by='llm'`, `company_tier='tier_1'` and `status='active'`.
- [ ] Run. It fails.
- [ ] Replace everything from `now = datetime.now(UTC).isoformat()` through the end of the UPDATE `conn.execute(...)` call with `stage = write_score(conn, job_id, scored)`.
  - The following `conn.commit()` and `write_audit(conn, job_id, "stage", "manual_review", stage)` stay.
  - Add `write_score` to the scoring import.
  - Keep the `datetime` import: `cutoff` still uses it.
- [ ] Add a sentence to the Task 8 CHANGELOG bullet: a null-score retry now also writes `scored_by`, `company_tier` and `status`, so a retried row shows the retry's tier. No reader uses `jobs.status`.

**Verification**
- `uv run pytest tests/test_triage_null_retry.py -q -n 2` → all pass, including the cost-log tests from #1169.
- `git diff origin/main -- src/findajob/triage/null_score_retry.py`: only the UPDATE block and the import line change.
- Gates clean.

**Commit:** `refactor(triage): null-score retry writes through write_score (#1337)`

**PR 1 boundary.** Run the PR 1 Verification gate, then open PR 1 with no label. PR 2 starts only after PR 1 has merged.

---

# PR 2: shadow loop (`migration-required`)

Start with `git fetch && git checkout -b feature/1337-scorer-shadow-loop origin/main`, after PR 1 has merged. Confirm that `findajob.scoring.write_score` exists.

## Task 10: Migration `0018_scorer_shadow_loop.sql`

**Files**
- Create `src/findajob/migrations/0018_scorer_shadow_loop.sql`.
- Modify `tests/fixtures/schema_baseline_fresh.json` (regenerated).
- Modify `tests/test_migrations_append_only.py`, `tests/test_migrations_canonical_shape.py` and `tests/test_init_db_schema.py`.
- Modify `CHANGELOG.md`.

**Steps**
- [ ] Write the test first: `tests/test_init_db_schema.py::test_jobs_has_shadow_columns`, using the existing `fresh_db` fixture. It asserts:
  - the three columns exist in `PRAGMA table_info(jobs)`;
  - `shadow_adjustment` defaults to `0`.
- [ ] Run. It fails.
- [ ] Create the file. Its header comments sit outside the statements and say:
  - the change is additive (#1337), with no backfill;
  - rows scored before the upgrade keep `llm_relevance_score` NULL;
  - a later rebuild of `jobs` must carry these columns;
  - the file has no BEGIN, COMMIT or PRAGMA.

  The body:
  ```sql
  ALTER TABLE jobs ADD COLUMN llm_relevance_score INTEGER;
  ALTER TABLE jobs ADD COLUMN shadow_adjustment INTEGER NOT NULL DEFAULT 0;
  ALTER TABLE jobs ADD COLUMN shadow_evidence TEXT;
  ```
- [ ] Run `UPDATE_SCHEMA_SNAPSHOT=1 uv run pytest tests/test_schema_baseline_fresh.py`. Check `git diff tests/fixtures/schema_baseline_fresh.json`: only the `jobs` object may differ.
- [ ] Run `sha256sum src/findajob/migrations/0018_scorer_shadow_loop.sql` and add the hash to `_PINNED`.
- [ ] Update `tests/test_migrations_canonical_shape.py`:
  - Append the three columns to `_JOBS_COLS`, and change "canonical 35" in the docstring to 38.
  - In `test_dry_run_on_a_clean_db_lists_the_jobs_rebuild`, replace `assert pending[-1].version == 17 and pending[-1].skipped` with `assert any(p.version == 17 and p.skipped for p in pending)`.
- [ ] `CHANGELOG.md`, under `### Migration required`, add `**Migration 0018 adds three columns to jobs for the scorer's learning trial** (#1337)`. It says:
  - the change is additive, with no backfill, and `relevance_score` is untouched;
  - rollback is an image swap;
  - an older image that saves `/settings/reject-reasons/` drops `scorer_scope` from `config/reject_reasons.yaml`.

  Task 17 extends this entry.

**Verification**
- `uv run pytest tests/test_init_db_schema.py tests/test_schema_baseline_fresh.py tests/test_schema_baseline_legacy.py tests/test_migrations_append_only.py tests/test_migrations_canonical_shape.py tests/test_db_migrate.py -q -n 2` → all pass.
- Gates clean.

**Commit:** `feat(db): migration 0018 adds shadow-loop columns to jobs (#1337)`

## Task 11: `write_score` sets `llm_relevance_score` and resets the shadow columns

**Files**
- Modify `src/findajob/scoring.py`.
- Modify `tests/test_scoring.py` and `tests/test_triage_null_retry.py`.

**Steps**
- [ ] Re-read `tests/test_triage_null_retry.py`. After the `scored_by` and `company_tier` lines that PR 1 added to `MINIMAL_SCHEMA`'s `jobs` table, add `llm_relevance_score INTEGER, shadow_adjustment INTEGER NOT NULL DEFAULT 0, shadow_evidence TEXT`.
- [ ] Write the tests first:
  - `scored_by='llm'` with score 8 → `llm_relevance_score == 8`.
  - `scored_by='prefilter_stage1'` → NULL.
  - A pre-set `shadow_adjustment=-1` and `shadow_evidence='{}'` become `0` and NULL.
- [ ] Run. They fail.
- [ ] Add `llm_relevance_score=?, shadow_adjustment=0, shadow_evidence=NULL` to the UPDATE.
  - The value is `scored.get("relevance_score") if scored.get("scored_by") == "llm" else None`.
  - The docstring says the reset exists so no row shows a result computed for an older score.

**Verification**
- `uv run pytest tests/test_scoring.py tests/test_triage_null_retry.py tests/test_rescore_all_writes.py tests/test_triage_prefilter_cost_logging.py -q -n 2` → all pass.
- Gates clean.

**Commit:** `feat(scorer): write_score keeps the LLM's own score and clears stale shadow values (#1337)`

## Task 12: The `scorer_scope` config key (loader and saver; no UI)

**Files**
- Modify `src/findajob/config_loader.py`.
- Modify `config/reject_reasons.yaml.example`.
- Modify `tests/test_config_loader.py`.

**Rules**
- The scopes are `("role", "company", "none")`.
- `_DEFAULT_SCORER_SCOPE` gives the shipped labels their defaults:

  | Scope | Labels |
  |---|---|
  | `role` | `Not relevant`, `Skills Mismatch`, `Low Fit Score` |
  | `company` | `Company Not a Fit` |
  | `none` | `Geography`, `Compensation`, `Company passed`, `Stale/Closed`, `Already Applied`, `Other` |

- Any other label is treated as `none`.
- **Unanswered** means a label with neither an explicit YAML entry nor a shipped default. The settings page (Task 18) says that findajob ignores such reasons.
- `load_reject_reasons()` stays a 2-tuple: six call sites and several test lambdas unpack it.

**Steps**
- [ ] Write the tests first. Monkeypatch `config_loader._REJECT_REASONS_PATH` to a tmp file.
  - A missing file → `load_scorer_scopes()` returns the defaults.
  - An explicit YAML entry overrides its default; an unknown label is `none`.
  - A bad value, or a `scorer_scope` that is not a mapping → `ConfigError`.
  - `unscoped_reject_reasons()` lists only custom labels with no entry.
  - `save_reject_reasons(reasons, title_signal, scorer_scope={...})` round-trips.
  - Saving with no `scorer_scope` keeps the explicit entries for reasons still present and drops entries for removed reasons.
  - A key that is not in `reasons` → `ConfigError`, and the file is unchanged.
- [ ] Run. They fail.
- [ ] Implement:
  - `SCORER_SCOPES` and `_DEFAULT_SCORER_SCOPE`.
  - `_explicit_scorer_scope() -> dict[str, str]`, read via `_safe_load_yaml(_REJECT_REASONS_PATH, "reject_reasons.yaml")` and validated.
  - `load_scorer_scopes() -> dict[str, str]`: for every label in `load_reject_reasons()[0]`, the explicit entry, else the default, else `"none"`.
  - `unscoped_reject_reasons() -> tuple[str, ...]`.
  - Extend `save_reject_reasons(reasons, title_signal_reasons, scorer_scope: Mapping[str, str] | None = None)`:
    - `None` keeps the existing explicit entries, restricted to the cleaned reasons.
    - A value given is validated: scopes must be in `SCORER_SCOPES`, keys must be in the cleaned reasons.
    - The writer emits `scorer_scope:` followed by `  {json.dumps(label)}: {scope}` lines, in reason order. A JSON string is a valid YAML key.
- [ ] `config/reject_reasons.yaml.example`:
  - Document `scorer_scope:` in the SHAPE header and in WHO READS THIS (`findajob.scoring_loop`).
  - Add a commented block on role, company and none. An unmapped label means `none`. A level reason such as "Too Senior" should be `none`.
  - Add the mapping for the shipped labels.

**Verification**
- `uv run pytest tests/test_config_loader.py tests/test_settings_reject_reasons.py tests/test_reject_reasons_cache_and_chips.py -q -n 2` → all pass.
- Gates clean.

**Commit:** `feat(config): scorer_scope maps each reject reason to role, company or none (#1337)`

## Task 13: `scoring_loop` similarity (pure)

**Files**
- Create `src/findajob/scoring_loop.py`.
- Create `tests/test_scoring_loop_similarity.py`.

**Rules (spec §3.4)**
- **Tokens.** `frozenset` of `re.findall(r"\w+", title.casefold())`. Drop pure-digit tokens and the tokens in `findajob.analyze_feedback._STOPWORDS`. No field or seniority vocabulary is added.
- **`build_idf(titles) -> tuple[dict[str, float], int]`.**
  - `idf(t) = ln((N + 1) / (df(t) + 1)) + 1`.
  - N is the number of titles, and df is the number of titles containing the token.
  - An unseen token has df 0.
- **Cosine.** The cosine of the IDF-weighted sets: `Σ_shared idf² / (sqrt(Σ_A idf²) · sqrt(Σ_B idf²))`.
- **`is_neighbor(a_tokens, b_tokens, idf, theta)`.** True only when all three hold:
  1. every token of the smaller set is in the other set;
  2. if the smaller set has one token, the two sets are equal;
  3. the cosine is at least θ (0.6).

  Empty sets are never neighbours.
- **`is_target_title(tokens, target_lines)`.** `target_lines` is one token set per non-empty line of the target-role text. True when `tokens` is non-empty and is a subset of some line's set (containment only).
- **`normalize_key(s)`** is `" ".join(s.casefold().split())`.
- **`company_matches(a, b)`**: both values normalised, both non-blank, and equal.
- **`parse_utc(value: str | None) -> datetime | None`.**
  - Accepts `YYYY-MM-DD HH:MM:SS` (naive, read as UTC) and ISO with `T`, an offset or `Z`.
  - Returns an aware UTC datetime, or `None` when the value cannot be parsed. It never raises.

**Steps**
- [ ] Write the tests first. Pin these figures with `pytest.approx(x, abs=0.005)` on this 28-title corpus:

  > Data Analyst; Senior Data Analyst; Data Engineer; Analytics Engineer; Business Analyst; Financial Analyst; Technical Program Manager; Technical Product Manager; Program Manager; Product Manager; Project Manager; Operations Manager; Nurse Manager; Charge Nurse; Registered Nurse; Nurse Practitioner; Clinical Educator; Electrician; Master Electrician; Maintenance Technician; Field Service Technician; HVAC Technician; Teacher; Special Education Teacher; School Counselor; Grant Writer; Program Coordinator; Operations Coordinator

  The figures were reproduced from the formula while writing this plan.

  | Pair | Cosine | Neighbour |
  |---|---|---|
  | Senior Data Analyst / Data Analyst | 0.74 | yes |
  | Program Manager / Technical Program Manager | 0.75 | yes |
  | Technical Program Manager / Technical Product Manager | 0.62 | no (not contained) |
  | Data Analyst / Data Engineer | 0.49 | no |
  | Nurse Manager / Charge Nurse | 0.46 | no |
  | Manager / Nurse Manager | 0.64 | no (one token, rule 2) |
  | Electrician / Master Electrician | 0.66 | no (one token, rule 2) |

  Also test:
  - non-English letters are kept ("Ingénieure Données");
  - digits are dropped;
  - "Program Manager" is a target title against the line "Program Manager (hardware)";
  - a blank company never matches;
  - `parse_utc` handles all three forms and returns `None` for `"not a date"`.
- [ ] Run. They fail.
- [ ] Implement it.

**Verification**
- `uv run pytest tests/test_scoring_loop_similarity.py -q -n 2` → all pass.
- Gates clean.

**Commit:** `feat(scorer): domain-neutral title similarity for the shadow loop (#1337)`

## Task 14: `scoring_loop` evidence and the would-score (pure)

**Files**
- Modify `src/findajob/scoring_loop.py`.
- Create `tests/test_scoring_loop_evidence.py`.

**Contract**
```python
LOOP_VERSION = "reject-v1"

@dataclass(frozen=True)
class LoopParams:
    theta: float = 0.6
    half_life_days: float = 180.0
    k: float = 4.0
    strong_n: int = 3; strong_share: float = 0.85; strong_r: float = 2.5     # role delta -2
    mild_n: int = 2;   mild_share: float = 0.75;   mild_r: float = 1.2       # role delta -1
    company_mild_c: float = 0.75; company_strong_c: float = 1.5              # company -1 / -2
    max_total_drop: int = 2
    floor_score: int = 2
    high_base: int = 9; high_floor: int = 7
    max_neighbors: int = 5

@dataclass(frozen=True)
class RejectRecord: job_id: str; title: str; company: str; reason: str; at: datetime | None
@dataclass(frozen=True)
class AdvanceRecord: job_id: str; title: str; company: str; at: datetime | None

@dataclass(frozen=True)
class FeedbackHistory:
    rejects: tuple[RejectRecord, ...]; advances: tuple[AdvanceRecord, ...]
    idf: Mapping[str, float]; corpus_size: int; scopes: Mapping[str, str]
    target_lines: tuple[frozenset[str], ...]; now: datetime
    @classmethod
    def from_records(cls, rejects, advances, corpus_titles, scopes, target_role_text, now) -> "FeedbackHistory": ...

def shadow_adjustment(title, company, base_score, history, *, exclude_job_id=None, params=LoopParams()) -> ShadowResult
```

`ShadowResult` is frozen, with these fields:
- `base`, `would_score`, `delta` (the effective delta), `status`;
- role evidence: `role_r`, `role_a`, `share`, `n`, `target_role_cap`;
- company evidence: `company_c`, `company_n`;
- `neighbors: tuple[Neighbor, ...]`, where each neighbour has `title, company, reason: str | None, kind: "reject" | "advance", age_days: int`;
- `corpus_size`, `key_digest: str`.

`evidence(computed_at: datetime) -> dict` returns exactly this, with floats rounded to 3 places:

```json
{"v": "reject-v1", "mode": "shadow", "status": "...", "base": 0, "would_score": 0, "delta": 0,
 "role": {"R": 0.0, "A": 0.0, "share": 0.0, "n": 0, "target_role_cap": false},
 "company": {"C": 0.0, "n": 0}, "neighbors": [], "corpus_size": 0, "key_digest": "...",
 "computed_at": "<iso>"}
```

**Rules (spec §3.5)**
- **Inputs.**
  - `from_records` reads no database and no config.
  - Records whose `at` is `None` are skipped, with no error.
  - Records with `job_id == exclude_job_id` are ignored.
- **Keys and decay.**
  - The key is `(normalize_key(title), normalize_key(company))`.
  - `age_days = max(0, (now − at) / 1 day)`.
  - `decay = 0.5 ** (age_days / half_life_days)`.
- **Role evidence.**
  - Take rejects whose `scopes.get(reason, "none") == "role"`, plus advances. Keep only records whose title is a neighbour of J's title. Per key, keep only the **latest** act.
  - `R` is the sum of decay over keys whose latest act is a role reject, and `n` is the number of those keys.
  - `A` is the sum of decay over keys whose latest act is an advance.
  - `share = R / (R + k·A)`, or 0 when that denominator is 0.
- **Role delta.**
  - −2 when `n >= 3 and share >= 0.85 and R >= 2.5`;
  - else −1 when `n >= 2 and share >= 0.75 and R >= 1.2`;
  - else 0.
- **Target cap.** When J is a target title, `role_delta = max(role_delta, −1)`, and `role_delta = 0` when `A > 0`. `target_role_cap` records whether J is a target title.
- **Company evidence.**
  - Take `company`-scope rejects and advances where `company_matches(record.company, J.company)`. Per key, keep the latest act.
  - `C = max(0, Σ decay(reject keys) − k · Σ decay(advance keys))`, and `company_n` is the number of reject keys.
  - The company delta is −2 when `C >= 1.5`, −1 when `C >= 0.75`, otherwise 0.
- **Total and would-score.**
  - `total = max(−max_total_drop, role_delta + company_delta)`.
  - `would = max(b + total, min(b, floor_score))`.
  - If `b >= high_base`: `would = max(would, high_floor)`.
  - `delta = would − b`.
- **Status.**
  - `no_history`: no role-scope or company-scope reject records remain.
  - `no_match`: `n == 0 == company_n`, `A == 0`, and there are no company advances.
  - `below_threshold`: `delta == 0`.
  - Otherwise `would_lower`.
- **Neighbours.** Every contributing key, rejects and advances mixed. A reject's `reason` is its reject reason; an advance's is `None`. Sort by `age_days` ascending and keep the first `max_neighbors`.
- **`key_digest`.** The first 16 hex characters of the sha256 of `json.dumps(sorted(f"{kind}|{title_key}|{company_key}" for every contributing key))`.

**Steps**
- [ ] Write the tests first, with `now = datetime(2026, 11, 29, tzinfo=UTC)`, scopes `{"Skills Mismatch": "role", "Company Not a Fit": "company", "Other": "none"}`, and base 8 unless stated.
  - **Status cases:**
    - no records → `no_history`;
    - a role reject on an unrelated title → `no_match`.
  - **Role thresholds:**
    - two role rejects of "Grant Writer" at two other companies, age 0 → `n=2`, `R=2.0`, delta −1, `would_score` 7;
    - three such rejects → −2;
    - three rejects plus one advance → `share=3/7`, delta 0, `below_threshold`.
  - **Counting and dating:**
    - a repost rejected three times at the same company is one key, so `n=1` and the delta is 0;
    - `exclude_job_id` drops J's own reject;
    - a key with an advance at day −10 and a reject at day −1 counts as a reject; reversed, it counts as an advance;
    - a reject at 360 days contributes 0.25;
    - a record with `at=None` is skipped.
  - **Target cap:** with "Grant Writer (federal programs)" as the target-role text, −2 becomes −1; one advance makes it 0.
  - **Company:**
    - two `Company Not a Fit` rejects at Copperline Utilities on different titles → `C=2.0`, company delta −2;
    - adding one advance at that company → `C=0`.
  - **Caps and floors:**
    - role −2 plus company −2 is capped at −2;
    - with total −2: `b=3` gives 2, `b=2` gives 2, `b=1` gives 1;
    - with `LoopParams(max_total_drop=5)`, `b=9` and −2/−2 → `would_score == 7`.
  - **Ignored reasons:** `none`-scope and unknown labels contribute nothing.
  - **Determinism:** the result is deterministic, and `evidence()` has exactly the keys above.
- [ ] Run. They fail.
- [ ] Implement it.

**Verification**
- `uv run pytest tests/test_scoring_loop_similarity.py tests/test_scoring_loop_evidence.py -q -n 2` → all pass.
- Gates clean.

**Commit:** `feat(scorer): deterministic shadow would-score from reject evidence (#1337)`

## Task 15: `load_history`, the eligibility predicate, and the `rescore_all` freeze guard

**Files**
- Modify `src/findajob/scoring_loop.py` and `scripts/rescore_all.py`.
- Create `tests/test_scoring_loop_history.py`.
- Modify `tests/test_rescore_all_writes.py`.

**Rules**
- **The operator-stage clause.** `no_operator_stage_clause(alias: str) -> str` returns:
  ```sql
  NOT EXISTS (SELECT 1 FROM audit_log a WHERE a.job_id = {alias}.id AND a.field_changed = 'stage'
              AND a.new_value NOT IN ('discovered', 'enriched', 'scored', 'manual_review'))
  ```
- **`ELIGIBLE_SQL`.** The WHERE body for eligible rows, with alias `j`:
  ```sql
  j.stage = 'scored' AND j.score_status = 'scored' AND j.scored_by = 'llm'
  AND j.synthetic = 0 AND (j.dupe_of = '' OR j.dupe_of IS NULL)
  AND j.llm_relevance_score IS NOT NULL AND <no_operator_stage_clause('j')>
  ```
- **`load_history(conn, *, now, scopes, profile_text) -> FeedbackHistory`.**
  - It reads columns by position, never opens `DB_PATH` and never swallows errors.
  - On `sqlite3.Error` it logs `shadow_history_unavailable` (with `error`) and re-raises.
  - Every set it reads is INNER JOINed to `jobs` with `synthetic = 0` and no dupe:
    - **Rejects:** `feedback_log f JOIN jobs j`. The reason is `CASE WHEN j.stage = 'rejected' THEN j.reject_reason ELSE f.reject_reason END`, and `at = parse_utc(f.created_at)`.
    - **Advances:** jobs with an audit stage row into one of `prep_in_progress`, `briefing_ready`, `materials_drafted`, `applied`, `interview` or `offer`, or whose current stage is one of them. `at` is the earliest such `changed_at`, else `created_at`.
    - **Corpus:** all non-synthetic, non-dupe titles.
  - It builds the result with `FeedbackHistory.from_records(..., target_role_text=profile_text, now=now)`.
- **`rescore_all`.** Unless `--include-operator` is given, also append `AND <no_operator_stage_clause("jobs")>` to its query. This keeps frozen shadow values; update the flag's help text to match.

**Steps**
- [ ] Write the tests first, on `init_test_db`:
  - **Reason source:** taken from `jobs.reject_reason` while the job is still rejected, from `feedback_log` otherwise.
  - **Invariant:** synthetic and orphan rejects are not read.
  - **Invariant:** a synthetic `applied` job never counts as an advance.
  - **Advances:**
    - an advance into `prep_in_progress` survives a reset to `scored`, dated by the first such row;
    - the fallback date is `created_at`.
  - **Unparseable dates:** an unparseable date gives `at=None`.
  - **Corpus:** it excludes synthetic and dupe rows.
  - **Read failure:** a dropped `feedback_log` table raises and logs `shadow_history_unavailable`.
  - **`ELIGIBLE_SQL` excludes:** operator rows, prefilter rows, synthetic rows, rows with NULL `llm_relevance_score`, and a reset row (audit into `rejected`, then back to `scored`).
  - **`rescore_all`:** `test_rescore_skips_operator_acted_rows` — an `llm` row with an audit row into `prep_in_progress` is skipped without the flag and rescored with it.
- [ ] Run. They fail.
- [ ] Implement it.

**Verification**
- `uv run pytest tests/test_scoring_loop_history.py tests/test_rescore_all_writes.py tests/test_rescore_all_cost_logging.py -q -n 2` → all pass.
- Gates clean.

**Commit:** `feat(scorer): shadow history reader and shared eligibility rule (#1337)`

## Task 16: `run_shadow_pass`, `FINDAJOB_LEARNED_ADJUSTMENT`, the read helpers, and the end-of-triage call

**Files**
- Modify `src/findajob/scoring_loop.py`, `src/findajob/triage/orchestrator.py` and `tests/conftest.py`.
- Create `tests/test_scoring_loop_pass.py` and `tests/test_triage_shadow_pass.py`.

**Rules (spec §3.7)**
- **`learned_adjustment_mode() -> str`.** Reads `FINDAJOB_LEARNED_ADJUSTMENT` on every call, stripped and lower-cased.
  - `""` or `"shadow"` → `"shadow"`;
  - `"off"` → `"off"`;
  - anything else → logs `learned_adjustment_invalid` (`value=`) and returns `"off"`;
  - there is no `on` value.
- **`run_shadow_pass(conn, history, *, params=LoopParams()) -> ShadowPassSummary`.** The summary has `eligible`, `would_lower`, `would_drop_below_7` and `written`.
  - **Compute first.** Select `j.id, j.title, j.company, j.llm_relevance_score, j.shadow_adjustment, j.shadow_evidence FROM jobs j WHERE <ELIGIBLE_SQL>`. Compute `shadow_adjustment(..., exclude_job_id=id)` for every row in memory before the first write.
  - **Write only changes.** A row changes when its stored evidence is NULL or unparseable, or when its `delta`, `status`, `key_digest` or `v` differs. `age_days` and `computed_at` are not compared.
  - **Guarded UPDATE.**
    - `UPDATE jobs SET shadow_adjustment=?, shadow_evidence=? WHERE id=? AND stage='scored' AND scored_by='llm' AND llm_relevance_score=?`.
    - Commit every 100 rows and at the end.
  - **No side effects elsewhere.** No `audit_log`, `feedback_log`, LLM call or `cost_log`. It never touches `relevance_score` or `interview_likelihood`.
  - **Event.** It logs `shadow_pass_complete` with `eligible`, `would_lower`, `would_drop_below_7`, `written`, `loop_version` and `corpus_size`. `would_drop_below_7` counts rows with base ≥ 7 and would-score < 7.
- **Read helpers.** These return data only; the user-facing copy lives in Task 18.
  - **`read_evidence(raw: str | None) -> dict | None`.** `json.loads`, or `None` for NULL or invalid JSON.
  - **`turned_down_summary(evidence: dict | None) -> TurnedDown | None`.**
    - `None` unless `evidence["status"] == "would_lower"`.
    - Otherwise `TurnedDown(count, examples)`, where `count = evidence["role"]["n"] + evidence["company"]["n"]` and `examples` is up to 3 `(title, company)` pairs from `neighbors` with `kind == "reject"`, in stored order.
  - **`weekly_summary(conn, *, now, days=7) -> WeeklySummary | None`.**
    - Reads `ELIGIBLE_SQL` rows with non-NULL evidence whose status is `would_lower` and whose `parse_utc(j.created_at) >= now − days` (the "new jobs this week").
    - It returns `WeeklySummary(count, top_reason)`, or `None` when there are none.
    - **`top_reason`.** For each row, take the most common reason among its `kind == "reject"` neighbours (ties broken alphabetically). Then take the most common of those across rows (ties broken alphabetically).
- **The orchestrator.**
  - Add `_run_shadow_pass(conn, candidate_profile)`. Call it in `main` after the `score_null_manual_review_rows` / `null_score_retry_complete` lines and before `conn.close()`. Only runs that reach scoring get there.
    ```python
    def _run_shadow_pass(conn, candidate_profile):
        if learned_adjustment_mode() != "shadow":
            return
        try:
            history = load_history(conn, now=datetime.now(UTC), scopes=load_scorer_scopes(),
                                   profile_text=target_role_text(candidate_profile))
            run_shadow_pass(conn, history)
        except Exception as e:  # noqa: BLE001 — shadow must never crash triage
            log_event("shadow_pass_failed", error=f"{type(e).__name__}: {e}")
    ```
  - Imports: `findajob.config_loader.load_scorer_scopes`, `findajob.profile.target_role_text`, and `learned_adjustment_mode`, `load_history` and `run_shadow_pass` from `findajob.scoring_loop`.
- **`tests/conftest.py`.** Next to the `FINDAJOB_LOCATION_GATE` `delenv` in the autouse `_location_gate_off` fixture, add `monkeypatch.delenv("FINDAJOB_LEARNED_ADJUSTMENT", raising=False)`.

**Steps**
- [ ] Write the tests first, in `tests/test_scoring_loop_pass.py`:
  - **First pass:**
    - an eligible "Grant Writer" at Northwind Analytics (base 8), with three role rejects of "Grant Writer" at other companies, gets −2 and `would_lower`;
    - `relevance_score` stays 8;
    - no `audit_log` or `cost_log` rows are written.
  - **Second pass:** `written == 0`.
  - **Untouched rows:** operator and prefilter rows are not changed.
  - **Race:** a row whose `llm_relevance_score` changed between compute and write is left alone.
  - **Batching:** 250 eligible rows → `written == 250`.
  - **Mode:** unset → shadow; `off` → off; `bogus` → off and logged.
  - **`turned_down_summary`:**
    - `None` for status `below_threshold`;
    - count and up to 3 examples for `would_lower`.
  - **`weekly_summary`:**
    - counts only would-lower rows created in the last 7 days;
    - returns the top reason;
    - returns `None` when there are none.
- [ ] Write the tests first, in `tests/test_triage_shadow_pass.py`. Reuse the `tests/test_triage_prefilter_cost_logging.py` harness:
  - **Harness:**
    - `init_test_db`, the onboarding sentinel, and monkeypatched `orchestrator.BASE`, `DB_PATH`, `PROFILE_PATH`, `iter_configured_adapters`, `fetch_jd` and `find_contacts`;
    - the fake adapter returns one "Software Engineer" that the prefilter rejects;
    - also monkeypatch `findajob.audit.LOG_PATH` to tmp, and `config_loader._REJECT_REASONS_PATH` to a missing tmp path.
  - **Seed:**
    - one eligible "Grant Writer" at Northwind Analytics (`stage='scored'`, `score_status='scored'`, `scored_by='llm'`, `relevance_score=8`, `llm_relevance_score=8`);
    - three `rejected` "Grant Writer" jobs at Riverbend Clinic, Copperline Utilities and Maple Grove Schools, each with a `feedback_log` row for `Skills Mismatch`.
  - **Assertions:**
    - after `main()`, the row has −2 and `relevance_score == 8`, and `shadow_pass_complete` is logged before `pipeline_complete`;
    - with `off`, the columns stay `0` and NULL;
    - with `orchestrator.run_shadow_pass` patched to raise, `main()` completes and both `shadow_pass_failed` and `pipeline_complete` are logged.
- [ ] Run. They fail.
- [ ] Implement it.

**Verification**
- `uv run pytest tests/test_scoring_loop_pass.py tests/test_triage_shadow_pass.py tests/test_triage_prefilter_cost_logging.py tests/test_triage_import_safety.py -q -n 2` → all pass.
- Gates clean.

**Commit:** `feat(triage): run the shadow learning pass at the end of triage (#1337)`

## Task 17: PR 2 documentation (not user-facing)

**Files**
- Modify `docs/architecture.md`, `docs/architecture/board-lifecycle.md`, `docs/architecture/models-and-paths.md` and `docs/architecture/file-map.md`.
- Modify `docs/operations/config-reference.md`, `data/.env.example` and `CHANGELOG.md`.
- Append to the spec.

**Steps**
- [ ] `docs/architecture.md`:
  - **Daily Triage Pipeline:** a step after the SQLite write. `findajob.scoring_loop.run_shadow_pass` records a would-score per eligible job and never changes `relevance_score`.
  - **Data Model:** the three new columns.
  - **Key Design Decisions:** a row "Learning loop runs in shadow first". The hint stays live. Switch-on needs #1331's results, a review of the shadow evidence and the operator's decision. The user sees only plain sentences, never scores.
- [ ] `docs/architecture/board-lifecycle.md` § Reject reasons: `scorer_scope` (role, company, none), with unmapped labels failing closed to `none`.
- [ ] `docs/architecture/models-and-paths.md`: the scorer prompt still carries the rejection-history hint, unchanged. The shadow loop is code, not prompt.
- [ ] `docs/architecture/file-map.md`: an entry for `src/findajob/scoring_loop.py`.
- [ ] Document `FINDAJOB_LEARNED_ADJUSTMENT` (`shadow` by default, or `off`; any other value is off and logged):
  - `docs/operations/config-reference.md`: in the env block, next to `FINDAJOB_LOCATION_GATE`.
  - `data/.env.example`: a commented block in the location-gate style.
- [ ] `CHANGELOG.md`: extend Task 10's entry with the env var (default `shadow`, nothing to set) and the optional `scorer_scope` key.
- [ ] Spec, under `## Decisions made during implementation`, add:
  - **(c)** The evidence JSON gains `key_digest`, which the write-on-change test compares.
  - **(d)** The job-page sentence appears only on rows with frozen evidence, because eligible rows have no prep folder. Live results reach the user only through the weekly sentence.
  - **(e)** All user-visible copy is one task, the last in PR 2.
  - **(f)** "New jobs this week" in the weekly sentence means eligible `would_lower` rows created in the last 7 days.
  - **(g)** The two sentences keep the job counts that §3.8 gives. The no-numbers rule is enforced as: no signed numbers, no scores, no decimals, and none of the words shadow, would-score, loop, evidence or scope.

**Verification**
- `uv run pytest tests/test_web_docs.py tests/test_env_file.py -q -n 2` → all pass.

**Commit:** `docs: shadow loop, scorer_scope and FINDAJOB_LEARNED_ADJUSTMENT (#1337)`

## Task 18: All user-visible copy (last in PR 2; spec §3.8 as revised)

Everything the user sees lives in this one task, so it can be replaced without touching Tasks 10–17. No board change, no job-row change, no filter-proposals panel change and no daily-stats change.

**The copy rules.** No user-facing text shows a score, delta, share, similarity or corpus size.

- **Banned in copy:**
  - signed numbers (regex `(?<![\w])[+\-−]\d`);
  - decimals (`\d\.\d`) and `/10`;
  - the words `shadow`, `would-score`, `would score`, `loop`, `evidence` and `scope` (case-insensitive).
- **Allowed:** the plain job counts in the two sentences below, as spec §3.8 gives them.
- **Testing.** Wrap each new copy block in marker comments, for example `<!-- learned-note -->` … `<!-- /learned-note -->`. Test the slice between the markers with any `class="..."` attributes removed, because shared templates use `shadow-sm` CSS classes.

**Files**
- **Weekly sentence:** `src/findajob/notifications/feedback_review.py`.
- **Job page:** `src/findajob/web/routes/materials.py` (`folder_view`), `templates/materials/folder.html`, and a new `templates/materials/_learned_note.html`.
- **Settings:** `src/findajob/web/routes/settings_reject_reasons.py` and `templates/settings/reject_reasons.html`.
- **Docs:** `docs/architecture/web-frontend.md` and `docs/operations/README.md` (§ `feedback-review`).
- **Tests:** `tests/test_notify_dejargon.py`, `tests/test_settings_reject_reasons.py`, and a new `tests/test_materials_learned_note.py`.

**Steps**
- [ ] Write the tests first.
  - **Weekly sentence** (`tests/test_notify_dejargon.py`):
    - Extend the `fixtured_db` `jobs` DDL with `score_status`, `scored_by`, `llm_relevance_score`, `shadow_adjustment` and `shadow_evidence`, and add an `audit_log` table.
    - `test_feedback_review_adds_learning_sentence`: seed one eligible row created today with `would_lower` evidence whose reject neighbours have reason `Skills Mismatch`, plus the existing 15 feedback rows. The body contains `findajob is learning from the jobs you turn down.`, `"Skills Mismatch"` and `It isn't acting on this yet.`. It passes `_assert_no_jargon` and the copy rules.
    - With no `would_lower` rows the sentence is absent.
    - With `FINDAJOB_LEARNED_ADJUSTMENT=off` it is absent.
    - The existing `test_feedback_review_is_branded_and_plain_english` still passes.
  - **Job page** (`tests/test_materials_learned_note.py`): copy the `folder_client` pattern from `tests/test_materials_briefing_gate.py`. Use a `materials_drafted` row with a folder and `would_lower` evidence with `role.n = 3`, `company.n = 0`, and four reject neighbours (Grant Writer at Riverbend Clinic, Copperline Utilities, Maple Grove Schools and Northwind Analytics).
    - The page shows `Similar to 3 jobs you turned down.` and a `<details>` "Why?" listing exactly three of them as title and company.
    - The copy rules hold.
    - The note is absent for `below_threshold`, for NULL evidence, and with `FINDAJOB_LEARNED_ADJUSTMENT=off`.
  - **Settings** (`tests/test_settings_reject_reasons.py`):
    - GET contains `what are you saying no to?` and the option labels `The kind of job`, `The company` and `Just this posting`.
    - The `initial-rows` JSON carries `"answer": "role"` for `Skills Mismatch` and `"answer": ""` for a custom label.
    - An unanswered custom reason shows `Answer this so findajob knows what to learn from it.` inside the markers; `Skills Mismatch` and every other pre-answered reason do not. The word `ignores` appears nowhere in the response.
    - POST with `answer_0=company` writes `scorer_scope` to the YAML; a blank `answer_i` writes no entry.
    - The copy rules hold for the question block, and `scope` appears nowhere in the response.
- [ ] Run. They fail.
- [ ] **Weekly sentence.** In `cmd_feedback_review`, after the body is built and before the filter-proposals refresh, add:
  - when `learned_adjustment_mode() == "shadow"`, open `db_connect()` and call `weekly_summary(conn, now=datetime.now(UTC))`;
  - if it returns a summary, append `\n` followed by:
    > `findajob is learning from the jobs you turn down. This week it would have ranked {_p(count, 'new job')} lower because {'it looks' if count == 1 else 'they look'} like ones you passed on for "{top_reason}". It isn't acting on this yet.`
  - Wrap only this step in `try/except sqlite3.Error as e:`, logging `learning_summary_unavailable`, following the existing `filter_proposal_refresh_failed` pattern. A database without the columns must not stop the push.
  - The sentence goes out only when the push itself fires (10 or more `feedback_log` rows).
- [ ] **Job page.**
  - Extend `folder_view`'s row SELECT with `shadow_evidence`.
  - Add context `learned = turned_down_summary(read_evidence(row["shadow_evidence"])) if row is not None and learned_adjustment_mode() == "shadow" else None`.
  - `_learned_note.html` renders, inside markers: `Similar to {{ learned.count }} job{{ '' if learned.count == 1 else 's' }} you turned down.`, then `<details><summary>Why?</summary><ul>` with `{{ title }} at {{ company }}` per example.
  - Include the partial in `folder.html` near the page header.
- [ ] **Settings.**
  - Each row gains `answer`: the explicit entry, else the shipped default, else `""`.
  - In Alpine, `addRow` adds `answer: ''`.
  - Per row, a radio group named `'answer_' + i` with values `role`, `company` and `none`, labelled `The kind of job`, `The company` and `Just this posting`. No option is checked when `answer` is `''`.
  - The question text is `When you pick "<reason>", what are you saying no to?`, bound with `x-text`.
  - Under each reason that has no answer (and only there), show one line: `Answer this so findajob knows what to learn from it.` A pre-answered reason (every shipped default, and any reason with an explicit answer) never shows it. The copy never says findajob "ignores" a reason: today's prompt hint still reads every reason.
  - The POST handler reads `answer_{i}`, keeps only the values `role`, `company` and `none`, and passes them as `scorer_scope` to `save_reject_reasons`.
  - No field name, label or text uses the word "scope".
- [ ] **Docs.**
  - `docs/architecture/web-frontend.md`: the job-page sentence with its "Why?" list, and the settings question.
  - `docs/operations/README.md` § `feedback-review`: the weekly sentence and when it is sent.

**Verification**
- `uv run pytest tests/test_notify_dejargon.py tests/test_materials_learned_note.py tests/test_materials_briefing_gate.py tests/test_settings_reject_reasons.py tests/test_feedback_review_generates_proposals.py tests/test_web_htmx_guard.py tests/test_web_rendered_html_safety.py tests/test_web_docs.py -q -n 2` → all pass.
- Gates clean.

**Commit:** `feat(web): plain-language notes on what findajob is learning from your passes (#1337)`

**PR 2 boundary.** Run the PR 2 Verification gate, then open PR 2 with the `migration-required` label.

---

## Documentation Impact

| Surface | Change | Task |
|---|---|---|
| `docs/architecture/board-lifecycle.md` | Reason-change helper and `feedback_log` sync; `scored_by='operator'` on promote, un-reject, reactivate and refresh | 8 |
| `docs/architecture.md` (`scored_by` line) | Gains `operator` | 8 |
| `docs/architecture/scripts.md` | `rescore_all --include-operator`; a new `backfill_scored_by.py` section | 8 |
| `AGENTS.md` § Synthetic Jobs Convention | The enforcement line becomes true as written | 8 |
| `CHANGELOG.md` `### Fixed` | PR 1 entry, with "editing a reject reason now updates what the scorer sees"; the null-retry line | 8, 9 |
| `docs/architecture.md` | Daily Triage, Data Model and Key Design Decisions | 17 |
| `docs/architecture/board-lifecycle.md` § Reject reasons | `scorer_scope` | 17 |
| `docs/architecture/models-and-paths.md` | The hint is unchanged | 17 |
| `docs/architecture/file-map.md` | `scoring_loop.py` | 17 |
| `docs/operations/config-reference.md`, `data/.env.example` | `FINDAJOB_LEARNED_ADJUSTMENT` | 17 |
| `config/reject_reasons.yaml.example` | `scorer_scope` | 12 |
| `CHANGELOG.md` `### Migration required` | 0018, image-swap rollback, the `scorer_scope` loss on an older image, the env var and the key | 10, 17 |
| `docs/architecture/web-frontend.md` | Job-page sentence and the settings question | 18 |
| `docs/operations/README.md` § `feedback-review` | The weekly sentence (§9's "notifications reference") | 18 |
| Spec | `## Decisions made during implementation`, items a–g | 8, 17 |
| In-code docstrings | `write_score`, `format_feedback_block`, the operator helpers, `change_reject_reason`, `scoring_loop` | 1, 4–6, 11, 13–16 |

`README.md` and `docs/getting-started/*` are not touched.

## Verification gate

**PR 1:**
- [ ] `uv run pytest tests/ -q -n 2` — **the full suite; run it only when a full run is allowed**. Expect all to pass.
- [ ] The three gates are clean.
- [ ] `git diff origin/main -- src/findajob/triage/null_score_retry.py`: only the UPDATE block and the import change.
- [ ] `git diff origin/main --stat -- src/findajob/migrations/` is empty, so PR 1 carries no label.

**PR 2:**
- [ ] `uv run pytest tests/ -q -n 2` — **the full suite; run it only when a full run is allowed**. Expect all to pass.
- [ ] The three gates are clean.
- [ ] The snapshot diff is limited to `jobs`, and the 0018 hash is pinned.
- [ ] `scoring_loop.py` writes no `relevance_score`, makes no `complete(` call, makes no `log_call` and inserts no `audit_log` row (check with `grep`).
- [ ] `git diff origin/main -- src/findajob/web/templates/board/ src/findajob/notifications/daily_stats.py` is empty: no board, panel or daily-stats change.
- [ ] **Manual:** render `/settings/reject-reasons/`, and a foldered job with `would_lower` evidence, in a local `uvicorn` against a scratch `JSP_BASE`. Read the copy aloud: no numbers other than plain job counts, and no technical words.

## Self-review checklist

**Spec coverage, §7.1 (PR 1):**

| Spec item | Task |
|---|---|
| `handle_rejection` reads its own row | 2 |
| `analyze_feedback` INNER JOIN | 3 |
| `change_reject_reason` helper | 4 |
| `write_score` | 6, 9 |
| Operator `scored_by` | 5 |
| `rescore_all` and backfill guards | 7 |
| `format_feedback_block` and its log | 1 |
| The live effect and its CHANGELOG entry | 4, 8 |
| Docs | 8 |

**Spec coverage, §7.2 (PR 2):**

| Spec item | Task |
|---|---|
| Migration 0018 | 10 |
| `scoring_loop` | 13–16 |
| `scorer_scope` key | 12 |
| Settings question | 18 |
| `FINDAJOB_LEARNED_ADJUSTMENT` | 16 (the `off` row hides both sentences: 18) |
| `write_score` columns | 11 |
| Triage-end pass | 16 |
| §3.8 visibility: the weekly sentence, the job-page sentence and "Why?", the settings question, the events | 18; events in 16 |
| Docs | 17, 18 |

**§10 resolutions:**

| Finding | Task |
|---|---|
| C1 | 14 |
| C2 | 15, 5 |
| I1, I2 | 16 |
| I3 | Deferred; untouched |
| I4 | 13, 14 |
| I5 | 15 |
| I6 | 2, 3, 15 |
| I7 | 7, 10, 15 |
| I8 | 12, 16, 18 |
| I9 seam | 1 |
| Clamp | 14 |
| Flapping | 16 |
| Tier 1 floor | Recorded only |
| `scored_by` docs | 8 |
| `Kind.SCORE` | Untouched |
| Re-look: target cap | 13, 14 |
| Re-look: PR 1 live effect | 4, 8 |
| Re-look: call site and crash safety | 16 |
| Re-look: `b >= 9` guard | 14 |
| Re-look: division by zero; both acts | 14 |
| Re-look: company offset | 14 |
| Re-look: WHERE guard | 16 |
| Re-look: `rescore_all` freezing | 15 |
| Re-look: `write_score` boundary | 6 |
| Operator UI ruling (plain language, no numbers) | 18; reading recorded in 17 (g) |

**Placeholder scan:** no `TBD` or `TODO`. The only value filled in during implementation is the 0018 SHA-256, from a named command.

**Contract consistency:**
- `write_score(conn, job_id, scored, *, now=None) -> str` (Tasks 6, 9, 11).
- `change_reject_reason(conn, job, new_reason, *, changed_by="user") -> bool`, imported as `change_reject_reason_action` (4).
- `load_scorer_scopes()` and `unscoped_reject_reasons()` (12; used in 16 and 18).
- `ELIGIBLE_SQL` and `no_operator_stage_clause` (15; used in 16).
- `FeedbackHistory.from_records(...)` and `shadow_adjustment(...)` (14; used in 15 and 16).
- `run_shadow_pass`, `learned_adjustment_mode`, `read_evidence`, `turned_down_summary` and `weekly_summary` (16; used in 18).

**Coordination:** Task 9 is last in PR 1, starts with a rebase, and changes only the score UPDATE in `null_score_retry.py`.

### Critical Files for Implementation
- `src/findajob/scoring.py`
- `src/findajob/scoring_loop.py` (new)
- `src/findajob/actions.py`
- `src/findajob/triage/orchestrator.py`
- `src/findajob/migrations/0018_scorer_shadow_loop.sql` (new)
