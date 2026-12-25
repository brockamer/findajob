# Getting your API keys

**You need one account to get started: OpenRouter.** That single account
covers every AI call findajob makes except podcast audio — scoring, resume
tailoring, cover letters, the onboarding interview. Podcast audio uses a
separate, optional Google Gemini key (see [Gemini](#gemini-optional)).
There's no subscription; you pay only for what you use.

**RapidAPI is optional.** It lets findajob search LinkedIn and Indeed
directly. findajob works without it, just with fewer job sources — it will
still pull from company career portals (Greenhouse, Ashby, Lever) and Gmail
job-alert emails.

| Key | What it does | Cost | Required? |
|---|---|---|---|
| **OpenRouter** | Powers all AI features — scoring, briefings, resume tailoring, cover letters, outreach drafts, the onboarding interview | Pay-as-you-go, no monthly minimum. See [`cost.md`](cost.md) for monthly estimates by usage profile. | **Yes** |
| **RapidAPI** | Searches LinkedIn and Indeed for jobs matching your profile | Free plan available (no credit card). See quota details below. | No — you can skip it and add it later |
| **Gemini** | Podcast audio for interview prep. The one AI call that does not go through OpenRouter | A free key is available; Google's terms set the limits. findajob counts these calls with your other spend. See [Gemini](#gemini-optional). | No — you can skip it and add it later |

> **Onboarding also asks for two optional credentials** — a Gmail app
> password (for job-alert emails + rejection detection) and your LinkedIn
> `Connections.csv` (for personalized outreach). You can skip both.
> See [`gmail.md`](gmail.md) and the LinkedIn step in
> [the getting-started README](README.md).

---

## OpenRouter

OpenRouter is the service that handles every AI call findajob makes except
podcast audio. One account covers all of them — you don't need separate
accounts for each AI model findajob uses.

### Connect OpenRouter (recommended)

On findajob's onboarding page, Step 1, click **Connect OpenRouter**.
OpenRouter opens: sign in, or create a free account, and approve the
connection. findajob then creates the key and saves it for you, labelled
"findajob". You copy nothing.

The key has no spending limit and no expiry unless you set one on
OpenRouter's own page while you approve the connection. You can change it
later at <https://openrouter.ai/settings/keys>.

A new account has no credit yet. findajob says so after it connects. Add
credit at <https://openrouter.ai/settings/credits> before you use the AI features;
[`cost.md`](cost.md) has monthly estimates. Or click **Use free models** to
try findajob first ([Free models](#free-models-optional), below).

OpenRouter does not send you back to a plain `http://` address other than
`localhost`. There, **Connect OpenRouter** opens a page where you paste a code
instead. **If OpenRouter does not send you back from another address**, click
**Didn't come back here? Paste the code OpenRouter shows you.** Open the
sign-in link on that page, approve the connection, copy the code OpenRouter shows you, paste it
into the field and click **Connect**. A sign-in link works once and lasts 10
minutes; if it has run out, findajob says so and nothing is saved. Click
**Connect OpenRouter** again.

### Paste a key you already have

1. Go to <https://openrouter.ai>.
2. Sign up using Google, GitHub, or email (sign-in / sign-up controls are
   top right).
3. Add credit at <https://openrouter.ai/settings/credits>.
   **$10 minimum** covers the onboarding interview ($3–6);
   **$20–$30** is a comfortable starter for a typical first month after
   that. See [`cost.md`](cost.md) for monthly estimates by usage profile.
4. Create an API key at <https://openrouter.ai/settings/keys>. Give it a
   name like "findajob" so you can find it later. Copy the key — it starts
   with `sk-or-v1-` and is shown to you only once. (If you lose it, create
   a new one at the same URL — keys are free to mint.)
5. Paste it into findajob's onboarding page in the **OpenRouter API key**
   field, under **Or paste a key you already have**.

### What findajob does with it

findajob routes its AI features across several models — each task uses the
model best suited to it:

- **Job scoring** → DeepSeek v3.2
- **Briefings, cover letters, resume tailoring, outreach, interview prep, recruiter critique** → Claude Opus 5.5
- **Onboarding interview, speculative role synthesis** → Claude Sonnet 5.5
- **Network analysis, resume change review** → Gemini 3 Flash
- **Company research, company discovery, fit analysis** → Perplexity Sonar Reasoning Pro
- **Candidate-led speculative briefing** → Perplexity Sonar Deep Research

These are the defaults. Pick another model for any step at `/settings/models/`.

### Free models (optional)

An account with no credit can still run part of findajob on OpenRouter's free
models. Click **Use free models** under the no-credit message on the
onboarding page, or at the top of `/settings/models/` at any time. findajob
shows this first: "Free models may keep or learn from what you send them,
and they stop after a daily limit." Nothing changes until you click **Use
free models** on that page.

What to expect:

- **Limits.** OpenRouter caps free requests per day. When the cap is used up,
  findajob pauses the work and says when it continues, for example "findajob
  has used today's free requests and will continue at 4:00 PM, or you can
  switch back to paid models now." Nothing is marked failed and nothing is
  lost: triage scores the rest at its next run, and a job in prep goes back
  to where it was.
- **Privacy.** The free models you reach this way may keep or learn from your
  profile, resume and the job text sent to them. Paid models are asked not to.
- **Some steps need credit.** Company research, outreach drafts, the cover
  letter, interview prep and a few other steps have no free model. Without
  credit they are refused: "This step needs paid models. Add credit on
  OpenRouter to use it."
- **Your own model choices are kept.** Free mode wins over the choices you made
  on `/settings/models/` while it is on, and they apply again when you turn it
  off.

To go back, click **Switch back to paid models** on `/settings/models/`, on
the page above, or in the banner that shows while the daily limit is used
up. [`cost.md`](cost.md#free-mode) has the cost side.

### Cost expectations

See [`cost.md`](cost.md) for a breakdown of monthly spend by usage
profile (hosting-only, triage-only, light user, active user, power
user, sprint mode), plus per-call estimates and the one-time
onboarding cost.

OpenRouter shows you a live spend breakdown at <https://openrouter.ai/activity>.
You can also cap monthly AI spend at any dollar amount you choose —
visit `/settings/spend-ceiling/` on your running stack.

---

## RapidAPI (optional)

RapidAPI lets findajob search LinkedIn and Indeed directly. It's optional
— findajob works without it, just with fewer job sources.

If you skip it, findajob still pulls from:
- Company career portals (Greenhouse, Ashby, Lever) via direct feeds
- Gmail job-alert emails from LinkedIn and Indeed (see [`gmail.md`](gmail.md))

You can leave the field blank during onboarding and add it later with
**Change keys** on `/onboarding/` (see [Replacing a key later](#replacing-a-key-later)).

### How to sign up

1. Go to <https://rapidapi.com> and create a free account (no credit card
   required for the free plan).
2. Visit the [jobs-api14 listing](https://rapidapi.com/Pat92/api/jobs-api14)
   and click **Subscribe to Test**. Pick the **BASIC** plan (150 free
   requests/month, no card required).
3. On the same page, find your **X-RapidAPI-Key** in the right-hand code
   sample panel. Copy that value.
4. Paste it into findajob's onboarding page in the **RapidAPI key** field.
   Step 1 checks the key with one request before saving it. If you skip it
   there, the feed setup page after the interview asks for it and tests it
   with up to one request for each query in `config/jsearch_queries.txt` (it
   stops early if RapidAPI rate-limits it).

One RapidAPI account and one key covers every job-search feed findajob
supports — you don't need separate keys per feed.

### Supported feeds

findajob ships with three RapidAPI feed options, all from jobs-api14. Onboarding sets up
jobs-api14 (LinkedIn); add the others at `/settings/active-sources/`:

| Feed | What it searches | Free plan quota | Billed past the quota |
|---|---|---|---|
| **jobs-api14** (LinkedIn) | LinkedIn — broad coverage | 150 req/month | Depends on your plan, see below |
| **jobs-api14** (Indeed) | Indeed — broad US coverage, includes full job text | Shares quota with jobs-api14 | Same as jobs-api14 (LinkedIn) |
| **jobs-api14** (Bing) | Bing job listings | Shares quota with jobs-api14 | Same as jobs-api14 (LinkedIn) |

Some plans charge for every request past the monthly quota. Whether yours does decides how
findajob behaves near the limit:

| Plan | Billed past the quota |
|---|---|
| MEGA | **yes** |
| Every other plan | findajob treats the plan as billed past its quota, unless `FINDAJOB_RAPIDAPI_PLAN_BILLS_OVERAGE=no` is set (see below) |

> **Activating feeds.** The onboarding picker writes your chosen feeds to
> `config/active_sources.txt` automatically. To change feeds later, visit
> `/settings/active-sources/` or re-run onboarding at `/onboarding/?mode=rerun`.

> **PRO/ULTRA/MEGA tiers.** LinkedIn, Indeed, and Bing share the same
> per-account quota — upgrading raises the limit for all three feeds
> together (PRO: 20,000 req/month).

### What findajob does near the limit

When a plan bills past its monthly quota, findajob stops calling before it gets there:

- **It keeps 5% of the plan's monthly limit unused.** A search that would dip into that
  reserve is not sent. Searches pause as the plan nears its limit; Bing and LinkedIn searches pause a little
  earlier than Indeed, because they keep room for the job descriptions they will fetch.
- **It tells you once.** findajob sends one plain notice that searches are paused and
  says the day they open again. Nothing for you to do.
- **It opens again when the plan's month turns.** No restart and no click is needed.

If the pause stops findajob from fetching the full text of a LinkedIn job it already found, it
saves the job without that text, and the job says no description is saved.

Four settings change this. Whoever runs the instance sets them in `data/.env`; the defaults are
safe and most people set none of them:

| Setting | Default | Meaning |
|---|---|---|
| `FINDAJOB_RAPIDAPI_GUARD` | `on` | `off` stops findajob refusing searches. It still counts them. |
| `FINDAJOB_RAPIDAPI_PLAN_BILLS_OVERAGE` | `yes` | `no` for a plan that stops at its quota instead of billing extra. |
| `FINDAJOB_RAPIDAPI_FLOOR_PERCENT` | `5` | The share of the plan's monthly limit kept unused, from 0 to 100. |
| `FINDAJOB_RAPIDAPI_MONTHLY_LIMIT` | unset | The plan's monthly limit, used only when RapidAPI does not send it. Without it findajob assumes 150, which is small: on a larger plan, set it, or searches pause within days. |

The full list of settings is in [`config-reference.md`](../operations/config-reference.md#dataenv).

### Adding support for a new feed

Need a feed that's not in the supported set? Each RapidAPI vendor has a
different response format, so each feed needs a custom adapter. File an
issue at <https://github.com/brockamer/findajob/issues> or see
`AGENTS.md` § "Source Adapters are Pluggable" for the contributor
walkthrough.

<details markdown="1">
<summary>Advanced</summary>

### Legacy per-adapter env var fallbacks

Older deployments may have set per-adapter keys instead of the single
canonical key. These still work as fallbacks:

| Adapter | Canonical key | Legacy fallback |
|---|---|---|
| jobs-api14 (LinkedIn / Indeed / Bing) | `RAPIDAPI_KEY` | `JOBS_API14_KEY` |

New onboardings write only `RAPIDAPI_KEY`. If you're on an older
deployment that has `JOBS_API14_KEY` in `data/.env`,
that will continue to work — no migration required.

### Pagination tuning (PRO tier only — skip on the free BASIC plan)

jobs-api14 lets you trade quota for yield. Each additional page uses
one additional billed RapidAPI request.

**`JobsApi14Adapter`** (LinkedIn, opaque-token pagination) — set
`JOBS_API14_MAX_PAGES=N` in `data/.env`:

| Tier | Recommended | Monthly cost (5 queries × N pages × 30 days) |
|---|---|---|
| BASIC (150 req/mo) | leave at 1 | 150 / 150 = 100% — no headroom |
| PRO (20,000 req/mo) | 3–5 | 450 / 20,000 = 2.25% (N=3); 750 / 20,000 = 3.75% (N=5) |

Clamped to `[1, 20]`.

`JSEARCH_NUM_PAGES` and `JSEARCH_API_KEY` no longer do anything: JSearch
is not a job source any more, and findajob ignores both if they are still
set in `data/.env`.

`JOBS_API14_MAX_PAGES` needs no restart: each triage run reads `data/.env`
when it starts, so an edit applies from the next run. The live-test in `/onboarding/feed-config/` always runs
single-page regardless of these settings — it's a connectivity check, not a
yield benchmark.

</details>

---

## Replacing a key later

To rotate any key:

1. Generate a new key at the provider (using the steps above).
2. Visit `/onboarding/` on your findajob instance and click **Change keys** in Step 1.
3. Paste the new values and click **Save keys**. findajob writes them to
   `data/.env`, readable only by findajob. An optional field you leave
   blank keeps its saved value.

The web app uses the new key at once and the pipeline from its next
scheduled run; no restart needed.

If you manage the stack yourself, you can also edit `data/.env` on the host
directly: see `docs/operations/install-docker.md` under "Operating an existing
stack."

---

## Gemini (optional)

A Google AI (Gemini) key enables the podcasts on an interview-prep page:
audio conversations built from your briefing and interview prep. Podcast
text-to-speech calls Google's Gemini API directly, not OpenRouter, so it
needs its own key. Get one at <https://aistudio.google.com/apikey> and paste
it into the optional Google AI field in Step 1 of onboarding, or later at
`/settings/gemini/`, which also removes it. A key with a space, a line break or
a curly quote in it is refused there: copy it again. Without a key, everything
else works and podcasts are skipped.

---

## Other credentials onboarding asks for

Two credentials are collected outside the API-keys form:

- **Gmail app password** — for ingesting job-alert emails and
  auto-detecting rejection emails from employers. Optional. See
  [`gmail.md`](gmail.md) for the setup walkthrough.
- **LinkedIn `Connections.csv`** — for network-based outreach drafting.
  Optional. See the LinkedIn step in
  [the getting-started README](README.md).

---

## Sources

- OpenRouter — <https://openrouter.ai/docs/api-reference/authentication>
- RapidAPI keys overview — <https://docs.rapidapi.com/docs/keys-and-key-rotation>
- jobs-api14 listing — <https://rapidapi.com/Pat92/api/jobs-api14>
