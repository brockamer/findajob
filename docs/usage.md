# Daily Usage

findajob runs overnight. You wake up, decide on the new matches, prep a handful of applications, submit, and mark what you sent. Everything happens in a web browser.

This page walks through the pages in the order you'll use them: Next steps, deciding on new matches, All jobs, the job page, Learned, Spending and the Setup menu. If you're setting up for the first time, read [`getting-started/README.md`](getting-started/README.md) first.

---

## The daily loop

A normal morning is five steps, usually under 30 minutes:

1. **Check ntfy.** At 06:00 the apply reminder arrives, and at 06:15 the daily-stats push with counts of jobs ranked overnight and strong matches waiting. Triage itself sends no push.
2. **Open Next steps** (`/next/`, the home page). It lists what needs you, most important first. When new matches are waiting, the first card is **Decide on N new matches**; **Start deciding** shows them one at a time, each with the facts, why it matched and the people you know at the company.
3. **Research the ones worth it.** Choose **Research it** on a card, or on the job's page. Phase A (company research, briefing, fit analysis) runs in the background; ntfy pings you when the briefing is ready.
4. **Review the drafts.** Open the job's page (`/jobs/<fingerprint>/`). Read the briefing, then click **Write my application** to run Phase B. A tailored resume, cover letter, recruiter critique, and network-outreach drafts join the company briefing in a folder per job. Read them in the browser; download the resume as `.docx` when you're ready to submit.
5. **Submit applications, mark them applied.** **I applied** moves the job to Applied. If no reply comes in two weeks, a card on Next steps reminds you.

