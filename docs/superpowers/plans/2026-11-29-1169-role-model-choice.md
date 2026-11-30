# Choose each role's model in the app (#1169): implementation plan

Issue: #1169. Branch: `feature/1169-…`, cut from `origin/main` at `034635c`. Every code claim cites `path:line` at that commit. Paths are repo-relative.

## Goal and scope

**Goal.** An operator picks each LLM role's model on `/settings/models/`. The choice is stored in an operator-owned file, `config/model_overrides.yaml`. The image never ships that file, so `ops/entrypoint.sh` never overwrites it, and it survives a container restart and an image upgrade. One resolver decides a role's model: the override if one is set, else the role file's `model:` frontmatter. Four things must agree for every call:

- the model the transport sends,
- the model `role_model()` reports,
- the model a pre-call estimate prices,
- the model `cost_log` records.

The design guarantees this agreement by construction: the transport reports back the id it actually sent, and every `cost_log` writer logs that id. A save is validated against OpenRouter's live `/api/v1/models` list, which needs no key. Prices on the page come from the same list. The second half (audit finding F25) has four parts:

- the podcast format prompts leave `src/`;
- the discoverer's output header uses the called model;
- the TTS rate and model id move into config;
- the smoke-check model id leaves `src/`.

After all of it, no model id remains in `src/` outside tests.

