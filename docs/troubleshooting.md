# Troubleshooting

When something's wrong, read the logs first, check the health check second, then work through the symptom index.

If you're just getting started, see [`getting-started/README.md`](getting-started/README.md). If you're looking for the daily workflow, see [`usage.md`](usage.md).

---

## Reading the logs first

### Live pipeline activity

```bash
docker compose logs scheduler --tail 200 -f
```

Shows everything the container has done recently: triage runs, scoring, watchdog wake-ups, prep subprocesses, ntfy pings.

### Structured event log

One JSON object per line at `state/logs/pipeline.jsonl`. Every major pipeline action writes a structured event. From the host:

```bash
jq -r '.event' state/logs/pipeline.jsonl | sort -u
```

Lists every event type ever emitted. Common ones: `pipeline_complete`, `pipeline_started`, `jobs_fetched`, `adapter_failed`, `scoring_complete`, `manual_job_ingested`, `prep_started`, `prep_complete`, `prep_failed`, `prep_subprocess_failed`, `prep_validation_failed`, `prep_failed_reset`, `watchdog_run`, `watchdog_prep_signalled`, `watchdog_prep_killed`, `watchdog_prep_extended`, `watchdog_interview_prep_extended`, `watchdog_interview_prep_unstoppable`, `watchdog_stranded_prep_reset`, `watchdog_prep_row_error`, `watchdog_ended_prep`, `watchdog_ended_prep_unproven`, `prep_run_lock_unavailable`.

To find events of one type, last 25 hours:

```bash
jq -c 'select(.event == "pipeline_complete")' state/logs/pipeline.jsonl | tail -5
```

### Health check

Runs inside the container:

```bash
docker compose exec -u 1000 scheduler python3 /app/scripts/notify.py health-check   # your PUID for 1000
```

The command prints nothing. A healthy stack sends nothing either. When the check finds issues it sends one notification (to your ntfy topic and to `/notifications/`) with one line per issue. See §"Health check alert reference" below for what each alert means.

---

## Symptom index

### "No new jobs appearing in New"

Triage runs at 00:00 local time and writes a `pipeline_complete` event on success.

```bash
jq -c 'select(.event == "pipeline_complete")' state/logs/pipeline.jsonl | tail -3
```

**Paused?** Check Settings → Pause search. While the search is paused the scheduled triage skips its run; look for `triage_skipped_paused` in the log.

**No recent events?** Scheduler isn't firing — check `docker compose logs scheduler` for supercronic output, verify the compose service is up.

**Events present but no new jobs?** A source is silent. The health check's "silent feed failure" alert tells you which one. Causes by source:

- **RapidAPI (`jobsapi`)**: key missing, quota exhausted, `config/jsearch_queries.txt` empty/malformed, the key's account isn't subscribed to the API, or the quota guard paused searches (`rapidapi_quota_guard_tripped` in `logs/pipeline.jsonl`); they open again when the plan's month turns. A `jobsapi_403` event with `body_excerpt` containing `"not subscribed"` means the RapidAPI account that owns the key has no active subscription on the API listing. Fix: log into <https://rapidapi.com>, open the API listing (e.g. <https://rapidapi.com/Pat92/api/jobs-api14>), click **Subscribe to Test** → **BASIC** (free).
- **A source you listed never runs**: the name in `config/active_sources.txt` is a retired source or a typo, and `logs/pipeline.jsonl` has an `adapter_unknown` event (`Skipped <name>: findajob no longer supports this source.` or `Skipped <name>: findajob has no source with this name.`). A retired source that has a successor (`jsearch` → `jobs-api14`) is swapped at the start of the next triage run when the stack has a RapidAPI key that passes the Jobs API check; the swap writes an `adapter_replaced` event and a `config_changes` row (lever `active_sources`, `changed_by='retired_source_upgrade'`), and the Active sources page tells the user once, with nothing for them to do. Without a working key, or when the key check can't run (searches paused), the file is left alone, triage logs `adapter_replace_skipped` with the reason, and the daily health check tells the operator. Any other skipped name is ignored and reported in the health check only. To undo a swap, untick Jobs API at `/settings/active-sources/`.
- **Gmail**: IMAP login failing → the Google app password was revoked or your 2FA settings changed. Generate a new app password and re-save it at `/config/gmail/` (see [`getting-started/gmail.md`](getting-started/gmail.md)).
- **Greenhouse / Lever / Ashby / Workday / Gem**: a `config/feed_urls.txt` line goes dead when a company removes its careers board, silently dropping that one company from the funnel while the rest of the source keeps working. A Greenhouse, Lever or Ashby slug answers 404. A Workday tenant or site answers 404 or 422 when it is gone or has moved to another server (the `wdN` part of the address). A Gem board that no longer exists is reported as not found. When a Greenhouse, Lever or Ashby board answers 404, triage looks for the company's new board and switches the line itself when exactly one live board carries the company's own name; the next daily health check sends one **NOTE: findajob moved {company}'s job board to its new address** (to undo it, put the old line back in `config/feed_urls.txt`; findajob does not repeat a move you undid). A board it cannot repair, and every Workday or Gem board, gets one **WARN: {company}'s job board at {address} was not found, and findajob couldn't find a new address for it** (see the alert reference below), once, not every day; correct or remove the line in `/config/` → `feed_urls.txt`. Re-confirm the fix at `/settings/feed-urls/` → **Verify feed URLs**, which checks every Greenhouse, Lever, Ashby, Workday and Gem line.