Rejections come later: **They passed** on the job's page when a company comes back "no", or **Pass** when you decide a listing isn't worth prepping. Each pass has a reason. findajob records it. Once a week it can turn the reasons you gave for a job title into a suggested rule that hides similar titles; a rule applies only after you approve it, with **Hide them** on a Next steps card or on `/board/filter-proposals/`, where each suggestion reads in plain words with **Hide them** and **Skip** (the rule's pattern is under **Advanced**). Each rule in use has an **Undo** on Learned. Reasons do not change tomorrow's scores by themselves.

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
(`https://{tenant}.{pod}.myworkdayjobs.com/{site}`, with or without a
language segment such as `/en-US/` before the site) and Gem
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

## Next steps (`/next/`)

Next steps is the home page: `/` opens it, and so does the first item of the top bar. It lists what needs you, most important first, with a line such as "Most important first. Each one takes a minute or two." Each step is a card with one sentence and its buttons. A button that does a small job, such as **Pass**, **They passed**, **Hide them** or **Yes, it's a rejection**, acts in place: the page reloads and the card is gone. When a button could not act, a sentence above the cards says why, for example that the job changed since the page loaded.

| Card | What it asks of you |
|---|---|
| **Decide on N new matches** | **Start deciding** opens the [deck](#deciding-on-new-matches-decide). With no strong or good match it offers the jobs findajob wasn't sure about instead |
| **Interviewing at {Company}** | **Open prep pack** or **Open** the job's page |
| **Drafts ready for {Company}** | **Review and send** opens the job's page |
| **Research done: {Company}** | **Read briefing** opens the job's page; **Pass** asks why |
| **No reply from {Company} in N days** | Shows 14 to 21 days after you applied. **Open** the job, or **They passed** |
| **Help findajob learn: is this a rejection?** | A possible rejection email. **Yes, it's a rejection**, **No**, **Different job…** or **Applied outside findajob** (see [Auto-detected company rejections](#auto-detected-company-rejections-boardrejections-review)) |
| **Researching {Company}** / **Writing drafts for {Company}** | Work in progress; the page refreshes itself every 10 seconds while it runs |
| **N jobs queued** / **N jobs are waiting …** | Jobs waiting for their turn, or for you to start them; see [The queue](#the-queue). **Open** goes to the job when the card is about one job; with more, **See them** opens the Researching list |
| **findajob suggests a rule** | **Hide them** or **Skip**. A rule that would also hide good matches you haven't looked at yet opens the rules page first, which says so, and nothing is hidden until you confirm |
| **A rule may be hiding jobs you'd want** | findajob checked a few jobs a title rule hid and some looked like good matches. **Show these jobs again** removes the rule and brings those jobs back; **Keep hiding them** leaves it, and findajob asks again only if more good matches turn up. Sometimes there is a third button, **Show only the ones like the good matches**. It keeps the rule, but the rule stops hiding new jobs with certain words in the title. The card names the words. The good matches findajob checked come back. Other jobs the rule already hid stay hidden. You can undo this on Learned. If no words set the good matches apart, the card says so. More than three of these become one card that opens Learned |
| **Your monthly budget is used up** or **nearly used**; **Your AI credit is running low** | **See spending** opens the Spending page. These cards can't be dismissed; they go when the budget or the credit does |
| **A new version is ready** | **What's new**, **How to update**, and **Update now** when your instance is set up for it (see [Updating](operations/install-docker.md#updating)) |
| **A setup item** | **Set up** or **Time zone settings**, for the first reminder that applies (job sources, monthly budget, time zone) |
| **N jobs you haven't applied to have closed** | Their postings are gone. **See them** lists them on All jobs, and **Archive them** archives them all; with one job the buttons read **See it** and **Archive it**. It sits under Also. See [Archiving closed jobs](#archiving-closed-jobs) |

A strip of six counts sits above the cards (Found, Researching, Ready for you, Applied, Interviewing, Offer); each opens the matching list in All jobs. When nothing needs you, the page says "All done for today." and when the next search runs; **Search now** starts one.

---

## Deciding on new matches (`/decide/`)

Decide shows new matches one at a time: a card with the job's place, work mode, when it was found, pay when it has one, why it matched, and the people you know there. Strong matches come first, then good ones, then the jobs marked **Check this one** (findajob couldn't finish judging them; the card says why in plain words). Three choices:

- **Research it** — runs Phase A (company research, briefing, fit analysis); you'll get an ntfy ping when the briefing is ready (about 3–5 minutes). When findajob is already busy, the job [waits in the queue](#the-queue).
- **Later** — set it aside without rejecting it.
- **Pass** — opens your reasons; choose one and the job is passed on.

**Hide jobs like this…** blocks more jobs like the one on the card (see [Hide jobs like this](#hide-jobs-like-this)). A line such as "2 of 6" shows progress. **Done for now** returns to Next steps, and **See all as a list** opens the same jobs in All jobs on its New chip. When the budget is used up, the notice has a **See spending** button.

---

## All jobs (`/jobs/`)

All jobs lists every job in one list. A row for each job shows the title and company, a status pill, and a match mark (a word and three bars, never a number); open a job to see its page. Chips along the top choose a group. A chip whose count is 0 is hidden, except **All** and the chip you're on.

A row also shows **Closed** when the posting has gone from its company's job board and you haven't applied; see [whether a posting is still open](#whether-a-posting-is-still-open). It shows **Posted again on** and the date when a job you archived because its posting closed [came back](#when-a-closed-job-is-posted-again).

| Chip | What it holds |
|---|---|
| **All** | Every job that isn't a duplicate |
| **New** | Scored 7 or higher and not yet acted on. Hidden while another listing with the same company and title is at Applied, Interviewing, Offer or Not Selected, so a re-posting of a role you already pursued does not come back |
| **Ready for you** | Briefing ready or drafts ready |
| **Researching** | Research or drafts being written now, and jobs [in the queue](#the-queue) |
| **Applied** | Applied, or the company has replied |
| **Interviewing** / **Offer** | Jobs at those stages |
| **Later** | Jobs you set aside. Not a rejection: they never feed back into the scorer's training |
| **Backup** | Applications you withdrew from but may revisit. Not a rejection either |
| **Check this one** | Jobs the scorer couldn't confidently judge: it asked for a human look, returned a low-confidence split, or the posting was thin. A healthy pipeline has a small steady state here; when it grows past 100, the health check warns |
| **You passed** | Jobs you rejected |
| **They passed** | Applications where the company passed |
| **Withdrew** | Applications you withdrew |
| **Fair matches** / **Weak matches** | Scored 5 or 6, and scored below 5, that you haven't acted on. These are what the default cutoff hides, useful when you want to browse lower-scored jobs |

Above the list: a search box (title, company, location and your notes), **Sort** (best match, newest found, company, last changed, recently applied), **Filters** (match strength, remote, found date, applied date, people you know, has documents, posting closed) and **Show on each row**, where you choose the extra details and compact rows for each chip. An active filter appears as a chip you remove with ✕, and **Clear all** resets the search and filters. **Copy link** copies the address, so any view can be bookmarked and shared. A page holds 50 rows; **Show more** loads the next 50.

### Change many jobs at once

Every list except **Researching** has a tick box on each row. Tick the jobs you want, or tick **Select all shown** to take every loaded row. When the list has more jobs than are shown, **Select all … in this view** (with the number of jobs in the list) takes the whole list. A bar then shows how many are selected and the actions that list offers. **Clear** unticks everything.

| List | Actions in the bar |
|---|---|
| All, Ready for you | **I applied**, **Later**, **Pass ▾**, **Archive** |
| New, Check this one, Fair matches, Weak matches | **Later**, **Pass ▾**, **Archive** |
| Later, Backup | **Pass ▾**, **Archive** |
| Applied, Interviewing, Offer | **I withdrew**, **Archive** |
| You passed, They passed, Withdrew | **Archive** |
| Archived | **Bring back** |

**Pass ▾** takes one reason for the whole batch, from the same reasons as passing on a single job. findajob learns from each job you pass on, as it does for a single pass.

**I applied** marks each selected job as applied today, as **I applied** on the job's own page does. On **All**, a selected job whose own page has no **I applied** (one findajob has not researched yet, or one you are already past applying for) is skipped and named in the result; the others are still marked.

findajob asks first before it changes more than 10 jobs, and before it passes on 2 or more. You can change up to 500 jobs at a time.

When it is done, a line says how many jobs changed. If some were already in that state, the line says so, for example "1 was already there." A job that changed since the page loaded, or that findajob is working on, is skipped and named (up to five names). The other jobs still change.

There is no undo for a whole batch. Each job keeps its own undo on its page. When you pass on or withdraw from jobs, findajob sends one phone notice per company about waitlisted jobs there, not one per job.

The old board pages (Dashboard, Applied, Review, Waitlist, Fallback, Rejected, Not Selected and Archive) and the materials index redirect to the matching chip, so old bookmarks keep working.

---

## The job page (`/jobs/<fingerprint>/`)

A job's page tells its story as steps (found, researched, drafts written, applied, interviewing, offer, and how it closed), with each step's date. It has:

- the title, company, place, a status pill and the match mark, and **Open the posting**;
- the documents each step made, with **Read**, **Edit**, **Copy** and **Download** (Edit is offered for Markdown files while no research is running), older versions under "Earlier versions", and the posting itself;
- **Details**: pay when the posting lists it, the people you know there, your earlier applications at the company, and where findajob found the job;
- **Your notes**: type, then **Save notes**; earlier versions are kept below.

### Whether a posting is still open

The daily search reads each company job board you follow, and findajob notes which of your jobs are still listed there. Under **Open the posting**, the job's page then shows one of these lines:

| Line | When |
|---|---|
| `Still open. Checked today.`, `Still open. Checked yesterday.` or `Still open. Checked 2 days ago.` | The board listed the posting within the last two days, findajob hasn't counted it as missing since, and you haven't applied |
| `This posting has closed.` | The posting is gone and you haven't applied. Its row on All jobs shows **Closed** |
| `The posting has closed since you applied.` | You have applied, and the posting went after that |
| `Posted again on Dec 24.` and two longer forms | A closed job [came back](#when-a-closed-job-is-posted-again) and you haven't applied. It takes the place of "Still open" |

A posting counts as closed after it has been seen on the board once and then missed by two daily searches, so it takes at least three. A search that can't read the whole board counts for nothing.

Two things get no label. When more than half of a company's jobs vanish at once (when findajob has five or more of that company's jobs still open), findajob takes the list to be wrong and labels none of them. And a posting that vanishes while a board you follow still offers the same role (same title, company and location) is not called closed. In both cases, a "Still open" line from the last two days can stay, or come back, until it runs out.

This works for the company boards you follow other than Workday. A Workday job, a job from any other source that no followed board lists, an outreach job, a duplicate, an archived job and a job you passed on show nothing. "Closed" changes nothing about the job: it stays in the same list with the same match, and you can still act on it.

#### Archiving closed jobs

When a job you haven't applied to has closed, Next steps offers to archive it. **See them** shows exactly which jobs, through the **Posting closed** filter on All jobs, and **Archive them** archives them together. findajob never archives them by itself. If the closed jobs changed since the page loaded, nothing is archived and the page says so. **Undo**, on the result or on the Archived list in All jobs, brings them back.

The **Posting closed** filter lists the jobs you can still archive this way, so it is empty in lists such as Archived and Applied. Jobs you saved for later are included, and **Archive** in the bar of a list is an ordinary archive that does not record that the posting closed. A job findajob is researching, or one in [the queue](#the-queue), is not offered until that is over.

#### When a closed job is posted again

A job you archived with **Archive them** comes back by itself when the daily search finds it on a company board you follow: either the same posting has reopened, or a new one has the same title, company and location. It returns to the list it left, with your notes and documents. Its row on All jobs shows **Posted again on** and the date, and its page says the same. If the posting is at a new web address, **Open the posting** goes there; the job description, match and drafts you already had stay as they were, and the page tells you they are from the earlier posting. The label goes when the posting closes again, or when you apply, pass or archive the job; if you undo that, it shows again.

These do not come back: a job you archived any other way, one you applied to, passed on or withdrew from, and one that is posted with a different title or location. This works for the same company boards as "Closed", so not for Workday, and nothing comes back while your search is paused.

### What you can do with a job

The buttons depend on where the job is.

| Where the job is | Buttons |
|---|---|
| **New** | **Research it**, **Later**, **Pass ▾**; **I sent it** too for a speculative job; **Looks fine — keep it** when the job scored below the default cutoff |
| **Check this one** | **Looks fine — keep it**, **Research it**, **Later**, **Pass ▾** |
| **Briefing ready** | **Write my application** (Phase B: resume, cover letter, critique, outreach), **I applied**, **Redo the research…** (asks first), **Later**, **Pass ▾** |
| **Drafts ready** | **I applied**, **Redo my drafts…** (asks first; on a job that has research and no drafts, **Redo the research…** can take its place), **Later**, **Pass ▾** |
| **Later** | **Bring back**, **Bring back and research**, **Pass ▾** |
| **Applied** | **Interview scheduled**, **Got an offer**, **They passed**, **I withdrew**, **I withdrew — keep as a backup** |
| **Interviewing** | **Got an offer**, **They passed**, **I withdrew**, **I withdrew — keep as a backup**, **Undo interview** |
| **Offer** | **I accepted this offer**, **Interview scheduled**, **They passed**, **I withdrew**, **I withdrew — keep as a backup**. See [When you accept an offer](#when-you-accept-an-offer) |
| **You passed** | **Undo pass**, **Change reason** |
| **They passed** | **Undo — they didn't pass**, **Change reason**, **This rejection was for a different job…** |
| **Withdrew** | **Undo withdraw**, **Keep as a backup** |
| **Backup** | **Back in play**, **Pass ▾** |

A job [in the queue](#the-queue) shows **Take out of the queue** in place of the buttons that start research or drafts, and of **Bring back**.

A speculative job says **I sent it** where another job says **I applied**, and has it from **New** on, before any research of its own. A job that findajob is researching, or that is a duplicate, has no buttons.

**Pass** is a separate choice from the rest: it removes the job with a reason. findajob records the reason for the weekly rule suggestions and for the learning trial (see [Similar to jobs you turned down](#materials-on-the-job-page)); it does not change the next day's scores by itself. It is not offered while research runs.

**Interview scheduled** also writes interview-prep materials in the job's folder. When your monthly budget is used up, it only records the interview, and you can start the notes later. On a job findajob hasn't researched, it only records the interview; see **Interview prep** under [Materials on the job page](#materials-on-the-job-page). **They passed** records why in the reason list; the reason you record there doesn't count the way your own passes do: it never feeds rule suggestions or counts as a turned-down job. The buttons in the table that start with **Undo** take a move back.

### When you accept an offer

On a job at Offer, choose **I accepted this offer**. findajob shows three things it can do for you. All three are ticked. Untick anything you don't want.

- **Pause my search.** findajob stops looking for new jobs and sending reminders until you resume. A search that is already running finishes first, so it can still add jobs. If your search is already paused, there is no box. See [Pausing your search](#pausing-your-search).
- **Mark your other open applications as Withdrew.** Open applications are the ones at Applied, Interviewing or Offer. **Show them** lists each one before you decide. This only updates findajob. It does not tell the employers, so let them know yourself. Jobs in Backup are not changed.
- **Archive the jobs still waiting.** These are the jobs waiting for you to decide and the jobs with research or drafts ready, however old they are. Their files stay saved. Jobs you saved for later stay where they are.

Accepting also empties [the queue](#the-queue), whatever you tick, so nothing waiting starts afterwards. Those jobs keep their status and files.

Choose **Yes, I accepted**. The job now says **Offer accepted**, and its page shows what findajob did. findajob sends no phone notices for this.

Sometimes not every step works. The page then says which one and how to finish it yourself. An application is left alone if it changed while findajob was working, or if findajob is still working on it. If the offer itself is moved or archived while findajob is working, findajob leaves the rest alone. If the offer could not be marked as accepted, the page says so.

To take things back:

- **Your search:** **Resume your search**.
- **Withdrawn applications:** **Undo withdraw** on each job's page. There is no undo for all of them at once.
- **Archived jobs:** **Undo this sweep**, on the result or on the Archived list in All jobs. You can also use **Bring back** on one job.
- **The accepted mark:** **I didn't accept this offer**. It only removes the mark. Your search, your applications and your archived jobs stay as they are.

### Hide jobs like this

**Hide jobs like this…**, on the job page and on the deck, opens a small sheet with two choices:

- **Hide titles like '<words>'** — block a title pattern before the AI scores anything. The sheet suggests the words from the job's title and, under **Advanced**, the pattern, which you can edit. A new job whose title matches scores 1 with no AI call. The rule is saved to `config/prefilter_rules.yaml`.
- **Describe what to avoid** — write a short sentence, such as "Reject roles requiring on-call rotation.", that is added to the *Excluded Categories* section of your profile. The AI scorer reads it for every job.

If a title rule would also hide jobs like the good or strong matches on your list, or more than half of the jobs found so far (with at least 20), findajob shows that first. Choose **Hide them anyway** to save the rule, or **Cancel** to go back with nothing saved.

If the rule can't be saved, the page says why. A saved rule applies to jobs scored from then on; it doesn't re-score this job or the jobs already in your lists. A title rule you added yourself appears on Learned with an **Undo**. If you add a rule you had narrowed, it hides all matching titles again.

### Your reject reasons

Onboarding writes your own reject reasons, in your words, to `config/reject_reasons.yaml`; edit them at `/settings/reject-reasons/`. Reasons are fixed labels so they can be counted and charted over time. When that file is missing or lists no reasons, the Pass menu uses these ten defaults:

1. **Not relevant** — the role isn't the kind of work you're after.
2. **Skills Mismatch** — title matches, but the actual stack or domain doesn't.
3. **Geography** — unworkable location.
4. **Compensation** — published band is below your floor.
5. **Company Not a Fit** — ethical, cultural, or trajectory objection.
6. **Stale/Closed** — posting is dead.
7. **Already Applied** — duplicate of one you've already sent.
8. **Not a good fit** — findajob rated it low and you agree. Passes from before this label changed keep the old name, "Low Fit Score", and still teach findajob the same thing.
9. **Company passed** — the company turned you down; the default reason when you record that a company passed.
10. **Other** — free-form; pair with a note.

The Pass menu sorts the fit reasons by how often you've used them, most-used first, and always puts **Already Applied**, **Stale/Closed**, **Company passed** and **Other** last.

If the reason you want isn't here, use *Other* and put the detail in your notes.

The list is editable. Open **Settings** in the Setup menu (`/settings/reject-reasons/`) to add, remove, or rename entries. Changes apply on the next page load — no container restart needed. Tick **title-signal** for reasons that mean the scorer misread the job title (e.g., "Skills Mismatch", "Wrong Domain") — those reasons feed the weekly analysis that proposes hide-titles rules.

Under each reason the page asks: *When you pick "…", what are you saying no to?* Answer **The kind of job** when similar jobs should score lower, **The company** when it is that employer you don't want, or **Just this posting** when the reason says nothing about the role or the employer — location, pay, or a posting that had closed. The answer tells the learning trial (see [Similar to jobs you turned down](#materials-on-the-job-page)) what it may learn from that reason. The ten default reasons come with answers already filled in. A reason you add has none until you pick one; until then the page shows "Answer this so findajob knows what to learn from it." and findajob learns nothing from that reason.

A reason you remove from the taxonomy doesn't break older rejections that used it — the You passed list shows historical entries even if the reason no longer appears in the current list.

---

## What happens when you research a job

Prep is the heaviest AI step: it researches the company, writes a tailored resume and cover letter, and drafts the outreach messages, each with an AI model chosen for that step. You pick the model for each step at **Settings → Models** (`/settings/models/`), where each step shows an estimated cost per use when one is available, and a change applies from the next call for that step, so a prep that is already running can use the new model at a later step. For what prep adds to your monthly spend and how to cap it, see [`getting-started/cost.md`](getting-started/cost.md).

Prep runs in two phases in the background. **Research it** runs Phase A (company research, briefing, fit analysis), and an ntfy notification arrives when the briefing is ready (~3–5 minutes). The job then waits at Briefing ready. Read the briefing on the job's page, then click **Write my application** to run Phase B (resume, cover letter, recruiter critique, outreach drafts), or pass on the job. **Redo my drafts…** and **Bring back and research** (on a later job) run both phases in one go.

**Redo the research…** runs Phase A again on a job that has research but no drafts. Your current research stays until the new research is ready, and it stays if the run fails; the job then goes back to where it was. The new research replaces the old, with any edits you made to it. The button doesn't show on an outreach job, on a job that also has interview notes, a study guide, flashcards or a podcast, or when findajob can't open the job's folder.

If a phase doesn't complete within an hour, the job returns automatically: a stuck Phase A returns to your new matches, and a stuck Phase B returns to Briefing ready with its briefing kept, so you can try again.

### The queue

findajob works on three jobs at a time. Ask for another and it waits in line, labelled **Queued**, then starts by itself. Its page and its row say how many are ahead of it. **Take out of the queue** removes it and changes nothing else.

If your monthly budget or your AI credit runs out, the jobs in line are labelled **Waiting** and do not start by themselves. (Without credit, a job that needs only free models may still start.) When there is budget or credit again, start them with the button on the job's page or above the Researching list.

**Redo my drafts** in the queue keeps your current drafts until it starts. If you edit and save one of them meanwhile, findajob takes the job out of the queue so your changes are kept. Making a podcast episode for the job does the same, and a redo never starts while an episode is being made. **Redo the research** in the queue keeps your current research until the new research is ready. If there are drafts by the time it starts, findajob takes the job out of the queue instead and deletes nothing.

If a waiting job can't start because its saved job description is unusable or something went wrong, findajob takes it out of the queue and sends a phone notice. It does the same with a redo when it can't open the job's folder, when a job without drafts now has interview files, or when drafts have appeared on a job queued for **Redo the research**. This happens before the job starts, so nothing you made is deleted. A **Redo my drafts** that fails while it is starting is different: your old drafts may already be gone, and you get the usual "Prep failed" notice.

**Output:** a folder under `companies/{Company}_{AbbrevTitle}_{YYYY-MM-DD}_{HHMMSS}/` containing the files below. `{Prefix}` is the name prefix onboarding set from your name, and `{stamp}` is `YYYYMMDD-HHMMSS`:

| File | What it is |
|---|---|
| `{Prefix} Resume - {Company} - {Title} - {stamp}.md` | Tailored resume (your master resume reshaped for this posting) |
| `{Prefix} Resume - … .docx` | Same, converted to Word for submission |
| `{Prefix} Resume Changes - … .md` | What the tailor changed against your master resume. Every quoted passage is checked against the two resumes; a line marked `[UNVERIFIED]` quotes text that was not found, so do not rely on it |
| `{Prefix} Cover - … .md` and `.docx` | Cover letter, voice-calibrated against your writing samples. If some sentences may still sound machine-written, the job page lists them under the cover letter so you can rewrite them before you send it |
| `{Prefix} Briefing - … .md` and `.docx` | Notes on the company — recent news, culture, known fit issues — plus the fit analysis (written in Phase A) |
| `{Prefix} Critique - … .md` | Recruiter critique of the tailored resume |
| `{Prefix} Outreach to {Contact} - … .txt` | Drafts for messaging LinkedIn connections at the company |
| `JD - {Company} - {Title}.txt` | JD snapshot from ingest (so you don't re-fetch the URL) |
| `Review Checklist - {Company} - {Title}.md` | Items to check before you send |

**Viewing materials:** the job's page (`/jobs/<fingerprint>/`) renders everything inline — Markdown is styled, the JD is linked, `.docx` is offered as a download. You don't need to sync or copy anything. If a tailored resume contains text from a master-resume section you marked "not for submitted resumes", the job's page shows an alert that lists it; edit the resume and the warning goes away.

---

## Later, Backup and company passes

**Later** holds jobs you didn't want to reject: the role is good but you're interviewing somewhere else, the pay wasn't disclosed and you want to see if a similar listing surfaces, or the company is a "yes, but only if another option falls through." **Bring back** returns a job to New, and **Bring back and research** also starts Phase A. **Later is not rejection.** Your later jobs never feed back into the scorer's training.

**Waitlist resurface:** when an active application at the same company ends in rejection or withdrawal, ntfy fires a notification pointing back at the later job. ("You waitlisted *Acme — Ops Lead*. Your *Acme — Site Manager* application was just rejected. Reconsider?")

**Backup** holds jobs you withdrew from but might revisit if your other opportunities fall through. **I withdrew — keep as a backup** (on an applied or interviewing job) puts a job there instead of on the Withdrew chip, which is for applications you have closed out. **Back in play** restores the job to its prior stage (usually Applied or Interviewing). **Backup is not rejection.** Your backup jobs never feed back into the scorer's training.

**They passed** (a company's no) keeps the job's folder with your other application materials. **Undo — they didn't pass** moves the job back to the stage it had before (usually Applied) and takes away the marker file, and **Change reason** edits the reason. A company's rejection does not count as one of your own rejections when findajob learns from the jobs you turn down. The default reason is "Company passed"; for a company that went quiet, record "Other" with a note.

**You passed** lists every rejection from you. Useful for catching patterns: if `Skills Mismatch` is spiking, the profile's wrong; if `Geography` is spiking, the search queries are.

---

## Auto-detected company rejections (`/board/rejections-review/`)

When Gmail integration is configured, a background scan runs every 30 minutes against your inbox looking for company rejection emails (Greenhouse, Ashby, Lever, Workday-style, and in-house ATS senders). Hits are matched against your active applications and surfaced as a review queue — **never auto-applied**. You confirm with one click and the job moves to They passed the same way the button on its page does. The page is titled **Is this a rejection?** and shows each email as a card with the company and job it matched.

**Where to find it:**

- Next steps shows each pending email as a card, **Help findajob learn: is this a rejection?**, with the buttons below acting in place.
- Learned's **Emails you confirmed** card has an **Answer** button when emails are waiting.
- Or navigate directly to `/board/rejections-review/`.

**Per-card actions:**

- **Yes, it's a rejection** — marks the matched job as They passed. findajob checks the job first: an outreach-only job, or a job that is no longer waiting on a reply, is not recorded, and the page asks you to choose the job or says the job has moved on.
- **No** — says "this isn't a rejection." The job's stage stays put; the suggestion is archived.
- **Different job…** — opens a list of your applications waiting on a reply; choose the right one if the matcher picked the wrong row (e.g. a duplicate application at the same company), then **Record rejection**.
- **Applied outside findajob** — says "this is a real rejection, for a job findajob doesn't track" (you applied on the employer's own site, for example). The email leaves the list and no job changes. It is not counted as **No**. Like **No**, it has no undo.
- **Show the email** — opens an excerpt of the email.

Rows that the matcher couldn't automatically link to a current application show as unmatched cards — "findajob couldn't tell which job this is about." **Yes, it's a rejection** is hidden; **Different job…**, **No** or **Applied outside findajob** are the paths. The most common cause is **company-name aliasing**: the name the email goes by doesn't match the company name stored for the job (the page doesn't show the sender; the excerpt under **Show the email** does show how the company names itself). To fix, add an entry to `config/company_aliases.yaml` via the `/config/` editor (the matcher reloads on every scan — no redeploy):

```yaml
# alias-or-display-name: canonical-DB-company
cobot: collaborative robotics
```

**Caveats:**

- **LinkedIn doesn't relay rejection emails** — applications submitted via LinkedIn's apply-on-LinkedIn flow get application receipts but not company-side rejections. This is a structural coverage gap, not a detector flaw. For LinkedIn-applied jobs, manual flips remain the path.
- **HTML-only senders** (some Microsoft / Oracle / Smartrecruiters templates) are handled by a fallback parser; if a particular sender shape produces empty bodies, you'll see it in the pipeline log and the suggestion just won't surface — log a follow-up issue.
- **Confirmed and dismissed rows are kept** as a dedup log so re-running the scan doesn't re-suggest the same email. They don't appear in the queue.
- **Already-handled rejections** (you already marked the job as passed by the company before the detector caught up) are skipped silently, so the review surface stays focused on actionable rows.

---

## Materials on the job page

Everything prep writes is on the job's page, under the step that made it, and renders inline: Markdown is styled, the JD is linked back to the original posting URL, and `.docx` files are offered as downloads. Each folder file also has an address of its own under `/materials/<fingerprint>/<file>`, which **Read** opens as a plain read view with **Back to the job**. All served locally. `/materials/` and `/materials/<fingerprint>` themselves redirect, to the Ready for you list and to the job's page.

**Briefing gate:** a job waiting at Briefing ready (Phase A done) shows **Write my application**, which runs Phase B, next to **Pass ▾**, which asks for a reason and removes the job the same way a pass anywhere does, so it still counts as a job you turned down. A job whose decision window ran out shows Briefing ready again, with its briefing kept and the same buttons.

**Similar to jobs you turned down:** under a job's header, a line such as "Similar to 3 jobs you turned down." can appear. It means findajob found this job resembles jobs you rejected, or comes from a company you rejected. Click **Why?** to see up to three of them, by title and company; the list names only jobs you turned down. Interviews and offers count the other way:

- An interview or an offer on a similar job counts in this job's favour, an offer more than an interview, so a job that resembles both rejected jobs and jobs that led to interviews is less likely to carry the line.
- A company's no after an interview still counts in the job's favour, a little less than an interview without one. A company's no before any interview changes nothing.

By default this is a trial: it changes no score and moves no job, and the line is only a note. The weekly feedback message may say how many new jobs the trial would have ranked lower, and for which reason; these outcomes can change both. The operator can switch the trial on (`FINDAJOB_LEARNED_ADJUSTMENT=on`, see [`config-reference.md`](operations/config-reference.md)). A job that looks like jobs you passed on is then ranked lower, shows the tag "Ranked lower: looks like jobs you passed on" and has a **No, this one's fine** button that puts it back. After you undo a pass, change a reject reason or tap **No, this one's fine**, the other jobs' scores catch up a short time later. A new pass counts from the next nightly run.

**Interview prep:** when you mark a job as Interviewing, findajob generates an interview-prep document in the folder — company background, likely question themes, and talking-point prompts tailored to the role. If a recruiter sends updated panel details or you want a fresh pass, click **Redo the prep pack** on the Interviewing step to regenerate it (it asks first).

**If you applied without research:** findajob has to research the company before it can prepare you, so **Interview scheduled** starts nothing and spends nothing. The Interviewing step says what one click pays for: the research, your interview notes, a study guide and flashcards, and a podcast episode when podcasts are set up. Click **Research the company and write my notes**. It needs the job description (an outreach job does not); if that is missing, the page has a box to paste it. It shows no amount; [Spending](#spending-spending) shows what it cost afterwards. The research is saved before the notes are written, and your files stay as they are. If the notes fail, **Write my interview notes** finishes the job without paying for the research again. If the research fails or a restart stops it before it is saved, a new try starts the research from the beginning and costs money again. When every model the click uses is free and no podcast is made, the page says nothing about cost. An outreach job whose research you approved uses that research at no research cost.

The Interviewing step also builds study materials. **Write the study guide** and **Make flashcards** build a condensed study guide or a flashcard deck from the prep you already have (they show once the research and the interview notes are there), without re-running the full interview prep. Once a deck exists you can study it in the browser on the same page.

With `GEMINI_API_KEY` set, the page also has a **Listen** section. It generates conversational audio from your briefing and interview prep, so it works once interview prep has run.

---

## Learned (`/learned/`)

Learned keeps the record of what findajob has learned from your choices; its questions show up in Next steps. Five cards:

- **Is the match working?** — one sentence on whether your stronger matches have led to more interviews, with **Details** (see below).
- **Why you passed** — the reasons you gave most, with **See all** for the full list of jobs you passed on.
- **Rules in use** — every rule that hides jobs, each with an **Undo**. Rules you added yourself with **Hide jobs like this…** are tagged "You added this" and have an **Undo** too. Undo stops hiding new jobs like it; jobs it already hid stay hidden. When findajob has checked a few of the jobs a rule hid and some looked like good matches, the rule says so, with **Show these jobs again** (removes the rule and brings those matches back) and **Keep hiding them**; the Undo confirm tells you how many come back. When findajob can, it also offers **Show only the ones like the good matches**. A rule you narrowed this way says which titles it no longer hides. **Hide those jobs too** undoes it. Jobs already on your list stay there.
- **Companies found for you** — the companies the weekly company search suggested.
- **Emails you confirmed** — how many company rejections from your inbox you confirmed, with **Answer** when some are waiting.

### Is the match working? (`/board/score-check/`)

**Details** on the first card opens a read-only page titled **Is the match working?** that compares your match scores with what happened to your applications. It uses only findajob's own records, makes no AI calls and sends nothing anywhere.

It counts the jobs you applied to that have an answer: an interview, an offer, a rejection, or no reply after 30 days. The page opens with one sentence, followed by "Based on N applications with an answer.":

- **Yes** — your stronger matches have led to more interviews.
- **No clear difference yet** — stronger matches haven't clearly led to more interviews than weaker ones.
- **Not so far** — your weaker matches have led to more interviews.
- **Not enough answers yet** — there isn't enough to say.

Under **Details**, one line per group of matches gives the jobs with an answer, and the interviews and offers among them. The groups are Weak or fair matches (score 6 or lower), Good matches (7), Strong matches (8) and Very strong matches (9–10). An offer also counts as an interview. A group with fewer than five answered jobs reads "not enough answers yet". When any are waiting, a last line says how many applications are still waiting to hear back.

An application you withdraw before the company answers is no longer counted as "no reply", even if it was counted before. This matters when you [accept an offer](#when-you-accept-an-offer) and withdraw many applications at once.

**When it has nothing to show:** the page says "Not enough answers yet" until you have at least 30 answered applications, at least five interviews, and at least two of the groups above with five answered jobs each. A new instance, or one with few applications, stays on that sentence; it fills in as more applications get a reply or go 30 days without one.

---

## Spending (`/spending/`)

Spending shows what findajob's AI work has cost, each figure as your AI provider charged it: **This week**, **This month so far**, **Likely this month** (if the last seven days' pace keeps up) and **Credit left**. When your monthly budget is nearly or fully used, a notice says so with **Change budget**; with no budget set the page offers **Set a budget**. **Cost per job** lists the 20 most recent jobs researched for you, each with a **What it paid for** disclosure, and says what researching and writing a job usually costs. Checking each new job costs a little too; that is in the totals, not in the list. A job that was researched can also show **Checking your rules** in **What it paid for**. For what findajob adds to your monthly spend and how to cap it, see [`getting-started/cost.md`](getting-started/cost.md).

---

## Pausing your search

**Setup → Settings → Pause search** (`/settings/pause/`) stops findajob's scheduled work when you want a break or have found a job. While the search is paused, findajob doesn't look for new jobs or new companies and doesn't send reminders or summaries, so it spends nothing on its own. A search already running finishes first, so it can still add jobs. You can also pause when you [accept an offer](#when-you-accept-an-offer).

Some work keeps going. findajob still checks your email for rejections, and you can still research a job or prepare for an interview; those still count toward your monthly budget. **Search now** is not available while paused: the Decide page says the search is paused and offers **Resume search**.

Next steps shows **Search paused since <date>.** with a **Resume search** button. **Resume search** turns the scheduled search back on, and the page says when the next search runs. If findajob can't resume, it says so; try again in a minute, and if it still fails, ask whoever runs findajob for you to check [troubleshooting](troubleshooting.md).

## The Setup menu

**Setup** in the top bar holds everything that isn't a daily page: **Add a job** (`/ingest/`), **Your profile and search files** (`/config/`), **Settings**, **Archive old jobs**, **Spending**, **Tools**, **Help** (these docs) and **About**, which shows the version you run, what is new in it and a link to Help. The bell next to it lists notifications.

**Archive old jobs** (`/settings/archive-old/`) clears out jobs that have waited a long time. Type a number of days (30 to start), and the page counts the jobs found that long ago in each of three lists: **Waiting for you to decide**, **Ready for you** and **Later**. The first two are ticked and Later is not. **Archive ticked jobs** archives them all as one sweep. An archived job keeps its documents and history, stays out of your lists and comes back with Bring back. **Undo this sweep** brings back the whole sweep, from the result on that page or from the Archived list on All jobs. findajob never archives a job it hasn't looked at yet, a job it's researching right now, or a job you've applied to, passed on or withdrawn from, or that the company turned down.

When you [accept an offer](#when-you-accept-an-offer), findajob can archive the jobs in the first two lists for you, however old they are.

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
   - **Approve kept cards** — each kept card becomes a speculative job, ready for prep, and you land on Next steps. Trashed cards are dropped silently.
   - **Regenerate** — re-runs the synthesizer (briefing is preserved on retries to save the expensive Deep Research call). Status page polls again.
   - **Trash** — drops the whole submission. No rows are written.
6. Approved jobs show in your New list. Research them just like a real job. The cover letter and outreach draft will be written in cold-outreach mode automatically (acknowledges no posting exists, leads with hiring-signal from the briefing, ends with a low-pressure ask).
7. Send the outreach. Then click **I sent it** on the job's page (it replaces **I applied** for speculative jobs). The transition is recorded the same way a normal application is.

**Costs:** about $1 per speculative submission, almost all of it the Perplexity Deep Research call: 7 submissions on one instance in May 2026 had a median of $1.08, and the most expensive cost $1.30 ([`getting-started/cost.md`](getting-started/cost.md#per-operation-costs)). The form soft-warns you if you've already submitted today; there's no hard cap.

**Failure modes:**
- If research fails (AI error, rate limit), the status page shows the error with **Retry** and **Trash** buttons. Retry skips the briefing call if it already succeeded; only the cheaper synthesis step re-runs.
- If the process stops unexpectedly (server restart), the watchdog surfaces a retry option within 10 minutes instead of leaving the status page polling forever.

**Speculative rejections don't affect your scorer:** passing on a speculative job never feeds filter proposals or the learning trial, so synthesizer guesses can't distort your future recommendations.
