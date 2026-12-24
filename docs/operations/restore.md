# Restore from backup

The primary restore path is the **in-app restore UI** at `/onboarding/restore/`.
Upload a backup tarball to a factory-clean findajob instance and it restores to
full operation — database, config, candidate profile, prep materials, and logs —
with no interview needed.

The backup tarball is created from `/settings/backup/` on any running instance.
It carries no credentials: each instance keeps its own API keys and sign-in
(see [Credentials are not in a backup](#credentials-are-not-in-a-backup)).

---

## In-app restore (recommended)

1. Deploy a fresh findajob instance. Do not start the
   onboarding interview.
2. Navigate to the onboarding page — the **"Restore from backup"** link is
   visible above Step 1.
3. On an instance with no sign-in set yet, the page first asks for the one-time
   setup token; the container prints it at start-up
   (`docker compose logs scheduler | grep FINDAJOB_SETUP_TOKEN`, newest line).
   Enter it and select **Continue**. The browser must accept this site's cookie,
   or the page asks for the token again. A signed-in instance skips this step.
4. Upload the `.tar.gz` tarball. Without a sign-in, send it within 30 minutes of
   entering the token, or enter the token again; a page that asks for the file
   again (confirm, or a refusal) starts the 30 minutes over. The app validates
   the tarball structure, extracts it atomically,
   fixes permissions, and redirects to Next steps. The restore also
   cancels every Gmail setup link that was still unused (see
   [Setting up Gmail for someone else](../getting-started/gmail.md#setting-up-gmail-for-someone-else)),
   so no link from before the restore keeps working. If that fails, the whole
   restore rolls back.
   An in-app restore also empties the prep queue, the jobs that were waiting for a free
   prep slot when the backup was made, so an old backup starts no paid work. The jobs
   themselves are restored as they were.
   A restore also restores the search pause: a backup taken while the search was paused restores it paused, and one with no pause restores it running. When a restore changes that, Next steps shows one line saying so, right after the restore.
5. On a new instance, set its credentials (next section).
6. Verify Next steps renders, job counts match the source, and the cron
   schedule is active.

To restore onto an already-onboarded instance: navigate directly to
`/onboarding/restore/`. The app will ask you to confirm the overwrite. The
instance keeps its own API keys and sign-in.

A backup holds the shipped config of the version that made it (`config/roles/`,
`model_pricing.yaml` and the other files the image seeds). After the restore
swaps the state in, it copies the running image's shipped config over
`config/`, as the container does at every start, so the restored instance runs
this version's role prompts and rates at once rather than after the next
restart. Files the image does not ship (your choices, filters) are left as the
backup had them. If that copy fails, the restore rolls back.

Restoring a backup from an older version brings its database up to the current
schema. The restore fails and rolls back, leaving the instance as it was, if the
backup holds any job with `score_status='needs_info'`.

Limits: the restore page refuses an upload larger than 512 MB while it is
still being received. It stops an upload that stalls for 30 seconds or
averages under 16 KiB/s after its first minute. It refuses an archive that
unpacks to more than 8 GiB of files
or holds more than 200,000 entries. A backup holds only files and directories,
so an archive with any other kind of entry is refused too. An archive that is
damaged or incomplete (a bad checksum, a broken entry, data after its end, or
a backup cut off before its end) is refused rather than restored in part. Refusals happen before anything is
changed. Only one restore upload runs at a time.

An upload must come from a signed-in request or carry the setup-token proof, and
the instance checks that before it reads the file. The proof is a cookie that
lasts 30 minutes; a restart, or setting a username and password, ends it. The
token form accepts at most 4 KiB. If an upload form is left open past the 30
minutes, sending it can show "connection reset" instead of a message: reload the
page and enter the token again. Cookies do not separate ports, so two instances
reached by one host name replace each other's proof; enter the token again. A
reverse proxy that buffers request bodies receives the whole upload before the
instance can refuse it. Without a sign-in, the address in the browser must match
the `Host` or `X-Forwarded-Host` the instance receives, port included, so a
proxy on plain http must pass its port on (`proxy_set_header Host $http_host;` in
nginx). A refusal for this reason is logged with both addresses.

While a restore runs, the instance holds still so nothing writes to the state
it is replacing:

- Every other page and request gets `503` ("A restore from backup is in
  progress"); `/healthz` keeps answering. Reload the page when the restore is
  done.
- Scheduled jobs (triage, the watchdog, notifications, company discovery,
  rejection detection) that come due skip that run and print a line to the
  container log; the next scheduled run goes ahead as normal.
- Before it changes anything, the restore waits up to 15 seconds for requests
  already in progress to finish, and refuses to start while a scheduled job or
  a prep run is still running. Either refusal leaves the instance unchanged:
  close other findajob tabs, or wait for the job to finish, and upload again.

### Restoring from a script

A signed-in instance takes one request (add `-u <user>:<password>`). Without a
sign-in it takes two: enter the token and keep the cookie, then send the file
with it.

    curl -c restore-cookies --data-urlencode "setup_token=<token>" \
        http://<host>:<port>/onboarding/restore/token
    curl -b restore-cookies -F backup_tarball=@<your-tarball>.tar.gz \
        http://<host>:<port>/onboarding/restore/upload

A `303` answers each success, and a finished restore sends you to `/next/`. A
`303` back to `/onboarding/restore/` after the upload means a sign-in was set
meanwhile and nothing was restored. Add `-F confirm_overwrite=yes` to the upload when
the instance is already set up. Delete the cookie file afterwards.

---

## Credentials are not in a backup

Anyone who can sign in to an instance can download its backup, so the tarball
leaves out every file that holds a credential:

- `data/.env` — API keys, `NTFY_TOPIC`, and the sign-in pair set during onboarding
- `config/gmail.json` — the Gmail app password
- `config/gmail_token.json`, `config/gsheets_creds.json`, `config/ntfy_topic.txt`
  — no longer written, but an older instance can still have them

API keys live in `data/.env`, not in `pipeline.db`. A database from an earlier
version can still hold keys in its `onboarding_sessions` rows; the backup's copy
of the database has them cleared, and the running instance's database is not
changed.

From a `data/.env` in the tarball, restore keeps comments and
[the settings findajob knows](config-reference.md#dataenv) and leaves out every
other line. The instance keeps its own `FINDAJOB_WEB_URL`,
`FINDAJOB_MATERIALS_BASE_URL`, `FINDAJOB_INTERNAL_PORT`, `FINDAJOB_GMAIL_LINK_ALLOW_HTTP` and
`FINDAJOB_WATCHTOWER_HTTP_*` settings; the backup's are not used. It refuses a backup whose `data/.env` is not UTF-8 text. It never takes
`config/paths.env` from a backup: the instance keeps its own. If the
backup has a `data/.env` and the instance's own cannot be read, the restore stops before it
changes anything.

Restore never removes these files from the target instance. When the tarball
does not contain one, the target's own copy stays in place. Restore also clears
any API keys stored in the restored database.

If the tarball does carry a `data/.env` with a complete `FINDAJOB_AUTH_USER` /
`FINDAJOB_AUTH_PASS` pair, the instance enforces that pair as soon as the
restore finishes, and the browser asks for that pair on the next page. A restore
never turns off a sign-in that is already on: when the backup's `data/.env`
holds no complete pair, the instance keeps its own.

What to do after a restore:

- **Same instance, or one that is already set up:** nothing. Its keys and
  sign-in are unchanged.
- **New instance:** give it its own credentials.
  - Sign-in: set it at `/onboarding/` (the setup token is in the container
    logs), or with `FINDAJOB_AUTH_USER` / `FINDAJOB_AUTH_PASS`.
  - API keys: on Docker, add them to `state/data/.env` on the host and restart
    the stack (see [Rotating an API key](install-docker.md#rotating-an-api-key),
    option B).
  - Gmail ingestion: re-enter the app password at `/config/gmail/`.

  Never copy one instance's `data/.env` to an instance run for someone else —
  see [one set of API keys per instance](install-docker.md#multi-tenant-hosts-one-set-of-api-keys-per-instance).
- **Moving your own instance to a new host:** to keep the same keys, copy
  `state/data/.env` and `state/config/gmail.json` between hosts yourself, over a
  channel you would trust with a password. They do not travel in the backup.

A backup made before credentials were left out still contains `data/.env` and
`config/gmail.json`, and its `pipeline.db` holds the API keys entered during
onboarding. Restoring one replaces the target's credential files with its
copies. Treat such a file like a password export.

---

## What a backup tarball must contain

The tarball's top-level directory is `state/`. It holds five directories, `data/`, `config/`, `candidate_context/`, `companies/` and `logs/`. Each is archived whole, minus the exclusions below, so the listing names the main files and is not complete. Nothing else under `state/` is in a backup. That includes `state/.backups/`, where onboarding re-runs and company discovery put copies of the files they overwrite; a restored instance starts with none. Contents:

    state/
      data/
        pipeline.db                  # via sqlite3 .backup, NOT file-copy
        .onboarding-complete         # sentinel — MUST be in the tarball
        connections.csv              # optional, LinkedIn export
      config/                        # per-stack YAML/TXT/JSON config, minus credential files
      candidate_context/             # profile.md, master_resume.md, voice_samples/, etc.
      companies/                     # _applied/, _waitlisted/, _rejected/, per-prep folders
      logs/
        pipeline.jsonl               # rolling event log

Exclusions: the credential files listed above, `companies/.stale/`,
`pipeline.db-shm`, `pipeline.db-wal`, `*.bak`, `*.tmp`, the restore work
directories under `data/` (`.restore-staging-*`, `.restore-rollback-*`),
`data/.restore-lock`, `data/.prep-runs/` (the locks of prep and interview-prep runs) and
`data/openrouter_connect.json` (the short-lived
Connect OpenRouter sign-in record). The SQLite database must be
dumped via `sqlite3 .backup` (online backup API) — a raw file copy of
`pipeline.db` while the stack is running risks WAL inconsistency.

---

## Manual restore (fallback)

Use this only if the web UI is unreachable (e.g., the instance won't boot).

    cd <stack-dir>
    docker compose down
    sudo mv state/ state.pre-restore/
    sudo tar -xzf /path/to/<your-tarball>.tar.gz
    # Keep this instance's credentials; -n skips any the tarball already has.
    # Newer coreutils print a "behavior of -n is non-portable" warning; it is harmless.
    sudo cp -pn state.pre-restore/data/.env state/data/
    sudo cp -pn state.pre-restore/config/gmail.json state/config/   # if present
    sudo chown -R 1000:1000 state/
    sudo chmod 600 state/data/.env
    sudo chmod 600 state/config/gmail.json   # if present
    docker compose pull
    docker compose up -d

After `up -d`, open `/config/gmail/` and cancel any Gmail setup link the panel
shows as unused: the restored database can hold one, and only the in-app
restore cancels it for you. Create a new link if you still need one.

A backup unpacked by hand also keeps its prep queue, and the jobs waiting in it
start paid work. Only the in-app restore empties it.

Delete `state.pre-restore/` once the verification below passes.


---

## Verification

After any restore — in-app or manual:

1. Next steps (`/next/`) renders without redirect to `/onboarding/`.
2. Job counts match the source stack.
3. Cron schedule is active (`supercronic` running, crontab rendered).
4. A scored job can be re-scored end-to-end (LLM call succeeds). On a new
   instance this passes only after its API keys are set — see
   [Credentials are not in a backup](#credentials-are-not-in-a-backup).
5. Health check is silent or shows only expected warnings.
