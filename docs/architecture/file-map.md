# findajob — Key File Locations

This is the authoritative file map for the findajob codebase. Pointed at from `AGENTS.md` § Key File Locations.

When this map drifts from the actual code (renamed file, new route module, retired script), update this file in the same change. AGENTS.md keeps only the pointer; the inventory lives here.

## Layout

```
# ── Package (uv sync --extra dev installs findajob editable + dev deps; uv sync --locked builds /app/.venv in the Docker image) ──
<repo>/src/findajob/restore_lock.py         # flock on data/.restore-lock: an in-app restore holds it exclusive, every state-touching entry script holds it shared via state_job() and skips its run (exit 0) while a restore holds it
<repo>/src/findajob/db/migrate.py           # versioned migration runner — apply_pending() applies numbered files from migrations/ in one transaction each, turns foreign_keys off around the pass, refuses a jobs rebuild while any row has score_status='needs_info', then runs the API-key clearing hook (VACUUM); reads no SQL out of the files
<repo>/src/findajob/migrations/             # NNNN_slug.sql schema migrations, append-only (a SHA-256 pin in tests/test_migrations_append_only.py fails on any edit); 0014-0017 rebuild background_tasks, view_prefs, notes_history and jobs; 0018 adds the scorer-loop columns; 0019 lets background_tasks and speculative_requests be `paused`; 0020 lets `view_prefs` hold the `jobs` key (the All jobs list's row choices); 0021 adds `gmail_credential_links` (hash and state of each Gmail setup link, #1077)
<repo>/src/findajob/migrations/README.md    # migration policy, the rebuild recipe for a CHECK / type / column-order change, and the comment-only-edit procedure
<repo>/src/findajob/paths.py                # central path resolver — from findajob.paths import BASE, PANDOC; load_env() (.env reader) and parse_env_file(); resolve_prep_folder() (maps a stored `jobs.prep_folder_path` with a stale base prefix onto `BASE/companies`)
<repo>/src/findajob/env_exec.py             # `python -m findajob.env_exec -- <cmd>`: load data/.env (unset vars only), then exec; the entrypoint starts uvicorn and the scheduler through it (#1393)
<repo>/src/findajob/audit.py                # log_event() → pipeline.jsonl, write_audit() → audit_log, cron_event_span()
<repo>/src/findajob/cleaning.py             # normalize/fingerprint with frozen built-in lists plus optional additions from config/search_settings.yaml; clean_title, clean_company
<repo>/src/findajob/search_settings.py       # optional config/search_settings.yaml loader (#1168) — search country, seniority and job types, plus extra duplicate-matching and staffing-firm entries; re-read when the file changes; absent or unreadable file = built-in defaults
<repo>/src/findajob/timeutil.py             # central TZ helper — local_tz/local_zoneinfo + local-calendar bucketing of naïve-UTC DB timestamps (today_local, day_window_start_utc, utc_str_to_local_date); reads deployment TZ, UTC fallback (#967); read_timezone_file/pending_timezone read data/timezone for entrypoint export (#981)
<repo>/src/findajob/config_seed.py          # seed_runtime_config() — entrypoint-invoked .example→live materialization for configs with hard 500-on-missing paths (#627)
<repo>/src/findajob/ingest.py               # ingest_manual_job() — shared entry point for the /ingest/ web form
<repo>/src/findajob/actions.py              # every job transition: the primitives (handle_rejection, un_apply_job, resurface_briefing, …) that ingest, the watchdog and the rejections review call directly, plus the prep plumbing (`claim_prep_slot`, the launchers, `prep_is_running`, `undo_apply_open`) and one `request_*` gate function per action returning an `ActionResult` (#1401), and `save_notes`, the one writer of `user_notes` and `notes_history` (#1406); no FastAPI
<repo>/src/findajob/web/routes/board_actions.py # the board's POST handlers (`/board/jobs/{fp}/…`): each gates nothing itself: it calls the matching `actions.request_*` and maps the `ActionResult` to the board's row, toast and 402/409/429 responses; keeps its old private names as aliases of the moved plumbing (#1401); `POST /board/trigger-triage` with `next=decide` returns to `/decide/` and turns a refusal into a notice code (#1402)
<repo>/src/findajob/fetchers/                 # job-source fetching: every source is an adapter under adapters/, plus the shared helpers below
<repo>/src/findajob/fetchers/adapters/      # JobSourceAdapter Protocol + REGISTERED_ADAPTERS + RETIRED_ADAPTERS + per-source adapter classes (jobs_api14, jobs_api14_indeed, jobs_api14_bing, greenhouse, ashby, lever, gmail, workday_cxs, remote_ok, himalayas, we_work_remotely, remotive, jobicy, algora_bounties, hn_firebase, gem; jsearch.py is retired — listed in RETIRED_ADAPTERS, not registered); curation.py = per-adapter signup metadata loaded by /onboarding/feed-config/
<repo>/src/findajob/fetchers/retry_after.py # retry_after_seconds(headers): parse Retry-After (delay-seconds or HTTP-date) into a 0..cap wait; never raises; every fetcher's 429 path uses it (#1140)
<repo>/src/findajob/fetchers/feed_probe.py  # shared ATS feed-URL liveness probe (#984) — probe_feed_line/probe_feed_urls/is_plausible_company_name + FeedProbeResult; reuses each adapter's _SLUG_RE/_ENDPOINT_TEMPLATE/User-Agent (no drift), never raises; reused by onboarding validation (#984) + verify-feed-urls button (#985); the #983 404 health-check is a separate path that reads logged *_fetch_skip outcomes, not this helper
<repo>/src/findajob/scoring.py              # score_job(), the eval's rejection hint (format_feedback_block) — calls findajob.llm.openrouter (#470)
<repo>/src/findajob/scoring_loop.py         # shadow learning loop (#1337) — run_shadow_pass writes shadow_adjustment/shadow_evidence for eligible jobs and never changes relevance_score; shadow_adjustment (pure would-score), load_history, ELIGIBLE_SQL, learned_adjustment_mode (FINDAJOB_LEARNED_ADJUSTMENT), LOOP_VERSION (`outcome-v1`)
<repo>/src/findajob/user_rules.py           # the title rules a user added (`hard_rejects.operator_added`): `title_rules()` with opaque ids, `request_remove_title_rule` (the one removal gate), and the `config_changes` rows for an add (`user_hide_rule`) or a removal (`user_rule_undo`) (#1406); no FastAPI
<repo>/src/findajob/outcomes.py             # job_outcomes(conn): interview/offer/employer-rejection records from jobs.stage + audit_log, reversals cancelled, synthetic and dupes excluded (#1338); read by `scoring_loop.load_history` and `findajob.calibration`
<repo>/src/findajob/calibration.py          # do higher scores lead to interviews? (#1339) — pure `calibration_bands(rows, params)` over (score, outcome) pairs + `CalibrationParams`/`DEFAULT_PARAMS` (used by `findajob.evals.report` on made-up data; trend-test verdict, no DB or config read); reader `decided_jobs`/`score_check(conn)` bands decided applications by `relevance_score`, `llm_relevance_score` and the frozen would-score; read-only; imports only `outcomes` and `timeutil`
<repo>/src/findajob/evals/                  # offline evals on made-up data (#1331), never an instance's data and no cost_log rows
<repo>/src/findajob/evals/stats.py          # pure verdict maths: family-level paired test, random-lowering control, MIN_FAMILIES
<repo>/src/findajob/evals/made_up_data.py   # generator and loader for the tracked made-up jobs, labels and scripted history (`python -m findajob.evals.made_up_data [--check]`)
<repo>/src/findajob/evals/learning_loop.py  # the harness: scratch base, the old hint, replayed code arm, budgeted scoring passes, estimate, `main` (the command behind scripts/eval_learning_loop.py)
<repo>/src/findajob/evals/report.py         # `summarize` and `render_page`: results file to counts, verdicts and the docs/evals.md page; pure
<repo>/src/findajob/scorer_prefilter.py     # deterministic pre-filter (Stage 1, location gate, Stage 2)
<repo>/src/findajob/secret_header.py        # `is_sendable_secret`: the check every API key or token passes before it goes in a request header
<repo>/src/findajob/location_gate.py        # location gate (#1217) — load_targets/location_mismatch over config/target_locations.txt; compares US states + countries only, unplaceable locations pass
<repo>/src/findajob/llm/openrouter.py       # canonical OpenRouter HTTP wrapper (#470) — complete(), CompletionResult, OpenRouterError; cache_control on cached_prefix + cache_system axes; `FreeModelsPaused` (not an OpenRouterError) and the free-mode handling of a final error (cap/busy/unavailable/no-credit, one fallback id, reasoning off) (#1355)
<repo>/src/findajob/llm/model_resolver.py # resolve(role) — the model a role calls: free mode's vetted id (config/free_mode.yaml on, role in config/free_models.yaml), else config/model_overrides.yaml, else the role file's `model:`; free_mode_enabled/set_free_mode and load_free_models/load_free_fallbacks/load_paid_only/load_reasoning_off (#1355); parse_model_id/reject_reason (concrete `vendor/model[:free]` ids), set_override/write_overrides (atomic, locked), role_info (frontmatter label/summary/group/use_noun/cost_operations), direct_model() (the entry for a model called outside OpenRouter in config/model_pricing.yaml; raises DirectModelUnavailable) (#1169)
<repo>/src/findajob/llm/free_mode.py        # free-mode pause state and sentences (#1355) — data/free_mode_pause.json (record_pause/active_pause/clear_pause), check_call_gate, classify_free_429 (cap or busy), message_for, KIND_ROLES + launch_refusal(kind) (the launch gate and the paid-models refusal)
<repo>/src/findajob/openrouter_models.py    # fetch_models() — OpenRouter's public model list (keyless GET, in-process cache, returns None on any failure); validation and prices for the Models page and the prep cost projection (#1169)
<repo>/src/findajob/llm/tts.py              # Gemini TTS wrapper (#870) — generate_audio(), pcm_to_mp3(), generate_podcast(); MultiSpeakerVoiceConfig two-speaker rendering via Google AI API. The one direct (non-OpenRouter) call: model id and rates come from config/model_pricing.yaml (model_resolver.direct_model), cost from Gemini's token counts (#1169)
<repo>/src/findajob/interview/podcast_formats.py # load_format_instructions(fmt) — reads config/roles/podcast_formats/<fmt>.md; the file set equals llm.tts.PODCAST_FORMATS (#1169)
<repo>/src/findajob/cost_rollups.py         # SQL helpers backing the cost surfaces — per_job_breakdown and job_breakdowns (one grouped query for many jobs), weekly_spend, projected_monthly, spend_this_month, likely_this_month (month so far plus the 7-day rate × days left), recent_job_costs and typical_job_cost (the Spending page's cost per job, #1405), role_use_estimate/role_use_estimates (cost of one call of a role on a model: history median, else token medians at live list rates); consumers are the nav spend chip, the dashboard burn-rate widget, the Materials breakdown, the Spending page, Next steps (`web/next_steps.py`, `spend_this_month`), the Models page and the spend gate (the Applied cost cell sums `cost_log` in its own query)
<repo>/src/findajob/web/app.py               # FastAPI app factory (create_app)
<repo>/src/findajob/web/log_redaction.py # Redacts the Gmail setup-link token (/gmail-link/<token>) from every logged request path: redact_link_path for the cross-site, restore-gate and http_5xx sites, LinkTokenRedactor filter on the uvicorn access logger (#1077); imports only logging and re
<repo>/src/findajob/web/instance_origin.py # instance_origin(request) -> InstanceOrigin(origin, configured): the one rule for the address this instance is reached at — configured FINDAJOB_WEB_URL first, else the request scheme plus the first plain X-Forwarded-Host, else the request netloc; used by Connect OpenRouter's return address and the Gmail setup link (#1077)
<repo>/src/findajob/web/middleware/disconnect_state.py # ASGI middleware wrapping receive() to record http.disconnect into scope["findajob.client_disconnected"] (#743) — passive observation, no race with Starlette's listen_for_disconnect; SSE route reads the flag via is_cancelled closure
<repo>/src/findajob/web/middleware/cross_site.py # ASGI middleware rejecting cross-site POST/PUT/PATCH/DELETE — Sec-Fetch-Site verdict first, then Origin host vs Host / X-Forwarded-Host; always installed inside the auth gate; see docs/operations/internet-exposure.md § Cross-site request protection
<repo>/src/findajob/web/middleware/restore_gate.py # ASGI middleware, innermost: 503 for every request but /healthz while a restore runs, counts requests in flight so the restore can wait for them, and bounds the restore upload (Content-Length and counted chunked body → 413, one upload at a time → 409) ahead of multipart parsing; see docs/operations/restore.md
<repo>/src/findajob/web/middleware/security_headers.py # ASGI middleware adding Content-Security-Policy to every response that lacks one (401 included); send-wrapper only, streaming untouched; see docs/operations/internet-exposure.md § Rendered content and the Content-Security-Policy
<repo>/src/findajob/web/reject_reason_order.py # Reject-reason dropdown order (#1220): fit reasons by feedback_log use count, bookkeeping reasons last; 30 s per-database count memo
<repo>/src/findajob/web/htmx_guard.py        # require_htmx dependency — 403 on POST/PUT/PATCH/DELETE without HX-Request; applied at include_router time to HTMX-only routers and per route on mixed modules; inventory enforced by tests/test_web_htmx_guard.py
<repo>/src/findajob/web/routes/ingest.py     # GET /ingest/ form + POST /ingest/manual handler
<repo>/src/findajob/web/routes/config.py     # GET /config/, GET/POST /config/files/{path} — in-browser config editor
<repo>/src/findajob/web/routes/settings_models.py # GET /settings/models/ (+ /{role}/panel, /{role}/row), POST /settings/models/ — choose each role's model; writes config/model_overrides.yaml through model_resolver.set_override (#1169)
<repo>/src/findajob/web/templates/settings/models.html # the Models page; `_models_row.html` (one role), `_models_panel.html` (the Change panel), `_models_error.html` (a refused request)
<repo>/src/findajob/web/routes/settings_free_mode.py # GET /settings/free-mode/, POST /settings/free-mode/on (needs confirm=1) and /off — the free-mode switch; writes config/free_mode.yaml through model_resolver.set_free_mode, `off` also clears the pause (#1355)
<repo>/src/findajob/web/templates/settings/free_mode.html # the label and the Use free models / Switch back to paid models button (#1355); the pause banner is a block in `base.html` fed by the `free_mode_banner` Jinja global from `create_app`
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
<repo>/src/findajob/web/markdown.py          # render_markdown() / render_chat_assistant_html() — shared MD→HTML helpers for materials, docs, briefings and the interview; output passes an nh3 allowlist sanitizer last
<repo>/src/findajob/web/config_files.py      # allowlist + resolve_editable() for /config/ editor
<repo>/src/findajob/web/onboarding_guard.py # NUX guard dependency — 307s /board,/materials to /onboarding when sentinel missing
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
<repo>/src/findajob/web/routes/onboarding_restore.py # GET/POST /onboarding/restore/{,upload} — restore from backup tarball as alternative to chat-interview onboarding (#841); confirm-overwrite gate on already-onboarded stacks
<repo>/src/findajob/web/connections_upload.py # Shared validator + atomic-write for LinkedIn connections.csv — header/size/UTF-8 checks, REQUIRED_COLUMNS, MAX_BYTES, atomic os.replace; consumed by onboarding_connections (#571) AND settings_connections (#614) so the two upload paths can't drift
<repo>/src/findajob/web/backup.py            # Streaming tarball creation with sqlite3 .backup API — produces state/ contract tarball for /settings/backup/ (#841)
<repo>/src/findajob/web/restore.py           # Tarball validation (incl. reading the gzip stream to its end: NUL-only trailer, CRC) + atomic extraction with rollback, then re-seeds the image's shipped config over config/ (paths.BUNDLED_CONFIG_DIR) — consumed by /onboarding/restore/ (#841, #1169)
<repo>/src/findajob/web/routes/settings_backup.py # GET /settings/backup/, POST /settings/backup/download — one-click backup tarball download (#841)
<repo>/src/findajob/web/routes/settings_feed_urls.py # GET /settings/feed-urls/ (lists configured feeds) + POST /settings/feed-urls/verify — "Verify feed URLs" button; probes via findajob.fetchers.feed_probe (#985)
<repo>/src/findajob/web/routes/notifications.py # GET /notifications/, POST /notifications/{id}/read, POST /notifications/mark-all-read, GET /notifications/badge — in-app notification dashboard (#440)
<repo>/src/findajob/onboarding/parser.py    # parse interview emission into files to inject
<repo>/src/findajob/onboarding/injector.py  # atomic write + backup + Tier-1 derivation + sentinel
<repo>/src/findajob/onboarding/session_store.py # onboarding_sessions CRUD (history/captured_blocks/find_active)
<repo>/src/findajob/onboarding/interview_runner.py # thin shim around `findajob.llm.openrouter`; preserves InterviewRunnerError.user_message contract for chat-UI verbatim render (Sonnet 4.6 pinned, #471)
<repo>/src/findajob/discoverer/                # company discovery library — prompt (fills the template in config/roles/user_prompts/company_discoverer.md), parser, runner, writer
<repo>/src/findajob/web/routes/healthz.py    # GET /healthz
<repo>/src/findajob/web/routes/tools_critique.py # GET /tools/critique-review/ — live recruiter-critique aggregate view (#933)
<repo>/src/findajob/web/routes/score_check.py # GET /board/score-check/ — read-only "Is the match working?" page over `findajob.calibration.score_check`; relevance score only, nothing of the learning trial (#1339); renders `learned/score_check.html` with the Learned card's verdict sentences and plain band names (#1405); linked from `/board/dashboard`
<repo>/src/findajob/web/templates/board/score_check.html # the pre-#1405 score-check page, kept for rollback (#1339)
<repo>/src/findajob/web/routes/filter_proposals.py # GET /board/filter-proposals/ (suggested rules, rules in use, jobs you passed on, rendered by `learned/rules.html`), the card, apply, skip and revert POSTs; `revert` takes `next=learned` or `next=rules` and then answers a non-HTMX request with a 303 to `/learned/` or to the rules page's `#in-use` section (#1405, #1406); the index reads `done` and `action_error` through `learned.page_notice`; the gates are in `findajob.filter_proposals`
<repo>/src/findajob/web/routes/rejections_review.py # GET /board/rejections-review/ (rendered by `learned/emails.html`, #1405) and the confirm, dismiss and reattribute POSTs for rejection emails found by `scripts/detect_rejections.py` (#362)
<repo>/src/findajob/web/routes/materials.py  # GET /materials/ — candidate materials viewer; POST /materials/{fp}/files/{name} — in-browser .md editor w/ .docx auto-regen (#210); uses folder_resolver; with `next=job` (#1400) the podcast, study-guide and flashcards POSTs redirect to `/jobs/{fp}/#listen` or `#interview`, `GET /materials/{fp}/{name}` renders the job page's read view for `.md`/`.txt`, and the save returns one plain sentence
<repo>/src/findajob/web/folder_resolver.py   # stage→filesystem resolver with path-traversal guards
<repo>/src/findajob/web/templates/           # Jinja2 templates — base.html + one subdir per route group + shared _*.html partials
<repo>/src/findajob/web/static/ui.css        # visual system for the redesigned pages (#1395, #1399): colour/radius/shadow/font tokens (dark values under `:root[data-theme="dark"]` only, not applied yet), buttons, pills, chips, cards, match mark, step cards, sheet, toasts, top bar, and the All jobs list's classes (`jchips`, `jlist`, `jrow`, `jmore`, #1403), and the Spending, Learned, score-check, rules and rejection-email classes (#1405); loaded only by `templates/ui/base.html`
<repo>/src/findajob/web/templates/ui/base.html # page layout for redesigned pages (#1399): loads `ui.css`, htmx, Alpine and `htmx_errors.js` from `static/` (no Tailwind); top bar (Next steps, All jobs, Learned, bell, Setup menu) from one nav list, free-mode banner, error toast, footer version
<repo>/src/findajob/web/templates/ui/_components.html # Jinja macros for redesigned pages (#1399): `button`, `card`, `pill`, `chip`, `match_mark` (word, never the number), `step`, `sheet` + `sheet_trigger`, `toast`
<repo>/src/findajob/web/templates/_secret_input.html # `reveal` macro: the Show/Hide control around every masked password or key field (#1429)
<repo>/src/findajob/web/templates/ui/sample.html # the `/ui/` sample page: every macro in every state, fictional content (#1399)
<repo>/src/findajob/web/routes/ui.py         # GET /ui/ — unlinked sample page for the redesign components, behind the onboarding guard (#1399)
<repo>/src/findajob/web/routes/jobs.py       # GET /jobs/{fp}/ — the job page: the job's story as steps with its documents, posting, details and notes (#1400); one plain-form `POST /jobs/{fp}/<action>` route per job action, each calling the shared `actions.request_*`, plus `GET other-jobs` and `POST hide-like-this` (#1401) and `GET progress`, the poll that reloads the page when research ends (#1138); reached from Next steps' cards and decide's links until #1406; `research`, `later`, `pass` and `hide-like-this` take `next=decide` and return to `/decide/` (#1402)
<repo>/src/findajob/web/routes/decide.py     # GET /decide/ — decide on new matches one at a time: the card, choices, notices, progress, skip and the end, first-run and searching states (#1402); unlinked until #1406 (Next steps links to it; its "← Done for now" returns to `/next/`, `HOME_URL`); "See all as a list" opens `/jobs/?view=new`
<repo>/src/findajob/web/return_to.py         # `next=` names for return paths: `wants_job_page(name)` (exact name only) and `job_page_url(fp)` (#1400); `wants_decide`, `parse_n`, `parse_skips` and `decide_url` (fixed `/decide/` path, bounded `n` and `skip`, #1402); `wants_learned` and `learned_url` (fixed `/learned/` path with a `done` or `action_error` code, #1405); `wants_rules` and `rules_url` (the rules page with the same codes, ending in `#in-use`, #1406)
<repo>/src/findajob/web/job_story.py         # the job page's words: stage→pill label, stage-history replay into dated steps, closing step, header and detail wording; plain Python (#1400); `days_ago` ("today", "yesterday", "N days ago") is the date part of `found_ago`, and `end_step` gives a job findajob set aside no reason (#1403)
<repo>/src/findajob/web/job_actions.py       # the job page's action model: `build_panel` (buttons per state), `interrupted_prep`, `set_aside_by_findajob` and `SET_ASIDE_SQL` (the one rule behind it, also used by the All jobs list), `display_reason`, the fixed `NOTICES` / `DONE_NOTICES` / `FREE_KINDS` codes; plain Python (#1401)
<repo>/src/findajob/web/new_matches.py      # the decide queue (#1402): `DASHBOARD_BASE_WHERE` (moved from routes/board.py, which aliases it), `REVIEW_BASE_WHERE`, `NOT_DUPLICATE_SQL`, `MATCH_WHERE` (the match group's membership, shared with the All jobs New chip), `kept_briefing_fingerprints` (scored jobs that keep a briefing, shared the same way), `load_queue(db, kept=None)` (Strong and Good matches, then Check this one; `kept` lets a caller share one `kept_briefing_fingerprints` read) and `counts`; plain Python
<repo>/src/findajob/web/decide.py           # the decide deck's words and model (#1402): strings, `progress`, `next_search_words`, `check_reason`, `card_buttons` (from `job_actions.build_panel`), `card_facts`, `NOTICE_CODES` and `DECIDE_CODE_MAP`; plain Python. `check_reason` also takes `jd_len` and `applied_before_line` also takes `company_history`, so the All jobs list reads no posting text and fetches the history once (#1403)
<repo>/src/findajob/web/view_prefs.py       # per-tab persistence of filter / sort / cols state in the `view_prefs` table: `save`, `load`, `reset`, `ALLOWED_TABS` (the board's eight tabs plus `jobs`, the All jobs list's row choices, #1403)
<repo>/src/findajob/web/filters/registry.py # the per-tab `ColumnSpec` tuples and `STORAGE_TAB_COLUMNS`; `ALL_JOBS_FILTERS` (match, remote, found, applied) and `APPLIED_AT_SQL` serve the All jobs list and are not board tabs (#1403)
<repo>/src/findajob/web/all_jobs.py          # the All jobs list (#1403): `VIEWS` (15 chips, each a stable id and a stored condition), `view_url` and `counts` (the #1404 contract), `view_where` (a chip's stored condition, read by Next steps), `ListState` (the URL as a value), `list_query`, `SORTS`, `row_view` / `RowView`, `BLOCKING_APP_STAGES_SQL`, and `load_display` / `save_display` / `reset_display` (row choices per chip in `view_prefs` key `jobs`); plain Python
<repo>/src/findajob/web/routes/all_jobs.py   # GET /jobs/ (the list), GET /jobs/rows (Show more; 303 to the page without HX-Request), POST /jobs/view-prefs (save or reset one chip's row choices; a plain form); unlinked until #1406 except from decide's "See all as a list" and Next steps' strip and summary cards
<repo>/src/findajob/web/templates/all_jobs/ # All jobs list templates (#1403): `list.html` (page, search form, chips, active filters), `_rows.html` (a page of rows and its Show more), `_row.html` (one job), `_filters_sheet.html`, `_show_sheet.html` (Show on each row and Compact)
<repo>/src/findajob/web/next_steps.py       # the Next steps rules (#1404): `Step`, `Action`, `Home`, `PER_KIND_MAX`, the job steps (`decide_step`, `ready_steps`, `researching_steps`, `interviewing_steps`, `no_reply_steps`), the questions and setup steps, `money_steps` (budget and low-credit cards, #1405), `strip`, `greeting`, `in_flight`, `digest` and `build`; every button a link; plain Python
<repo>/src/findajob/web/setup_reminders.py  # the three setup-reminder conditions (#1404): `sources_reminder`, `budget_reminder`, `timezone_reminder`; shared by the board banners (`routes/board.py` delegates) and Next steps; read the banners' dismissal cookies, write nothing
<repo>/src/findajob/web/routes/next_steps.py # GET /next/ (the Next steps page) and GET /next/steps (the `#next-body` fragment: 204 when `v` equals the digest and work is in flight, 303 without HX-Request); no unsafe route; reads the budget file and `credit_lookup()` before its snapshot for the money cards; unlinked until #1406 except decide's "← Done for now"
<repo>/src/findajob/web/templates/next_steps/ # Next steps templates (#1404): `next.html` (the page shell; includes `_body.html`), `_body.html` (the `#next-body` region: heading, strip, steps, researching cards, Also, empty state; carries the poll trigger only while work is in flight)
<repo>/src/findajob/web/learned.py          # the Learned page's rules (#1405): `match_summary`, `passed_reasons`, `rules_in_use`, `rule_words` (a rule in plain words, never the pattern), `user_rules_in_use` (the user's title rules in plain words), `companies`, `emails_confirmed`, the fixed `NOTICES` and `page_notice`; plain Python
<repo>/src/findajob/web/spending.py         # the Spending page's rules (#1405): `build` (week, month, likely, credit tiles; budget notice; cost per job and the typical cost), `budget_state` (`none`, `ok`, `nearly` at 80%, `used_up`), `operation_groups` (cost operation → plain group); money through `format_cost`; plain Python
<repo>/src/findajob/web/routes/learned.py   # GET /learned/ — five cards: match verdict, why you passed, rules in use with Undo, companies found, emails confirmed; Undo posts to `/board/filter-proposals/{id}/revert` with `next=learned`, or to `POST /learned/my-rules/{rule_id}/undo` for a rule the user added (the one unsafe route here, #1406); unlinked until #1406
<repo>/src/findajob/web/routes/spending.py  # GET /spending/ — this week, this month so far, likely this month, credit left, cost per job; no unsafe route; unlinked until #1406 except Next steps' "See spending" button on a money card
<repo>/src/findajob/web/templates/learned/  # Learned templates and the three restyled review pages (#1405): `learned.html`, `_undo_sheet.html` (the Undo sheets for a suggested rule and for a user rule, shared with the rules page), `score_check.html`, `rules.html`, `_rule_card.html` (a suggested rule; Advanced holds the pattern), `_rule_confirm.html`, `emails.html`; the old `board/score_check.html`, `filter_proposals.html`, `board/_filter_proposal_card.html`, `board/_filter_proposal_confirm.html` and `rejections_review.html` stay for rollback
<repo>/src/findajob/web/templates/spending/ # `spending.html` — the Spending page (#1405)
<repo>/src/findajob/web/static/all_jobs.js   # All jobs list (#1403): the Copy link button and the current chip scrolled into view; never writes the address bar
<repo>/src/findajob/web/static/clipboard.js  # `window.findajobCopyText(text)` → Promise<boolean>: `navigator.clipboard` first, then a temporary-textarea `execCommand('copy')` for plain-http pages (#1403)
<repo>/src/findajob/web/title_drafting.py   # drafts a word-boundary title rule from a job title (`draft_title_pattern`, `draft_title_tokens`); shared by the board's Exclude modal and the job page's Hide sheet (#1401)
<repo>/src/findajob/web/job_documents.py     # the job page's documents: folder files grouped per step with the user's names, earlier versions, flashcard cards; plain Python (#1400)
<repo>/src/findajob/web/templates/jobs/      # job page templates (#1400): `job.html`, `_doc.html` (one document row), `_pack.html` (interview prep pack), `_listen.html`, `_learned.html` ("passed on" note), `_actions.html` (the action panel, notices and undo toast), `_sheets.html` (confirm, different-job and Hide sheets), `_other_jobs.html` (the different-job search results; #1401), `read.html` (document read view), `_save_result.html` (save sentence); `_hide_sheet.html` (the `hide_sheet` macro, shared with the decide deck, #1402)
<repo>/src/findajob/web/templates/decide/    # decide deck templates (#1402): `decide.html` (page, notices, progress), `_card.html` (one card: facts, choices, chips, keys line, Skip), `_end.html` (end, skipped, first-run and searching states, Search now)
<repo>/src/findajob/web/static/job_page.js   # job page helpers (#1400): Copy (through `clipboard.js`) and Download (Blob) promises that resolve to null or the error sentence, and the flashcard viewer; strips `done` and `action_error` from the address bar (#1401)
<repo>/src/findajob/web/static/decide.js     # decide deck keys (#1402): r research, l later, p pass, → skip, with modifier/input/dialog guards; strips `done` and `action_error` from the address bar
<repo>/tests/test_web_ui_shell.py            # redesign shell tests (#1399): `/ui/` classes, no Tailwind or external origin, match-mark boundaries, nav links resolve to GET routes, plain copy
<repo>/tests/plain_copy.py                   # `assert_plain(html)` / `visible_text(html)` — rejects jargon, model ids, signed numbers and marks out of ten in a page's visible text; reused by the redesign page tests (#1399)
<repo>/tests/job_page_seed.py                # seeding helpers for the job page tests (#1400): app on a temp base, fictional jobs, stage history, prep folders, cost rows
<repo>/tests/test_job_story.py, test_job_documents.py # the job page's pure modules (#1400): history replay, labels, steps, document grouping
<repo>/tests/test_web_job_page.py, test_web_job_page_copy.py # the job page route (#1400): sections, no-folder jobs, documents, the interview pack and Listen; plain copy and no money across every job state
<repo>/tests/test_web_job_actions.py, test_job_actions.py, test_title_drafting.py # the job page's actions (#1401): every route, refusal code, notice, sheet and Hide check; the pure action model; title drafting
<repo>/tests/test_web_job_page_notes.py # editing notes on the job page (#1406): `actions.save_notes`, `POST /jobs/{fp}/notes` (303 `?done=notes_saved#notes`, 404), the form and the notice; the board route keeps its blur/keyup behaviour
<repo>/tests/test_web_job_page_progress.py # the job page's poll (#1138): `GET /jobs/{fp}/progress` answers 204, reloads or redirects; the poller is on the page only while work runs
<repo>/tests/test_actions_gates_prep.py, test_actions_gates_transitions.py, test_actions_prep_plumbing.py, test_applied_onward_guard.py, test_board_gate_order_routes.py, test_materials_regenerate_budget.py # the shared gate functions (#1401): outcomes and gate order per function, the moved prep plumbing, Research and Redo refusing at or after applied, the board's refusals-first order at route level, the materials Redo budget check
<repo>/tests/test_materials_return_to_job.py # `next=job` (#1400): redirects and anchors, ignored values, the read view, the save sentence
<repo>/tests/test_new_matches.py, test_decide.py # the decide queue (#1402): membership equals the Dashboard and Review tab; the deck model: progress, next-search words, check reasons, card buttons and facts
<repo>/tests/test_web_decide.py, test_web_decide_copy.py # the decide page (#1402): cards, choices through `next=decide`, notices, skip, end states, Search now, keys; plain copy in every state
<repo>/tests/test_all_jobs.py, test_all_jobs_state.py # the All jobs list's model (#1403): chip conditions, exclusivity, counts, the decide-deck contract, the set-aside and kept-briefing rules and the row model; `ListState` parse and url, filters, search escaping, sorts and paging
<repo>/tests/test_web_all_jobs.py, test_web_all_jobs_prefs.py, test_web_all_jobs_copy.py # the All jobs routes (#1403): page, Show more, Copy link scripts, no `hx-*` on filters; saved row choices, cold-load merge, reset and a busy database, the cross-site 403; plain copy in every chip and state
<repo>/tests/test_next_steps.py, test_setup_reminders.py # the Next steps rules (#1404): decide, ready split, researching, interviewing and no-reply steps, the questions, setup steps, strip, greeting, `in_flight` and `digest`; the setup-reminder conditions and cookies
<repo>/tests/test_web_next_steps.py, test_web_next_steps_copy.py, test_web_next_steps_unlinked.py # the Next steps routes (#1404): page, steps, empty states, setup cookies, the poll and its 204, no unsafe route, statement count; plain copy in every step and state; only decide links to `/next/`
<repo>/tests/test_web_user_rule_undo.py     # undo of a user rule on Learned and the rules page (#1406): the route, ids, `next`, notices on both pages, the suggested revert with `next=rules`
<repo>/tests/test_learned.py, test_web_learned.py, test_web_learned_spending_copy.py # the Learned page (#1405): the card rules (verdict, reasons, `rule_words`, companies, emails) and the route: five cards, Undo through the existing revert gate with `next=learned`, notices, the user-rule undo as the only unsafe route, unlinked, statement count; plain copy in every Learned, Spending and restyled-page state
<repo>/tests/test_spending.py, test_web_spending.py, test_cost_rollups_spending.py, test_openrouter_credits.py # the Spending page (#1405): tiles, budget state, credit variants, per-job groups, statement count, unlinked except Next steps' money cards; the new `cost_rollups` helpers; `credit_lookup` and `credit_remaining`
<repo>/tests/test_routes_score_check.py, test_routes_filter_proposals.py, test_routes_rejections_review.py # the three restyled review pages (#1405): plain words, unchanged routes and HTMX targets, `hx-boost="false"` on the old links into them, the fixed pattern-error sentence
<repo>/tests/test_migration_0020_view_prefs_jobs.py # migration 0020 (#1403): `view_prefs` keeps every row and accepts `jobs`
<repo>/src/findajob/prep/orchestrator.py     # prep_application implementation (called by scripts/prep_application.py shim)
<repo>/src/findajob/prep/briefing.py         # canonical find_briefing()/read_briefing() resolver — single source of truth for the 4 briefing readers (podcast/study/interview-prep/Phase-B), handles Title-Cased + bare briefing.md (#1031)
<repo>/src/findajob/prep/resume_markers.py   # split master-resume sections marked "not for submitted resumes"; find copied marked text in a tailored resume (#1098)
<repo>/src/findajob/prep/resume_sections.py  # remove a tailored-resume Education section that holds only [MISSING: ...] flags (#1224)
<repo>/src/findajob/prep/change_report.py    # line diff for resume_change_reviewer; check every passage its JSON quotes and render the Resume Changes report (#1099)
<repo>/src/findajob/find_contacts.py         # find_contacts implementation (called by scripts/find_contacts.py shim)
<repo>/src/findajob/critique_aggregator/      # recruiter_critic aggregator (#265) — parse, anchor (fuzzy source-line), cluster, corpus, analyze, report, pipeline

