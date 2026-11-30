# Models, plumbing and paths

Reference for coding agents and maintainers, linked from [`AGENTS.md`](../../AGENTS.md) § Key File Locations. Read it when working on a specific role, fetcher, or path question. The rules that apply to every change stay in `AGENTS.md`.

## Shipped default model per role

The default each role file ships with. An operator's choice on `/settings/models/` replaces it for one role (next section); nothing below changes when it does.

| Role | Model | Notes |
|------|-------|-------|
| `job_scorer` | `openrouter:deepseek/deepseek-v3.2` | profile.md injected directly; `--rag` NEVER used |
| `resume_tailor` / `cover_letter_writer` | `openrouter:anthropic/claude-opus-5.5` | `max_tokens: 4096` |
| `briefing_writer` | `openrouter:anthropic/claude-opus-5.5` | cascades into `resume_tailor` + `cover_letter_writer` |
| `outreach_drafter` | `openrouter:anthropic/claude-opus-5.5` | profile + voice samples injected directly |
| `recruiter_critic` | `openrouter:anthropic/claude-opus-5.5` | `max_tokens: 1024`; sees company, title, JD, tailored resume, cover; NOT profile/briefing/fit |
| `interview_prep` | `openrouter:anthropic/claude-opus-5.5` | `max_tokens: 16384`; fires on `applied → interview` |
| `study_guide_generator` / `flashcard_generator` | `openrouter:anthropic/claude-sonnet-5.5` | on-demand interview-study artifacts from `/materials/{fp}/` (#873/#1029) |
| `podcast_scriptwriter` | `openrouter:anthropic/claude-opus-5.5` | interview-prep podcast script artifact |
| `company_discoverer` | `openrouter:perplexity/sonar-reasoning-pro` | weekly Sun 02:00; emits `candidate_context/discovered_companies.md` + `.json`; field-agnostic, augments static `## Target Companies` |
| `company_researcher` | `openrouter:perplexity/sonar-reasoning-pro` | |
| `fit_analyst` | `openrouter:perplexity/sonar-reasoning-pro` | appended to company briefing |
| `candidate_led_briefing` | `openrouter:perplexity/sonar-deep-research` | async (1–5 min); drives speculative briefing pass |
| `speculative_roles_synth` | `openrouter:anthropic/claude-sonnet-5.5` | `max_tokens: 4096`; synthesizes 1–5 candidate-tailored role cards |
| `resume_change_reviewer` / `network_analyst` | `openrouter:google/gemini-3-flash-preview` | |

> Every role file carries its own `model:` frontmatter; a role without one raises an `OpenRouterError`, so there is no global default model. Auxiliary/meta roles (`onboarding_interviewer`, `voice_processor`) are intentionally not enumerated here.

## How a role's model is resolved

`findajob.llm.model_resolver.resolve(role)` decides the model for every OpenRouter call. Two inputs, both read fresh on every call, so a save on the page takes effect on the next call in every process and nothing needs a restart:

1. `config/model_overrides.yaml`, the operator's choices (below).
2. The role file's `model:` frontmatter, the default in the table above.

An override applies only to a role whose default is an `openrouter:` model; `choosable_roles()` lists them. The transport (`complete`, `complete_stream`), `cost_tracking.role_model` and the page read the role files and the override file from one config directory, looked up at call time (`$BASE/config`; a test's `roles_dir` named `roles` reads its overrides from its parent). An explicit `model=` keyword on `complete()` wins over both and is not an override.

**Id forms.** A role file holds `openrouter:<id>`. The override file and the request hold the bare `<id>`. `cost_log.model` holds `openrouter:<id>`. The transport reports the model it sent on every result, stream finish and error raised after the model is resolved, and every cost row logs that, never a re-read of the role file.

**Role metadata.** A role file's frontmatter may also carry `label`, `summary`, `group` (`scoring`, `research`, `application`, `interview` or `other`), `use_noun` and `cost_operations`. They are data for the page's wording and its cost estimates; no prompt reads them. A role without them gets a label made from its name, group `other` and the role name as its cost operation.

**What the page accepts.** A save takes only a concrete `vendor/model` id, optionally with a `:free` suffix (`model_resolver.parse_model_id`). It refuses `~` aliases, the `openrouter/` vendor (routers such as `openrouter/free`) and every other `:suffix` (such as `:batch`), because none of these names one fixed model. The id must also be in OpenRouter's live model list, fetched fresh at save time. A `:free` id is allowed with a page warning that its host may keep or learn from what is sent and that free models stop after a daily limit. A save equal to the role's default is stored as a clear. Each entry the resolver reads is checked again: an entry for a role that is not choosable, or one not shaped like a concrete id, is ignored.

**Data policy (`provider.data_collection`).** Every OpenRouter call carries `provider: {"data_collection": "deny"}`, on the shipped default and on an override alike, so a role that carries a resume or job text cannot route to a provider that trains on or keeps inputs. The one exception is an override to an explicit `vendor/model:free` id, which goes without it; a `:free` id passed in code as `model=` is not an override and keeps the deny. Every shipped default was checked to have at least one provider that honours the deny (2026-11-29, #1354); a new default must pass the same check before it ships. If no provider that honours the deny serves the model, the call fails (`model_unavailable`, below). Podcast audio (`findajob.llm.tts`) goes to Google's Gemini API directly, not through OpenRouter, and this setting does not apply to it.

**Provider pin.** A role that passes `pin_provider` (the roles that use prompt caching pin `anthropic`) keeps `provider: {"only": [<vendor>]}` while the model's vendor matches the pin, plus the deny. When the vendor does not match (an override to another vendor's model), the pin is dropped, the transport emits `openrouter_pin_dropped`, and the block is the deny alone, or no block for a `:free` id. Prompt caching that depends on the pin does not apply to the other vendor's model.

**Prices and the model list.** `findajob.openrouter_models.fetch_models()` reads OpenRouter's public model list (one keyless GET, cached in process for an hour, a failure for 60 seconds). Only the Models page and the prep cost projection read it. No LLM call and no spend gate reads it: the gates sum `cost_log`. A call's cost is the cost OpenRouter returns with the response, and an estimate for a model nobody has run is priced from this list. `config/model_pricing.yaml` is not an OpenRouter price table: it holds only the models called outside OpenRouter (below). When the list is unavailable, the page refuses to set a new model, because it cannot check the id; Clear still works. Calls are not affected.

**Events and notice.** Events go to `logs/pipeline.jsonl`; the first two repeat at most once per process per file version.

| Event | When |
|---|---|
| `model_overrides_unreadable` | `config/model_overrides.yaml` exists but cannot be read or parsed. Every role uses its default, and the page shows a banner. The next save replaces the file (`model_overrides_replaced_unreadable`). |
| `model_override_ignored` | One entry is skipped: `reason` is `not_choosable`, `alias`, `router`, `variant` or `shape`. |
| `openrouter_pin_dropped` | A pinned role's override is another vendor's model: `role`, `model`, `pin`. |
| `model_unavailable` | A call failed for good because OpenRouter reports the model, or any provider that satisfies the data policy, as not available: `role`, `model`. The first one per role per UTC day also sends an ntfy and adds a `model_unavailable` row ("Model unavailable: <role label>") to `/notifications/`; the notifications table, keyed by that title, is the cross-process memory for that once-a-day limit. The text names the role as the Models page does (its `label:`) and never the model id: "can't be used right now" in general, or "none of its providers keeps what you send private" when the refusal is the data-policy filter (`error.metadata.failed_routing_step` is `Filter by Data Policy`, else the phrase "matching your data policy"). |
| `model_override_write_failed` | The page could not write the override file: `role`, `error`, `detail`. The page says nothing was changed. |
| `config_change_record_failed` | The `config_changes` row for a save could not be written; the save stands. |

**Provenance.** Every save or clear adds one `config_changes` row for the lever `model_overrides` (`changed_by='settings_models'`, a summary such as `<role>: <old or default> → <new or default>`) with the content hash of the file as written, so the next `detect_and_record()` scan adds nothing for the same change. The role files for the scorer, resume, cover letter, briefing, outreach and company-research prompts are also levers, so an upgrade that adds the metadata keys above makes the first triage after it record one row per file; they read like prompt edits but change no prompt.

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

`findajob.onboarding.openrouter_smoke.verify_openrouter_key` sends a 1-token completion with `default_model("job_scorer")`, the scorer's shipped default (the first model a scheduled run calls), not the Models-page choice: the check tests the key with the model findajob ships. It carries the same `provider.data_collection = "deny"` as every other call, so it routes the way triage will. 401, 402 and 429 keep their own messages. When OpenRouter answers 400 or 404 and the body says a model cannot be used, the check says the key works but names the cause: no provider that honours the deny under the account's OpenRouter privacy settings serves the model (`MSG_PRIVACY_BLOCKS_MODEL`, which points to those settings and says the problem may be on findajob's side), or the model is not available (`MSG_MODEL_NOT_AVAILABLE`). Either case writes `onboarding_smoke_model_refused` (`http_code`, `model`, `excerpt`). The text names no model id. When the scorer role has no usable model (a `ModelConfigError`), the check makes no request, says the problem is on findajob's side (`MSG_OUR_SIDE`) and writes `onboarding_smoke_no_model` with the error.

## Pipeline plumbing

| Item | Value |
|------|-------|
| Job ingestion | Pluggable via `JobSourceAdapter` (`src/findajob/fetchers/adapters/`): jobs-api14, JSearch, and `JobsApi14IndeedAdapter` (Indeed via jobs-api14 with sortType=date + post-filter); per-stack active list in `config/active_sources.txt`. Greenhouse, Ashby, Lever and Gmail are adapters too (`REGISTERED_ADAPTERS` in `adapters/registry.py` lists them all). RapidAPI credentials use `RAPIDAPI_KEY` (legacy `JOBS_API14_KEY` / `JSEARCH_API_KEY` work as fallbacks) per #414. |
| Cost tracking | Every LLM call writes `cost_log.cost_usd` from `response.usage.cost` (OpenRouter authoritative; no heuristic, no calibration). `findajob.cost_rollups` helpers (`per_job_cost`, `per_job_breakdown`, `weekly_spend`, `projected_monthly`, `spend_this_month`) sum directly from `cost_log` to back the nav spend chip, dashboard burn-rate widget, Applied cost cell, Materials breakdown, and notify-stats projection. |
| Per-prep cost projection | `findajob.prep.cost_projection.compute_projection` runs at `_run_prep_phase_a` start and emits a `prep_cost_projection` event to `pipeline.jsonl` with `projected_cost_usd`, `expensive_role`, and `ceiling_usd` (1.5x trailing-30d median full-prep cost, scoring excluded). It prices the resolved model of each of the 8 prep roles (the operator's override, else the role default) with `cost_rollups.role_use_estimate`: the trailing-30d median `cost_log` cost of that model, or, for a model with no history, the role's median token counts at the model's live list rates (web-search and long-context surcharges are not included). When the list is unavailable and the model has no history, the role has no figure. `n_roles_without_history_for_model` counts every role whose figure is not a history median, priced from rates or not. When projection > ceiling, an additional `prep_cost_projection_high` event fires — non-blocking: an early warning, not a gate. Cold start (no history and no rates) emits the event with `None` sentinels and `n_roles_with_history=0` (#713). |
| Package manager | `uv sync --extra dev` installs findajob (editable) + dev deps (a plain `uv sync` removes them: they are the optional `dev` extra); `uv run` prefix for pytest/ruff/mypy/uvicorn |
| Path resolution | `src/findajob/paths.py` — reads `config/paths.env`; BASE derived from `__file__` |
| Roles dir | `config/roles/` |
| Master resume | `candidate_context/master_resume.md` |
| Profile | `candidate_context/profile.md` |
| DB | `data/pipeline.db` |
| Pre-filter | `src/findajob/scorer_prefilter.py` — Stage 1 regex hard reject, location gate (`src/findajob/location_gate.py`, #1217), Stage 2 no-JD default |
| Learning loop (#1337) | `src/findajob/scoring_loop.py` runs after the scorer, in code: no role file, no model and no LLM call, so it has no cost row. The `job_scorer` prompt keeps its rejection-history hint (`_build_feedback_block`), unchanged; the loop only records a would-score beside the score the prompt produced. `FINDAJOB_LEARNED_ADJUSTMENT` (`shadow` default, or `off`) switches it. |
| Board writes | `src/findajob/web/routes/board_actions.py` — every STATUS / REJECT_REASON transition is a POST handler calling `findajob.actions`. SQLite is the single source of truth. |
| Watchdog | `scripts/watchdog.py` every 10 min — resets jobs stuck in `prep_in_progress` > 60 min; returns `briefing_ready` jobs past the decision window (`FINDAJOB_BRIEFING_READY_WINDOW_DAYS`, default 14, `0` = off) to `scored` |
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