### "findajob couldn't resume your search"

The user pressed **Resume search** and saw "findajob couldn't resume your search. Try again in a minute. If it still doesn't work, tell whoever runs findajob for you." The search is still paused.

```bash
jq -c 'select(.event == "search_pause_resume_failed")' state/logs/pipeline.jsonl | tail -3
```

The event's `reason` is the error that stopped the delete. The usual cause is `config/search_pause.json` being a folder, or a file the app user can't delete (wrong owner or a read-only `config/`). Remove it as the app user (for example `docker compose exec -u 1000 scheduler rm /app/config/search_pause.json`, with your PUID for 1000), or have the user press **Pause search** and then **Resume search** again after fixing the owner. A file removed by hand logs no `search_resumed`, so the next morning's health check may warn once that triage hasn't run.

If **Pause search** shows "findajob couldn't pause your search", look for the `search_pause_failed` event:

```bash
jq -c 'select(.event == "search_pause_failed")' state/logs/pipeline.jsonl | tail -3
```

The event's `reason` is the error that stopped the write. The usual cause is `config/search_pause.json` being a folder, or a `config/` folder the app user can't write to (wrong owner or read-only). Fix the owner or remove the folder, then press **Pause search** again.

### "Jobs are scoring 0 or not scoring at all"

First, smoke-test the OpenRouter wrapper from inside the container:

```bash
docker compose exec -u 1000 scheduler python3 -m findajob.env_exec -- python3 -c "from findajob.llm.openrouter import complete; print(complete(role='job_scorer', prompt='hi', max_tokens=8).text)"
```

**HTTP 401 / 402 / no balance?** Either the OpenRouter API key is missing/expired or the account has no balance. Check `data/.env` for `OPENROUTER_API_KEY=`. (Use your `PUID` for `1000`; a plain `docker compose exec` does not see the keys in `data/.env`, so the command goes through `findajob.env_exec`.)

**Response works but jobs score null?** The job lands in `manual_review` with no score, and the health check reports `WARN: N null-score jobs in manual_review`. Each failed scoring call logs one of two events in `pipeline.jsonl`: `score_error` (with `reason` `null_score` when the model returned no score, `empty_output` for an empty reply, or the OpenRouter error kind such as `network` or `rate_limit`; an unexpected error carries `error` instead), or `score_validation_failed` when the reply did not match the scoring schema. Triage retries recent null-score jobs at the end of each run, so rerunning triage is the fix once the cause is gone.

```bash
jq -c 'select(.event == "score_error" or .event == "score_validation_failed")' state/logs/pipeline.jsonl | tail -5
```

**Score 5 for jobs without a JD is normal** — Stage 2 of the prefilter deterministically scores 5 when no JD is present, because there's nothing for the LLM to score. Not a bug.