# ── Entry point scripts (called by supercronic, the web app or the CLI) ──────────────────────────
<repo>/scripts/triage.py                    # daily ingest → score → DB
<repo>/scripts/watchdog.py                  # resets stuck prep_in_progress jobs > 60 min and undecided briefings past the decision window (every 10 min cron)
<repo>/scripts/prep_application.py          # entry-point shim → findajob.prep.orchestrator
<repo>/scripts/find_contacts.py             # entry-point shim → findajob.find_contacts
<repo>/scripts/notify.py                    # ntfy push notifications — subcommands: daily-stats, health-check, apply-reminder, feedback-review, send-raw
<repo>/scripts/eval_learning_loop.py        # entry-point shim → findajob.evals.learning_loop.main (#1331); manual, sets JSP_BASE to a scratch folder before importing findajob
<repo>/scripts/rename_folders.py            # rename company folders to new format (idempotent)
<repo>/scripts/discover_companies.py            # weekly company discovery cron entry
<repo>/scripts/critique_review.py            # entry-point shim → findajob.critique_aggregator.pipeline (#265); manual, writes gitignored report
<repo>/scripts/seed_runtime_config.py       # entrypoint-invoked at every container start; thin shim over findajob.config_seed.seed_runtime_config (#627)
<repo>/scripts/resolve_timezone.py        # entrypoint shim: prints data/timezone's IANA zone for `export TZ` at boot (#981)

