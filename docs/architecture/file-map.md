# findajob — Key File Locations

This is the authoritative file map for the findajob codebase. Pointed at from `AGENTS.md` § Key File Locations.

When this map drifts from the actual code (renamed file, new route module, retired script), update this file in the same change. AGENTS.md keeps only the pointer; the inventory lives here.

## Layout

```
# ── Package (uv sync --extra dev installs findajob editable + dev deps; uv sync --locked builds /app/.venv in the Docker image) ──
<repo>/src/findajob/restore_lock.py         # flock on data/.restore-lock: an in-app restore holds it exclusive, every state-touching entry script holds it shared via state_job() and skips its run (exit 0) while a restore holds it; the web process holds it shared via shared() in the learned re-rank worker (learned_worker.py), which waits and retries instead
<repo>/src/findajob/db/migrate.py           # versioned migration runner — apply_pending() applies numbered files from migrations/ in one transaction each, turns foreign_keys off around the pass, refuses a jobs rebuild while any row has score_status='needs_info', then runs the API-key clearing hook (VACUUM); reads no SQL out of the files
<repo>/src/findajob/migrations/             # NNNN_slug.sql schema migrations, append-only (a SHA-256 pin in tests/test_migrations_append_only.py fails on any edit); 0014-0017 rebuild background_tasks, view_prefs, notes_history and jobs; 0018 adds the scorer-loop columns; 0019 lets background_tasks and speculative_requests be `paused`; 0020 lets `view_prefs` hold the `jobs` key (the All jobs list's row choices); 0021 adds `gmail_credential_links` (hash and state of each Gmail setup link, #1077); 0022 adds `jobs.archived_at` and `jobs.archive_batch` (the archive flag, #1465); 0023 adds an expression index on `jobs(LOWER(TRIM(company)), LOWER(TRIM(title)))` for the sibling rule in `DASHBOARD_BASE_WHERE` (#1461); 0024 adds `jobs.jd_clean_md` and `jobs.jd_clean_key`, the cache of a tidied posting (#1512); 0025 adds `rapidapi_quota` (RapidAPI quota guard state, #1094); 0026 adds `linkedin_company_waits` (LinkedIn alerts waiting for their company, #1529); 0027 adds `dead_boards` (dead company job board lines and what findajob did about each, #1473); 0028 adds `title_rule_checks` and `title_rule_decisions` (the scorer's spot checks of title-rule rejects and the user's decisions on those rules, #1474); 0029 adds `posting_checks` (what each company board still lists, #1485); 0030 adds `idx_jobs_next_steps`, which the Next steps counts and kept-briefing read scan instead of the table (#1593); 0031 adds `prep_queue` (preps waiting for a free slot) and the `prep_queue_leave` trigger on `jobs`, the first trigger in the schema (#1523); 0032 adds `idx_jobs_closed` and `idx_jobs_archive_batch`, which the closed-jobs read and the archive lists use instead of the table (#1485); 0033 adds `posting_checks.posted_again_at` and `text_is_older` for a closed job that is posted again (#1485); 0034 adds `prep_queue.agreed`, what the user was told a queued Redo does (#1584); 0035 adds `jobs.other_locations` (#1637); 0036 adds `jobs.posted_at` (when the job was posted, #1135)
<repo>/src/findajob/migrations/README.md    # migration policy, the rebuild recipe for a CHECK / type / column-order change, and the comment-only-edit procedure
<repo>/src/findajob/paths.py                # central path resolver — from findajob.paths import BASE, PANDOC; load_env() (.env reader) and parse_env_file(); resolve_prep_folder() (maps a stored `jobs.prep_folder_path` with a stale base prefix onto `BASE/companies`)
<repo>/src/findajob/env_exec.py             # `python -m findajob.env_exec -- <cmd>`: load findajob's settings from data/.env (unset vars only), then exec; the entrypoint starts uvicorn and the scheduler through it (#1393)
<repo>/src/findajob/env_settings.py         # the settings findajob takes from data/.env, with shape checks; used by env_exec, paths.load_env, render_crontab and restore
<repo>/src/findajob/audit.py                # log_event() → pipeline.jsonl, write_audit() → audit_log, cron_event_span()
<repo>/src/findajob/cleaning.py             # normalize/fingerprint with frozen built-in lists plus optional additions from config/search_settings.yaml; clean_title, clean_company
<repo>/src/findajob/search_settings.py       # optional config/search_settings.yaml loader (#1168) — search country, seniority and job types, plus extra duplicate-matching and staffing-firm entries; re-read when the file changes; absent or unreadable file = built-in defaults
<repo>/src/findajob/timeutil.py             # central TZ helper — local_tz/local_zoneinfo + local-calendar bucketing of naïve-UTC DB timestamps (today_local, day_window_start_utc, utc_str_to_local_date); reads deployment TZ, UTC fallback (#967); read_timezone_file/pending_timezone read data/timezone for entrypoint export (#981)
<repo>/src/findajob/config_seed.py          # seed_runtime_config() — entrypoint-invoked .example→live materialization for configs with hard 500-on-missing paths (#627)
<repo>/src/findajob/ingest.py               # ingest_manual_job() — shared entry point for the /ingest/ web form
<repo>/src/findajob/triage/company_waits.py # LinkedIn alerts with no company (#1529): the `linkedin_company_waits` helpers, the try and age limits, and `settle` (resolve, wait or give up); every write commits before a get
<repo>/src/findajob/actions.py              # every job transition: the primitives (handle_rejection, un_apply_job, resurface_briefing, …) that ingest, the watchdog and the rejections review call directly, plus the prep plumbing (`claim_prep_slot`, the launchers, `prep_is_running`, `undo_apply_open`) and one `request_*` gate function per action returning an `ActionResult` (#1401), `archive_jobs` / `unarchive_jobs` (the one writer of the archive flag, #1465), the accepted-offer gates `request_accept_offer` / `request_unaccept_offer` with `offer_accepted`, `OFFER_ACCEPTED_SQL`, `open_applications` and `applications_digest` (#1468), the archive sweep gates `request_archive_sweep` / `request_undo_archive_sweep` with `archive_sweep_counts` and `archive_sweeps` (#1466), and `save_notes`, the one writer of `user_notes` and `notes_history` (#1406); no FastAPI
<repo>/src/findajob/list_digest.py          # list_digest() — the digest of a list a page showed, so a later post can tell the list moved; used by the All jobs bulk actions and the accept-offer gate (#1468)
<repo>/src/findajob/web/routes/board_actions.py # the board's POST handlers (`/board/jobs/{fp}/…`): each gates nothing itself: it calls the matching `actions.request_*` and maps the `ActionResult` to the board's row, toast and 402/409 responses; keeps its old private names as aliases of the moved plumbing (#1401); `POST /board/trigger-triage` with `next=decide` returns to `/decide/` and turns a refusal into a notice code (#1402)
<repo>/src/findajob/fetchers/                 # job-source fetching: every source is an adapter under adapters/, plus the shared helpers below
<repo>/src/findajob/fetchers/adapters/      # JobSourceAdapter Protocol + REGISTERED_ADAPTERS + RETIRED_ADAPTERS + per-source adapter classes (jobs_api14, jobs_api14_indeed, jobs_api14_bing, greenhouse, ashby, lever, gmail, workday_cxs, remote_ok, himalayas, we_work_remotely, remotive, jobicy, algora_bounties, hn_firebase, gem; jsearch.py is retired — listed in RETIRED_ADAPTERS, not registered; RETIRED_SUCCESSORS maps it to jobs-api14, which triage writes in its place when the RapidAPI key passes the Jobs API check); curation.py = per-adapter signup metadata loaded by /onboarding/feed-config/
<repo>/src/findajob/fetchers/retry_after.py # retry_after_seconds(headers): parse Retry-After (delay-seconds or HTTP-date) into a 0..cap wait; never raises; every fetcher's 429 path uses it (#1140)
<repo>/src/findajob/fetchers/rapidapi_quota.py # the RapidAPI quota guard (#1094): settings, the fits rule, period and reset, the owed count, and `rapidapi_get`, the one gate every RapidAPI request goes through (reserve, send, record headers); the per-run `rapidapi_quota_*` events and the one pause notice
<repo>/src/findajob/fetchers/rapidapi_quota_store.py # the `rapidapi_quota` table (#1094): `QuotaRow`, `load_row`/`save_row`, and the `BEGIN IMMEDIATE` write transaction helpers; rules live in rapidapi_quota.py
<repo>/src/findajob/fetchers/rapidapi_refusal.py # a refused RapidAPI key (HTTP 401, #1528): `report_key_refused` logs `rapidapi_key_refused` once per source per run (triage resets it), and `http_status` reads the status off a `requests` error for the other RapidAPI error events
<repo>/src/findajob/fetchers/board_health.py # the one rule for a dead or answering company job board (#983, #1458, #1473): `detect_dead_boards`, `run_outcomes`, and the map from a board to its first `feed_urls.txt` line and stated company; reads the adapters' own `_SLUG_RE`
<repo>/src/findajob/fetchers/board_resolver.py # `resolve(company, dead_kind, dead_slug)`: looks for a dead board's one verified new address on Greenhouse, Lever and Ashby with public GETs only; never raises; #1139 (onboarding slug resolution) reuses it
<repo>/src/findajob/fetchers/board_repair.py # `repair_dead_boards`, the triage step after the fetch loop: keeps `dead_boards` current, resolves up to 5 boards, rewrites the line under the `feed_urls.txt` lock, records `config_changes` `board_repair` (#1473)
<repo>/src/findajob/fetchers/dead_boards_store.py # the only SQL for the `dead_boards` table (#1473): `DeadBoard`, `record_dead`, `prune`, `pick_to_resolve`, repaired and alerted marks
<repo>/src/findajob/fetchers/feed_probe.py  # shared ATS feed-URL liveness probe (#984) — probe_feed_line/probe_feed_urls/is_plausible_company_name + FeedProbeResult; reuses each adapter's _SLUG_RE/_ENDPOINT_TEMPLATE/User-Agent (no drift); Workday and Gem probed with their adapters' list POST (#1506), recorded bodies in tests/fixtures/feed_probe/; never raises; reused by onboarding validation (#984) + verify-feed-urls button (#985); dead-board handling (#983/#1458/#1473) is a separate path that never calls `probe_feed_urls`: `board_health` reads logged fetch outcomes, `board_repair` looks up new addresses with its own public GETs through `board_resolver` (which reuses this module's endpoint templates, User-Agent and timeout), and the daily health check reports to the operator
<repo>/src/findajob/posting_checks.py       # when a posting has closed (#1485): `record_run` stores what each complete company-board list says about stored jobs in `posting_checks`, `posting_key` matches an address, `load` reads one job's row, `mark_posted_again` and `text_replaced` keep the posted-again columns in the caller's transaction; writes no job, stage, score or log table
<repo>/src/findajob/scoring.py              # score_job(), the eval's rejection hint (format_feedback_block) — calls findajob.llm.openrouter (#470)
<repo>/src/findajob/scoring_loop.py         # learning loop (#1337, #1391) — `recompute` runs the pass for a mode: `on` applies the would-score to relevance_score (audited, floor for Tier 1), `shadow` and `off` put lowered scores back and `shadow` also writes shadow_adjustment/shadow_evidence; run_shadow_pass, restore_llm_scores, shadow_adjustment (pure would-score), load_history, ELIGIBLE_SQL, learned_adjustment_mode (FINDAJOB_LEARNED_ADJUSTMENT), LOOP_VERSION (`outcome-v2`)
<repo>/src/findajob/title_rule_audit.py   # the title-rule audit (#1474): storage (`stamp`, `record_check`, `record_decision`, `rule_counts`, `pending_good_counts`, `free_calls_today`), candidate picking (`find_candidates`, `pick`, `allowance`), `run_audit` (commits each cost row and each check), the flag query (`flagged_rules`, `is_flagged`), `is_title_reject`, `latest_checks`, and `after_rule_removed` and `after_rule_narrowed` (the restore); the only SQL for `title_rule_checks` and `title_rule_decisions`
<repo>/src/findajob/user_rules.py           # the title rules: `title_rules()` (user rules, `hard_rejects.operator_added`) and `all_title_rules()` with opaque ids, `request_remove_title_rule` (the one removal gate, any category, restores checked good matches), `request_keep_title_rule`, `request_narrow_title_rule` and `request_clear_title_rule_exceptions` (#1537), and the `config_changes` rows for an add (`user_hide_rule`), a removal (`user_rule_undo`), a narrowing (`user_rule_narrow`) or its undo (`user_rule_narrow_undo`) (#1406); no FastAPI
<repo>/src/findajob/title_rule_narrow.py  # which words set a flagged rule's good matches apart (#1537): `offers` (for the gate), `page_offers` (kept 5 minutes), `let_through`, `pattern_word`; read only
<repo>/src/findajob/learned_worker.py       # one background thread that re-ranks the learned scores after a web change (#1552): `request(db_path, base)` returns at once, a burst collapses into one running and one queued pass, a pass blocked by a restore is retried after it; `wait_idle`, `reset_for_tests`
<repo>/src/findajob/prep_queue.py           # the only SQL for the `prep_queue` table (#1523): `add`, `remove`, `remove_entry`, `hold`, `hold_line_for_credit` (a prep refused with 402), `release`, `clear`, `rows`, `entry`, `places`, `anyone_in_line`, and the `queued_sql` / `in_line_sql` fragments; imports nothing from `actions`
<repo>/src/findajob/prep_queue_worker.py    # one background thread that runs `actions.start_queued_preps` every few seconds under the shared restore lock (#1523): `run_once`, `start`, `wake`, `stop`; tells the user when a waiting job left the queue without starting. No thread runs until `start()` is called
<repo>/src/findajob/score_basis.py          # leaf module (stdlib only): base_score, BASE_SCORE_SQL, is_lowered, LOWERED_SQL — the AI's score apart from what the learning trial lowered (#1391); re-exported by `scoring_loop`
<repo>/src/findajob/outcomes.py             # job_outcomes(conn): interview/offer/employer-rejection records from jobs.stage + audit_log, reversals cancelled, synthetic and dupes excluded (#1338); read by `scoring_loop.load_history` and `findajob.calibration`
<repo>/src/findajob/calibration.py          # do higher scores lead to interviews? (#1339) — pure `calibration_bands(rows, params)` over (score, outcome) pairs + `CalibrationParams`/`DEFAULT_PARAMS` (used by `findajob.evals.report` on made-up data; trend-test verdict, no DB or config read); reader `decided_jobs`/`score_check(conn)` bands decided applications by `relevance_score`, `llm_relevance_score` and the frozen would-score; read-only; imports only `outcomes` and `timeutil`
<repo>/src/findajob/evals/                  # offline evals on made-up data (#1331), never an instance's data and no cost_log rows
<repo>/src/findajob/evals/stats.py          # pure verdict maths: family-level paired test, random-lowering control, MIN_FAMILIES
<repo>/src/findajob/evals/made_up_data.py   # generator and loader for the tracked made-up jobs, labels and scripted history (`python -m findajob.evals.made_up_data [--check]`)
<repo>/src/findajob/evals/learning_loop.py  # the harness: scratch base, the old hint, replayed code arm, budgeted scoring passes, estimate, `main` (the command behind scripts/eval_learning_loop.py)
<repo>/src/findajob/evals/report.py         # `summarize` and `render_page`: results file to counts, verdicts and the docs/evals.md page; pure
<repo>/src/findajob/scorer_prefilter.py     # deterministic pre-filter (Stage 1, location gate, Stage 2)
<repo>/src/findajob/secret_header.py        # `is_sendable_secret`: the check every API key or token passes before it goes in a request header
<repo>/src/findajob/location_gate.py        # location gate (#1217) — load_targets/location_mismatch over config/target_locations.txt; compares US states + countries only (a few US city names let a posting pass when no places are listed), unplaceable locations pass; `DEFAULT_TARGETS` (the US) when no places are listed (#1475)
<repo>/src/findajob/places.py               # a job's other places (#1637): pack/unpack `jobs.other_locations` (200 at most, 200 characters each; a cut list ends with a marker and passes the location check) and the "and 2 more places" words; code that decides whether two postings are the same job never reads that column
<repo>/src/findajob/posted.py               # when a job was posted (#1135): `stamp` turns a source's date into the stored `jobs.posted_at` (naive UTC), or None when it is unreadable, has no time, is before 2000 or is more than a day ahead
<repo>/src/findajob/posting_format.py       # lay out a posting's stored text (#1512): `source_text`, the free layout `format_plain` (headings, paragraphs, lists; never drops a word), `cache_key` + `FORMAT_VERSION`, and the guard `check_tidy` that rejects a model's copy that adds, changes, reorders or partly deletes a word
<repo>/src/findajob/posting_tidy.py         # tidy a posting once with the `posting_formatter` role, the first time it is opened (#1512): `available`, `posting_eligible`, `claim` / `store` / `release` on `jobs.jd_clean_*`, `tidy_posting` -> `TidyOutcome`
<repo>/src/findajob/llm/openrouter.py       # canonical OpenRouter HTTP wrapper (#470) — complete(), CompletionResult, OpenRouterError; cache_control on cached_prefix + cache_system axes; `FreeModelsPaused` (not an OpenRouterError) and the free-mode handling of a final error (cap/busy/unavailable/no-credit, one fallback id, reasoning off) (#1355)
<repo>/src/findajob/llm/model_resolver.py # resolve(role) — the model a role calls: free mode's vetted id (config/free_mode.yaml on, role in config/free_models.yaml), else config/model_overrides.yaml, else the role file's `model:`; free_mode_enabled/set_free_mode and load_free_models/load_free_fallbacks/load_paid_only/load_reasoning_off (#1355); parse_model_id/reject_reason (concrete `vendor/model[:free]` ids), set_override/write_overrides (atomic, locked), role_info (frontmatter label/summary/group/use_noun/cost_operations), direct_model() (the entry for a model called outside OpenRouter in config/model_pricing.yaml; raises DirectModelUnavailable) (#1169)
<repo>/src/findajob/llm/free_mode.py        # free-mode pause state and sentences (#1355) — data/free_mode_pause.json (record_pause/active_pause/clear_pause), check_call_gate, classify_free_429 (cap or busy), message_for, KIND_ROLES + launch_refusal(kind) (the launch gate and the paid-models refusal), credit_used_up(kinds) (paid work and no credit or a used-up key limit, in free or paid mode, #1523)
<repo>/src/findajob/search_pause.py         # the search pause (#1467) — config/search_pause.json (state/pause/resume, PauseState, ResumeResult), PAUSED_JOBS / KEEPS_RUNNING (every scheduled job classified), exit_if_paused(slug) (the entry scripts call it before their cron span; logs <slug>_skipped_paused); an unreadable file counts as paused
<repo>/src/findajob/gmail_alert_floor.py     # the job-alert floor (#1469) — config/gmail_alert_floor.json (write_floor / read_floor): the time before which `gmail_imap.fetch_new_messages` skips alert emails, written by Resume; a bad or other-mailbox floor reads as none
<repo>/src/findajob/openrouter_models.py    # fetch_models() — OpenRouter's public model list (keyless GET, in-process cache, returns None on any failure); validation and prices for the Models page and the prep cost projection (#1169); completion limits for the cut-off retry (#1502)
<repo>/src/findajob/llm/tts.py              # Gemini TTS wrapper (#870) — generate_audio(), pcm_to_mp3(), generate_podcast(); MultiSpeakerVoiceConfig two-speaker rendering via Google AI API. The one direct (non-OpenRouter) call: model id and rates come from config/model_pricing.yaml (model_resolver.direct_model), cost from Gemini's token counts (#1169)
<repo>/src/findajob/interview/podcast_formats.py # load_format_instructions(fmt) — reads config/roles/podcast_formats/<fmt>.md; the file set equals llm.tts.PODCAST_FORMATS (#1169)
<repo>/src/findajob/cost_rollups.py         # SQL helpers backing the cost surfaces — per_job_breakdown and job_breakdowns (one grouped query for many jobs), weekly_spend, projected_monthly, spend_this_month, likely_this_month (month so far plus the 7-day rate × days left), recent_job_costs and typical_job_cost (the Spending page's cost per job, #1405), role_use_estimate/role_use_estimates (cost of one call of a role on a model: history median, else token medians at live list rates); consumers are the classic dashboard burn-rate widget, the Materials breakdown, the Spending page, Next steps (`web/next_steps.py`, `spend_this_month`), the Models page and the spend gate (the Applied cost cell sums `cost_log` in its own query)
<repo>/src/findajob/web/app.py               # FastAPI app factory (create_app)
<repo>/src/findajob/web/log_redaction.py # Redacts the Gmail setup-link token (/gmail-link/<token>) from every logged request path: redact_link_path for the cross-site, restore-gate and http_5xx sites, LinkTokenRedactor filter on the uvicorn access logger (#1077); imports only logging and re
<repo>/src/findajob/web/instance_origin.py # instance_origin(request) -> InstanceOrigin(origin, configured): the one rule for the address this instance is reached at — configured FINDAJOB_WEB_URL first, else the request scheme plus the first plain X-Forwarded-Host, else the request netloc; used by Connect OpenRouter's return address and the Gmail setup link (#1077)
<repo>/src/findajob/web/middleware/disconnect_state.py # ASGI middleware wrapping receive() to record http.disconnect into scope["findajob.client_disconnected"] (#743) — passive observation, no race with Starlette's listen_for_disconnect; SSE route reads the flag via is_cancelled closure
<repo>/src/findajob/web/middleware/cross_site.py # ASGI middleware rejecting cross-site POST/PUT/PATCH/DELETE — Sec-Fetch-Site verdict first, then Origin host vs Host / X-Forwarded-Host; always installed inside the auth gate; see docs/operations/internet-exposure.md § Cross-site request protection
<repo>/src/findajob/web/middleware/restore_gate.py # ASGI middleware, innermost: 503 for every request but /healthz while a restore runs, counts requests in flight so the restore can wait for them, and bounds the restore upload (Content-Length and counted chunked body → 413, one upload at a time → 409) ahead of multipart parsing; refuses an upload that is neither signed in nor carrying a setup-token proof (401) and a token form over 4 KiB or not urlencoded (411/413/415), all unread; see docs/operations/restore.md
<repo>/src/findajob/web/middleware/security_headers.py # ASGI middleware adding Content-Security-Policy to every response that lacks one (401 included); send-wrapper only, streaming untouched; see docs/operations/internet-exposure.md § Rendered content and the Content-Security-Policy
<repo>/src/findajob/web/reject_reason_order.py # Reject-reason dropdown order (#1220): fit reasons by feedback_log use count, bookkeeping reasons last; 30 s per-database count memo
<repo>/src/findajob/web/htmx_guard.py        # require_htmx dependency — 403 on POST/PUT/PATCH/DELETE without HX-Request; applied at include_router time to HTMX-only routers and per route on mixed modules; inventory enforced by tests/test_web_htmx_guard.py
<repo>/src/findajob/web/routes/ingest.py     # GET /ingest/ form + POST /ingest/manual handler
<repo>/src/findajob/web/routes/config.py     # GET /config/, GET/POST /config/files/{path} — in-browser config editor
<repo>/src/findajob/web/routes/settings_models.py # GET /settings/models/ (+ /{role}/panel, /{role}/row), POST /settings/models/ — choose each role's model; writes config/model_overrides.yaml through model_resolver.set_override (#1169)
<repo>/src/findajob/web/templates/settings/models.html # the Models page; `_models_row.html` (one role), `_models_panel.html` (the Change panel), `_models_error.html` (a refused request)
<repo>/src/findajob/web/routes/settings_free_mode.py # GET /settings/free-mode/, POST /settings/free-mode/on (needs confirm=1) and /off — the free-mode switch; writes config/free_mode.yaml through model_resolver.set_free_mode, `off` also clears the pause (#1355)
<repo>/src/findajob/web/templates/settings/free_mode.html # the label and the Use free models / Switch back to paid models button (#1355); the pause banner is a block in `base.html` fed by the `free_mode_banner` Jinja global from `create_app`
<repo>/src/findajob/web/routes/settings_search_pause.py # GET /settings/pause/, POST /settings/pause/pause and /resume (next= name from NEXT_TARGETS) — the search pause switch; Resume says `resume_failed` when the delete fails (#1467)
<repo>/src/findajob/web/templates/settings/search_pause.html # the Pause your search page: how to pause, or since when and when the next search runs, with the button (#1467)
<repo>/src/findajob/web/templates/settings/_search_pause_macros.html # the Resume search form shared by Settings, Next steps and decide (#1467)
<repo>/src/findajob/web/pause_words.py      # every sentence the search pause shows on a web page, plus the two restore lines (#1467)
<repo>/src/findajob/web/launch_refusal.py   # free_mode_refusal(sentence) — the 409 a refused free-mode launch answers with, plus the `X-Findajob-Toast-Detail` header `static/htmx_errors.js` reads to show the sentence in the toast (#1355)
<repo>/src/findajob/web/routes/settings_excluded_employers.py # GET/POST /settings/excluded-employers/ — structured editor for config/excluded_employers.yaml; per-section exact + regex with validation. /config/ raw editor remains as fallback. (#729)
<repo>/src/findajob/web/routes/gmail_config.py # GET/POST /config/gmail/ — IMAP/app-password integration setup (#330); also the setup-link panel: POST /config/gmail/link (create) and /config/gmail/link/revoke (cancel) (#1077)
<repo>/src/findajob/web/routes/gmail_link.py # GET/POST /gmail-link/{token} — the public single-use page where a mailbox owner enters their own app password (#1077); the one conditional pass through the auth gate
<repo>/src/findajob/web/templates/gmail_link/ # setup-link page templates (#1077): `_public_base.html` (standalone layout, no script), `form.html`, `done.html`, `invalid.html`, `https_required.html`, `save_failed.html`
<repo>/src/findajob/web/templates/gmail_config/_link_panel.html # operator panel to create, track and cancel a Gmail setup link (#1077); included by `/config/gmail/` and the onboarding Gmail step
<repo>/src/findajob/gmail_credential_links.py # the `gmail_credential_links` table (#1077): hashed single-use tokens, expiry, attempt limits, atomic state changes; no web imports
<repo>/src/findajob/gmail_setup.py          # the validation and IMAP login-check helpers for a Gmail address and app password (#1077), shared by the operator card and the setup-link page, which saves through `write_verified` while `/config/gmail/save` writes the config directly; no web imports
<repo>/src/findajob/web/routes/tools.py      # GET /tools/ — guided LLM prompts + config/onboarding links (#150)
<repo>/src/findajob/web/tools_registry.py   # tile data, prompt loader, claude.ai/new?q= URL builder (#150)
<repo>/config/tool_prompts/*.md             # prompt source files loaded by the tools registry (#150)
<repo>/src/findajob/web/routes/docs.py       # GET /docs/ index + GET /docs/{slug} — user docs viewer
<repo>/src/findajob/web/markdown.py          # render_markdown() / render_chat_assistant_html() — shared MD→HTML helpers for materials, docs, briefings and the interview; output passes an nh3 allowlist sanitizer last; non-docs rendering normalizes list indentation and adds `sane_lists` (#1494); `drop_repeated_title()` for the read view; images only on docs pages
<repo>/src/findajob/web/posting_view.py     # `PostingView` for the decide card and the job page (#1512): cleaned HTML from the tidied copy or the plain layout, the stored text for Show original, and whether a tidy is offered; never calls the model
<repo>/src/findajob/markdown_lists.py        # normalize_llm_markdown() — what the web view and pandoc render: normalize_centered_blocks() rewrites any `::: centered` / `:::centered` block, one-line or multi-line, to the multi-line fenced div (#1500); normalize_list_indent() re-indents LLM-written 2-/3-space lists to 4 per level (#1494)
<repo>/src/findajob/web/config_files.py      # allowlist + resolve_editable() for /config/ editor
<repo>/src/findajob/web/onboarding_guard.py # NUX guard dependency — 307s /board,/materials to /onboarding when sentinel missing
<repo>/src/findajob/web/voice_redact_flag.py # the one-shot `voice_redact_failed` value carried through the onboarding steps: 1 = writing samples not saved, 2 = too long to redact (#634, #1146)
<repo>/src/findajob/web/routes/onboarding.py # GET /onboarding/, POST /onboarding/keys (Step 1 keys collection)
<repo>/src/findajob/web/routes/onboarding_openrouter.py # POST /onboarding/openrouter/start, GET /onboarding/openrouter/callback, GET+POST /onboarding/openrouter/paste — Connect OpenRouter sign-in and its paste-the-code fallback (#1355); every answer to a code-bearing request is a 303 to `/onboarding/?connect=<ok|no_credit|refused|failed>`
<repo>/src/findajob/onboarding/openrouter_connect.py # single-use sign-in state in data/openrouter_connect.json (begin/claim, 10-minute TTL, keyed by sha256 of the state, fails closed), the sign-in link (`auth_url`) and the code-for-key exchange (`exchange`; errors carry only a fixed kind) (#1355)
<repo>/src/findajob/openrouter_credits.py # OpenRouter account checks: spend-threshold state (`credit_remaining`, and `credit_lookup`, which also tells a key with no limit from a failed lookup, #1405), the connected-key check `check_key` (GET /api/v1/key), `fetch_credit_balance` (GET /api/v1/credits, needs a management key), `has_no_credit` (#1355)
<repo>/src/findajob/web/templates/onboarding/_connect_openrouter.html # Connect OpenRouter button + fallback link, included by `_keys_form.html` (#1355)
<repo>/src/findajob/web/templates/onboarding/openrouter_paste.html # paste-the-code page (served Cache-Control: no-store) (#1355)
<repo>/src/findajob/web/routes/onboarding_interview.py # In-app interview routes: /onboarding/interview/start | /turn | /turn-stream | /{sid} | /{sid}/finalize. _resolved_chat_key returns the OpenRouter key saved at Step 1 (data/.env and the process environment); 503 if no key. Step 1 keys mandatory before /start.
<repo>/src/findajob/web/routes/onboarding_feed_check.py # GET /onboarding/feed-check/{sid}/{,results} — validate emitted feed_urls.txt ATS slugs (#984); non-blocking, runs between interview finalize and timezone; page renders instantly + async-loads probe_feed_urls() results; propagates voice_redact_failed onward
<repo>/src/findajob/web/routes/onboarding_feed_config.py # GET/POST /onboarding/feed-config/{sid} — per-adapter signup walkthrough (#408)
<repo>/src/findajob/web/routes/onboarding_gmail_config.py # GET/POST /onboarding/gmail-config/{sid}/{,skip,finish} — Gmail IMAP gate; /finish blocks until IMAP verify (#407 invariant) then hands off to the connections gate (#571); no longer writes the sentinel
<repo>/src/findajob/web/routes/onboarding_connections.py # GET/POST /onboarding/connections/{sid}/{,upload,skip} — terminal gate; validates LinkedIn Connections.csv header + atomic-writes to data/connections.csv, OR explicit skip; writes the sentinel on either path (#571)
<repo>/src/findajob/web/routes/onboarding_restore.py # GET /onboarding/restore/, POST .../token and .../upload — restore from backup tarball as alternative to chat-interview onboarding (#841); confirm-overwrite gate on already-onboarded stacks
<repo>/src/findajob/web/connections_upload.py # Shared validator + atomic-write for LinkedIn connections.csv — header/size/UTF-8 checks, REQUIRED_COLUMNS, MAX_BYTES, atomic os.replace; consumed by onboarding_connections (#571) AND settings_connections (#614) so the two upload paths can't drift
<repo>/src/findajob/web/backup.py            # Streaming tarball creation with sqlite3 .backup API — produces state/ contract tarball for /settings/backup/ (#841)
<repo>/src/findajob/web/restore.py           # Tarball validation (incl. reading the gzip stream to its end: NUL-only trailer, CRC) + atomic extraction with rollback, then re-seeds the image's shipped config over config/ (paths.BUNDLED_CONFIG_DIR) — consumed by /onboarding/restore/ (#841, #1169)
<repo>/src/findajob/web/restore_proof.py     # the setup-token proof for a restore upload without a sign-in: issue, verify and the cookie it travels in; used by the restore gate and the restore route
<repo>/src/findajob/web/routes/settings_backup.py # GET /settings/backup/, POST /settings/backup/download — one-click backup tarball download (#841)
<repo>/src/findajob/web/routes/settings_archive_old.py # GET + POST /settings/archive-old/, POST /settings/archive-old/undo/{batch} — archive every waiting job found N or more days ago in one sweep, and undo a sweep; plain forms (#1466)
<repo>/src/findajob/web/templates/settings/archive_old.html # the Archive old jobs page: days field, a count and tick box per list, the result notice with Undo this sweep (#1466)
<repo>/src/findajob/web/routes/settings_feed_urls.py # GET /settings/feed-urls/ (lists configured feeds, with one plain line per down board, #1473) + POST /settings/feed-urls/verify — "Verify feed URLs" button; probes via findajob.fetchers.feed_probe (#985)
<repo>/src/findajob/web/routes/notifications.py # GET /notifications/, POST /notifications/{id}/read, POST /notifications/mark-all-read, GET /notifications/badge — in-app notification list (#440)
<repo>/src/findajob/onboarding/parser.py    # parse interview emission into files to inject
<repo>/src/findajob/onboarding/injector.py  # atomic write + backup + Tier-1 derivation + sentinel
<repo>/src/findajob/onboarding/session_store.py # onboarding_sessions CRUD (history/captured_blocks/find_active)
<repo>/src/findajob/onboarding/interview_runner.py # thin shim around `findajob.llm.openrouter`; preserves InterviewRunnerError.user_message contract for chat-UI verbatim render (Sonnet 4.6 pinned, #471)
<repo>/src/findajob/discoverer/                # company discovery library — prompt (fills the template in config/roles/user_prompts/company_discoverer.md), parser, runner, writer
<repo>/src/findajob/web/routes/healthz.py    # GET /healthz
<repo>/src/findajob/web/routes/tools_critique.py # GET /tools/critique-review/ — live recruiter-critique aggregate view (#933)
<repo>/src/findajob/web/routes/score_check.py # GET /board/score-check/ — read-only "Is the match working?" page over `findajob.calibration.score_check`; relevance score only, nothing of the learning trial (#1339); renders `learned/score_check.html` with the Learned card's verdict sentences and plain band names (#1405); linked from the Details button of Learned's match verdict card, and from `/board/dashboard` under `FINDAJOB_CLASSIC_PAGES=1`
<repo>/src/findajob/web/templates/board/score_check.html # the pre-#1405 score-check page, kept for rollback (#1339)
<repo>/src/findajob/web/routes/filter_proposals.py # GET /board/filter-proposals/ (suggested rules, rules in use, jobs you passed on, rendered by `learned/rules.html`), the card, apply, skip and revert POSTs; `revert` takes `next=learned` or `next=rules` and then answers a non-HTMX request with a 303 to `/learned/` or to the rules page's `#in-use` section (#1405, #1406); the index reads `done` and `action_error` through `learned.page_notice`; the gates are in `findajob.filter_proposals`
<repo>/src/findajob/web/routes/rejections_review.py # GET /board/rejections-review/ (rendered by `learned/emails.html`, #1405) and the confirm, dismiss, elsewhere (#1558) and reattribute POSTs for rejection emails found by `scripts/detect_rejections.py` (#362); confirm and reattribute run through `actions.request_record_rejection_email`, and the four take `next=next` from a Next steps card (#1406); reached from Next steps' email cards and Learned's "Emails you confirmed" card
<repo>/src/findajob/web/routes/materials.py  # GET /materials/ — candidate materials viewer; POST /materials/{fp}/files/{name} — in-browser .md editor w/ .docx auto-regen (#210); uses folder_resolver; with `next=job` (#1400) the podcast, study-guide and flashcards POSTs redirect to `/jobs/{fp}/#listen` or `#interview`, `GET /materials/{fp}/{name}` renders the job page's read view for `.md`/`.txt`, and the save returns one plain sentence
<repo>/src/findajob/web/folder_resolver.py   # stage→filesystem resolver with path-traversal guards
<repo>/src/findajob/web/templates/           # Jinja2 templates — base.html + one subdir per route group + shared _*.html partials
<repo>/src/findajob/web/static/ui.css        # visual system for the redesigned pages (#1395, #1399): colour/radius/shadow/font tokens (dark values in a `prefers-color-scheme: dark` rule, #1408), buttons, pills, chips, cards, match mark, step cards, sheet, toasts, top bar, and the All jobs list's classes (`jchips`, `jlist`, `jrow`, `jmore`, #1403), and the Spending, Learned, score-check, rules and rejection-email classes (#1405); loaded only by `templates/ui/base.html`
<repo>/src/findajob/web/templates/ui/base.html # page layout for redesigned pages (#1399): loads `ui.css`, htmx, Alpine and `htmx_errors.js` from `static/` (no Tailwind); top bar (Next steps, All jobs, Learned, bell, Setup menu) from the lists in `web/nav.py`, free-mode banner, error toast; no footer (the version is on About)
<repo>/src/findajob/web/templates/_nav.html # the top bar of the classic pages (`base.html`): the same three items and Setup menu as `ui/base.html`, from `web/nav.py`; `hx-boost="false"`; the bell (#1406)
<repo>/src/findajob/web/nav.py              # the top bar's items (`NAV_ITEMS`, `SETUP_ITEMS`) and `active_href(path)`, the longest-prefix rule; registered as Jinja globals and shared by both layouts (#1406)
<repo>/src/findajob/web/routes/about.py     # GET /about/ — the running version, "What's new" (release notes for that version) and "Help"; behind the onboarding guard (#1406)
<repo>/src/findajob/web/templates/about/about.html # the About page, on `ui/base.html` (#1406)
<repo>/src/findajob/web/switch_over.py     # the old pages' redirects and the boosted-reload rule (#1406): `TARGETS` (route template → new page), `classic_pages()` (`FINDAJOB_CLASSIC_PAGES=1`), the `redirect_old_page` dependency (302 for a GET to an old board or materials page; `MovedToNewPage`) and the `full_page_only` dependency (`HX-Redirect` to its own address for a boosted GET to a redesigned page; `NeedsFullPage`); `create_app` answers both exceptions; #1407 removes the redirect half and the switch, `full_page_only` stays
<repo>/src/findajob/web/routes/landing.py   # GET / — the old pipeline-at-a-glance page; a GET redirects to `/next/` unless `FINDAJOB_CLASSIC_PAGES=1` (#1406)
<repo>/src/findajob/web/routes/exclusion_rule.py # the board's per-row "Add exclusion rule" form and its POSTs (#653): a title rule to `config/prefilter_rules.yaml` or a JD sentence to the profile's Excluded Categories; classic board pages only
<repo>/src/findajob/web/templates/_nav_credits.html # the old top bar's spend and credit chips; no page includes it any more (#1406); #1407 deletes it
<repo>/src/findajob/web/templates/ui/_components.html # Jinja macros for redesigned pages (#1399): `button`, `card`, `pill`, `chip`, `match_mark` (word, never the number), `step`, `sheet` + `sheet_trigger`, `toast`, `result_line` (the one-line result with Undo on a list, #1461)
<repo>/src/findajob/web/templates/_secret_input.html # `reveal` macro: the Show/Hide control around every masked password or key field (#1429)
<repo>/src/findajob/web/templates/ui/sample.html # the `/ui/` sample page: every macro in every state, fictional content (#1399)
<repo>/src/findajob/web/routes/ui.py         # GET /ui/ — sample page nothing links to for the redesign components, behind the onboarding guard (#1399)
<repo>/src/findajob/web/routes/jobs.py       # GET /jobs/{fp}/ — the job page: the job's story as steps with its documents, posting, details and notes (#1400); one plain-form `POST /jobs/{fp}/<action>` route per job action, each calling the shared `actions.request_*`, plus `GET other-jobs` and `POST hide-like-this` (#1401) and `GET progress`, the poll that reloads the page when research ends (#1138); reached from Next steps' cards and decide's links until #1406; `research`, `later`, `pass` and `hide-like-this` take `next=decide` and return to `/decide/` (#1402); with a valid `from=jobs|next` origin `later`, `pass`, `they-passed` and `withdrew` return to that list with a one-line result (#1461), also when the job was already moved (a second click); with a `from=decide` origin (`n`, `skip`) `later` and `pass` return to the deck at the same place and the back link reads "Back to new matches"
<repo>/src/findajob/web/routes/decide.py     # GET /decide/ — decide on new matches one at a time: the card, choices, notices, progress, skip and the end, first-run and searching states (#1402); linked from Next steps' Start deciding button (its "← Done for now" returns to `/next/`, `HOME_URL`); "See all as a list" opens `/jobs/?view=new`; the card's "Open the job page" link carries the deck origin (`from=decide`, `n`, `skip`) so the job page returns to the deck; the card also carries the posting text (`job_story.posting_text`) for its in-place "Read the posting" (#1512)
<repo>/src/findajob/web/return_to.py         # `next=` names for return paths: `wants_job_page(name)` (exact name only) and `job_page_url(fp)` (#1400); `wants_decide`, `parse_n`, `parse_skips` and `decide_url` (fixed `/decide/` path, bounded `n` and `skip`, #1402); `wants_learned` and `learned_url` (fixed `/learned/` path with a `done` or `action_error` code, #1405); `wants_rules` and `rules_url` (the rules page with the same codes, ending in `#in-use`, #1406); `NEXT`, `NEXT_PATH`, `wants_next` and `next_url` (the fixed `/next/` path with a `done` or `action_error` code and a validated `job`, for the buttons of a Next steps card, #1406); `Origin`, `ALL_JOBS_ORIGIN`, `NEXT_ORIGIN`, `LIST_DONE`, `result_pairs` and `parse_fingerprint` (the list a job page was opened from, All jobs, Next steps or the new-matches deck with its `n` and `skip`, and the result it shows, #1461; imports nothing from findajob)
<repo>/src/findajob/web/job_story.py         # the job page's words: stage→pill label, stage-history replay into dated steps, closing step, header and detail wording; plain Python (#1400); `days_ago` ("today", "yesterday", "N days ago") is the date part of `found_ago`, and `end_step` gives a job findajob set aside no reason (#1403); `posting_text` reads a job's stored posting for the job page and the decide card, and returns "" for a blank text or a fetch placeholder (#1512)
<repo>/src/findajob/web/routes/archive_closed.py # POST /archive-closed/ and /archive-closed/undo/{batch} — archive the jobs whose posting closed as one batch, and undo it; plain forms that answer 303 to /next/ (#1485)
<repo>/src/findajob/web/posting_state.py     # every string about a posting's state (#1485): `row_pill` ("Closed", "Posted again on …" or nothing) and `job_line` (the job page's one sentence or nothing)
<repo>/src/findajob/web/job_actions.py       # the job page's action model: `build_panel` (buttons per state), `interrupted_prep`, `set_aside_by_findajob` and `SET_ASIDE_SQL` (the one rule behind it, also used by the All jobs list), `display_reason`, the fixed `NOTICES` / `DONE_NOTICES` / `FREE_KINDS` codes, `list_result` + `ResultLine` and the `LIST_RESULT_*` / `CHANGE_REASON` / `UNDO` words (the line a list shows after a job-page action, #1461); plain Python (#1401)
<repo>/src/findajob/web/new_matches.py      # the decide queue (#1402): `DASHBOARD_BASE_WHERE` (moved from routes/board.py, which aliases it), `REVIEW_BASE_WHERE`, `NOT_DUPLICATE_SQL`, `NOT_ARCHIVED_SQL` (the one rule that keeps an archived job out of every list, #1465), `MATCH_WHERE` (the match group's membership, shared with the All jobs New chip), `kept_briefing_fingerprints` (scored jobs that keep a briefing, shared the same way), `load_queue(db, kept=None)` (Strong and Good matches, then Check this one; `kept` lets a caller share one `kept_briefing_fingerprints` read) and `counts`; plain Python
<repo>/src/findajob/web/decide.py           # the decide deck's words and model (#1402): strings, `progress`, `next_search_words`, `check_reason`, `card_buttons` (from `job_actions.build_panel`), `card_facts`, `NOTICE_CODES` and `DECIDE_CODE_MAP`; plain Python. `check_reason` also takes `jd_len` and `applied_before_line` also takes `company_history`, so the All jobs list reads no posting text and fetches the history once (#1403)
<repo>/src/findajob/web/view_prefs.py       # per-tab persistence of filter / sort / cols state in the `view_prefs` table: `save`, `load`, `reset`, `ALLOWED_TABS` (the board's eight tabs plus `jobs`, the All jobs list's row choices, #1403)
<repo>/src/findajob/web/filters/registry.py # the per-tab `ColumnSpec` tuples and `STORAGE_TAB_COLUMNS`; `ALL_JOBS_FILTERS` (match, remote, found, applied) and `APPLIED_AT_SQL` serve the All jobs list and are not board tabs (#1403)
<repo>/src/findajob/web/all_jobs.py          # the All jobs list (#1403): `VIEWS` (16 chips, the last one `archived`, each a stable id and a stored condition), `view_url` and `counts` (the #1404 contract), `view_where` (a chip's stored condition, read by Next steps), `ListState` (the URL as a value), `list_query`, `SORTS`, `row_view` / `RowView`, `origin_from` (reads a job page's `from` and list state, #1461), `BLOCKING_APP_STAGES_SQL`, and `load_display` / `save_display` / `reset_display` (row choices per chip in `view_prefs` key `jobs`); plain Python; the `closed` filter (#1485)
<repo>/src/findajob/web/routes/all_jobs.py   # GET /jobs/ (the list), GET /jobs/rows (Show more; 303 to the page without HX-Request), GET /jobs/live-rows (the poll of the rows in flight, #1138), POST /jobs/view-prefs (save or reset one chip's row choices; a plain form), POST /jobs/bulk (one action over many jobs, #1463; a plain form); linked from the top bar, decide's "See all as a list" and Next steps' strip and summary cards; `collapse_params` (also used by `routes/jobs.py`); keeps `done`/`job` and the `bulk*` result parameters through the cold-load redirect and shows the result lines (#1461, #1463)
<repo>/src/findajob/web/all_jobs_bulk.py     # bulk actions on the All jobs list (#1463): the approved words, `count_words`, `VIEW_ACTIONS` (the actions each chip offers), `needs_confirm`, and the result parameters (`result_pairs`, `parse_result`, `bulk_line`); no request text is echoed
<repo>/src/findajob/web/accept_offer.py     # "I accepted this offer" (#1468): the words, `sheet_view`, the result parameters (`result_pairs`, `parse_result`), `shows_card` and the result card (`result_lines`); no request text is echoed
<repo>/src/findajob/web/templates/all_jobs/ # All jobs list templates (#1403): `list.html` (page, search form, chips, active filters, the bulk form and its confirm dialog), `_rows.html` (a page of rows and its Show more), `_row.html` (one job, with its tick box), `_live_rows.html` (the rows a poll sends back, #1138), `_filters_sheet.html`, `_show_sheet.html` (Show on each row and Compact)
<repo>/src/findajob/web/next_steps.py       # the Next steps rules (#1404): `Step`, `Action`, `Home`, `PER_KIND_MAX`, the job steps (`decide_step`, `ready_steps`, `researching_steps`, `interviewing_steps`, `no_reply_steps`), the questions and setup steps, `rule_steps` (a card per pending rule, #1406), `money_steps` (budget and low-credit cards, #1405), `strip`, `greeting`, `in_flight`, `digest`, `page_notice` and `build`; `Action` (a link, or a form post with `fields` and an optional `Sheet`), `NOTICES` and `DONE_NOTICES` for the page's notices; plain Python; `closed_step` and `closed_result` (the closed-postings card and its Undo line, #1485)
<repo>/src/findajob/web/queue_words.py      # the words for a job waiting in the prep queue (#1523) and which of them a page shows: job page, list rows, lines above Researching, Next steps cards; imports nothing from `findajob.web`
<repo>/src/findajob/web/setup_reminders.py  # the three setup-reminder conditions (#1404): `sources_reminder`, `budget_reminder`, `timezone_reminder`; shared by the board banners (`routes/board.py` delegates) and Next steps; read the banners' dismissal cookies, write nothing
<repo>/src/findajob/web/routes/next_steps.py # GET /next/ (the Next steps page) and GET /next/steps (the `#next-body` fragment: 204 when `v` equals the digest and work is in flight, 303 without HX-Request); no route of its own beyond the two GETs (its in-place buttons post to existing routes with `next=next`); reads `?done=` and `?action_error=` for the notice, and `?job=` for the result line (#1461); reads the budget file, `credit_lookup()` and the pass reasons before its snapshot; the home page: `/` redirects to it and the top bar links to it
<repo>/src/findajob/web/templates/next_steps/ # Next steps templates (#1404): `next.html` (the page shell; includes `_body.html`), `_body.html` (the `#next-body` region: heading, strip, steps, researching cards, Also, empty state; carries the poll trigger only while work is in flight, and the trigger waits while a `dialog[open]` sheet is open; renders in-place form buttons and sheets); the notice sits in `next.html`, above the polled body)
<repo>/src/findajob/web/rejection_words.py  # leaf module (no imports): the words of the rejection-email answers (Yes, No, Different job…, Applied outside findajob, the job sheet) and `EMAIL_MOVED`, read by `routes/rejections_review.py` and `next_steps.py` so there is one copy and no import cycle (#1406)
<repo>/src/findajob/web/rule_button_words.py # leaf module (no imports): `HIDE_THEM` and `SKIP`, read by `routes/filter_proposals.py` and `next_steps.py` (#1406)
<repo>/src/findajob/web/learned.py          # the Learned page's rules (#1405): `match_summary`, `passed_reasons`, `rules_in_use`, `rule_words` (a rule in plain words, never the pattern), `user_rules_in_use` (the user's title rules in plain words), `rules_card` (the card's rows: `RulesCard`, with a `SetupRuleInUse` for a flagged or narrowed setup rule), `narrowed_note`, `offer_note`, `rule_notice`, `flag_line`, `undo_body`, `companies`, `emails_confirmed`, the fixed `NOTICES` and `page_notice`; plain Python
<repo>/src/findajob/web/spending.py         # the Spending page's rules (#1405): `build` (week, month, likely, credit tiles; budget notice; cost per job and the typical cost), `budget_state` (`none`, `ok`, `nearly` at 80%, `used_up`), `operation_groups` (cost operation → plain group); money through `format_cost`; plain Python
<repo>/src/findajob/web/routes/learned.py   # GET /learned/ — five cards: match verdict, why you passed, rules in use with Undo, companies found, emails confirmed; Undo posts to `/board/filter-proposals/{id}/revert` with `next=learned`, or to `POST /learned/my-rules/{rule_id}/undo` for any other title rule (#1406); `POST /learned/title-rules/{rule_id}/show`, `/keep` and `/narrow` answer a flagged rule and `/hide-all` undoes a narrowing (#1474, #1537); the five unsafe routes here are plain forms
<repo>/src/findajob/web/routes/spending.py  # GET /spending/ — this week, this month so far, likely this month, credit left, cost per job; no unsafe route; linked from the Setup menu and from Next steps' "See spending" button on a money card
<repo>/src/findajob/web/templates/learned/  # Learned templates and the three restyled review pages (#1405): `learned.html`, `_rule_check.html` (a title rule's flag, offer and narrowing with their forms, #1474, #1537), `_undo_sheet.html` (the Undo sheets for a suggested rule and for a user rule, shared with the rules page), `score_check.html`, `rules.html`, `_rule_card.html` (a suggested rule; Advanced holds the pattern), `_rule_confirm.html`, `emails.html`; the old `board/score_check.html`, `filter_proposals.html`, `board/_filter_proposal_card.html`, `board/_filter_proposal_confirm.html` and `rejections_review.html` stay for rollback
<repo>/src/findajob/web/templates/spending/ # `spending.html` — the Spending page (#1405)
<repo>/src/findajob/web/static/all_jobs.js   # All jobs list (#1403): the Copy link button, the current chip scrolled into view, the poll of the rows in flight (#1138) and the bulk bar (counts the ticks, asks before a large batch); never writes the address bar
<repo>/src/findajob/web/static/clipboard.js  # `window.findajobCopyText(text)` → Promise<boolean>: `navigator.clipboard` first, then a temporary-textarea `execCommand('copy')` for plain-http pages (#1403)
<repo>/src/findajob/web/static/vendor/      # vendored htmx, Alpine.js and Tailwind Play at exact versions; VERSIONS.md lists each file's version and hash (tests/test_web_vendored_assets.py)
<repo>/src/findajob/web/title_drafting.py   # drafts a word-boundary title rule from a job title (`draft_title_pattern`, `draft_title_tokens`); shared by the board's Exclude modal and the job page's Hide sheet (#1401)
<repo>/src/findajob/web/job_documents.py     # the job page's documents: folder files grouped per step with the user's names, earlier versions, flashcard cards; plain Python (#1400)
<repo>/src/findajob/web/templates/jobs/      # job page templates (#1400): `job.html`, `_doc.html` (one document row), `_pack.html` (interview prep pack), `_listen.html`, `_learned.html` ("passed on" note), `_actions.html` (the action panel, notices and undo toast), `_sheets.html` (confirm, different-job and Hide sheets), `_accept_sheet.html` (the accept-offer sheet) and `_accept_result.html` (its result card; #1468), `_other_jobs.html` (the different-job search results; #1401), `read.html` (document read view), `_save_result.html` (save sentence); `_hide_sheet.html` (the `hide_sheet` macro, shared with the decide deck, #1402), `_posting.html` (the `posting_inner`, `posting_block` and `tidy_attrs` macros: the formatted posting, Show original and the on-open tidy trigger, shared by the job page and the decide card, #1512), `_posting_body.html` (the fragment `POST /jobs/{fp}/posting/tidy` answers with)
<repo>/src/findajob/web/templates/decide/    # decide deck templates (#1402): `decide.html` (page, notices, progress), `_card.html` (one card: facts, the posting in a `<details>`, choices, chips, keys line, Skip, Open the job page), `_end.html` (end, skipped, first-run and searching states, Search now)
<repo>/src/findajob/web/static/job_page.js   # job page helpers (#1400): Copy (through `clipboard.js`) and Download (Blob) promises that resolve to null or the error sentence, and the flashcard viewer; strips `done` and `action_error` from the address bar (#1401)
<repo>/src/findajob/web/static/decide.js     # decide deck keys (#1402): r research, l later, p pass, → skip, with modifier/input/dialog guards; strips `done` and `action_error` from the address bar
<repo>/tests/test_web_ui_shell.py            # redesign shell tests (#1399): `/ui/` classes, no Tailwind or external origin, match-mark boundaries, nav links resolve to GET routes, plain copy
<repo>/tests/test_default_location_check.py # no places listed (#1475): the location check assumes the US, when it stays off, the unchanged scorer prompt, a whole run, the line on the /config/ page
<repo>/tests/test_posted_date.py            # when a job was posted (#1135): each source's date, what a search stores, the words on the three pages, the sort
<repo>/tests/test_every_place.py            # every place a board lists (#1637): a search over a job in every stage adds none again and changes no row, the four readers, the location check, the scorer prompt, the pages
<repo>/tests/test_web_ui_dark_mode.py        # dark mode (#1408): one `prefers-color-scheme` switch, a dark value for every colour token, each text/background pair at 4.5:1 in both themes
<repo>/tests/test_web_nav_both_layouts.py # one top bar in both layouts (#1406): same items in the same order, GET routes, marked item, `hx-boost="false"`, no spend chip, no footer, the matching rule
<repo>/tests/test_web_about.py          # the About page (#1406): version line, What's new URL (`update_check.release_notes_url`), Help, plain copy
<repo>/tests/test_web_switch_over.py     # the old pages' redirects (#1406): every `TARGETS` entry's 302 and location, anonymous 401 before any redirect, a fresh stack to `/onboarding/`, POSTs and fragments untouched, nothing reflected from the query, `FINDAJOB_CLASSIC_PAGES` read per request, the boosted-reload answer (`HX-Redirect`, encoded path, no switch dependence)
<repo>/tests/test_container_smoke_page_check.py  # the container smoke script's page check (#1583): the address and text are read from the script and requested from the real app; the script's check block runs against a small local server
<repo>/tests/test_web_import_order.py     # each page module (`next_steps`, `spending`, `learned`, `decide`, `all_jobs`, `routes.about`) imports on its own in a fresh process (#1406)
<repo>/tests/test_job_page_main_button.py   # the job page's buttons are ones the server accepts (#1548): the form address is read from the rendered page and posted; outreach jobs new, researched, failed and folder-missing, ordinary jobs, a Word-only briefing
<repo>/tests/plain_copy.py                   # `assert_plain(html)` / `visible_text(html)` — rejects jargon, model ids, signed numbers and marks out of ten in a page's visible text; reused by the redesign page tests (#1399)
<repo>/tests/test_centered_blocks.py        # every centered-block shape normalizes, centers in the web view and in pandoc, never prints its markers (#1500)
<repo>/tests/test_text_only_documents.py    # Word files have no images or raw formatting; job-page text conversion runs in pandoc's safe mode
<repo>/tests/test_markdown_lists.py         # list indentation normalized for both renderers (2-/3-/4-space nesting, numbered items with sub-bullets, fences untouched, docs unchanged, pandoc) and drop_repeated_title (#1494)
<repo>/tests/test_markdown_links.py         # every relative link and image in tracked Markdown resolves to a file (#1156); fenced code and code spans are skipped, anchors are not checked
<repo>/tests/db_template.py                  # the migrated database that init_test_db copies, built once per test process (#1207)
<repo>/tests/job_page_seed.py                # seeding helpers for the job page tests (#1400): app on a temp base, fictional jobs, stage history, prep folders, cost rows
<repo>/tests/test_posting_text.py # `classification.is_fetch_placeholder` and `job_story.posting_text`: the four fetch placeholders read as no posting, real text is kept (#1512)
<repo>/tests/test_posting_format.py, test_posting_guard.py, test_posting_render.py, test_posting_fixtures.py, test_posting_tidy.py, test_posting_formatter_role.py # the posting tidier (#1512): the plain layout, the word guard, the posting renderers, the synthetic fixtures, the claim/cache/call, the role file
<repo>/tests/test_web_posting_tidy_route.py # the posting on the decide card and the job page and `POST /jobs/{fp}/posting/tidy` (#1512): layout, Show original, when the tidy is offered, 403/404/200/204, never a model call on a GET
<repo>/tests/test_migration_0024_posting_tidy.py # migration 0024 (#1512): `jobs` gains `jd_clean_md` and `jd_clean_key`, both NULL on every existing row
<repo>/tests/test_migration_0025_rapidapi_quota.py # migration 0025 (#1094): the `rapidapi_quota` table, its columns and key, and that it applies on a fresh database
<repo>/tests/test_migration_0027_dead_boards.py # migration 0027 (#1473): the `dead_boards` table, its columns and key, and that it applies on a fresh database
<repo>/tests/test_migration_0031_prep_queue.py # migration 0031 (#1523): the `prep_queue` table and its constraints, and what `prep_queue_leave` removes and keeps
<repo>/tests/test_migration_0032_closed_jobs_indexes.py # migration 0032 (#1485): the two indexes change no row, and the closed-jobs read and the archive lists read only them
<repo>/tests/test_migration_0033_posted_again.py # migration 0033 (#1485): the two `posting_checks` columns are added and rows are kept
<repo>/tests/test_migration_0034_prep_queue_agreed.py # migration 0034 (#1584): `prep_queue.agreed` is added and limited to its two values, rows are kept and `prep_queue_leave` still works
<repo>/tests/test_posted_again.py             # a closed job that is posted again (#1485): what a run lists, what comes back, the one transaction, the older-text mark
<repo>/tests/test_prep_queue.py              # the `prep_queue` module (#1523): add, remove, clear, places, the SQL fragments
<repo>/tests/test_prep_queue_claim.py        # a prep claimed from a queue row, and taking a job out of the queue (#1523)
<repo>/tests/test_prep_queue_start.py        # one pass over the queue (#1523): order, slots, every gate outcome, errors before and after the claim
<repo>/tests/test_prep_run_lock.py           # the run lock of prep and interview-prep runs (#1586): real processes and locks, the real scripts
<repo>/tests/test_watchdog_ended_prep.py     # the watchdog's pass over ended prep and interview-prep runs (#1586)
<repo>/tests/prep_run_procs.py               # a temporary instance with real prep processes, for the two files above
<repo>/tests/fixtures/prep_standin.py        # the real prep and interview-prep scripts with stand-in AI calls, parked at its first one; also mounted by scripts/test_prep_restart.sh
<repo>/tests/test_prep_queue_holds.py        # budget and credit holds and the start click (#1523): only the click clears a hold
<repo>/tests/test_prep_queue_worker.py       # the queue's worker (#1523): one pass, the restore lock, the notice for a job that could not start, the thread's life
<repo>/tests/prep_queue_seed.py              # shared fixture for the three files above: a temporary instance with launches, notices and credit faked
<repo>/tests/test_queue_words.py             # the queue's words and which state shows which (#1523)
<repo>/tests/test_dead_boards_store.py       # the `dead_boards` store (#1473): record, prune, pick, marks
<repo>/tests/test_board_health.py            # the dead-board rule and the board-to-line map (#983, #1458, #1473)
<repo>/tests/test_board_resolver.py          # the slug resolver: candidates, identity, outcomes, never switching to another company's board (#1473)
<repo>/tests/test_board_repair.py            # `repair_dead_boards`: rewrite, cap, undo, locked write (#1473)
<repo>/tests/test_triage_board_repair_hook.py # triage runs the repair once, after the fetch (#1473)
<repo>/tests/test_health_check_dead_boards.py # the health check's NOTE and WARN lines for dead boards (#1473)
<repo>/tests/test_ntfy_recent_log_events.py # recent_log_events reads the newest rotated log too; damaged files, a rotation mid-read (#1541)
<repo>/tests/test_migration_0026_linkedin_company_waits.py # migration 0026 (#1529): the `linkedin_company_waits` table, its columns and key, and that it applies on a fresh database
<repo>/tests/test_fetchers_linkedin_outcome.py # the LinkedIn get's outcome (#1529) and the unchanged legacy dict
<repo>/tests/test_company_waits.py # the waits module (#1529)
<repo>/tests/test_triage_linkedin_company_waits.py # triage with waiting LinkedIn alerts (#1529): wait, retry, resolve, give up, owed count, `jobs_fetched`
<repo>/tests/test_rapidapi_quota_store.py # the quota store (#1094): row round trip, empty row for a new key, `rows_for_key`, never creates a database file
<repo>/tests/test_rapidapi_quota_rules.py # the guard's pure rules (#1094): settings and unreadable values, the fits rule, period and reset, header parsing, the two user strings
<repo>/tests/test_rapidapi_quota_gate.py # `rapidapi_get` (#1094): atomic reservation across connections, refusal, retry, the owed count, faults fail closed, events and the one notice
<repo>/tests/test_triage_rapidapi_quota.py # triage with the quota guard (#1094): a paused run continues, the run summary, the Gmail owed count
<repo>/tests/test_rapidapi_gate_inventory.py # every RapidAPI request in src/ and scripts/ goes through `rapidapi_get` (#1094)
<repo>/tests/test_job_story.py, test_job_documents.py # the job page's pure modules (#1400): history replay, labels, steps, document grouping
<repo>/tests/test_web_job_page.py, test_web_job_page_copy.py # the job page route (#1400): sections, no-folder jobs, documents, the interview pack and Listen; plain copy and no money across every job state
<repo>/tests/test_research_state.py, test_research_company.py # the three-way research check, and the company research calls without a prep (#1585)
<repo>/tests/test_interview_research_save.py, test_interview_research_run.py, test_web_interview_research.py # interview prep on a job without research: the save, the run, the job page (#1585)
<repo>/tests/test_paste_posting.py            # the pasted posting (#1575): the gate, the box, the route and the four steps after a save
<repo>/tests/test_web_job_actions.py, test_job_actions.py, test_title_drafting.py # the job page's actions (#1401): every route, refusal code, notice, sheet and Hide check; the pure action model; title drafting
<repo>/tests/test_redo_research.py           # redoing the research (#1584): the folder answers, the resets to the starting stage, Phase A beside the old folder and its notices
<repo>/tests/test_web_redo_research.py       # its pages (#1584): the button per state, the sheet, the click, each refusal, the queue sentence and the older pages
<repo>/tests/test_web_job_return.py # the job page's way back to its list (#1461): the origin in the address, the back link, every form carrying it, crafted values, the return to All jobs or Next steps with the one-line result and Undo, and the `return_to` units
<repo>/tests/test_web_job_return_decide.py # a job opened from the new-matches deck (#1461): the card's link carries the deck's place, Back to new matches, Pass and Later return to the deck one card on, crafted values dropped
<repo>/tests/test_web_job_page_notes.py # editing notes on the job page (#1406): `actions.save_notes`, `POST /jobs/{fp}/notes` (303 `?done=notes_saved#notes`, 404), the form and the notice; the board route keeps its blur/keyup behaviour
<repo>/tests/test_web_job_page_progress.py # the job page's poll (#1138): `GET /jobs/{fp}/progress` answers 204, reloads or redirects; the poller is on the page only while work runs
<repo>/tests/test_actions_gates_prep.py, test_actions_gates_transitions.py, test_actions_prep_plumbing.py, test_applied_onward_guard.py, test_board_gate_order_routes.py, test_materials_regenerate_budget.py # the shared gate functions (#1401): outcomes and gate order per function, the moved prep plumbing, Research and Redo refusing at or after applied, the board's refusals-first order at route level, the materials Redo budget check
<repo>/tests/test_applied_day_undo.py         # the applied day and no-reply clock (#1544): an undo back to applied (four kinds, real gates) keeps the day, a re-apply moves it, bulk equals single, the fallback, a bounded query count
<repo>/tests/test_undo_chains.py              # chained undos unwind instead of looping (#1481, #1362): each restore source then Un-interview on gate functions and board routes, already-looped and incomplete histories, a second application, the Undo Applied window (entry time, real apply only) and the sent-materials snapshots surviving an undo back to applied
<repo>/tests/test_materials_return_to_job.py # `next=job` (#1400): redirects and anchors, ignored values, the read view, the save sentence
<repo>/tests/test_new_matches.py, test_decide.py # the decide queue (#1402): membership equals the classic Dashboard and Review tab; the deck model: progress, next-search words, check reasons, card buttons and facts
<repo>/tests/test_web_decide.py, test_web_decide_copy.py # the decide page (#1402): cards, choices through `next=decide`, notices, skip, end states, Search now, keys; plain copy in every state
<repo>/tests/test_all_jobs.py, test_all_jobs_state.py # the All jobs list's model (#1403): chip conditions, exclusivity, counts, the decide-deck contract, the set-aside and kept-briefing rules and the row model; `ListState` parse and url, filters, search escaping, sorts and paging
<repo>/tests/test_web_all_jobs.py, test_web_all_jobs_prefs.py, test_web_all_jobs_copy.py, test_web_all_jobs_bulk.py # the All jobs routes (#1403): page, Show more, Copy link scripts, no `hx-*` on filters; saved row choices, cold-load merge, reset and a busy database, the cross-site 403; plain copy in every chip and state; the bulk route (#1463): validation, targets from the view, cap, confirm, result params, cold-load
<repo>/tests/test_web_all_jobs_live.py       # the rows in flight on All jobs (#1138): marks per state, the poll's 204 and changed rows, a job that is gone, the limit, the poll's conditions
<repo>/tests/test_next_steps.py, test_setup_reminders.py # the Next steps rules (#1404): decide, ready split, researching, interviewing and no-reply steps, the questions, setup steps, strip, greeting, `in_flight` and `digest`; the setup-reminder conditions and cookies
<repo>/tests/test_web_next_steps.py, test_web_next_steps_copy.py, test_web_next_steps_unlinked.py # the Next steps routes (#1404, #1406): page, steps, empty states, setup cookies, the poll and its 204, no unsafe route, statement count; plain copy in every step and state; the top bar and decide link to `/next/`
<repo>/tests/test_web_next_steps_in_place.py # the Next steps buttons (#1406): `next=next` per route family (state changed, 303 to `/next/` and its codes, HTMX and other `next` values unchanged, danger confirm never bypassed), the notices and that unknown codes are never echoed, Update now only with the Watchtower trigger, the poll's `dialog[open]` filter, no route added
<repo>/tests/test_web_user_rule_undo.py     # undo of a user rule on Learned and the rules page (#1406): the route, ids, `next`, notices on both pages, the suggested revert with `next=rules`
<repo>/tests/test_title_rule_narrow.py, test_title_rule_narrow_gate.py # narrowing a title rule (#1537): the words offered and when there is none; the narrow and undo gates, their put-back and "Hide jobs like this"
<repo>/tests/test_learned.py, test_web_learned.py, test_web_learned_spending_copy.py # the Learned page (#1405): the card rules (verdict, reasons, `rule_words`, companies, emails) and the route: five cards, Undo through the existing revert gate with `next=learned`, notices, the five plain-form unsafe routes (undo, show, keep, narrow, hide-all), linked from the top bar, statement count; plain copy in every Learned, Spending and restyled-page state
<repo>/tests/test_spending.py, test_web_spending.py, test_cost_rollups_spending.py, test_openrouter_credits.py # the Spending page (#1405): tiles, budget state, credit variants, per-job groups, statement count, linked from the Setup menu and from the See spending buttons of Next steps' money cards, the job page and decide; the new `cost_rollups` helpers; `credit_lookup` and `credit_remaining`
<repo>/tests/test_routes_score_check.py, test_routes_filter_proposals.py, test_routes_rejections_review.py # the three restyled review pages (#1405): plain words, unchanged routes and HTMX targets, `hx-boost="false"` on the old links into them, the fixed pattern-error sentence
<repo>/tests/test_migration_0020_view_prefs_jobs.py # migration 0020 (#1403): `view_prefs` keeps every row and accepts `jobs`
<repo>/tests/test_migration_0022_archive_flag.py # migration 0022 (#1465): `jobs` gains `archived_at` and `archive_batch`, both NULL on every existing row
<repo>/tests/test_migration_0023_company_title_index.py # migration 0023 (#1461): the expression index exists, keeps every row, and the sibling subquery of `DASHBOARD_BASE_WHERE` and `MATCH_WHERE` searches it
<repo>/tests/test_migration_0030_next_steps_index.py # migration 0030 (#1593): the index is added to a database with jobs without changing a row or an answer, the chip counts, kept-briefing read and new-match queue use it, and the null-score retry keeps its order
<repo>/tests/test_actions_archive.py          # the archive flag's gates and helpers (#1465): `request_archive`, `request_unarchive`, `archive_jobs`, `unarchive_jobs`; stage, folder, `feedback_log` and stage history untouched; the audit row; races
<repo>/tests/test_actions_accept_offer.py, test_accept_offer_words.py, test_web_accept_offer.py # accepting an offer (#1468): the mark and badge rule, the gate's order, refusals and partial failure; the words and result parameters; the sheet, routes and result card
<repo>/tests/test_notify_archived.py          # the apply reminder, daily stats, health check and waitlist nudge leave archived jobs out and keep counting history (#1465)
<repo>/tests/test_triage_archived_refetch.py  # a triage re-fetch of an archived posting leaves it archived (#1465)
<repo>/tests/test_web_archive.py              # Bring back (#1465): the Archived chip's row form, `POST /jobs/{fp}/unarchive`, the list's result line and the archived job page's single button
<repo>/tests/test_actions_archive_sweep.py   # the sweep gates (#1466): lists and defaults, never-swept stages, the local-day boundary, one batch, no feedback_log or stage row, confirm-time re-select, busy writer, undo by batch
<repo>/tests/test_web_archive_sweep.py        # the Archive old jobs page (#1466): counts, ticks, the confirm, the result notice, Undo and the crafted-value cases
<repo>/tests/test_web_archive_sweep_list.py   # the Archived chip's one line per sweep or closed-jobs archive with Undo, and its link to Archive old jobs (#1466, #1485)
<repo>/tests/test_actions_archive_closed.py  # the closed-postings gates (#1485): which jobs, the digest check, undo by batch, the query plan
<repo>/tests/test_web_archive_closed.py      # the /archive-closed/ posts and their notices on Next steps (#1485)
<repo>/src/findajob/prep/orchestrator.py     # prep_application implementation (called by scripts/prep_application.py shim)
<repo>/src/findajob/prep/run_lock.py         # the flock each prep and interview-prep run holds on data/.prep-runs/<task id>.lock for its whole life: how the watchdog proves a run has ended (#1586)
<repo>/src/findajob/prep/failure_words.py    # the research and drafts "Prep failed" notice texts and their readers, shared by the orchestrator and `actions` (#1523); the texts for a failed or refused research redo (#1584)
<repo>/src/findajob/prep/briefing.py         # canonical find_briefing()/read_briefing() resolver — single source of truth for the 4 briefing readers (podcast/study/interview-prep/Phase-B), handles Title-Cased + bare briefing.md (#1031); has_kept_briefing() is the drafts gate's test of a job's own folder, shared by resurface_briefing, the job page and new_matches (#1548); research_state() answers ready, missing or unknown for interview prep (#1585)
<repo>/src/findajob/prep/redo.py             # folder_contents(): whether a prep folder holds sent files, drafts, interview files, none, is gone or cannot be read; actions.redo_scope decides from it (#1584)
<repo>/src/findajob/prep/resume_markers.py   # split master-resume sections marked "not for submitted resumes"; find copied marked text in a tailored resume (#1098)
<repo>/src/findajob/prep/resume_sections.py  # remove a tailored-resume Education section that holds only [MISSING: ...] flags (#1224)
<repo>/src/findajob/prep/letter_voice.py      # find cover-letter sentence shapes that read as machine-written; rewrite request; the job page's flag file (#1478)
<repo>/src/findajob/prep/change_report.py    # line diff for resume_change_reviewer; check every passage its JSON quotes and render the Resume Changes report (#1099)
<repo>/src/findajob/find_contacts.py         # find_contacts implementation (called by scripts/find_contacts.py shim)
<repo>/src/findajob/critique_aggregator/      # recruiter_critic aggregator (#265) — parse, anchor (fuzzy source-line), cluster, corpus, analyze, report, pipeline

