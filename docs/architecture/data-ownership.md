# Data ownership and backup classification

Reference for coding agents and maintainers, linked from [`AGENTS.md`](../../AGENTS.md) § Key File Locations. Audit anchor — classifies persisted state by ownership and recoverability. The data layer is the only thing `docker compose pull` + a fresh interview can't regenerate.

| Path | Source | Backup-critical? | Rebuildable if lost? |
|---|---|---|---|
| `data/pipeline.db` | Pipeline-generated; operator-curated via stage transitions, notes, score corrections | **Yes** | **No** — fetcher results from past dates aren't retrievable; transitions are operator decisions |
| `linkedin_company_waits` (a table in `data/pipeline.db`, #1529) | Pipeline-generated (LinkedIn alerts from Gmail still waiting for their company) | **Yes** — backed up and restored with `data/pipeline.db`; nothing else to copy | **No** — Gmail reads each email once, so a waiting alert that is lost never comes back |
| `candidate_context/profile.md`, `master_resume.md`, `voice_samples/` | Operator-authored | **Yes** | **No** — re-interview loses weeks of hand-tuning |
| `candidate_context/discovered_companies.{md,json}` | Pipeline-generated (weekly cron) | No | **Yes** — next Sunday discoverer run reproduces |
| `config/` (operator-curated subset: `target_companies.md`, `prefilter_rules.yaml`, `excluded_employers.yaml`, `ranking_boost_terms.yaml`, `title_signal_keywords.yaml`, `critique_theme_stopwords.yaml`, `search_settings.yaml`, `feed_urls.txt`, `jsearch_queries.txt`, `target_locations.txt`, `gmail.json`, etc.) | Operator-curated (interview-emitted seed + accumulated edits) | **Yes** | **No** — re-interview emits ~half; hand-curation gone |
| `config/model_overrides.yaml` | Operator-curated (written by `/settings/models/`; absent until the first save) | **Yes** | **Yes** — pick the models again on the page; until then every role runs its default |
| `config/free_mode.yaml` | Operator-curated (written by `/settings/free-mode/`: `enabled: true` or `false`; absent until the first switch; gitignored and not in the image, so a start or upgrade never resets it) | **Yes** — the tarball carries it with the rest of `config/`; a restore brings the saved setting back, and restoring a backup that holds no such file turns free mode off | **Yes** — switch again on the page; until then every role runs its paid model |
| `data/free_mode_pause.json` | Pipeline-generated (the free daily-limit pause: `resume_at` and `role`; written when the limit is confirmed, removed by **Switch back to paid models**, and ignored once `resume_at` has passed) | No — the tarball carries it if present, and a pause only counts until its `resume_at` | **Yes** — safe to delete; the next call that hits the limit writes it again |
| `config/gmail_state.json` | Pipeline-generated (IMAP UID checkpoint) | No | **Yes** — re-syncs on next poll |
| `config/roles/` (including `podcast_formats/` and `user_prompts/`), `config/tool_prompts/`, `config/scoring_schema.json`, `config/model_pricing.yaml` (direct-model rates), `config/free_models.yaml` (vetted free model ids, #1355), `config/reference.docx`, `config/strip-bookmarks.lua` | Repo-baked (in the image; the entrypoint re-seeds them into the `./state/config` bind mount on every start, and an in-app restore re-seeds them after it swaps the state in, so local edits are overwritten and a backup's older copies do not outlive the restore) | No | **Yes** — `docker compose pull` restores |
| `data/.env` | Operator-curated (API keys, NTFY_TOPIC, onboarding sign-in pair) | **Yes** — but never in the `/settings/backup/` tarball; copy it host-side | **No** — rotation-grade pain to re-collect |
| `data/.onboarding-complete` | Pipeline-generated sentinel | No | **Yes** — re-emit on next interview |
| `data/.restore-lock` | Pipeline-generated lock file (`findajob.restore_lock`) | No | **Yes** — recreated by the next job run or restore |
| `data/timezone` | Operator-picked at onboarding; read at container boot to set `TZ` (#981) | No | **Yes** — re-interview re-emits; effective only after restart |
| `data/openrouter_connect.json` | Pipeline-generated (Connect OpenRouter sign-ins in progress: a one-time `state` hash, its code verifier and mode, mode 0600; each record is dead after 10 minutes or its first use and pruned by the next write) | No — the `/settings/backup/` tarball leaves it out (`_EXCLUDED_NAMES`) | **Yes** — a lost record only means the person clicks Connect OpenRouter again. It is not in `SECRET_STATE_FILES`; the backup leaves it out by name, and its records are single-use and expire in 10 minutes |
| `data/connections.csv` | Operator-uploaded (LinkedIn export) | No | **Yes** — re-export from LinkedIn (minutes) |
| `companies/` (active + `_applied/` + `_waitlisted/` + `_rejected/` + `.stale/`) | Pipeline-generated | Selective (skip `.stale/`) | **Partially** — re-runnable per-job, but stale JD URLs no longer reachable |
| `logs/pipeline.jsonl` | Pipeline-generated | No (observability, not state) | **No** — historical observability lost if dropped |
| `logs/{form-ingest,jobsync,poller,triage,notify,rescore_backfill}.log` | Legacy / pipeline-generated | No | **Yes** — mostly stale; safe to drop |

`jobs.jd_clean_md` and `jobs.jd_clean_key` (#1512) are a derived cache of a tidied posting: safe to lose, rebuilt when the posting is next opened.

`jobs.prep_folder_path` is stored as an absolute path, so a backup restored into a different layout (for example from a single-volume deploy with `JSP_BASE=/app/state` into the Docker layout) keeps the old prefix on its rows while the folders sit under the current `companies/`. Readers remap such a path on read with `findajob.paths.resolve_prep_folder()`: the part after the last `companies` component is rebased onto `BASE/companies`, and the stored value is used as it is when it exists or when nothing is found there. The database is not rewritten; the next folder move writes a current path.

The data-model audit behind this table (#301) is a maintainer-private design note.
