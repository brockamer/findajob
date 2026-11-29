# Scorer learning loop, PR 1 (precursor fixes) and PR 2 (shadow loop): implementation plan (#1337)

**Spec:** `docs/superpowers/specs/2026-11-29-1337-scorer-learning-loop.md`. This plan builds §7.1 (PR 1) and §7.2 (PR 2). Implementers do not need to read the spec: every rule, constant and formula a task needs is written into that task.

## Goal + scope

**What is built, and why.** Today the operator's reject reasons reach the scorer only as a prompt hint. No code acts on them, nothing records whether they changed a score, and nothing measures the effect.

- **PR 1** fixes what a learning loop would read and write. Operator-set scores become distinguishable (`scored_by='operator'`). One shared score writer (`findajob.scoring.write_score`) replaces three that disagreed. Synthetic jobs stop leaking into `feedback_log` and `analyze_feedback`. Editing a reject reason now also updates `feedback_log`. The prompt-hint formatter splits into a pure `format_feedback_block`, which #1331's harness needs.
- **PR 2** adds a deterministic code loop in **shadow**. At the end of each triage run it computes, for each eligible scored job, the score it *would* give (`would_score`) and stores that with its evidence. It never changes `relevance_score` or `interview_likelihood`.

**Out of scope:**
- Switch-on (spec §7.3; a future, unnumbered issue): an `on` value, writing `relevance_score`, recompute on web acts, board score markers, the Tier 1 floor decision.
- Outcome evidence and `findajob.outcomes.job_outcomes` (#1338).
- `calibration_bands` and its report (#1339).
- The made-up evaluation harness and its arms (#1331).
- The prompt hint's wording, `_feedback_clusters`, the prefilter, `filter_proposals` danger checks and `Kind.SCORE`. None of these change.

**Known limit of the shadow UI as specified.** `/materials/{fp}` returns 404 when a job has no prep folder. Every job that is still eligible (spec §3.6) has no folder: flagging for prep writes the stage audit row that ends eligibility, and synthetic rows are never eligible. So the materials section only ever shows **frozen** values, the would-score at the moment the operator acted. Task 18 builds §3.8 as written and tests it with a foldered row that carries frozen evidence. Task 17 records the limit in the spec. Live values for eligible rows show only as the counts (daily stats and the filter-proposals panel). The coordinator has said the user-facing parts will be rewritten, so Task 18 is isolated and last.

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
- **Test data is made up and cross-field.** Mix titles such as Grant Writer, Field Service Technician, Special Education Teacher, Data Analyst and Charge Nurse with made-up companies such as Riverbend Clinic, Copperline Utilities, Maple Grove Schools and Northwind Analytics. Never use a real employer, person or place.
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
  - `test_build_feedback_block_equals_format_of_clusters`: point `scoring.DB_PATH` at a `tests.conftest.init_test_db` database with two `feedback_log` rows (each with a matching `jobs` row). Assert `_build_feedback_block() == format_feedback_block(_feedback_clusters(conn))`.
  - `test_build_feedback_block_logs_unavailable`: monkeypatch `findajob.audit.LOG_PATH` to a tmp file, and `scoring.DB_PATH` to a tmp path whose file has no tables (an empty file created by `sqlite3.connect`). Assert the function returns `""` and the log holds one event `feedback_block_unavailable` with an `error` field.
- [ ] Run the tests. They fail with `AttributeError`/`ImportError`: there is no `format_feedback_block` yet.
- [ ] Add `def format_feedback_block(clusters: dict[str, list[str]]) -> str:` holding the body that today follows `if not clusters:` in `_build_feedback_block`, moved byte for byte (an empty dict returns `""`).
- [ ] Reduce `_build_feedback_block` to: open, `_feedback_clusters(conn)`, close, `return format_feedback_block(clusters)`.
- [ ] In its `except Exception as e:`, call `log_event("feedback_block_unavailable", error=f"{type(e).__name__}: {e}")` before `return ""`.
- [ ] Update the `score_job` docstring's `feedback_block` line to name `format_feedback_block`.
- [ ] Do not touch `_feedback_clusters`, the prompt text or `score_job`.

Note: `scripts/rescore_all.py` calls `_build_feedback_block()` at import. When a checkout has no usable `data/pipeline.db`, importing that script now writes one `feedback_block_unavailable` line to the event log. This is expected; do not move the call.

**Verification**
- `uv run pytest tests/test_scoring.py tests/test_feedback_clusters.py tests/test_triage_import_safety.py -q -n 2` → all pass.
- Gates clean.

**Commit:** `refactor(scorer): split format_feedback_block out of the hint builder (#1337)`. Body: the pure formatter gives #1331 a database-free seam. Its output is pinned byte for byte. A read failure now logs `feedback_block_unavailable` and still returns an empty block.

## Task 2: `handle_rejection` reads `synthetic` from its own row

**Files**
- Modify `src/findajob/actions.py`: `handle_rejection`.
- Modify `tests/test_actions.py` and `tests/test_board_actions.py`.

**Steps**
- [ ] Write the tests first:
  - `tests/test_board_actions.py`, class `TestReject`: `test_synthetic_reject_writes_no_feedback_log`. Use the `client` fixture. Insert a row with `_insert_job(conn, fingerprint="fp_spec_teacher", stage="scored", title="[SPEC] Special Education Teacher", company="Maple Grove Schools")`, then `UPDATE jobs SET synthetic=1, source='web_speculative'`. Post `/board/jobs/fp_spec_teacher/reject` with `{"reason": "Skills Mismatch"}`. Assert 200, `_fetch_stage(...) == "rejected"` and `_fetch_feedback(client, "fp_spec_teacher") == []`.
  - `tests/test_actions.py`: `test_handle_rejection_reads_synthetic_from_db_row`. Use the `db` fixture. Insert a job with `insert_job(...)` and set `synthetic=1`. Call `actions.handle_rejection(db, row_without_synthetic, "Skills Mismatch")`, where `row_without_synthetic = db.execute("SELECT id, title, company, stage, relevance_score FROM jobs WHERE id=?", ...)`. Assert no `feedback_log` row.
- [ ] Run. Both fail: a `feedback_log` row is written, because the caller's row lacks `synthetic` and `is_synthetic_job` returns `False`.
- [ ] In `handle_rejection`, extend the existing `SELECT raw_jd_text, prep_folder_path FROM jobs WHERE id=?` to `SELECT raw_jd_text, prep_folder_path, synthetic FROM jobs WHERE id=?`. Guard with `if not (jd is not None and is_synthetic_job(jd)):` so the check runs on the row the helper fetched, not on the caller's `job`.
- [ ] Leave the callers' SELECTs (`board_actions._fetch_rejection_job`, `materials.reject_from_materials`) unchanged.

**Verification**
- `uv run pytest tests/test_actions.py tests/test_board_actions.py -q -n 2 -k "reject or Reject or synthetic"` → all pass, including the existing `test_handle_rejection_skips_feedback_log_for_synthetic`.
- Gates clean.

**Commit:** `fix(board): synthetic rejects never write feedback_log on the web path (#1337)`. Body: both web callers select the row without `synthetic`, and `is_synthetic_job` read a missing key as `False`. The helper now reads the flag from its own row.

## Task 3: `analyze_feedback` reads `feedback_log` INNER JOINed to non-synthetic jobs

**Files**
- Modify `src/findajob/analyze_feedback.py`: the three `feedback_log` queries in `analyze`.
- Modify tests whose `feedback_log` seeds have no `jobs` row, since the INNER JOIN drops them:
  - `tests/test_analyze_feedback.py`
  - `tests/test_filter_proposals_generate.py`
  - `tests/test_filter_proposals_target_role_guard.py`
  - `tests/test_feedback_review_generates_proposals.py`

**Steps**
- [ ] Write the tests first, in `tests/test_analyze_feedback.py`:
  - `test_analyze_excludes_synthetic_feedback`: two feedback rows with matching `jobs` rows, one with `synthetic=1`, both at score 9. Assert `total_feedback == 1` and `false_positives == 1`.
  - `test_analyze_excludes_orphan_feedback`: a feedback row with no `jobs` row. Assert `total_feedback == 0`.
- [ ] Update the existing seeds:
  - `tests/test_analyze_feedback.py`:
    - add `synthetic INTEGER NOT NULL DEFAULT 0` to both hand-rolled `jobs` DDLs (the `conn` fixture and `test_main_notify_calls_ntfy_send_with_feedback_review_kind`);
    - add a `_seed_feedback(conn, job_id, title, company, score, reason, *, synthetic=0)` helper that inserts the `jobs` row (`stage='rejected'`, same score) and the `feedback_log` row;
    - use it everywhere a test inserts `feedback_log` (`test_analyze_with_rejections_returns_documented_shape`, `test_format_report_renders_without_error`, `test_section3_keywords_come_from_loader_not_hardcoded`, `test_section6_fp_word_freq_not_field_locked`, and the `main` test's script).
  - `_seed_rejection` in both filter-proposal test files: also `INSERT INTO jobs (id, fingerprint, url, title, company, source, stage, relevance_score) VALUES (?, ?, 'https://example.test/x', ?, 'Acme', 'test', 'rejected', ?)`, using `id=f"id-{title}"` and `fingerprint=f"fp-{title}"`.
  - `tests/test_feedback_review_generates_proposals.py`: insert the matching `jobs` row (id `t`) in its loop.
- [ ] Run. The new tests fail: synthetic and orphan rows are counted.
- [ ] Change `analyze`:
  - **1. Breakdown:** `SELECT f.reject_reason AS reject_reason, COUNT(*) AS n FROM feedback_log f JOIN jobs j ON j.id = f.job_id WHERE j.synthetic = 0 GROUP BY f.reject_reason ORDER BY n DESC`.
  - **2. False positives:** `LEFT JOIN` becomes `JOIN`, and add `AND j.synthetic = 0`.
  - **Score distribution:** `SELECT f.relevance_score AS relevance_score, COUNT(*) AS n FROM feedback_log f JOIN jobs j ON j.id = f.job_id WHERE j.synthetic = 0 AND f.relevance_score IS NOT NULL GROUP BY f.relevance_score ORDER BY f.relevance_score DESC`.
- [ ] Do not change the `jobs`-only queries.

**Verification**
- `uv run pytest tests/test_analyze_feedback.py tests/test_filter_proposals_generate.py tests/test_filter_proposals_target_role_guard.py tests/test_feedback_review_generates_proposals.py tests/test_routes_filter_proposals.py -q -n 2` → all pass.
- Gates clean.

**Commit:** `fix(feedback): analyze_feedback ignores synthetic and orphan feedback rows (#1337)`. Body: filter-proposal mining read `feedback_log` with no synthetic filter. It now INNER JOINs `jobs` with `synthetic=0`, so an orphan row fails closed.

## Task 4: `findajob.actions.change_reject_reason` keeps `feedback_log` in step

**Files**
- Modify `src/findajob/actions.py`: new helper.
- Modify `src/findajob/web/routes/board_actions.py`: the `change_reject_reason` route.
- Modify `tests/test_actions.py` and `tests/test_board_actions.py` (`TestChangeRejectReason`).

**Steps**
- [ ] Write the tests first:
  - `TestChangeRejectReason.test_feedback_log_follows_reason_edit`: `_seed_user_rejected_job(client, "fp_user_rej")` seeds feedback reason `Wrong domain`. Post `change-reject-reason` with `Skills Mismatch`. Assert `_fetch_feedback(client, "fp_user_rej") == [("Skills Mismatch", "Senior Ops")]`.
  - `TestChangeRejectReason.test_reason_edit_without_feedback_row_succeeds`: `with_feedback=False`. Expect 200; `jobs.reject_reason` is updated.
  - `tests/test_actions.py`, `TestChangeRejectReasonHelper`:
    - jobs, feedback_log and audit (`changed_by='user'`) are written in one commit;
    - it returns `True` on change and `False` when the reason is unchanged, writing no audit row.
- [ ] Run. They fail: the route never touches `feedback_log`, and `actions.change_reject_reason` does not exist.
- [ ] Add the helper to `actions.py`:
  ```python
  def change_reject_reason(conn: sqlite3.Connection, job: Any, new_reason: str, *, changed_by: str = "user") -> bool:
  ```
  It reads `old = job["reject_reason"] or ""` and returns `False` when `new_reason == old`. Otherwise it runs:
  - `UPDATE jobs SET reject_reason=?, updated_at=datetime('now') WHERE id=?`
  - `UPDATE feedback_log SET reject_reason=? WHERE job_id=?`
  - `write_audit(conn, job["id"], "reject_reason", old, new_reason, changed_by=changed_by, commit=False)`
  - `conn.commit()`, then `return True`.
- [ ] Route. The route function is already named `change_reject_reason`, so import the helper **with an alias** to avoid shadowing: add `change_reject_reason as change_reject_reason_action,` to the `from findajob.actions import (...)` list. The route keeps its 404, 409 and blank-to-`Other` rules, then calls `change_reject_reason_action(db, row, new_reason)` in place of the inline UPDATE, `write_audit` and commit.
- [ ] Update the route docstring: it no longer says "no feedback_log touch".
- [ ] Leave `change_not_selected_reason` alone (it has no `feedback_log`).

**Verification**
- `uv run pytest tests/test_board_actions.py tests/test_actions.py -q -n 2 -k "ChangeRejectReason or change_reject"` → all pass, including the existing idempotency and `changed_by` tests.
- Gates clean.

**Commit:** `fix(board): editing a reject reason updates feedback_log too (#1337)`. Body: the inline route updated only `jobs.reject_reason`, so the scorer hint kept the old reason. The edit is now an actions helper that writes both tables and the audit row in one transaction. Rows that are already stale are not backfilled.

## Task 5: Operator-set scores carry `scored_by='operator'`

**Files**
- Modify `src/findajob/actions.py`: `promote_to_scored`, `un_reject_job`, `reactivate_from_ingest`, `refresh_active_job`.
- Modify `tests/test_board_actions.py`, `tests/test_actions_resurface.py` and `tests/test_web_ingest.py`.
- Modify `tests/test_ingest.py` (schema only).

**Steps**
- [ ] Add `scored_by TEXT DEFAULT ''` to the hand-rolled `jobs` DDL in `tests/test_actions_resurface.py` (`SCHEMA`), `tests/test_ingest.py` and `tests/test_web_ingest.py` (`SCHEMA`). Without it, these tests break with `no such column: scored_by`.
- [ ] Write the tests first:
  - `TestPromote.test_promote_sets_scored_by_operator` (route `/board/jobs/fp_manual/promote`).
  - `TestUnReject.test_un_reject_sets_scored_by_operator` (route, via `_seed_user_rejected_job`).
  - `tests/test_actions_resurface.py`:
    - `TestReactivateFromIngest.test_sets_scored_by_operator`;
    - `TestRefreshActiveJob.test_sets_scored_by_operator_even_without_score_change`: score 9, stage `scored`, starting `scored_by='llm'`; afterwards it is `'operator'`.
  - `tests/test_web_ingest.py`: `test_duplicate_low_scored_marks_operator` (route `/ingest/manual`, existing `_insert_existing_job(stage="scored", score=3)`).
- [ ] Run. They fail: `scored_by` stays `''` or `'llm'`.
- [ ] Implement:
  - `promote_to_scored`: add `scored_by='operator'` to its UPDATE.
  - `un_reject_job` and `reactivate_from_ingest`: append `"scored_by='operator'"` to `set_parts`.
  - `refresh_active_job`: append `"scored_by='operator'"` to `set_parts` **unconditionally**, on every call, not only when the score rises.
- [ ] Add a docstring sentence to each: the operator's act makes the score operator-set, so `rescore_all` and the shadow loop leave the row alone.

**Verification**
- `uv run pytest tests/test_actions.py tests/test_actions_resurface.py tests/test_board_actions.py tests/test_ingest.py tests/test_web_ingest.py -q -n 2` → all pass.
- Gates clean.

**Commit:** `fix(board): promote, un-reject, reactivate and refresh mark the score operator-set (#1337)`. Body: these paths set a score but left `scored_by='llm'`, so later re-scoring treated an operator decision as model output.

## Task 6: One shared score writer, `findajob.scoring.write_score`, used by the orchestrator and `rescore_all`

**Files**
- Modify `src/findajob/scoring.py`: new `write_score`.
- Modify `src/findajob/triage/orchestrator.py`: the Phase 2 scoring UPDATE.
- Modify `scripts/rescore_all.py`: its scoring UPDATE.
- Modify `tests/test_scoring.py` and `tests/test_triage_persists_phase1_columns.py`.

**Steps**
- [ ] Write the tests first, in `tests/test_scoring.py` (a `init_test_db` database, one `enriched` job):
  - `test_write_score_llm_row`: `scored` has `score_status='scored'`, `scored_by='llm'`, `company_tier='tier_1'`. Assert it returns `"scored"` and the row has `stage='scored'`, `status='active'`, the score fields, `scored_by='llm'` and `company_tier='tier_1'`; `stage_updated` and `updated_at` are set.
  - `test_write_score_manual_review_row`: returns `"manual_review"`, with `status='manual_review'` and `relevance_score` NULL.
  - `test_write_score_does_not_commit`: after the call, `conn.rollback()` leaves the row unchanged.
  - `test_write_score_writes_no_audit`: the `audit_log` count is unchanged.
- [ ] Rewrite `tests/test_triage_persists_phase1_columns.py`. It greps the orchestrator source for the UPDATE text, which is moving. The new version:
  - asserts `"write_score(" in` the orchestrator source;
  - asserts that `inspect.getsource(findajob.scoring.write_score)` contains `scored_by=?` and `company_tier=?`.
- [ ] Run. They fail: `write_score` does not exist.
- [ ] Implement:
  ```python
  def write_score(conn: sqlite3.Connection, job_id: str, scored: Mapping[str, object], *, now: str | None = None) -> str:
  ```
  - **Owns only the UPDATE.** It must not commit, write `audit_log` or call `log_call`.
  - **Derives** `stage = "manual_review" if scored.get("score_status") == "manual_review" else "scored"` and `status = "manual_review" if stage == "manual_review" else "active"`, with `now = now or datetime.now(UTC).isoformat()`.
  - **Runs** the UPDATE the orchestrator runs today: `relevance_score, interview_likelihood, strengths_alignment, industry_sector, comp_estimate, ai_notes, score_status, score_flag_reason, remote_status, scored_by, company_tier, stage, stage_updated, status, updated_at`, with the same `.get` defaults (`""`, `"manual_review"`, `"Unknown"`, `"unknown"`).
  - **Returns** `stage`, so callers can write their own audit row.
  - Import `Mapping` from `collections.abc`, and `UTC, datetime` from `datetime`.
- [ ] Orchestrator, Phase 2 loop: replace the `now`/`stage`/`status` lines and the `conn.execute("""UPDATE jobs SET ...` call with `stage = write_score(conn, job_id, scored)`. Keep the following `conn.commit()`, `write_audit(conn, job_id, "stage", "enriched", stage)`, the `log_call` block and `print` unchanged. Add `write_score` to the `from findajob.scoring import ...` line.
- [ ] `rescore_all.main`: replace its `now`/`new_stage`/`new_status`/UPDATE with `new_stage = write_score(conn, job_id, scored)`. Keep its `conn.commit()`, `if old_stage != new_stage: write_audit(...)`, `log_call` and counters.
- [ ] Do **not** touch `src/findajob/triage/null_score_retry.py` here (Task 9).

**Verification**
- `uv run pytest tests/test_scoring.py tests/test_triage_persists_phase1_columns.py tests/test_rescore_all_writes.py tests/test_rescore_all_cost_logging.py tests/test_triage_prefilter_cost_logging.py tests/test_triage_import_safety.py -q -n 2` → all pass.
- Gates clean.

**Commit:** `refactor(scorer): one write_score for every scorer result (#1337)`. Body: the orchestrator and `rescore_all` each carried a copy of the score UPDATE. `write_score` owns only the UPDATE and returns the stage. Callers keep their commit, audit and cost lines.

## Task 7: `rescore_all` skips operator rows; `backfill_scored_by` leaves them alone

**Files**
- Modify `scripts/rescore_all.py`: argparse and the row query.
- Modify `scripts/backfill_scored_by.py`: `main`.
- Modify `tests/test_rescore_all_writes.py` and `tests/test_backfill_phase1.py`.

**Steps**
- [ ] Write the tests first:
  - `tests/test_rescore_all_writes.py`:
    - `test_rescore_skips_operator_rows`: seed an `operator` row (score 8) and an `llm` row. `score_job` is patched to return score 2. Assert the operator row keeps 8 and the llm row becomes 2.
    - `test_rescore_include_operator_rescores_them`: with `sys.argv = ["rescore_all.py", "--include-operator"]`, both rows become 2.
  - `tests/test_backfill_phase1.py`: extend `seeded_db` with row `j4` (`scored_by='operator'`, made-up title "Charge Nurse", company "Riverbend Clinic"). `test_backfill_scored_by` asserts `rows["j4"] == "operator"`.
- [ ] Run. They fail: the operator row is rescored and overwritten.
- [ ] `rescore_all`:
  - add `parser.add_argument("--include-operator", action="store_true", help="Also rescore jobs whose score the operator set (scored_by='operator')")`;
  - append `" AND COALESCE(scored_by, '') != 'operator'"` to `query` unless `args.include_operator`;
  - add `--include-operator` to the module docstring's usage lines.
- [ ] `backfill_scored_by.main`: change the SELECT to `SELECT id, score_flag_reason, ai_notes FROM jobs WHERE COALESCE(scored_by, '') != 'operator'`. Add a docstring line saying so.

**Verification**
- `uv run pytest tests/test_rescore_all_writes.py tests/test_rescore_all_cost_logging.py tests/test_backfill_phase1.py -q -n 2` → all pass.
- Gates clean.

**Commit:** `fix(scripts): rescore_all and backfill_scored_by keep operator-set scores (#1337)`. Body: a manual rescore overwrote scores the operator set. It now skips them unless `--include-operator`; a deliberate behaviour change to a manual script.

## Task 8: PR 1 documentation

**Files**
- Modify `docs/architecture/board-lifecycle.md`, `docs/architecture.md`, `docs/architecture/scripts.md`, `AGENTS.md` and `CHANGELOG.md`.
- Append to the spec.

**Steps**
- [ ] `docs/architecture/board-lifecycle.md`:
  - The Routes row "Change reject reason" says it calls `findajob.actions.change_reject_reason`, which also updates `feedback_log.reject_reason`.
  - § Reject reasons gains a sentence: promote, un-reject, reactivate-from-ingest and refresh (every call) set `scored_by='operator'`.
- [ ] `docs/architecture.md`, Data Model `scored_by` line: `-- scorer provenance: llm | prefilter_* | operator (score set by an operator act)`.
- [ ] `docs/architecture/scripts.md`:
  - `### rescore_all.py`: add `--include-operator` to the flags and explain the skip. Scores the operator set before this release still carry `llm` and are not protected.
  - Add a `### backfill_scored_by.py` section: run manually, heuristic classification, leaves `operator` rows alone.
- [ ] `AGENTS.md` § Synthetic Jobs Convention: in the enforcement list, say that `handle_rejection` reads `synthetic` from its own database row and `analyze_feedback` reads `feedback_log` INNER JOINed to non-synthetic jobs.
- [ ] `CHANGELOG.md` `## [Unreleased]` → `### Fixed`: one bullet `**Reject-reason edits, synthetic jobs and operator-set scores now reach the scorer correctly** (#1337).` covering:
  - "editing a reject reason now updates what the scorer sees". **Use this exact phrase.** Then: the prompt hint's inputs follow the edit, an edited reject can move between hint buckets so later scores can change, and rows already stale are not backfilled.
  - Synthetic rejects from the board and materials pages no longer write `feedback_log`, and filter-proposal mining ignores synthetic and orphan rows.
  - Promote, un-reject, reactivate and refresh mark the score operator-set. `scripts/rescore_all.py` now skips those rows unless `--include-operator` (a behaviour change). `scripts/backfill_scored_by.py` leaves them alone.
  - "No migration is required: no schema, config, crontab, mount or compose change."
- [ ] Spec: append `## Decisions made during implementation` with:
  - (a) `write_score(conn, job_id, scored, *, now=None) -> str` returns the stage;
  - (b) the helper is `change_reject_reason(conn, job, new_reason, *, changed_by="user") -> bool`, imported into the route as `change_reject_reason_action`.

**Verification**
- `uv run pytest tests/test_web_docs.py -q -n 2` → all pass.
- `grep -n "editing a reject reason now updates what the scorer sees" CHANGELOG.md` → one hit.

**Commit:** `docs: reason-edit sync, operator scores and script guards (#1337)`

## Task 9: `null_score_retry` uses `write_score` (last in PR 1; coordination constraint)

> **Rebase onto main first**, then re-read `src/findajob/triage/null_score_retry.py` and `tests/test_triage_null_retry.py` in full. Another PR (#1169) has changed both and has merged. The function now has `scored, latency_ms, completion = score_job(` and a guarded `try: log_call(...); conn.commit()` / `except Exception as e:` block. **Replace only the score-writing UPDATE.** Never touch the `score_job` call, the cost `try/except` block, `conn.commit()`, `write_audit` or `rescored += 1`.

**Files**
- Modify `src/findajob/triage/null_score_retry.py`.
- Modify `tests/test_triage_null_retry.py`.
- Modify `CHANGELOG.md`.

**Steps**
- [ ] `git fetch && git rebase origin/main`, then re-read both files.
- [ ] In `tests/test_triage_null_retry.py` `MINIMAL_SCHEMA`, add `scored_by TEXT DEFAULT ''` and `company_tier TEXT DEFAULT 'unknown'` to the `jobs` table. Place them after the `remote_status` column line.
- [ ] Write the test first: `test_retry_writes_tier_scored_by_and_status`. Patch `score_job` to return `{**GOOD_SCORE, "scored_by": "llm", "company_tier": "tier_1"}`. Assert the row has `scored_by='llm'`, `company_tier='tier_1'` and `status='active'`.
- [ ] Run. It fails: the retry UPDATE writes none of the three.
- [ ] Replace the block from `now = datetime.now(UTC).isoformat()` through the end of the `conn.execute("""UPDATE jobs SET ...""", (...))` call with `stage = write_score(conn, job_id, scored)`. The following `conn.commit()` and `write_audit(conn, job_id, "stage", "manual_review", stage)` stay.
- [ ] Add `write_score` to `from findajob.scoring import score_job`. Remove `datetime`/`UTC` only if nothing else in the module still uses them; `cutoff` does use them, so keep them.
- [ ] Add to the Task 8 CHANGELOG bullet: a null-score retry now also writes `scored_by`, `company_tier` and `status`, so a retried row shows the retry's tier. No reader uses `jobs.status`.

**Verification**
- `uv run pytest tests/test_triage_null_retry.py -q -n 2` → all pass, including the cost-log tests from #1169.
- `git diff origin/main -- src/findajob/triage/null_score_retry.py`: only the UPDATE block and the import line change.
- Gates clean.

**Commit:** `refactor(triage): null-score retry writes through write_score (#1337)`

**PR 1 boundary.** Run the Verification gate (PR 1). Open PR 1 with no label. PR 2 starts only after PR 1 is merged.

---

# PR 2: shadow loop (`migration-required`)

Start: `git fetch && git checkout -b feature/1337-scorer-shadow-loop origin/main`, after PR 1 has merged. Confirm `findajob.scoring.write_score` exists.

## Task 10: Migration `0018_scorer_shadow_loop.sql`

**Files**
- Create `src/findajob/migrations/0018_scorer_shadow_loop.sql`.
- Modify `tests/fixtures/schema_baseline_fresh.json` (regenerated), `tests/test_migrations_append_only.py`, `tests/test_migrations_canonical_shape.py` and `tests/test_init_db_schema.py`.
- Modify `CHANGELOG.md`.

**Steps**
- [ ] Write the test first: `tests/test_init_db_schema.py::test_jobs_has_shadow_columns`, using the existing `fresh_db` fixture. Assert `llm_relevance_score`, `shadow_adjustment` and `shadow_evidence` are in `PRAGMA table_info(jobs)`, and that `shadow_adjustment` defaults to `0`.
- [ ] Run. It fails.
- [ ] Create the file. Header comments go outside the statements and say:
  - additive (#1337), no backfill;
  - rows scored before the upgrade keep `llm_relevance_score` NULL and never get a shadow result;
  - any later rebuild of `jobs` must carry these three columns;
  - no BEGIN, COMMIT or PRAGMA.

  Body:
  ```sql
  ALTER TABLE jobs ADD COLUMN llm_relevance_score INTEGER;
  ALTER TABLE jobs ADD COLUMN shadow_adjustment INTEGER NOT NULL DEFAULT 0;
  ALTER TABLE jobs ADD COLUMN shadow_evidence TEXT;
  ```
- [ ] `UPDATE_SCHEMA_SNAPSHOT=1 uv run pytest tests/test_schema_baseline_fresh.py`, then `git diff tests/fixtures/schema_baseline_fresh.json`. Only the `jobs` table object may differ.
- [ ] `sha256sum src/findajob/migrations/0018_scorer_shadow_loop.sql`. Add `"0018_scorer_shadow_loop.sql": "<hash>"` to `_PINNED`.
- [ ] `tests/test_migrations_canonical_shape.py`:
  - append `"llm_relevance_score", "shadow_adjustment", "shadow_evidence"` to `_JOBS_COLS`, and update the "canonical 35" docstring to 38;
  - in `test_dry_run_on_a_clean_db_lists_the_jobs_rebuild`, replace `assert pending[-1].version == 17 and pending[-1].skipped` with `assert any(p.version == 17 and p.skipped for p in pending)`.
- [ ] `CHANGELOG.md` `## [Unreleased]` → `### Migration required`: `**Migration 0018 adds three columns to jobs for the scorer's shadow loop** (#1337)`. It covers:
  - the columns are additive and have no backfill;
  - `relevance_score` is untouched;
  - rollback is an image swap (the older image ignores the columns);
  - saving `/settings/reject-reasons/` on an older image drops `scorer_scope` from `config/reject_reasons.yaml`.

  Task 17 extends this entry.

**Verification**
- `uv run pytest tests/test_init_db_schema.py tests/test_schema_baseline_fresh.py tests/test_schema_baseline_legacy.py tests/test_migrations_append_only.py tests/test_migrations_canonical_shape.py tests/test_db_migrate.py -q -n 2` → all pass.
- Gates clean.

**Commit:** `feat(db): migration 0018 adds shadow-loop columns to jobs (#1337)`

## Task 11: `write_score` sets `llm_relevance_score` and resets the shadow columns

**Files**
- Modify `src/findajob/scoring.py`: `write_score`.
- Modify `tests/test_scoring.py` and `tests/test_triage_null_retry.py`.

**Steps**
- [ ] Add `llm_relevance_score INTEGER, shadow_adjustment INTEGER NOT NULL DEFAULT 0, shadow_evidence TEXT` to `MINIMAL_SCHEMA`'s `jobs` table in `tests/test_triage_null_retry.py`. Re-read the file first; describe the edit by the `scored_by`/`company_tier` lines PR 1 added.
- [ ] Write the tests first, in `tests/test_scoring.py`:
  - `test_write_score_sets_llm_relevance_for_llm_rows`: `scored_by='llm'`, score 8 → `llm_relevance_score == 8`.
  - `test_write_score_llm_relevance_null_for_prefilter`: `scored_by='prefilter_stage1'` → NULL.
  - `test_write_score_resets_shadow_columns`: pre-set `shadow_adjustment=-1` and `shadow_evidence='{}'` → after the write, `0` and NULL.
- [ ] Run. They fail.
- [ ] Add to the UPDATE: `llm_relevance_score=?, shadow_adjustment=0, shadow_evidence=NULL`. The rule is `scored.get("relevance_score") if scored.get("scored_by") == "llm" else None`.
- [ ] Docstring: why the reset exists (no row shows a result computed for an older score).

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
- **Scopes** are `("role", "company", "none")`.
- **Shipped defaults** (`_DEFAULT_SCORER_SCOPE: dict[str, str]`):

  | Labels | Scope |
  |---|---|
  | `Not relevant`, `Skills Mismatch`, `Low Fit Score` | `role` |
  | `Company Not a Fit` | `company` |
  | `Geography`, `Compensation`, `Company passed`, `Stale/Closed`, `Already Applied`, `Other` | `none` |

- **Any other label** is treated as `none`.
- **Unscoped** means a label with neither an explicit YAML entry nor a shipped default. The settings banner lists these.
- **`load_reject_reasons()` stays a 2-tuple.** Do not change it: six call sites and several test lambdas unpack it.

**Steps**
- [ ] Write the tests first, in `tests/test_config_loader.py` (monkeypatch `config_loader._REJECT_REASONS_PATH` to a tmp file):
  - a missing file → `load_scorer_scopes()` equals the defaults for the default reasons;
  - YAML `scorer_scope: {"Too Senior": none, "Skills Mismatch": company}` overrides; an unknown label is `none`;
  - a bad value (`scorer_scope: {"Other": sideways}`) → `ConfigError`;
  - a non-mapping `scorer_scope` → `ConfigError`;
  - `unscoped_reject_reasons()` lists a custom label with no entry, but not shipped labels or explicitly mapped ones;
  - `save_reject_reasons(reasons, title_signal, scorer_scope={"Too Senior": "none"})` round-trips;
  - `save_reject_reasons(reasons, title_signal)` (no scope argument) **keeps** existing explicit entries for reasons still present and drops entries for removed reasons;
  - a scope key not in `reasons` → `ConfigError`; the file is unchanged.
- [ ] Run. They fail.
- [ ] Implement:
  - `SCORER_SCOPES: tuple[str, ...]` and `_DEFAULT_SCORER_SCOPE`;
  - `_explicit_scorer_scope() -> dict[str, str]`: reads `scorer_scope` via `_safe_load_yaml(_REJECT_REASONS_PATH, "reject_reasons.yaml")` and validates types and values;
  - `load_scorer_scopes() -> dict[str, str]`: for every label in `load_reject_reasons()[0]`, the explicit value, else the default, else `"none"`;
  - `unscoped_reject_reasons() -> tuple[str, ...]`.
- [ ] Extend `save_reject_reasons(reasons, title_signal_reasons, scorer_scope: Mapping[str, str] | None = None)`:
  - when `None`, use `_explicit_scorer_scope()` restricted to the cleaned reasons;
  - otherwise validate it (values in `SCORER_SCOPES`, keys ⊆ cleaned reasons);
  - when non-empty, write `scorer_scope:` followed by `  {json.dumps(label)}: {scope}` lines in reason order (a JSON string is a valid YAML key).
- [ ] `config/reject_reasons.yaml.example`:
  - document `scorer_scope:` in the SHAPE header and in WHO READS THIS (`findajob.scoring_loop`);
  - add a commented block explaining role/company/none, that an unmapped label means none, and that a level reason (e.g. "Too Senior") should be `none`;
  - add the mapping for the shipped labels.

**Verification**
- `uv run pytest tests/test_config_loader.py tests/test_settings_reject_reasons.py tests/test_reject_reasons_cache_and_chips.py -q -n 2` → all pass.
- Gates clean.

**Commit:** `feat(config): scorer_scope maps each reject reason to role, company or none (#1337)`

## Task 13: `scoring_loop` similarity (pure)

**Files**
- Create `src/findajob/scoring_loop.py`.
- Create `tests/test_scoring_loop_similarity.py`.

**Rules (spec §3.4)**
- **Tokens:** `frozenset` of `re.findall(r"\w+", title.casefold())`. Drop pure-digit tokens and anything in `findajob.analyze_feedback._STOPWORDS`. No field or seniority vocabulary.
- **IDF:** `build_idf(titles) -> tuple[dict[str, float], int]`, with `idf(t) = ln((N + 1) / (df(t) + 1)) + 1`, where N is the number of titles and df counts titles containing t. An unseen token has df 0.
- **Cosine:** over IDF-weighted token sets, `Σ_{shared} idf² / (sqrt(Σ_A idf²) · sqrt(Σ_B idf²))`.
- **Neighbours.** `is_neighbor(a_tokens, b_tokens, idf, theta)` is true only when all of these hold:
  1. every token of the smaller set is in the other (containment);
  2. if the smaller set has one token, the sets are equal;
  3. cosine ≥ θ (0.6).

  Empty sets are never neighbours.
- **Target title:** `is_target_title(tokens, target_lines)`. `target_lines` is a tuple of token sets, one per non-empty line of the target-role text. It is true when `tokens` is non-empty and ⊆ some line's tokens. Containment only: no cosine, no single-token rule.
- **Normalisation:** `normalize_key(s) = " ".join(s.casefold().split())`. `company_matches(a, b)`: both normalised, both non-blank (blank-string guard), equal.
- **Timestamps:** `parse_utc(value: str | None) -> datetime | None`. It accepts `YYYY-MM-DD HH:MM:SS` (naive, read as UTC), ISO with `T`, offset or `Z`. It returns an aware UTC datetime, or `None` when unparseable. It never raises.

**Steps**
- [ ] Write the tests first. Use the 28-title corpus:
  > Data Analyst; Senior Data Analyst; Data Engineer; Analytics Engineer; Business Analyst; Financial Analyst; Technical Program Manager; Technical Product Manager; Program Manager; Product Manager; Project Manager; Operations Manager; Nurse Manager; Charge Nurse; Registered Nurse; Nurse Practitioner; Clinical Educator; Electrician; Master Electrician; Maintenance Technician; Field Service Technician; HVAC Technician; Teacher; Special Education Teacher; School Counselor; Grant Writer; Program Coordinator; Operations Coordinator

  Pin every row with `pytest.approx(x, abs=0.005)` (N = 28). These figures were reproduced from the formula while planning.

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
  - tokenising a non-English title keeps its letters ("Ingénieure Données" → `{"ingénieure", "données"}`);
  - digits are dropped;
  - "Program Manager" is a target title against the line "Program Manager (hardware)";
  - a blank company never matches;
  - `parse_utc` handles the naive, ISO and `Z` forms and returns `None` for `"not a date"`.
- [ ] Run. They fail: no module.
- [ ] Implement exactly the functions named above. Module docstring: shadow-only loop (#1337), domain-neutral similarity.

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

**`ShadowResult`** (frozen) has these fields:
- `base`, `would_score`, `delta` (effective), `status`;
- `role_r`, `role_a`, `share`, `n`, `target_role_cap`;
- `company_c`, `company_n`;
- `neighbors: tuple[Neighbor, ...]` (each `title, company, reason: str | None, kind: "reject" | "advance", age_days: int`);
- `corpus_size`, `key_digest: str`.

Method `evidence(computed_at: datetime) -> dict` returns exactly:

```json
{"v": LOOP_VERSION, "mode": "shadow", "status": ..., "base": ..., "would_score": ..., "delta": ...,
 "role": {"R": ..., "A": ..., "share": ..., "n": ..., "target_role_cap": ...},
 "company": {"C": ..., "n": ...}, "neighbors": [...], "corpus_size": ..., "key_digest": ...,
 "computed_at": iso}
```

Floats are rounded to 3 places.

**Rules (spec §3.5).** `from_records` reads no database and no config. Records whose `at` is `None` are skipped, without raising. Records with `job_id == exclude_job_id` are ignored: a job is never its own evidence.

1. **Keys and decay.** A key is `(normalize_key(title), normalize_key(company))`. `age_days = max(0, (now − at) / 1 day)` and `decay = 0.5 ** (age_days / half_life_days)`.
2. **Role evidence.** Consider rejects whose `scopes.get(reason, "none") == "role"` and all advances whose title tokens are neighbours of J's title tokens. Per key, keep only the **latest** act (reject or advance).
   - `R` = Σ decay over keys whose latest act is a role reject; `n` = the number of those keys.
   - `A` = Σ decay over keys whose latest act is an advance.
   - `share = R / (R + k·A)`, or `0` when the denominator is 0.
3. **Role delta.**
   - −2 when `n >= 3 and share >= 0.85 and R >= 2.5`;
   - else −1 when `n >= 2 and share >= 0.75 and R >= 1.2`;
   - else 0.
4. **Target-role cap.** When J is a target title, `role_delta = max(role_delta, −1)`, and `role_delta = 0` when `A > 0`. `target_role_cap` records whether J is a target title.
5. **Company evidence.** Consider rejects with scope `company` and advances, both where `company_matches(record.company, J.company)`. Per key, keep the latest act.
   - `C = max(0, Σ decay(company-reject keys) − k · Σ decay(advance keys))`; `company_n` = the number of reject keys.
   - The company delta is −2 when `C >= 1.5`, −1 when `C >= 0.75`, else 0.
6. **Total and would-score.**
   - `total = max(−max_total_drop, role_delta + company_delta)`.
   - `would = max(b + total, min(b, floor_score))`.
   - If `b >= high_base`: `would = max(would, high_floor)`.
   - `delta = would − b`, so `would_score == base + delta` always.
7. **Status.**
   - `no_history`: no role-scope or company-scope reject records remain after exclusion;
   - else `no_match`: `n == 0`, `A == 0`, `company_n == 0` and no company advances;
   - else `below_threshold`: `delta == 0`;
   - else `would_lower`.
8. **Neighbours and digest.**
   - `neighbors`: every contributing key, rejects and advances mixed (for a reject, `reason` is the reject reason; for an advance, `None`), sorted by `age_days` ascending, first `max_neighbors`.
   - `key_digest`: the first 16 hex characters of the sha256 of `json.dumps(sorted(f"{kind}|{title_key}|{company_key}" for every contributing key))`.

**Steps**
- [ ] Write the tests first. Use `now = datetime(2026, 11, 29, tzinfo=UTC)`, scopes `{"Skills Mismatch": "role", "Company Not a Fit": "company", "Other": "none"}`, base 8 unless stated, and corpus titles that include every title used.
  - `no_history` with no records, and `no_match` with a role reject on an unrelated title.
  - Two role rejects of "Grant Writer" at two companies, age 0, against J "Grant Writer" at a third company: `n=2`, `R=2.0`, delta −1, `would_score` 7.
  - Three such rejects: delta −2.
  - Three rejects plus one advance of the same title: `share = 3/7`, delta 0, `below_threshold`.
  - **Repost:** three rejects of the same title and company count as one key: `n=1`, delta 0.
  - `exclude_job_id` drops J's own reject.
  - A key advanced at day −10 and then rejected at day −1 counts as a reject; reversed, it counts as an advance.
  - **Decay:** one reject at 360 days contributes 0.25.
  - A record with `at=None` is skipped.
  - **Target cap:** target-role text "Grant Writer (federal programs)" turns −2 into −1; adding one advance makes it 0.
  - **Company:** two `Company Not a Fit` rejects at "Copperline Utilities" on different titles → `C=2.0`, company delta −2. Adding one advance at that company → `C=0`.
  - Role −2 plus company −2 is capped at −2.
  - **Floors:** `b=3` with total −2 → `would=2` (delta −1); `b=2` → 2; `b=1` → 1.
  - **`b >= 9` guard:** with `LoopParams(max_total_drop=5)`, `b=9`, role −2 and company −2 → `would_score == 7`.
  - A scope-`none` reason and an unknown label contribute nothing.
  - Results are deterministic (two calls are equal), and `evidence()` has exactly the keys listed above with `v == "reject-v1"`.
- [ ] Run. They fail.
- [ ] Implement it.

**Verification**
- `uv run pytest tests/test_scoring_loop_similarity.py tests/test_scoring_loop_evidence.py -q -n 2` → all pass.
- Gates clean.

**Commit:** `feat(scorer): deterministic shadow would-score from reject evidence (#1337)`

## Task 15: `load_history`, the eligibility predicate, and the `rescore_all` freeze guard

**Files**
- Modify `src/findajob/scoring_loop.py`.
- Modify `scripts/rescore_all.py`.
- Create `tests/test_scoring_loop_history.py`.
- Modify `tests/test_rescore_all_writes.py`.

**Rules**
- **Shared SQL** (string constants built from one function, `no_operator_stage_clause(alias: str) -> str`):
  ```sql
  NOT EXISTS (SELECT 1 FROM audit_log a WHERE a.job_id = {alias}.id AND a.field_changed = 'stage'
              AND a.new_value NOT IN ('discovered', 'enriched', 'scored', 'manual_review'))
  ```
  `ELIGIBLE_SQL` (WHERE body, alias `j`):
  ```sql
  j.stage = 'scored' AND j.score_status = 'scored' AND j.scored_by = 'llm'
  AND j.synthetic = 0 AND (j.dupe_of = '' OR j.dupe_of IS NULL)
  AND j.llm_relevance_score IS NOT NULL AND <no_operator_stage_clause('j')>
  ```
- **`load_history(conn, *, now, scopes, profile_text) -> FeedbackHistory`.** It is the loop's only reader, reads columns by position (row-factory agnostic), never opens `DB_PATH` and never swallows errors. On `sqlite3.Error` it logs `shadow_history_unavailable` (with `error`) and re-raises. Every set is INNER JOINed to `jobs` with `synthetic = 0` and not a dupe:
  - **Rejects:** `feedback_log f JOIN jobs j ON j.id = f.job_id`. The reason is `CASE WHEN j.stage = 'rejected' THEN j.reject_reason ELSE f.reject_reason END`, and `at = parse_utc(f.created_at)`.
  - **Advances:** jobs with an `audit_log` stage row into `prep_in_progress`, `briefing_ready`, `materials_drafted`, `applied`, `interview` or `offer`, or whose current `stage` is one of those. `at` is `parse_utc` of the earliest such `changed_at`, else `parse_utc(j.created_at)`.
  - **Corpus:** every non-synthetic, non-dupe `jobs.title`.
  - Builds via `FeedbackHistory.from_records(..., target_role_text=profile_text, now=now)`.
- **`rescore_all`.** Unless `--include-operator`, also append `AND <no_operator_stage_clause("jobs")>`, so a manual rescore does not clear a frozen shadow value. Update the `--include-operator` help text: "also rescore operator-set or operator-acted jobs".

**Steps**
- [ ] Write the tests first, using an `init_test_db` database:
  - a reject is read with its reason taken from `jobs.reject_reason` when the job is still `rejected`, and from `feedback_log` after a stage change;
  - **invariant:** a synthetic reject and an orphan `feedback_log` row are not read;
  - **invariant:** a synthetic `applied` job never counts as an advance;
  - an advance via an audit row into `prep_in_progress` survives a later reset to `scored` and is dated by the first such row;
  - an advance with no audit row falls back to `created_at`;
  - an unparseable `created_at` gives `at=None` (skipped later, no error);
  - the corpus excludes synthetic and dupe rows, and `corpus_size` matches;
  - a missing `feedback_log` table (dropped in the test) raises `sqlite3.Error` and logs `shadow_history_unavailable`;
  - `ELIGIBLE_SQL` selects a fresh LLM-scored row and excludes rows that are: `scored_by='operator'`, prefilter, synthetic, NULL `llm_relevance_score`, or carry an audit stage row into `rejected` followed by `scored`.
  - `tests/test_rescore_all_writes.py`: `test_rescore_skips_operator_acted_rows`. A row with `scored_by='llm'` and an audit stage row into `prep_in_progress` is not rescored without the flag, and is rescored with it.
- [ ] Run. They fail.
- [ ] Implement it.

**Verification**
- `uv run pytest tests/test_scoring_loop_history.py tests/test_rescore_all_writes.py tests/test_rescore_all_cost_logging.py -q -n 2` → all pass.
- Gates clean.

**Commit:** `feat(scorer): shadow history reader and shared eligibility rule (#1337)`

## Task 16: `run_shadow_pass`, `FINDAJOB_LEARNED_ADJUSTMENT`, counts, and the end-of-triage call

**Files**
- Modify `src/findajob/scoring_loop.py`.
- Modify `src/findajob/triage/orchestrator.py` and `tests/conftest.py`.
- Create `tests/test_scoring_loop_pass.py` and `tests/test_triage_shadow_pass.py`.

**Rules (spec §3.7)**
- **`learned_adjustment_mode() -> str`.** It reads `os.environ.get("FINDAJOB_LEARNED_ADJUSTMENT", "")` on every call, stripped and lower-cased:
  - `""` or `"shadow"` → `"shadow"`;
  - `"off"` → `"off"`;
  - anything else → logs `learned_adjustment_invalid` (`value=`) and returns `"off"`.

  There is no `on` value.
- **`run_shadow_pass(conn, history, *, params=LoopParams()) -> ShadowPassSummary`.** The summary fields are `eligible`, `would_lower`, `would_drop_below_7` and `written`.
  - **Compute first.** Select `j.id, j.title, j.company, j.llm_relevance_score, j.shadow_adjustment, j.shadow_evidence FROM jobs j WHERE <ELIGIBLE_SQL>`. Compute `shadow_adjustment(title, company, llm_relevance_score, history, exclude_job_id=id)` for every row in memory before any write.
  - **Write only changes.** A row changes when its stored evidence is NULL or unparseable, or when the stored `delta`, `status`, `key_digest` or `v` differs. `age_days` and `computed_at` are not compared.
  - **Guarded UPDATE:** `UPDATE jobs SET shadow_adjustment=?, shadow_evidence=? WHERE id=? AND stage='scored' AND scored_by='llm' AND llm_relevance_score=?`. Commit after every 100 rows and once at the end.
  - **No side channels:** no `audit_log`, no `feedback_log`, no LLM call, no `cost_log`. It never touches `relevance_score` or `interview_likelihood`.
  - **Event.** Logs `shadow_pass_complete` with `eligible`, `would_lower`, `would_drop_below_7`, `written`, `loop_version=LOOP_VERSION` and `corpus_size`. `would_drop_below_7` counts rows with base ≥ 7 and `would_score` < 7.
- **`shadow_counts(conn) -> ShadowCounts`** (`eligible`, `would_lower`, `would_drop_below_7`). It counts over `ELIGIBLE_SQL` rows with `shadow_evidence IS NOT NULL`, using `shadow_adjustment < 0` and `llm_relevance_score >= 7 AND llm_relevance_score + shadow_adjustment < 7`.
- **`read_evidence(raw: str | None) -> dict | None`:** `json.loads`, or `None` for NULL or invalid JSON.
- **Orchestrator.** Add `_run_shadow_pass(conn, candidate_profile)` and call it in `main` after the `score_null_manual_review_rows` / `null_score_retry_complete` lines and before `conn.close()`. That point is reached only by runs that reach scoring, not by the zero-fetch or not-onboarded returns.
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
  Imports: `findajob.config_loader.load_scorer_scopes`, `findajob.profile.target_role_text`, and `findajob.scoring_loop.{learned_adjustment_mode, load_history, run_shadow_pass}`.
- **`tests/conftest.py`.** In the autouse `_location_gate_off` fixture (or a new sibling autouse fixture), add `monkeypatch.delenv("FINDAJOB_LEARNED_ADJUSTMENT", raising=False)`, mirroring the `FINDAJOB_LOCATION_GATE` isolation.

**Steps**
- [ ] Write the tests first.

  **`tests/test_scoring_loop_pass.py`**:
  - an eligible "Grant Writer" (base 8, Northwind Analytics) with three role rejects of "Grant Writer" at other companies gets `shadow_adjustment = -2` and status `would_lower`; `relevance_score` stays 8 and no `audit_log` or `cost_log` rows are added;
  - a second pass with nothing changed writes 0 rows (`written == 0`);
  - an operator row and a prefilter row are untouched;
  - if a row's `llm_relevance_score` changes between compute and write (monkeypatch to UPDATE mid-pass, or call the internal write step with a stale base), it is left alone;
  - 250 eligible rows commit in batches (assert `written == 250`);
  - `shadow_counts` matches the summary;
  - mode: unset → shadow, `off` → off, `bogus` → off and logs `learned_adjustment_invalid`.

  **`tests/test_triage_shadow_pass.py`**:
  - Reuse the `tests/test_triage_prefilter_cost_logging.py` harness: `init_test_db`, the onboarding sentinel, monkeypatched `orchestrator.BASE`, `DB_PATH`, `PROFILE_PATH`, `iter_configured_adapters` (a fake adapter returning one prefilter-rejected "Software Engineer"), `fetch_jd` and `find_contacts`.
  - Also monkeypatch `findajob.audit.LOG_PATH` to tmp and `config_loader._REJECT_REASONS_PATH` to a missing tmp path, so the defaults apply.
  - Seed an eligible job (`stage='scored'`, `score_status='scored'`, `scored_by='llm'`, `relevance_score=8`, `llm_relevance_score=8`, title "Grant Writer", company "Northwind Analytics"), plus three `rejected` "Grant Writer" jobs at Riverbend Clinic, Copperline Utilities and Maple Grove Schools, each with a `feedback_log` row, reason `Skills Mismatch`.
  - Then assert:
    - after `orchestrator.main()`, the eligible row has `shadow_adjustment == -2`, `relevance_score == 8`, and the event log holds `shadow_pass_complete` before `pipeline_complete`;
    - with `FINDAJOB_LEARNED_ADJUSTMENT=off`, the shadow columns stay `0` / NULL;
    - with `orchestrator.run_shadow_pass` monkeypatched to raise `RuntimeError`, `main()` completes, and `shadow_pass_failed` and `pipeline_complete` are both logged.
- [ ] Run. They fail.
- [ ] Implement it.

**Verification**
- `uv run pytest tests/test_scoring_loop_pass.py tests/test_triage_shadow_pass.py tests/test_triage_prefilter_cost_logging.py tests/test_triage_import_safety.py -q -n 2` → all pass.
- Gates clean.

**Commit:** `feat(triage): run the shadow learning pass at the end of triage (#1337)`

## Task 17: PR 2 documentation (non-UI)

**Files**
- Modify `docs/architecture.md`, `docs/architecture/board-lifecycle.md`, `docs/architecture/models-and-paths.md` and `docs/architecture/file-map.md`.
- Modify `docs/operations/config-reference.md`, `data/.env.example` and `CHANGELOG.md`.
- Append to the spec.

**Steps**
- [ ] `docs/architecture.md`:
  - **Daily Triage Pipeline:** a box or sentence after the SQLite write. "Shadow pass (`findajob.scoring_loop.run_shadow_pass`): computes a would-score per eligible job; never changes `relevance_score`."
  - **Data Model:** the three new `jobs` columns.
  - **Key Design Decisions:** a row "Learning loop runs in shadow first". It explains: the hint stays live; the code loop records a would-score only; switch-on needs #1331's results, a review of the shadow evidence and the operator's call.
- [ ] `docs/architecture/board-lifecycle.md` § Reject reasons: the `scorer_scope` key (role/company/none), with the fail-closed default for unmapped labels.
- [ ] `docs/architecture/models-and-paths.md`: the `job_scorer` row or the Pipeline plumbing table says the scorer prompt still carries the rejection-history hint, unchanged; the shadow loop is code, not prompt.
- [ ] `docs/architecture/file-map.md`: a line for `src/findajob/scoring_loop.py`, next to the `scoring.py` line.
- [ ] `docs/operations/config-reference.md`: a `FINDAJOB_LEARNED_ADJUSTMENT` line in the env block next to `FINDAJOB_LOCATION_GATE` (`shadow` default, `off`; anything else = off and logged). `data/.env.example` gets a commented `# FINDAJOB_LEARNED_ADJUSTMENT=off` block in the same style as the location-gate block.
- [ ] `CHANGELOG.md`: extend Task 10's `### Migration required` entry with the new env var (default `shadow`, nothing to set) and the new optional `scorer_scope` key.
- [ ] Spec: append to `## Decisions made during implementation`:
  - (c) the evidence JSON gains `key_digest`, which the write-on-change test compares;
  - (d) on the materials page the shadow section shows only frozen values, because eligible rows have no prep folder (live values appear only as counts);
  - (e) all user-visible copy sits in one task so it can be rewritten.

**Verification**
- `uv run pytest tests/test_web_docs.py tests/test_env_file.py -q -n 2` → all pass.

**Commit:** `docs: shadow loop, scorer_scope and FINDAJOB_LEARNED_ADJUSTMENT (#1337)`

## Task 18: All user-visible shadow UI and copy (last; expected to be rewritten)

Everything the operator sees lives here, so it can be replaced without touching Tasks 10–17. Keep the copy plain and free of the `USER_FACING_JARGON` tokens in `tests/test_notify_dejargon.py`.

**Files**
- Settings: `src/findajob/web/routes/settings_reject_reasons.py` and `src/findajob/web/templates/settings/reject_reasons.html`.
- Materials: `src/findajob/web/routes/materials.py` (`folder_view`), and create `src/findajob/web/templates/materials/_shadow_section.html`; include it in `templates/materials/folder.html`.
- Panel: `src/findajob/web/routes/filter_proposals.py` (`index`) and `templates/board/_path_a_panel.html`.
- Daily stats: `src/findajob/notifications/daily_stats.py`.
- Docs: `docs/architecture/web-frontend.md`.
- Tests: `tests/test_settings_reject_reasons.py`, `tests/test_routes_filter_proposals.py` and `tests/test_notify_dejargon.py`; create `tests/test_materials_shadow_section.py`.

**Steps**
- [ ] Write the tests first.
  - **Settings:**
    - GET renders a scope `<select>` per row and a banner naming a custom unscoped label;
    - POST with `scope_0=role` writes `scorer_scope` to the YAML;
    - a blank `scope_i` writes no entry.
  - **Materials** (copy the `folder_client` pattern from `tests/test_materials_briefing_gate.py`): a `materials_drafted` row with a folder and `shadow_evidence` set (status `would_lower`, base 8, would 7, one neighbour).
    - The page shows the section with base, would-score, reason, neighbour title and age, share, cap and corpus size.
    - With `FINDAJOB_LEARNED_ADJUSTMENT=off` the section is absent; with NULL evidence it is absent.
  - **Panel:** `/board/filter-proposals/` shows the would-lower and below-7 counts, and copy saying the hint is live and the code loop is shadow only.
  - **Daily stats:**
    - extend `fixtured_db` in `tests/test_notify_dejargon.py`: add `score_status`, `scored_by`, `llm_relevance_score`, `shadow_adjustment` and `shadow_evidence` to its `jobs` DDL, and an `audit_log` table;
    - seed one eligible would-lower row;
    - assert the body has the new line and still passes `_assert_no_jargon`.
- [ ] Run. They fail.
- [ ] Implement:
  - **Settings rows:**
    - each row gains `scope`: the explicit value, else the shipped default, else `""`;
    - the select offers `""` (not set), `role`, `company`, `none`;
    - Alpine `addRow` adds `scope: ''`;
    - the route reads `scope_{i}` and passes non-blank values as `scorer_scope` to `save_reject_reasons`;
    - the banner lists `unscoped_reject_reasons()`.
  - **Materials:**
    - extend the `folder_view` row SELECT with `llm_relevance_score, shadow_adjustment, shadow_evidence`;
    - add context `shadow = read_evidence(row["shadow_evidence"]) if row and learned_adjustment_mode() == "shadow" else None`;
    - the partial renders a "Learning loop (shadow)" section showing the computed time.
  - **Panel:** `index` adds `shadow_counts(db)` to the context when the mode is shadow.
  - **Daily stats:** when the mode is shadow and `eligible > 0`, add one line with both counts.
- [ ] `docs/architecture/web-frontend.md`: the materials shadow section, the panel counts, and the settings scope select and banner.

**Verification**
- `uv run pytest tests/test_settings_reject_reasons.py tests/test_materials_shadow_section.py tests/test_materials_briefing_gate.py tests/test_routes_filter_proposals.py tests/test_notify_dejargon.py tests/test_web_htmx_guard.py tests/test_web_rendered_html_safety.py -q -n 2` → all pass.
- Gates clean.

**Commit:** `feat(web): show shadow learning-loop evidence and counts (#1337)`

**PR 2 boundary.** Run the Verification gate (PR 2). Open PR 2 with the `migration-required` label.

---

## Documentation Impact

| Surface | Change | Task |
|---|---|---|
| `docs/architecture/board-lifecycle.md` | Reason-change helper and `feedback_log` sync; `scored_by='operator'` on promote, un-reject, reactivate and refresh | 8 |
| `docs/architecture.md` (Data Model, `scored_by` line) | Gains `operator` | 8 |
| `docs/architecture/scripts.md` | `rescore_all --include-operator` guard; new `backfill_scored_by.py` section with its guard | 8 |
| `AGENTS.md` § Synthetic Jobs Convention | The enforcement line becomes true as written (`handle_rejection` own-row read, `analyze_feedback` filter) | 8 |
| `CHANGELOG.md` `### Fixed` | PR 1 entry, using "editing a reject reason now updates what the scorer sees"; null-retry tier line | 8, 9 |
| `docs/architecture.md` | Daily Triage (shadow pass), Data Model (three columns), Key Design Decisions (shadow first, switch-on criteria) | 17 |
| `docs/architecture/board-lifecycle.md` § Reject reasons | `scorer_scope` | 17 |
| `docs/architecture/models-and-paths.md` | The scorer prompt still carries the hint, unchanged | 17 |
| `docs/architecture/web-frontend.md` | Materials shadow section, panel counts, settings scope select | 18 |
| `docs/architecture/file-map.md` | `scoring_loop.py` | 17 |
| `docs/operations/config-reference.md`, `data/.env.example` | `FINDAJOB_LEARNED_ADJUSTMENT` | 17 |
| `config/reject_reasons.yaml.example` | `scorer_scope` | 12 |
| `CHANGELOG.md` `### Migration required` | 0018, image-swap rollback, loss of `scorer_scope` when an older image saves the settings page, the env var and config key | 10, 17 |
| Spec | `## Decisions made during implementation` (items a–e) | 8, 17 |
| In-code docstrings | `write_score`, `format_feedback_block`, the four operator helpers, `change_reject_reason`, `scoring_loop` module | 1, 4, 5, 6, 13–16 |

Not touched: `README.md` and `docs/getting-started/*`. No install or quick-start change.

## Verification gate

**PR 1, before opening:**
- [ ] `uv run pytest tests/ -q -n 2` — **needs slot**. Expect all pass.
- [ ] `uv run ruff check src/ scripts/ tests/`, `uv run ruff format --check src/ scripts/ tests/`, `uv run mypy src/findajob/` — clean.
- [ ] `git diff origin/main -- src/findajob/triage/null_score_retry.py`: only the UPDATE block and the import change.
- [ ] `git diff origin/main --stat -- src/findajob/migrations/` → empty. No schema change; no label.
- [ ] `grep -rn "scored_by='operator'" src/findajob/actions.py` → four helpers.

**PR 2, before opening:**
- [ ] `uv run pytest tests/ -q -n 2` — **needs slot**. Expect all pass.
- [ ] The three gates are clean.
- [ ] Schema snapshot diff limited to `jobs`; the 0018 hash is pinned.
- [ ] `grep -rn "relevance_score\s*=" src/findajob/scoring_loop.py` → no write to `relevance_score` (only `llm_relevance_score=?` in WHERE clauses).
- [ ] `grep -n "complete(\|log_call\|audit_log (" src/findajob/scoring_loop.py` → no LLM call, no `cost_log` write, no `audit_log` insert.
- [ ] **Manual:**
  - On a scratch `JSP_BASE` with an `init_test_db` database, run `uv run python scripts/triage.py` with the network off (it returns early), then confirm no `shadow_pass_*` event is logged.
  - Then run `tests/test_triage_shadow_pass.py` again and confirm the event order.

## Self-review checklist

**Spec coverage, §7.1 (PR 1):**

| Bullet | Task |
|---|---|
| `handle_rejection` reads `synthetic` from its fetched row | 2 |
| `analyze_feedback` INNER JOIN, `synthetic=0` | 3 |
| `actions.change_reject_reason` (one transaction, audit, route calls it) | 4 |
| `write_score`, UPDATE only, used by orchestrator, `rescore_all`, `null_score_retry` (UPDATE only); writes `scored_by`, `company_tier`, `status` | 6, 9 |
| Operator helpers set `scored_by='operator'` (refresh on every call) | 5 |
| `rescore_all` skip and `--include-operator`; `backfill_scored_by` leaves `operator` | 7 |
| `format_feedback_block` plus `feedback_block_unavailable`, output pinned | 1 |
| The one live effect stated; no backfill; CHANGELOG Fixed | 4, 8 |
| Tests on real code paths; docs per §9 | 2–9; 8 |

**Spec coverage, §7.2 (PR 2):**

| Bullet | Task |
|---|---|
| Migration 0018 | 10 |
| `scoring_loop.py`: history 15, similarity 13, evidence and `LoopParams` 14, `run_shadow_pass` 16 | 13–16 |
| `scorer_scope` key and defaults; settings select and banner | 12; 18 |
| `FINDAJOB_LEARNED_ADJUSTMENT` | 16 |
| `write_score` sets `llm_relevance_score` and resets the shadow columns | 11 |
| Pass at the end of triage | 16 |
| §3.8 visibility | 18 (counts helper in 16) |
| Docs | 17, 18 |

**§10 resolutions that apply:**

| Finding | Task |
|---|---|
| C1: lowering target titles, self-reinforcement (share, k=4, distinct keys, target cap) | 14 |
| C2: operator-acted rows becoming eligible again (audit ineligibility; refresh on every call) | 15; 5 |
| I1: reversal not exact (full pass at triage end, fresh history) | 16 |
| I2: write-lock discipline (batches, triage only) | 16 |
| I3: `MAX(NULL, x)` in the danger check | Deferred; the danger check is untouched |
| I4: θ unstable (containment, rule 2, computed table pinned; `corpus_size` recorded) | 13, 14 |
| I5: `stage_updated` misused for decay (advances dated from `audit_log`) | 15 |
| I6: synthetic jobs in counter-evidence | 2, 3, 15 |
| I7: rollback incomplete | 10, 7, 15 |
| I8: ungated argument, unmapped reasons, shadow mode | 12, 16, 18 |
| I9: no arm for today's hint (`format_feedback_block` seam) | 1 |
| Minor: clamp, flapping (write on change, `key_digest`) | 14; 16 |
| Minor: Tier 1 floor | Recorded; nothing built |
| Minor: `scored_by` readers and docs | 8 |
| Minor: shared `Kind.SCORE` | Untouched |

**Re-look resolutions:**

| Finding | Task |
|---|---|
| Target-cap containment | 13, 14 |
| PR 1 live effect stated | 4, 8 |
| Call site, `try/except`, early returns | 16 |
| `b >= 9` guard test | 14 |
| Division by zero; key both advanced and rejected | 14 |
| Advances offset company evidence | 14 |
| WHERE compare-and-set | 16 |
| `rescore_all` freezing | 15 |
| `write_score` boundary | 6 |

**Placeholder scan:** no `TBD`/`TODO`. The only value filled in at implementation time is the 0018 SHA-256, produced by a named command.

**Contract consistency:**
- `write_score(conn, job_id, scored, *, now=None) -> str` (Tasks 6, 9, 11).
- `change_reject_reason(conn, job, new_reason, *, changed_by="user") -> bool`, imported as `change_reject_reason_action` (4).
- `load_scorer_scopes() -> dict[str, str]` and `unscoped_reject_reasons()` (12, used in 16 and 18).
- `ELIGIBLE_SQL` and `no_operator_stage_clause` (15, used in 16 and in the `rescore_all` part of 15).
- `FeedbackHistory.from_records(rejects, advances, corpus_titles, scopes, target_role_text, now)` (14, used in 15).
- `shadow_adjustment(title, company, base_score, history, *, exclude_job_id=None, params=LoopParams())` (14, used in 16).
- `run_shadow_pass(conn, history)`, `shadow_counts(conn)`, `read_evidence(raw)` and `learned_adjustment_mode()` (16, used in 18).

**Coordination:** Task 9 is last in PR 1, starts with a rebase, and touches only the score UPDATE in `null_score_retry.py`.

### Critical Files for Implementation
- `src/findajob/scoring.py`
- `src/findajob/scoring_loop.py` (new)
- `src/findajob/actions.py`
- `src/findajob/triage/orchestrator.py`
- `src/findajob/migrations/0018_scorer_shadow_loop.sql` (new)