# ── Remaining modules and assets (one line per file) ──
<repo>/src/findajob/analyze_feedback.py                   # Feedback loop analysis — no LLM, pure SQL + Python
<repo>/src/findajob/background_tasks.py                   # helpers for the `background_tasks` table
<repo>/src/findajob/classification.py                     # Boolean classifiers + JD text quality / boilerplate filters
<repo>/src/findajob/cliargs.py                            # Positional arguments for the detached job-prep entry points
<repo>/src/findajob/config_loader.py                      # Loads prefilter rules and companies-of-interest from gitignored configs
<repo>/src/findajob/cost_tracking.py                      # cost_log row writer for `findajob.llm.openrouter` callers
<repo>/src/findajob/critique_aggregator/analyze.py        # Aggregate flagged items into the report's three surfaces (#265)
<repo>/src/findajob/critique_aggregator/anchor.py         # Fuzzy-anchor a quoted critique fragment to a source line (#265)
<repo>/src/findajob/critique_aggregator/cluster.py        # Cluster anchored critique flags by source line (#265)
<repo>/src/findajob/critique_aggregator/corpus.py         # Corpus scan + flag assembly for the critique aggregator (#265)
<repo>/src/findajob/critique_aggregator/parse.py          # Parse a recruiter_critic `critique.md` body into its three sections (#265)
<repo>/src/findajob/critique_aggregator/pipeline.py       # Top-level orchestration for the critique aggregator (#265)
<repo>/src/findajob/discoverer/prompt.py                  # Prompt builder for the company_discoverer role
<repo>/src/findajob/discoverer/writer.py                  # Atomic temp+replace writer for the discoverer output pair
<repo>/src/findajob/env_file.py                           # Atomic, owner-only writes for files that hold secrets (`data/.env`, `config/gmail.json`)
<repo>/src/findajob/fetchers/adapters/_keys.py            # shared RapidAPI key resolver (#414)
<repo>/src/findajob/fetchers/adapters/_locations.py       # reader for the instance's target locations (#372)
<repo>/src/findajob/fetchers/adapters/_slugs.py           # shared parser for `feed_urls.txt` company lines
<repo>/src/findajob/fetchers/adapters/algora_bounties.py  # AlgoraBountiesAdapter: the Algora public bounty API
<repo>/src/findajob/fetchers/adapters/ashby.py            # AshbyAdapter: company boards from `feed_urls.txt`
<repo>/src/findajob/fetchers/adapters/base.py             # the `JobSourceAdapter` Protocol and the result dataclasses (#408)
<repo>/src/findajob/fetchers/adapters/gem.py              # GemAdapter: Gem GraphQL board feed (#249)
<repo>/src/findajob/fetchers/adapters/gmail.py            # GmailLinkedInAdapter: LinkedIn and Indeed alert emails read over IMAP
<repo>/src/findajob/fetchers/adapters/greenhouse.py       # GreenhouseAdapter: company boards from `feed_urls.txt`
<repo>/src/findajob/fetchers/adapters/himalayas.py        # HimalayasAdapter: the public Himalayas JSON feed
<repo>/src/findajob/fetchers/adapters/hn_firebase.py      # HNFirebaseAdapter: Hacker News monthly hiring threads
<repo>/src/findajob/fetchers/adapters/jobicy.py           # JobicyAdapter: the public Jobicy JSON feed
<repo>/src/findajob/fetchers/adapters/jobs_api14.py       # JobsApi14Adapter: the jobs-api14 RapidAPI feed (LinkedIn coverage)
<repo>/src/findajob/fetchers/adapters/jobs_api14_bing.py  # JobsApi14BingAdapter: Bing coverage through the jobs-api14 feed (#422)
<repo>/src/findajob/fetchers/adapters/jobs_api14_indeed.py # JobsApi14IndeedAdapter: Indeed coverage through the jobs-api14 feed (#414)
<repo>/src/findajob/fetchers/adapters/lever.py            # LeverAdapter: company boards from `feed_urls.txt`
<repo>/src/findajob/fetchers/adapters/remote_ok.py        # RemoteOkAdapter: the public Remote OK JSON feed
<repo>/src/findajob/fetchers/adapters/remotive.py         # RemotiveAdapter: the public Remotive JSON feed
<repo>/src/findajob/fetchers/adapters/we_work_remotely.py # WeWorkRemotelyAdapter: the public We Work Remotely RSS feed
<repo>/src/findajob/fetchers/adapters/workday_cxs.py      # WorkdayCXSAdapter: direct Workday CXS API ingestion (#617)
<repo>/src/findajob/gmail_imap.py                         # Gmail IMAP client for findajob
<repo>/src/findajob/interview/flashcards.py               # Flashcard deck builder: LLM JSON → .apkg (Anki) + .csv (Quizlet) + .json (UI)
<repo>/src/findajob/jsonl_tail.py                         # Bounded tail of pipeline.jsonl. Yields decoded events newest-first
<repo>/src/findajob/llm/role_runner.py                    # LLM role runner — single OpenRouter call wrapped with cost-log persistence
<repo>/src/findajob/llm_parsing.py                        # LLM-output JSON extraction + schema validation
<repo>/src/findajob/metrics/config_changes.py             # Config-change detector for hybrid-windowing causal attribution
<repo>/src/findajob/notifications/apply_reminder.py       # Daily nudge with quip + checklist — user-facing
<repo>/src/findajob/notifications/cli.py                  # Dispatch table + entry point for the notifications CLI
<repo>/src/findajob/notifications/daily_stats.py          # Morning summary of pipeline state — user-facing notification
<repo>/src/findajob/notifications/feedback_review.py      # Analysis of jobs the user has passed on — user-facing
<repo>/src/findajob/notifications/health_check.py         # Operator diagnostic — surface errors and stale automations
<repo>/src/findajob/notifications/ntfy.py                 # Shared infrastructure for the notification suite
<repo>/src/findajob/notifications/send_raw.py             # Passthrough notification — `notify-py send-raw <title> <body>`
<repo>/src/findajob/onboarding/key_validation.py          # Format validators for API keys collected at onboarding
<repo>/src/findajob/onboarding/keys.py                    # This instance's API keys: one writer and one reader
<repo>/src/findajob/onboarding/openrouter_smoke.py        # Smoke-check a user-supplied OpenRouter API key (#328)
<repo>/src/findajob/onboarding/rapidapi_smoke.py          # Smoke-check a user-supplied RapidAPI key at onboarding Step 1 (#689)
<repo>/src/findajob/onboarding/voice_processor.py         # Voice sample cleaning + redaction for onboarding (#262)
<repo>/src/findajob/prep/cost_projection.py               # Per-prep cost projection at `_run_prep_phase_a` start (#713)
<repo>/src/findajob/prep/docx_postprocess.py              # Cosmetic post-processing for prep output documents
<repo>/src/findajob/prep/docx_render.py                   # Pandoc wrapper for rendering prep markdown into the reference-doc-themed .docx; made in two steps, with no images or raw formatting in the .docx
<repo>/src/findajob/prep/text_only.lua                    # Lua filter run before the Word step (prep and interview notes): an image becomes its caption text, raw formatting is dropped
<repo>/src/findajob/prep/quarantine.py                    # Quarantine stale prep folders before a new prep run
<repo>/src/findajob/prep_naming.py                        # Filename construction for prep folders and outreach drafts
<repo>/src/findajob/profile.py                            # Candidate profile / voice-sample readers
<repo>/src/findajob/rejection_detector/classifier.py      # Three-layer rejection classifier
<repo>/src/findajob/rejection_detector/matcher.py         # Match a classified rejection to a candidate jobs.id
<repo>/src/findajob/rejection_detector/patterns.py        # Pattern data for the rejection-detection classifier
<repo>/src/findajob/speculative/approver.py               # Approver: on operator approve, write 1 jobs row per kept role card
<repo>/src/findajob/speculative/storage.py                # filesystem layout for speculative submissions
<repo>/src/findajob/spend_ceiling.py                      # Monthly LLM spend-ceiling enforcement helpers (#671); over_budget() is the plain read with no alert (#1523)
<repo>/src/findajob/tiers.py                              # Tier resolver for jobs.company_tier population
<repo>/src/findajob/triage/null_score_retry.py            # Re-score manual_review rows whose `relevance_score` is NULL (prior scorer failure)
<repo>/src/findajob/triage/schedule.py                    # Next scheduled triage fire time for UI surfaces (#752)
<repo>/src/findajob/urlcheck.py                           # URL checks for job links: scheme allowlist, host matching, fetch targets
<repo>/src/findajob/version.py                            # Running-version lookup + dependency-free version comparison
<repo>/src/findajob/web/auth.py                           # HTTP Basic Auth middleware for internet-exposed findajob instances (#327)
<repo>/src/findajob/web/auth_env.py                       # Read / write FINDAJOB_AUTH_USER + FINDAJOB_AUTH_PASS in `data/.env`
<repo>/src/findajob/web/company_history.py                # Prior-application history per company — powers the Dashboard + Waitlist history cell added in #234
<repo>/src/findajob/web/constants.py                      # Shared constants for the web app and call sites that need to mirror it
<repo>/src/findajob/web/cron_dispatch.py                  # Shared cron-launch handler used by both `/tools/trigger-cron/{slug}` (#650) and the existing `/board/trigger-triage` banner route (#752)
<repo>/src/findajob/web/cron_registry.py                  # Curated registry of cron tiles for the `/tools/` operator panel (#650)
<repo>/src/findajob/web/discoveries.py                    # Helper for #288 Section B — read `discovered_companies.json` for the Learned page
<repo>/src/findajob/web/filters/query.py                  # Compose a parameterized WHERE-clause fragment from ParsedFilters
<repo>/src/findajob/web/filters/spec.py                   # Column-spec data model: ColumnSpec dataclass + Kind enum + validator
<repo>/src/findajob/web/filters/url.py                    # Parse a request's query-string into a typed ParsedFilters object
<repo>/src/findajob/web/helpers.py                        # Pure helpers for board-row conditional formatting
<repo>/src/findajob/web/routes/onboarding_spend_ceiling.py # GET + POST /onboarding/spend-ceiling/{session_id} — spend ceiling onboarding step (#671)
<repo>/src/findajob/web/routes/onboarding_timezone.py     # GET + POST /onboarding/timezone/{session_id}/ — deterministic timezone capture (#989)
<repo>/src/findajob/web/routes/settings_active_sources.py # #603: /settings/active-sources/ — operator UI for adapter selection
<repo>/src/findajob/web/routes/settings_connections.py    # #614: /settings/connections/ — returning-user maintenance UI for connections.csv
<repo>/src/findajob/web/routes/settings_gemini.py         # GET + POST /settings/gemini/ — Gemini API key management (#870)
<repo>/src/findajob/web/routes/settings_reject_reasons.py # #490: /settings/reject-reasons/ — rich editor for config/reject_reasons.yaml
<repo>/src/findajob/web/routes/settings_spend_ceiling.py  # GET + POST /settings/spend-ceiling/ — monthly LLM spend ceiling (#671)
<repo>/src/findajob/web/routes/settings_timezone.py       # GET + POST /settings/timezone/ — change the operator's IANA timezone (#988)
<repo>/src/findajob/web/routes/speculative.py             # Web routes for speculative ingest (#131 B3)
<repo>/src/findajob/web/routes/tools_actions.py           # Write-side handlers for the `/tools/` operator console (#650)
<repo>/src/findajob/web/routes/tools_logs.py              # `/tools/logs/pipeline/` — bounded tail viewer for pipeline.jsonl (#650)
<repo>/src/findajob/web/routes/update.py                  # Next steps "Update now" button → delegate to Watchtower (#1017)
<repo>/src/findajob/web/static/app.css                    # design tokens and styles for the classic pages
<repo>/src/findajob/web/static/favicon.svg                # the site icon
<repo>/src/findajob/web/static/filters.js                 # filter-bar behaviour for the classic board
<repo>/src/findajob/web/static/focus_panels.js            # focus handling for slide-over panels
<repo>/src/findajob/web/static/onboarding-stream.js       # streams interview turns into the onboarding page
<repo>/src/findajob/web/static/row_fade.js                # fades out a board row after its action succeeds
<repo>/src/findajob/web/update_check.py                   # In-app 'update available' check (#1016)
<repo>/src/findajob/web/verify_auth.py                    # Self-verifies the basic-auth gate from inside the running container (#487)
<repo>/src/findajob/web/watchtower.py                     # Opt-in Watchtower HTTP-API trigger for the Update button on Next steps (#1017)

