# Re-rank learned scores in the background after a web change (#1552) — design

Short design. Approved 2026-12-17 (approach A).

## Intent

When the learning trial is `on` (#1391), five web actions run the full learning pass inside the request:
un-reject, "No, this one's fine" (keep learned score), a reject-reason change, the ingest un-reject and a
reject-reasons settings save. A pass takes 25–65 s on a large instance, so the user waits that long after a
tap. Move the pass out of the request. The tap answers at once, and the neighbours' scores update a short
time later. The tag and the "fine" button already follow each job's own row, so the page is correct while a
pass is pending.

Goals: no request waits for the pass; bursts of taps share passes; a failed pass changes no score.
Non-goals: a durable queue (a pass lost to a restart costs nothing, because the next triage re-ranks every
job); changes to `scoring_loop.recompute()` or to the triage-time pass; any visible UI change.
Anti-goal: a background write during an in-app restore.

## Approaches

- **A — one coalescing worker thread in the web process (chosen).** One daemon thread and a pending flag.
  The five paths keep calling `actions.recompute_learned_scores(db)`. That function now only records the
  database path, sets the flag and wakes the thread. A tap during a pass marks one follow-up pass, so any
  number of taps gives at most one pass running plus one queued. uvicorn runs as one process
  (`ops/entrypoint.sh`, no `--workers`), so one thread is one worker for the instance.
- **B — a `background_tasks` kind plus a subprocess.** Rejected: one row per tap does not coalesce without
  extra logic, it needs the watchdog reaper, and a subprocess adds start-up cost.
- **C — FastAPI `BackgroundTasks`.** Rejected: one pass per request (no coalescing), and the ingest path does
  not always have a response to attach a task to.

## Design

- New module `findajob.learned_worker`:
  - `request(db_path)` — called by `recompute_learned_scores` when the mode is `on`. It sets the pending flag
    (and the path), starts the thread on first use and wakes it. It never blocks on a pass and never raises.
  - Worker loop: wait for the flag; clear it; run one pass; loop. A request that arrives during a pass sets
    the flag again, which gives the one queued follow-up.
  - One pass: hold the restore lock **shared** (a new non-exiting helper in `findajob.restore_lock`, because
    `state_job` calls `sys.exit`), open a **fresh** connection to the database path (the request's connection
    closes when its request ends, and a restore can swap the file), call `scoring_loop.recompute(mode="on",
    at="web", …)` with the same callables as today, then close the connection.
  - The mode is read again at pass time: if the trial is no longer `on`, the pass does nothing.
  - Failure: roll back, log `learned_recompute_failed` (`at="web"`, error), change no score. The worker keeps
    running for the next request.
  - Restore holds the lock: log nothing (the restore swaps `logs/`), keep the flag set and retry after a short
    interval. The pass that gets the lock afterwards logs one `learned_recompute_deferred` (`at="web"`,
    `retries`), so the pass runs once the restore is over. The other direction:
    a restore that starts while a pass runs gets `StateBusy` and the "jobs are running" message, the same as
    with a running triage.
  - `wait_idle(timeout)` — for tests: returns once nothing is pending or running.
- `recompute_learned_scores(db)` keeps its signature and its "never raises" contract. It reads the mode
  (unchanged) and the database file from the connection (`PRAGMA database_list`), then hands off.
- `settings_reject_reasons` no longer needs `run_in_threadpool` for the hand-off.
- Events: `learned_recompute_complete` and `shadow_pass_complete` (`duration_ms`) stay the measurement.

## Left to the builder

Retry interval for the deferred case, thread naming, the test fixture that drains the worker at teardown, and
how the existing hook tests wait for the pass (`wait_idle`).

## Documentation impact

`docs/operations/config-reference.md` drops the "do not set `on` until this ships" line;
`docs/architecture/board-lifecycle.md` describes the background re-rank; `docs/architecture/file-map.md` lists
`learned_worker.py`; CHANGELOG `[Unreleased]`.
