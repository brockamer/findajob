# Operations

> **New to findajob?** Start at [`../usage.md`](../usage.md). This page is the operator reference for running the stack by hand — triage, sync, prep, notifications — from a shell.

Day-to-day operation of the pipeline. The `ghcr.io/brockamer/findajob` image runs supercronic + uvicorn co-process inside one container. Setup: [`install-docker.md`](install-docker.md). Running an instance for someone else: [`data-handling.md`](data-handling.md).

**Command form:** `docker compose exec -u 1000 scheduler python3 scripts/<script>.py`

`docker compose exec` runs as root unless you pass `-u`. A command run as root can leave root-owned files (the database's `-wal` and `-shm` files, logs, prep folders) that the app cannot write until the container restarts, so pass the UID the container runs as: use your `PUID` for `1000`.

---

## Daily Workflow

The pipeline is mostly autonomous. Your job is:

1. **Morning** — check the ntfy notification and open Next steps (`/next/`)
2. **Review** — go through the new matches (score ≥ 7) with **Start deciding**
3. **Action** — on each match:
   - **Research it** → runs Phase A (company research, briefing, fit analysis) and stops at Briefing ready (~5–10 min)
   - **Pass** with a reason → rejects, logs, moves to `_rejected/`
4. **Apply** — review the briefing on the job's page and click **Write my application** to run Phase B (resume, cover letter, critique, outreach). When it finishes, review the drafted materials, then submit
5. **Track** — use **I applied**, **Interview scheduled**, **Got an offer** and **I withdrew** on the job's page as appropriate

---

## Manual Commands

### Run triage
```bash
docker compose exec -u 1000 scheduler python3 scripts/triage.py
```

### Prep a specific job
Use **Research it** on the job's page. `scripts/prep_application.py` runs only on a job the web app has already claimed (stage `prep_in_progress`); run by hand on an unclaimed job, it exits with a `prep_not_claimed` event. To prep a job from the shell, use `scripts/manual_prep.py` (see "Inject a job manually" below), which inserts the job already claimed.

### Inject a job manually

Preferred: use the `/ingest/` web form at `http://<your-host>:${FINDAJOB_MATERIALS_PORT}/ingest/` to paste a URL + JD.

CLI fallback (job file format: `company:`, `title:`, `url:`, `---`, then JD text):
```bash
docker compose exec -u 1000 scheduler python3 scripts/manual_prep.py /path/to/job.txt
```

### Fire notifications manually
```bash
docker compose exec -u 1000 scheduler python3 scripts/notify.py daily-stats
docker compose exec -u 1000 scheduler python3 scripts/notify.py health-check
docker compose exec -u 1000 scheduler python3 scripts/notify.py apply-reminder
docker compose exec -u 1000 scheduler python3 scripts/notify.py feedback-review
```

### Re-score all jobs with new scorer
```bash
docker compose exec -u 1000 scheduler python3 scripts/rescore_all.py
```
Use after changing the `job_scorer` role or switching models.

---

## Monitoring

`logs/pipeline.jsonl` lives at `/app/logs/pipeline.jsonl` inside the container,
bind-mounted from `./state/logs/` on the host. SQLite at `/app/data/pipeline.db`
(host: `./state/data/pipeline.db`).

### Check recent pipeline events
```bash
docker compose exec -u 1000 scheduler tail -f logs/pipeline.jsonl | python3 -c "import sys,json; [print(json.loads(l)) for l in sys.stdin]"
```

### Check last triage completion
```bash
docker compose exec -u 1000 scheduler bash -c 'grep "pipeline_complete" logs/pipeline.jsonl | tail -3 | python3 -c "import sys,json; [print(json.loads(l)[\"ts\"], json.loads(l).get(\"new\",0), \"new jobs\") for l in sys.stdin]"'
```

In `pipeline_complete`, `new` counts jobs stored as new: a LinkedIn alert that is waiting for its company, or set aside after giving up, is not in `new`, and one found to duplicate a job once its company is known counts in `dupes` only.

### Check for errors in last 24h
```bash
docker compose exec -u 1000 scheduler python3 scripts/notify.py health-check
```
The command prints nothing. When the check finds issues it sends one notification (to your ntfy topic and to `/notifications/`); a healthy stack sends nothing.

Or directly against the JSONL log:
```bash
docker compose exec -u 1000 scheduler bash -c 'grep -i "\"event\":\".*error\|exception\|failed\"" logs/pipeline.jsonl | tail -10'
```

### DB stats
```bash
docker compose exec -u 1000 scheduler sqlite3 data/pipeline.db \
  "SELECT stage, count(*) AS n FROM jobs GROUP BY stage ORDER BY n DESC;"
```

### Check scoring breakdown
```bash
docker compose exec -u 1000 scheduler sqlite3 data/pipeline.db \
  "SELECT score_status, count(*) FROM jobs GROUP BY score_status;"
```

---

## Common Tasks

### Add a new career-board feed
1. Find the company's career-board URL (e.g., `https://boards.greenhouse.io/newcompany`; Lever, Ashby, Workday and Gem boards work the same way)
2. For Greenhouse, verify: `curl -s "https://boards-api.greenhouse.io/v1/boards/newcompany/jobs" | python3 -m json.tool | head -20`
3. Add the URL to `config/feed_urls.txt`, optionally followed by `  # Company Name`. A bare slug is ignored.
4. Workday and Gem boards also need their source ticked at `/settings/active-sources/`; Greenhouse, Lever and Ashby run by default.
5. Triage picks it up on its next run once the source is active.

### Add a new LinkedIn search query
1. Test the query manually in LinkedIn Jobs
2. If it returns results, add to `config/jsearch_queries.txt`
3. Keep it 3–4 words. Test before adding.

### Update your profile
1. Edit `candidate_context/profile.md`
2. No restart needed — profile is read fresh on every triage + every prep

### Update a role prompt
1. `config/roles/{role_name}.md` sits inside the `./state/config` bind mount, but the image re-seeds it on every container start, so a local edit is overwritten. Edit the file in your repo clone, rebuild the image, and deploy to pick up the change.
2. The OpenRouter wrapper reads the role file (frontmatter `temperature:`, `max_tokens:`, and the default `model:`) fresh on every invocation — no restart. The model a role actually calls is set on `/settings/models/`, not in the role file (see [Change a role's model](#change-a-roles-model)).

### Change a role's model
1. Open `/settings/models/`, press **Change** on the role, pick a model from the list (or paste an id under **Advanced**) and press **Use this model**. No rebuild and no restart: the next call uses it.
2. **Undo** on the role returns it to the default, the `model:` line in its role file.
3. The choice is stored in `config/model_overrides.yaml` (see [config-reference](config-reference.md#configmodel_overridesyaml)); each role has its own entry, and there is no global model to set.

### Export feedback log for analysis
Free-text columns can shred under naive separator dumps; use `python3 -c` with `csv.QUOTE_ALL` rather than `sqlite3 -separator`.
```bash
docker compose exec -u 1000 scheduler python3 -c '
import csv, sqlite3, sys
conn = sqlite3.connect("data/pipeline.db")
rows = conn.execute("SELECT title, company, relevance_score, reject_reason, created_at FROM feedback_log ORDER BY created_at DESC").fetchall()
w = csv.writer(sys.stdout, quoting=csv.QUOTE_ALL)
w.writerow(["title","company","relevance_score","reject_reason","created_at"])
w.writerows(rows)
' > /tmp/feedback_export.csv
```

### Rename company folders to new format
```bash
docker compose exec -u 1000 scheduler python3 scripts/rename_folders.py
```
Safe to re-run — skips already-renamed folders.

---

## Web UI + Materials Viewer

The container publishes the full web UI (Next steps, All jobs, the job pages, Learned, Spending, ingest, config editor) on `FINDAJOB_MATERIALS_PORT` (default `8090`). Access at `http://<host>:<port>/` on your LAN or via reverse proxy (see [`internet-exposure.md`](internet-exposure.md)).

```bash
curl http://localhost:8090/healthz    # expect: ok
```

The web UI is the write surface: every stage change is a button on a job's page, on a Next steps card or on the decide deck. A job's page (`/jobs/<fingerprint>/`) renders its prep folder inline, Markdown styled, `.docx` as download; `/jobs/` lists every job in groups such as Ready for you, Researching and Applied.

---

## Log Rotation

`logs/pipeline.jsonl` rotates in-process at 5 MB (gzipped to `pipeline.jsonl.1.gz`; ring keeps 6 backups; entries older than 90 days pruned). The durable transition trail lives in the `audit_log` SQLite table, not in `pipeline.jsonl`. To ship long-running log history off-host, forward `pipeline.jsonl` to syslog / Loki / Datadog from the host.

---

## Stack operations

Operate the stack from the host as the user that owns the stack directory.

```bash
# Stack status
docker compose ps

# Tail container logs (supercronic + uvicorn merged on stdout)
docker compose logs -f scheduler

# Drop into a shell inside the container
docker compose exec -u 1000 scheduler bash

# Force a one-shot run of a scheduled job (does not touch supercronic)
docker compose exec -u 1000 scheduler python3 scripts/triage.py

# Recreate after editing data/.env or compose.yaml
# (config/ files are hot-reloaded — no restart needed)
docker compose up -d --force-recreate

# Pull a new image and recreate the container
docker compose pull && docker compose up -d

# Verify auth gate after every deploy (exit non-zero = take the stack down)
docker compose exec -u 1000 scheduler python -m findajob.web.verify_auth

# Stop the stack
docker compose down
```

The scheduler inside the container is **supercronic**. Schedules are declared in `ops/scheduled-jobs.yaml` and rendered to `/app/crontab` by `scripts/render_crontab.py` at entrypoint. Per-job env overrides: `FINDAJOB_<JOB>_SCHEDULE` / `FINDAJOB_<JOB>_ENABLED`.

---

## Notifications

Every notification is stored in the `notifications` table and shown at `/notifications/`. With a topic set in `NTFY_TOPIC` in `data/.env`, it is also pushed to ntfy; with none, it stays in the app only. For initial setup (registering a topic, installing the phone app), see [`../getting-started/notifications.md`](../getting-started/notifications.md).

Five kinds are `scripts/notify.py` commands, described below: four on a schedule and `send-raw` by hand. The rest are sent by the pipeline when something happens:

- **Prep and study:** a briefing or the drafted materials are ready; prep failed or paused; interview prep ready, failed or paused; a study guide or flashcards failed; a podcast ready or failed.
- **Intake and inbox:** a company-discovery run finished; Gmail sign-in failed; a rejection email was detected; waitlisted jobs at a company you just rejected, withdrew from, or were turned down by.
- **Spend and models:** the spend ceiling is near or reached; a model is unavailable; a job search service is paused (`rapidapi_quota_paused`).

`NOTIFICATION_KINDS` in `src/findajob/notifications/ntfy.py` is the authoritative list.

### `daily-stats` — Morning summary
**Schedule:** 06:15 daily (15 min after triage's completion window).

One push, "findajob — good morning!", with counts: jobs ranked in the last 24h, strong matches waiting, jobs flagged but not started, applications ready to send, applications submitted, jobs you passed on, applications where the company said no, and total jobs tracked.

### `health-check` — Pipeline health
**Schedule:** 07:00 daily.

Sends one message listing whatever it finds, and nothing when all is well. The checks, grouped:

- **Recent runs (last 25h):** triage did not complete or was terminated; the watchdog did not run; error events in `pipeline.jsonl`; jobs scored with no score.
- **Feeds:** a source that returned no jobs in any run but produced jobs earlier in the week; dead company job boards (a Greenhouse, Lever or Ashby board that returned 404, a Workday board that answered 404 or 422, a Gem board that was not found): one **NOTE**, once, when findajob moved a board to its new address, and one **WARN**, once, for a board it could not repair; a board dead for 7 days or more whose latest lookup is still unreachable gets the **WARN** too, if a search found it dead in the last 2 days (see [`../troubleshooting.md`](../troubleshooting.md)).
- **Config:** a hard-reject rule that also matches a phrase in the profile's Target Role section; a malformed `prefilter_rules.yaml`.
- **Host:** low free memory or heavy swap use.
- **Queue:** jobs in `manual_review` with no score, or a large `manual_review` backlog; target-company jobs scored 3–6 in the last 7 days.
- **Prep folders:** duplicate or orphan folders in `companies/`; a job stuck in `prep_in_progress` for over an hour; a `prep_folder_path` that points nowhere; a stage that does not match its folder.

The checks are in `src/findajob/notifications/health_check.py`.

### `apply-reminder` — Daily nudge
**Schedule:** 06:00 daily.

Rotating motivational quip + a reminder to submit one application today.

### `feedback-review` — Rejection-pattern alert
**Schedule:** Sunday 08:00.

Fires only when there are at least 10 rejects of real jobs (synthetic jobs and rejects whose job is gone are not counted). Prompts you to review rejection patterns and adjust scoring or profile.

When at least one new job from the last 7 days looks like jobs you passed on, the message adds one sentence. In the default `shadow` mode it reads `findajob is learning from the jobs you turn down. This week it would have ranked N new jobs lower because they look like ones you passed on for "<reason>". It isn't acting on this yet.` With `FINDAJOB_LEARNED_ADJUSTMENT=on` it reads `findajob ranked N new jobs lower because they look like ones you passed on for "<reason>".` and counts only jobs that are lowered right now. The reason is the one named most often among the jobs you turned down that those new jobs resemble. The sentence goes out only when the message itself does (10 or more rejects) and a reason can be named, and `FINDAJOB_LEARNED_ADJUSTMENT=off` removes it. A database that cannot answer leaves the sentence out and logs `learning_summary_unavailable`.

To review manually:
```bash
docker compose exec -u 1000 scheduler python3 -c '
import csv, sqlite3, sys
conn = sqlite3.connect("data/pipeline.db")
rows = conn.execute(
    "SELECT reject_reason, count(*) AS n FROM feedback_log GROUP BY reject_reason ORDER BY n DESC"
).fetchall()
w = csv.writer(sys.stdout, quoting=csv.QUOTE_ALL)
w.writerow(["reject_reason", "n"]); w.writerows(rows)
'
```

### `send-raw` — Arbitrary notification
**Manual only.**

```bash
docker compose exec -u 1000 scheduler python3 scripts/notify.py send-raw "My Title" "My message body"
```

Useful for testing ntfy connectivity or sending one-off alerts from other scripts.

### Schedule summary

| Notification | Schedule |
|---|---|
| `apply-reminder` | 06:00 daily |
| `daily-stats` | 06:15 daily |
| `health-check` | 07:00 daily |
| `feedback-review` | Sunday 08:00 |
| `send-raw` | Manual only |

### Customizing

Notification modules live in `src/findajob/notifications/`. To add a new notification:

1. Add a module in `src/findajob/notifications/` (follow the pattern of existing ones).
2. Register the subcommand in `src/findajob/notifications/cli.py`.
3. Add the kind to `NOTIFICATION_KINDS` in `src/findajob/notifications/ntfy.py`.
4. Add a new entry to `ops/scheduled-jobs.yaml` if scheduled.

---

For a full reference of all pipeline scripts and their arguments, see [`../architecture/scripts.md`](../architecture/scripts.md).
