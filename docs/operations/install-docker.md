# Docker Install

> **New here?** Start at [`Getting started`](../getting-started/README.md) — it sequences prerequisites → install → configure in order.

This is the install + operations guide for running findajob from the prebuilt `ghcr.io/brockamer/findajob` image via Docker Compose. The release process (tagging, GHCR image builds, version scheme) is documented at [`docs/maintainers/release-process.md`](../maintainers/release-process.md).

## Who this is for

- You have a Docker host reachable on a LAN or VPN.
- You have [Dockge](https://github.com/louislam/dockge) installed (or docker compose CLI access).
- You want to run findajob from the prebuilt image at `ghcr.io/brockamer/findajob` rather than building from source.

## Supported platforms

findajob is supported on **Linux Docker hosts** (any distro running native Docker Engine on a native filesystem — ext4, xfs, btrfs, zfs, overlay, tmpfs). The pipeline is a long-running batch process that writes to SQLite in WAL mode; this requires the bind-mount layer to honor POSIX file-locking semantics correctly.

**Docker Desktop on macOS and Windows is not supported.** Both ship bind mounts through gRPC-FUSE / VirtioFS / 9p, which have known incompatibilities with SQLite WAL mode and can corrupt `pipeline.db` mid-write (#625). The container's entrypoint emits a stderr warning at startup when it detects a non-native filesystem under `state/data/`, but it will still try to run — corruption is observed in practice but does not always reproduce immediately.

If you want to run findajob on a Mac or Windows machine, host it inside a **Linux VM** (any hypervisor) and install Docker Engine inside the VM. The bind mount then sits on the VM's native ext4 (or equivalent) and works correctly.

## Prerequisites on the Docker host

- Docker Engine 24+ and Docker Compose v2
- (Optional) A Gmail account, if you want to ingest LinkedIn and other job-alert emails. See [gmail.md](../getting-started/gmail.md) for the post-deploy walkthrough.

## Configuration and secrets

See [config-reference.md](config-reference.md). API keys and personal config end up in `state/data/.env` (mode 0600). findajob reads that file itself when the container starts; Docker Compose does not read it, so it does not need to be readable by the user who runs `docker compose`.

## 1. Create the stack directory

Pick any directory for your stack — Docker Compose's bind mounts are relative to wherever `compose.yaml` lives, so the location is your choice:

- Linux server: a system path such as `/srv/findajob-<you>/` (will need `sudo`).
- Anywhere under your home directory works too — pick what fits your other Docker stacks.

> If you're on macOS or Windows, your Docker host needs to be a Linux VM, not Docker Desktop — see [Supported platforms](#supported-platforms) above. Then choose a stack directory *inside the VM*.

```bash
# Replace <stack-dir> with your chosen path, e.g. /srv/findajob-<you> or ~/docker/findajob-<you>
mkdir -p <stack-dir>
```

If you placed the stack in a system path like `/srv/`, prefix the `mkdir` with `sudo` and follow up with `sudo chown $(id -u):$(id -g) <stack-dir>` so your user (rather than root) owns it. Skip both for paths under your home directory.

Do not make the `state/` subdirectories. The first start creates them under `<stack-dir>/state/` and gives them to `PUID:PGID`.

Replace `<you>` with a short user tag.

## 2. Drop in the compose template and env

```bash
cd <stack-dir>/
curl -fsSL -o compose.yaml https://raw.githubusercontent.com/brockamer/findajob/main/ops/compose.yaml.example
curl -fsSL -o .env https://raw.githubusercontent.com/brockamer/findajob/main/ops/stack.env.example
```

Edit `.env` to taste — at minimum set `FINDAJOB_TZ` and `FINDAJOB_MATERIALS_PORT`. `FINDAJOB_IMAGE_TAG` defaults to `latest`, the newest release. The template also carries:

- `FINDAJOB_WEB_URL` and `FINDAJOB_MATERIALS_BASE_URL`: the URL you type into a browser to reach this stack. Notification links use `FINDAJOB_WEB_URL`; unset, set to the shipped placeholder or set to an invalid value, they point at `http://localhost:8090`. Connect OpenRouter sends the browser back to this address, and a Gmail setup link starts with it, so it must be the one you type; with it unset or invalid, the return address comes from the request. The template ships `https://findajob-handle.example.com`, so replace that value. Set both to the same URL.
- `FINDAJOB_TRIAGE_TIMEOUT`: seconds before a triage run is stopped (default `7200`).
- `FINDAJOB_TRIAGE_SCHEDULE`, commented out: replaces the triage cron expression. See [Multi-tenant hosts](#multi-tenant-hosts-staggering-scheduled-jobs).

The `TZ` in `compose.yaml` (`UTC` unless you set `FINDAJOB_TZ`) is the default until you finish onboarding; the
timezone you pick there, or later at `/settings/timezone/`, is saved to `state/data/timezone` and applies at once,
to the pages and to the schedule. No restart is needed. If a scheduled job is running, the schedule changes when it
ends.

## 3. Populate `state/`

There are two `.env` files in a findajob deployment with different roles
— don't conflate them:

- **`./.env`** (next to `compose.yaml`, populated in step 2 above) —
  read by Docker Compose itself for `${VAR}` interpolation in
  `compose.yaml`. Holds the image tag, port, timezone, UID/GID and
  schedule overrides. It does not hold the basic-auth pair.
- **`./state/data/.env`** — bind-mounted into the container with the rest
  of `state/data/`; findajob loads it when it starts (Compose does not read
  it, and `compose.yaml` has no `env_file:`). Holds API keys (`OPENROUTER_API_KEY`,
  `RAPIDAPI_KEY`), `NTFY_TOPIC`, the basic-auth pair
  (`FINDAJOB_AUTH_USER` / `FINDAJOB_AUTH_PASS`), and similar runtime secrets.

You do not make `state/data/.env`. findajob creates it (mode 0600) the first time
setup saves a value, such as the sign-in pair or your OpenRouter key. You hand-edit
it only to rotate keys or to set an option from [config-reference.md](config-reference.md).
Keep it mode 0600 and owned by the user the container runs as (`PUID`); findajob
keeps it 0600 on every save. If that user cannot read it, the container stops at
start with a message naming the file. [`data/.env.example`](https://github.com/brockamer/findajob/blob/main/data/.env.example)
documents every key.

The variables in `state/data/.env` are not in the container's environment
config, so `docker inspect` does not show them, and a command you start with
`docker exec` does not see them either. Run such a command through the
loader, which reads the file first:

```bash
docker compose exec -u 1000 scheduler python3 -m findajob.env_exec -- <command>   # your PUID for 1000
```

The pipeline scripts under `/app/scripts/` that use keys or tunables (triage,
prep, interview prep, find-contacts, rescore, the JD and title backfills, company discovery,
speculative research, the watchdog and `notify.py`) and
`python -m findajob.web.verify_auth` read the file themselves and need no
wrapper.

`PUID` and `PGID` belong in `compose.yaml` or the stack's `.env`, not in
`state/data/.env`: the entrypoint uses them before it reads that file. After
editing `state/data/.env` by hand, restart with `docker compose up -d
--force-recreate`; a plain `up -d` does not notice a change to a file Compose
does not read.

`NTFY_TOPIC` is empty until you set it. Until then, notifications appear only on `/notifications/`; nothing is sent to ntfy.

Other files under `state/`:

- `state/config/*.yaml|.txt|.json` — personal config files. See [config-reference.md](config-reference.md) for each file's purpose.
- `state/candidate_context/profile.md` + `master_resume.md` — your candidate profile. See [`candidate_context/profile.md.example`](https://github.com/brockamer/findajob/blob/main/candidate_context/profile.md.example).

> **First-time deployers can stop here.** The remaining `state/` files
> (`profile.md`, `master_resume.md`, `target_companies.md`,
> `prefilter_rules.yaml`, etc.) are produced by the first-run onboarding
> interview in step 7 below — you don't write them by hand.

### HTTP Basic Auth (required for internet-exposed instances)

If your stack is reachable from the public internet (any non-VPN deployment),
add these to `state/data/.env` to gate the entire web UI behind HTTP Basic
Auth (#327):

```
FINDAJOB_AUTH_USER=<your username>
FINDAJOB_AUTH_PASS=<a strong password>
```

The username cannot contain a colon (`:`): HTTP Basic Auth sends
`username:password` and splits it at the first colon.

VPN-only / LAN-only instances can skip this — the perimeter is the gate.
See [`internet-exposure.md`](internet-exposure.md) for the full threat model.

If you leave both unset, the onboarding page asks you to choose a username and
password, and the form needs a one-time setup token. The container prints the
token at startup:

```bash
docker compose logs scheduler | grep FINDAJOB_SETUP_TOKEN
```

A new token is generated on every restart, so use the most recent line.

### What the entrypoint does automatically

The container image's entrypoint handles these on every start — you do not
run any of these commands manually:

- Creates `state/data/pipeline.db` with the full schema if it's missing.
  Idempotent: no-op on populated DBs (#116, #117).
- Seeds tracked config files (`roles/`, `tool_prompts/`,
  `scoring_schema.json`, `model_pricing.yaml`, `reference.docx`,
  `strip-bookmarks.lua`, and the `*.example` templates) into
  `state/config/` on every start — these are always overwritten so image
  updates propagate on `docker compose up`. `roles/` includes the
  `podcast_formats/` and `user_prompts/` subdirectories, and
  `model_pricing.yaml` holds the rates of the models called outside OpenRouter
  (podcast audio). An in-app restore runs the same copy after it swaps the
  state in. Your personal config files
  (`jsearch_queries.txt`, `feed_urls.txt`, etc.) are left alone because
  they don't exist in the bundled set.

Fill in your personal config files above and run `docker compose up -d` —
no manual schema init.

### Materials viewer port

Set `FINDAJOB_MATERIALS_PORT` in your stack `.env` to a free host port (default `8090`).
Each stack on the same host must use a unique port number.

```
FINDAJOB_MATERIALS_PORT=8090
```

The container publishes the viewer at `http://<docker-host>:<port>/`. On a LAN or the perimeter VPN
this is reachable from any device. The web UI is the write surface: you research, apply, set aside
and pass on jobs from it. A job's page shows its prep-folder contents under the step that
made them, renders Markdown inline, and offers `.docx` files for download.

The viewer has one top bar with Next steps, All jobs, Learned and the Setup menu. `/` opens
Next steps, the list of what needs you; `/jobs/` lists every job in groups with counts.
The old board pages and the materials index redirect to the matching list for now; setting
`FINDAJOB_CLASSIC_PAGES=1` in `data/.env` brings them back at their own addresses
([`config-reference.md`](config-reference.md)). Then open `/board/dashboard` for the board or
`/materials/` for the drafts; the top bar does not link to them.

```bash
# Quick smoke test after first deploy
curl http://<deployment-host>:8090/healthz    # expect: ok
```

All jobs (`/jobs/`) covers every job in the database, 50 rows at a time, with a search box,
sorts, and filters.

## 4. Configure Gmail integration (optional)

If you want findajob to ingest LinkedIn (and other) job-alert emails from your Gmail, follow [`gmail.md`](../getting-started/gmail.md) after the stack is up. The pipeline runs cleanly without Gmail integration — Greenhouse / Ashby / Lever direct fetches and RapidAPI LinkedIn search cover most ingestion volume.

## 5. Deploy

Via Dockge: click **Deploy**. Via CLI: `docker compose up -d`.

## 6. Verify the stack is reachable

```bash
docker compose logs -f scheduler
# You should see supercronic print its crontab and wait.

curl http://<docker-host>:<FINDAJOB_MATERIALS_PORT>/healthz
# Expected: ok
```

If `/healthz` returns `ok`, the container is up. The pipeline isn't
producing notifications yet — that needs step 7.

## 7. First-run onboarding

The first time you open the web UI, even at the bare URL, you are redirected to `/onboarding/`.

**Sign in.** If no `FINDAJOB_AUTH_USER` / `FINDAJOB_AUTH_PASS` pair is set, the first page asks you to choose a username and a password. It also asks for the one-time setup token from the startup log (see [HTTP Basic Auth](#http-basic-auth-required-for-internet-exposed-instances)). Your browser then asks you to sign in with them.

**Connect OpenRouter.** OpenRouter runs every AI call. Click **Connect OpenRouter**. You sign in to OpenRouter or make an account, and findajob saves the key. On a plain `http` address, OpenRouter cannot send the browser back; the page then shows a code for you to paste. You can instead paste a key by hand ([`api-keys.md`](../getting-started/api-keys.md), also in-app at `/docs/getting-started/api-keys`). A new account has no credit. Add credit at OpenRouter, or click **Use free models** to try findajob first ([Free mode](config-reference.md#configfree_modeyaml); the page shows a privacy note before it turns on).

**RapidAPI key (optional).** A RapidAPI key adds LinkedIn and Indeed search. Without it, Greenhouse, Ashby and Lever feeds and Gmail alerts still work. A Gemini key (optional) enables interview-prep podcasts.

**Run the interview.** Click **Start interview**. It is a 60 to 90 minute chat. findajob asks about your background, target role, exclusions and writing voice. The session is saved on the server: close the tab any time and use **Resume interview** on `/onboarding/`. When the chat has produced your config, a **Finalize** button appears below it. Click it. findajob checks the output, writes the config files and runs the first company discovery. Errors are shown as they are; fix them and send again. The interview costs a few dollars, or nothing with free models on ([cost guide](../getting-started/cost.md)).

**Last pages.** After Finalize:

1. **Feed check** (`/onboarding/feed-check/<session>/`) tests that the job-board feeds from your interview resolve. It never blocks you.
2. **Timezone.** The timezone you confirm is saved to `state/data/timezone`. It applies at once and replaces `FINDAJOB_TZ`.
3. **Spend ceiling.** A monthly limit. You can skip it and set it later at `/settings/spend-ceiling/`.
4. **Feed config.** Shown only when the feed you chose needs a key that is not saved yet. You enter the key and run a live test.
5. **Gmail** (optional). IMAP and a Google app password, so findajob reads job-alert emails. Later: `/config/gmail/`. The mailbox owner can enter their own password through a single-use setup link ([gmail.md](../getting-started/gmail.md)).
6. **LinkedIn connections** (optional). Upload your `Connections.csv` so outreach drafts can name real contacts. Later: `/settings/connections/`. This last page writes `data/.onboarding-complete` and opens Next steps.

The next scheduled triage run (00:00 in the container's timezone) ingests the first jobs.

## 8. Send a test notification

```bash
docker compose exec -u 1000 scheduler python3 /app/scripts/notify.py health-check   # your PUID for 1000
# A healthy stack prints nothing and sends nothing. On a fresh stack that
# has not run triage yet, the check finds "pipeline_complete not seen" and
# sends one notification.
```

Finalize sets `NTFY_TOPIC` in `state/data/.env` from your interview. Until then,
the topic is empty and notifications appear only on `/notifications/`.

## Driving the pipeline

Once the scheduler is running, your daily workflow happens in the web UI. Open
`http://<host>:<FINDAJOB_MATERIALS_PORT>/` in a browser; it opens Next steps.
Its first card lists your new matches: **Start deciding** goes through them, and
**Research it** asks for materials on the ones you want. Research it runs Phase A only
(company research, briefing, fit analysis) and stops at Briefing ready. Open the job's
page and click **Write my application** to run Phase B (resume, cover
letter, critique, outreach). When prep completes, choose **I applied**, then
track the job through **Interview scheduled**, **Got an offer**, **I withdrew** or
**They passed**. **Later** and **Pass** handle deferred and rejected jobs. Every click writes to
the DB in the same request — no polling delay.

`scripts/watchdog.py` runs every 10 min and cleans up work that died or was never decided:

- A prep run that a restart or an out-of-memory kill stopped is reset in the next run. An interview prep run stopped that way is marked failed in the next run.
- A job stuck in `prep_in_progress` for more than 60 min is reset. A stuck Phase A prep returns to `scored` so you can research it again; a stuck Phase B prep returns to `briefing_ready` and keeps its briefing.
- A `briefing_ready` job left undecided for 14 days returns to `scored`, with its briefing kept (`FINDAJOB_BRIEFING_READY_WINDOW_DAYS` changes the window; `0` turns the reset off).
- Interview prep, speculative research, podcast and study-guide or flashcard runs that are stuck past their time limit are marked failed. An interview prep run that is still working at its limit is left until 120 minutes, then stopped. The limits are `KIND_TIMEOUT_MINUTES` and `INTERVIEW_PREP_HARD_CAP_MINUTES` in `src/findajob/background_tasks.py`.
- A folder in `companies/` that no job or speculative research names and that is over 2 hours old moves to `companies/.stale/`.

## Tag pinning strategy

`FINDAJOB_IMAGE_TAG` in your `.env` controls which image Docker Compose pulls. The default is `latest`, the newest release.

| Value | Mutability | Use when |
|---|---|---|
| `latest` | moving (advances when a release is published) | **Default.** The newest release. |
| `edge` | moving (advances after every merge to `main`) | The newest commit on `main`, published after every merge. It has not been through a release and can break. Use it only to try changes before they ship. Most installs should stay on `latest` or pin a version such as `v0.39.1`. |
| `vX.Y.Z` (immutable) | immutable | You specifically want to freeze a stack on a known image (e.g., during an active job-hunt push where you can't afford surprises). |
| `main-<sha>` | immutable (one per `main` commit) | Precise pinning or bisecting when diagnosing a regression. |

Switching between tags is a one-line `.env` edit followed by `docker compose pull && docker compose up -d`.

## Multi-tenant hosts: staggering scheduled jobs

If you run multiple findajob instances on the same Docker host, the daily `triage` cron in every stack defaults to `00:00` in the container's TZ. Same-TZ stacks fire `triage.py` at the *exact same instant*, simultaneously hitting RapidAPI / Gmail / OpenRouter — risking quota exhaustion and host CPU spikes.

The image reads its supercronic schedule from `ops/scheduled-jobs.yaml` (baked into the image). Per-job env-var overrides in your stack's `.env` let you stagger schedules without forking the YAML:

| Override | Effect |
|---|---|
| `FINDAJOB_<JOB>_SCHEDULE="<cron>"` | Replace the schedule for one job (e.g., shift triage to 00:30 PT) |
| `FINDAJOB_<JOB>_ENABLED="false"` | Disable a single job for this stack |

`<JOB>` is the upper-cased YAML key with `-` → `_`. So `triage` reads `FINDAJOB_TRIAGE_SCHEDULE` / `FINDAJOB_TRIAGE_ENABLED`; `notify-apply` reads `FINDAJOB_NOTIFY_APPLY_SCHEDULE` / `FINDAJOB_NOTIFY_APPLY_ENABLED`.

A schedule is five cron fields (`30 0 * * *`), made of numbers, `*`, ranges, lists, steps and three-letter month or day names, or one of `@hourly`, `@daily`, `@weekly`, `@monthly`, `@yearly`. A timeout such as `FINDAJOB_TRIAGE_TIMEOUT` is a whole number, with an optional `s`, `m`, `h` or `d`. If the stack's `.env` or `compose.yaml` holds anything else, the container stops at start-up with a message that names the setting. The same mistake in `state/data/.env` is skipped with a log line, and the default applies.

Example for two stacks with the same timezone on one host:

```env
# stack-a/.env — keeps default
# (no override needed)

# stack-b/.env — shifts triage by 30 min
FINDAJOB_TRIAGE_SCHEDULE=30 0 * * *
```

Do the same for any other job that does heavyweight network or LLM work (`discover` is the other big one). Lightweight jobs (`watchdog`, `notify-*`) don't need staggering — they're DB reads + ntfy pushes.

The full job list lives at `ops/scheduled-jobs.yaml` in the repo. To inspect what your running container actually scheduled: `docker exec <container> cat /app/crontab` (the rendered output).

## Multi-tenant hosts: one set of API keys per instance

Give every instance its own API keys: `OPENROUTER_API_KEY`, `RAPIDAPI_KEY` and, if you set it, `GEMINI_API_KEY`. Never copy `state/data/.env` from one instance to another. The same applies to a whole `state/` directory, which carries the `.env`, and to a backup made before backups left credentials out. A backup from `/settings/backup/` carries no credentials, and restoring it keeps the target instance's own keys (see [Restore from backup](restore.md#credentials-are-not-in-a-backup)). When you clone one instance's `state/` into another, replace the keys afterwards.

findajob does not enforce this. Nothing in the code detects a key that two instances share, so the operator carries the obligation. Instances that share a key share its usage, its spend and its exposure. One leaked key exposes every instance that holds it, and the provider's usage report cannot tell the instances apart.

To check a host, print a short digest of each key. The command below never prints a key. Replace `<stack-a> <stack-b>` with every stack directory on the host:

```bash
for k in OPENROUTER_API_KEY RAPIDAPI_KEY GEMINI_API_KEY; do
  for d in <stack-a> <stack-b>; do
    v=$(sed -n "s/^$k=//p" "$d/state/data/.env" | head -n1 | tr -d "\"'")
    [ -n "$v" ] && printf '%s %s %s\n' "$k" "$(printf %s "$v" | sha256sum | cut -c1-12)" "$d"
  done
done | sort
```

Two lines with the same key name and the same digest mean those two instances share a key. Rotate the key on one of them (see [Rotating an API key](#rotating-an-api-key)) and run the command again. A key that an instance does not set prints no line.

## Operating an existing stack

### Rotating an API key

To replace the OpenRouter or RapidAPI feed key (`RAPIDAPI_KEY` — canonical; or legacy per-adapter var `JOBS_API14_KEY`, #414) on an already-onboarded stack, you have two options:

**Option A — Web UI (recommended):**

1. Visit `/onboarding/` in a browser.
2. In Step 1, click **Change keys**, then paste the new values.
3. Click **Save keys**. findajob checks the OpenRouter key (and the
   RapidAPI key, when you give one) with the provider, then writes the
   new values to the stack's `data/.env` atomically, readable only by
   findajob. An optional field you leave blank keeps its saved value.

The web app uses the new key at once; the pipeline uses it from its next
scheduled run. No restart is needed. Saving keys does not back up the old
`data/.env` — keep the old key at the provider until the new one works.

**Option B — SSH (operator-side):**

Useful when the web UI is unreachable or you need to rotate keys on
behalf of another stack. Edit `data/.env` server-side
and bounce the stack:

```bash
ssh <deployment-host>
cd <stack-dir>/
sudo sed -i 's|^OPENROUTER_API_KEY=.*|OPENROUTER_API_KEY=sk-or-v1-NEW...|' state/data/.env
sudo docker compose up -d --force-recreate
```

Never `cat` or echo the `.env` to your terminal — copy + edit server-side only.
Repeat for `RAPIDAPI_KEY` as needed. Stacks with the legacy
per-adapter var `JOBS_API14_KEY` can rotate it
the same way — it still works as fallback (#414).

### API-key env vars

`RAPIDAPI_KEY` is the canonical RapidAPI key var. The legacy per-adapter name
`JOBS_API14_KEY` is still accepted as fallback (#414);
renaming to `RAPIDAPI_KEY` is optional.

### Active sources

`config/active_sources.txt` controls which adapters run on each pipeline
cycle. Manage it from `/settings/active-sources/` — the page reads
`REGISTERED_ADAPTERS` directly so newly-registered adapters appear
automatically.

---

## Updating

Before running `docker compose pull && docker compose up -d`:

1. Check the [latest GitHub Release](https://github.com/brockamer/findajob/releases/latest) for an "⚠️ Action required before upgrade" section at the top of the notes.
2. If the section is present, follow each linked PR's migration notes before pulling.
3. If the section is absent, a straight pull-and-up is safe:
   ```bash
   cd <stack-dir>/
   docker compose pull
   docker compose up -d
   ```
   Or click **Pull** + **Deploy** in Dockge.

The "Action required" section is driven by PRs labeled `migration-required` (see [`docs/maintainers/release-process.md`](../maintainers/release-process.md) for the criteria). If a release has no such PRs in its range, the section won't appear.

You do not need to update on every release: a stable stack can skip versions and move to the latest in one step. Releases are announced in [CHANGELOG.md](https://github.com/brockamer/findajob/blob/main/CHANGELOG.md).

### Automatic updates with Watchtower

If your compose stack runs Watchtower and it watches the `scheduler` service, a new release is pulled and the container recreated at Watchtower's next poll after the release, with no action from you. Watchtower polls every 24 hours unless you set `--interval` (or `WATCHTOWER_POLL_INTERVAL`), in seconds. Watchtower is watching the service when the scheduler service does **not** carry this label:

    com.centurylinklabs.watchtower.enable: "false"

Automatic updates skip the "Action required" check above, so a stack that pins a release tag (see [Tag pinning strategy](#tag-pinning-strategy)) should carry that label and update by hand.

**Optional: an "Update now" button on Next steps.** To trigger an update on demand instead of waiting for Watchtower's poll, enable Watchtower's HTTP API and tell findajob about it:

1. Start Watchtower with `--http-api-update`, a token via `WATCHTOWER_HTTP_API_TOKEN`, and `--http-api-periodic-polls` (so scheduled polling still runs).
2. Set two env vars on the findajob container: `FINDAJOB_WATCHTOWER_HTTP_URL` (for example `http://watchtower:8080`) and `FINDAJOB_WATCHTOWER_HTTP_TOKEN` (the same token).
3. When both are set and an update is available, the new-version card on Next steps shows an **Update now** button. It asks Watchtower, which runs outside the container, to pull and recreate the findajob image only.

### Optional tuning: RapidAPI multi-page

Operators on PRO tier can raise per-query page counts via env vars in `data/.env`:

- `JOBS_API14_MAX_PAGES=3` (or up to 5) — `JobsApi14Adapter` multi-page LinkedIn fetch (#414 PR2)
- `JSEARCH_NUM_PAGES` no longer does anything: JSearch is not a job source any more.

Each additional page is one billed RapidAPI request; both default to 1 (pre-#414 behavior). See [`api-keys.md` → Pagination tuning](../getting-started/api-keys.md) for the cost math.

## Rolling back locally

If a pull broke your stack and you need to get back to a working state immediately:

1. Edit `.env` to pin to a prior immutable tag, e.g.,
   ```
   FINDAJOB_IMAGE_TAG=vX.Y.Z
   ```
   Available tags are listed at https://github.com/brockamer/findajob/releases.
2. Re-deploy:
   ```bash
   docker compose pull
   docker compose up -d
   ```
3. Report the regression via a GitHub issue so the shared `:latest` tag can be pointed back at a good release (the upstream maintainer's call — see [release-process.md Rollback section](../maintainers/release-process.md#rollback)).

A local rollback via `.env` pin doesn't affect other users on `:latest`.

## Troubleshooting

- Container fails to start: `docker compose logs scheduler` usually points at the issue.
- Supercronic prints "schedule invalid": a crontab syntax error. Check `ops/scheduled-jobs.yaml` for the canonical schedule, or `docker exec <container> cat /app/crontab` for the rendered version after env-var overrides.
- Container restart-loops with "render_crontab: FATAL": malformed `ops/scheduled-jobs.yaml`, missing required field, or an unrecognized `FINDAJOB_<JOB>_ENABLED` value (must be `true`/`false`/`1`/`0`/`yes`/`no`). Logs name the offending job.
- Gmail ingestion silently disabled: revisit configuration at /config/gmail/ — see [gmail.md](../getting-started/gmail.md).
- For anything else, open an issue at https://github.com/brockamer/findajob/issues.
