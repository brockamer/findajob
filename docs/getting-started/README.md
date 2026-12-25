# Getting started

This page is a map. Read it top to bottom; each numbered link is a stop on the way to a running pipeline. The full walkthrough is spread across a few files on purpose — each one focuses on a single thing you have to do once.

Allow ~2 hours end-to-end: ~20 minutes setup (install + API key signups), a 60–90 minute in-app onboarding interview, then ~15 minutes for the first triage to complete.

---

## 1. Install → [`install-docker.md`](../operations/install-docker.md)

findajob runs as one Docker container on a Linux host you operate (Docker 24+ with Compose v2). The guide covers the stack directory, the compose template and `.env`, first start and sign-in. You also need an OpenRouter account (and optionally a RapidAPI key and a Gemini key); [`api-keys.md`](api-keys.md) walks through the sign-ups. Phone notifications through an ntfy topic are optional and are set up in [`notifications.md`](notifications.md).

## 2. Configure → in-app interview (or manual)

After the container is up, open `http://<your-host>:${FINDAJOB_MATERIALS_PORT}/` in a browser. A fresh stack 307s straight into `/onboarding/`.

If the stack has no sign-in yet, the page first asks you to set the login password. When the stack asks for a one-time setup token, copy it from the container log (`docker compose logs scheduler | grep FINDAJOB_SETUP_TOKEN`); [`install-docker.md`](../operations/install-docker.md) covers both. Then come three numbered steps, with a few short setup pages between the interview and the last step:

**Step 1 — API keys.** Collects your OpenRouter (required), RapidAPI (optional, for LinkedIn / Indeed search) and Google Gemini (optional, for interview-prep podcasts) keys. **Connect OpenRouter** signs you in (or creates a free account) and saves the key for you. If the account has no credit yet, **Use free models** runs part of findajob on OpenRouter's free models ([Free models](api-keys.md#free-models-optional)). The sign-up walkthrough is at [`api-keys.md`](api-keys.md). Keys are stored in your instance's `data/.env`. The findajob project never receives them: the code has no telemetry and no phone-home. Whoever runs the instance can read them. If someone else runs yours, or you run one for someone else, see [Data handling for operator-run instances](../operations/data-handling.md).

**Step 2 — Run the interview.** Once Step 1 is saved, a "Start interview" button enables. Clicking it opens a chat surface inside findajob where you have a structured 60–90 minute conversation with an LLM (Claude Sonnet 5.5, billed against your own OpenRouter key). Server-side persistent: close the tab anytime and the index page surfaces a "Resume your interview" affordance. When the LLM finishes emitting your config blocks, a green Finalize button appears — click it and findajob writes your files, runs initial company discovery, and moves on to the setup pages below.

**Feed check.** findajob checks that each job-board feed your interview listed is reachable and lists the ones it could not verify. It never blocks you: Continue is always there.

**Timezone.** Confirm the timezone that daily runs and displayed times use. You can change it later at `/settings/timezone/`.

**Spend ceiling.** Set a monthly limit on LLM spend, or skip. See [`cost.md`](cost.md#capping-the-spend).

**Feed setup (only when needed).** If an active feed needs its own API key, a walkthrough page collects it before you continue.

**Gmail-config gate (optional).** Configure IMAP credentials so findajob can ingest LinkedIn / Indeed / etc. job-alert emails directly, plus auto-detect ATS rejection emails (#362). Click **Save** (it runs the connection test); once the status pill shows **Authorized**, click **Continue →**. Continue refuses until a test has passed. Click **Skip for now** if you don't want Gmail ingestion — it's always opt-out. See [`gmail.md`](gmail.md) for the 2FA + app-password walkthrough.

**Step 3 — Upload LinkedIn connections.** The terminal step; it writes the `data/.onboarding-complete` sentinel. Upload your `Connections.csv` from a LinkedIn data export — findajob uses it to find people in your network at companies a job was posted by, and drafts outreach. Skippable; the explainer on the page walks through the export procedure. Headers are validated strictly against the canonical LinkedIn shape, so if your export has a `Notes:` preamble at the top, delete those lines before uploading (the error message reminds you). On upload or Skip, you land on Next steps.

With free models on, the interview costs nothing, and the page says so. On paid models, cost runs ~$3-6 per onboarding even with prompt caching enabled (the system prompt is cached server-side at OpenRouter so subsequent turns are billed at ~10% of the system tokens, but voice-samples emission and the cumulative chat history dominate the bill in long interviews).

**Manual:** Skip the interview and edit the config files by hand. See [`config-reference.md`](../operations/config-reference.md) for the file-by-file walkthrough — which fields matter most, which have sensible defaults, and which you can safely leave blank.

Once onboarding is done, the web UI unlocks Next steps, All jobs, Learned and the rest of the pages in the top bar. `/config/` is reachable from the start. The in-browser editor at `/config/` is how you edit these same files later without shelling in — it's the primary surface for ongoing tweaks.

## 3. Verify

Run the health check against your running stack.

```bash
docker compose exec -u 1000 scheduler python3 /app/scripts/notify.py health-check   # your PUID for 1000
```

**Expected:** no output and no notification (a healthy stack is silent). When the check finds issues it sends one notification, which lands on your ntfy topic and on `/notifications/`, listing `WARN` / `ERROR` lines that point at what's not wired yet. Each alert is documented in [`../troubleshooting.md`](../troubleshooting.md). A freshly-started container with no triage run yet will report `WARN: pipeline_complete not seen in last 25h` — that's normal; it clears after the first scheduled triage at 00:00 in the stack's configured `TZ` (default `UTC`; set `FINDAJOB_TZ` in the stack `.env`, which compose maps to `TZ`; the timezone you pick at onboarding or at `/settings/timezone/` is saved to `data/timezone` and wins after a restart).

## 4. Gmail job-alert ingestion (optional) → [`gmail.md`](gmail.md)

If you want LinkedIn (and other) job-alert emails ingested automatically,
set up the Gmail IMAP integration. The guide walks through generating a
Google app password and wiring it into `/config/gmail/`. The pipeline runs
without it — Greenhouse / Ashby / Lever and RapidAPI LinkedIn search still
cover most ingestion volume.

## 5. Restore (if you have backups) → [`restore.md`](../operations/restore.md)

If you have a backup mechanism in place (sibling-host tarballs, S3 sync, or
similar), you also need a documented restore procedure — and you need to have
exercised it at least once. The guide walks through the layout a backup tarball
must capture, the step-by-step restore on a fresh stack, and the verification
gate that confirms the restored stack is operationally identical to the source.
Re-run the exercise on every release that touches schema, onboarding, mounts,
or the entrypoint.

## 6. What's next

- [`../usage.md`](../usage.md) — the daily workflow: web UI tab by tab.
- `/config/` in the web UI — edit `profile.md`, `prefilter_rules.yaml`, `jsearch_queries.txt`, `search_settings.yaml` (the country, seniority and job types the searches ask for), and the role prompts without touching disk.
- [`../usage.md` → Tuning your config without re-onboarding](../usage.md#tuning-your-config-without-re-onboarding) — adjust `profile.md`, the prefilter and the scorer as the search goes.