**Out of scope.**
- Picking models across providers by benchmark (#1089).
- The interim same-family upgrade (#1123).
- Choosing the TTS model from the page. Gemini TTS is not on OpenRouter's list (checked against the live list on 2026-11-29), so the page shows it read-only.
- ~~A per-call dollar estimate on the page. The page shows per-million-token prices only (Open decision 12).~~ **Reversed by the foreman, 2026-11-29:** the page's main figure is the cost per use (a per-call estimate); the per-million-token prices sit under Details.
- Making roles candidate-neutral (#1153).
- Re-measuring `docs/getting-started/cost.md`.
- Reopening Decision 1 (override file, not role-file edits).

## What the code does today (verified)

### Where a role's model is read

The transport reads frontmatter on every call:
- `src/findajob/llm/openrouter.py:247-256` in `complete()`. It also accepts a `model=` kwarg at `:249`; no production caller passes it, and only `tests/test_llm_openrouter.py:139` uses it.
- `src/findajob/llm/openrouter.py:508-516` in `complete_stream()`.

The id that reaches `cost_log` is not the id the transport sent. Each caller calls `role_model(role)` again after the call returns. `role_model()` is at `src/findajob/cost_tracking.py:41-64`.

Readers after the call (log sites):
- `src/findajob/llm/role_runner.py:69` and `:103`. Every prep, interview, study, flashcard and podcast-script role goes through here.
- `src/findajob/find_contacts.py:184`
- `src/findajob/speculative/runner.py:200`
- `src/findajob/onboarding/voice_processor.py:138`
- `src/findajob/discoverer/runner.py:195`

Readers cached for longer than one call (the caching risk):
- `src/findajob/web/routes/onboarding_interview.py:67`: `_INTERVIEWER_MODEL = role_model("onboarding_interviewer")` at module load. It lives as long as uvicorn and is used at `:304` and `:431`.
- `scripts/rescore_all.py:31`: `SCORER_MODEL` at module load, used at `:188`.
- `src/findajob/triage/orchestrator.py:159`: `scorer_model` is read once per triage run and used at `:600` for every scored row.
- `src/findajob/cost_tracking.py:83`: the pricing table is loaded at import.

Hard-coded id, not a read:
- `src/findajob/discoverer/runner.py:178` writes `"model": "openrouter:perplexity/sonar-reasoning-pro"` into `discovered_companies.json`.

Pre-call reader:
- `src/findajob/prep/cost_projection.py:120-131` resolves each prep role's model. It joins on `cost_log.model` with an exact string match at `:74-83`. It is called once per prep at `src/findajob/prep/orchestrator.py:423`.

Synthesized results:
- `src/findajob/scoring.py:236-246` builds a `CompletionResult` from a billed `OpenRouterError`.

### Pricing and estimates

- **No production code prices tokens.** `config/model_pricing.yaml` is read only by `_load_pricing()` and `_rates()` (`src/findajob/cost_tracking.py:67-109`). Their only caller is `estimate_cost_usd()` (`:112-123`). A repo-wide grep finds no caller of `estimate_cost_usd` or `estimate_tokens` in `src/`, `scripts/` or `tests/`. The only other readers are the pricing tests at `tests/test_cost_tracking.py:75-96`.
- **The spend gates use recorded spend.** `check_call_gate()` and `check_launch_gate()` sum `cost_log` (`src/findajob/spend_ceiling.py:1-23`, `:144`, `:168`). They do not price a model, so the live list cannot weaken them.
- The prep projection is a non-blocking alert built from history medians (`src/findajob/prep/orchestrator.py:417-452`).
- The cron-tile estimates are placeholders that return `"—"` (`src/findajob/web/cron_registry.py:45-50`).
- **The "Safety gates" rule named in the design request is not in `AGENTS.md`.** A case-insensitive grep of `AGENTS.md`, `CONTRIBUTING.md` and `docs/architecture/` finds no such section. The fail-closed contract that does exist is in the `src/findajob/spend_ceiling.py` docstring at `:5-13`.
- **The hand-written rates have drifted.** On 2026-11-29 the live list disagreed with `config/model_pricing.yaml` for three models:

  | Model | Live list ($/M in, out) | `model_pricing.yaml` |
  |---|---|---|
  | `deepseek/deepseek-v3.2` | 0.26 / 0.38 | 0.27 / 1.10 |
  | `google/gemini-3-flash-preview` | 0.50 / 3.00 | 0.55 / 2.20 |
  | `perplexity/sonar-deep-research` | 2 / 8 | 5 / 20 |

### Provider pinning

`pin_provider="anthropic"` is hard-coded at these sites:
- `src/findajob/find_contacts.py:163`
- `src/findajob/speculative/runner.py:125`
- `src/findajob/web/routes/onboarding_interview.py:589`
- `src/findajob/onboarding/interview_runner.py:187`
- `src/findajob/prep/orchestrator.py:532`, `:546`, `:814`, `:902`, `:918`
- `src/findajob/interview/orchestrator.py:212`

It becomes `provider: {"only": [...]}` at `src/findajob/llm/openrouter.py:301-302`. If one of these roles is overridden to a model Anthropic does not serve, OpenRouter will likely refuse the request. I have not verified OpenRouter's exact response.

### Backup, restore and the image

- The backup tars the whole `config/` directory: `_STATE_DIRS` at `src/findajob/web/backup.py:41`, and the exclusions at `:29-39` do not name the new file.
- Restore moves the current `config/` contents aside and moves the backup's in (`src/findajob/web/restore.py:143`, `:322-340`). Restoring a backup made before this feature therefore removes the overrides, and every role goes back to its default.
- `.dockerignore` is deny-by-default under `config/`: `config/*`, then re-includes for `roles/`, `tool_prompts/`, `model_pricing.yaml` and others. A new `config/model_overrides.yaml` cannot reach the image even when a developer has one locally.
- The entrypoint runs `cp -R /opt/findajob/bundled-config/. "$JSP_BASE/config/"` (`ops/entrypoint.sh:84-85`). It copies and never deletes, so a retired bundled file would stay in operator state.

### TTS, smoke check and podcast prompts

- **TTS** calls Gemini directly (`src/findajob/llm/tts.py:30-31`, `:119`). Its rates are constants at `:49-52`. Cost is computed from Gemini's token counts at `:160-162` and `:222`, because Gemini's response carries no cost. It already shares the spend gate (`:71-74`) and `log_call` (`:311-323`).
- **Smoke check.** `src/findajob/onboarding/openrouter_smoke.py:24` hard-codes `SMOKE_MODEL`. Callers: `src/findajob/web/routes/onboarding.py:326` and `src/findajob/onboarding/injector.py:486`. It tells a 402 (no credit) apart from other failures (`:71-76`).
- **Podcast prompts.** Seventy lines of prompt text sit in `FORMAT_INSTRUCTIONS` (`src/findajob/interview/orchestrator.py:542-616`). Readers:
  - `:698`
  - `src/findajob/web/routes/materials.py:664-667`
  - `tests/test_podcast_scriptwriter_invariants.py:72-111`

  The format names are listed again in `PODCAST_FORMATS` (`src/findajob/llm/tts.py:37-45`).

### Other model-id strings in `src/`

A grep for vendor-prefixed and model-family patterns also finds ids in comments:
- `src/findajob/speculative/runner.py:35` and `:90`
- `src/findajob/discoverer/runner.py:157`
- `src/findajob/cost_tracking.py:101-102`

### Settings-page conventions

- Each settings page is one router file plus a template that includes `templates/settings/_settings_nav.html`. The sub-nav is a single list of `(href, label)` pairs.
- HTMX-only routers are included with `_guard + _htmx` (`src/findajob/web/routes/__init__.py:46-50`, `:68-76`).
- Atomic writes use `tempfile.mkstemp` + `os.replace`, e.g. `src/findajob/web/routes/settings_spend_ceiling.py:65-80`.
- Provenance: `config_changes` rows are written by `detect_and_record()` (`src/findajob/metrics/config_changes.py:53-77`). It hashes every file in `_LEVERS` (`:20-35`), and `_hash_file` returns `None` for a missing file (`:38-42`), which means no row. `/config/` saves call it and swallow any error with `pass` (`src/findajob/web/routes/config.py:114-123`). No `/settings/` page writes a provenance row today.
- The raw `/config/` editor's allowlist is `EDITABLE_CATEGORIES` (`src/findajob/web/config_files.py:18-65`).
- There is a live-fetch precedent with a TTL cache, a fixed https URL and `# noqa: S310`: `src/findajob/openrouter_credits.py:39-133`.

### Unused role

`config/roles/network_analyst.md` has no caller in `src/` or `scripts/`. It will still appear on the page, because it is a shipped role.

## Design

### Canonical id forms

| Where | Form | Example |
|---|---|---|
| Role frontmatter (shipped default) | `openrouter:<id>` | `openrouter:anthropic/claude-opus-5.5` |
| `config/model_overrides.yaml` | bare OpenRouter id, as the list and the page show it | `anthropic/claude-sonnet-5.5` |
| Wire (`payload["model"]`) | bare id | `anthropic/claude-sonnet-5.5` |
| `role_model()`, `CompletionResult.model`, `cost_log.model`, projection | `openrouter:<id>`, unchanged from today | `openrouter:anthropic/claude-sonnet-5.5` |

Keeping `cost_log.model` in today's form keeps the projection's 30-day `(role, model)` medians (`src/findajob/prep/cost_projection.py:74-83`) matching existing history.

### Override file

```yaml
# Written by /settings/models/. Do not edit by hand.
# Role name -> OpenRouter model id. A role not listed uses the model: line
# in config/roles/<role>.md (the shipped default).
overrides:
  resume_tailor: anthropic/claude-sonnet-5.5
```

- The page writes it with an atomic replace, under a module-level `threading.Lock`, so two saves cannot lose each other's change.
- Clearing the last override writes `overrides: {}` and never deletes the file. A missing file records no `config_changes` row (`src/findajob/metrics/config_changes.py:38-42`).
- The file is gitignored. `.dockerignore` already keeps it out of the image.
- It is not added to `EDITABLE_CATEGORIES`, because a raw edit would skip validation.
- On load, a key that is not a choosable role is ignored with a `model_override_ignored` event. A choosable role is a `config/roles/*.md` file whose `model:` starts with `openrouter:`. A value that is not shaped like an id is also ignored (shape check only: there is no network at call time).
- If the file cannot be parsed, the resolver uses the defaults and emits `model_overrides_unreadable`, and the page shows an error banner (Open decision 1).

### Resolver: new module `src/findajob/llm/model_resolver.py`

The module imports only `findajob.paths`, `findajob.audit` and `yaml`, so it creates no import cycle with `openrouter`.

- `ResolvedModel(role: str, api_id: str, source: Literal["override", "default"])` with a `log_id` property: `"openrouter:" + api_id`.
- `resolve(role, *, config_dir: Path | None = None) -> ResolvedModel`
  - `config_dir` defaults to `Path(findajob.paths.BASE) / "config"`, looked up at call time.
  - Roles come from `config_dir / "roles"`; overrides from `config_dir / "model_overrides.yaml"`.
  - It reads both files on every call with no cache. Both are small, and the `config_loader` loaders are no-cache too (`docs/architecture/web-frontend.md:12`).
  - It raises `ModelConfigError` when the role has no default.
- `default_model(role, *, config_dir=None) -> str | None`
- `load_overrides(*, config_dir=None) -> dict[str, str]`
- `write_overrides(mapping, *, config_dir) -> None`
- `choosable_roles(*, config_dir=None) -> list[str]`

`role_model(role, roles_dir=None)` in `src/findajob/cost_tracking.py` becomes `resolve(...).log_id`. It keeps its `"unknown"` contract (`:44-46`). When `roles_dir` is given, `config_dir = roles_dir.parent`, so existing tests that pass a tmp `roles_dir` also get an isolated override path.

### Transport changes (`src/findajob/llm/openrouter.py`)

- `complete()` and `complete_stream()` call `resolve(role, config_dir=…)`. The `model=` kwarg, when passed, still wins, and the reported model reflects it.
- The transport reports the id it sent:
  - `CompletionResult.model: str` is a new required keyword field holding the `log_id`.
  - `OpenRouterError.model: str | None` is new. It is set on every error raised after the model is resolved, and is `None` for config errors raised before.
  - `StreamFinish.model: str` is new.
- Pin rule: when `pin_provider` is set and `api_id` does not start with `f"{pin_provider}/"`, the payload carries no `provider` block and the transport emits `openrouter_pin_dropped` (role, model, pin) (Open decision 2). Superseded by D2, b34 and R11: the payload then carries the deny block alone (none for `:free`). `cache_control` blocks stay, because non-Anthropic providers ignore them (`src/findajob/llm/openrouter.py:17-20`).

### Model list: new module `src/findajob/openrouter_models.py`

It lives beside `src/findajob/openrouter_credits.py`, which sets the pattern.

- `GET https://openrouter.ai/api/v1/models`: a fixed https constant, no key, a 10-second timeout.
- The read stops at 8 MB. The response measured 0.92 MB with 475 models on 2026-11-29.
- Parsing is defensive. A model is kept only when `id` is a string and both `pricing.prompt` and `pricing.completion` parse as floats ≥ 0 (they are per-token USD strings). `architecture.output_modalities` must contain `"text"` when that field is present.
- `ModelInfo(id, name, input_per_mtok, output_per_mtok, context_length, max_completion_tokens | None)`. `max_completion_tokens` comes from `top_provider`; check its exact key against the recorded fixture.
- `fetch_models(*, fresh: bool = False) -> ModelList | None`. `None` means the list is unavailable. The in-process cache keeps a success for 1 hour and a failure for 60 seconds, and is never written to disk (a stale copy on disk would be a guess). The save path calls `fresh=True`.
- `reset_cache_for_tests()`.
- **URL safety.** `findajob.urlcheck` (`src/findajob/urlcheck.py:1-7`) and `fetch_jd_http` (`src/findajob/fetchers/__init__.py:42`) exist for URLs taken from untrusted job data. This URL is a constant on a fixed public https host that no input can change, as in `src/findajob/openrouter_credits.py:39` and `src/findajob/llm/openrouter.py:54`. So no URL helper is needed. The guards that matter here are the size cap, the timeout and the defensive parse. The plan uses the same `# noqa: S310 — fixed https URL` note as those modules.
- **Fail closed.** Nothing on the call path or the spend-gate path reads this list. The gates keep summing `cost_log` (`src/findajob/spend_ceiling.py:5-23`), and those gates already fail closed. When the list is unavailable:
  - the page shows current choices with "price unavailable";
  - it refuses every save that sets a model;
  - it still allows Clear, which returns a role to its shipped default and needs no guess (Open decision 6).

### Pricing (recommended: Option C)

- OpenRouter models are priced only from the live list.
- `config/model_pricing.yaml` becomes the one place a per-token rate is written. It holds only the models findajob calls outside OpenRouter, which today means podcast TTS.
- Retired: the OpenRouter rows, the `$1/$5` default (`src/findajob/cost_tracking.py:77-79`), prefix matching (`:97-109`) and the dead `estimate_*` functions.

### Settings page: `/settings/models/`

- **Routes:** `GET /settings/models/` and `POST /settings/models/`, in new `src/findajob/web/routes/settings_models.py`. The router is included with `_guard + _htmx`.
- **HTMX guard:** every POST comes from `hx-post`, so the router carries `require_htmx` and needs no `PLAIN_FORM_ROUTES` entry. The inventory test in `tests/test_web_htmx_guard.py:150-152` passes either way.
- **Table rows:** role, shipped default, current choice with an "override" or "default" badge, and input/output price per million tokens from the list.
- **Flags:**
  - "not in OpenRouter's list" (an override or default the list no longer carries);
  - "unreadable overrides file" (banner);
  - optionally, "role max_tokens exceeds this model's max completion" (warning only, Open decision 9).
- **The form** has a text `<input list>` with a `<datalist>` of list ids, a Save button and a Clear button. It needs no Alpine.
- **Save:**
  1. Validate the role against `choosable_roles`.
  2. Validate the id against `fetch_models(fresh=True)`. When the id is not found, the page explains why.
  3. Write atomically (a save equal to the default is stored as a clear).
  4. Write one provenance row (next item).
  5. Return a row partial.
- **Provenance:** a new focused helper `record_lever(conn, lever, *, changed_by, change_summary)` in `src/findajob/metrics/config_changes.py`, with `_LEVERS["model_overrides"] = "config/model_overrides.yaml"`. It records only this lever. Calling `detect_and_record()` here would attribute unrelated lever changes (role files re-seeded on upgrade) to this save. The row uses `changed_by="settings_models"` and `change_summary="<role>: <old> → <new|default>"`. A failure here is logged with a `config_change_record_failed` event, not swallowed.
- **TTS row:** shown read-only after PR (b): "Podcast audio — Gemini, direct; not on OpenRouter; set by the image".
- **Sub-nav:** add `("/settings/models/", "Models")` to `_settings_nav.html`.

### Effective timing

Each call resolves the model fresh. A save takes effect on the next LLM call in every process: uvicorn, supercronic jobs and prep subprocesses. A prep already running uses the new model for its remaining steps, and each step logs the model it called. The projection event records the models it priced at Phase A start (Open decision 7).

## PR split (recommended: three PRs)

1. **PR (a0): the transport reports the model it called. No behaviour change.**
   - `CompletionResult.model`, `OpenRouterError.model` and `StreamFinish.model`.
   - Every `cost_log` writer and the discoverer header use them.
   - The three long-lived caches are removed, and model ids are reworded out of `src/` comments.

   This PR is safe on its own and makes called = logged true before overrides exist. It is small and easy to review.
2. **PR (a): resolver, override file, model list, settings page, provenance, pin rule, retirement of the dead pricing code, and the four-way pin test.**
3. **PR (b): F25 and the remaining ids.** It covers:
   - the podcast format files;
   - `config/model_pricing.yaml` reshaped to hold direct models only;
   - the TTS model and rates read from config, with a read-only row on the page;
   - the smoke model from the resolver;
   - the test that fails on any model id in `src/`.

Why the discoverer header moves to (a0), not (b): once overrides exist, a hard-coded header would be wrong. Why (a0) is split out: it touches 11 files of call-site plumbing, and mixing them into the feature PR would hide the cost-path changes under UI churn. The two-PR split proposed at session start also works if review bandwidth is short: fold (a0) into (a) as its first commits.

## Tasks

The verification commands for every task:

```
uv run pytest <files> -q -n 2
uv run ruff check src/ scripts/ tests/
uv run ruff format --check src/ scripts/ tests/
uv run mypy src/findajob/
```

No local full-suite run is planned. CI's serial suite is the gate. Every commit message ends with the session's attribution trailer.

### PR (a0): the transport reports the model it called

#### Task 1: `CompletionResult`, `OpenRouterError` and `StreamFinish` carry the model sent

**Files:** `src/findajob/llm/openrouter.py`, `tests/test_llm_openrouter.py`, `tests/test_openrouter_stream.py`

**Tests first:**
- `test_complete_result_reports_model_sent`: the fake `urlopen` captures the payload. Assert `result.model == "openrouter:" + payload["model"]`.
- `test_model_kwarg_override_is_reported`: extend the existing test at `:121`.
- `test_http_error_after_resolution_carries_model`: 402 and 500 paths. Also `test_config_error_before_resolution_model_is_none`.
- `test_null_content_length_error_carries_model`: the `_parse_response` raise path at `:888+`.
- `test_stream_finish_reports_model`.

**Steps:**
- [ ] Add `model: str` (required, keyword) to `CompletionResult` after `generation_id`.
- [ ] Add `model: str | None = None` to `OpenRouterError.__init__`.
- [ ] Add `model: str` to `StreamFinish`.
- [ ] `_parse_response(raw, *, model: str)` sets `CompletionResult.model` and the model on any `OpenRouterError` it raises.
- [ ] In `complete()`, set `.model` on the `OpenRouterError`s built in the retry loop (`:336-375`) and in `_raise_for_http_error`.
- [ ] Emit `model=` in `complete_stream()`'s `StreamFinish` (`:768-774`) and on stream errors where an `OpenRouterError` is raised.
- [ ] Fix the 11 `CompletionResult(` constructions that a grep finds across `src/` and `tests/`. `src/findajob/scoring.py:236` passes `model=e.model or role_model("job_scorer")`, so a row never logs `""`.

**Commit message:** `feat(llm): the transport reports the model it sent (#1169)`. Body: every result, stream finish and post-resolution error now carries the `openrouter:<id>` the call used, so cost rows can log the model actually called rather than re-reading the role file.

#### Task 2: every `cost_log` writer logs the model the transport reports

**Files:**
- `src/findajob/llm/role_runner.py` (`:69`, `:103`)
- `src/findajob/find_contacts.py:184`
- `src/findajob/speculative/runner.py:200`
- `src/findajob/onboarding/voice_processor.py:138`
- `src/findajob/scoring.py:236`
- `src/findajob/triage/orchestrator.py` (`:159`, `:600`)
- `scripts/rescore_all.py` (`:31`, `:188`)
- `src/findajob/onboarding/interview_runner.py:205-211` (add `"model": result.model` to the usage dict)
- `src/findajob/web/routes/onboarding_interview.py` (`:67`, `:304`, `:431`: use `usage["model"]` and `finish_chunk["model"]`)
- `src/findajob/discoverer/runner.py` (`:178` header → `result.model`; `:195` → `result.model`)
- Comment rewording: `src/findajob/speculative/runner.py:35`, `:90` and `src/findajob/discoverer/runner.py:157` say "this role's model", not an id.

**Tests first (new `tests/test_cost_log_model_is_called_model.py`):**
- `test_run_role_logs_model_even_if_role_file_changes_mid_call`: the fake `urlopen` rewrites the tmp role file's `model:` before it returns. The `cost_log` row equals the id in the captured payload, not the new frontmatter.
- `test_run_role_failure_row_logs_error_model`: the billed failure path at `role_runner.py:63-79`.
- `test_triage_row_logs_completion_model` (score path, via `score_job` with fake transport) and `test_triage_prefilter_row_logs_resolved_model` (`completion is None` → resolved at log time).
- `test_onboarding_interview_logs_streamed_model`: route test through the stream route with a fake `complete_stream` yielding `StreamFinish(model=…)`. Assert the `cost_log.model`, and assert `onboarding_interview` has no `_INTERVIEWER_MODEL` attribute.
- `test_discoverer_header_uses_called_model`: extend `tests/discoverer/`. The JSON `model` equals `result.model`.

**Steps:**
- [ ] Replace each `role_model(role)` at a log site with `result.model` (success) or `e.model or role_model(role)` (billed failure).
- [ ] Delete `_INTERVIEWER_MODEL`, `SCORER_MODEL` and the run-scoped `scorer_model`. The triage and rescore zero-cost rows use `completion.model if completion else role_model("job_scorer")`.
- [ ] Update the `cost_tracking.py` module docstring (`:1-26`): the wrap pattern is `model=result.model`.

**Verification:** run the new file plus `tests/test_llm_openrouter.py`, `tests/test_role_runner*.py`, `tests/discoverer/`, `tests/test_web_onboarding_interview_routes.py`, `tests/test_onboarding_interview_stream_route.py`, `tests/test_triage_import_safety.py`, and the scoring and rescore test files (find them with `ls tests | grep -i -e scor -e rescore`).

**Commit message:** `fix(cost): log the model each call used, not a re-read of the role file (#1169)`. Body: names the three long-lived caches removed and the discoverer header fix.

#### Task 3: docs and CHANGELOG for PR (a0)

See Documentation Impact, rows marked (a0). **Commit message:** `docs: cost rows record the called model (#1169)`.

### PR (a): resolver, override file, settings page, live list

#### Task 4: the resolver and the override file

**Files:**
- new `src/findajob/llm/model_resolver.py`
- `src/findajob/cost_tracking.py` (`role_model` delegates; delete `_PRICING_PATH`, `_load_pricing`, `_MODELS`, `_DEFAULT`, `_rates`, `estimate_tokens`, `estimate_cost_usd`)
- `src/findajob/llm/openrouter.py` (`complete`/`complete_stream` use `resolve`; pin rule)
- `tests/conftest.py`: an autouse fixture so a developer's real `config/model_overrides.yaml` can never leak into tests. It monkeypatches the resolver's default `config_dir` lookup to a tmp dir holding the repo's roles, or simply points the overrides path at a missing file.
- `.gitignore`: add `config/model_overrides.yaml`
- new `tests/test_model_resolver.py`
- `tests/test_cost_tracking.py`: delete the `_rates` and pricing-row tests at `:56-96`. The fixture check in Task 5 replaces them.

**Tests first:**
- `resolve` returns the default when there is no file, the override when one is set, and the default again after clear (`overrides: {}`).
- `log_id` keeps the `openrouter:` form.
- Unknown-role keys, and keys for a role whose default is not `openrouter:`, are ignored with an event.
- A bad-shape value is ignored.
- An unparseable file falls back to defaults and emits `model_overrides_unreadable`.
- `roles_dir` given → overrides are read from `roles_dir.parent`.
- `write_overrides` is atomic: a fake `os.replace` failure leaves the old file intact. It never deletes the file, and a concurrent write under the lock loses neither change.
- Transport: `test_complete_sends_override_model`.
- Pin rule: `test_pin_dropped_for_non_matching_vendor` (no `provider` key, event emitted) and `test_pin_kept_for_matching_vendor`. (The "no `provider` key" assertion is superseded by D2, b34 and R11: the block is the deny alone, or absent for a `:free` id.)
- `role_model` returns `"unknown"` for a missing role, as before.
- A test that `.gitignore` lists `config/model_overrides.yaml` and that `.dockerignore`'s re-include lines do not name it (text checks, no git).

**Commit message:** `feat(models): one resolver: operator override, else role default (#1169)`.

#### Task 5: OpenRouter model-list client and fixture

**Files:** new `src/findajob/openrouter_models.py`, new `tests/fixtures/llm/openrouter_models_list.json`, new `tests/test_openrouter_models.py`.

**Fixture:** record once from the live endpoint, then trim to about 8 entries:
- every model a shipped role uses as its default;
- two alternatives (one Anthropic, one other vendor);
- one entry with unparseable pricing;
- one entry with image-only output.

Keep the real field shapes. Note the recording date in the test docstring.

**Tests first:**
- Parse the fixture: prices per M tokens equal float(per-token) × 1e6.
- Bad entries are dropped. A non-JSON body, an HTTP error, a timeout or an over-cap body → `None`.
- Cache: a success is cached for 1 hour and a failure for 60 seconds, using a fake monotonic clock. `fresh=True` bypasses the cache.
- No network: `urlopen` is monkeypatched in every test, and an autouse fixture resets the cache.
- `test_every_shipped_role_default_is_in_the_fixture` replaces `tests/test_cost_tracking.py:85-96`. When a role default changes, the fixture must be recorded again.

**Commit message:** `feat(models): read OpenRouter's live model list for validation and prices (#1169)`.

#### Task 6: `/settings/models/` page and save

**Files:**
- new `src/findajob/web/routes/settings_models.py`
- `src/findajob/web/routes/__init__.py` (include with `_guard + _htmx`)
- new `src/findajob/web/templates/settings/models.html` and `settings/_models_row.html`
- `src/findajob/web/templates/settings/_settings_nav.html` (add `("/settings/models/", "Models")`)
- `src/findajob/metrics/config_changes.py` (`_LEVERS["model_overrides"]` and `record_lever()`)
- new `tests/test_routes_settings_models.py`

The route passes `config_dir = request.app.state.base_root / "config"` to the resolver. The DB comes from `request.app.state.db_path` (`src/findajob/web/app.py:155`).

**Tests first (TestClient with the `client` fixture pattern from `tests/test_routes_settings_spend_ceiling.py:30-47`):**
- GET lists every choosable role with its default, current choice and fixture prices. The page includes the sub-nav with "Models" marked current.
- GET with the list unavailable shows "price unavailable" and the save control is disabled.
- POST save with a valid id writes the file, returns the row partial, and writes one `config_changes` row (`lever='model_overrides'`, `changed_by='settings_models'`, summary names the role and both ids).
- POST save with an id not in the list → no write, and the message says the id is not in OpenRouter's model list.
- POST save while the list is unavailable → refused, with a message.
- POST clear works while the list is unavailable, and writes `overrides: {}`.
- POST save equal to the default → stored as a clear.
- POST for an unknown role → 400 partial.
- POST without `HX-Request` → 403.
- Run `tests/test_web_htmx_guard.py`; it must pass unchanged.

**Commit message:** `feat(web): /settings/models/ chooses each role's model (#1169)`.

#### Task 7: four-way pin test (called = reported = priced = logged)

**Files:** new `tests/test_model_choice_consistency.py`. This task makes no `src` change unless the test finds a gap.

The test runs through real code paths: the real resolver, transport, `run_role`, `cost_projection`, settings route and `log_call`. Only `urlopen` is faked, once for chat completions and once for the models list.

**Setup:**
- A tmp base with `config/roles/resume_tailor.md` copied from the repo.
- The page's POST sets an override `resume_tailor → <fixture alternative>`.
- `findajob.paths.BASE` is monkeypatched to the tmp base, and the app is built with the same `base_root`.

**Assertions:**
- **Called:** `run_role("resume_tailor", …, conn=db)` sends a payload whose `model` equals the override.
- **Reported:** `role_model("resume_tailor") == "openrouter:" + override`.
- **Priced:**
  - `compute_projection(db).per_role` has `model == "openrouter:" + override` for `resume_tailor`;
  - the settings page GET shows that override with the fixture's price for it, not the default's price.
- **Logged:** the `cost_log` row has `model == "openrouter:" + override`.
- **Save race:** a second case saves a new override from inside the fake chat `urlopen`, before the call returns. The row logs the id that was sent, and the next `role_model()` returns the new one.
- **Pin:** a third case overrides a pinned role (`briefing_writer`, `src/findajob/prep/orchestrator.py:532`) to a non-Anthropic fixture id. The payload has no `provider` block. Superseded by R11: the payload is `provider: {"data_collection": "deny"}` only.

**Commit message:** `test(models): pin called = reported = priced = logged for an overridden role (#1169)`.

#### Task 8: docs and CHANGELOG for PR (a)

See Documentation Impact, rows marked (a). **Commit message:** `docs: choosing a role's model (#1169)`.

### PR (b): F25 and the remaining ids

#### Task 9: podcast format prompts move to `config/roles/podcast_formats/`

**Files:**
- new `config/roles/podcast_formats/{deep_dive,deep_dive_long,brief,qa_drill,critical_analysis}.md`: plain Markdown with no frontmatter, text moved verbatim from `src/findajob/interview/orchestrator.py:542-616`
- new `src/findajob/interview/podcast_formats.py`: `load_format_instructions(fmt, *, config_dir=None) -> str` raises `ValueError` for a name not in `PODCAST_FORMATS` or a missing file, and reads at call time
- `src/findajob/interview/orchestrator.py`: delete `FORMAT_INSTRUCTIONS`; `:698` uses the loader
- `src/findajob/web/routes/materials.py:664-667`: check against `PODCAST_FORMATS`
- `tests/test_podcast_scriptwriter_invariants.py:72-111`: read through the loader

A subdirectory is used because `role_model`, the settings page, `/config/`'s `config/roles/*.md` glob (`src/findajob/web/config_files.py:59`, `:79-91`, direct children only) and role-file tests all treat a direct `config/roles/*.md` file as a role. `.dockerignore`'s `!config/roles/` re-includes the subdirectory; confirm in CI's image build.

**Tests first:**
- The set of files in `config/roles/podcast_formats/` equals `set(PODCAST_FORMATS)`.
- The loader returns the moved text; the existing invariant assertions still pass.
- An unknown format raises.
- `POST /materials/{fp}/podcast/{fmt}` with an unknown format is still refused (existing materials route test).
- Choosable roles do not include any podcast-format file.

**Commit message:** `refactor(interview): podcast format prompts live in config/roles/podcast_formats/ (#1169)`.

#### Task 10: TTS model and rate from config; `model_pricing.yaml` holds direct models only

**Files:**
- `config/model_pricing.yaml`: rewrite to the shape below
- `src/findajob/llm/model_resolver.py`: add `direct_model(name, *, config_dir=None) -> DirectModel(provider, model, input_per_mtok, output_per_mtok)`, which raises when the entry is missing
- `src/findajob/llm/tts.py`: delete `DEFAULT_MODEL` (`:31`) and `_INPUT_PER_MTOK`/`_OUTPUT_PER_MTOK` (`:49-52`); `generate_audio`/`generate_podcast` take `model: str | None = None` and resolve `direct_model("podcast_tts")`; the cost at `:222` uses the entry's rates; the module docstring states the sanctioned exception
- `src/findajob/web/routes/settings_models.py` and template: read-only TTS row
- `tests/test_tts.py:16-18`, `:110`, `:239`, `:266`: use `direct_model(...)`

New shape of `config/model_pricing.yaml`:

```yaml
# Models findajob calls outside OpenRouter, with their per-token rates (USD per
# million tokens). OpenRouter models are priced from OpenRouter's live model
# list and have no row here.
direct_models:
  podcast_tts:
    provider: gemini
    model: gemini-3.1-flash-tts-preview
    input_per_mtok: 1.00
    output_per_mtok: 20.00
```

**Tests first:**
- `generate_audio` sends `models/<config model>:generateContent`, and the cost uses the config rates.
- A missing entry raises before any HTTP request.
- `cost_log.model` for TTS equals the id sent. It stays the bare Gemini id, as today (`src/findajob/llm/tts.py:315`).
- The page shows the TTS row with no form control.

**Commit message:** `refactor(tts): the TTS model and rate live in model_pricing.yaml (#1169)`.

#### Task 11: the smoke check uses a role's resolved model

**Files:** `src/findajob/onboarding/openrouter_smoke.py` (delete `SMOKE_MODEL` at `:24`; use `resolve("job_scorer").api_id`, the first role a scheduled run calls), plus the smoke tests (find them with `grep -rl verify_openrouter_key tests`).

**Tests first:**
- The payload model equals the resolver's `job_scorer` id, and an override changes it.
- The 401, 402 and 429 mapping at `:66-78` is unchanged.

**Commit message:** `refactor(onboarding): the key smoke check calls the scorer's model (#1169)`.

#### Task 12: guard tests and the prose audit

**Files:** new `tests/test_no_model_ids_in_src.py`.

The test scans `src/**/*.py`, `*.html` and `*.js`, excluding `static/vendor/`, for this regex:

```
(anthropic|openai|google|deepseek|perplexity|meta-llama|mistralai|x-ai|qwen)/[a-z0-9]|gemini-\d|claude-(opus|sonnet|haiku)-\d|sonar-[a-z]
```

It fails with the paths it finds. It also records the prose audit: a grep for string literals over ~5 lines in `src/`, with any hits beyond short prompt tails noted in the PR.

**Commit message:** `test: no model id in src/ (#1169)`.

#### Task 13: docs and CHANGELOG for PR (b)

See Documentation Impact, rows marked (b). **Commit message:** `docs: podcast formats, TTS rate and smoke model move to config (#1169)`.

## Documentation Impact

| Surface | PR | Change |
|---|---|---|
| `docs/architecture/models-and-paths.md` § Models per role (`:5-24`) | (a) | Retitle to "Shipped default model per role". Add § "How a role's model is resolved": the override file, then frontmatter; fresh read on every call; canonical id forms; the transport reports the model sent and cost rows log it; the pin rule; list validation and prices; what happens when the list is unavailable. Update the per-prep projection row (`:32`) to say it prices the resolved model. |
| `docs/architecture/models-and-paths.md` | (b) | TTS as the one direct (non-OpenRouter) model: model and rate in `config/model_pricing.yaml`, cost computed from Gemini's token counts. Podcast format files. |
| `docs/architecture/web-frontend.md:12` | (a) | Add `/settings/models/` to the occupants list: what it shows, validation, Clear, provenance row, HTMX-gated. |
| `docs/operations/config-reference.md` | (a) | New `## config/model_overrides.yaml` section: written by the page, gitignored, not in the image, survives restart and upgrade, travels in backups, restoring an older backup reverts to defaults. |
| `docs/operations/config-reference.md` | (b) | New `## config/model_pricing.yaml` section with the new shape. |
| `docs/operations/README.md:123-125` "Change a role's model" | (a) | Rewrite: use `/settings/models/`; no rebuild. |
| `docs/operations/README.md:119-121` | (a) | Note that the model is now set on the page, not in the role file. |
| `docs/architecture/data-ownership.md:12` | (a) | Add `config/model_overrides.yaml` to the operator-curated row: backup-critical yes; rebuildable yes (re-pick on the page). |
| `docs/architecture/data-ownership.md:12` | (b) | Keep `model_pricing.yaml` in the repo-baked row; its description becomes "direct-model rates". |
| `docs/operations/install-docker.md:136-142` | (b) | Seeded file list: no change if the file name is kept (Open decision 5); otherwise rename the entry. |
| `docs/architecture/file-map.md` | (a) | Add `model_resolver.py`, `openrouter_models.py`, `settings_models.py`, the models templates and the fixture. |
| `docs/architecture/file-map.md` | (b) | Add `podcast_formats.py` and the `config/roles/podcast_formats/` directory. Update the `tts.py` line (`:26`). |
| `AGENTS.md` § Cost Tracking Is Native | (a0) | Cost rows log `CompletionResult.model`, the model the transport sent, never a re-read of the role file. |
| `AGENTS.md` § Cost Tracking Is Native | (b) | Name the TTS sanctioned exception. |
| `AGENTS.md` § Pipeline Context | (a) | Per-role models are chosen on `/settings/models/`. |
| `SECURITY.md:45` | (a) | Add that the app makes one keyless GET to OpenRouter's public model list. |
| `ops/entrypoint.sh:19`, `Dockerfile:121` (comments) | (b) | Change only if the file name changes. |
| In-code docstrings | (a0), (a), (b) | `src/findajob/cost_tracking.py:1-26`, `src/findajob/llm/openrouter.py:1-21` and `:166-170`, `src/findajob/prep/cost_projection.py:3-6`, `src/findajob/llm/tts.py:1-13`. |
| `.gitignore` | (a) | Add `config/model_overrides.yaml`. |
| `.dockerignore` | none | Nothing to change (deny-by-default). Task 4 adds a test that keeps it that way. |
| `CHANGELOG.md` `[Unreleased]` | each PR | One entry per PR, each with the "No migration is required…" line. |
| `docs/getting-started/cost.md` | none | Figures were measured on the defaults. Re-measuring is out of scope (already noted under #1123). |
| Spec | none | There is no spec file for #1169. Issue Decision 2 calls for a design pass and an Opus review, and this plan is that design; its review notes are appended here. |

**Migration.** None is needed:
- The override file is created by the app inside the existing `config/` bind mount.
- Backup and restore already carry all of `config/` (`src/findajob/web/backup.py:41`, `src/findajob/web/restore.py:143`).
- `.dockerignore` keeps the file out of the image, so the entrypoint copy never overwrites it.
- There is no schema change: `config_changes` already has `lever`, `changed_by`, `change_summary` and `content_hash` (`src/findajob/metrics/config_changes.py:72`).
- There is no mount, compose or crontab change.

None of the three PRs gets the `migration-required` label. Each CHANGELOG entry ends with: "No migration is required: no schema, config, crontab, mount or compose change. Upgrade by bumping the image tag." PR (b)'s entry adds: "`config/model_pricing.yaml` is re-seeded by the entrypoint with its new shape."

## Verification gate (before each PR opens)

- [ ] The targeted pytest files for every task in the PR pass with `-n 2`. Ruff check, ruff format check and mypy are clean.
- [ ] `tests/test_web_htmx_guard.py` passes (PR (a)).
- [ ] PR (a): run the app locally against a tmp `JSP_BASE` with a test key.
  - Open `/settings/models/`. Set an override for one cheap role and run that role once (for example, one manual ingest score). The `cost_log` row shows the override.
  - Clear it. The next row shows the default.
  - Block network to `openrouter.ai`: the page shows "price unavailable", refuses Save and allows Clear.
- [ ] PR (a), on a test stack (no hostnames in the PR):
  - Set an override, then run `docker compose restart`. The override is still in effect.
  - Pull an image built from the PR branch and `up -d`. The override is still in effect.
  - Back up, restore, and check the override is still in effect.
  - Run `python -m findajob.web.verify_auth` after each `up -d`, as AGENTS.md requires.
- [ ] PR (b): the CI image build carries `config/roles/podcast_formats/`, and one on-demand Brief podcast on the test stack succeeds and logs the TTS cost.
- [ ] PR (b): `tests/test_no_model_ids_in_src.py` passes.

## Self-review checklist

**Coverage map, issue acceptance criterion → task:**

| Acceptance criterion | Tasks |
|---|---|
| Change from a settings page; survives restart and upgrade | 4, 6, gate |
| Clear returns the role to its default | 4, 6 |
| An unknown id cannot be saved, and the page says why | 5, 6 |
| Called = reported = estimated = logged, pinned for an overridden role | 1, 2, 4, 7 |
| No model id in `src/` | 2, 10, 11, 12 |
| No long prompt prose in `src/` | 9, 12 |
| Per-token rates in one place | 4 (OpenRouter rates gone), 10 |
| Route tests reach the page and the save; route classified for the HTMX guard | 6 |
| Docs and CHANGELOG | 3, 8, 13 |

**Coverage map, design question → section:**

| Design question | Where |
|---|---|
| 1 (called = priced = logged, caching) | Findings "Where a role's model is read"; Tasks 1, 2, 7 |
| 2 (TTS and smoke ids) | Tasks 10, 11; Open decisions 4, 5, 8 |
| 3 (TTS cost) | Open decision 4 |
| 4 (pricing source) | Design "Pricing"; Open decision 3 |
| 5 (list-fetch URL safety) | Design "Model list" |
| 6 (settings page) | Task 6 |
| 7 (migration) | Documentation Impact, "Migration" |
| 8 (F25 second half) | Tasks 2, 9 |
| 9 (PR split) | PR split |

**Placeholder scan:** no TBD or TODO. Three items are marked unverified:
- OpenRouter's exact refusal for a mismatched pin;
- the `top_provider.max_completion_tokens` key;
- `.dockerignore` re-including the subdirectory.

**Contract consistency:**
- `CompletionResult.model`, `StreamFinish.model`, `role_model()` and `cost_log.model` all use the `openrouter:<id>` form.
- The override file, the wire and the model list use bare ids.
- `ResolvedModel.log_id` is the only place the prefix is added. Task 1 adds the `.model` fields; Task 4 switches the transport to `resolve()`, after which the reported id is `resolve().log_id` (Task 1 builds it from the frontmatter). Callers do not change between the two tasks.
- TTS logs the bare Gemini id it sent, as today.

## Open decisions (for a human)

1. **An unreadable override file at call time.**
   - (a) Use the shipped defaults, emit `model_overrides_unreadable`, and show a page banner.
   - (b) Refuse every LLM call until the file is fixed.

   **Recommend (a).** Only the page writes the file, and it writes atomically, so this needs a shell edit. A default is a shipped, known model, and (b) would stop the scheduled daily run.
2. **A pinned role overridden to a model the pinned provider does not serve.**
   - (a) The transport drops the pin and emits `openrouter_pin_dropped`.
   - (b) The page refuses a non-Anthropic choice for pinned roles.
   - (c) Move the pin into a frontmatter key and resolve it with the model.

   **Recommend (a).** It keeps the choice open, and the pin only exists for Anthropic cache hits (`src/findajob/llm/openrouter.py:176-185`). (c) is the cleaner long-term shape but touches 11 sites (the 10 call sites plus the transport).
3. **Pricing source.**
   - (a) Retire `model_pricing.yaml`.
   - (b) Keep it as an offline fallback for OpenRouter models.
   - (c) Keep it only for non-OpenRouter models (TTS).

   **Recommend (c).** (b) prices from rows that have already drifted (see the drift table) and makes the page guess when the list is down. (a) leaves the TTS rate nowhere but code.
4. **TTS cost.**
   - (a) Route it through the transport's cost logging.
   - (b) Document it as the one sanctioned exception.

   Gemini TTS is not on OpenRouter's list, and Gemini's response carries tokens, not cost (`src/findajob/llm/tts.py:160-162`). So (a) can only mean the `log_call` with a computed cost that already happens (`:311-323`); the transport cannot carry it. **Recommend (b).** The rate moves to config, the docstring and `AGENTS.md` name the exception, and the call keeps the shared spend gate.
5. **Where the TTS model id and rate live.**
   - (a) Keep `config/model_pricing.yaml`, reshaped to a `direct_models:` section.
   - (b) A new `config/direct_models.yaml`.
   - (c) A role-like `config/roles/podcast_tts.md` with frontmatter only.

   **Recommend (a).** The entrypoint, `Dockerfile` and `.dockerignore` already handle that name. A rename leaves a stale copy in operator state, because the entrypoint never deletes (`ops/entrypoint.sh:84-85`). (c) would make a non-prompt file look like a role.
6. **Clear while the list is unavailable.**
   - (a) Allow it.
   - (b) Refuse it too.

   **Recommend (a).** The shipped default needs no validation, so allowing it guesses nothing.
7. **A save during a running prep.**
   - (a) Resolve per call: later steps use the new model and each logs what it called.
   - (b) Snapshot every role's model at Phase A start and pass it through.

   **Recommend (a).** It is simpler and matches the no-cache config loaders. The projection is an alert, not a gate.
8. **Smoke-check model.**
   - (a) The resolver's `job_scorer` model.
   - (b) `GET /api/v1/auth/key`, which needs no model.

   **Recommend (a).** (b) is unverified as a way to tell a key with no credit (402) from a valid one, and today's check gives that its own message (`src/findajob/onboarding/openrouter_smoke.py:71-76`).
9. **Role `max_tokens` above a model's max completion.**
   - (a) A warning on the page.
   - (b) Refuse the save.

   **Recommend (a).** The field may be missing for some models.
10. **PR split.** Three PRs, (a0) → (a) → (b) (recommended), or two with (a0) folded into (a). See the PR split section.
11. **The override file in the raw `/config/` editor.**
    - (a) Leave it out.
    - (b) Add it, for repair.

    **Recommend (a).** A raw edit skips list validation. Clear on the page is the repair path.
12. **A per-call dollar estimate on the page.**
    - (a) Per-million-token prices only, in this issue.
    - (b) Also price × the role's 30-day median tokens, through a new `cost_rollups` helper.

    **Recommend (a).** For (b), the role→operation mapping is not 1:1: the scorer logs as `score` and `rescore`, and podcasts as `podcast_tts_<fmt>`. File it as a follow-up if wanted.
13. **Where the podcast format files go.**
    - (a) `config/roles/podcast_formats/<fmt>.md`.
    - (b) Flat `config/roles/podcast_format_<fmt>.md`, with every role enumerator skipping that prefix.

    **Recommend (a).** Direct-child globs already exclude subdirectories (`src/findajob/web/config_files.py:79-91`; `tests/test_cost_tracking.py:93` uses `glob("*.md")`).

### Critical files for implementation
- src/findajob/llm/openrouter.py
- src/findajob/cost_tracking.py
- src/findajob/llm/role_runner.py
- src/findajob/web/routes/onboarding_interview.py
- src/findajob/metrics/config_changes.py
- src/findajob/llm/tts.py

## Design review (Opus, 2026-11-29)

The one design review that issue Decision 2 requires. The amendments are applied after the open decisions are answered.

### Verdict
Ship with amendments. The core mechanism holds up: the transport reports the id it sent, and every cost_log writer logs that id. Five gaps need fixing before code: id validation, the single config source, the provenance hash, stream plumbing and test isolation.

### Findings

1. **Important. Router, alias and variant ids pass the list filter, so "the id sent" stops naming "the model that ran".** I fetched the live list read-only on 2026-11-29: 475 models.
   - `openrouter/free` is priced `0`, so it passes the plan's "≥ 0" rule. It routes to arbitrary free endpoints. Those may log prompts that carry the candidate profile and resume, so this is a privacy problem.
   - There are 19 `~vendor/…-latest` aliases with real prices, including `~anthropic/claude-{opus,sonnet,haiku,fable}-latest`. They are moving targets.
   - There are 96 `:batch` variants at half price. Whether they can be called through synchronous chat completions is unverified.
   - `openrouter/auto` and its siblings are priced `-1`, so the current rule already drops them.
   - The pin rule `api_id.startswith("anthropic/")` drops the pin for `~anthropic/…`, which silently loses cache hits.
   - **Amendment:** at save, accept only concrete `^[a-z0-9-]+/[a-z0-9._-]+$` ids. Reject a leading `~`, the `openrouter/` vendor and any `:suffix`, or decide `:free`/`:batch` explicitly as an Open decision. Use the same parse for the pin's vendor test. (Decided as N1; one-click sign-in and an opt-in free mode are #1355.) Optionally record the response's `model` field in an event when it differs from the id sent.

2. **Important. "The role" has two sources of truth after the change.**
   - The transport reads the role file (system prompt, `max_tokens`, `temperature`) from import-time `_DEFAULT_ROLES_DIR = Path(BASE)/…` (`src/findajob/llm/openrouter.py:61`, `:247`, `:508`). `cost_tracking._ROLES_DIR` is also import-time (`src/findajob/cost_tracking.py:38`).
   - The resolver would read `findajob.paths.BASE` at call time.
   - The settings route writes under `request.app.state.base_root`. That defaults to `JSP_BASE` or `/app` (`src/findajob/web/app.py:156`), while `BASE` falls back to the repo when `JSP_BASE` is unset (`src/findajob/paths.py:49-51`). Docker sets `JSP_BASE=/app` (`Dockerfile:137`), so production agrees; local runs and tests do not.
   - Task 7 monkeypatches `findajob.paths.BASE`. That moves the resolver but not the transport's role-file read. The test passes only because the copied role file is identical, so it cannot catch this split.
   - **Amendment:** `complete()` and `complete_stream()` get one call-time `config_dir` (from `roles_dir.parent` when given, else the resolver's default) and read both the role file and the override from it. Delete the import-time role-dir constants. State that the page writes to the same directory the resolver reads, and assert it in Task 7.

3. **Important. `record_lever()` must store `content_hash`, or the daily drift scan writes a second provenance row attributed to the wrong source.**
   - `detect_and_record()` records any lever whose latest row hash differs (`src/findajob/metrics/config_changes.py:61-67`, `_latest_hash` at `:45-50`).
   - Triage runs it daily as `changed_by="manual"`, "pre-triage drift scan" (`src/findajob/triage/orchestrator.py:277`).
   - The only precedent for a focused writer, `filter_proposals.py:199` and `:274`, inserts no hash. Copying it would make every page save produce a follow-up "manual" row.
   - **Amendment:** `record_lever` hashes the file just written and inserts it. Add a test that a page save followed by `detect_and_record()` adds no row.

4. **Important. Test isolation is left as an "or" between two fixtures, and only one of them works.**
   - Option "points the overrides path at a missing file" closes the leak.
   - The alternative "monkeypatch the default `config_dir`" does not cover callers that pass the real repo roles dir. `tests/test_cost_tracking.py:92-95` passes `Path(BASE)/"config"/"roles"`, so the rule `config_dir = roles_dir.parent` would read the developer's real `config/model_overrides.yaml`.
   - Task 5's replacement test (`test_every_shipped_role_default_is_in_the_fixture`) must use `default_model()`, not `role_model()`.
   - **Amendment:** pick the override-path patch. Apply `roles_dir.parent` only when `roles_dir.name == "roles"`; otherwise use no overrides.

5. **Important. The streaming plumbing is under-specified, and the plan's test lists miss the files that will break.**
   - `complete_stream()` has no `model=` kwarg (`openrouter.py:436-448`), so "the `model=` kwarg … still wins" applies to `complete()` only.
   - Stream failures after resolution are yielded as `StreamError` dicts, not raised (`:629-649`, `:740-750`). "Stream errors where an OpenRouterError is raised" covers only the pre-resolution config errors. Say so.
   - `_record_turn_cost(conn, *, session_id, message, assistant_text, usage, generation_id)` never receives the finish chunk. It needs a `model` parameter at both call sites, the length branch (~`onboarding_interview.py:637`) and the success branch (~`:663`). Use `finish_chunk["model"]`, not `usage["model"]`.
   - A required `StreamFinish.model` breaks the hand-built finish dicts in `tests/test_onboarding_interview_stream_route.py` and `tests/test_onboarding_interview_stream_partial.py`. The second file is not in Task 1 or Task 2.
   - The `MagicMock` results in `tests/discoverer/test_runner.py:96` and `tests/test_scoring.py:180` would put a Mock into the JSON header and into `log_call`.
   - **Amendment:** list these files in Task 2's verification, along with `tests/test_llm_role_runner.py`. The plan's `tests/test_role_runner*.py` glob misses it.

6. **Minor (pre-existing, but this PR is the place to close it). A scorer call that writes no cost row at all.** `src/findajob/triage/null_score_retry.py:49` calls `score_job` and discards `_completion`, so the spend gate under-counts. Other pre-existing gaps of the same kind:
   - the discoverer's `OpenRouterError` path writes no row (`discoverer/runner.py:215+`);
   - `find_contacts`, `speculative` and `voice_processor` skip the row on empty text and on billed errors (`find_contacts.py:166-178`, `speculative/runner.py:186-194`, `voice_processor.py:118-129`);
   - the non-stream onboarding length path drops a billed turn (`interview_runner.py:202-203`).

   **Amendment:** add one `log_call` with `completion.model` in (a0), or file a follow-up. Do not claim "every writer" without one or the other.

7. **Minor. The projection under-prices an overridden role, and Task 7's "Priced" check is form, not substance.** `_role_median` joins on the exact `(operation, model)` (`src/findajob/prep/cost_projection.py:74-83`). A newly chosen model has no history, so that role contributes nothing. `prep_cost_projection_high` then goes quiet right after a switch to a pricier model. **Amendment:** at minimum add `n_roles_without_history_for_model` to the event and document it. Better: for a cold model, price the role's historical token medians at the live list's rates.

8. **Minor. A blocking fetch can stall the event loop.** uvicorn runs one process (`ops/entrypoint.sh:156`), and the precedent POST is `async def` (`settings_spend_ceiling.py:104`). A 10-second `fetch_models(fresh=True)` inside an async handler stalls `/healthz` and the onboarding SSE keepalives. **Amendment:** make the routes sync `def` (FastAPI's threadpool). Call `fetch_models` outside the `threading.Lock`, and take the lock only for the read-modify-write.

9. **Minor. A delisted override silently breaks the scheduled run.** A 400 or 404 maps to `kind="upstream"` (`openrouter.py:870-874`), which is in `RETRY_KINDS` (`:59`), so each job retries three times and then lands in `manual_review`. Only the page shows "not in list". **Amendment:** emit a `model_unavailable` event, plus an ntfy at most once per role per day.

10. **Minor. Per-call event spam.** `resolve()` reads the file on every call, so `model_override_ignored` and `model_overrides_unreadable` would fire on every scorer call (hundreds a day). Dedupe per process per file mtime.

11. **Minor.** `e.model or role_model(role)` hides bugs. A billed error (`cost_usd is not None`) happens only after resolution, so `e.model` is always set there. Use `e.model` and emit an event if it is `None`, rather than silently re-reading the file.

12. **Minor. Model names in prose that the plan does not list and the Task 12 regex will not catch:**
    - `openrouter.py:177-180` ("Opus 4.7")
    - `openrouter_smoke.py:21`
    - `voice_processor.py:12` and `:104` ("Opus 5.5")
    - `llm_parsing.py:23`
    - `background_tasks.py:42`
    - `web/templates/onboarding/index.html:86` ("Claude Sonnet 5.5"). This one is user-facing and goes stale after an override.

    The plan's comment citation `speculative/runner.py:35` is actually `:36`.

13. **Minor. Product warnings the page needs.**
    - The four Perplexity roles (`company_discoverer`, `company_researcher`, `fit_analyst`, `candidate_led_briefing`) depend on built-in web search. Overriding one to a non-search model quietly produces research with no sources.
    - The page's per-million-token prices omit `pricing.web_search` (Perplexity: 0.005 per request) and the long-context tier `pricing.overrides[min_prompt_tokens]` (88 models).

    Show a note for each.

14. **Minor. Docs and wording.**
    - The CHANGELOG line "no … config … change" contradicts PR (b)'s reshaped `model_pricing.yaml`. Reword to "no operator step".
    - Document in config-reference that rolling back to an image older than this feature silently ignores the overrides.
    - The atomic temp file must be created in `config/` with a `.tmp` suffix so backups skip a leftover (`src/findajob/web/backup.py:39`).

15. **Minor. Public-file hygiene.** No PII or topology found: I grepped for hosts, stack paths, names and employers. The plan does cite a private "brief" (lines 70, 573-585); reword those to cite the issue.

### Citations checked
- **Correct:**
  - `openrouter.py:247-256` and `:508-516`, and the frontmatter reads.
  - `model=` kwarg used only at `tests/test_llm_openrouter.py:139`.
  - The `role_model` log sites: `role_runner:69`, `:103`; `find_contacts:184`; `speculative:200`; `voice_processor:138`; `discoverer:195`; header at `:178`.
  - The caches: `onboarding_interview:67`, `:304`, `:431`; `rescore_all:31`, `:188`; `triage/orchestrator:159`, `:600`.
  - The `scoring.py:236-246` synthesized result.
  - 11 `CompletionResult(` constructions.
  - The pin sites (all 10 plus `openrouter.py:301-302`; `scripts/diag/cache_control_spike.py` also pins, which is fine).
- **Pricing:** no caller of `estimate_*` or `_rates` outside `tests/test_cost_tracking.py`. The spend gates sum `cost_log` and price nothing (`spend_ceiling.py:144-164`). The cron estimates return "—". No other SQL reader of `cost_log.model` exists in `src/` or `scripts/`. So the live list cannot weaken a gate.
- **Backup, restore, image:**
  - Backup tars all of `config/` (`backup.py:41`).
  - Restore swaps `config/` wholesale (`restore.py:143`, `:322-340`), and `restore_lock` holds jobs off during the swap.
  - `.dockerignore` has `config/*` with re-includes, and `!config/roles/` re-includes subdirectories.
  - The entrypoint `cp -R` is at `:84-85`.
- **Web and TTS:** HTMX `_guard + _htmx` at `routes/__init__.py:46-76`. `require_htmx` passes safe methods. The guard inventory is at `:144-152`. `config_files.py:79-91` matches direct children only. TTS rates at `:49-52`, cost at `:222`, log at `:311-323`. Smoke callers at `onboarding.py:326` and `injector.py:486`. `network_analyst` has no caller.
- **Live list (fetched read-only):** `top_provider.max_completion_tokens` exists but can be `None`. The drift table is exact (0.26/0.38, 0.50/3.00, 2/8). Gemini TTS is absent from the list.
- **Wrong or incomplete:**
  - `speculative/runner.py:35` should be `:36`.
  - The plan's log-site list misses `null_score_retry.py:49` (no row at all).
  - The `tests/test_role_runner*.py` glob misses `test_llm_role_runner.py`.
- **Could not verify:** OpenRouter's response to a mismatched pin; whether `:batch` ids can be called synchronously; that the CI image build carries `config/roles/podcast_formats/` (the `.dockerignore` rules suggest it does).

### Open decisions
1. Agree (a). Stopping the daily run is worse. Dedupe the event (Finding 10).
2. Agree (a), provided the vendor test parses the id and alias ids are rejected (Finding 1). Keep (c) as the follow-up shape.
3. Agree (c). The drift table shows the hand-written rows are already wrong.
4. Agree (b). Gemini returns tokens, not cost, so the transport cannot carry it.
5. Agree (a). A rename leaves a stale copy, because the entrypoint never deletes.
6. Agree (a). Clear needs no validation.
7. Agree (a). Each row logs what it called, and the projection is only an alert.
8. Lean disagree: use the `job_scorer` shipped default (`default_model`), not the override. Key validity does not depend on the override, and a `max_tokens: 1` ping to a reasoning-model override can fail and wrongly report a bad key.
9. Agree (a). The field can be `None` (confirmed in the live list).
10. Agree with three PRs (see below).
11. Agree (a). A raw edit skips validation.
12. Agree (a). The operation names do not map one-to-one to roles.
13. Agree (a). Every role enumerator globs direct children only.

### PR split
Agree with three PRs (a0 → a → b). (a0) is mechanical plumbing that makes called = logged true without any behaviour change, and it should also take Finding 5's test churn and the missing `null_score_retry` row. (The other calls that write no row on some paths are #1353.)

## Decisions taken (2026-11-29)

These answer the open decisions and the review's new questions. Where they differ from the tasks above, they take precedence. Each PR applies the ones in its scope.

| # | Ruling | PR |
|---|---|---|
| D1 | An unreadable override file → use the shipped defaults, emit `model_overrides_unreadable` (once per process per file mtime), and show a page banner. | (a) |
| D2 | A pinned role overridden to another vendor → drop `only` and emit `openrouter_pin_dropped`. The payload then carries `provider: {"data_collection": "deny"}`, never no provider block, so a role that carries résumé and job data cannot route to a provider that trains on inputs. If no deny-compatible provider serves the model, the call fails visibly (N4). The vendor test parses the id (N1). The four-way pin test asserts the deny block. Sending deny on **every** call was considered and deferred to #1354: OpenRouter's public listings do not say which endpoints accept it (checked 2026-11-29), so it could not be checked for the shipped defaults. **Narrowed by b34 and R11 below:** the deny now goes on every overridden call, and a pinned role overridden to another vendor sends deny only (no deny for `:free`). | (a) |
| D3 | OpenRouter models are priced from the live list only. `config/model_pricing.yaml` keeps only direct (non-OpenRouter) models. | (a), (b) |
| D4 | TTS is documented as the one sanctioned exception to the transport. Its rate moves to config. | (b) |
| D5 | The TTS model and rate live in `config/model_pricing.yaml` under `direct_models:`. | (b) |
| D6 | Clear is allowed while the list is unavailable. | (a) |
| D7 | A save during a running prep takes effect on the next call. Each row logs what it called. | (a) |
| D8 | The smoke check calls `job_scorer`'s **shipped default** (`default_model`), not the override. | (b) |
| D9 | A role `max_tokens` above the model's max completion is a page warning, not a refusal. | (a) |
| D10 | Three PRs: (a0) → (a) → (b). | — |
| D11 | The override file is not in the raw `/config/` editor. | (a) |
| D12 | ~~The page shows per-million-token prices only. A per-call estimate is a follow-up.~~ **Reversed by the foreman, 2026-11-29:** cost per use is the main figure on the page; per-million-token prices sit under Details. | (a) |
| D13 | Podcast formats live in `config/roles/podcast_formats/<fmt>.md`. | (b) |
| N1 | A save accepts only a concrete `vendor/model` id, optionally with a `:free` suffix. It rejects `~…` aliases, the `openrouter/` vendor (routers such as `openrouter/free`) and every other `:suffix` (such as `:batch`), and the page says why: these do not name one fixed model. A `:free` id is allowed with a page warning that its host may log or train on the data sent, and that free models have daily limits (20 a minute; 50 a day below $10 of lifetime credit, 1,000 a day at or above it). The pin's vendor test uses the same parse. One-click sign-in and an opt-in free mode are #1355. | (a) |
| N2 | (a0) adds the missing `cost_log` row in `src/findajob/triage/null_score_retry.py:49`. The other calls that write no row on some paths go to #1353. | (a0) |
| N3 | For a model with no history, the prep projection prices the role's historical token medians at the live list's rates. When the list is unavailable, it falls back to recording `n_roles_without_history_for_model` in the event. | (a) |
| N4 | A call refused because the model is unavailable emits `model_unavailable` and sends at most one ntfy per role per day. | (a) |
| b34 | Supersedes D2's trigger. Every call whose model comes from an override sends `provider: {"data_collection": "deny"}`, pinned role or not, except an explicit `vendor/model:free` override, which goes without deny and carries the page's free-model warning. A pinned role overridden to its own vendor keeps `only` and gains deny; to another vendor it drops `only` and emits `openrouter_pin_dropped`. Calls on the shipped default are unchanged (deny on default calls is #1354). Found by the Task 4 review: unpinned roles got no deny when overridden. | (a) |
| R11 | D2 against b34, for the one case they cover differently (a pinned role overridden to a model of another vendor): b34 wins. The pin is dropped and `openrouter_pin_dropped` is emitted; the block is `provider: {"data_collection": "deny"}` and nothing else. An explicit `vendor/model:free` override sends no provider block at all. A pinned role overridden to its own vendor keeps `only` and gains the deny. Calls on the shipped default are unchanged: deny on defaults is #1354. Foreman ruling 2026-11-29. | (a) |
| b38 | Page wording: "shipped default(s)" becomes "default(s)" in the list-unavailable message and the unreadable-file banner. The not-an-id message (N1 `shape`, also a typed name that matches no option) becomes "We don't have a model by that name. Pick one from the list." | (a) |
| N5 | The page warns when a web-search research role is overridden to a model without built-in search. It notes that web-search and long-context surcharges are not in the shown price. | (a) |
| Q-B1..Q-B5 | Foreman rulings on PR (b), 2026-11-29. Q-B1: the discoverer and podcast prose moves into config with a golden test pinning the rendered text byte for byte. Q-B2: the minor review findings go to #1360. Q-B3: an in-app restore re-seeds the shipped config over `config/`. Q-B4: an unusable TTS entry reads "Podcasts aren't available right now." Q-B5: the key check gives two sentences, one for a privacy-settings refusal and one for an unavailable model. | (b) |

**Review amendments, all approved:** one call-time config directory shared by the transport's role-file read, the resolver and the page (review 2); `record_lever` stores `content_hash`, tested against a following `detect_and_record()` (3); tests always point the override path at a missing file, `roles_dir.parent` only when `roles_dir.name == "roles"`, and the fixture test uses `default_model()` (4); full stream plumbing and test-file lists (5); sync routes, with the list fetch outside the lock (8); deduped per-call events (10); billed errors log `e.model`, with an event when it is `None` (11); model names removed from prose and the onboarding template (12); CHANGELOG says "no operator step"; config-reference notes that rolling back to an older image ignores overrides; the atomic temp file is `config/*.tmp` (14).
