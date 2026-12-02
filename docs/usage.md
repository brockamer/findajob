# Daily Usage

findajob runs overnight. You wake up, triage, prep a handful of applications, submit, and mark what you sent. Everything happens in a web browser.

This page walks through each `/board/` tab in the order you'll use them. If you're setting up for the first time, read [`getting-started/README.md`](getting-started/README.md) first.

---

## The daily loop

A normal morning is five steps, usually under 30 minutes:

1. **Check ntfy.** At 06:00 the apply reminder arrives, and at 06:15 the daily-stats push with counts of jobs ranked overnight and strong matches waiting. Triage itself sends no push.
2. **Open the Dashboard** (`/board/dashboard`). Scan the jobs sorted by score. Each row has four scores, the people you know at the company, and a set of AI notes.
3. **Flag prep-worthy jobs.** Choose *Flag for Prep* from the STATUS dropdown. Phase A (company research, briefing, fit analysis) runs in the background; ntfy pings you when the briefing is ready.
4. **Review materials** (`/materials/<folder>`). Read the briefing, then click *Continue prep* to run Phase B. A tailored resume, cover letter, recruiter critique, and network-outreach drafts join the company briefing in a folder per job. Read them in the browser; download the resume as `.docx` when you're ready to submit.
5. **Submit applications, mark them Applied.** STATUS → *Applied* moves the job to the Applied tab with a days-since-applied timer running.

Rejections come later — from the Applied tab when a company comes back "no", or from the Dashboard when you decide a listing isn't worth prepping. Each rejection has a reason. findajob records it. Once a week it can turn the reasons you gave for a job title into a proposed rule that hides similar titles; a rule applies only after you approve it on `/board/filter-proposals/`, where each suggestion reads in plain words with **Hide them** and **Skip** (the rule's pattern is under **Advanced**) and each rule in use has an **Undo**. Reasons do not change tomorrow's scores by themselves.

---

## Job sources

The pipeline ingests from the sources ticked at `/settings/active-sources/`,
which lists every registered source and whether it is configured. The
onboarding interview helps you pick which ones make sense for your field;
this section is a post-onboarding reference for what each kind of source
does and how to tune it.

### Paid job-search service (RapidAPI feed — pluggable)
The pipeline supports multiple RapidAPI-flavored job feeds (jobs-api14
for LinkedIn, jobs-api14-indeed for Indeed, and jobs-api14-bing for Bing — all share the same `RAPIDAPI_KEY`). During onboarding,
**Section 3h** recommends jobs-api14 and writes it to
`config/active_sources.txt`; add or switch feeds later at
`/settings/active-sources/`. The `/onboarding/feed-config/` form
collects the per-feed API key and runs a live connection test.

Additional adapters (Indeed, Bing) are opt-in after install via
`/settings/active-sources/` — they share the jobs-api14 RapidAPI key
so no extra credential is required to flip them on.

The active feed is called daily with the queries in
`config/jsearch_queries.txt`. Free tiers cover ~150–200 calls/month.

To tune: edit `config/jsearch_queries.txt` (one 3-4 word query per
line; LinkedIn returns zero results for 5+ word strings).

To switch feeds: visit `/onboarding/?mode=rerun` and run Section 3h again.

### Company career-page feeds
The pipeline polls Greenhouse / Lever / Ashby career-page endpoints
listed in `config/feed_urls.txt`. Free; no API key.

To tune: edit `config/feed_urls.txt` (one URL per line; supported
shapes are `boards.greenhouse.io/{slug}`, `job-boards.greenhouse.io/{slug}`,
`jobs.lever.co/{slug}`, `jobs.ashbyhq.com/{slug}`). Two more kinds of
career page read the same file once you tick them at
`/settings/active-sources/`: Workday
(`https://{tenant}.{pod}.myworkdayjobs.com/{site}`) and Gem
(`jobs.gem.com/{slug}`).

### Free job boards
Remote OK, Himalayas, We Work Remotely, Remotive, Jobicy, Algora Bounties
and Hacker News "Who is Hiring" are opt-in: each stays off until you tick
it at `/settings/active-sources/`.