**Score 2 with Flag reason `location_mismatch`** — the location gate (#1217) found a US state, country or non-US region in the posting's location that `config/target_locations.txt` does not cover, so no LLM was called. If a job you want was filtered out, add its state or country to the file at `/config/` (a commute area that crosses a state line needs one line per state). To turn the gate off and keep the file, set `FINDAJOB_LOCATION_GATE=off` in `data/.env`. If no job ever scores 2 although the file exists, look for a `location_gate_off` event in `logs/pipeline.jsonl`: it names the line the gate cannot read. Details: [config/target_locations.txt](operations/config-reference.md#configtarget_locationstxt).

**`search_settings_unreadable` in `logs/pipeline.jsonl`** — config/search_settings.yaml could not be read, so its search settings and extra matching entries are off until it is fixed; findajob is using the built-in defaults. Repeat-spotting then uses only the built-in lists, so a job ingested while the file is broken is compared without your added short forms and places. The event's `error` field says what failed (`yaml` for a parse error, `not_a_mapping` when the top level is not a mapping). Fix the file at `/config/`; the next run reads it again. **`search_settings_entry_skipped`** names one key (`key`) and why it was skipped (`reason`): a value of the wrong type, a short form that is not one word, a short form that repeats a built-in, or a key the file does not know. The rest of the file still applies. Details: [config/search_settings.yaml](operations/config-reference.md#configsearch_settingsyaml).

### "Prep is stuck in 'Prep in Progress'"

Prep normally finishes in 3–5 minutes. A run that a restart or an out-of-memory kill stopped is returned by the next watchdog run, within about 10 minutes; queued jobs wait 10 minutes more when two or more runs stopped. Start the job again when you want it: findajob does not restart it. If a job stays in `prep_in_progress` beyond 60 minutes, the watchdog rolls it back automatically. A stuck Phase A prep returns to `scored`; a stuck Phase B prep (after Write my application) returns to `briefing_ready` and keeps its briefing.

```bash
jq -c 'select(.event == "watchdog_run")' state/logs/pipeline.jsonl | tail -5
```

When prep fails, the notice (on `/notifications/` and on ntfy) says in plain words whether the research or the application stopped and what to do next. The codes and paths are in `pipeline.jsonl`.

**Cause of the stuck prep** is usually in `pipeline.jsonl` — look for a `prep_failed`, `prep_validation_failed`, or `prep_subprocess_failed` event near the `prep_started` entry:

```bash
jq -c 'select(.event | test("prep"))' state/logs/pipeline.jsonl | tail -10
```

Common causes: an OpenRouter error (rate limit, no balance, a model outage) or a pandoc conversion failure on the `.docx` step. Every prep model call goes through OpenRouter. A pandoc failure in Phase A rolls the stage back to `scored` immediately and emits `prep_subprocess_failed`; the prep folder is preserved with a `.failed_subprocess` sentinel containing the command, return code and stderr tail for inspection. A pandoc or `find_contacts.py` failure in Phase B emits `prep_phase_b_failed` and returns the job to `briefing_ready`.

### "A job shows 'Briefing ready (N days)' but is back in the scored list"

After Research it, a briefing waits for you to choose Write my application or Pass. If you do not choose within the decision window (14 days by default, set by `FINDAJOB_BRIEFING_READY_WINDOW_DAYS` in `data/.env`; `0` turns it off), the watchdog returns the job to `scored`. The briefing is kept. Open the job's page: it reads Briefing ready again. Choose Write my application, which continues from the kept briefing without running the research again or paying for it twice, or choose Pass.

```bash
jq -c 'select(.event == "briefing_ready_stale_reset" or .event == "briefing_resurfaced")' state/logs/pipeline.jsonl | tail -5
```

### "The `/ingest/` web form isn't saving jobs"

Web form at `http://<your-host>:${FINDAJOB_MATERIALS_PORT}/ingest/` is the primary manual-ingest path.

```bash
jq -c 'select(.event | test("ingest"))' state/logs/pipeline.jsonl | tail -5
```

Look for `manual_job_ingested` (success). A submission that matches an existing job is not inserted again. Common causes of silent failure: `pipeline.db` is read-only (fix mount permissions), the URL is unparsable (malformed or blocked), the DB path in the container doesn't match the bind mount.

### "Gmail isn't ingesting job alerts"

Gmail uses IMAP with a Google app password (configured at `/config/gmail/`). Ingestion fails if the app password is revoked or your Google 2FA settings change — there is no OAuth token to expire.

```bash
jq -c 'select(.event | test("gmail"))' state/logs/pipeline.jsonl | tail -5
```

Each fetch logs `gmail_messages_found` with a `count`; a count of zero over several days, or `gmail_auth_failed`, `gmail_connection_error` or `gmail_parse_error` events, point at the problem (`gmail_skipped` means Gmail is not configured). Fix a login failure by generating a new Google app password and re-saving it at `/config/gmail/` — see [`getting-started/gmail.md`](getting-started/gmail.md) for the 2FA + app-password procedure.

### "Onboarding finalize fails with 402 PaymentRequired"

The onboarding interview's **Finalize** button triggers a 1-token verification call against your OpenRouter key. If the account has zero credit, that call returns 402 and the route surfaces HTTP 402 with a recovery message.

**No config files are written on a 402.** The smoke check runs before the commit step, so the interview session stays in its pre-finalize state — your captured blocks are still on the session row, and a second click runs from a clean slate.

**Recovery flow:**

1. Add prepaid credit at <https://openrouter.ai/credits>.
2. Return to the same `/onboarding/interview/{session_id}` URL (the session row is untouched).
3. Click **Finalize** again. The verification call succeeds and the config files commit atomically.

If you instead see a 400 with "OpenRouter rejected the key when we tried to verify it," that's 401 (bad key) or 429 (throttled) — fix via **Change keys** on `/onboarding/` rather than a credit top-up.

### "The container won't start"

```bash
docker compose logs scheduler
```

Typical failures on first boot:

- **Mount path mismatch**: `compose.yaml` references a `state/` subdirectory that doesn't exist. Create the missing dir and restart.
- **Permission denied writing to mount**: `chown -R` the `state/` tree to the UID the compose file uses (`PUID` / `PGID`, default 1000).
- **Image not pulled**: `docker compose pull` then `docker compose up -d`.
- **Port collision**: `${FINDAJOB_MATERIALS_PORT}` already in use — change in `.env` and restart.

---

## Health check alert reference

`notify.py health-check` sends one notification, with one line per issue. Paraphrased alerts and what they mean:

| Alert | What triggered it | Typical fix |
|---|---|---|
| **ERROR: triage was terminated (SIGTERM)** | A `pipeline_terminated` event: the nightly triage run was stopped, usually by the `timeout` wrapper in the schedule (`FINDAJOB_TRIAGE_TIMEOUT`, default 7200 seconds) | Find out what made the run slow; raise `FINDAJOB_TRIAGE_TIMEOUT` in the stack `.env` and run `docker compose up -d` |
| **WARN: pipeline_complete not seen in last 25h** | Triage didn't complete overnight | Check scheduler logs; verify supercronic is running |
| **WARN: findajob couldn't read config/search_pause.json, so it treats your search as paused. Resume it under Settings → Pause search to fix this.** | `config/search_pause.json` exists but can't be read (bad JSON, a missing or future date, a folder), so the scheduled search, discovery and reminders skip (`search_pause_unreadable` in the log). While the search is paused the health check does not warn about triage or the review backlog | Press **Resume search** at `/settings/pause/`; if that fails, see "findajob couldn't resume your search" above |
| **WARN: watchdog_run not seen in last 25h** | The 10-min watchdog cron never fired | Same as above |
| **ERRORS: N error events in log** | An event in the last 25 hours has `error` in its name or an `error`, `exception` or `failed` field | Read the first three in the alert; grep `pipeline.jsonl` for more |
| **WARN: N source(s) returned 0 jobs across all runs in the last 25h despite producing jobs in the last 7d** | A feed silently broke. A RapidAPI source the quota guard has paused is not flagged, but a guard fault (`rapidapi_quota_guard_fault`) is | Check the named source: API key, quota, config file |
| **NOTE: findajob moved {company}'s job board to its new address, {new} (it was {old}). To undo it, put the old line back in config/feed_urls.txt.** | A Greenhouse, Lever or Ashby board answered 404 and triage found exactly one live board carrying the company's own name, then rewrote the line (a `config_changes` row, `changed_by='board_repair'`). Sent once | Nothing to do. To undo, put the old line back in `config/feed_urls.txt` (edit via `/config/`); findajob will not move it again |
| **WARN: {company}'s job board at {address} was not found, and findajob couldn't find a new address for it, so no jobs from {company} come in. Correct or remove the line in config/feed_urls.txt.** (a line with no stated company reads `WARN: The job board at {address} was not found, … so no jobs from it come in. …`) | A job board in `config/feed_urls.txt` could not be found and findajob could not repair it: nothing live under the company's name, a live board whose name does not match, two matches, a Workday or Gem board (no address to look up), a move you undid, or a board dead for 7 days or more whose latest lookup is still `unreachable`. That last cause includes a new address findajob found but could not write to `config/feed_urls.txt` (file permissions): check the file's owner and mode. Sent once per dead board, and again only after the board has answered and died again, or its line was removed and later added back. Only that one company drops out of the funnel; the source keeps producing jobs from its *other* boards. The user sees one line on `/settings/feed-urls/`, "findajob can't reach {company}'s job board right now, so jobs from {company} may not show up for a while." (nothing when the line has no stated company) | Correct or remove the line in `config/feed_urls.txt` (edit via `/config/`). Re-confirm with **Verify feed URLs** at `/settings/feed-urls/`, which checks Greenhouse, Lever, Ashby, Workday and Gem lines |
| **WARN: N prefilter rule(s) hard-reject a phrase your Target Role asks for: `category: pattern`, …** | A `hard_rejects` rule in `prefilter_rules.yaml` matches a phrase in the profile's Target Role(s) section, so a job with that phrase in its title scores 1 before the LLM ever runs, and no `context_suppressors` pattern, and no exception of that rule (`rule_exceptions`), covers the match | Edit or remove the named rule at `/config/`, or reword the Target Role section if the rule should stay |
| **ERROR: findajob can't read your title rules, so it isn't scoring new jobs. …** (or *your list of excluded employers*, or both) | `config/prefilter_rules.yaml` or `config/excluded_employers.yaml` can't be used: bad YAML, a wrong shape, or a pattern that does not compile, alone or together with the others (an inline flag such as `(?i)`, or one group name used twice). Triage then scores nothing and logs one `scoring_skipped` event with `reason` `rules_unreadable` and the `files`. The jobs stay at stage `enriched`. The target-role overlap check above is skipped too | Open Next steps: the card names the entry when it can, and its button opens the file at `/config/`, which refuses a save that still can't be used. The next triage run scores the waiting jobs |
| **NOTE: findajob switched Google Jobs (jsearch) to Jobs API (jobs-api14) in config/active_sources.txt.** | Triage replaced a retired source with its successor in the last 25 hours (`adapter_replaced`); the stack's RapidAPI key passed the Jobs API check first | Nothing to do. To undo, untick Jobs API at `/settings/active-sources/` |
| **WARN: config/active_sources.txt still lists jsearch (Google Jobs, shut down) … could not switch it to jobs-api14 (Jobs API): <reason>.** | The swap was not made: no `RAPIDAPI_KEY` (a key set only as `JSEARCH_API_KEY` does not carry over), or the Jobs API key check failed (for example, the account is not subscribed to Jobs API). The reason comes from the latest `adapter_replace_skipped` event, or names the step when an `adapter_replace_failed` event shows the swap itself failed | Set a working `RAPIDAPI_KEY` in `data/.env` and run `docker compose up -d`; the next triage makes the swap |
| **WARN: Couldn't check the job search connection this run. It will try again next run.** | A retired source is still listed and its swap waits, because the key check for the replacement could not run this time (the RapidAPI quota guard had searches paused, or could not read its usage record) | Nothing; the next triage checks the key again and makes the swap if it works |
| **WARN: config/active_sources.txt lists X, which findajob no longer supports; it is ignored.** | A retired source with no successor | Pick another source at `/settings/active-sources/` |
| **WARN: "name" in config/active_sources.txt is not a source findajob knows; it is ignored.** | A name no source has, such as a typo | Remove it at `/settings/active-sources/` (saving writes only known names) |
| **WARN: no source in config/active_sources.txt is searched, so this stack finds no new jobs.** | Every name in the list is retired or unknown, or the file is present with no name in it (the Active sources page was saved with nothing ticked) | Tick at least one source the stack should use at `/settings/active-sources/` and save |
| **WARN: Jobs API has no RapidAPI key, so it searches nothing.** | Jobs API is ticked but has no key (`RAPIDAPI_KEY`; a key set only as `JSEARCH_API_KEY` does not carry over) | Set `RAPIDAPI_KEY` in `data/.env` and run `docker compose up -d` |
| **WARN: RapidAPI refused N Jobs API search(es) in the last 25h** | `jobsapi_403` events: RapidAPI answered 403, usually because the account is not subscribed to Jobs API or the key is wrong | Subscribe to Jobs API on RapidAPI, or correct `RAPIDAPI_KEY` |
| **WARN: RapidAPI did not accept RAPIDAPI_KEY in the last 25h** | `rapidapi_key_refused` events: RapidAPI answered 401 (the key is wrong, revoked or rotated). Each source logs it once a run; the line says whether Jobs API searches found nothing and whether LinkedIn job descriptions could not be read | Copy the current key from your RapidAPI account into `RAPIDAPI_KEY` in `data/.env`; the next triage reads it |
| **WARN: findajob couldn't read your list of active sources, so it skipped the check for sources that aren't searched.** | `config/active_sources.txt` exists but can't be read (permissions, or not UTF-8 text) | Fix the file's owner and mode, or save the list again at `/settings/active-sources/` |
| **WARN: low memory — N MB available of M MB** | Container is memory-starved | Increase host RAM, or reduce parallelism in config |
| **WARN: high swap usage — N/M MB used** | Swap over 50% utilized | Same: investigate memory pressure |
| **WARN: N null-score jobs in manual_review (scorer failure — check OpenRouter / pipeline.jsonl)** | Jobs were shunted to review because scoring returned null | Smoke-test the OpenRouter wrapper (above); inspect `score_error` events in `pipeline.jsonl` |
| **WARN: N real-flag jobs in manual_review backlog (threshold: 100)** | Queue growing past threshold | Work through the Check this one list in All jobs; tune profile if scorer is flagging too much |
| **REVIEW: N target-company job(s) scored 3-6 in last 7d:** | Scorer rated jobs from a company in the Tier 1 section of `config/target_companies.md` low (still in `scored` or `manual_review`) | Review each; if you disagree with the score, rescore it |
| **WARN: N duplicate company folder set(s):** | Several folders in `companies/` share the same company, title and date prefix | Keep the folder the job's `prep_folder_path` points to; the extra copies are leftovers |
| **WARN: N folder(s) in companies/ with no matching DB record:** | A top-level folder in `companies/` that no job's `prep_folder_path` points to and that no speculative research (a job's `speculative_briefing_folder`, or a request that is not trashed) names | Inspect the named folders. The watchdog moves old orphans to `companies/.stale/` |
| **WARN: N job(s) stuck in prep_in_progress >1h:** | A prep run stopped without resetting its job | The watchdog rolls it back; see "Prep is stuck" above |
| **WARN: N job(s) have prep_folder_path pointing to missing dir:** | A job's recorded prep folder no longer exists on disk, in its recorded place or under the current `companies/` | Restore the folder from a backup if you need its contents |
| **WARN: N job(s) with stage/folder location mismatch** | A job in `applied`, `not_selected`, `waitlisted` or `rejected` whose folder is not in the matching `_applied/`, `_waitlisted/` or `_rejected/` directory | Move the folder to match the stage |

