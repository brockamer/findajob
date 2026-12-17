# Learned recompute in the background (#1552) Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** The five web actions that change the learning trial's evidence hand the re-rank to one coalescing background thread and return at once.

**Architecture:** A new module `findajob.learned_worker` owns one daemon thread, a pending database path and a `threading.Condition`. `actions.recompute_learned_scores(db)` keeps its signature and only hands off. Each pass holds the restore lock shared, opens its own connection and calls the unchanged `scoring_loop.recompute(mode="on", at="web", …)`.

**Tech Stack:** Python 3 `threading`, `sqlite3`, `fcntl` (existing `findajob.restore_lock`), pytest.

**Spec:** `docs/superpowers/specs/2026-12-17-1552-learned-recompute-background-design.md`

## Global Constraints

- `scoring_loop.recompute()` is not changed. The worker calls it exactly as `recompute_learned_scores` does today: `mode="on"`, `profile_text=<path>.read_text`, `scopes=config_loader.load_scorer_scopes`, `now=datetime.now(UTC)`, `at="web"`.
- `recompute_learned_scores(db)` never raises and does nothing (opens nothing) unless `learned_adjustment_mode() == "on"`.
- Event names: `learned_recompute_failed` (`at="web"`, `error="<Type>: <msg>"`, as today) and the new `learned_recompute_deferred` (`at="web"`).
- At most one pass runs at a time and at most one is queued, whatever the number of requests.
- Tests use made-up companies only (see the hook tests' `COMPANIES`). Tests use `tmp_path`, never absolute paths.
- No local full-suite run: run focused test files only. CI runs the full suite.

## Review Focus

1. A request that arrives while a pass runs must cause exactly one more pass (no lost wake-up between "pass ends" and "flag checked").
2. A restore that holds the lock: the pass is deferred, the flag stays set, and the pass runs after the lock is free. It is never dropped silently.
3. A failed pass rolls back its connection and the thread keeps serving later requests (it does not die).
4. The worker never uses the request's connection (the request closes it), and it closes its own connection after every pass, so a restore's file swap is never held open.
5. The trial is switched away from `on` between the tap and the pass: the pass does nothing.

---

### Task 1: `findajob.learned_worker` and a non-exiting shared restore lock

**Files:**
- Create: `src/findajob/learned_worker.py`
- Modify: `src/findajob/restore_lock.py` (add `shared`)
- Test: `tests/test_learned_worker.py`

**Interfaces:**
- Produces:
  - `restore_lock.shared(base: Path) -> ContextManager[None]` — `_locked(base, fcntl.LOCK_SH)`; raises `StateBusy` while a restore holds the lock. Never prints, never exits.
  - `learned_worker.request(db_path: str, base: Path) -> None` — record the latest `(db_path, base)` as pending, start the thread if it is not alive, notify. Never blocks on a pass, never raises.
  - `learned_worker.wait_idle(timeout: float = 10.0) -> bool` — True once nothing is pending and no pass runs; False on timeout.
  - `learned_worker.reset_for_tests() -> None` — wait idle (short timeout), then clear the pending value.
  - `learned_worker.RETRY_SECONDS: float = 30.0` — the wait before a deferred pass retries.
  - `learned_worker._run_pass(db_path: str, base: Path) -> None` — one pass (the seam tests patch). It may raise; the loop catches.

- [ ] **Step 1: Write the failing tests** in `tests/test_learned_worker.py`. Use an autouse fixture that calls `learned_worker.reset_for_tests()` before and after each test.

  - `test_burst_of_requests_runs_at_most_two_passes` — patch `_run_pass` with a fake that records calls and blocks on a `threading.Event` during the first call. Call `request(db, tmp_path)` 10 times while the first call is blocked, then set the event. `assert wait_idle(5)` and `assert len(calls) == 2`.
  - `test_request_after_pass_runs_again` — fake `_run_pass` that records calls. `request`, `wait_idle`, `request`, `wait_idle`: `len(calls) == 2`.
  - `test_request_returns_without_waiting` — fake `_run_pass` that blocks on an event. `request()` returns in under 0.5 s (measure with `time.monotonic()`), then release the event.
  - `test_failed_pass_logs_and_worker_survives` — fake raises `RuntimeError("boom")` on its first call only. After `request`, `wait_idle` and `request`, `wait_idle`: two calls, and one `learned_recompute_failed` event with `at="web"` and `error="RuntimeError: boom"` (capture events the way `tests/test_learned_recompute_hooks.py::test_raising_recompute_still_done_and_logs` does).
  - `test_failed_pass_changes_no_score` — real `_run_pass` on a `tmp_path` DB built with `init_test_db` plus one job at `relevance_score=8`. Patch `scoring_loop.recompute` with a fake that runs `UPDATE jobs SET relevance_score=3` on the connection it was given, then raises. After `wait_idle`, the score read on a separate connection is still 8, and `learned_recompute_failed` was logged.
  - `test_restore_lock_defers_then_runs` — set `RETRY_SECONDS = 0.05`. Hold `restore_lock.restoring(tmp_path)` and `request(db, tmp_path)` with the real `_run_pass`, `scoring_loop.recompute` patched to record calls. While the lock is held: `wait_idle(0.3)` is False, no recompute call, and no event logged. After release, exactly one `learned_recompute_deferred` event with `retries` >= 1. Release the lock: `wait_idle(5)` is True and exactly one recompute call.
  - `test_pass_uses_own_connection_and_closes_it` — patch `scoring_loop.recompute` to record the connection it got. After the pass, that connection is not the caller's (pass none in), and `conn.execute("SELECT 1")` raises `sqlite3.ProgrammingError` (closed).
  - `test_pass_skips_when_mode_no_longer_on` — `FINDAJOB_LEARNED_ADJUSTMENT=shadow` at pass time: the real `_run_pass` calls no recompute.
  - `test_restore_lock_shared_raises_while_restoring` — inside `restoring(tmp_path)`, `with shared(tmp_path)` raises `StateBusy`. Outside, it enters and exits cleanly. Two `shared` holders at once are allowed.

- [ ] **Step 2: Run the tests and see them fail**

  Run: `PYTHONPATH=src uv run pytest tests/test_learned_worker.py -q`
  Expected: collection error / ImportError for `learned_worker` and `shared`.

- [ ] **Step 3: Implement `restore_lock.shared` and `learned_worker`.**

  Worker loop (the part the tests do not fully determine):

  ```python
  def _loop() -> None:
      global _pending, _running
      while True:
          with _cond:
              while _pending is None:
                  _cond.wait()
              db_path, base = _pending
              _pending = None
              _running = True
          deferred = False
          try:
              _run_pass(db_path, base)
          except restore_lock.StateBusy:
              deferred = True  # log nothing while a restore swaps logs/
              deferrals += 1
          except Exception as e:  # noqa: BLE001 - the worker must outlive a failed pass
              log_event("learned_recompute_failed", at="web", error=f"{type(e).__name__}: {e}")
          with _cond:
              _running = False
              if deferred and _pending is None:
                  _pending = (db_path, base)
              _cond.notify_all()
              if deferred:
                  _cond.wait(RETRY_SECONDS)  # a new request wakes it early
  ```

  `_run_pass`: read `learned_adjustment_mode()`; return unless `"on"`. Then `with restore_lock.shared(base):` open `findajob.db.connect(db_path)` with `row_factory = sqlite3.Row`, call `scoring_loop.recompute(...)` (Global Constraints) with `profile_text=(base / "candidate_context" / "profile.md").read_text`; on any exception `rollback()` and re-raise; always `close()`. `wait_idle` waits on `_cond` until `_pending is None and not _running`. Name the thread `learned-recompute`, `daemon=True`.

- [ ] **Step 4: Run the tests and see them pass**

  Run: `PYTHONPATH=src uv run pytest tests/test_learned_worker.py -q -p no:randomly` and then 5 times with `--count 5` if `pytest-repeat` is installed (otherwise loop 5× in bash). Expected: all PASS each time (no flakes).

- [ ] **Step 5: ruff + mypy on the new files, then commit**

  Run: `uv run ruff check src/findajob/learned_worker.py src/findajob/restore_lock.py tests/test_learned_worker.py && uv run ruff format --check src/ tests/ && uv run mypy src/findajob/`
  Commit: `feat(scoring): coalescing background worker for the learned re-rank (#1552)`

---

### Task 2: Hand the five web paths to the worker, update tests and docs

**Files:**
- Modify: `src/findajob/actions.py` (`recompute_learned_scores`, ~line 2966)
- Modify: `src/findajob/web/routes/settings_reject_reasons.py:104` (call directly; drop the `run_in_threadpool` for it)
- Modify: `tests/test_learned_recompute_hooks.py`, `tests/conftest.py` (autouse `learned_worker.reset_for_tests()` teardown)
- Modify: `docs/operations/config-reference.md:430`, `docs/architecture/board-lifecycle.md`, `docs/architecture/file-map.md`, `CHANGELOG.md` (the #1391 `[Unreleased]` line and a new #1552 line)

**Interfaces:**
- Consumes: `learned_worker.request(db_path: str, base: Path)`, `learned_worker.wait_idle(timeout)`, `learned_worker.reset_for_tests()` (Task 1).
- Produces: `actions.recompute_learned_scores(db: sqlite3.Connection) -> None` — same signature. When the mode is `on`: read the main database file from `db.execute("PRAGMA database_list")` (the row whose `name == "main"`), then `learned_worker.request(file, Path(BASE))`. An empty file (an in-memory database) logs `learned_recompute_failed` with `error="no database file"` and returns. Never raises.

- [ ] **Step 1: Update the tests first.**
  - In `tests/test_learned_recompute_hooks.py`, every test that checks a neighbour's score after an action adds `assert learned_worker.wait_idle(10)` between the action and the score read. `test_raising_recompute_still_done_and_logs` and `test_missing_profile_logs_and_never_raises` wait the same way before they check the event.
  - Add `test_hand_off_returns_before_the_pass` — patch `learned_worker._run_pass` to block on an event. `actions.request_un_reject(conn, "fp-r0")` returns `ActionResult("done", …)` while the pass is still blocked (`wait_idle(0.2)` is False). Then release the event.
  - Add `test_non_on_mode_requests_no_pass` — `shadow`: patch `learned_worker.request` to record calls; un-reject; no call.
  - In `tests/conftest.py`, add an autouse fixture that calls `learned_worker.reset_for_tests()` after each test, so no thread writes into a deleted `tmp_path`.

- [ ] **Step 2: Run and see `test_hand_off_returns_before_the_pass` fail** (the pass still runs inline).

  Run: `PYTHONPATH=src uv run pytest tests/test_learned_recompute_hooks.py -q`

- [ ] **Step 3: Implement the hand-off** in `recompute_learned_scores` (interface above; update its docstring to say it hands off to `findajob.learned_worker`), and call it directly in `settings_reject_reasons`.

- [ ] **Step 4: Run the focused tests.**

  Run: `PYTHONPATH=src uv run pytest tests/test_learned_recompute_hooks.py tests/test_learned_worker.py tests/test_settings_reject_reasons.py tests/test_recompute_learned_scores.py tests/test_web_job_page.py tests/test_materials_learned_note.py -q`
  Expected: all PASS. Confirm `findajob.__file__` is under the worktree.

- [ ] **Step 5: Docs.**
  - `config-reference.md:430` and the #1391 CHANGELOG line: delete the sentence "Do not set `on` until #1552 ships: … tens of seconds." Add to config-reference: after a web action that changes the evidence (the five actions, named in plain words), the tap answers at once and the other jobs' scores catch up a short time later; during an in-app restore the re-rank waits and runs after it.
  - `board-lifecycle.md`: where the learning trial's web hooks are described, say the re-rank runs in one background thread in the web process, at most one pass running and one queued, and that a pass blocked by a restore runs after it.
  - `file-map.md`: add `src/findajob/learned_worker.py`.
  - CHANGELOG `[Unreleased]`: one line for #1552 in plain language (a tap no longer waits for the re-rank).

- [ ] **Step 6: ruff, format, mypy, commit.**

  Run: `uv run ruff check src/ scripts/ tests/ && uv run ruff format --check src/ scripts/ tests/ && uv run mypy src/findajob/`
  Commit: `feat(scoring): re-rank learned scores in the background after a web change (#1552)`