# ── Other web templates (one line per directory) ──
<repo>/src/findajob/web/templates/board/    # classic board: `dashboard.html`, `applied.html`, `waitlist.html`, `rejected.html`, `not_selected.html`, `fallback.html`, `archive.html` with `_archive_rows.html` and `_archive_actions_cell.html`, and the row cells, modals, banners, toasts and widgets (`_status_cell.html`, `_reject_cell.html`, `_notes_cell.html`, `_exclude_modal.html`, `_reattribute_modal.html`, `_confirm_modal.html`, `_tabs.html`, `_undo_toast.html`, `_stage_change_toast.html`, `_update_banner.html`, `_timezone_banner.html`, `_spend_ceiling_banner.html`, `_first_triage_banner.html`, `_active_sources_banner.html`, `_filter_proposals_widget.html`, `_rejections_widget.html`, `_discoveries_widget.html`, `_path_a_panel.html` and the other `_*_cell.html` partials)
<repo>/src/findajob/web/templates/{_active_filters,_cost_widget,_filters,_gmail_disclosure,_job_row,_job_rows_fragment,_table_header}.html # shared partials for the classic board: filter bar and chips, cost widget, the Gmail disclosure banner, one board row, the row fragment HTMX swaps, the column header
<repo>/src/findajob/web/templates/landing.html # the landing page
<repo>/src/findajob/web/templates/ingest/   # `/ingest/` pages: `form.html`, `_result.html`
<repo>/src/findajob/web/templates/config/   # `/config/` file index (`index.html`) and the file editor (`editor.html`)
<repo>/src/findajob/web/templates/docs/     # the in-app docs viewer: `index.html`, `page.html`
<repo>/src/findajob/web/templates/gmail_config/ # `/config/gmail/` page: `index.html`, `_status_pill.html`, `_validation_error.html`
<repo>/src/findajob/web/templates/materials/ # materials viewer: `index.html`, `folder.html`, `_learned_note.html`
<repo>/src/findajob/web/templates/notifications/ # `index.html`, the in-app notification list
<repo>/src/findajob/web/templates/onboarding/ # onboarding steps and fragments: `index.html`, `interview.html`, `feed_check.html`, `restore.html`, `spend_ceiling.html`, `timezone.html`, `_auth_form.html`, `_turn.html`, `_turn_bubble.html`, `_turn_error.html`, `_feed_check_results.html`, `_voice_redact_failed_banner.html`
<repo>/src/findajob/web/templates/onboarding_connections/ # the onboarding connections step (`index.html`)
<repo>/src/findajob/web/templates/onboarding_feed_config/ # the onboarding feed step: `index.html`, `_live_test_result.html`
<repo>/src/findajob/web/templates/onboarding_gmail_config/ # the onboarding Gmail step (`index.html`)
<repo>/src/findajob/web/templates/settings/ # `/settings/` pages: `active_sources.html`, `backup.html`, `connections.html`, `excluded_employers.html`, `feed_urls.html`, `gemini.html`, `reject_reasons.html`, `spend_ceiling.html`, `timezone.html`, their `_*_save_result.html` and remove/verify partials, `_settings_nav.html`, `_linkedin_export_explainer.html`
<repo>/src/findajob/web/templates/speculative/ # speculative status page and its fragment: `status.html`, `_status_fragment.html`
<repo>/src/findajob/web/templates/tools/    # `/tools/` operator console: `index.html`, `logs.html`, `critique_review.html`, `_trigger_tile.html`

