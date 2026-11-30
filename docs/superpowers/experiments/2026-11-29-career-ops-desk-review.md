# Desk review: career-ops compared with findajob

- **Date:** 2026-11-29
- **Reviewed:** `career-ops-hq/career-ops`, MIT, commit `7c30a033beb25cfa63bcebc44991c6af21148cc0` (main, 2026-11-29).
- **Method:** desk read of code and docs only, from a shallow clone at that commit. Nothing was installed, run or built. findajob was read at `b26c7c1`. The findajob paragraph in section 1 and the Learning row in section 2 were refreshed on 2026-11-30 against `04c6b9a`, which includes #1391 (the reject-reason hint dropped from live scoring).

## 1. Verdict on the rejection loop

**Partially. career-ops records outcomes and rejection reasons and analyses them, but nothing feeds them into scoring or filtering automatically. They reach filters and targeting only when the user approves an edit and the agent makes it.**

- **Recording.** `outcome.mjs` / `modes/outcome.md` keep an append-only journal per application under `data/outcomes/`, including the employer's feedback, verbatim. The dashboard's discard-reason picker writes `DISCARD: <reason>` into the tracker notes (`dashboard/internal/ui/screens/pipeline.go:107-113`). Pre-filter skips go to `data/discard.log` (`modes/pipeline.md:86`).
- **Analysis, advisory only.** `analyze-patterns.mjs` reads the tracker and its reports. It counts recorded discard reasons (`:1242-1248`) and builds recommendations such as "Review location ... filters in portals.yml" (`:1724-1736`). `calibrate.mjs`, `interview-jd-terms.mjs` and `discard-analytics.mjs` are read-only reports. `modes/calibrate.md:27` says: "There is no auto-tuning anywhere in career-ops". `modes/outcome.md:15` puts "Scoring model changes" out of scope.
- **The human-gated path back.** `modes/patterns.md:241-256` (Step 4) offers to edit `portals.yml` filters, `modes/_profile.md` targeting, or a score threshold in `config/profile.yml`. The agent makes the edit only if the user agrees. Every evaluation reads `_profile.md` (`modes/_shared.md:22,30`; `batch/batch-prompt.md:50,67`), and the scanner reads `portals.yml`. Separately, `modes/retro.md` + `learn.mjs` turn the user's corrections into at most five proposed rules. Only the ids the user accepts are written to `_profile.md` / `_custom.md`, and headless runs refuse (`learn.mjs:1-15`).
- **Read back without scoring.** `modes/oferta.md:555-562` puts the user's own history with a company into each report, but says it "must NOT alter the 1-5 score".
- **findajob, for contrast.** An operator rejection writes `feedback_log` (`src/findajob/actions.py:129-137`), except for synthetic (speculative) jobs; `_feedback_clusters()` (`src/findajob/scoring.py:83`) also leaves out the housekeeping reasons Stale/Closed, Already Applied and Other. Since #1391 no live scorer call sends the reject-reason hint that `format_feedback_block()` builds from those rows; only the learning-loop eval and the filter-proposal page read it. The nightly learning trial reads the rejections and advances but is watch-only, so a rejection changes no score without your approval. Filter proposals mined from rejections (`analyze_feedback.py:220`, `filter_proposals.py:74,135`) are human-gated, like career-ops. Employer rejections found in email (`scripts/detect_rejections.py:292` → `rejections_review.py:187` → `handle_not_selected`, `actions.py:190`) deliberately do **not** write `feedback_log`. They reach the watch-only trial only through `findajob.outcomes`, and only when the rejection came after an interview or offer.

## 2. What each does