### Gmail-ingest alerts
The pipeline reads job-alert emails from your Gmail inbox via IMAP and
parses the embedded job listings. You set up saved-search alerts on
LinkedIn / Indeed, point them at your Gmail, and configure the
pipeline's IMAP reader at `/config/gmail/`.

The interview's `linkedin-alerts.md` checklist (in
`candidate_context/`) is a one-time setup walkthrough.

This is often the highest-yielding automated source by hit-rate. To multiply
its volume, see [`usage/expanding-sources.md`](usage/expanding-sources.md) for a
step-by-step on adding more saved-search alerts, tuning their frequency and
breadth, and a cross-field example bundle.

### Manual ingest
Paste a job URL into the in-app `/ingest/` form. Best for highly-
targeted candidates who'd rather hand-curate than triage volume. A
"speculative" variant lets you cold-outreach companies that aren't
posting a matching role.

### Re-running source-strategy onboarding
Visit `/onboarding/?mode=rerun` to walk through the source-strategy
briefing again. Existing source-config files (`jsearch_queries.txt`,
`feed_urls.txt`, `linkedin-alerts.md`) are backed up under
`.backups/{UTC-stamp}/` before being overwritten.

### Tuning your config without re-onboarding
Visit `/tools/` for guided prompts that produce config edits
without re-running the full interview. Three prompt tiles ship by
default:

- **Refresh your profile** — conversational walkthrough of target
  role, target companies, what to avoid. Output edits land in
  `candidate_context/profile.md` sections.
- **Tune what gets rejected** — articulate new hard-reject categories.
  Steers output into `## Excluded Categories` / `## Title Calibration
  Notes` in your profile, or into `config/prefilter_rules.yaml` for
  title-only signals.
- **Calibrate cover-letter voice** — extract voice patterns from a
  sample letter into `candidate_context/voice_samples/`.

Each tile offers a **Copy prompt** button and an **Open in Claude**
anchor (the latter pre-fills the prompt in a new claude.ai chat;
omitted if the prompt is too long for a URL). You have the
conversation in your chat LLM, then paste the result into `/config/`
to save it. Prompt source files live in `config/tool_prompts/` and
are editable through `/config/` like any other config file.

### Aggregating recruiter critiques into source-level fixes

Every prep folder gets a recruiter critique — a sharp, ≤150-word read
from a simulated overwhelmed recruiter (the `recruiter_critic` role).
Individually they're useful; in bulk they reveal something more: the
*same* weaknesses keep getting flagged across different applications,
which means they live at the **source** (your `master_resume.md`,
`profile.md`, or the cover/resume role prompts), not in any one prep.

Once you've accumulated ~10+ preps, the quickest way to see this is the
**Review recruiter critiques** tile on `/tools/` (or go straight to
`/tools/critique-review/`) — it computes the aggregate live and renders the
source-level fixes as cards in the browser, no terminal needed.

It scans every critique, anchors each flagged line back to the exact
source line it came from, and organizes the findings into three parts:

- **Source-level fixes** — a resume/profile line flagged by **≥3
  different companies**, with the exact location, the recruiter's own
  verbatim words, and a count. Fix it once, kill it across every
  application. These are sorted most-recurring first.
- **Recurring themes** — patterns that keep showing up across many
  critiques but don't trace to one line (often a generated cover-letter
  pattern or a profile gap). These point at a prompt or profile fix.
- **One-offs** — lines flagged at fewer than 3 companies, collapsed to a
  count. Per-prep nitpicks, safe to ignore until they recur.

---

## The Dashboard (`/board/dashboard`)

The Dashboard shows every scored job worth your attention — usually `score >= 7` plus anything you've flagged manually. A job is also hidden while another listing with the same company and title is at Applied, Interviewing, Offer or Not Selected, so a re-posting of a role you already pursued does not come back. You'll spend more time here than anywhere else.

### Filtering and sorting

A filter row sits directly under each column header. TEXT columns (Title, Company, Location, Contacts, AI notes) accept a substring; the match is case-insensitive. SCORE columns (Rel, Likelihood, Fit, Prob) show a min/max range pair. ENUM columns (Remote, Stage) and DATE columns (Date) open a popover (▾) with value checkboxes or from/to date pickers. Pressing Enter or clicking away applies the filter.