<repo>/scripts/detect_rejections.py                        # rejection detection, run every 30 min (job `detect-rejections`): scans Gmail and writes pending `rejection_suggestions` (#362)
<repo>/src/findajob/critique_aggregator/report.py          # Render an :class:`AggregateResult` to a markdown report (#265)
<repo>/src/findajob/discoverer/parser.py                   # Markdown -> structured parser for the company_discoverer output
<repo>/src/findajob/discoverer/runner.py                   # Orchestration for the company_discoverer pipeline (#284)
<repo>/src/findajob/fetchers/adapters/curation.py          # per-adapter signup metadata shown on `/onboarding/feed-config/`
<repo>/src/findajob/fetchers/adapters/jsearch.py           # JSearchAdapter, retired: listed in `RETIRED_ADAPTERS`, not registered (#1095)
<repo>/src/findajob/fetchers/adapters/registry.py          # `REGISTERED_ADAPTERS`, `RETIRED_ADAPTERS`, `RETIRED_SUCCESSORS` and the helpers triage uses to pick the active adapters
<repo>/src/findajob/filter_proposals.py                    # rejection-mined Stage-1 filter proposals: generate, apply (with the danger recompute), skip, revert
<repo>/src/findajob/interview/orchestrator.py              # Interview-prep orchestrator; with --research it researches the company first (#1585)
<repo>/src/findajob/interview/research.py                  # is the company research there, and saving it without touching existing files (#1585)
<repo>/src/findajob/rejection_detector/parser.py           # Email parsing for the rejection detector
<repo>/src/findajob/speculative/parser.py                  # Validates LLM output from speculative_roles_synth into RoleCard objects
<repo>/src/findajob/speculative/runner.py                  # Speculative research runner
<repo>/src/findajob/triage/contacts.py                     # ingest-side contact lookup; delegates to the one `company_match()` in `find_contacts.py`
<repo>/src/findajob/triage/orchestrator.py                 # `main()` of the daily triage run: fetch, clean, dedup, prefilter, score, write
<repo>/src/findajob/web/routes/board.py                    # the classic board's GET pages, row fragments and filter and view-reset routes
<repo>/src/findajob/web/static/htmx_errors.js              # shows a toast when an HTMX request fails

