# Architecture

findajob is a single-container pipeline that turns raw job postings into
tailored application materials. Two scheduler-driven workflows do the work: a
nightly **triage** pass that ingests, deduplicates, and LLM-scores hundreds of
postings, and an on-demand **prep** pass that researches a company and drafts a
tailored resume, cover letter, briefing, and outreach messages for a single
role. SQLite sits between them as the only source of truth.

The whole system runs as one Docker image (`ghcr.io/brockamer/findajob`) with
**supercronic** (cron) and **uvicorn** (the web UI) as co-processes — no
external database, message broker, or object store. State is a single SQLite
file plus a tree of generated folders on a mounted volume, so the entire
deployment reduces to "pull the image, mount a volume, set a few API keys."
For setup, see [`operations/install-docker.md`](operations/install-docker.md).

If you're evaluating the design, the thing to notice is *where the determinism
lives*. LLM calls are expensive and non-deterministic, so they are fenced on
both sides: hard rejects happen in code **before** any model is called, every
scoring response is schema-validated **after**, and prompt context is injected
directly rather than retrieved through a vector store. Every state change flows
through a single web write-surface and is recorded in an append-only audit log.
The payoff is a system whose failures are diagnosable by reading — you can see
exactly what each stage received and produced — rather than by re-running a
black box.

For the whole loop on one page (find, prep, learn), with the code behind each step and the eval results, see [`architecture/find-prep-learn.md`](architecture/find-prep-learn.md).

## Scheduler