Below the table header, active filters appear as a chip strip — click ✕ on any chip to remove that filter, or **Clear all** to reset everything. The 🔗 Copy link button in the top-right copies the current URL (with all active filters and sort) to the clipboard, making any view bookmarkable and shareable.

To browse lower-scored jobs that the default cutoff hides (useful for triage), visit:
`/board/dashboard?relevance_score_min=5&stage=scored,manual_review`

Sort is sticky with filters — changing the sort column preserves all active filters, and adding a filter preserves the current sort.

### Column meaning, in plain English

| Column | What it tells you |
|---|---|
| **Rel** (`relevance_score`, 1–10) | Does this job match the kind of work you want? |
| **Likelihood** (`interview_likelihood`, 1–10) | If you applied, how likely is an interview? |
| **Fit** (`fit_score`, 0–100) | How well the role maps to what's on your resume. The average of the fit-analysis dimensions in the briefing, so it stays empty until Phase A has run |
| **Prob** (`probability_score`, 0–100) | How likely you are to get through the whole process: the average of the briefing's resume-screen, interview and offer estimates, empty until Phase A has run |
| **History** | Your earlier applications at the same company, such as "2 pending · 1 not selected", or a dash when there are none. Pending means Applied, Interviewing or Offer; the job in the row and any job you rejected yourself are left out. Click the count to list each application with its stage. The count is highlighted green when another of your jobs there is at Offer, or yellow when the company turned you down in the last 90 days. Two names that start with the same word count as one company (a company and its subsidiary). Not sortable or filterable |
| **Contacts** | The people in your LinkedIn connections list who work at this company, as "name (title)" |
| **Comp** | Published compensation range (empty if the posting doesn't list one). Hidden by default; open **Columns ▾** to show it |
| **Remote** | Onsite / hybrid / remote / unclear |
| **AI notes** | One-sentence AI-generated comment on anything unusual about the listing |

Rel and Likelihood come from the scorer at triage. Fit and Prob come from the fit analysis in the briefing, so they reflect your resume against the full posting.

The last column of each Dashboard row, **Rule**, holds a 🚫 button for blocking more jobs like that one. It opens a small form in the cell with two choices:

- **Title only** — block a title pattern before the AI scores anything. The form suggests a pattern from the job's title; edit it, then save. A new job whose title matches scores 1 with no AI call. The rule is saved to `config/prefilter_rules.yaml`.
- **Content in the JD** — write a short sentence, such as "Reject roles requiring on-call rotation.", that is added to the *Excluded Categories* section of your profile. The AI scorer reads it for every job.

**Save** closes the form; **Cancel** closes it without saving. If the rule can't be saved (an invalid pattern, or one already in the list), the reason shows in the cell. A saved rule applies to jobs scored from then on; it doesn't re-score this row or the jobs already on the board.

### Is the match working? (`/board/score-check/`)

A link under the board tabs on the Dashboard, **Do higher scores lead to interviews?**, opens a read-only page titled **Is the match working?** that compares your Rel scores with what happened to your applications. It uses only findajob's own records, makes no AI calls and sends nothing anywhere.

It counts the jobs you applied to that have an answer: an interview, an offer, a rejection, or no reply after 30 days. The page opens with one sentence, followed by "Based on N applications with an answer.":

- **Yes** — your stronger matches have led to more interviews.
- **No clear difference yet** — stronger matches haven't clearly led to more interviews than weaker ones.
- **Not so far** — your weaker matches have led to more interviews.
- **Not enough answers yet** — there isn't enough to say.

Under **Details**, one line per group of matches gives the jobs with an answer, and the interviews and offers among them. The groups are Weak or fair matches (Rel 6 or lower), Good matches (7), Strong matches (8) and Very strong matches (9–10). An offer also counts as an interview. A group with fewer than five answered jobs reads "not enough answers yet". When any are waiting, a last line says how many applications are still waiting to hear back.

**When it has nothing to show:** the page says "Not enough answers yet" until you have at least 30 answered applications, at least five interviews, and at least two of the groups above with five answered jobs each. A new instance, or one with few applications, stays on that sentence; it fills in as more applications get a reply or go 30 days without one.

### STATUS dropdown

The options depend on the job's stage.

| Option | When it appears | What happens |
|---|---|---|
| **Flag for Prep** | Scored or in Review | Runs Phase A in the background: company research, briefing, fit analysis. You'll get an ntfy ping when the briefing is ready (~3–5 min); the job waits at Briefing ready. Click **Continue prep** on its materials page to run Phase B (resume, cover letter, critique, outreach). |
| **Regenerate** | While prep runs, or once materials are drafted | Re-runs both phases of prep with fresh output (profile changed, model flaked, first pass was off). Asks you to confirm first. |
| **Applied** | Briefing ready or materials drafted | Moves the job to the Applied tab. It is not offered before the briefing exists. (**Sent Outreach** replaces it on speculative rows.) |
| **Waitlist** | Any stage except while prep runs | Defer. The job stays in the DB but moves off the Dashboard. Not a rejection — see *Waitlist* below. |

Rejecting is a separate control: the reject-reason dropdown next to STATUS removes the job with a reason. findajob records the reason for the weekly filter proposals and for the learning trial (see *The Materials viewer*); it does not change the next day's scores by itself. It is not offered while prep runs.

### REJECT_REASON — your reject reasons

Onboarding writes your own reject reasons, in your words, to `config/reject_reasons.yaml`; edit them at `/settings/reject-reasons/`. Reasons are fixed labels so they can be counted and charted over time. When that file is missing or lists no reasons, the dropdown uses these ten defaults:

1. **Not relevant** — the role isn't the kind of work you're after.
2. **Skills Mismatch** — title matches, but the actual stack or domain doesn't.
3. **Geography** — unworkable location.
4. **Compensation** — published band is below your floor.
5. **Company Not a Fit** — ethical, cultural, or trajectory objection.
6. **Stale/Closed** — posting is dead.
7. **Already Applied** — duplicate of one you've already sent.
8. **Not a good fit** — findajob rated it low and you agree. Passes from before this label changed keep the old name, "Low Fit Score", and still teach findajob the same thing.
9. **Company passed** — the company turned you down; the default reason when you mark a job Not Selected.
10. **Other** — free-form; pair with a note.

The dropdown sorts the fit reasons by how often you've used them, most-used first, and always puts **Already Applied**, **Stale/Closed**, **Company passed** and **Other** last.

If the reason you want isn't here, use *Other* and put the detail in the notes column.

The list is editable. Open **Settings → Reject reasons** in the top nav (`/settings/reject-reasons/`) to add, remove, or rename entries. Changes apply on the next page load — no container restart needed. Tick **title-signal** for reasons that mean the scorer misread the job title (e.g., "Skills Mismatch", "Wrong Domain") — those reasons feed the weekly analysis that proposes hide-titles rules.

Under each reason the page asks: *When you pick "…", what are you saying no to?* Answer **The kind of job** when similar jobs should score lower, **The company** when it is that employer you don't want, or **Just this posting** when the reason says nothing about the role or the employer — location, pay, or a posting that had closed. The answer tells the learning trial (see *The Materials viewer*) what it may learn from that reason. The ten default reasons come with answers already filled in. A reason you add has none until you pick one; until then the page shows "Answer this so findajob knows what to learn from it." and findajob learns nothing from that reason.

A reason you remove from the taxonomy doesn't break older rejections that used it — `/board/rejected/` renders historical entries even if the reason no longer appears in the current dropdown.

---

## What happens when you Flag for Prep

Prep is the heaviest AI step: it researches the company, writes a tailored resume and cover letter, and drafts the outreach messages, each with an AI model chosen for that step. You pick the model for each step at **Settings → Models** (`/settings/models/`), where each step shows an estimated cost per use when one is available, and a change applies from the next call for that step, so a prep that is already running can use the new model at a later step. For what prep adds to your monthly spend and how to cap it, see [`getting-started/cost.md`](getting-started/cost.md).

Prep runs in two phases in the background. **Flag for Prep** runs Phase A (company research, briefing, fit analysis), and an ntfy notification arrives when the briefing is ready (~3–5 minutes). The job then waits at Briefing ready. Read the briefing on the job's materials page, then click **Continue prep** to run Phase B (resume, cover letter, recruiter critique, outreach drafts), or reject the job. **Regenerate** and **Flag for Prep** on the Waitlist tab run both phases in one go. If a phase doesn't complete within an hour, the job returns automatically: a stuck Phase A returns to your dashboard, and a stuck Phase B returns to Briefing ready with its briefing kept, so you can try again.

**Output:** a folder under `companies/{Company}_{AbbrevTitle}_{YYYY-MM-DD}_{HHMMSS}/` containing the files below. `{Prefix}` is the name prefix onboarding set from your name, and `{stamp}` is `YYYYMMDD-HHMMSS`:

| File | What it is |
|---|---|
| `{Prefix} Resume - {Company} - {Title} - {stamp}.md` | Tailored resume (your master resume reshaped for this posting) |
| `{Prefix} Resume - … .docx` | Same, converted to Word for submission |
| `{Prefix} Resume Changes - … .md` | What the tailor changed against your master resume. Every quoted passage is checked against the two resumes; a line marked `[UNVERIFIED]` quotes text that was not found, so do not rely on it |
| `{Prefix} Cover - … .md` and `.docx` | Cover letter, voice-calibrated against your writing samples |
| `{Prefix} Briefing - … .md` and `.docx` | Notes on the company — recent news, culture, known fit issues — plus the fit analysis (written in Phase A) |
| `{Prefix} Critique - … .md` | Recruiter critique of the tailored resume |
| `{Prefix} Outreach to {Contact} - … .txt` | Drafts for messaging LinkedIn connections at the company |
| `JD - {Company} - {Title}.txt` | JD snapshot from ingest (so you don't re-fetch the URL) |
| `Review Checklist - {Company} - {Title}.md` | Items to check before you send |

**Viewing materials:** the web UI at `/materials/<folder>/` renders everything inline — Markdown is styled, the JD is linked, `.docx` is offered as a download. You don't need to sync or copy anything. If a tailored resume contains text from a master-resume section you marked "not for submitted resumes", the page shows a red warning that lists it; edit the resume and the warning goes away.

---

## The Review tab (`/board/review`)

Jobs land here when the scorer's output couldn't be confidently validated — the AI said "needs human review," or returned a low-confidence fit/probability split, or the JD was thin.

The tab has the same per-column filter row as the Dashboard: substring inputs for Title and Company, a popover (▾) for Source and Date. Active-filter chips appear below the header with ✕ to dismiss individually or **Clear all** to reset. The 🔗 Copy link button copies the current filtered URL to the clipboard.

Use the tab to:

- **Promote** → move the job to your Dashboard for consideration.
- **Reject** → same rejection flow as the Dashboard; pick a reason.

A healthy pipeline has a small (under 20) steady state on Review. If the queue grows past 100, the health check fires a warning — tune the profile or adjust the scoring threshold.

---

## The Applied tab (`/board/applied`)

Everything you've applied to, ordered by how long ago you applied.

A filter row sits under each column header: substring inputs for Title, Company, and Location; a min/max range input for Days since applied; a popover (▾) for Stage, Remote, and Date. The Applied tab has no score filters. Active-filter chips appear below the header — click ✕ to clear individual filters or **Clear all** to reset. The 🔗 Copy link button copies the current filtered+sorted URL to the clipboard.

### Post-application STATUS options

| Option | What it means |
|---|---|
| **Interviewing** | Got a reply, scheduled something. Row turns purple. findajob also generates interview-prep materials in your folder for that job. |
| **Offer** | Got the offer. Row turns gold. |
| **Not Selected** | Company passed. Use the REJECT_REASON dropdown to record why (ghosted → "Other" with a note, formal rejection → pick the closest reason). The job moves to the Not Selected tab (`/board/not-selected`). The reason you record there doesn't count the way your own rejections do: it never feeds filter proposals or counts as a turned-down job. |
| **Withdrew** | You pulled out. |

### Row color coding (silent = likely ghosted)

| Days since applied | Color | Meaning |
|---|---|---|
| 0–6 | Green | Fresh; normal to not hear back yet. |
| 7–13 | Yellow | First week over; most movement happens in this window. |
| 14–20 | Red | Lagging; consider a follow-up note. |
| 21+ | Gray | Likely ghosted. Safe to move on. |
| (any) | Purple | Interviewing — overrides days-since color. |
| (any) | Gold | Offer — overrides everything else. |

### `days_since_applied` is live

The column renders from the database on every page load, so it's always current.

### `user_notes` — free text

The notes field saves on 800 ms debounce. Type, pause, it's written. Useful for logging follow-up dates, interview feedback, or "Alex gave me a referral link 2026-05-02."

---

## The Waitlist tab (`/board/waitlist`)

Waitlisted jobs are jobs you didn't want to reject — maybe the role is good but you're interviewing somewhere else, maybe the comp wasn't disclosed and you want to see if a similar listing surfaces, maybe the company is a "yes but only if another option falls through."

The tab has the same per-column filter row: substring inputs for Title, Company, and Location; min/max range inputs for Rel, Likelihood, Fit, and Prob; a popover (▾) for Remote and Date. Active-filter chips and the 🔗 Copy link button work the same way as on the Dashboard.

Two columns tell you whether the company is already in play. **History** works as it does on the Dashboard. **Blocking app** names another job at a company with exactly the same name that is already moving, written as "Title (stage)", for example "Project Lead (applied)". The stage shows as findajob's internal stage name, such as `interview` or `materials_drafted`. It looks at your jobs at Applied, Interviewing or Offer, and at jobs with materials drafted or prep running, and shows the most recently changed one. It is empty when there is none, and it can't be sorted or filtered.

**Waitlist is not rejection.** Your waitlisted jobs never feed back into the scorer's training.

From the tab:

- **Reactivate** → back on the Dashboard again.
- **Reject** → standard reject flow; pick a reason.

**Waitlist resurface:** when an active application at the same company ends in rejection or withdrawal, ntfy fires a notification pointing back at the waitlisted job. ("You waitlisted *Acme — Ops Lead*. Your *Acme — Site Manager* application was just rejected. Reconsider?")

---

## The Fallback tab (`/board/fallback`)

Jobs you withdrew from but might revisit if your other opportunities fall through. The difference between Withdraw and Fallback: a plain "Withdrew" sends the job to Archive with no easy way back. "Withdrew (Fallback)" moves it to this dedicated tab where you can see it at a glance.

**Entry points:**
- On the Applied tab, select **Withdrew (Fallback)** from the status dropdown.
- On the Archive tab, click the **Fallback** button next to any already-withdrawn job.

**What you see:** title, company, withdraw reason, withdraw date, relevance score, location, remote status, and notes. The same per-column filter framework as other tabs.

**Actions:**
- **Promote** — restores the job to its prior stage (usually Applied or Interviewing). The row leaves the Fallback tab.
- **Reject** — rejects the job normally (the reason is recorded for filter proposals and the learning trial).

**Fallback is not rejection.** Your fallback jobs never feed back into the scorer's training.

---

## The Archive tab (`/board/archive`)

Every job the pipeline has ever ingested, in one paginated, filterable, sortable table. A per-column filter row provides: substring inputs for Title, Company, and Location; a min/max range input for Rel (the only score column on this tab); popovers (▾) for Stage, Source, Remote, and Date. Active-filter chips appear below the header with ✕ to clear individual filters or **Clear all** to reset. The 🔗 Copy link button copies the current filtered+sorted+paginated URL to the clipboard. This is the backstop — if you can't find a job anywhere else, it's here.

---

## The Rejected tab (`/board/rejected`)

Every rejection, including rejections *from* you and rejections *from companies*. The per-column filter row lets you narrow by Title, Company, Location (substring), Rel (min/max), Reason, Remote and Source (popover multi-select; Source is you or the company), and the Rejected date range. Active-filter chips appear below the header with ✕ to clear individual filters or **Clear all** to reset. The 🔗 Copy link button copies the current filtered URL. Useful for catching patterns — if `Skills Mismatch` is spiking, the profile's wrong; if `Geography` is spiking, the search queries are.

---

## The Not Selected tab (`/board/not-selected`)

Applications where the company passed. The per-column filter row lets you narrow by Title, Company, Location (substring), Rel (min/max), Reason and Remote (popover multi-select), and the Not selected date range; AI notes and Notes can be turned on as columns. Active-filter chips and the 🔗 Copy link button work the same way as on the Rejected tab. The default sort is the newest company rejection first.

The job's folder stays with your other application materials. Each row has an **Un-not-selected** button that moves the job back to the stage it had before (usually Applied) and takes away the marker file, and an inline dropdown to change the reason. A company rejection does not count as one of your own rejections when findajob learns from the jobs you turn down. Rejections you make yourself are on the [Rejected tab](#the-rejected-tab-boardrejected).

---

## Auto-detected company rejections (`/board/rejections-review/`)

When Gmail integration is configured, a background scan runs every 30 minutes against your inbox looking for company rejection emails (Greenhouse, Ashby, Lever, Workday-style, and in-house ATS senders). Hits are matched against your active applications and surfaced as a review queue — **never auto-applied**. You confirm with one click and the row transitions to Not Selected the same way the manual button does. The page is titled **Is this a rejection?** and shows each email as a card with the company and job it matched.

**Where to find it:**

- An info bar (📨 Rejection emails detected) appears above the dashboard queue when there are pending suggestions; click **review →** to jump to the queue.
- Or navigate directly to `/board/rejections-review/`.

**Per-card actions:**

- **Yes, it's a rejection** — marks the matched job as Not Selected.
- **No** — says "this isn't a rejection." The job's stage stays put; the suggestion is archived.
- **Different job…** — opens a list of your applications waiting on a reply; choose the right one if the matcher picked the wrong row (e.g. a duplicate application at the same company), then **Record rejection**.
- **Show the email** — opens an excerpt of the email.

Rows that the matcher couldn't automatically link to a current application show as unmatched cards — "findajob couldn't tell which job this is about." **Yes, it's a rejection** is hidden; **Different job…** or **No** are the only paths. The most common cause is **company-name aliasing**: the name the email goes by doesn't match the company name stored for the job (the page doesn't show the sender; the excerpt under **Show the email** does show how the company names itself). To fix, add an entry to `config/company_aliases.yaml` via the `/config/` editor (the matcher reloads on every scan — no redeploy):

```yaml
# alias-or-display-name: canonical-DB-company
cobot: collaborative robotics
```

**Caveats:**

- **LinkedIn doesn't relay rejection emails** — applications submitted via LinkedIn's apply-on-LinkedIn flow get application receipts but not company-side rejections. This is a structural coverage gap, not a detector flaw. For LinkedIn-applied jobs, manual flips remain the path.
- **HTML-only senders** (some Microsoft / Oracle / Smartrecruiters templates) are handled by a fallback parser; if a particular sender shape produces empty bodies, you'll see it in the pipeline log and the suggestion just won't surface — log a follow-up issue.
- **Confirmed and dismissed rows are kept** as a dedup log so re-running the scan doesn't re-suggest the same email. They don't appear in the queue.
- **Already-handled rejections** (you already moved the job to Not Selected before the detector caught up) are skipped silently, so the review surface stays focused on actionable rows.

---

## The Materials viewer (`/materials/`)

Three ways to get here:

- Click the company name on any Dashboard / Applied / Waitlist row — the cell is a link to the materials folder.
- Click a materials-folder name directly in the URL bar.
- `/materials/` root → index of every folder ever created.

Each folder renders its Markdown files inline and offers `.docx` downloads. The JD is linked back to the original posting URL. All served locally.

**Briefing gate:** a job waiting at Briefing ready (Phase A done) shows a banner at the top of its folder with two choices. **Continue prep** runs Phase B. **Reject…** asks for a reason, then removes the job the same way the Dashboard reject does, so it still counts as a job you turned down. A job the decision window returned to the Dashboard with its briefing kept shows the same banner.

**Similar to jobs you turned down:** under a job's header, a line such as "Similar to 3 jobs you turned down." can appear. It means findajob found this job resembles jobs you rejected, or comes from a company you rejected. Click **Why?** to see up to three of them, by title and company; the list names only jobs you turned down. Interviews and offers count the other way:

- An interview or an offer on a similar job counts in this job's favour, an offer more than an interview, so a job that resembles both rejected jobs and jobs that led to interviews is less likely to carry the line.
- A company's no after an interview still counts in the job's favour, a little less than an interview without one. A company's no before any interview changes nothing.

This is still a trial. It changes no score and moves no job; the line is only a note. The weekly feedback message may say how many new jobs the trial would have ranked lower, and for which reason; these outcomes can change both.

**Interview prep:** when you mark a job as Interviewing, findajob generates an interview-prep document in the folder — company background, likely question themes, and talking-point prompts tailored to the role. If a recruiter sends updated panel details or you want a fresh pass, click **Re-run interview prep** on the materials page to regenerate it. The button appears whenever the job is at the Interviewing stage.

At the Interviewing stage the page also has a study-materials section. **Generate study guide** and **Generate flashcards** build a condensed study guide or a flashcard deck from the prep you already have, without re-running the full interview prep. Once a deck exists you can study it in the browser on the same page.

With `GEMINI_API_KEY` set, the page also has a podcasts section. It generates conversational audio from your briefing and interview prep, so it works once interview prep has run.

---

## Submitting a speculative company (cold outreach without a JD)

When you want to reach out to a company that isn't currently posting a matching role, use the speculative submission path. The pipeline researches the company via Perplexity Deep Research, synthesizes 1–5 plausible role cards aligned to your background, and produces cover-letter and outreach drafts framed as cold outreach.

1. Go to **`/ingest/`**. The page now has two tabs at the top — **Real posting** and **Speculative**. Click **Speculative**.
2. Fill in:
   - **Company** (required) — the target company name.
   - **Hint** (optional) — narrows the research to a specific function or team (e.g. "data center team", "ML platform org", "talent acquisition").
   - **Connection notes** (optional) — anything about prior contacts, mutual connections, or context worth surfacing in outreach.
3. Click **Submit speculative.** You'll be redirected to a status page that polls every 5 seconds. Research takes **1–5 minutes** (Perplexity Deep Research runs many search calls under the hood).
4. When research completes, the status page auto-redirects to the **review page** at `/speculative/review/{id}`. Here you'll see:
   - The full briefing markdown (collapsed by default — expand if you want to read it).
   - 1–5 synthesized role cards. Each has a **Keep** checkbox (default checked); uncheck cards that don't look right.
5. Three actions:
   - **Approve kept cards** — each kept card becomes a `[SPEC]`-prefixed row on the dashboard, ready for prep. Trashed cards are dropped silently.
   - **Regenerate** — re-runs the synthesizer (briefing is preserved on retries to save the expensive Deep Research call). Status page polls again.
   - **Trash** — drops the whole submission. No rows are written.
6. Approved rows show on the **Dashboard** with a small purple **SPEC** badge and the `[SPEC]` title prefix. Flag them for prep just like a real row. The cover letter and outreach draft will be written in cold-outreach mode automatically (acknowledges no posting exists, leads with hiring-signal from the briefing, ends with a low-pressure ask).
7. Send the outreach. Then click **Sent Outreach** on that row (replaces the **Applied** dropdown option for speculative rows). The transition is recorded the same way a normal application is.

**Costs:** ~$0.25–$0.75 per speculative submission (Perplexity Deep Research is more expensive than the regular search option). The form soft-warns you if you've already submitted today; there's no hard cap.

**Failure modes:**
- If research fails (AI error, rate limit), the status page shows the error with **Retry** and **Trash** buttons. Retry skips the briefing call if it already succeeded; only the cheaper synthesis step re-runs.
- If the process stops unexpectedly (server restart), the watchdog surfaces a retry option within 10 minutes instead of leaving the status page polling forever.

**Speculative rejections don't affect your scorer:** rejecting a `[SPEC]` row never feeds filter proposals or the learning trial, so synthesizer guesses can't distort your future recommendations.
