# Models, plumbing and paths

Reference for coding agents and maintainers, linked from [`AGENTS.md`](../../AGENTS.md) § Key File Locations. Read it when working on a specific role, fetcher, or path question. The rules that apply to every change stay in `AGENTS.md`.

## Shipped default model per role

The default each role file ships with. An operator's choice on `/settings/models/` replaces it for one role (next section); nothing below changes when it does.

| Role | Model | Notes |
|------|-------|-------|
| `job_scorer` | `openrouter:deepseek/deepseek-v3.2` | profile.md injected directly (no RAG) |
| `resume_tailor` / `cover_letter_writer` | `openrouter:anthropic/claude-opus-5.5` | `max_tokens: 16384` / `8192`; a cut-off answer is retried once, then fails the drafts (see below) |
| `briefing_writer` | `openrouter:anthropic/claude-opus-5.5` | `max_tokens: 16384`; cascades into `resume_tailor` + `cover_letter_writer` |
| `outreach_drafter` | `openrouter:anthropic/claude-opus-5.5` | `max_tokens: 8192`; profile + voice samples injected directly |
| `recruiter_critic` | `openrouter:anthropic/claude-opus-5.5` | `max_tokens: 8192`; sees company, title, JD, tailored resume, cover; NOT profile/briefing/fit |
| `interview_prep` | `openrouter:anthropic/claude-opus-5.5` | `max_tokens: 16384`; fires on `applied → interview`, or on the job page's own click for a job with no research, after the three research roles (#1585) |
| `study_guide_generator` / `flashcard_generator` | `openrouter:anthropic/claude-sonnet-5.5` | on-demand interview-study artifacts from `/materials/{fp}/` (#873/#1029) |
| `podcast_scriptwriter` | `openrouter:anthropic/claude-opus-5.5` | interview-prep podcast script artifact |
| `company_discoverer` | `openrouter:perplexity/sonar-reasoning-pro` | weekly Sun 02:00; emits `candidate_context/discovered_companies.md` + `.json`; field-agnostic; shown on the Learned page, not read by the scorer |
| `company_researcher` | `openrouter:perplexity/sonar-reasoning-pro` | |
| `fit_analyst` | `openrouter:perplexity/sonar-reasoning-pro` | appended to company briefing |
| `candidate_led_briefing` | `openrouter:perplexity/sonar-deep-research` | async (1–5 min); drives speculative briefing pass |
| `speculative_roles_synth` | `openrouter:anthropic/claude-sonnet-5.5` | `max_tokens: 4096`; synthesizes 1–5 candidate-tailored role cards |
| `posting_formatter` | `openrouter:deepseek/deepseek-v3.2` | `max_tokens: 8192`; shows as Posting tidier; lays out a posting once, the first time it is opened ([Posting tidier](#posting-tidier)) |
| `resume_change_reviewer` / `network_analyst` | `openrouter:google/gemini-3-flash-preview` | |

> **`max_tokens` covers thinking too (#1495).** The default Opus model thinks before it writes, its thinking cannot be turned off, and the thinking tokens count against `max_tokens`. At 4,096 every tailored résumé was cut off mid-bullet. `tests/test_role_max_tokens_floors.py` pins a floor under each prep role's limit. `run_role(..., retry_truncated=True)` (résumé, cover letter and its voice rewrite, recruiter critique) and the outreach draft in `find_contacts.generate_outreach` treat `finish_reason == "length"` as unfinished: one retry at twice the limit and twice the timeout, then `RoleOutputIncomplete` (or no draft). The retry's limit comes from `role_runner.retry_max_tokens` (#1502): twice the role's `max_tokens`, capped at the advertised completion limit (the top provider's `max_completion_tokens`) of the model the role resolves to; when free mode falls back to the role's `fallbacks:` id, the cap is still the resolved id's. The model list is read only once an answer was cut off. With no limit to read (the list unavailable, the model not in it, no positive limit listed), the retry asks for twice the limit. When the cap leaves no room above the first attempt's limit, no retry is made and the stage fails at once. The résumé's first attempt gets a 600 s timeout, because a read timeout is retried at the same timeout rather than doubled. Every attempt writes its own `cost_log` row, a billed empty one included; the events are `role_output_truncated_retry` and `role_output_incomplete`.

> **The voice processor echoes the whole sample (#1146).** `voice_processor` returns the user's writing samples with personal details generalized, so its output is as long as its input: the interview asks for up to 8,000 words, about 10,700 tokens, written after the model's thinking. Its role file sets `max_tokens: 32768`, and each call asks for that capped at the chosen model's advertised completion limit (`role_runner.model_output_limit`, the helper `retry_max_tokens` uses). The call waits up to 600 s. A reply with `finish_reason == "length"`, with or without text, raises `VoiceSamplesTooLong`: the cost row is written with `success=0`, `voice_processor_truncated` is logged, `inject()` writes no `voice-samples.md` and sets `voice_samples_too_long`, and the banner after finalize asks for fewer words (`findajob.web.voice_redact_flag.TOO_LONG`).
>
> Every role file carries its own `model:` frontmatter; a role without one raises an `OpenRouterError`, so there is no global default model. Auxiliary/meta roles (`onboarding_interviewer`, `voice_processor`) are intentionally not enumerated here.

## How a role's model is resolved

`findajob.llm.model_resolver.resolve(role)` decides the model for every OpenRouter call. Three inputs, all read fresh on every call, so a save on the page takes effect on the next call in every process and nothing needs a restart. In order of precedence:

1. Free mode (`config/free_mode.yaml` set to on, and the role listed in `config/free_models.yaml`): the role's vetted free id ([Free mode](#free-mode), below). `ResolvedModel.source` is `free_mode`.
2. `config/model_overrides.yaml`, the operator's choices (below). `source` is `override`.
3. The role file's `model:` frontmatter, the default in the table above. `source` is `default`.

Free mode never edits the override file: the operator's choices apply again when free mode is off. A role that is not in the vetted list resolves as before while free mode is on.

An override applies only to a role whose default is an `openrouter:` model; `choosable_roles()` lists them. The transport (`complete`, `complete_stream`), `cost_tracking.role_model` and the page read the role files and the override file from one config directory, looked up at call time (`$BASE/config`; a test's `roles_dir` named `roles` reads its overrides from its parent). An explicit `model=` keyword on `complete()` wins over all three and is neither an override nor free mode.

**Id forms.** A role file holds `openrouter:<id>`. The override file and the request hold the bare `<id>`. `cost_log.model` holds `openrouter:<id>`. The transport reports the model it sent on every result, stream finish and error raised after the model is resolved, and every cost row logs that, never a re-read of the role file.

**Role metadata.** A role file's frontmatter may also carry `label`, `summary`, `group` (`scoring`, `research`, `application`, `interview` or `other`), `use_noun` and `cost_operations`. They are data for the page's wording and its cost estimates; no prompt reads them. A role without them gets a label made from its name, group `other` and the role name as its cost operation.

**What the page accepts.** A save takes only a concrete `vendor/model` id, optionally with a `:free` suffix (`model_resolver.parse_model_id`). It refuses `~` aliases, the `openrouter/` vendor (routers such as `openrouter/free`) and every other `:suffix` (such as `:batch`), because none of these names one fixed model. The id must also be in OpenRouter's live model list, fetched fresh at save time. A `:free` id is allowed with a page warning that its host may keep or learn from what is sent and that free models stop after a daily limit. A save equal to the role's default is stored as a clear. Each entry the resolver reads is checked again: an entry for a role that is not choosable, or one not shaped like a concrete id, is ignored.

**Data policy (`provider.data_collection`).** Every OpenRouter call carries `provider: {"data_collection": "deny"}`, on the shipped default and on an override alike, so a role that carries a resume or job text cannot route to a provider that OpenRouter lists as collecting user data (a routing filter, not a retention guarantee; findajob does not request zero-data-retention routing). The exceptions are an explicit `vendor/model:free` id the operator chose: an override, or a vetted id while free mode is on. Those go without the deny, because free hosts may log inputs by design and the Models page and the free-mode label say so. A `:free` id passed in code as `model=` is neither and keeps the deny. Every shipped default was checked to have at least one provider that honours the deny (2026-11-29, #1354); a new default must pass the same check before it ships. If no provider that honours the deny serves the model, the call fails (`model_unavailable`, below). Podcast audio (`findajob.llm.tts`) goes to Google's Gemini API directly, not through OpenRouter, and this setting does not apply to it.

**Provider pin.** A role that passes `pin_provider` (the roles that use prompt caching pin `anthropic`) keeps `provider: {"only": [<vendor>]}` while the model's vendor matches the pin, plus the deny. When the vendor does not match (an override to another vendor's model), the pin is dropped, the transport emits `openrouter_pin_dropped`, and the block is the deny alone, or no block for a `:free` id from an override or free mode. Prompt caching that depends on the pin does not apply to the other vendor's model.

**Prices and the model list.** `findajob.openrouter_models.fetch_models()` reads OpenRouter's public model list (one keyless GET, cached in process for an hour, a failure for 60 seconds). Only the Models page, the prep cost projection and the cut-off retry (which reads a model's completion limit, see above) read it. No spend gate reads it: the gates sum `cost_log`. A call's cost is the cost OpenRouter returns with the response, and an estimate for a model nobody has run is priced from this list. `config/model_pricing.yaml` is not an OpenRouter price table: it holds only the models called outside OpenRouter (below). When the list is unavailable, the page refuses to set a new model, because it cannot check the id; Clear still works. Calls are not affected.

**Events and notice.** Events go to `logs/pipeline.jsonl`; the first two repeat at most once per process per file version.

| Event | When |
|---|---|
| `model_overrides_unreadable` | `config/model_overrides.yaml` exists but cannot be read or parsed. Every role uses its default, and the page shows a banner. The next save replaces the file (`model_overrides_replaced_unreadable`). |
| `model_override_ignored` | One entry is skipped: `reason` is `not_choosable`, `alias`, `router`, `variant` or `shape`. |
| `openrouter_pin_dropped` | A pinned role's override is another vendor's model: `role`, `model`, `pin`. |
| `model_unavailable` | A call failed for good because OpenRouter reports the model, or any provider that satisfies the data policy, as not available: `role`, `model`. The first one per role per UTC day also sends an ntfy and adds a `model_unavailable` row ("Model unavailable: <role label>") to `/notifications/`; the notifications table, keyed by that title, is the cross-process memory for that once-a-day limit. The text names the role as the Models page does (its `label:`) and never the model id: "can't be used right now" in general, or "none of its providers keeps what you send private" when the refusal is the data-policy filter (`error.metadata.failed_routing_step` is `Filter by Data Policy`, else the phrase "matching your data policy"). |
| `free_mode_flag_unreadable` | `config/free_mode.yaml` exists but cannot be read or parsed. Free mode reads as off. Once per file version. |
| `free_models_unreadable` | `config/free_models.yaml` is missing, unreadable or not a mapping, or one of its sections has the wrong shape (`error`). The list reads as empty, so no role resolves to a free id. Once per file version. |
| `free_model_refused` | One entry of `config/free_models.yaml` is skipped (`section`, `role`, `reason`, `value`): not a choosable role, a router or alias id, a variant other than `:free`, a non-free id, not shaped like an id, a fallback for a role with no entry or equal to its primary, or a `reasoning_off` role with no entry. Once per file version. |
| `model_override_free_mode_id_skipped` | A save on the Models page named the free id the row shows. Nothing is written. |
| `model_override_write_failed` | The page could not write the override file: `role`, `error`, `detail`. The page says nothing was changed. |
| `config_change_record_failed` | The `config_changes` row for a save could not be written; the save stands. |

**Provenance.** Every free-mode switch adds one `config_changes` row for the lever `free_mode` (`config/free_mode.yaml`, `changed_by='free_mode_switch'`, summary `free mode: on` or `free mode: off`); a failure to write it logs `config_change_record_failed` and the switch stands. Every save or clear adds one `config_changes` row for the lever `model_overrides` (`changed_by='settings_models'`, a summary such as `<role>: <old or default> → <new or default>`) with the content hash of the file as written, so the next `detect_and_record()` scan adds nothing for the same change. The role files for the scorer, resume, cover letter, briefing, outreach and company-research prompts are also levers, so an upgrade that adds the metadata keys above makes the first triage after it record one row per file; they read like prompt edits but change no prompt. `config/active_sources.txt` is the lever `active_sources`: when triage swaps a retired source for its successor (`RETIRED_SUCCESSORS` in `findajob.fetchers.adapters.registry`, #1460) it adds one row with `changed_by='retired_source_upgrade'`, and the first triage after the upgrade that adds this lever records one row for an unchanged file.

## Posting tidier

`posting_formatter` (shown as Posting tidier on `/settings/models/`, group scoring) lays out one job posting so it reads as headings, paragraphs and lists (#1512). It never writes words of its own: `findajob.posting_format.check_tidy` rejects any output that adds, changes, reorders or partly deletes a word, and a rejected or missing result leaves the plain layout (`format_plain`, no model). A dash inside a line is a word; an output line that starts with a bullet may stand for a dash the page used to flatten a list into one line. A number marker must sit on a numbered source line and keep its number, or the number its place in that source list gives it (`number_changed` otherwise). A posting that is a fetch stand-in (`classification.is_fetch_placeholder`, the same test the scorer, prep and the job page use) is never tidied.

- **When it runs.** Only on `POST /jobs/{fingerprint}/posting/tidy`, which the page sends the first time a posting is opened and only while `posting_tidy.available()` (an `OPENROUTER_API_KEY`, and free mode off or the role resolving to a vetted free model; the role is in no `free_models.yaml`, so free mode means the plain layout only) and `posting_tidy.posting_eligible()` (a usable, non-placeholder posting of at least 400 characters on a non-synthetic job) hold and no attempt exists for the posting's current text. A page render never calls the model.
- **Cache.** `jobs.jd_clean_md` holds the tidied Markdown and `jobs.jd_clean_key` the key of the text it was made from, `cache_key(raw) = f"{FORMAT_VERSION}:{sha256(raw.strip())[:32]}"`. The key is checked when the copy is read, so a changed posting misses by itself, and no writer of `raw_jd_text` changes. A current key with no copy means "tried, no usable result" and is not tried again. `FORMAT_VERSION` in `findajob/posting_format.py` is bumped in a release when the prompt or the guard changes; the role file is not hashed, because it is editable and a hash would re-bill every posting after an edit. Both columns are a derived cache, safe to lose.
- **At most once.** `posting_tidy.claim` is one conditional `UPDATE`, committed before the call; only the caller whose `UPDATE` changed a row calls the model, so two tabs cannot both pay. A call that was made and gave nothing usable (cut off, empty, a guard reject, a billed error) keeps the claim, and so does an unbilled `network` or `unknown` error whose request may have reached the provider (a timeout, or a connection dropped while the answer was read). A pause (`FreeModelsPaused`), the spend ceiling, a connection that never left the machine (`OpenRouterError.request_sent` is False: on every attempt the name did not resolve, the connection was refused or no route led to the host), any other unbilled error or a missing model releases it, so a later open tries again.
- **Cost rows.** Each call writes one `cost_log` row with `operation="posting_formatter"` and the job's id. `cost_rollups.NON_PREP_OPERATIONS` counts it with scoring in the weekly and projected spend, and keeps it out of the per-job prep figures, so a tidied posting never makes a job look prepped.
- **Events.** `posting_tidy_done` (`job_id`, `cost_usd`, `kept_share`), `posting_tidy_rejected` (`reason`, `kept_share`), `posting_tidy_released` (`reason`: `spend_ceiling`, `free_paused`, `unbilled_error`, `no_model`), `posting_tidy_failed` (`kind`). No event carries posting text.

## Free mode

Free mode runs the roles in the vetted list on OpenRouter's free models. It is opt-in and off by default.

**Files.**

| File | Holds | Shipped? |
|---|---|---|
| `config/free_models.yaml` | The vetted list. `free_models:` maps role to a concrete `vendor/model:free` id. `paid_only:` lists required roles that have no usable free model. `fallbacks:` maps a role to a second free id. `reasoning_off:` lists roles whose free call is sent with reasoning turned off. | Yes: in the image, re-seeded on every start and after a restore. |
| `config/free_mode.yaml` | The switch: `enabled: true` or `enabled: false`. Written by `/settings/free-mode/` through `model_resolver.set_free_mode` (atomic, mode `0600`); off writes `enabled: false` and the file is never deleted. A missing, unreadable or malformed file reads as off. | No: gitignored and never in the image, so a start or upgrade never resets it. |
| `data/free_mode_pause.json` | The daily-cap pause: `resume_at` (ISO UTC) and `role`. | No: written at runtime. |

The loaders (`load_free_models`, `load_free_fallbacks`, `load_paid_only`, `load_reasoning_off`) never raise. Each id must be a concrete `vendor/model:free` id: the same `reject_reason` check the Models page uses refuses `~` aliases, the `openrouter/` vendor (routers such as `openrouter/free`) and any other `:suffix`, and a non-`:free` id is refused too. `FREE_MODE_REQUIRED_ROLES` (in `model_resolver`) lists the roles free mode must answer for; each is in `free_models:` or in `paid_only:` (`tests/test_free_models_list.py` checks it). No model id is in `src/`.

**Resolution.** `resolve` reads the flag first and the list only while the flag is on. A role in `free_models:` then resolves to its free id with `source="free_mode"`, ahead of the override; every other role resolves as before. A free-mode call sends no `data_collection: deny` (see Data policy above). A role in `reasoning_off:` sends `reasoning: {enabled: false}`.

**What the roles cost while it is on.** A role not in `free_models:` still calls its paid model: those in `paid_only:` and every role the list does not name (interview prep, study guide, flashcards, podcast script, company discoverer, speculative research). `free_mode.launch_refusal(kind)` runs before a launch claims or spawns anything. `KIND_ROLES` maps each launch kind (`prep`, `prep_phase_b`, `interview_prep`, `interview_research`, `study_guide`, `flashcards`, `podcast`, `speculative_research`, `triage`, `discover`, `onboarding_interview`) to the roles it calls. It returns a sentence in two cases, otherwise `None`:

- A daily-cap pause is in force and any role of the kind resolves to a `:free` id: the cap sentence. Mixed work is refused whole, so a prep never stops halfway.
- Free mode is on, a role of the kind resolves to a paid id, and the key shows no credit (`openrouter_credits.has_no_credit`: `GET /api/v1/key` reports `is_free_tier`, or a balance at or below 0 when `/api/v1/credits` answers; the verdict is cached for five minutes): the sentence "This step needs paid models. Add credit on OpenRouter to use it." A credit check that cannot answer allows the launch.

A refusal in a route is a 409 whose `detail` is the sentence (`findajob.web.launch_refusal.free_mode_refusal`, which sets the `X-Findajob-Toast-Detail: 1` header so `htmx_errors.js` shows the sentence instead of the generic toast), or, for the `/materials/` wrappers, a 303 with `?<name>_error=free_mode_refused` that the page turns into the sentence when it renders. The onboarding turn answers 402 with the same header. The scheduled triage run and the weekly discovery run check the same gate themselves.

**Pause exception.** `findajob.llm.openrouter.FreeModelsPaused(reason, role, resume_at)` is raised by the transport. It is not an `OpenRouterError`, so a caller that swallows LLM errors cannot swallow it. `reason` is `daily_cap`, `model_unavailable`, `busy` or `no_credit`; `free_mode.message_for` turns it into the user's sentence. `complete` and `complete_stream` raise it, never yield it.

| Situation | Result |
|---|---|
| A `:free` call while a daily-cap pause is in force | `daily_cap`, before any request. No event: the pause is already known. |
| A `:free` call still rate-limited after the normal retries (any `:free` id, free mode or an override) | `free_mode.classify_free_429`: `daily_cap` when `GET /api/v1/key` reports `free_model_daily_requests.remaining == 0`; when `/key` gives no count, when the 429 says `X-RateLimit-Remaining: 0` and its `X-RateLimit-Reset` (epoch milliseconds) is more than 120 s away. Anything else is `busy`. A cap writes `data/free_mode_pause.json` and lasts until that reset, or until the next 00:00 UTC when the reset is under 120 s away (a reset that close is the per-minute window) or absent. `busy` writes nothing and opens no gate. |
| A free-mode id refused as unavailable, or by the data-policy filter | The role's `fallbacks:` id is tried once with the normal retry policy; without one, or when that fails too, `model_unavailable`. `model_unavailable` writes no pause file: the next run or click tries again. The `model_unavailable` notice still fires. An operator override that becomes unavailable fails as before. |
| A 402 while free mode is on (any id) | `no_credit` (the paid-models sentence). |

The sentences are in `free_mode` (`DAILY_CAP_SENTENCE`, `MODEL_UNAVAILABLE_SENTENCE`, `BUSY_SENTENCE`, `D6_SENTENCE`). The daily-cap sentence says "at 4:00 PM", or "tomorrow at 4:00 PM" when the resume time falls on a later day in the instance's timezone. `active_pause` reads a `resume_at` at or before now as no pause, so a pause clears itself; `/settings/free-mode/off` clears it at once.

**Callers.** Every caller of a free-mode role lets the pause through and records no failure. `tests/test_free_mode_callers.py` lists them, so a new caller cannot skip it.

| Caller | On a pause |
|---|---|
| Triage (`triage/orchestrator`, `triage/null_score_retry`), `scripts/rescore_all.py` | The job keeps its stage and score. `busy` skips that job (`score_skipped_busy`); any other reason stops the run (`scoring_paused`) and leaves the rest for the next run. A pause already in force, or no credit for a paid-only role, skips scoring before any call. `rescore_all.py` exits 0. |
| Prep (`prep/orchestrator`), `find_contacts` | Phase A goes back to `scored`, Phase B to `briefing_ready` (briefing kept), through the same guarded resets a failure uses, with no `.failed_prep` sentinel, no `prep_failed` event and no `prep_failure` ntfy (the reset logs `prep_failed_reset` with a `free_mode_` reason). It logs `prep_paused` and sends one `prep_paused` ntfy ("Prep paused") with the sentence, then exits 4 (`background_tasks.PAUSED_EXIT_CODE`). `find_contacts` exits 4 and logs `find_contacts_paused`; the orchestrator matches that code on that one command only. |
| Interview prep (`interview/orchestrator`) | The run keeps what it wrote, logs `interview_prep_paused`, sends one `interview_prep_paused` ntfy ("Interview prep paused") and exits 4. |
| On-demand podcast, study guide and flashcards (`/materials/`) | The task is recorded `paused`; the route redirects with `?<name>_error=free_paused_<reason>` and the page shows the sentence instead of "Generation failed". |
| Speculative research | `speculative_requests.status='paused'`, the sentence in `error_message`, the briefing kept; `speculative_research_paused` event; exit 4. |
| Posting tidier (`posting_tidy.tidy_posting`, from `POST /jobs/{fingerprint}/posting/tidy`) | The claim is released and the route answers 204; the plain layout stays and a later open tries again. Nothing is recorded as a failure. |
| Company discoverer | `RunResult.paused`; `discovery_paused` event; no failure event and no ntfy; the script exits 0. |
| Onboarding interview and finalize | The turn shows the sentence alone (`free_paused`), logged `onboarding_interview_paused`. A finalize stopped by voice redaction rolls back the staged files, keeps the session open and logs `onboarding_finalize_paused`. |

A `background_tasks` row is recorded `paused` (not `failed`) when the run ends with `FreeModelsPaused` or `SystemExit(PAUSED_EXIT_CODE)` found on the exception or its `__cause__` chain (`background_tasks.is_pause`), with the sentence in `error_message`.

**Events.**

| Event | When |
|---|---|
| `free_mode_paused` | The transport raised a pause other than busy: `reason`, `role`, `resume_at`. Not logged for the call-level gate. |
| `free_mode_busy` | The transport raised `busy`: `role`. |
| `free_mode_pause_write_failed` | A cap was confirmed but the pause file could not be written. The work still pauses; the launch gate cannot see it. |
| `free_mode_pause_unreadable` | `data/free_mode_pause.json` cannot be read or parsed. It reads as no pause. Once per path. |
| `free_mode_banner_failed` | The banner could not be computed; the page renders without it. |
| `scoring_paused`, `score_skipped_busy`, `prep_paused`, `find_contacts_paused`, `interview_prep_paused`, `speculative_research_paused`, `discovery_paused`, `onboarding_interview_paused`, `onboarding_finalize_paused` | The caller rows above. |

## Models called outside OpenRouter

Podcast audio is the one call that does not go through `findajob.llm.openrouter.complete()`: `findajob.llm.tts` calls Gemini directly with `GEMINI_API_KEY`. It still shares the spend gate and `log_call` with the transport. Its model id, display name and per-million-token rates live in `config/model_pricing.yaml`:

```yaml
direct_models:
  podcast_tts:
    name: ...
    provider: gemini
    model: ...
    input_per_mtok: ...
    output_per_mtok: ...
```

`findajob.llm.model_resolver.direct_model("podcast_tts")` reads the entry fresh on every call. Cost is computed from the token counts Gemini returns and these rates, and `cost_log.model` holds the bare Gemini id. A missing, old-shape or malformed entry (a rate that is not a finite number of at least 0, a blank id) raises `DirectModelUnavailable` before any HTTP request. The on-demand route then redirects with `podcast_error=podcasts_unavailable` (the materials page shows "Podcasts aren't available right now."). The auto-generate path sends a "Podcast failed" ntfy with that sentence as its body and logs the cause (type and message) in the `podcast_error` event in `pipeline.jsonl`. The file is shipped config: the entrypoint re-seeds it on every start and an in-app restore re-seeds it too, so an edit does not last. The Models page shows the model in a fixed "Podcast voices" row with no control (the model is not an override; `choosable_roles()` does not list it).

## Prompt text kept in config

Two kinds of prompt text live in `config/roles/` subdirectories, shipped with the image like the role files. Neither is a role: `choosable_roles()` and the Models page do not list them, and the `/config/` editor lists only the direct children of `config/roles/`, so they are edited as files and re-seeded on every start.

| Files | Read by | Rule |
|---|---|---|
| `config/roles/podcast_formats/<format>.md` (`brief`, `critical_analysis`, `deep_dive`, `deep_dive_long`, `qa_drill`) | `findajob.interview.podcast_formats.load_format_instructions`, once per podcast | The file set equals `PODCAST_FORMATS`. One trailing newline is stripped on read. A missing, unreadable or empty file raises `PodcastFormatUnavailable`: the podcast fails, its notification and the materials page say "Podcasts aren't available right now.", and the log keeps the path and error. |
| `config/roles/user_prompts/company_discoverer.md` | `findajob.discoverer.prompt.build_prompt`, on every call | A `str.format` template that must keep `{role_headline}` and `{profile}`; the other placeholders are listed in the shipped file. An empty file, a missing required placeholder or an unknown placeholder raises `PromptTemplateError`; the run logs `discovery_failed` with reason `prompt_template_unavailable`, sends the ntfy, and makes no LLM call. |

## Onboarding key check

`findajob.onboarding.openrouter_smoke.verify_openrouter_key` sends a 1-token completion with `default_model("job_scorer")`, the scorer's shipped default (the first model a scheduled run calls), not the Models-page choice: the check tests the key with the model findajob ships. It carries the same `provider.data_collection = "deny"` as every other call, so it routes the way triage will. 401, 402 and 429 keep their own messages. When OpenRouter answers 400 or 404 and the body says a model cannot be used, the check says the key works but names the cause: no provider that honours the deny under the account's OpenRouter privacy settings serves the model (`MSG_PRIVACY_BLOCKS_MODEL`, which points to those settings and says the problem may be on findajob's side), or the model is not available (`MSG_MODEL_NOT_AVAILABLE`). Either case writes `onboarding_smoke_model_refused` (`http_code`, `model`, `excerpt`). While free mode is on, finalize skips this completion and checks the key with `GET /api/v1/key` (`openrouter_credits.check_key`) instead, which costs nothing, so an account with no credit can finish setup; only a key OpenRouter refuses stops it, and a check with no answer does not. The text names no model id. When the scorer role has no usable model (a `ModelConfigError`), the check makes no request, says the problem is on findajob's side (`MSG_OUR_SIDE`) and writes `onboarding_smoke_no_model` with the error.

`findajob.onboarding.rapidapi_smoke.verify_rapidapi_key` sends its one request through the quota gate (purpose `key_check`) and returns `(True, None)` when the key works, `(False, message)` when it failed, and `(None, None)` when it could not be checked. A paused gate counts as works only when a request already succeeded in the current period; otherwise the key is unchecked, onboarding saves it, and the retired-source swap waits.

## RapidAPI quota guard

Some RapidAPI plans bill every request past the monthly quota, so findajob refuses a request before the plan would bill extra (#1094). Every RapidAPI request goes through `findajob.fetchers.rapidapi_quota.rapidapi_get(url, *, api_key, params, timeout, purpose, retry=False)`: the three jobs-api14 searches, the LinkedIn description fetch, the key check, the feed page's connection test, and the two manual backfill scripts (`backfill_jd.py`, `backfill_linkedin_titles.py`). `tests/test_rapidapi_gate_inventory.py` fails when a RapidAPI request skips it. The gate sends with `requests.get`, so an adapter keeps `import requests`. State lives in the `rapidapi_quota` table of `data/pipeline.db` (migration 0025): one row per host and key fingerprint (`sha256(key)[:16]`, never the key). Each request is reserved in one `BEGIN IMMEDIATE` write transaction before it is sent, so parallel callers and processes cannot pass the cap together; the response headers are folded into the row afterwards.

**The fits rule.** A request needs `1 + page_rows + owed`. `page_rows` is the number of rows one search page can return, each of which may need a description fetch: 10 for a LinkedIn search, 18 for a Bing search and 0 for an Indeed search (it returns full text); every other purpose (`linkedin_get`, `bing_get`, `live_test`, `key_check`) needs 1. The floor is `ceil(limit * FINDAJOB_RAPIDAPI_FLOOR_PERCENT / 100)`. The limit is the last `x-ratelimit-requests-limit` header, else `FINDAJOB_RAPIDAPI_MONTHLY_LIMIT`, else 150. The request fits when:

- the guard is off (`FINDAJOB_RAPIDAPI_GUARD=off`), or the plan does not bill overage (`FINDAJOB_RAPIDAPI_PLAN_BILLS_OVERAGE=no`): always, and counting continues;
- the last `x-ratelimit-requests-remaining` header is fresh (seen in this period): `remaining - need >= floor`;
- otherwise, on this instance's own count for the period: `count + need <= limit - floor`.

**The period.** A row stores `period_end`: the latest `x-ratelimit-requests-reset` (seconds from the response) when one is known, else the first instant of next month in the stack's time zone (`findajob.timeutil.local_tz()`). The count, the refusal and unfilled counters and the once-per-period markers reset only when the clock passes `period_end`, so a request after that time reopens searches with no restart. A reset header over 40 days is ignored.

**The owed count.** Each LinkedIn search page adds the rows it returned to an in-process `owed` count (`add_owed_descriptions`), and each LinkedIn description fetch that is not a retry pays one off. A later search must fit those owed fetches as well, so findajob does not start a search whose rows it could not then describe. The count resets at the start of each triage run (`reset_run_state`). The Gmail LinkedIn rows add to it too; the Gmail fetch runs after the RapidAPI searches in today's adapter order, so that addition reserves nothing for any search. A description fetch the guard refuses keeps the row's placeholder text and adds to `period_unfilled`, which the events report as `linkedin_rows_without_description`. Triage also adds the number of rows in `linkedin_company_waits` (#1529) once, before the searches run, because each of those rows gets at most one LinkedIn lookup in that run (two requests when the first is rate-limited). The waiting rows are asked after the fresh rows, and the first waiting row whose get ends `account_error` or `refused` stops the retry pass for that run, so a failing account costs one get, not one per waiting row.

**Fail closed.** If the gate cannot read or write its row, it refuses that one request (`RapidAPIQuotaPaused` with `reopens_on=None`, no notice) and logs `rapidapi_quota_guard_fault`. Triage and every non-RapidAPI source continue. With the guard off, or on a plan that does not bill overage, a fault lets the request through uncounted. Logging an event never raises, so a log failure cannot lose a billed response or a refusal.

**Events** (all in `logs/pipeline.jsonl`; none carries the key or its fingerprint):

| Event | When | Fields |
|---|---|---|
| `rapidapi_quota_guard_tripped` | The first refusal of a period. Sends one `rapidapi_quota_paused` notification (title "A job search service is paused"). | `host`, `purpose`, `rule` (`headers` or `counter`), `limit`, `reopens_on`, `linkedin_rows_without_description`, and `remaining` (rule `headers`) or `count` (rule `counter`) |
| `rapidapi_quota_refused` | End of a run in which anything was refused: one summary per run. | `count`, `by_purpose`, `faults`, `reopens_on` (null when only faults refused), `linkedin_rows_without_description` |
| `rapidapi_quota_usage` | End of a run, once per local day for each row of the current key. | `host`, `period` (the reopening day), `count`, `plan_bills_overage`, and `limit`, `remaining`, `reset_at` when the headers gave them |
| `rapidapi_quota_warning` | The first request that takes use to 80% of the limit in a period, on a plan that bills overage. | The same fields as usage |
| `rapidapi_quota_guard_fault` | The gate could not do its work; once per process for each phase. | `phase` (`reserve`, `record`, `notice` or `summary`), `reason` (the exception type), `host`, `purpose` |
| `rapidapi_quota_setting_invalid` | A setting value findajob cannot read; once per process for each value. | `setting`, `value` |

**LinkedIn alerts with no company (#1529).** `fetch_linkedin_job_result` returns the get's `outcome`: `ok`, `no_company`, `row_error` (`hasError` or a 404), `account_error` (no key, any other non-2xx including a 429 after its retry, a timeout or another exception) or `refused` (the guard). `fetch_linkedin_job_data` keeps its old dict, and `fetch_jd` caches the outcome as `_linkedin_outcome`. Only `no_company` and `row_error` use up one of a waiting row's 3 tries. Any HTTP 404 counts as a try, because the code cannot tell a posting that is gone from an endpoint that is gone: if the LinkedIn get endpoint itself were removed or renamed, the waiting rows would be used up in three runs. Triage asks the waiting rows after the fresh rows, at most one lookup per row per run (two requests when the first is rate-limited), and stops the retry pass for the run at the first waiting row whose get ends `account_error` or `refused`. Events: `blank_company_waiting` (`title`, `api_id`, `outcome`, `tries`, `retry`) and `blank_company_rejected` (`job_id` or `dupe_of`, `title`, `source`, `give_up` = `tries`, `age` or `no_api_id`, `tries`). See [`board-lifecycle.md`](board-lifecycle.md) for the waiting state.

No guard event name contains `error`, and none has a field named `error`, `exception` or `failed`, so the daily health check's error-event alert stays quiet during a pause. Its dead-feed check skips the RapidAPI sources while the window holds a `rapidapi_quota_guard_tripped` event or a `rapidapi_quota_refused` event with a `reopens_on`; a summary from a fault alone does not count, so a guard that cannot count is still flagged.

## Posting dates

`jobs.posted_at` (#1135) is the day a job was posted, as its source says. An adapter passes the source's raw value in a row's `posted_at` and `findajob.posted.stamp` turns it into naive UTC when the search stores a new job. The pages call it "Posted", so an adapter passes a date only when it says when the posting went up. A stored job never gets a date later, and scoring does not read it.

| Source | Field |
|---|---|
| Greenhouse | `first_published`; `updated_at` is the last change and is never used |
| Ashby | `publishedAt` |
| Remote OK | `date`, the day the job went up on that site; compared with 15 jobs on the companies' own boards, at most 5 days later |
| Hacker News | `time` of the hiring comment |
| Lever, Algora | none: they send only the day the posting was created, which can be long before it was published |
| Jobicy, We Work Remotely | none: `pubDate` is the day the site copied the job, up to months after the company posted it |
| Remotive, Himalayas | none: the date looks renewed for old jobs |
| Workday, Gem, LinkedIn, Indeed, Bing | none: no field confirmed to be the posting date |
| Gmail alerts, jobs added by hand | none |

## Pipeline plumbing

| Item | Value |
|------|-------|
| Job ingestion | Pluggable via `JobSourceAdapter` (`src/findajob/fetchers/adapters/`): jobs-api14 and `JobsApi14IndeedAdapter` (Indeed via jobs-api14 with sortType=date + post-filter); per-stack active list in `config/active_sources.txt`. Greenhouse, Ashby, Lever and Gmail are adapters too (`REGISTERED_ADAPTERS` in `adapters/registry.py` lists them all). The Greenhouse, Lever, Ashby and Gem adapters also report each board's raw list of posting addresses (`BoardReporter`), from which `findajob.posting_checks` records which stored postings are still there (#1485). The country the Indeed and Bing searches send, and the seniority and job types the LinkedIn search asks for, come from `config/search_settings.yaml` (optional; absent means `us`, `midSenior` + `director`, `fulltime`). RapidAPI credentials use `RAPIDAPI_KEY` (legacy `JOBS_API14_KEY` works as a fallback) per #414. Every RapidAPI request goes through the quota gate: see [RapidAPI quota guard](#rapidapi-quota-guard). |
| Cost tracking | Every LLM call writes `cost_log.cost_usd` from `response.usage.cost` (OpenRouter authoritative; no heuristic, no calibration). `findajob.cost_rollups` helpers (`per_job_breakdown`, `job_breakdowns`, `weekly_spend`, `projected_monthly`, `spend_this_month`, `likely_this_month`, `recent_job_costs`, `typical_job_cost`) sum directly from `cost_log` to back the Spending page, the Next steps money cards, the Materials breakdown and the classic dashboard's burn-rate widget; the Applied cost cell sums `cost_log` in its own query. |
| Per-prep cost projection | `findajob.prep.cost_projection.compute_projection` runs at `_run_prep_phase_a` start and emits a `prep_cost_projection` event to `pipeline.jsonl` with `projected_cost_usd`, `expensive_role`, and `ceiling_usd` (1.5x trailing-30d median full-prep cost, scoring excluded). It prices the resolved model of each of the 8 prep roles (the operator's override, else the role default) with `cost_rollups.role_use_estimate`: the trailing-30d median `cost_log` cost of that model, or, for a model with no history, the role's median token counts at the model's live list rates (web-search and long-context surcharges are not included). When the list is unavailable and the model has no history, the role has no figure. `n_roles_without_history_for_model` counts every role whose figure is not a history median, priced from rates or not. When projection > ceiling, an additional `prep_cost_projection_high` event fires — non-blocking: an early warning, not a gate. Cold start (no history and no rates) emits the event with `None` sentinels and `n_roles_with_history=0` (#713). |
| Package manager | `uv sync --extra dev` installs findajob (editable) + dev deps (a plain `uv sync` removes them: they are the optional `dev` extra); `uv run` prefix for pytest/ruff/mypy/uvicorn |
| Path resolution | `src/findajob/paths.py` — reads `config/paths.env`; BASE derived from `__file__` |
| Roles dir | `config/roles/` |
| Master resume | `candidate_context/master_resume.md` |
| Profile | `candidate_context/profile.md` |
| DB | `data/pipeline.db` |
| Pre-filter | `src/findajob/scorer_prefilter.py` — Stage 1 regex hard reject, location gate (`src/findajob/location_gate.py`, #1217; it hides a job only when neither `location` nor any place in `other_locations` passes, #1637), Stage 2 no-JD default (no JD means `classification.jd_is_usable` is false: a posting under `MIN_USABLE_JD_CHARS` (30), a fetch stand-in line such as `[ERROR fetching JD: …]` (`is_fetch_placeholder`, #1517) or a sign-in or error page; no LLM call reads it); a title rule's own `rule_exceptions` cancel that rule only, and `title_rule_narrow.py` works out which to offer (#1537); `title_rule_audit.py` checks a few title-rule rejects with the scorer after each run (#1474) |
| Learning loop (#1337) | `src/findajob/scoring_loop.py` runs after the scorer, in code: no role file, no model and no LLM call, so it has no cost row. The `job_scorer` prompt carries no rejection history (the hint was dropped in #1391; the #1331 eval keeps its own copy); with `FINDAJOB_LEARNED_ADJUSTMENT=on` the loop can change `relevance_score` (the would-score replaces the score the prompt produced, with an audit row and a floor of 6 for a Tier 1 company); in `shadow` (the default) it only records a would-score. Either way it makes no LLM call and writes no cost row. `off` skips the evidence and puts any lowered score back. |
| Board writes | Every STATUS / REJECT_REASON transition is a `request_*` gate function in `findajob.actions`. The board handler (`src/findajob/web/routes/board_actions.py`), the materials handler where one exists and the job-page routes (`/jobs/{fp}/…`) call it and only map its result to a response. The rejections review queue calls `handle_not_selected` directly. SQLite is the single source of truth. |
| Watchdog | `scripts/watchdog.py` every 10 min — returns a prep run that has ended without a result, proven by its free run lock (`data/.prep-runs/`, #1586), and fails the task of an interview-prep run proven the same way; reaps a prep run older than 60 min: stops its process at any stage; a job still at `prep_in_progress` returns to `scored` (Phase A) or `briefing_ready` (Phase B); a live `--phase=all` run in Phase B runs to a 120-minute cap; returns `briefing_ready` jobs past the decision window (`FINDAJOB_BRIEFING_READY_WINDOW_DAYS`, default 14, `0` = off) to `scored` |
| Scheduler | supercronic in-container; schedules declared in `ops/scheduled-jobs.yaml`, rendered to `/app/crontab` by `scripts/render_crontab.py` at entrypoint. Per-job env overrides: `FINDAJOB_<JOB>_SCHEDULE` / `FINDAJOB_<JOB>_ENABLED` (#344). |
| ntfy topic | in `data/.env` as `NTFY_TOPIC` |

## Container path shifts

When the pipeline runs inside the `ghcr.io/brockamer/findajob` image, paths shift:

| Thing | Local clone | Container |
|---|---|---|
| `BASE` (from `findajob.paths`) | Repo clone path | `/app` (set via `JSP_BASE=/app` in compose) |
| `data/pipeline.db` | `<repo>/data/pipeline.db` | `/app/data/pipeline.db` (bind-mounted from `./state/data/`) |
| `config/roles/` | `<repo>/config/roles/` | `/app/config/roles/` (inside the `./state/config/` bind mount, re-seeded from the image on every start — local edits are overwritten) |
| Personal config (`config/*.yaml|.txt|.json`) | `<repo>/config/` | `/app/config/` (bind-mounted from `./state/config/`) |
| `candidate_context/` | `<repo>/candidate_context/` | `/app/candidate_context/` (bind-mount) |
| `discovered_companies.{md,json}` | `<repo>/candidate_context/` (gitignored) | `/app/candidate_context/` (generated into bind-mount) |
| `companies/` | `<repo>/companies/` | `/app/companies/` (bind-mount) |
| Onboarding sentinel | `<repo>/data/.onboarding-complete` | `/app/data/.onboarding-complete` (bind-mount) |
| Onboarding backups | `<repo>/.backups/{UTC-stamp}/` | `/app/.backups/` (bind-mount from `./state/.backups/`) |
| Web viewer | `src/findajob/web/` (package) | uvicorn co-process on container port 8090 (mapped to `FINDAJOB_MATERIALS_PORT`) |