# ── Entry point scripts (called by supercronic, the web app or the CLI) ──────────────────────────
<repo>/scripts/triage.py                    # daily ingest → score → DB
<repo>/scripts/check_compiled_modules.py    # CI only: fails when a module that importing uvicorn and the web app loads has no current compiled file in the image (#1593)
<repo>/scripts/watchdog.py                  # returns a prep whose process has ended (run lock) and fails an ended interview-prep run, resets stuck prep_in_progress jobs > 60 min and undecided briefings past the decision window (every 10 min cron)
<repo>/scripts/prep_application.py          # entry-point shim → findajob.prep.orchestrator
<repo>/scripts/find_contacts.py             # entry-point shim → findajob.find_contacts
<repo>/scripts/notify.py                    # ntfy push notifications — subcommands: daily-stats, health-check, apply-reminder, feedback-review, send-raw
<repo>/scripts/recompute_learned_scores.py # one-shot recompute of the learned scores in the current mode, `--dry-run` writes nothing (#1391)
<repo>/scripts/eval_learning_loop.py        # entry-point shim → findajob.evals.learning_loop.main (#1331); manual, sets JSP_BASE to a scratch folder before importing findajob
<repo>/scripts/rename_folders.py            # rename company folders to new format (idempotent)
<repo>/scripts/discover_companies.py            # weekly company discovery cron entry
<repo>/scripts/critique_review.py            # entry-point shim → findajob.critique_aggregator.pipeline (#265); manual, writes gitignored report
<repo>/scripts/seed_runtime_config.py       # entrypoint-invoked at every container start; thin shim over findajob.config_seed.seed_runtime_config (#627)
<repo>/scripts/resolve_timezone.py        # entrypoint shim: prints data/timezone's IANA zone for `export TZ` at boot (#981)
<repo>/scripts/analyze_feedback.py                        # entry-point shim → findajob.analyze_feedback
<repo>/scripts/backfill_company_tier.py                   # Backfill jobs.company_tier for existing rows. Idempotent
<repo>/scripts/backfill_jd.py                             # Backfill job descriptions in the pipeline DB
<repo>/scripts/backfill_linkedin_titles.py                # Backfill degenerate `jobs.title` values for gmail_linkedin rows (#656)
<repo>/scripts/backfill_scored_by.py                      # Backfill jobs.scored_by for existing rows. Idempotent
<repo>/scripts/cleanup_reject_reasons.py                  # One-shot cleanup: normalize jobs.reject_reason to the canonical vocabulary
<repo>/scripts/diag/cache_control_spike.py                # manual diagnostic: checks that prompt-cache control passes through the OpenRouter wrapper (#470)
<repo>/scripts/diag/debug_contacts.py                     # manual diagnostic: shows contact matching for a batch of jobs, with per-match detail
<repo>/scripts/diag/validate_resume.py                    # manual diagnostic: mechanical format check of a tailored resume draft
<repo>/scripts/init_db.py                                 # creates or migrates `pipeline.db` (applies pending migrations)
<repo>/scripts/interview_prep.py                          # entry-point shim → findajob.interview.orchestrator (study guide, flashcards, podcast); holds the run lock (#1586)
<repo>/scripts/manual_prep.py                             # reads a manual job file and starts `prep_application.py`
<repo>/scripts/read_env_value.py                          # prints one value from a `data/.env`-style file (#684)
<repo>/scripts/render_crontab.py                          # renders `ops/scheduled-jobs.yaml` plus the `FINDAJOB_<JOB>_*` overrides to the supercronic crontab
<repo>/scripts/rescore_all.py                             # manual: re-scores jobs that have JD text after a scorer model or prompt change; not scheduled
<repo>/scripts/run_speculative_research.py                # detached subprocess entry: runs speculative research for one request id
<repo>/scripts/test_container_integration.sh              # fresh-install smoke test: a throwaway stack with empty mounts runs one triage and checks that a scored job lands in the DB; a pre-tag check
<repo>/scripts/test_prep_restart.sh                       # CI, in the built image with no network: a container restart frees the prep it stopped and a live prep is untouched (#1586)

