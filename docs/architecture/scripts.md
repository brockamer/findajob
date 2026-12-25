# Scripts reference

Reference for coding agents and maintainers, linked from [`AGENTS.md`](../../AGENTS.md) § Key File Locations. Operator-facing manual commands are in [`docs/operations/README.md`](../operations/README.md).

All scripts live in `scripts/`. Diag scripts live in `scripts/diag/` and are run manually only. All scripts import `BASE` and `PANDOC` from `findajob.paths` (`src/findajob/paths.py`). Never hardcode binary paths in scripts — add overrides to `config/paths.env` instead.

Every script the scheduler or the web app launches (`triage.py`, `watchdog.py`, `notify.py`, `discover_companies.py`, `detect_rejections.py`, `prep_application.py`, `interview_prep.py`, `run_speculative_research.py`) runs its `__main__` block inside `findajob.restore_lock.state_job(...)`. While an in-app restore holds the lock, the script prints `<name>: skipped, a restore from backup is in progress` and exits 0; a restore will not start while one of them runs. Entrypoint steps, children of a wrapped script, and manual maintenance commands are not wrapped, so do not run a manual command during an in-app restore. `tests/test_restore_gate.py` keeps an inventory of `scripts/*.py`: a new script fails it until it is wrapped or listed as exempt with a reason. `eval_learning_loop.py` is listed there as not wrapped: it is a manual command that works only in its own scratch folder.