# ── Candidate content (all gitignored — fill these in after cloning) ────────
<repo>/candidate_context/profile.md         # candidate profile — injected into scoring, resume, CL, outreach
<repo>/candidate_context/master_resume.md   # master resume — injected into prep
<repo>/candidate_context/voice_samples/     # writing samples for CL voice calibration

# ── Config (pipeline operation — mostly gitignored) ──────────────────────────
<repo>/config/paths.env                     # binary path overrides (gitignored; see paths.env.example)
<repo>/config/roles/                        # role .md files (19 roles); the two subdirectories below are prompt text, not roles
<repo>/config/roles/podcast_formats/        # one .md per podcast format (brief, critical_analysis, deep_dive, deep_dive_long, qa_drill); read by interview/podcast_formats.py (#1169)
<repo>/config/roles/user_prompts/           # company_discoverer.md — the discoverer's user-prompt template; must keep {role_headline} and {profile} (#1169)
<repo>/config/model_pricing.yaml            # direct_models: model id, name and per-million-token rates of the models called outside OpenRouter (podcast_tts); shipped config, re-seeded on every start and after a restore (#1169)
<repo>/config/free_models.yaml             # free mode's vetted ids (#1355): free_models (role -> vendor/model:free), paid_only (required roles with no free id), fallbacks (second free id), reasoning_off (roles whose free call turns reasoning off); loaded by model_resolver.load_free_models/load_paid_only/load_free_fallbacks/load_reasoning_off; shipped config, re-seeded on every start; the flag file config/free_mode.yaml is gitignored and never in the image
<repo>/config/free_mode.yaml                # the free-mode switch (`enabled: true|false`), written by /settings/free-mode/ (gitignored, not in the image; absent until the first switch) (#1355)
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
<repo>/docs/operations/install-docker.md               # external-user Docker install + operations guide
<repo>/docs/operations/config-reference.md             # per-file configuration reference
<repo>/docs/operations/restore.md                      # restore from backup: the state/ contract and verification
<repo>/docs/operations/internet-exposure.md            # exposing an instance to the internet: auth, threat model
<repo>/docs/operations/data-handling.md                # who controls what, and what leaves the host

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
<repo>/tests/                               # ~4,600 tests (pytest)
<repo>/tests/test_free_*.py, test_openrouter_free_mode.py, test_routes_free_mode_switch.py, test_triage_free_mode.py, test_interview_prep_free_mode.py, test_speculative_script_free_mode.py, test_discover_companies_script_free_mode.py, test_role_runner_free_mode.py, test_interview_runner_free_mode.py # free mode (#1355): the vetted list, flag and resolver, pause state and call gate, the launch gate, the switch and banner, and `test_free_mode_callers.py`, the guard that lists every caller of a free-mode role so a new one cannot skip the pause
<repo>/tests/fixtures/llm/openrouter_models_list.json # trimmed recording of OpenRouter's model list (field shapes as served) for the model-list client and Models page tests (#1169)
<repo>/.github/workflows/ci.yml            # CI on push and PR to main: jobs lint-and-test (ruff, mypy, pytest) and docker-build-smoke (image build, no push)
<repo>/.github/workflows/build-image.yml   # image build and push to GHCR: `:main-<sha>` + `:edge` on a main push, `:vX.Y.Z` + `:vX.Y` on a tag push, `:latest` only for the highest plain release (#1378)
<repo>/.github/workflows/retag-latest.yml  # manual workflow: points `:latest` at an existing release image by digest, no rebuild (rollback, #1378)
<repo>/.github/scripts/image_tags.sh       # the `:latest` decision and the retag input check, shared by both image workflows; tested by tests/test_image_tag_rules.py
```
