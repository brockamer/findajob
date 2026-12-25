# Cost expectations

Before signing up, you should know — with reasonable confidence — what running findajob will cost you per month. **OpenRouter** bills you directly for LLM calls, and you run the container on a machine you already operate. There's no findajob bill, no middleman, no usage-based markup. You can cap the LLM spend at any dollar amount you choose.

Two optional services can bill you separately. RapidAPI (the LinkedIn, Indeed and Bing job search) has a free plan; only if you move to a paid plan (PRO, ULTRA or MEGA) does RapidAPI charge you, and the spend ceiling below does not count it ([`api-keys.md`](api-keys.md#rapidapi-optional)). A Gemini key for podcast audio is billed by Google; its spend is logged with the rest.

This page answers three questions:

1. [What does the LLM spend look like?](#llm-spend)
2. [How do I cap the LLM spend?](#capping-the-spend)
3. [What makes the LLM spend go up?](#what-drives-cost-up)

And a fourth, for the curious: [Where do these numbers come from?](#where-the-numbers-come-from)

---

## TL;DR

| Scenario | Monthly LLM spend |
|---|---|
| Triage-only (scores incoming jobs, no preps) | ~$9–21 |
| Light user — 1 prep per week | ~$13–25 |
| Active user — 3 preps per week | ~$21–33 |
| Power user — 1 prep per day + interview prep | ~$40–52 |
| Sprint mode — 3 preps per day + interview prep | ~$82–130 |

The figures come from [Monthly scenarios](#monthly-scenarios) below.

Onboarding is a one-time $3–6 LLM cost, separate from monthly.

These are real-data ranges from one production instance, measured in 2026 on the earlier Claude models (Opus 4.7 and 4.8). The prep steps that run on Claude cost less per token now, so prep spend today is likely lower; scoring runs on a different model and is unchanged. Different patterns (different ingest volume, different role mix, heavy speculative use) will sit outside these ranges. See [Where the numbers come from](#where-the-numbers-come-from) for methodology, caveats, and sample-size honesty.

---

## LLM spend

LLM cost depends almost entirely on **how much you use findajob to prep applications**. Daily triage (the LLM scoring of every incoming job) is cheap because scoring is volume-driven but each score is $0.0015–$0.003. Prep operations (writing a tailored resume, a cover, a briefing) are more expensive — $0.20–$0.30 each — but only happen when you flag a job for prep.

### Per-operation costs

| Operation | Typical cost / call | When it fires |
|---|---|---|
| `score` (triage scoring) | $0.0015–$0.003 | Every job ingested, automatic |
| `briefing_writer` | $0.20–$0.30 | Once per prep |
| `resume_tailor` | $0.25–$0.30 | Once per prep |
| `cover_letter_writer` | $0.25–$0.30 | Once per prep; twice when the first draft has to be rewritten because it reads as machine-written |
| `fit_analyst` | $0.05–$0.10 | Once per prep |
| `recruiter_critic` | $0.03–$0.05 | Once per prep |
| `title_rule_audit` | Same as a score | Up to 5 a run, automatic |
| `posting_formatter` (Posting tidier) | median $0.00025 | The first time you open a posting, once per posting; skipped in free mode |
| `outreach_drafter` | $0.04–$0.08 | Once per prep, only if connections.csv uploaded |
| `company_researcher` | $0.02–$0.05 | Once per prep (no caching across preps) |
| `resume_change_reviewer` | <$0.01 | Once per prep |
| `interview_prep` | $0.20–$0.40 | When you flag a job as Interviewing. A job applied to without research is researched first (the research steps), only when you click for it |
| `candidate_led_briefing` | $0.80–$1.20 | Once per speculative cold-outreach request |
| `speculative_roles_synth` | $0.05–$0.15 | Once per speculative cold-outreach request |

**Posting tidier** (`posting_formatter`): a tidied posting costs a median of $0.00025, and a posting at the 16,000-character cap costs about $0.0023 at worst (measured on 2026-12-07 on synthetic postings with `deepseek-v3.2`). It runs only for postings you open, once each: a posting you never open costs nothing, and opening it again reads the saved copy. Free mode skips it, so it costs nothing there.

### Typical totals

**One full prep** costs **about $1**. Across 60 full preps on one instance (May–October 2026, earlier Claude models), half cost under $0.99, about three in four under $1.17 and about nine in ten under $1.32; the most expensive cost $2.98. It is paid in two steps (the step figures come from 64 Research it runs and 67 Write my application runs on the same instance):

| Step | Roles | Median | About nine in ten under |
|---|---|---|---|
| **Research it** | `company_researcher`, `briefing_writer`, `fit_analyst` | $0.33 | $0.62 |
| **Write my application** (Continue prep) | `resume_tailor`, `resume_change_reviewer`, `cover_letter_writer`, `recruiter_critic`, `outreach_drafter` | $0.63 | $0.96 |

A prep with outreach drafts (only when `connections.csv` is uploaded) had a median of $1.14. Research it stops at Briefing ready, so a job you drop there costs only the first step.

**Daily triage cost** depends on how many jobs are ingested. A typical day pulls 200–400 jobs through the scorer:

- Low (200 jobs scored, no preps): ~$0.30–$0.50/day → $9–$15/month
- Active (300 jobs scored, no preps): ~$0.50–$0.70/day → $15–$21/month

### Monthly scenarios

| Pattern | Triage cost | Prep cost | Monthly LLM |
|---|---|---|---|
| Triage-only | $9–$21 | $0 | $9–$21 |
| Triage + 1 prep / week | $9–$21 | ~$4 | $13–$25 |
| Triage + 3 preps / week | $9–$21 | ~$12 | $21–$33 |
| Triage + daily prep + 2 interview preps / month | $9–$21 | ~$30 + ~$0.6 | $40–$52 |
| Triage + 3 preps / day + 4 interview preps / month (sprint mode) | $9–$21 | ~$72–$108 + ~$1.2 | $82–$130 |

Sprint mode is sustainable for a few weeks during active search; not a steady-state cadence.

**Onboarding** is a one-time charge of **$3–$6** for the in-app interview. It runs once when you first deploy. Re-running onboarding (rare) would charge again.

---

## Free mode

Free mode runs part of findajob on OpenRouter's free models, which bill $0. It is off by default and it is a trade, not a free lunch:

- **Privacy.** Free models may keep or learn from what you send them. findajob shows that label before it turns free mode on, and sends no `data_collection: deny` request setting to them. Paid calls keep the setting.
- **A daily limit.** OpenRouter caps free requests per day, and sets the cap itself: at the time of writing, 50 a day for an account that has never bought credit, and 1,000 a day once it has bought at least $10 (check OpenRouter's current terms). A day's triage scores 200–400 jobs, so on the free limit alone it scores part of them and the rest wait for the next run. When the limit is used up, findajob pauses the work and says when it continues; nothing is marked failed. The top of every page shows the pause with **Switch back to paid models**.
- **Not every step is free.** Only the steps in the shipped list (job scoring, the briefing, the fit analysis, the tailored resume, its change review, the recruiter critique, the onboarding interview and voice-sample redaction) use a free model. Company research, outreach drafts, the cover letter, interview prep, the study guide, flashcards, the podcast script, company discovery and speculative research stay on paid models. With no credit on the account, a step that needs one of those is refused with "This step needs paid models. Add credit on OpenRouter to use it." and nothing starts; with credit, it runs and bills as in the tables above. So a full prep still costs money while free mode is on.
- **Title rule check.** It uses up to 5 of the free daily allowance per UTC day.
- **Posting tidier.** Free mode skips it: postings show in the plain layout and no call is made, so it costs nothing there.
- **Quality.** A free model can be weaker than the default for the same step. Compare a few results before you rely on it.

The monthly spend ceiling counts only what OpenRouter bills, so free calls do not move it. While the ceiling is reached, free-mode calls are refused too, because the ceiling check runs before the free-mode check. To go back, click **Switch back to paid models** on `/settings/models/` or in the pause banner. During setup, the same button is on the first setup page. While free mode is on, `/settings/models/` names the steps that still use paid models, and the spending cap pages say that their recommended amounts are for paid models. Your own model choices on `/settings/models/` are kept while free mode is on and apply again afterwards.

---

## Capping the spend

findajob has a built-in **monthly spend ceiling** you can configure in the web UI at `/settings/spend-ceiling/`. Next steps shows a card that nudges you to set one if it's unset.

When the running monthly OpenRouter total crosses your configured cap:

- **Triage continues to ingest; scoring halts.** New jobs keep landing in your database from every configured source — ingest itself makes no LLM calls. But every score call fails until the cap is raised or the month resets. Unscored jobs sit at `enriched` stage and re-enter the scoring queue automatically on the next triage after LLM calls resume. No data loss, but no scored shortlist either until then.
- **New prep, interview-prep, and speculative-ingest requests are refused** with an HTTP 402 PaymentRequired response. The job page and the decide deck show "Your monthly budget is used up." with a **See spending** button; **Change budget** on Spending opens `/settings/spend-ceiling/` to adjust the cap, or wait until the next calendar month. **Interview scheduled** still records the interview; only its notes don't start.
- **An in-flight prep that crosses the cap mid-run is aborted.** A full prep is a sequence of 6+ LLM calls; if the cap is crossed between calls, the next call raises and the prep stops. The job is reset at once, without waiting for the watchdog: a Phase A run returns to `scored`, and a Phase B run returns to `briefing_ready` with its briefing kept. You can then research the job again (or click Write my application) after raising the cap or when the next month rolls over. Partial artifacts (whatever was generated before the cap was hit) remain on disk under `companies/`. A Research it partial is moved to `companies/.stale/` the next time you research the same job; a Write my application partial stays in the job's folder, and the next Write my application writes into that folder. Nothing is deleted.
- Spending says when your budget is nearly used (at 80% of the cap) or used up (at the cap), and Next steps shows a matching card.

Reset is automatic at the start of each calendar month in your stack's local timezone — no action required.

The cap acts on the *next* LLM call: brief overshoots are possible (a call already in flight when the threshold is crossed completes and gets billed). Set the cap with a small buffer below your true budget if you want headroom for those overshoots.

### Setting a reasonable cap

The Settings page suggests a ceiling from the number of applications you plan to submit per week. The suggestion is a fixed $17 a month for scoring and other small calls, plus $1.20 for each prep at 4.3 weeks a month. The $1.20 is above the measured median, so the cap covers about three preps in four. The choices on the page and the ceiling each one suggests:

- 1 application / week → ~$22
- 3 applications / week → ~$32
- 5 applications / week → ~$43
- 10 applications / week → ~$69
- 20 applications / week → ~$120
- Heavier than that → set a ceiling near the upper bound of your [Monthly scenarios](#monthly-scenarios) row, or set no cap and watch the Spending page

You can change the cap any time; resetting it doesn't lose state. If you'd rather not have a hard cap at all, the Spending page shows running month-to-date spend regardless.

---

## What drives cost up

Three things move LLM spend most:

1. **Manual preps.** A full prep costs about $1: "Research it" runs Phase A (research, briefing, fit analysis) and "Write my application" runs Phase B (resume, cover letter, critique, outreach). Cheap individually, accumulates with volume. The dominant lever on monthly spend.
2. **Triage cadence and ingest volume.** Default triage runs once daily at 00:00 stack-time. Adding more frequent triage, more search queries, or more job sources scales scoring cost proportionally. At $0.0015–$0.003 a score, going from 200 to 500 jobs/day adds about $13.50–$27/month.
3. **Speculative cold-outreach.** Each speculative ingest runs `candidate_led_briefing` (~$1) plus a `speculative_roles_synth` step. Used sparingly is fine; used as the primary workflow gets expensive.

Cost-reducing levers:

- **Tune your prefilter.** Jobs that match `prefilter_rules.yaml` deny patterns are rejected before scoring — no LLM call. A well-tuned prefilter can cut triage cost in half. Edit it in the web UI at `/config/files/config/prefilter_rules.yaml`.
- **Adjust scoring model.** Default is a small/cheap model. You won't drop below $0.0015/score without losing quality, but you can check what each call costs in **Cost per job** on the Spending page (`/spending/`).
- **Skip preps you won't apply to.** Research it is not a bookmark: it costs about $0.33 and stops at Briefing ready, so you can decide there before paying for the application itself (about $0.63).

---

## Where the numbers come from

Every dollar in the ranges above is grounded in `cost_log` — findajob's per-call accounting table, which writes `cost_log.cost_usd` directly from OpenRouter's `response.usage.cost` field on every LLM call. No heuristic, no markup, no calibration: this is what OpenRouter actually charged.

**Source data:** one production findajob instance. The per-operation rates and the monthly scenarios come from a 10-contiguous-day window in early May 2026: ~2,750 calls across 12 distinct operations, ~40 full prep runs. The lowest-cost day in the window had ~280 scores but only $0.62 of LLM spend — kept in the range floor but not the central estimate. The cause wasn't investigated; treat it as natural variance, not a target. The per-prep figures in [Typical totals](#typical-totals) come from every full prep on that instance from 5 May to 30 October 2026 (60 preps). The Claude steps in both data sets ran on Opus 4.7 (Opus 4.8 from June), which cost $5/$25 per million input/output tokens; the current Opus 5.5 costs $4/$20, so a prep today likely costs less. Scoring, company research, fit analysis and the resume change review run on other models whose prices did not change. The cover letter is written twice when the first draft reads as machine-written, which adds back part of that saving. The Spending page shows what a job costs on your own instance.

**Caveats:**

- **n = 1 instance.** All numbers come from one running stack. A user with a different job-search shape — different ingest volume, different role mix, heavy speculative use, different scoring model — will see different totals.
- **The window was prep-active.** Roughly 4 prep runs/day across the 10-day window puts the data closer to the "sprint mode" row of the TL;DR table than the "active user" row. The per-operation `$/call` rates are properties of the prompt + model combination and travel cleanly to any instance; the monthly scenarios in the table above extrapolate per-pattern, not from the window's full monthly run-rate.
- **OpenRouter model swaps shift costs.** When a model deprecates or a new one drops in, prompt cache hits and per-token rates can move materially. Re-check the Spending page after major model migrations.
- **Prompt caching applies to the Claude steps only.** findajob marks the repeated part of each prompt for caching, and OpenRouter bills cached tokens at about 10% of the base rate. Only Anthropic models honour the marking; scoring and the Perplexity steps are billed in full.

---

## See also

- [Capping the spend](#capping-the-spend) — set a monthly limit
- [`install-docker.md`](../operations/install-docker.md) — the install guide
- The Spending page (`/spending/`) in your running stack — real-time cost data for your own instance
