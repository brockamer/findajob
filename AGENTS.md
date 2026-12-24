# findajob — agent instructions

Read at session start by Claude Code (through `CLAUDE.md`'s import) and by other coding agents. Authoritative context for this codebase.
Personal identifiers (name, targets, API topic, form URLs) live in `CLAUDE.local.md` (gitignored).

This file holds the rules that apply to every change. Task-specific reference lives in the docs listed under [`## Key File Locations`](#key-file-locations) — read the one that matches the task before editing that area.

---

## Self-Governance — Check Before Every Command

Before writing any command, path, binary call, or file location:

- [ ] All binary paths come from `findajob.paths` — `PANDOC`, `BASE`. Never hardcode.
- [ ] For subprocess calls to other pipeline scripts, use `sys.executable` (never a hardcoded Python path).
- [ ] LLM calls go through `findajob.llm.openrouter.complete()`. Never re-introduce a subprocess transport.

**If uncertain about any value: say so. Do not guess.**

---

## Commands

CI (`.github/workflows/ci.yml`) runs these four; run them all before pushing.

- `uv sync --extra dev` — install findajob (editable) + dev deps. A plain `uv sync` removes the dev deps: they are the optional `dev` extra.
- `uv run ruff check src/ scripts/ tests/` and `uv run ruff format --check src/ scripts/ tests/`
- `uv run mypy src/findajob/`
- `uv run pytest tests/ -q -n 2` — the full suite in parallel (pytest-xdist, in the dev extra). CI runs the same suite with one process per core and each file kept in one process (`--dist loadfile`).

---

## PII and Domain-Neutrality

The repo is public. Tracked files must not contain personal identifiers (real names, emails, API keys) or content that locks the pipeline to one career field. The actual enforcement layer is `.git/hooks/pre-commit` — see `docs/operations/config-reference.md` for setup. The hook is not tracked; each clone installs its own and extends `PATTERNS` when new identifiers appear.

Two categories the hook can't fully catch — be deliberate about these:

- **Operator topology** — hostnames, deployment paths (`/opt/stacks/...`), backup destinations, consumer infra brand names (hypervisor / NAS / VPN mesh products), per-stack port numbers, the operator's domain. Setup docs use placeholders: `<deployment-host>`, `<operator-handle>`, `<operator-domain>`.
- **Field-locked content** — hardcoded company lists, single-field title patterns, industry vocabulary in role prompts. Belong in gitignored config (`config/target_companies.md`, `config/prefilter_rules.yaml`) or referenced from the candidate profile, not enumerated in tracked files. Role prompts stay candidate- and field-neutral; `tests/test_role_prompt_neutrality.py` catches known field terms and unfilled placeholders.

Plans, specs, and experiment notes for public features are committed under [`docs/superpowers/`](docs/superpowers/README.md) (#1188). They are public like every other tracked file, so every rule in this section applies to them. Anything about running a specific instance of findajob stays out of this repo — see [`## Project Board, Plans, Releases`](#project-board-plans-releases). Plan-content conventions are in [`docs/superpowers/README.md` § Plan structure](docs/superpowers/README.md#plan-structure).

If you find yourself wanting to put a real name, real employer, real city, or a tech-only example into a tracked file: move it to `CLAUDE.local.md` or a gitignored config and reference it instead.

---

## Pipeline Context

The pipeline is Docker-only: image `ghcr.io/brockamer/findajob`, supercronic + uvicorn co-process inside one container, paths under `/app/...` (override via `JSP_BASE`). Never hardcode `/home/...` or `/app/`. Per-role models are chosen on `/settings/models/` (written to `config/model_overrides.yaml`; the role file's `model:` is the default), resolved by `findajob.llm.model_resolver.resolve()` on every call. Per-role models, pipeline plumbing and container path shifts: [`docs/architecture/models-and-paths.md`](docs/architecture/models-and-paths.md). While free mode is on, a role's vetted free id wins over its Models-page override, and a free-mode pause (`FreeModelsPaused`) is never recorded as a failure.

When authoring scripts or tests:

- Tests must not depend on absolute paths — use tmpdirs or `BASE`-relative paths.

---

## Key File Locations

The full file map lives at [`docs/architecture/file-map.md`](docs/architecture/file-map.md). Update that file when files are added, renamed, or retired.

Reference docs — read the matching one before working in that area:

| Task touches… | Read |
|---|---|
| A role prompt, a model choice, a fetcher, `config/`, container paths | [`docs/architecture/models-and-paths.md`](docs/architecture/models-and-paths.md) |
| Backup, restore, or what state is safe to lose | [`docs/architecture/data-ownership.md`](docs/architecture/data-ownership.md) |
| Web routes, templates, `/settings/`, `/onboarding/`, board filters | [`docs/architecture/web-frontend.md`](docs/architecture/web-frontend.md) |
| A stage transition, a board action, prep launch or reset | [`docs/architecture/board-lifecycle.md`](docs/architecture/board-lifecycle.md) |
| A script in `scripts/` — args, outputs, manual runs | [`docs/architecture/scripts.md`](docs/architecture/scripts.md) |
| System design and data flow (human-oriented overview) | [`docs/architecture.md`](docs/architecture.md) |

### Web Frontend Architecture

Lives at `src/findajob/web/`, one file per URL group in `routes/`. Foundational decisions (design rationale lives in operator-private specs):
- Server-rendered HTML + HTMX (no SPA)
- One top bar in both layouts (`web/nav.py`) — Next steps `/next/`, All jobs `/jobs/`, Learned `/learned/`, and the Setup menu: `/ingest/`, `/config/`, `/settings/`, `/settings/archive-old/`, `/spending/`, `/tools/`, `/docs/`, `/about/`
- Tailwind (Play runtime) + `static/app.css` design tokens. Third-party browser code (htmx, Alpine.js, Tailwind) is vendored in `static/vendor/` at exact versions; never load a CDN script — add or update a file per `static/vendor/VERSIONS.md` (`tests/test_web_vendored_assets.py` checks the hashes)
- URL query params for UI state (not cookies/localStorage). The page URL is the only URL the address bar may hold (#1218): never put `hx-push-url` on a filter input.
- Alpine.js added only when ephemeral client state is needed

**Authorization model:** no per-user auth inside findajob — perimeter is the boundary. Default perimeter is VPN-only; internet-exposed instances add HTTP Basic Auth via `FINDAJOB_AUTH_USER` / `FINDAJOB_AUTH_PASS` (see `findajob.web.auth` and [`docs/operations/internet-exposure.md`](docs/operations/internet-exposure.md)). Independently of auth, every `POST`/`PUT`/`PATCH`/`DELETE` passes `findajob.web.middleware.CrossSiteRequestMiddleware`, which rejects requests a browser marks as cross-site (`Sec-Fetch-Site`, then `Origin` vs `Host`); it is always on and sits inside the auth gate. Inside that, `findajob.web.middleware.RestoreGateMiddleware` answers every request but `/healthz` with 503 while an in-app restore runs and bounds the restore upload. It refuses a restore upload unread unless the request is signed in (`scope["findajob.signed_in"]`) or carries a setup-token proof (`findajob.web.restore_proof`). The order is auth → cross-site → restore gate; keep it when touching `app.py` — `tests/test_web_cross_site.py` pins the first two. HTMX-only POST routes additionally carry `findajob.web.htmx_guard.require_htmx` (403 without `HX-Request`); **every new unsafe route must be classified** — gate it, or add it to `PLAIN_FORM_ROUTES` in `tests/test_web_htmx_guard.py` when a plain `<form>`, a `fetch` call, or a non-HTMX fallback reaches it. The inventory test fails either way until you do. One path is conditionally exempt from the auth gate: exactly `/gmail-link/<token>` (one `[A-Za-z0-9_-]{1,64}` segment, GET and POST), the Gmail setup link page. It passes only while `findajob.web.auth.pair_in_force` is true (a complete, readable pair) and answers a bare 503 otherwise; every other shape under `/gmail-link/` keeps the gate. While the pair is in force, a POST there is refused before its body is read (411 without a valid `Content-Length`, 413 above `LINK_MAX_BODY`, 415 unless urlencoded form data). Do not widen it.

---

## Critical Architecture Rules

### Web is the Write Surface
Every STATUS and REJECT_REASON transition runs through one shared `request_*`
gate function in `findajob.actions`. The board handler in
`findajob.web.routes.board_actions`, the materials handler where one exists and
the job-page route (`/jobs/{fp}/…`, plain form posts classified in
`PLAIN_FORM_ROUTES`) all call it and only map its `ActionResult` to a response.
SQLite is the single source of truth. Do not add new transition logic to
`watchdog.py` or to any out-of-band path, and copy no gate into a route — a new
action is the `request_*` gate function first (built on a `findajob.actions`
helper), then the web handlers. Confirming a rejection email, with or without
a different job picked, is one gate, `request_record_rejection_email`, called by
both the rejection-email page and the Next steps card. Accepting an offer is one gate, `request_accept_offer`; "accepted" is not a stage but an `offer_accepted` row in `audit_log` on a job at Offer. Removing a title rule, any title rule, whatever wrote it, goes through
`findajob.user_rules.request_remove_title_rule`, the one removal gate, from Learned, Next steps and the rules page. In the app, a rule's exceptions are added by one gate, `user_rules.request_narrow_title_rule`, and cleared by `user_rules.request_clear_title_rule_exceptions` (removing a rule drops them too). "No, this one's fine" on a job the learning trial ranked lower is `findajob.actions.request_keep_learned_score` (job page, `POST /jobs/{fingerprint}/score-fine`): the gate writes the score back and the operator mark, never a `feedback_log` row, and the web recompute hooks (`actions.recompute_learned_scores`) do nothing unless `FINDAJOB_LEARNED_ADJUSTMENT=on`. The one exception is Undo on a suggested rule, from the rules page or from Learned (both post to the `filter_proposals` revert route), which calls `filter_proposals.revert_proposal` because the proposal's status has to change with the rule.
Which transitions spawn generator subprocesses (prep, interview prep, speculative research) is in [`docs/architecture/board-lifecycle.md`](docs/architecture/board-lifecycle.md).

### Path Resolution
The `PANDOC` binary path comes from `findajob.paths` (`src/findajob/paths.py`), which reads `config/paths.env`.
`BASE` is derived from `__file__` — the repo can live anywhere.
Library code lives in `src/findajob/` (installed editable via `uv sync` — into the project venv for local dev, and into `/app/.venv` in the Docker image via a `uv sync --locked` builder stage — #126, #997). Entry point scripts in `scripts/` import via `from findajob.* import ...`. No `sys.path.insert` hacks.

### Source Adapters are Pluggable
Every RapidAPI-flavored job source implements `JobSourceAdapter`
(`src/findajob/fetchers/adapters/base.py`). Adding a new feed = one new
adapter file + one entry in `REGISTERED_ADAPTERS`. `triage.py` iterates
the registry; no per-source code paths in triage. Adapters share a canonical
`RAPIDAPI_KEY` env var (#414); the per-adapter env var `JOBS_API14_KEY`
remains valid as a fallback. Active adapters are selected via
`config/active_sources.txt` (default: `['jobs-api14']` if missing). The
`JobSourceAdapter` Protocol is source-agnostic
by design — direct fetchers (Workday CXS #248, Gem GraphQL #249) implement
the same contract. A company-board adapter also implements `BoardReporter` (Workday
does not yet): it reports the posting addresses each board listed, and only a complete
list can show that a posting is gone (#1485).
A RapidAPI adapter sends every request through `findajob.fetchers.rapidapi_quota.rapidapi_get` (#1094); `tests/test_rapidapi_gate_inventory.py` fails otherwise.

### Hard Rejects are Code
`scorer_prefilter.py` handles hard rejects deterministically before any LLM call.
Stage 1: title regex → score 1, no LLM. A rule's own `rule_exceptions` (#1537) cancel that rule only; `context_suppressors` cancel every rule. Location gate (#1217): a US state, country or
non-US region outside `config/target_locations.txt` → score 2, `location_mismatch`, no LLM. With no places listed the gate assumes the US, as the paid searches do, but only while the search country is known to be `us` (#1475).
Stage 2: in-domain + no JD → score 5/6, no LLM.
The location gate is a recognizer, not a matcher: it compares states and countries, never
cities, anything it cannot place passes to the scorer, and a target line it cannot read turns
it off. One exception (#1475): with no places listed, a short list of clear US cities (`_CLEAR_US_CITIES`)
lets a posting pass; it never rejects one, and it is not used when places are listed. Keep it that way — a wrong Stage-1 reject is never seen by the LLM or the operator.
Each triage run sends up to 5 Stage-1 title rejects (5 a UTC day on a free scorer) to the scorer through `findajob.title_rule_audit` (#1474); the check never changes a score, a stage or `feedback_log`, and a rule that keeps hiding good matches is shown to the user.
Never rely on LLM prompt instructions alone for boolean classification tasks.

### Cost Tracking Is Native
Every LLM call goes through `findajob.llm.openrouter.complete()`, which returns OpenRouter's `response.usage.cost` as `CompletionResult.cost_usd` (authoritative — no heuristic, no calibration, no multiplier); the caller writes it to `cost_log.cost_usd` through `findajob.cost_tracking.log_call`. UI surfaces (the Spending page at `/spending/`, the Next steps money cards, the Materials breakdown and the classic dashboard's burn-rate widget) sum directly from `cost_log` via `findajob.cost_rollups` helpers; the Applied cost cell sums `cost_log` in its own query. If a new surface needs cost data, add a helper to `cost_rollups.py` so the math stays in one place. The one sanctioned exception to the transport is podcast text-to-speech (`findajob.llm.tts`, Gemini called directly): it shares the spend gate and `log_call`, takes its model and rates from `config/model_pricing.yaml`, and computes cost from Gemini's token counts.

A `cost_log` row records the model the transport reports it sent: `CompletionResult.model` (or `StreamFinish.model` on a stream), and `OpenRouterError.model` on a billed failure. Never log a re-read of the role file, and never cache a role's model in a module constant, because the role file can change between the call and the log. `role_model()` is for a row where no call happened (a prefilter hit or an unbilled error, which logs an explicit zero) and for pre-call estimates. A billed error whose `model` is `None` breaks the transport's contract: `cost_tracking.billed_error_model()` emits `cost_log_model_missing` and falls back to the role file.

### Rejection-Driven Filter Proposals Are Human-Gated
`analyze_feedback._prefilter_candidates` mines rejection reasons into proposed Stage-1
prefilter regexes; `findajob.filter_proposals` surfaces them in a review queue at
`/board/filter-proposals` (weekly refresh via the notify-feedback cron). Generation never
queues a candidate whose regex matches the profile's own Target Role(s) section (its
`Not open to:` lines excluded): it skips it and logs `filter_proposal_skipped_target_role`
(`findajob.profile.target_role_text`, #1264). Machine-applied
rules live in `prefilter_rules.yaml` `hard_rejects.auto_added` (separate from operator
categories, so revert is surgical). Apply re-scores matching active jobs to 1 (no stage
change, NEVER writes `feedback_log`) so the change is visible immediately, and records
provenance in `config_changes` (`changed_by='auto_tuner'`; revert uses `'auto_tuner_revert'`).
An apply-time danger recompute on the FINAL (possibly operator-edited) pattern forces an
explicit confirm when the rule would hard-reject unactioned score-7+ jobs. The danger check and the mining read the job's base score (`findajob.score_basis`: the AI's own score, not one the learning trial lowered), and `feedback_log` stores the base score. Never auto-apply
without the operator click — Stage-1 hard rejects skip the LLM, so a bad rule silently kills
good jobs. Each refresh (`generate_proposals`) updates pending suggestions, retires ones that no longer qualify
(`status='retired'`), brings a skipped one back only when its pass count is higher than when it was skipped, and never
touches applied or reverted rows. A reason whose answer is company or just-this-posting never feeds a rule, even when
ticked; the answer is read as the scorer reads it (`config_loader.load_scorer_scopes`, so the shipped default counts),
and only a custom reason with no answer, or a ticked label that is not a listed reason, keeps feeding. A rule
re-scores only `scored` jobs, never one waiting in Check.

### Synthetic Jobs Convention (Speculative Cold-Outreach)

Some `jobs` rows are *synthetic* — produced by the speculative ingest path for cold-outreach. **Canonical signal:** `jobs.synthetic=1` + `source='web_speculative'` + `[SPEC] ` title prefix.

Two invariants worth restating because they bite if broken — synthetic rejections never feed the scoring loop (`feedback_log` skips them), and `prep_application.py` reuses the speculative briefing rather than running `company_researcher`. The rest is enforced in code (`findajob.speculative.approver`; `handle_rejection`, which reads `synthetic` from its own database row; `scoring._feedback_clusters`; `findajob.outcomes.job_outcomes`; `analyze_feedback`, which reads `feedback_log` INNER JOINed to non-synthetic jobs; role-prompt branching on `<<SPECULATIVE_MODE>>`). Full spec in operator-private notes.

### Migrations are Append-Only
A shipped file under `src/findajob/migrations/` is never edited; a CHECK, type or column change is a new numbered rebuild migration. Policy and recipe: [`src/findajob/migrations/README.md`](src/findajob/migrations/README.md).

### Abbreviation Clarifications
Internally-branded teams, programs, or org names with ambiguous abbreviations must be spelled out in role prompts; LLMs will misinterpret them otherwise. Installation-specific clarifications live in CLAUDE.local.md.

### Company Discovery is a Parallel Signal
`config/roles/company_discoverer.md` runs weekly via supercronic and after onboarding completion. It emits `candidate_context/discovered_companies.md` + `.json` (gitignored), which the Learned page shows (`findajob.web.discoveries`). The scorer does not read them and no code turns them into feed URLs. The static `## Target Companies / Organizations` section in profile.md is a strategic-preference signal, separate from the competency-fit signal the discoverer produces. Do not delete the static list to "consolidate"; they serve different purposes.

### JD at Prep Time
`prep_application.py` reads JD from the database and never fetches the URL at prep time. A non-synthetic job whose stored JD is under 50 characters, or is a fetch stand-in line such as `[ERROR fetching JD: …]` (`findajob.classification.is_fetch_placeholder`, #1551), fails prep with a `prep_jd_unavailable` event instead. Interview prep, the study guide, flashcards and podcast refuse on the same floor (`classification.posting_missing`) before any LLM call. Server-side JD fetches happen at triage only, through `findajob.fetchers.fetch_jd_http` (https, public hosts, redirects re-checked by `findajob.urlcheck`); never shell out to `curl` with a job field.

### company_match() Discipline
Two regression-prone rules every `company_match()` implementation must observe:

1. **Blank-string guard.** `connections.csv` may have blank-company rows. `'' in 'anything'` is True in Python — without the guard, every blank-company row false-matches. Required: `if not s or not c: return False`.
2. **Word-boundary matching, not substring containment** (#497). Use `re.search(rf"\b{re.escape(needle)}\b", haystack)` (bidirectional), not `needle in haystack`. Substring `in` matches "Apple" inside "GreenApple" and "AI" inside "AIRBUS"; word boundaries don't.

Ingest (`triage/contacts.py`) and prep (`find_contacts.py`) share the single canonical `company_match()` — ingest delegates to it (#963). Do not reintroduce a separate matcher in the triage path; a divergent copy is what let the substring bug survive there after #497 fixed prep. (The rejection detector's `_company_match()` is intentionally a different, fuzzy algorithm — leave it.)

### Title/Company Cleaning
API title and company fields contain appended metadata (location, salary, recency flags).
`clean_title()` and `clean_company()` must be applied at every ingest path before storing.

### Two-Tier Dedup
Ingest runs two tiers. **Tier 1** is the strict `fingerprint(title, company, location)` hash.
Between the tiers, a strict-fingerprint miss falls back to an exact URL match, so a posting whose URL is unchanged
is not re-ingested when its company, title or location text changes.
**Tier 2** is `loose_fingerprint(title, company)`, checked only when the incoming row OR any
existing same-(company, title) row has a coarse location (empty, country-only, or bare
"Remote"). This dedupes cross-source syndication (Greenhouse "US" vs LinkedIn "Barstow, TX")
while keeping genuinely distinct-city reqs (site managers in different cities) as separate
rows. All location comparisons route through `normalize_location()`, which strips
`(On-site)`/`(Remote)`/`(Hybrid)` suffixes and trailing country codes. Both `scripts/triage.py`
and `src/findajob/ingest.py` (the `/ingest/` web form) use the centralized helpers from
`findajob.cleaning` — do not reintroduce drifted local `_normalize`/`fingerprint` copies.
The built-in lists in `findajob.cleaning` (`ABBREVIATIONS`, `_COARSE_LOCATION_TOKENS`, `_LOC_TRAILING_COUNTRY_RE`) are frozen: changing one re-hashes every stored job. Per-instance additions go in `config/search_settings.yaml`, and `tests/test_cleaning_golden.py` pins the built-in hashes.

### LinkedIn JD Fetch
Direct curl to LinkedIn always returns auth wall. Always use RapidAPI `/v2/linkedin/get?id=`.
This applies to both `linkedin_jobsapi` and `gmail_linkedin` sources.

### LinkedIn Query Format
`jsearch_queries.txt`: 3-4 word natural phrases only. Keyword-heavy strings (5+ words)
return zero LinkedIn results. Validate each query manually before committing.

### Board Routes & Stage Lifecycle

The route table, every stage's folder and notification behavior, and the reject-reason vocabulary are in [`docs/architecture/board-lifecycle.md`](docs/architecture/board-lifecycle.md). The invariants that bite when broken:

- **Scorer feedback: operator rejections in `feedback_log`, outcomes only through `findajob.outcomes`.** `POST …/reject` → `stage=rejected`, writes `feedback_log`, moves the folder to `_rejected/`. Interview, offer and company rejection (`not_selected`) never write `feedback_log`. They reach the shadow loop only through `findajob.outcomes.job_outcomes`, which scales the weight of the job's existing advance and never adds a reject. `waitlisted`, `withdrawn_fallback` and synthetic rows feed neither.
- **The prep claim is atomic and first.** Every prep-launching gate function claims through `findajob.actions.claim_prep_slot` — one conditional `UPDATE` that enforces the 3-job concurrency cap — so folder ops and the subprocess launch run only for the winner (#957). A click past the cap waits in the prep queue (#1523), and a queued start claims through the same function. The claim also requires the stage the caller read and no running prep task for the job, and the folder-moving actions (Applied, Waitlist, Reject and the rest) write their stage under the same two conditions in one `UPDATE`, so the folder moves only for the caller whose write landed (#1413). Research and Redo refuse a job at or after applied (`APPLIED_ONWARD_STAGES`) before the claim, because the folder holds the sent materials.
- **Prep failures reset, never strand.** Phase A failure → `scored`; Phase B failure → `briefing_ready` (Phase A is not re-paid), except a Phase B run whose folder is missing or whose briefing is missing or empty (it stops before its first paid call, #1625), which returns to `scored` because no briefing is left to continue from. A failed research redo returns to the stage it started from with its old folder and path kept; the claim's `audit_log` row (`changed_by='research_redo'`) marks the run and holds that stage (#1584). The watchdog is the backstop for hangs > 60 min (#691, #956), and it returns a job left at `prep_in_progress` with no running prep task to `briefing_ready` when a briefing is on disk, otherwise to `scored` (#1424). It stops a reaped run whatever the job's stage, except a live `--phase=all` run in Phase B, which it leaves running until a 120-minute cap; a run whose task is not `running` never writes (#1413).
- **A briefing survives a reset.** A stale `briefing_ready` row returns to `scored` with `prep_folder_path` kept, and Flag for Prep resurfaces it through `findajob.actions.resurface_briefing` instead of re-running Phase A (#1222).

### Gmail Integration

Gmail ingestion uses IMAP + app password, configured per-stack at `/config/gmail/`. Transparency contract codified as executable assertions in `tests/test_transparency_invariants.py` — failures there mean the disclosure banner is lying.

A mailbox owner can enter their own app password through a **single-use setup link** (#1077): the operator creates it on `/config/gmail/` (or the onboarding Gmail step), the owner opens `/gmail-link/<token>` without signing in (`findajob.web.routes.gmail_link`). `findajob.gmail_credential_links` owns the `gmail_credential_links` table (migration 0021): only a SHA-256 hash of the token is stored, and every state change is one conditional `UPDATE`. `findajob.gmail_setup` holds the validation and the IMAP login test that the operator's card and the link page share; the link page saves through `gmail_setup.write_verified`, while `/config/gmail/save` writes the config directly. Keep the two in step. The link page refuses plain http (unless `FINDAJOB_GMAIL_LINK_ALLOW_HTTP`), answers one identical 404 for every unusable token, and never logs or renders the token, address or password; `findajob.web.log_redaction` keeps the token out of every logged path, and `findajob.web.instance_origin` builds the link's address (shared with Connect OpenRouter). An in-app restore cancels outstanding links.

The same IMAP integration also drives **rejection detection** (#362): every 30 minutes, `scripts/detect_rejections.py` scans Gmail against `config.rejection_sender_allowlist` (Greenhouse, Ashby, Lever, Workday-style ATS senders) and writes pending rows to `rejection_suggestions` for operator review at `/board/rejections-review/`. Cron entry `detect-rejections` in `ops/scheduled-jobs.yaml`. Operator confirms via the review-queue UI; never auto-flips. The #362 design notes are maintainer-private. Company-name aliases live in `config/company_aliases.yaml` (allowlisted in `/config/`; matcher hot-reloads on every cycle).

### Auth Gate Must Be Verified Post-Deploy

After every `docker compose up -d` on any stack, the basic-auth gate must be verified by running `python -m findajob.web.verify_auth` (image-baked) inside the running container. If the verifier exits non-zero, the stack is taken down until fixed. **No exceptions** — including hotfixes, rollbacks, and one-off restarts.

Exit codes: 2 = `FINDAJOB_AUTH_USER`/`FINDAJOB_AUTH_PASS` empty; 3 = anonymous request didn't get `401 + WWW-Authenticate: Basic`; 4 = authenticated request didn't get `200`; 5 = network failure.

A stack that intentionally has no app-level auth (e.g., behind an internal-mesh perimeter) will fail with exit 2 — that's the signal to either configure auth or document the explicit exception in CLAUDE.local.md.

---

## Implementation Guardrails

PR-vs-main flow, branching, commit conventions, and the `migration-required` label live in [`CONTRIBUTING.md`](CONTRIBUTING.md). Read it before any non-trivial change.

The one rule worth restating here because it bites often: **Same-PR docs rule.** When code touches a documented surface, update the docs in the same PR. Schema → CHANGELOG `### Migration required` entry; new env var → `src/findajob/env_settings.py` (a name missing there is not loaded from `data/.env`), [`docs/operations/config-reference.md`](docs/operations/config-reference.md) and `data/.env.example`; new state transition → [`docs/architecture/board-lifecycle.md`](docs/architecture/board-lifecycle.md); a changed area in any reference doc listed under [`## Key File Locations`](#key-file-locations) → that doc.

---

## Project Board, Plans, Releases

- **Project board** — GitHub Projects v2 at https://github.com/users/brockamer/projects/1 is the single source of truth. Not on the board = not on the roadmap. Conventions in [`docs/project-board.md`](docs/project-board.md) (also jared's config file — the machine-readable header block is parsed on every board operation). Use the `/jared file` skill instead of manual `gh` calls — issue creation requires both `gh issue create` AND `gh project item-add` (new issues do not auto-add).
- **Instance-specific work is tracked privately** — Work about running specific instances of findajob (the maintainer's own, or instances run for other people) and other maintainer-operational work is tracked in the maintainer's private tracker, not on this board. Public issues stay generic: no host names, instance names, people or business detail. When private work needs a product change, file a generic issue here; the link runs private → public only.
- **Plans, specs, experiments** — under `docs/superpowers/`; see [`## PII and Domain-Neutrality`](#pii-and-domain-neutrality) for what may go there. A plan without a **Documentation Impact** section is incomplete — push back rather than execute it.
- **Releases** — Docker image tagged from main; CHANGELOG.md is the release-notes source. PRs with schema / config / crontab / mount / compose changes get `migration-required` at PR-open time.

---

## Working Style

- No placeholders in commands.
- Preserve the scheduler-driven daily run in all changes.
- Working features first, polish later.