# ── Candidate content (all gitignored — fill these in after cloning) ────────
<repo>/candidate_context/profile.md         # candidate profile — injected into scoring, resume, CL, outreach
<repo>/candidate_context/master_resume.md   # master resume — injected into prep
<repo>/candidate_context/voice_samples/     # writing samples for CL voice calibration

# ── Config (pipeline operation — mostly gitignored) ──────────────────────────
<repo>/config/paths.env                     # binary path overrides (gitignored; see paths.env.example)
<repo>/config/roles/                        # role .md files (20 roles); the two subdirectories below are prompt text, not roles
<repo>/config/roles/podcast_formats/        # one .md per podcast format (brief, critical_analysis, deep_dive, deep_dive_long, qa_drill); read by interview/podcast_formats.py (#1169)
<repo>/config/roles/user_prompts/           # company_discoverer.md — the discoverer's user-prompt template; must keep {role_headline} and {profile} (#1169)
<repo>/config/model_pricing.yaml            # direct_models: model id, name and per-million-token rates of the models called outside OpenRouter (podcast_tts); shipped config, re-seeded on every start and after a restore (#1169)
<repo>/config/free_models.yaml             # free mode's vetted ids (#1355): free_models (role -> vendor/model:free), paid_only (required roles with no free id), fallbacks (second free id), reasoning_off (roles whose free call turns reasoning off); loaded by model_resolver.load_free_models/load_paid_only/load_free_fallbacks/load_reasoning_off; shipped config, re-seeded on every start; the flag file config/free_mode.yaml is gitignored and never in the image
<repo>/config/free_mode.yaml                # the free-mode switch (`enabled: true|false`), written by /settings/free-mode/ (gitignored, not in the image; absent until the first switch) (#1355)
<repo>/config/search_pause.json              # the search pause (`paused_since`; present means paused), written by /settings/pause/ and deleted by Resume (gitignored, not in the image; absent while the search runs) (#1467)
<repo>/config/model_overrides.yaml           # the operator's per-role model choices, written by /settings/models/ (gitignored, not in the image; absent until the first save)
<repo>/config/search_settings.yaml        # optional per-instance search country, seniority and matching additions (gitignored, not seeded; absent = built-in defaults; template search_settings.yaml.example) (#1168)
<repo>/config/scoring_schema.json           # JSON schema for LLM scorer output validation
<repo>/config/rapidapi_feeds.yaml            # operator-curated feed table (gitignored; see rapidapi_feeds.yaml.example)
<repo>/config/active_sources.txt           # per-stack active adapter list (gitignored; interview-emitted via 3h picker)
<repo>/config/jsearch_queries.txt          # LinkedIn/Indeed/Bing search queries (gitignored; interview-emitted, conditional on 3g 'a' selection)
<repo>/config/feed_urls.txt                 # Greenhouse / Lever / Ashby career-page feed URLs (gitignored; interview-emitted, conditional on 3g 'b' selection)
<repo>/candidate_context/linkedin-alerts.md # LinkedIn-alerts setup checklist (interview-emitted, conditional on 3g 'c' selection)
<repo>/config/gmail.json                    # Gmail IMAP/app-password config (gitignored, chmod 600)
<repo>/config/gmail_state.json              # Gmail IMAP UID + auth-failure tracker (gitignored)
<repo>/config/gmail_alert_floor.json        # the job-alert floor (`skip_before` + mailbox hash), written by Resume, read only by the job-alert reader (gitignored)
<repo>/data/.env                            # API keys (chmod 600; gitignored)
<repo>/data/pipeline.db                     # SQLite — source of truth
<repo>/data/free_mode_pause.json            # the free daily-limit pause (`resume_at`, `role`), written when the cap is confirmed and cleared by the switch-off (#1355)
<repo>/data/connections.csv                 # LinkedIn connections export (gitignored)

