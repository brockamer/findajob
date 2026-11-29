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

Lists every event type ever emitted. Common ones: `pipeline_complete`, `pipeline_started`, `jobs_fetched`, `adapter_failed`, `scoring_complete`, `manual_job_ingested`, `prep_started`, `prep_complete`, `prep_failed`, `prep_subprocess_failed`, `prep_validation_failed`, `prep_failed_reset`, `watchdog_run`.

To find events of one type, last 25 hours:

```bash
jq -c 'select(.event == "pipeline_complete")' state/logs/pipeline.jsonl | tail -5
```

### Health check

Runs inside the container:

```bash
docker compose exec scheduler python3 /app/scripts/notify.py health-check
```

The command prints nothing. A healthy stack sends nothing either. When the check finds issues it sends one notification (to your ntfy topic and to `/notifications/`) with one line per issue. See §"Health check alert reference" below for what each alert means.

---

## Symptom index

### "No new jobs appearing on the Dashboard"

Triage runs at 00:00 local time and writes a `pipeline_complete` event on success.

```bash
jq -c 'select(.event == "pipeline_complete")' state/logs/pipeline.jsonl | tail -3
```

**No recent events?** Scheduler isn't firing — check `docker compose logs scheduler` for supercronic output, verify the compose service is up.

**Events present but no new jobs?** A source is silent. The health check's "silent feed failure" alert tells you which one. Causes by source:

- **RapidAPI (`jobsapi`)**: key missing, quota exhausted, `config/jsearch_queries.txt` empty/malformed, or the key's account isn't subscribed to the API. A `jobsapi_403` event with `body_excerpt` containing `"not subscribed"` means the RapidAPI account that owns the key has no active subscription on the API listing. Fix: log into <https://rapidapi.com>, open the API listing (e.g. <https://rapidapi.com/Pat92/api/jobs-api14>), click **Subscribe to Test** → **BASIC** (free).
- **Gmail**: IMAP login failing → the Google app password was revoked or your 2FA settings changed. Generate a new app password and re-save it at `/config/gmail/` (see [`getting-started/gmail.md`](getting-started/gmail.md)).
- **Greenhouse / Lever / Ashby**: a `config/feed_urls.txt` slug 404s when a company removes its careers board, silently dropping that one company from the funnel while the rest of the source keeps working. The daily health check's **WARN: N feed URL(s) 404'd last triage** alert (see the alert reference below) names the dead slug(s); fix or remove them in `/config/` → `feed_urls.txt`, then re-confirm at `/settings/feed-urls/` → **Verify feed URLs**.

### "Jobs are scoring 0 or not scoring at all"

First, smoke-test the OpenRouter wrapper from inside the container:

```bash
docker compose exec scheduler python3 -c "from findajob.llm.openrouter import complete; print(complete(role='job_scorer', prompt='hi', max_tokens=8).text)"
```

**HTTP 401 / 402 / no balance?** Either the OpenRouter API key is missing/expired or the account has no balance. Check `data/.env` for `OPENROUTER_API_KEY=`.

**Response works but jobs score null?** Health check will report `INFO: N jobs scored None`. Common cause: LLM timeout — the scoring loop falls back to `None` when the LLM errors. Retry by rerunning triage.

**Score 5 for jobs without a JD is normal** — Stage 2 of the prefilter deterministically scores 5 when no JD is present, because there's nothing for the LLM to score. Not a bug.