Schedules live in **`ops/scheduled-jobs.yaml`** (canonical, repo-tracked).
`scripts/render_crontab.py` renders that YAML to `/app/crontab` at entrypoint,
and **supercronic** runs the resulting cron file in the foreground of the
container. Per-job overrides (`FINDAJOB_<JOB>_SCHEDULE`,
`FINDAJOB_<JOB>_ENABLED`) are consumed by the crontab renderer. See
[`operations/install-docker.md`](operations/install-docker.md#multi-tenant-hosts-staggering-scheduled-jobs)
for the env-override surface.

## Overview

Two distinct workflows, both scheduler-driven:

| Workflow | Trigger | Duration | Output |
|---|---|---|---|
| **Daily Triage** | 00:00 daily (supercronic) | 30–60 min | 100–500 jobs scored and written to SQLite |
| **Prep** | User chooses Research it on a job (Phase A), then Write my application (Phase B) | 5–10 min | Briefing after Phase A; folder with resume, cover letter, briefing, outreach drafts after Phase B |

Everything between them is mediated by SQLite.

---

## Daily Triage Pipeline

```
┌─────────────────────────────────────────────────────────┐
│  triage.py (00:00 daily — supercronic)  │
└──────────────────────┬──────────────────────────────────┘
                       │
          ┌────────────▼─────────────────────────────────┐
          │  Source adapters — JobSourceAdapter registry  │
          │  (src/findajob/fetchers/adapters/)            │
          │    RapidAPI: jobs-api14 · -indeed · -bing     │
          │    ATS:      greenhouse · ashby · lever ·     │
          │              workday-cxs · gem                │
          │    Boards:   remote-ok · remotive ·           │
          │              we-work-remotely · himalayas ·   │
          │              jobicy · algora · hn             │
          │    Gmail IMAP (LinkedIn / Indeed alerts)      │
          │  active set ← config/active_sources.txt       │
          └────────────┬─────────────────────────────────┘
                       │
          ┌────────────▼────────────────┐
          │  clean_title() + clean_company() │
          │  SHA-256 fingerprint dedup  │
          └────────────┬────────────────┘
                       │
          ┌────────────▼────────────────────────────┐
          │  scorer_prefilter.py                    │
          │  Stage 1: title regex → score 1, skip   │
          │  Location: off-target state → score 2   │
          │  Stage 2: in-domain, no JD → score 5    │
          └────────────┬────────────────────────────┘
                       │  (jobs that pass every stage)
          ┌────────────▼────────────────┐
          │  OpenRouter wrapper         │
          │  Role: job_scorer           │
          │  Model: DeepSeek v3.2       │
          │  Profile injected directly  │
          │  Output: JSON + validation  │
          └────────────┬────────────────┘
                       │
          ┌────────────▼────────────────┐
          │  SQLite write (pipeline.db) │
          │  Audit log per transition   │
          └────────────┬────────────────┘
                       │
          ┌────────────▼────────────────┐
          │  Learning pass (#1337,#1391)│
          │  evidence; lowers if `on`   │
          └────────────┬────────────────┘
                       │
          ┌────────────▼────────────────┐
          │  Web UI                     │
          │  Next steps, All jobs,      │
          │  job pages, Learned         │
          └─────────────────────────────┘
```

Every source implements one `JobSourceAdapter` protocol
(`src/findajob/fetchers/adapters/base.py`); adding a feed is one new adapter
file plus one entry in `REGISTERED_ADAPTERS`. `triage.py` iterates the
registry — there are no per-source branches in the triage path. Which adapters
actually run on a given stack is gated by `config/active_sources.txt` and each
adapter's own `is_configured()` check, so an unconfigured source is skipped
rather than erroring.

A learning pass (`findajob.scoring_loop.recompute`, #1337, #1391) runs at the start and at the end of every triage run, and `FINDAJOB_LEARNED_ADJUSTMENT` selects what it does. It reads the
operator's reject reasons (through `reject_reasons.yaml`'s `scorer_scope`), the
jobs the operator advanced, their interview, offer and company-rejection
outcomes (`findajob.outcomes`, #1338; an outcome only re-weights the advance its
job already has) and the titles in the database, and works out a would-score and its evidence for each eligible job. It calls no LLM and has no cost row. A job is
eligible when it is in `scored` with `score_status='scored'`, `scored_by='llm'`,
not synthetic, not a duplicate, has a non-NULL `llm_relevance_score`, no audit
row moves it to a stage past `scored`, and the operator has not marked it "No, this one's fine". A job the operator has acted on keeps its
frozen evidence and its score.

| Mode | Triage start | Triage end |
|---|---|---|
| `shadow` (default; an empty value counts as `shadow`) | Puts any lowered score back at the AI's score | Puts any lowered score back, then writes `shadow_adjustment` and `shadow_evidence`. It never changes `relevance_score` otherwise |
| `on` | Applies | Applies: writes `relevance_score`, `shadow_adjustment` and `shadow_evidence` |
| `off` (an unknown value logs `learned_adjustment_invalid` and counts as `off`) | Restores | Restores |

Applying lowers `relevance_score` to the would-score and writes one `audit_log` row per change (`field_changed='relevance_score'`, `changed_by='scorer_loop'`). Restoring puts `relevance_score` back at `llm_relevance_score` with the same kind of row. Every write is one conditional `UPDATE` that misses when the job's stage, score or mark changed since the history was read, so the pass never overwrites an operator act. In `on` the pass also never writes a score ranked from inputs older than another connection's commit. It ranks with no lock, then opens `BEGIN IMMEDIATE`, reads its inputs again (the history without the clock, the reject-reason scopes, the target-role lines and the Tier 1 names from the profile: `scoring_loop.ranking_inputs`) and writes every change in that one transaction only if they equal the ones it ranked from. A commit that changes none of them, such as view state or a cost row, does not stop it. If they changed (an un-reject in the web app, say), it writes nothing, releases the lock and ranks again from the new inputs, up to three times; after that it logs `learned_recompute_stale` and leaves the scores to the next pass. The write lock is held for the re-read and the writes, not while the pass ranks. In `off` the pass reads neither the profile nor the scorer scopes, and in `shadow` it puts lowered scores back before it reads them, so a missing profile or a bad `scorer_scope` never blocks a restore. The pass writes neither `updated_at` nor `stage_updated`. Applying with the same history changes nothing, so a second run writes no score.

The web write paths that can raise a score re-run the pass at once when the web process's mode is `on` (un-reject, a reject-reason change, "No, this one's fine", the ingest un-reject and a reject-reasons settings save). They do nothing otherwise. A new reject can only lower more, so it waits for the next triage run. Other changes that can raise a score also wait for the next triage run: moving a similar job forward (research, apply) and an edit of `reject_reasons.yaml` or the profile through `/config/`. `python scripts/recompute_learned_scores.py` runs the same pass by hand (`--dry-run` writes nothing).

A would-score never takes a job below 6 when its company is a Tier 1 target: a name in the profile's `Target Companies / Organizations` section, matched on word boundaries (`findajob.profile.target_company_names`). The floor never raises a score. A profile with no such section has no floor. `LOOP_VERSION` is `outcome-v2`, so the first pass after an upgrade rewrites each eligible job's stored evidence once (shadow columns only).

The pass logs `shadow_pass_complete` (`eligible`, `would_lower`, `would_drop_below_7`, `written`, `mode`, `at`, `lowered`, `score_writes`, `moved_down`, `moved_up`, `loop_version`,
`corpus_size`, `outcome_records`, `duration_ms`) and `learned_recompute_complete` (`mode`, `at`, `restored`, `lowered`, `score_writes`, `ranked_lower`, `evidence`) when it finishes, `shadow_history_unavailable` when it cannot read
its history, `shadow_pass_failed` when it fails in triage (the pass rolls back and never stops the run), `learned_recompute_deferred` when a web re-rank waited for an in-app restore (logged once, after the restore), and `learned_recompute_failed` when a web hook fails (the hook never raises into the request). `at` is `start`, `end`, `web` or `command`.

Everything that treats `relevance_score` as the AI's opinion reads the base score instead (`findajob.score_basis`: `base_score`, `BASE_SCORE_SQL`). Filter proposals, the rejection analysis, the target-company mis-score check and `rescore_all.py --min-score` all use it, so a lowered score does not feed back into the loop. `feedback_log.relevance_score` stores the base score at the time of the rejection.

The read-only `/board/score-check/` page (opened from Learned) compares interview rates across score bands for decided applications, using `findajob.outcomes` (#1339). The same reader (`findajob.calibration`) also bands `llm_relevance_score` and the frozen would-score as measurement data for #1331 and the switch-on check; that data is never shown on a page.

The #1331 harness (`findajob.evals`) runs the scorer with and without the hint on made-up data and replays the learning code (with the Tier 1 floor) over both. The results are in `docs/evals.md`.

---

## Prep Workflow

The prep pipeline is **seven sequential LLM stages plus an outreach sidecar**,
orchestrated by `src/findajob/prep/orchestrator.py`. Each stage's output
becomes explicit input to the next — no vector embeddings, no RAG retrieval.
This makes failures diagnosable (you can literally read what context each
stage saw) and quality predictable. See [Key Design Decisions](#key-design-decisions)
for the rationale behind "direct injection, not RAG".

### Entry path

```
User chooses "Research it" on a job page, a Next steps card or the decide deck
          │
          ▼
POST /jobs/{fp}/research  (findajob.web.routes.jobs; the classic board calls the same
  gate from POST /board/jobs/{fp}/prep) → findajob.actions.request_prep
  idempotency guard: no-op if stage in (prep_in_progress, materials_drafted)
  concurrency cap: 3 preps in flight; past it the job waits in the prep queue and starts by itself
  stage → prep_in_progress; spawns scripts/prep_application.py --phase=a via Popen
          │
          ▼
scripts/prep_application.py (18-line entry-point shim, detached subprocess)
  → findajob.prep.orchestrator.main() → Phase A
  Loads JD from DB (never fetches the URL; a JD under 50 chars fails prep with `prep_jd_unavailable`)
  Loads profile.md + master_resume.md (direct injection, no RAG)
  Builds shared cached_prefix blocks for cross-stage Anthropic prompt caching
  Runs stages 1–3 and the merge, then stops: stage → briefing_ready
          │
          ▼
Operator reads the briefing on the job page /jobs/{fp}/ and clicks "Write my application"
POST /jobs/{fp}/write (or POST /board/jobs/{fp}/continue-prep) → scripts/prep_application.py --phase=b
  Runs stages 4–7 and the outreach sidecar: stage → materials_drafted
```

Research it runs Phase A only, and so does a Redo of a real job without drafts (the job page's
**Redo the research…**), which keeps the old research until the new one is saved. A Redo of a job
with drafts and `/reactivate-and-prep` (the job page's **Redo my drafts…** and **Bring back and
research**) run both phases in one subprocess (`--phase=all`, the CLI default).

### Sequential LLM stages

| # | Stage | Model | Consumes | Produces | Cache prefix |
|---|---|---|---|---|---|
| 1 | `company_researcher` | Perplexity sonar-reasoning-pro | company, title, JD | raw research notes | none (Perplexity) |
| 2 | `briefing_writer` | Claude Opus 5.5 | profile + master + JD + raw research | structured briefing ending with `## Overall Recommendation` | `shared_candidate_jd` |
| 3 | `fit_analyst` | Perplexity sonar-reasoning-pro | profile + master + JD + briefing | Fit Matrix + Probability Assessment (6+3 percent dimensions) | none |
| — | **Merge** | (deterministic) | briefing + fit_analysis | `briefing.md` — fit spliced **BEFORE** the Overall Recommendation so the doc reads detail → synthesis → verdict | — |
| 4 | `resume_tailor` | Claude Opus 5.5 | profile + master without marked sections + JD + merged briefing | `resume.md` (tailored); checked for copied marked text | `shared_candidate_jd` |
| 5 | `resume_change_reviewer` | Gemini Flash | master without marked sections + tailored resume + computed line diff + JD | `changes.md` — explanation of the computed diff; every quoted passage checked, unfound ones marked `[UNVERIFIED]` | none (cheap diff) |
| 6 | `cover_letter_writer` | Claude Opus 5.5 | profile + master without marked sections + JD + voice samples + marked sections + merged briefing + tailored resume | `cover.md`; checked by `findajob.prep.letter_voice` for sentence shapes the prompt bans, rewritten once naming the sentences, and any sentence left is recorded in a `.{cover stem}.voice.json` beside it for the job page | `shared_with_voice` |
| 7 | `recruiter_critic` | Claude Opus 5.5 | company + title + JD + tailored resume + cover (**not** profile/briefing/fit) | `critique.md` — skeptical outside read | `jd-only` |

"Marked sections" are master-resume sections marked "not for submitted resumes" (`findajob.prep.resume_markers`; convention in [`config-reference.md`](operations/config-reference.md#candidate_contextmaster_resumemd)). Phase A roles get the whole master. The change report is reliable for what its verified quotes show; it is not a complete list of changes. File names in the Produces column are shorthand; the real names (`{Prefix} Resume - {Company} - {Title} - {timestamp}.md` and so on) are in [`architecture/scripts.md`](architecture/scripts.md).

After stage 7, the outreach sidecar runs as a blocking subprocess:

```
Step 5: scripts/find_contacts.py (subprocess.run, check=True)
  → findajob.find_contacts entry → outreach_drafter role (Claude Opus 5.5)
  Reads LinkedIn connections.csv, finds known contacts at the company,
  drafts personalized outreach messages → `{Prefix} Outreach to {Contact} - ….txt`
```

### Retry / validation gates (inline)

- **Stage 2 retry** — `briefing_writer` output is checked for `## Overall Recommendation`. If missing, the stage runs once more with the same prompt before continuing. Emits `briefing_missing_recommendation` (#636 family).
- **Stage 3 retry** — `fit_analyst` output passes through `_fit_analysis_is_complete()`, which requires a `Fit Matrix` section, exactly one `## 🎯 Probability Assessment` heading, and at least one `:NN%` percent-score on each side of that heading. Retry once on failure. Mirrors the briefing retry. Emits `fit_analyst_retry`. Perplexity `sonar-reasoning-pro` intermittently returns `content=null` — the retry handles that gracefully.
- **Step 7 validation** — after retries, if the merged briefing still lacks an Overall Recommendation, prep fails cleanly with stage rolled back to `scored` rather than shipping a malformed briefing. A reused cold-outreach briefing is the exception: its approved text cannot change on a retry, so a missing recommendation does not fail prep (missing fit scores still do). A recommendation under a slightly different heading counts; with none, the job's copy ends with "No recommendation" (`prep.briefing.split_recommendation`) and `speculative_briefing_no_recommendation` is logged (#1582).

### Per-stage model selection rationale

The full per-role model table lives in [`docs/architecture/models-and-paths.md`](architecture/models-and-paths.md).
The judgment behind each pick:

- **Opus 5.5 for high-voice creative outputs** (`briefing_writer`, `resume_tailor`, `cover_letter_writer`, `recruiter_critic`, `outreach_drafter`) — these stages own the voice; Opus produces materials that read like they were written by someone who actually researched the company.
- **Perplexity sonar-reasoning-pro for web-research roles** (`company_researcher`, `fit_analyst`) — built-in web grounding with citations, lower cost than running a coding-model + tool-call loop.
- **Gemini Flash for simple diffs** (`resume_change_reviewer`) — code computes the diff and checks every quote, so the model only explains and groups the changes; spending Opus tokens on this is wasteful.
- **DeepSeek v3.2 for high-volume scoring** (`job_scorer`, separate triage pipeline) — 100–500 calls per daily triage; cost-sensitive; DeepSeek's structured-output reliability is sufficient at scoring depth.

### Speculative cold-outreach branch

For synthetic rows (cold-outreach via `/ingest/speculative/`), Stages 1–2 are
**skipped**. The deep-research briefing produced by `candidate_led_briefing` at
ingest time and approved by the operator on the review page is reused directly
(#320). Before falling back, prep brings the folder back from
`companies/.stale/` or rebuilds `briefing.md` from the stored research. If the
speculative briefing.md is still missing or empty, the orchestrator
falls back to the regular Stages 1–2 flow. The `<<SPECULATIVE_MODE>>` marker
is prepended to the cover-letter prompt so the role-prompt branches into
cold-outreach voice.

### Pandoc + storage

```
Phase A: pandoc converts the briefing .md → .docx
         DB updated: stage = briefing_ready; fit_score + probability_score persisted
         ntfy notification sent
Phase B: pandoc converts the resume and cover letter .md → .docx
         DB updated: stage = materials_drafted
         ntfy notification sent
Materials viewer reflects new folder immediately (no sync required)
```

Word files are made without images or raw formatting from the generated text
in two steps (`src/findajob/prep/docx_render.py`, `text_only.lua`): an image
appears as its caption text.

### Failure handling

`scripts/watchdog.py` (runs every 10 min): a prep run whose process has ended
without a result (a container restart, an out-of-memory kill) is returned in the
next pass. Each run holds a lock for its whole life, so a lock that can be taken
proves the end (an interview-prep run holds one too; only its task is failed); a live run is never reset (#1586,
[board-lifecycle](architecture/board-lifecycle.md)).
The watchdog also reaps any prep run older than 60 min.
It stops the run's process whatever the job's stage, except a live `--phase=all`
run in its Phase B, which is left running until a 120-minute cap. A stuck Phase A
prep returns to `scored` so the operator can re-flag; a stuck Phase B prep
returns to `briefing_ready` and keeps its briefing.
A job left at `prep_in_progress` for longer than that with no running prep task
(a worker that died before it recorded its run, a failed folder move, a reset that
did not land) is returned too: to `briefing_ready` when its folder holds a
briefing, otherwise to `scored` (#1424).

The same watchdog run also ends the briefing decision window: a job left at
`briefing_ready` for longer than `FINDAJOB_BRIEFING_READY_WINDOW_DAYS` (default
14; `0` turns this off) returns to `scored`. `prep_folder_path` is kept, so the
job page still shows the briefing, Write my application continues from it, and the
classic board's Flag for Prep moves the job straight
back to `briefing_ready` without running Phase A again
(`findajob.actions.resurface_briefing`, #1222).

If a pandoc subprocess fails in Phase A (non-zero exit), the orchestrator
immediately rolls stage back to `scored`, writes a `.failed_subprocess`
sentinel into the prep folder (cmd / returncode / stderr tail) and emits
`prep_subprocess_failed` — no waiting for the 60-min watchdog (#495). Only
Phase A rolls back to `scored`: a Phase B failure (a pandoc or `find_contacts`
subprocess, or a spend-ceiling breach) resets to `briefing_ready` and keeps the
briefing, so Phase B can be retried without paying for Phase A again.

If `profile.md` or `master_resume.md` are missing, Phase A aborts before any
LLM call, rolls stage back to `scored`, and notifies via ntfy.

### Post-apply: interview prep

Distinct from the prep pipeline above, an interview-prep generator fires on the
`applied → interview` transition (`scripts/interview_prep.py`): it produces
interview notes, a
study guide and an Anki flashcard deck for the role, plus a two-speaker audio
podcast when `GEMINI_API_KEY` is set. A job applied to without company research
starts nothing there; it is researched first, on its own click
([board-lifecycle](architecture/board-lifecycle.md#interview-prep-on-a-job-without-research-1585)). Re-running it (e.g. after a recruiter shares panel details) is a button
on the materials page. These long-running generators, along with prep and
speculative research, are tracked in the `background_tasks` table so the UI can
show progress and a watchdog can reap stalled runs.

---

## Data Model

SQLite is the single source of truth. The schema is defined by the numbered
migrations in **`src/findajob/migrations/`**, applied in order at startup —
that directory, not this document, is the canonical, column-level reference.
The tables below are summarized for orientation; consult the migrations for
exact types, defaults, and `CHECK` constraints.

### Core tables

The four tables a contributor reads or queries most often:

**`jobs`** — one row per unique job posting; the spine of the whole system
```
id TEXT PRIMARY KEY              -- UUID, or "manual-{hex}" for hand-added rows
fingerprint TEXT UNIQUE          -- SHA-256[:16] of normalized title+company+location (Tier-1 dedup)
loose_fingerprint TEXT           -- title+company only (Tier-2 cross-source dedup)
source TEXT                      -- adapter id: jobs-api14 | greenhouse | ashby | gmail_linkedin | web_speculative | ...
title / company / location TEXT
url TEXT
raw_jd_text TEXT                 -- full JD captured at ingest (prep reads this, never re-fetches)
jd_clean_md TEXT                 -- the tidied Markdown copy of raw_jd_text, made once when the posting is first opened; NULL until then (#1512)
jd_clean_key TEXT                -- key of the text jd_clean_md was made from (FORMAT_VERSION + hash); a current key with NULL md = tried, not retried
remote_status TEXT               -- Remote | Hybrid | On-site | Unknown
relevance_score INTEGER          -- 1–10 from LLM scorer
llm_relevance_score INTEGER      -- the LLM's own score; NULL for prefilter and manual-review rows (#1337)
shadow_adjustment INTEGER        -- the trial's would-score delta, 0 when none (default 0); applied to relevance_score only when FINDAJOB_LEARNED_ADJUSTMENT=on (#1337, #1391)
shadow_evidence TEXT             -- the trial's evidence JSON; NULL until the pass writes it (#1337)
interview_likelihood INTEGER     -- 1–10 from LLM scorer
strengths_alignment TEXT
industry_sector TEXT
ai_notes TEXT                    -- LLM rationale
score_status TEXT                -- scored | manual_review
score_flag_reason TEXT
company_tier TEXT                -- target-company signal (tuning loop)
scored_by TEXT                   -- scorer provenance: llm | prefilter_* | operator (score set by an operator act)
stage TEXT                       -- lifecycle; full enum in `0017_rebuild_jobs.sql`'s CHECK:
                                 --   discovered → enriched → scored / manual_review →
                                 --   prep_in_progress → briefing_ready → materials_drafted →
                                 --   applied → response_received → interview → offer, plus
                                 --   waitlisted / rejected / not_selected / withdrawn[_fallback]
status TEXT                      -- coarse legacy status (active | applied | rejected | ...)
apply_flag INTEGER               -- 0/1, mirrors Dashboard STATUS
reject_reason TEXT
comp_estimate TEXT
known_contacts TEXT
user_notes TEXT                  -- free text from the board Notes column
fit_score / probability_score REAL  -- 0–100% averages from fit_analyst
prep_folder_path TEXT            -- absolute path to the companies/ subfolder
synthetic INTEGER                -- 1 for speculative cold-outreach rows
speculative_briefing_folder TEXT -- reused briefing for synthetic rows
dupe_of TEXT
archived_at TEXT                 -- NULL unless the job is archived; an ISO-8601 UTC time (#1465)
archive_batch TEXT               -- id shared by every job of one sweep or closed-postings batch; else NULL
stage_updated / created_at / updated_at TEXT
```

**`audit_log`** — append-only record of every field change
```
id INTEGER PRIMARY KEY AUTOINCREMENT
job_id TEXT
field_changed TEXT
old_value TEXT
new_value TEXT
changed_at TEXT DEFAULT (datetime('now'))
changed_by TEXT DEFAULT 'system' -- 'user' | 'outreach_button' | 'gmail_rejection_detector' | 'scorer_loop' | ...
                                    -- 'scorer_loop' rows: relevance_score (lowered or put back by the learning trial);
                                    -- 'No, this one's fine' writes two 'user' rows: relevance_score and
                                    -- field_changed='learned_adjustment' ('lowered' -> 'kept') (#1391)
```

**`cost_log`** — one row per LLM call; the authoritative spend ledger
```
id INTEGER PRIMARY KEY AUTOINCREMENT
job_id TEXT                      -- nullable (some calls aren't job-scoped)
operation TEXT                   -- role name, e.g. job_scorer / briefing_writer
model TEXT
latency_ms INTEGER
success INTEGER
error_message TEXT
input_tokens / output_tokens INTEGER
cost_usd REAL                    -- from OpenRouter's response.usage.cost — no heuristic
logged_at TEXT DEFAULT (datetime('now'))
```

**`feedback_log`** — rejection history that feeds filter proposals and the learning loop; `relevance_score` holds the base score (the AI's own), not a lowered one (#1391)
```
id INTEGER PRIMARY KEY AUTOINCREMENT
job_id TEXT
title / company TEXT
relevance_score INTEGER
reject_reason TEXT
jd_excerpt TEXT
created_at TEXT DEFAULT (datetime('now'))
```

> Only *user* rejections write here; company rejections (`not_selected`) and
> waitlist/fallback transitions deliberately do not, so they never contaminate
> the scorer's feedback loop.

### Supporting tables

| Table | Purpose |
|---|---|
| `notifications` | In-app + ntfy notification log — kind, priority, delivery status, read state |
| `background_tasks` | Tracks detached generators (`prep`, `prep_phase_b`, `interview_prep`, `speculative_research`, `podcast`, `study_guide`, `flashcards`) — pid, status, timing |
| `speculative_requests` | Cold-outreach research requests and their async lifecycle (`researching → ready_for_review → approved`) |
| `rejection_suggestions` | Gmail-detected rejection emails awaiting operator confirmation |
| `linkedin_company_waits` | LinkedIn alerts from Gmail with no company yet; triage asks again each run and gives up after 3 answers or 45 days (#1529) |
| `title_rule_checks` | One row per completed scorer check of a job a title rule hid: the rule, the score and the scorer's whole answer, read only by the rule audit (#1474) |
| `title_rule_decisions` | One row per user decision on a title rule (kept or removed); only checks after a rule's latest decision count (#1474) |
| `dead_boards` | One row per dead `config/feed_urls.txt` company board: when it died, the outcome of the new-address lookup, whether the operator was told, and a repaired line's new address until the health check sends its NOTE (#1473) |
| `notes_history` | Audit trail of edits to a job's `user_notes` |
| `view_prefs` | Per-board-tab persisted filter / column / sort state, and the All jobs list's row choices per chip (`tab='jobs'`) |
| `duplicate_groups` | Maps duplicate job ids to their canonical fingerprint |
| `onboarding_sessions` | First-run chat-interview state, captured profile blocks, cumulative cost (API keys live in `data/.env`, not here) |
| `config_changes` | Ledger of scorer-config edits; the filter-proposals audit log (`changed_by='auto_tuner'`) |
| `gmail_credential_links` | Single-use Gmail setup links: a hash of each token, its state, expiry and attempt counters (#1077) |
| `rapidapi_quota` | RapidAPI quota guard state per host and key: header readings, period counts, pause and warning marks (#1094) |
| `filter_proposals` | Rejection-mined Stage-1 prefilter regexes awaiting operator review at `/board/filter-proposals` — pattern, support and preview counts, status (`pending`, `applied`, `skipped`, `reverted`) |

---

## Key Design Decisions

| Decision | Why |
|---|---|
| SQLite as canonical store | The DB is ACID, queryable, and zero-config. No external dependencies for the core data model. |
| Direct profile injection (not RAG) | RAG chunking drops contact info, employer names, and dates. Profile is short enough to inject raw. |
| Deterministic prefilter before LLM | Hard rejects (wrong domain, title-deterministic) and out-of-area postings (a US state or country outside `config/target_locations.txt`, #1217) don't need LLM calls. Saves ~$0.10/day and speeds triage. |
| JSON output validation | `jsonschema` validates every LLM scoring response. Malformed output → manual_review, not a crash. |
| Web materials viewer (not Drive) | Prep folders are served locally via uvicorn/FastAPI — no cloud sync dependency. Markdown rendered inline; `.docx` offered as download. |
| Web POST handlers are the sole write surface | Every STATUS / REJECT_REASON transition is a `request_*` gate function in `findajob.actions`. The board handler (`findajob.web.routes.board_actions`), the materials handler where one exists and the job-page routes (`/jobs/{fp}/…`) call it and respond in the same request (the rejections review queue calls `handle_not_selected` directly) — no poll cycle, no mirror table, single source of truth in SQLite. |
| Learning loop is opt-in per instance, and never lowers a Tier 1 job below 6 | The scorer's prompt carries no rejection history: the hint it used to carry was dropped after the #1331 eval (#1391). A deterministic pass (`findajob.scoring_loop`, code, not prompt) works out what the score would be if the operator's reject reasons were applied. By default (`shadow`) it records that and changes no score. `FINDAJOB_LEARNED_ADJUSTMENT=on` applies it, so an upgrade alone changes no score. Every change is audited, a lowered job shows a plain tag with a one-tap "No, this one's fine", and `off` puts every lowered score back. A job whose company is in the profile's Target Companies section is never lowered below 6, because the scorer's own prompt promises the same floor. The user sees plain sentences about turned-down jobs, never score arithmetic. |
| `abbrev_title()` in folder names | Same-day preps for the same company would overwrite each other without title disambiguation. HHMMSS suffix prevents same-title same-day overwrites. |
| One instance per person (not tenancy inside one instance) | An instance holds one person's materials and one set of keys in its own `state/` directory. Running findajob for several people means one instance each (Decision 37(c) in [`roadmap.md`](roadmap.md)). Keeping each instance's keys separate is the operator's job; the code does not enforce it. Who controls what, and what leaves the host: [`operations/data-handling.md`](operations/data-handling.md). |

### Why these choices hang together

These decisions aren't independent — they reinforce one principle: **keep the
non-deterministic parts small, fenced, and observable.**

SQLite as the canonical store is what makes the single-container deployment
possible at all. With no external database to provision, "the system" is one
image and one volume, and every other component — the web write-surface, the
audit log, the cost ledger — is a table away rather than a network hop away.
That proximity is also why the write-surface can answer in the same request
instead of reconciling a mirror table later.

The fences around the LLM follow from the same instinct. A two-stage prefilter
in code means the model never sees the easy rejects, which saves money and
keeps the nightly run fast; JSON-schema validation means a malformed response
degrades to `manual_review` instead of crashing a several-hundred-job batch;
and direct context injection rather than RAG means a stage's input is something
a maintainer can read in full, not a similarity-ranked guess. Each fence trades
a little flexibility for a lot of diagnosability.

Finally, routing every state change through one web handler and recording it in
an append-only audit log means the question "why is this job in this state?"
always has an answer on disk. Combined with the local materials viewer — which
removes the last external dependency, cloud file sync — the whole system stays
inspectable end to end by one person reading a SQLite file and a folder tree.
Priorities are set by maintainer-run instances, and self-hosters get the same
code; for both, that inspectability *is* a feature.