# ── Output & logs ───────────────────────────────────────────────────────────
<repo>/companies/                           # prep output folders ({Company}_{AbbrevTitle}_{date}_{time})
<repo>/companies/_applied/                   # applied job folders
<repo>/companies/_waitlisted/                # waitlisted job folders (deferred, not rejected)
<repo>/companies/_rejected/                  # rejected job folders (with marker files)
<repo>/logs/pipeline.jsonl                  # structured event log

# ── Operations ──────────────────────────────────────────────────────────────
<repo>/docs/operations/README.md                       # operator reference: manual commands, monitoring, notifications
<repo>/docs/operations/install-docker.md               # Docker install and operations guide for an operator
<repo>/docs/operations/config-reference.md             # per-file configuration reference
<repo>/docs/operations/restore.md                      # restore from backup: the state/ contract and verification
<repo>/docs/operations/internet-exposure.md            # exposing an instance to the internet: auth, threat model
<repo>/docs/operations/data-handling.md                # who controls what, and what leaves the host
<repo>/ops/compose.yaml.example                           # the example Compose file an operator copies to a stack directory: one service, the volume mounts, and the per-stack settings read from `.env`
<repo>/ops/entrypoint.sh                                  # container entrypoint: creates the run-as user from PUID:PGID, creates the state subdirs, re-seeds the bundled config on every start, fixes ownership, then drops privileges and runs supercronic (and uvicorn) through `findajob.env_exec`
<repo>/ops/scheduled-jobs.yaml                            # the scheduled jobs (name, cron schedule, command, description); `scripts/render_crontab.py` renders it to the crontab
<repo>/ops/stack.env.example                              # the example per-stack `.env` an operator copies beside the compose file (image tag, timezone, per-job schedule overrides); holds no API keys