**Score 2 with Flag reason `location_mismatch`** — the location gate (#1217) found a US state, country or non-US region in the posting's location that `config/target_locations.txt` does not cover, so no LLM was called. If a job you want was filtered out, add its state or country to the file at `/config/` (a commute area that crosses a state line needs one line per state). To turn the gate off and keep the file, set `FINDAJOB_LOCATION_GATE=off` in `data/.env`. If no job ever scores 2 although the file exists, look for a `location_gate_off` event in `logs/pipeline.jsonl`: it names the line the gate cannot read. Details: [config/target_locations.txt](operations/config-reference.md#configtarget_locationstxt).

### "Prep is stuck in 'Prep in Progress'"

Prep normally finishes in 3–5 minutes. If a job stays in `prep_in_progress` beyond 60 minutes, the watchdog rolls it back automatically. A stuck Phase A prep returns to `scored`; a stuck Phase B prep (after Continue prep) returns to `briefing_ready` and keeps its briefing.

```bash
jq -c 'select(.event == "watchdog_run")' state/logs/pipeline.jsonl | tail -5
```

**Cause of the stuck prep** is usually in `pipeline.jsonl` — look for a `prep_failed`, `prep_validation_failed`, or `prep_subprocess_failed` event near the `prep_started` entry:

```bash
jq -c 'select(.event | test("prep"))' state/logs/pipeline.jsonl | tail -10
```

Common causes: Anthropic API rate limit, Perplexity rate limit, pandoc conversion failure on the `.docx` step. Pandoc / `find_contacts.py` subprocess failures roll the stage back to `scored` immediately and emit `prep_subprocess_failed` (#495); the prep folder is preserved with a `.failed_subprocess` sentinel containing the cmd, returncode, and stderr tail for inspection.

### "A job shows 'Briefing ready (N days)' but is back in the scored list"

After Flag for Prep, a briefing waits for you to choose Continue prep or Reject. If you do not choose within the decision window (14 days by default, set by `FINDAJOB_BRIEFING_READY_WINDOW_DAYS` in `data/.env`; `0` turns it off), the watchdog returns the job to `scored`. The briefing is kept. Open it from the dashboard link and choose Continue prep or Reject there, or use Flag for Prep on the dashboard: either one brings the briefing back without running the research again or paying for it twice.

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

Look for `gmail_fetched` dropping to zero or error events. Fix it by generating a new Google app password and re-saving it at `/config/gmail/` — see [`getting-started/gmail.md`](getting-started/gmail.md) for the 2FA + app-password procedure.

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
| **ERROR: triage was terminated (SIGTERM)** | Nightly triage was killed mid-run, usually by supercronic timeout | Investigate the job taking too long; raise the container-level timeout |
| **WARN: pipeline_complete not seen in last 25h** | Triage didn't complete overnight | Check scheduler logs; verify supercronic is running |
| **WARN: watchdog_run not seen in last 25h** | The 10-min watchdog cron never fired | Same as above |
| **ERRORS: N error events in log** | Any event with `error` / `exception` / `failed` fired | Read the alert for the first three; grep `pipeline.jsonl` for more |
| **INFO: N jobs scored None (likely LLM timeout)** | Scoring LLM errored mid-batch | Usually transient; re-triage if it persists |
| **WARN: N source(s) returned 0 jobs despite producing jobs in last 7d** | A feed silently broke | Check the named source — API key, quota, config file |
| **WARN: N feed URL(s) 404'd last triage: `ats/slug`, …** | One or more ATS feed-URL slugs returned 404 — the company took down its careers board or the slug is stale. Unlike the row above, the source keeps producing jobs from its *other* slugs, so only that one company silently drops out of the funnel | Correct or remove the named slug(s) in `config/feed_urls.txt` (edit via `/config/`); re-confirm with **Verify feed URLs** at `/settings/feed-urls/` |
| **WARN: low memory — N MB available** | Container is memory-starved | Increase host RAM, or reduce parallelism in config |
| **WARN: high swap usage — N/M MB used** | Swap over 50% utilized | Same — investigate memory pressure |
| **WARN: N null-score jobs in manual_review (scorer failure — check OpenRouter / pipeline.jsonl)** | Jobs were shunted to review because scoring returned null | Smoke-test the OpenRouter wrapper (above); inspect `pipeline.jsonl` for `score_failed` events |
| **WARN: N real-flag jobs in manual_review backlog** | Queue growing past threshold | Triage the Review tab; tune profile if scorer is flagging too much |
| **WARN: N target-company jobs scored 3–6 in last N days (potential mis-scores)** | Scorer rated Tier 1 company jobs low | Review each; if you disagree, add to profile's Tier 1 list and rescore |
| **WARN: N prefilter rule(s) hard-reject a phrase your Target Role asks for: `category: pattern`, …** | A `hard_rejects` rule in `prefilter_rules.yaml` matches a phrase in the profile's Target Role(s) section, so a job with that phrase in its title scores 1 before the LLM ever runs — no `context_suppressors` pattern covers the match | Edit or remove the named rule at `/config/`, or reword the Target Role section if the rule should stay |
| **WARN: prefilter_rules.yaml unreadable — target-role overlap check skipped** | `prefilter_rules.yaml` itself is malformed (bad YAML, wrong shape) — the same break that keeps the live prefilter from loading, so the target-role overlap check above can't run either | Fix `prefilter_rules.yaml` at `/config/` (bad YAML syntax or a `hard_rejects`/`context_suppressors` entry not shaped as expected) |

---

<details markdown="1">
<summary><strong>For advanced users: audit_log, manual re-triage</strong></summary>

### Reading `audit_log` in `pipeline.db`

Every stage transition writes to `audit_log`. The table is useful for reconstructing what happened to a specific job.

```bash
docker compose exec scheduler sqlite3 /app/data/pipeline.db \
  "SELECT changed_at, job_id, field_changed, old_value, new_value, changed_by FROM audit_log ORDER BY changed_at DESC LIMIT 20"
```

For one job by fingerprint:

```bash
docker compose exec scheduler sqlite3 /app/data/pipeline.db \
  "SELECT a.changed_at, a.field_changed, a.old_value, a.new_value, a.changed_by
     FROM audit_log a JOIN jobs j ON a.job_id = j.id
    WHERE j.fingerprint = '<fp>'
    ORDER BY a.changed_at"
```

### Manually re-triaging

```bash
docker compose exec scheduler python3 /app/scripts/triage.py
```

Fetches from every source, dedupes, scores, writes. Takes 5–15 minutes depending on how many new listings surfaced.

### Rescoring with a changed profile

After editing `profile.md`, rescore existing rows:

```bash
docker compose exec scheduler python3 /app/scripts/rescore_all.py
```

Only rescores jobs still in `scored`, `manual_review` or `enriched` that have JD text — won't touch jobs you've already actioned on.

### Reading a single value from `data/.env`

Use the helper instead of bash-sourcing the file:

```bash
docker compose exec scheduler /app/scripts/read_env_value.py --key NTFY_TOPIC
```

`bash -c 'set -a; . data/.env; set +a; printf %s "$KEY"'` looks tempting but silently fails on values containing shell metacharacters — a path like `/srv/example/state` is treated as a command and exits `Permission denied` while the surrounding script still appears to "succeed". The helper parses values literally and exits non-zero on missing key or missing file.

</details>