The alert strings above are the ones `src/findajob/notifications/health_check.py` emits; that file is the authoritative list.

---

<details markdown="1">
<summary><strong>For advanced users: audit_log, manual re-triage</strong></summary>

### Reading `audit_log` in `pipeline.db`

Every stage transition writes to `audit_log`. The table is useful for reconstructing what happened to a specific job.

The commands in this section pass `-u 1000`: use your `PUID` for `1000`. Run as root (a plain `docker compose exec`), even a read that is the first to open the database can leave root-owned `-wal` and `-shm` files beside `pipeline.db` that the app cannot write until the container restarts.

```bash
docker compose exec -u 1000 scheduler sqlite3 /app/data/pipeline.db \
  "SELECT changed_at, job_id, field_changed, old_value, new_value, changed_by FROM audit_log ORDER BY changed_at DESC LIMIT 20"
```

For one job by fingerprint:

```bash
docker compose exec -u 1000 scheduler sqlite3 /app/data/pipeline.db \
  "SELECT a.changed_at, a.field_changed, a.old_value, a.new_value, a.changed_by
     FROM audit_log a JOIN jobs j ON a.job_id = j.id
    WHERE j.fingerprint = '<fp>'
    ORDER BY a.changed_at"
```

### Manually re-triaging

```bash
docker compose exec -u 1000 scheduler python3 /app/scripts/triage.py
```

Fetches from every source, dedupes, scores, writes. Takes 5–15 minutes depending on how many new listings surfaced.

### Rescoring with a changed profile

After editing `profile.md`, rescore existing rows:

```bash
docker compose exec -u 1000 scheduler python3 /app/scripts/rescore_all.py
```

Only rescores jobs still in `scored`, `manual_review` or `enriched` that have JD text — won't touch jobs you've already actioned on.

### Reading a single value from `data/.env`

Use the helper instead of bash-sourcing the file:

```bash
docker compose exec -u 1000 scheduler /app/scripts/read_env_value.py --key NTFY_TOPIC
```

`bash -c 'set -a; . data/.env; set +a; printf %s "$KEY"'` looks tempting but silently fails on values containing shell metacharacters — a path like `/srv/example/state` is treated as a command and exits `Permission denied` while the surrounding script still appears to "succeed". The helper parses values literally and exits non-zero on missing key or missing file.

</details>