# ── Evals (#1331) ───────────────────────────────────────────────────────────
<repo>/evals/learning_loop/                 # tracked made-up data (templates.yaml, jobs.jsonl, history.json), the fixture base (base/), the golden hint text (hint_block.txt) and dated results (results/<date>.json); not in the image
<repo>/docs/evals.md                        # the dated results page, rendered from the latest results file; absent until a published run

# ── Agent / maintainer reference (linked from AGENTS.md § Key File Locations) ─
<repo>/docs/status.md                         # one page: audience, posture, what is next, standing rulings (#1157); roadmap.md stays the decision log
<repo>/docs/architecture/find-prep-learn.md     # one-page find → prep → learn loop: code per step, code vs LLM, eval results
<repo>/docs/architecture/models-and-paths.md   # per-role models, pipeline plumbing, container path shifts
<repo>/docs/architecture/data-ownership.md     # backup-critical vs rebuildable state, per path
<repo>/docs/architecture/web-frontend.md       # URL groups, /settings/ + /onboarding/ detail, per-column filter framework
<repo>/docs/architecture/board-lifecycle.md    # board route table, generator subprocesses, stage semantics
<repo>/docs/architecture/scripts.md            # scripts/ reference: args, outputs, manual runs

# ── Plans and specs ─────────────────────────────────────────────────────────
<repo>/docs/superpowers/README.md          # layout + naming for committed plans/, specs/, experiments/ (public; #1188)

# ── Quality ─────────────────────────────────────────────────────────────────
<repo>/pyproject.toml                       # deps, pytest, ruff, mypy config
<repo>/tests/                               # the pytest suite, one `test_*.py` file per area
<repo>/tests/test_free_*.py, test_openrouter_free_mode.py, test_routes_free_mode_switch.py, test_triage_free_mode.py, test_interview_prep_free_mode.py, test_speculative_script_free_mode.py, test_discover_companies_script_free_mode.py, test_role_runner_free_mode.py, test_interview_runner_free_mode.py # free mode (#1355): the vetted list, flag and resolver, pause state and call gate, the launch gate, the switch and banner, and `test_free_mode_callers.py`, the guard that lists every caller of a free-mode role so a new one cannot skip the pause
<repo>/tests/test_search_pause.py, test_search_pause_scripts.py, test_search_pause_inventory.py, test_routes_search_pause.py, test_health_check_search_pause.py # the search pause (#1467): state and Resume, the entry scripts' skip, the inventory that classifies every scheduled job, the settings routes and surfaces, the health check's quiet and its unreadable WARN; the restore notice is in test_restore.py, test_onboarding_restore.py and test_routes_search_pause.py
<repo>/tests/test_gmail_alert_floor.py # the job-alert floor (#1469): read_floor/write_floor, the reader skipping pause-period alerts, backup carries it
<repo>/tests/fixtures/llm/openrouter_models_list.json # trimmed recording of OpenRouter's model list (field shapes as served) for the model-list client and Models page tests (#1169)
<repo>/tests/fixtures/postings/                # synthetic stored postings, one per source family, each `<name>.txt` (stored text), `<name>.html` (where it came from, for the pandoc sources) and `<name>.tidy.md` (a correct tidy copy); read by the posting tests (#1512)
<repo>/.github/workflows/ci.yml            # CI on push and PR to main: jobs lint-and-test (ruff, mypy, pytest) and docker-build-smoke (image build, no push)
<repo>/.github/workflows/build-image.yml   # image build and push to GHCR: `:main-<sha>` + `:edge` on a main push, `:vX.Y.Z` + `:vX.Y` on a tag push, `:latest` only for the highest plain release (#1378)
<repo>/.github/workflows/retag-latest.yml  # manual workflow: points `:latest` at an existing release image by digest, no rebuild (rollback, #1378)
<repo>/.github/scripts/image_tags.sh       # the `:latest` decision and the retag input check, shared by both image workflows; tested by tests/test_image_tag_rules.py
<repo>/.github/workflows/pii-scan.yml       # PR diff scan against the PII_PATTERNS_REGEX secret; pull requests only
<repo>/.github/workflows/create-release.yml # GitHub release from a pushed version tag
<repo>/.github/workflows/docs-drift.yml     # warn-only: names the doc a PR should update, from .github/docs-map.txt (#1555)
<repo>/.github/docs-map.txt                 # code path → doc rules read by docs-drift.yml
<repo>/.github/PULL_REQUEST_TEMPLATE.md     # PR template, with the Docs line
```