| | career-ops | findajob |
|---|---|---|
| Runtime / architecture | ~200 Node `.mjs` scripts plus Markdown "modes" that an AI coding CLI (Claude Code, Codex, OpenCode and others) executes. State is Markdown/TSV/YAML files. | Python package; supercronic + uvicorn in one container; SQLite is the single source of truth. |
| Interface | The AI CLI chat; Go TUI dashboard (`dashboard/`); alpha local web view (`web/`). | Server-rendered HTMX web app (board, materials, settings). |
| Ingestion | Zero-token `scan.mjs` over ATS APIs and parsers configured in `portals.yml`; a large employer-board index (`employers/boards/`); agent-run Playwright/WebSearch. | RapidAPI adapters, direct ATS fetchers, Gmail alerts, manual `/ingest/` form; two-tier dedup. |
| Scoring | LLM A–H evaluation blocks → 1–5 score (`modes/oferta.md`); optional regex pre-score gate (`prescore.mjs`); optional LLM re-rank (`rank-pipeline.mjs`). | Deterministic Stage-1/location prefilter, then a 1–10 LLM score via OpenRouter. |
| Materials | Tailored CV (HTML/LaTeX → PDF), cover letters, emails, application-form answers (never submitted). | Prep phases: briefing, resume, cover letter, interview prep. |
| Tracking | `data/applications.md` tracker, `status-log.tsv` ledger, outcome journals. | `jobs` stages, `audit_log`, board lifecycle. |
| Learning from outcomes | Advisory analytics; changes go through user-approved agent edits (section 1). | A watch-only learning trial that records what rejections, interviews and offers would change and alters no score; human-gated prefilter proposals. |
| Deployment | Local workspace; Docker image for the scripts only, with no AI CLI inside (`DOCKER.md`). Scheduling is left to the user's OS cron (`docs/AUTOMATION.md`). | Self-hosted Docker image with its own scheduler. |
| Licence | MIT | MIT |

## 3. Overlap

Both tools score postings with an LLM against a candidate profile and put a cheap deterministic gate before the LLM. Both generate tailored application materials, track stages through to an employer outcome, mine rejection reasons for filter changes the human approves, and treat job-posting text as untrusted input. Neither submits applications on the user's behalf.

## 4. What findajob could borrow (MIT, compatible with findajob's MIT; keep the notice for any copied code)

- **Score-vs-outcome calibration** (`calibrate.mjs`, `modes/calibrate.md`): per-score-band interview and offer rates. It leaves in-flight applications out and prints no rate below a sample floor. findajob has `cost_log` and stages, but no report of whether high scores convert.
- **A canonical discard-reason vocabulary** (`templates/discard-reasons.yml`) that sends unmatched reasons to `other`, so the vocabulary can grow from data. Compare findajob's `config/reject_reasons.yaml`.
- **Mining positive terms from interviews** (`interview-jd-terms.mjs`): words shared by postings that reached an interview but missing from the positive filter. This is the mirror image of findajob's negative-regex proposals.
- **Per-channel yield** (`analyze-patterns.mjs` `vendorAnalysis`, see `modes/patterns.md:57-80`): advance rate by ATS vendor, framed as channel yield only, never as a claim of bias.
- **An approval ledger** (`learn.mjs`): a backup of each file before an approved rule is written, and a JSONL ledger of every decision. Compare findajob's `config_changes`.

## 5. Worth a closer, hands-on look?

**Yes, a narrow one.** The two projects have reached the same human-gated design from opposite ends, and career-ops' calibration report is the piece findajob lacks. A hands-on look should check one thing: whether `calibrate.mjs`'s band verdicts (separating / flat / inverted) are stable and meaningful at the sample sizes one search produces, with a synthetic tracker as input. That decides whether to port it to `cost_rollups`-style SQL over findajob's `jobs` table. That query must join `audit_log`, not read `jobs` alone: `handle_not_selected()` overwrites `jobs.stage` with `not_selected`, so an earlier interview or offer survives only as an `audit_log` stage row.

## 6. Not verified by a desk read

- Behaviour that only the prompts instruct, such as patterns Step 4, retro, and "never alter the score", is followed by an LLM agent and not enforced by code. How faithfully agents follow it was not tested.
- No code was found that reads the `patterns` score threshold Step 4 writes to `config/profile.yml`; whether an agent honours it is unknown.
- The translated modes (`modes/<lang>/`), plugin bundles, the `web/` app and most of the `dashboard/` Go code were not read beyond the discard picker.
- Whether a fork or a later commit adds automatic tuning; this review covers the commit above only.
- One comparison cannot support a claim about *all* other job tools.