The search pause (#1467): `triage.py`, `discover_companies.py` and the `notify.py` subcommands `apply-reminder`, `daily-stats` and `feedback-review` call `findajob.search_pause.exit_if_paused(slug)` before they open their `cron_event_span`, inside `state_job`. While `config/search_pause.json` exists the script prints `<name>: skipped, the search is paused`, logs `<slug>_skipped_paused` (`triage_skipped_paused`, `discover_skipped_paused`, `notify_apply_skipped_paused`, `notify_stats_skipped_paused`, `notify_feedback_skipped_paused`) and a `cron_finished` with `status="skipped_paused"` (which `cron_registry.last_run_at` ignores), and exits 0. On-demand scripts (prep, interview prep, speculative research), `notify.py send-raw`, `watchdog.py`, `detect_rejections.py` and `notify.py health-check` never read the pause. `tests/test_search_pause_inventory.py` classifies every job in `ops/scheduled-jobs.yaml` as `PAUSED_JOBS` or `KEEPS_RUNNING` in `src/findajob/search_pause.py`; a new scheduled job fails it until classified.

A run the free-model limit stops (#1355) is not a failure. `discover_companies.py` prints `discovery: paused — <sentence>` and exits 0, as `triage.py` does; `interview_prep.py`, `run_speculative_research.py` and `find_contacts.py` exit 4 (`background_tasks.PAUSED_EXIT_CODE`), which `writeback_subprocess` records as a `paused` task; the prep orchestrator reads `find_contacts.py`'s 4 as a pause, not a failure. `run_speculative_research.py` leaves the request at `status='paused'` rather than `failed`. `rescore_all.py` stops at the first pause that is not a busy model, prints "Stopped early: the remaining jobs were not rescored. Run this again later." and exits 0. Rules and events: [`models-and-paths.md`](models-and-paths.md#free-mode).

**Running a script by hand:** `docker compose exec -u 1000 scheduler <cmd>` from the stack directory. `docker compose exec` runs as root unless you pass `-u`. A command run as root can leave root-owned files (the database's `-wal` and `-shm` files, logs, prep folders) that the app cannot write until the container restarts, so pass the UID the container runs as: use your `PUID` for `1000`.

## Core pipeline scripts

### `triage.py`
**Run by:** scheduler (daily 00:00 in the container's `TZ`). No arguments.
**Manual run:** `docker compose exec -u 1000 scheduler python3 scripts/triage.py`

Fetches jobs from all sources, deduplicates, enriches with JD text, then scores with LLM in parallel (6 concurrent threads), writes to SQLite. Scoring takes every `enriched` job, including ones an earlier run left unscored, so a run that fetches no jobs still scores them, unless the network was down for every fetch attempt (`scoring_skipped`, reason `network_down`).

**Sources:** every adapter in `REGISTERED_ADAPTERS` (`src/findajob/fetchers/adapters/registry.py`) that `config/active_sources.txt` lists and whose `is_configured()` check passes:
- RapidAPI jobs-api14 (LinkedIn, Indeed and Bing searches), through the quota gate.
- Gmail IMAP (LinkedIn job alerts, Indeed digests, recruiter messages; config at `/config/gmail/`).
- Greenhouse, Lever and Ashby boards (company lines in `config/feed_urls.txt`), Workday CXS and Gem boards.
- Public boards: Remote OK, Remotive, We Work Remotely, Himalayas, Jobicy, Algora bounties and Hacker News hiring threads (opt in on `/settings/active-sources/`).

**Dead company boards (#1473).** After the fetch loop and the drift scan, and before scoring, triage runs `findajob.fetchers.board_repair.repair_dead_boards` (not when the run was offline). It reads the run's fetch outcomes from `logs/pipeline.jsonl` and, when the log rotated during the run, its rotated files (`audit.read_events`), keeps the `dead_boards` table current, and looks up a new address for up to 5 Greenhouse, Lever or Ashby boards that this run found dead (never-tried boards first, then the oldest try; a row this run did not confirm waits, #1535) with `findajob.fetchers.board_resolver.resolve`, which makes public GET requests only. It switches a line only when exactly one live board carries the company's own name; only HTTP 200 and 404 count as answers, so any other status, a timeout or a 5xx on any request makes the lookup `unreachable` (unless two boards already verify: that outcome is `ambiguous`, which is alerted), and an `unreachable` lookup changes nothing, sends no alert and is retried on the next run that finds the board dead; a board dead for 7 days or more whose latest lookup is still `unreachable` gets the operator WARN once, if a search found it dead in the last 2 days (`dead_boards_store.CONFIRMED_WITHIN`); otherwise the WARN waits for a search that does. If the line's company comment changed during the lookup, findajob does not switch it. A rewrite that cannot be written counts as `unreachable`, so it gets the operator WARN once after 7 days. The rewrite runs under the `config/.feed_urls.txt.lock` sidecar lock and changes only the dead line, keeping every other line's text and the file mode (and the file's owner when it can), with two exceptions: later lines for the same dead board are dropped (the adapter never fetched them), and the dead line itself is dropped, not rewritten, when the new board is already listed. It adds a `config_changes` row (`changed_by='board_repair'`, `diff_summary` the JSON `{"old", "new"}`). A repair the operator undid by putting the old line back is not repeated. The step never raises into triage.

**Key events logged:** `pipeline_started`, `jobs_fetched`, `adapter_failed`, `ingest_skipped`, `board_resolve` (one per looked-up board: outcome and request count, never the company name), `board_repaired` (`old`, `new`, `company`), `board_repair_failed` (`phase`, `error_type`, `error`), `scoring_started`, `scoring_complete`, `pipeline_complete`. Free mode (#1355) adds `scoring_paused` (a daily-limit pause, or no credit for a paid-only role: the remaining jobs stay `enriched` for the next run, and the null-score retry pass is skipped) and `score_skipped_busy` (one job skipped because a free model was busy); neither is a scoring error.

### `scripts/prep_application.py` (entry-point shim)
*Entry-point shim; implementation in `src/findajob/prep/orchestrator.py`.*

**Run by:** `POST /board/jobs/{fp}/prep` (`--phase=a`), `POST /board/jobs/{fp}/continue-prep` (`--phase=b`) or `/regenerate` (both phases, or `--phase=a` on a real job without drafts, #1584) as a detached subprocess; also callable manually (`--phase=all` is the default). Args: `company title url job_id`.
**Manual run:** `docker compose exec -u 1000 scheduler python3 scripts/prep_application.py "Acme" "Engineer" "https://..." "<job_id>"`

The job must already be at `prep_in_progress`. On any other stage the script logs `prep_not_claimed` and exits before it calls a model, because the final stage write is guarded on the claimed stage (#1141). Flag for Prep on the board claims the row and launches its own run, so do not also run this command for that job. `manual_prep.py` inserts its row at `prep_in_progress` for this reason, with `stage_updated` set to now and a `kind='prep'` `background_tasks` row so the watchdog resets the job if the run dies. A run with no task row is reset by the watchdog's stranded-job pass once `stage_updated` is older than the prep timeout (60 minutes): use `manual_prep.py`, or set `stage_updated` to now when you set the stage by hand. A NULL `stage_updated` is aged from `updated_at`, then `created_at`.

**Exit codes:** 0 when the run applied its result or had nothing to do; 1 on a failure; 3 when the run did not apply: `prep_not_claimed` (the job was not at a stage the run may start from) or `prep_result_discarded` (the job moved, or a newer run owns it, so the guarded final write matched no row). The launcher's `background_tasks` row records an exit-3 run as `failed`, with the event name in `error_message`, never as `succeeded`. A failure that already reset the job and sent its notice also exits 1 and is recorded `failed`: in Phase A an unavailable JD, missing candidate files or a validation failure; in Phase B an unavailable JD, a missing prep folder, a briefing that is missing, empty or unreadable (#1625), or a validation failure (#1343). The one exit 0 that skips work is the duplicate skip, when the materials are already drafted.

Generates a full application package for one job. LLM calls run sequentially.

**Outputs (in `companies/{Company}_{AbbrevTitle}_{date}_{time}/`):**
- `{Prefix} Resume - {Company} - {Title} - {timestamp}.md` + `.docx`
- `{Prefix} Resume Changes - {Company} - {Title} - {timestamp}.md` (checked change report; unfound quotes marked `[UNVERIFIED]`)
- `{Prefix} Cover - {Company} - {Title} - {timestamp}.md` + `.docx`
- `{Prefix} Briefing - {Company} - {Title} - {timestamp}.md` + `.docx`
- `{Prefix} Critique - {Company} - {Title} - {timestamp}.md`
- `{Prefix} Outreach to {Contact} - {Company} - {timestamp}.txt` (one per matching contact, if any)
- `JD - {Company} - {Title}.txt`
- `Review Checklist - {Company} - {Title}.md`

Names come from `findajob.prep_naming.build_prep_filenames`.

After Phase A: updates DB to `stage=briefing_ready`, sends ntfy notification. After Phase B: updates DB to `stage=materials_drafted`, sends ntfy notification.

### `watchdog.py`
**Run by:** scheduler (every 10 min). No arguments.
**Manual run:** `docker compose exec -u 1000 scheduler python3 scripts/watchdog.py`

A first pass, `reap_ended_prep`, needs no age limit: a prep run whose lock in `data/.prep-runs/` can be taken has ended, so its task is failed and its job returned; an interview-prep run proven the same way only has its task failed (`watchdog_ended_prep`; `watchdog_run` carries the jobs reset as `ended_prep_reset`). A live run holds its lock and is never reset; the rule is in [`board-lifecycle.md`](board-lifecycle.md) (#1586). The other passes work from running `background_tasks` rows older than their kind's timeout, not from the job's stage alone. For each `kind='prep'` or `kind='prep_phase_b'` row older than 60 minutes it stops the run's process (whatever the job's stage, unless a newer prep task exists for the job; `watchdog_prep_signalled`), marks the task `failed`, and resets the job only when it failed that task and the job is still at `prep_in_progress`. One exception: a live `--phase=all` run in its Phase B (a `prep` task, the job at `briefing_ready`) is left running and unsignalled until the task is 120 minutes old (`watchdog_prep_extended`, once per sweep), so its result lands. An interview-prep run past 60 minutes whose process is alive is left running the same way (`watchdog_interview_prep_extended`); at 120 minutes it is stopped like a prep run and its task is failed (#1585). An error on one row is rolled back and logged as `watchdog_prep_row_error` (with `error_type`), and the sweep continues. The resets are: Phase A rows back to `scored` via `findajob.actions.reset_prep_to_scored()` (writes an `audit_log` row and emits `prep_failed_reset`), Phase B rows back to `briefing_ready` via `reset_prep_to_briefing_ready`. A research redo goes back to the stage it started from, with its folder path kept, in this pass and the next (#1584). A reset skips a job that a newer prep run has claimed (a newer `prep` or `prep_phase_b` task exists for it). After SIGTERM it waits up to 5 seconds for the process group to exit and sends SIGKILL to one still alive (`watchdog_prep_killed`). A second pass, `reap_stranded_prep`, resets a job that has been at `prep_in_progress` for longer than the prep timeout with no running prep task (`watchdog_stranded_prep_reset`): to `briefing_ready` when its folder holds a briefing, otherwise to `scored` with the folder path cleared. It sends no notice, and `watchdog_run` carries its count as `stranded_prep_reset`. Returns `briefing_ready` jobs older than the decision window (`FINDAJOB_BRIEFING_READY_WINDOW_DAYS`, default 14 days, `0` = off) to `scored`, keeping `prep_folder_path` (`briefing_ready_stale_reset`). Before the orphan sweep, a restore pass brings back any speculative research folder that a job or a non-trashed request names and that is missing (from `companies/.stale/`, or rebuilt from the stored research); the sweep then moves only folders nothing names, and `watchdog_run` carries the restore count as `speculative_folders_restored`. Emits a `watchdog_run` summary event at the end of each run.

### `notify.py` (entry-point shim)
*Entry-point shim; implementation in `src/findajob/notifications/`.*

**Run by:** scheduler (4 subcommands; see `docs/operations/README.md` → Notifications for the per-subcommand schedule and content). `apply-reminder`, `daily-stats` and `feedback-review` skip while the search is paused; `health-check` and `send-raw` do not.
**Manual run:** `docker compose exec -u 1000 scheduler python3 scripts/notify.py <subcommand>`

### `scripts/find_contacts.py` (entry-point shim)
*Entry-point shim; implementation in `src/findajob/find_contacts.py`.*

**Run by:** `scripts/prep_application.py` (step 5). Args: `company jd_text_excerpt outdir`.
**Manual run:** `docker compose exec -u 1000 scheduler python3 scripts/find_contacts.py "Acme" "<jd-excerpt>" companies/<folder>`

Reads `data/connections.csv`, finds LinkedIn connections at the target company, generates personalized outreach drafts via the OpenRouter wrapper. A free-model pause (#1355) logs `find_contacts_paused` and exits 4.

**Output:** `{outdir}/{Prefix} Outreach to {Contact} - {Company} - {timestamp}.txt` for each match.

**Key guard:** `company_match()` always checks `if not s or not c: return False` — blank company strings would otherwise match everything.

### `manual_prep.py`
**Run by:** manually (when you have a job outside the pipeline). Args: optional path to a job file (default: `manual_job.txt`).
**Manual run:** `docker compose exec -u 1000 scheduler python3 scripts/manual_prep.py [path/to/job.txt]`

File format:
```
company: CompanyName
title: Job Title
url: https://...
---
Full JD text below this line
```

Inserts the job into DB and runs `scripts/prep_application.py` at once, with a `kind='prep'` `background_tasks` row. The run starts in its own process group and its PID is recorded, so it is under the same 60-minute ceiling as a board run: the watchdog stops it with SIGTERM and resets the job. Ctrl-C stops the run the same way and exits non-zero. The script exits with prep's own exit code.

### `rescore_all.py`
**Run by:** manually (after model or prompt changes). Optional flags: `--stage {scored,manual_review,enriched}`, `--min-score N`, `--limit N`, `--dry-run`, `--include-operator`.
**Manual run:** `docker compose exec -u 1000 scheduler python3 scripts/rescore_all.py`

Re-runs the scorer on jobs that have JD text and sit in `scored`, `manual_review` or `enriched` (`--stage` narrows it to one). Jobs further along (applied, interviewing, …) are not touched. `--dry-run` lists what would be rescored without calling a model.

By default it skips rows whose score the operator set (`scored_by='operator'`: promote, un-reject, reactivate-from-ingest, refresh). `--include-operator` rescores them too. `--min-score` and the order of the run read the job's base score (the AI's own score, not one the learning trial lowered, `findajob.score_basis.BASE_SCORE_SQL`). A re-score writes a fresh AI score, so it clears any lowering on that job until the next recompute (the next triage run, or `recompute_learned_scores.py`) applies it again. It also skips operator-acted rows by default: any job with a stage change past `scored` (prep, applied, rejected and so on, even after a reset back to `scored`), so the shadow values stored for it (#1337) stay frozen. `--include-operator` rescores those rows as well. A score set by an operator act that predates the tag carries `llm` and is not protected. Rows with an empty `scored_by` are not protected either; manual ingest and the speculative approver write no `scored_by`. `scripts/backfill_jd.py --rescore` calls `rescore_all.py` with no flags, so it also skips operator rows.

### `recompute_learned_scores.py`
**Run by:** manually (#1391). Optional flag: `--dry-run`.
**Manual run:** `docker compose exec -u 1000 scheduler python3 scripts/recompute_learned_scores.py`

Runs the learning pass once, by hand, in the mode `FINDAJOB_LEARNED_ADJUSTMENT` has now (the script reads `data/.env` on each run). In `on` it lowers scores; in `shadow` or `off` it puts every lowered score back at the AI's score. In `off` it reads neither the profile nor the scorer scopes, and in `shadow` it puts the scores back before it reads them, so a missing profile or a bad `scorer_scope` cannot stop a rollback (in `shadow` the evidence step then fails and the script exits 1 after the scores are back). It prints one line, `Ranked lower: N. Put back: N. Still ranked lower: N.`, and exits 0; any failure prints `Could not recompute learned scores: …` and exits 1. `--dry-run` works on an in-memory copy of the database and writes nothing, so it also logs nothing. Run it with the mode set to `off` to confirm `Still ranked lower: 0` before swapping to an image that predates `on` (see [`config-reference.md`](../operations/config-reference.md)).

### `backfill_scored_by.py`
**Run by:** manually. No arguments.
**Manual run:** `docker compose exec -u 1000 scheduler python3 scripts/backfill_scored_by.py`

Sets `jobs.scored_by` for existing rows, classifying heuristically from `score_flag_reason` and `ai_notes`; ambiguous rows become `llm`. Idempotent. Rows with `scored_by='operator'` are left alone.

### `rename_folders.py`
**Run by:** manually. No arguments.
**Manual run:** `docker compose exec -u 1000 scheduler python3 scripts/rename_folders.py`

Renames `companies/` folders from old format (`{Company}_{date}_{time}`) to new format (`{Company}_{AbbrevTitle}_{date}_{time}`). Looks up DB for title, updates `prep_folder_path` in DB. Safe to re-run.

### `init_db.py`
**Run by:** the container entrypoint on every start. No arguments.
**Manual run:** `docker compose exec -u 1000 scheduler python3 scripts/init_db.py`

Creates `data/pipeline.db` with all tables and applies any pending migrations. Safe to re-run — a no-op once the database is at the newest migration.

## Scheduled and web-launched scripts

### `detect_rejections.py`
**Run by:** scheduler (every 30 min, job `detect-rejections`). Optional flag: `--since-days N`.
**Manual run:** `docker compose exec -u 1000 scheduler python3 scripts/detect_rejections.py [--since-days N]`

Scans Gmail for company rejection emails (sender allowlist `config.rejection_sender_allowlist`), matches each to a job at `applied`, `interview` or `offer`, and writes pending rows to `rejection_suggestions` for review at `/board/rejections-review/`. It never changes a job. It exits at once when Gmail is not configured. The first run scans the last 30 days; later runs continue from the saved position, under the rule below. `--since-days N` (1 or more, capped) rescans the last N days once, for a sender added to the allowlist after its email arrived; it reads everything it finds and changes no saved state.

**Saved position (both Gmail readers, `findajob.gmail_imap`).** The rejection check and the job-alert reader (part of triage) each keep a position in `config/gmail_state.json`. Each reads the mailbox end right after `SELECT`, before the first search, and reads nothing above it: an email that arrives during the run is read by the next one. When Gmail answers every search and gives every email, the position becomes the highest email read. On a first read, or after Gmail renumbers the mailbox, it becomes that end; without an end from the server no position is saved then, and the next run reads the last 30 days again. A reader saves only its own fields, into the state as it is at that moment, and saves nothing when another mailbox was connected during the run.

When Gmail refuses a search or an email, the reader keeps its old position (and, after a renumbering, the old validity number) and saves the UIDs it did read (`alerts_held_*`, `rejection_held_*`). Later runs search the same stretch and download only the other emails; what was found is used at once. A refused email is logged by the rejection check on each such run (`rejection_email_unreadable`). After 3 days (`HOLD_DAYS`, a chosen number, counted from the first refusal and not for each email) the position moves on to the mailbox end and one `gmail_position_moved_on` event names the reader and how many searches and emails were refused. A first rejection scan is not marked done until it is complete or those 3 days are over. A run that cannot connect or sign in changes none of this. A job-alert backfill (`--gmail-since-days`) reads everything it finds and changes neither the position nor the saved UIDs.

### `discover_companies.py`
**Run by:** scheduler (Sunday 02:00, job `discover`); also after onboarding completes. Flags: `--profile PATH` (default `candidate_context/profile.md`) and `--ntfy` / `--no-ntfy` (alerts on a failure or a cost-threshold breach, on by default).
**Manual run:** `docker compose exec -u 1000 scheduler python3 scripts/discover_companies.py`

Runs the `company_discoverer` role through `findajob.discoverer.run` and writes `candidate_context/discovered_companies.md` and `.json` (the old pair is copied to `.backups/` first). Exits 0 on success or a free-model pause, 1 on a failure. The Learned page shows the result.

### `interview_prep.py` (entry-point shim)
*Entry-point shim; implementation in `src/findajob/interview/orchestrator.py`.*

**Run by:** the board and job-page Interviewing action and the materials page's re-run button, as a detached subprocess. Args: `company title job_id`.

Writes the interview-prep notes, then the study guide and flashcard deck, and a podcast when `GEMINI_API_KEY` is set. It holds the run lock for its whole life (#1586). `--research`, before the `--`, lets it research a company that has no research and save that first; without the flag such a job stops with `reason=no_research`, and a folder that cannot be read stops with `reason=folder_unreadable` either way, before any model call ([board-lifecycle](board-lifecycle.md#interview-prep-on-a-job-without-research-1585), #1585). A stop before the first paid call records the task `succeeded`, a failure after it `failed`. A non-synthetic job whose stored posting is a fetch stand-in line or under 50 characters (`findajob.classification.posting_missing`) makes no model call: the run logs `interview_prep_error` (`reason=posting_missing`), sends one `interview_prep_failed` ntfy and returns (#1570). A failed Word step logs `interview_docx_failed` and the run carries on. A free-model pause exits 4.

### `run_speculative_research.py`
**Run by:** `POST /ingest/speculative` and `POST /speculative/regenerate/{id}`, as a detached subprocess. Arg: the `speculative_requests` id.

Runs the candidate-led briefing and the role synthesis for that request and sets its status. Safe to start again for the same request. A free-model pause leaves the request `paused` and exits 4.

## Entrypoint helpers

Run by `ops/entrypoint.sh` at container start, not by hand.

- `render_crontab.py` renders `ops/scheduled-jobs.yaml` plus the `FINDAJOB_<JOB>_SCHEDULE` and `FINDAJOB_<JOB>_ENABLED` overrides to `/app/crontab`. It runs as the app user and prints the crontab, which the entrypoint writes. A malformed YAML file, an invalid override or a timeout that is not a whole number (`s`, `m`, `h` or `d` allowed after it) exits non-zero, so the container restarts instead of running a wrong schedule.
- `seed_runtime_config.py [BASE]` creates the live config files that a fresh install needs from their `.example` files (`findajob.config_seed.seed_runtime_config`). It does nothing when they all exist.
- `resolve_timezone.py` prints the IANA zone saved in `data/timezone` for `export TZ`. It exits 1, printing nothing, when no valid zone is saved.
- `read_env_value.py --key NAME [--path FILE]` prints one value from `data/.env` (or `FILE`) without a shell, so values with special characters come out as written. It exits 1 when the file or the key is missing.
- `init_db.py` is under [Core pipeline scripts](#init_dbpy).

## Maintenance and one-off scripts

All are manual. Run them as `docker compose exec -u 1000 scheduler python3 scripts/<name>.py`. Each is safe to run again unless noted.

- `analyze_feedback.py [--notify] [--json]` (entry-point shim over `findajob.analyze_feedback`): prints the rejection analysis, with no LLM call. `--notify` also sends it by ntfy. The weekly feedback-review notification runs it with `--json`.
- `critique_review.py [--since YYYY-MM-DD] [--min-companies N] [--min-theme-companies N] [--print]` (shim over `findajob.critique_aggregator.pipeline`): collects the recruiter critiques in `companies/` and reports the resume lines that many companies flagged. It writes a dated report to `candidate_context/critique_aggregate/` (gitignored). `/tools/critique-review/` shows the same aggregate without writing the file.
- `backfill_company_tier.py`: sets `jobs.company_tier` on every row from `config/companies_of_interest.txt` (`findajob.tiers`): `tier1` for a listed company, `other` for the rest. With no such file, every row becomes `unknown`.
- `backfill_jd.py [--truncated] [--dry-run] [--rescore]`: fetches missing job descriptions for `gmail_linkedin` jobs; `--truncated` re-fetches descriptions cut at the old 8,000-character limit for every source (`--dry-run` only reports, in that mode). `--rescore` then runs `rescore_all.py`. Requests go through the RapidAPI quota gate.
- `backfill_linkedin_titles.py [--dry-run] [--limit N]`: re-fetches the real title for `gmail_linkedin` rows whose stored title is a URL or the company name, recomputes the fingerprint, and writes one `title_backfill` audit row each (#656). It also goes through the quota gate.
- `cleanup_reject_reasons.py [--dry-run]`: maps every non-canonical `jobs.reject_reason` to the canonical vocabulary (unknown values become "Other") and writes an audit row per change (`changed_by='reject_reason_cleanup_445'`). An alias key from `REJECT_REASON_ALIASES` counts as canonical.

## Measurement scripts

### `eval_learning_loop.py` (entry-point shim)
**Run by:** manually, from a checkout. It is not part of the container: `evals/learning_loop/` is not copied into the image, so in a container it exits 3 with "no made-up data … run this from a findajob checkout".
**Manual run:** `uv run python scripts/eval_learning_loop.py [flags]` (no flags prints the cost estimate and makes no AI call; without `--rates` it fetches the public OpenRouter price list, with no key).

Scores a made-up job set four ways (no history, today's feedback hint, the learning trial, hint plus trial) and writes a dated results page. The learning trial arm replays the code with the Tier 1 floor (the eval passes the Tier 1 names it reads from the made-up profile's Target Companies section); the made-up candidate's section lists three companies. The floor cannot change how many jobs each way scores right. The only count on the page it can change is the target-title "Scored lower (by any amount)" count, and it can only reduce it. The published numbers (2026-12-17) include the floor. The shim sets `JSP_BASE` to a new scratch folder before it imports anything from findajob, so it is the one script that does not take `BASE` from the environment. It also drops `NTFY_TOPIC` and `FINDAJOB_LOCATION_GATE`, and refuses with exit 2 if findajob was already imported. The harness is `findajob.evals.learning_loop.main`.

| Flag | Meaning |
|---|---|
| (none) | Print the estimate (two passes, and three with `--repeat-arm1`); no AI call. |
| `--rates IN OUT` | USD per million tokens, so the estimate runs offline. |
| `--run --max-usd N` | The paid run. `--run` needs `--max-usd`, which needs `--run`. Refused when `N` is below the run's worst case, which is printed rounded up to the next cent (that figure is always accepted). |
| `--repeat-arm1` | A third pass: way 1 scored again, to measure how far scores move between two runs. |
| `--sample-families K` `--jobs-per-family J` | A probe on K test families (and the first J jobs of each). Needs `--run`; does not publish. |
| `--replay RESULTS.json` | Recompute the learning trial from a saved published full run, with no AI calls and no key. Writes `<date>-replay.json` and the page again. The replay keeps the original run's findajob version, model and cost, and recomputes only the learning trial. |
| `--workers N` | Concurrent calls (default 4). |
| `--keep-scratch` | Keep the scratch folder. |

**Exit codes:** `0` done (or estimate printed); `2` refused (a bad flag combination, the cap below the worst case, today's results file already exists, findajob not pointed at the scratch folder); `3` a precondition failed (no made-up data, no `OPENROUTER_API_KEY`, no price for the model, an empty hint block (way 2 would equal way 1), a hint built from the history that differs from the tracked `hint_block.txt` (regenerate with `python -m findajob.evals.made_up_data`), made-up jobs that hit the prefilter (they would never reach the AI), a replay file that is not a published full run, or was scored on other made-up data than the tracked data, or names jobs that are not in it); `4` stopped at the `--max-usd` cap, aborted after 10 failed calls in a row, stopped because more than 1% of the planned calls gave no score (nothing more is started once that is so, since the run could not be published; a probe is exempt), or finished with too many unscored jobs to publish. A run that exits 4 keeps the scratch folder with `results.json` (the assembled scores) and prints its path.

It reads no instance data and writes no `cost_log` row. The instance spend ceiling does not apply, because the scratch folder has no `config/spend_ceiling.txt`; `--max-usd` is the cap, and a call starts only while spent plus the worst case of the calls in flight and of the new call stays within it. The spend shows on the OpenRouter account only. The API key is read from the process environment only. The scratch folder is removed after an estimate and after a full run that is published; a probe, a stopped or unpublished run and an error keep it, and its path is printed. The run's assembled `results.json` is written to the scratch folder before the page is rendered, so a render error loses no paid score. Before it starts, the harness (`main`) checks that BASE, the scoring, spend-ceiling and notification databases and the audit log all point into the scratch folder.

**Output:** `evals/learning_loop/results/<date>.json` for a published full run, `<date>-replay.json` for `--replay` (neither is ever overwritten), and the page `docs/evals.md`, rewritten by both. Method and sample size: [`docs/superpowers/experiments/2026-11-30-1331-eval-power.md`](../superpowers/experiments/2026-11-30-1331-eval-power.md).

## Diag scripts (`scripts/diag/`)

Run manually for debugging. Not part of normal pipeline operation.

### `debug_contacts.py`
Shows contact matching diagnostics for a batch of jobs. Useful for debugging false positive/negative company-name matches.
**Manual run:** `docker compose exec -u 1000 scheduler python3 scripts/diag/debug_contacts.py`

### `validate_resume.py`
Checks a tailored resume (or every folder under `companies/`) against the resume prompt's format rules. Args: `<resume.md|folder> [--json]`. Exits 1 when any HIGH violation is found.

### `cache_control_spike.py`
A one-off check, run from a dev checkout with `OPENROUTER_API_KEY` set, that prompt-cache control reaches an Anthropic model through the OpenRouter wrapper (#470). Not part of normal operation.

## Image check

`check_compiled_modules.py` fails when a module that importing uvicorn and the web app loads has no up-to-date compiled file. The parts uvicorn loads only when it starts serving are not checked. CI pipes it into the built image as a non-root user (`.github/workflows/ci.yml`, `docker-build-smoke`). It takes no arguments and writes nothing.

`test_prep_restart.sh <image>` checks the run lock (#1586) in a real container with no network and stand-in AI calls: a prep that `docker restart` killed is reset by one watchdog run, a live prep is not touched, and a prep killed alone is left until the program it started has ended. CI runs it in the same job. It needs Docker and removes its own container.

## Container smoke test

`scripts/test_container_integration.sh` starts a throwaway stack with empty mounts, one fixture profile and live API keys, runs triage once and checks that a scored job lands in the database. Run it on a host with Docker before cutting a release tag (see [`docs/maintainers/release-process.md`](../maintainers/release-process.md)).
