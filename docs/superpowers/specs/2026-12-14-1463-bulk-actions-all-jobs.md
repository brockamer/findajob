# Bulk actions on All jobs (#1463)

## Intent

On All jobs (`/jobs/`) the user acts on one job at a time. Passing on ten jobs in "Ready for you" means
ten trips to ten job pages. The list should let the user tick several jobs, or every job in the view, and
apply one action to all of them, with the same rules a single action follows.

## Goals

- Tick rows on any All jobs view, or every job in the view, and apply one action to the ticked jobs.
- Each job goes through the same `request_*` gate as the single action. A job the gate refuses is
  skipped and named; the rest still apply.
- One plain result line: how many jobs changed, which were skipped. The list keeps its view, search,
  filters and sort.
- A confirm before a large batch.

## Non-goals

- Undo for a whole batch. Each job keeps the undo its own page offers. No follow-up issue unless a real
  need shows up (maintainer, 2026-12-14).
- Batch actions that start work or spend money (Research, Write my application, interview prep).
- Bulk actions on Next steps or the new-matches deck.

## Anti-goals

- A second gate. The batch function holds no stage logic: it calls the existing gates and counts their
  outcomes. Nothing writes a stage, `feedback_log`, a folder or `archived_at` outside them.
- A crafted request that reaches a job the view does not show (an archived job from a non-Archived view,
  a duplicate, another view's job).
- A flood of phone notices from one batch.

## Approaches

| | Approach | Trade-off |
|---|---|---|
| **A (chosen)** | A tick box per row, plus "Select all {n} in this view", which sends the view's own state; the server reads the view's list again. Ticked fingerprints are kept only when the view holds them. | Works past the 50-row page and past the form parser's 1000-field limit. The server, not the page, decides which jobs a "select all" means. |
| B | Only loaded rows can be ticked (client-side select-all). | Fails "all rows in the current view" for any view longer than one page. |
| C | Whole views only, no per-row ticks. | Fails "select several rows". |

The maintainer picked A on 2026-12-14.

## Decisions (maintainer, 2026-12-14)

1. **Actions per view.** "Not a fit" is a Pass reason, not its own action. A bulk Pass takes one reason
   for the whole batch, from the same reason chips the job page shows. Each view's bar offers:

   | View | Actions |
   |---|---|
   | All, New, Ready for you, Check this one, Fair matches, Weak matches | Later, Pass, Archive |
   | Later | Pass, Archive |
   | Applied, Interviewing, Offer | I withdrew, Archive |
   | Backup | Pass, Archive |
   | You passed, They passed, Withdrew | Archive |
   | Archived | Bring back |
   | Researching | none (no tick boxes) |

   The gates map: Later → `request_waitlist`, Pass → `request_reject`, I withdrew → `request_withdraw`,
   Archive → `request_archive`, Bring back → `request_unarchive`. On a mixed view (All), a job a gate
   refuses (for example Later on an applied job) is skipped and named like any other refusal.
2. **Learning.** A bulk Pass writes `feedback_log` for each job exactly as a single Pass does: each job
   is the user's own call. The confirm says findajob learns from each one.
3. **Notices.** Pass and Withdrew each send a "waitlisted jobs at <company>" notice today. A batch sends
   at most one per company, after the batch, through a keyword on the gate, not a bypass.
4. **Undo.** Out of scope (see Non-goals).
5. **Confirm.** Any batch of more than 10 jobs, and any Pass of 2 or more jobs.
6. **Cap.** 500 jobs per batch. A larger selection changes nothing and says so.
7. **Strings.** Approved by the maintainer, with one rule: every count has a singular form ("1 job",
   "1 selected"); "1 jobs" never appears. One helper builds them, tested in both forms.

## Words (approved 2026-12-14)

`{n}`, `{title}` and `{reason}` are filled in; every count uses the singular at 1.

- Row box, for screen readers: `Select {title}`
- Header box: `Select all shown`
- When the view has more jobs than are shown: `Select all {n} in this view`
- Bar: `{n} selected` · `Later` · `Pass ▾` · `I withdrew` · `Archive` · `Bring back` · `Clear`
- Confirms: `Pass on {n} jobs as "{reason}"? findajob learns from each one.` ·
  `Move {n} jobs to Later?` · `Archive {n} jobs? You can bring them back from Archived.` ·
  `Mark {n} jobs as withdrawn?` · buttons `Yes, do it` / `Cancel`
- Results: `Passed on {n} jobs.` · `Moved {n} jobs to Later.` · `Archived {n} jobs.` ·
  `Marked {n} jobs as withdrawn.` · `Brought back {n} jobs.` · nothing changed: `No jobs changed.`
- Skipped: `{n} skipped because they changed or findajob is working on them: {title}, {title}… and {n} more.`
  (one job: `1 skipped because it changed or findajob is working on it: {title}.`), at most 5 titles named.
- Over the cap: `You can change up to 500 jobs at once. Narrow the view and try again.`

Added on 2026-12-14 with the plan (approved):

- Already in the target state, after the changed sentence, only when above 0: `{n} were already there.` (one: `1 was already there.`)
- Locked database part-way, last: `{n} not changed because findajob is busy right now. Try again in a minute.` (one: `1 not changed because …`)
- Bring back confirm: `Bring back {n} jobs to your lists?`
- Skipped, all names fit: `{n} skipped because they changed or findajob is working on them: {title}, {title}.`
- Skipped, no title readable: `{n} skipped because they changed or findajob is working on them.` (one: `1 skipped because it changed or findajob is working on it.`)

Any string not in this list goes to the maintainer before it ships.

## The how, as decided

- **One batch function** in `findajob.actions`: given the action, the reason and the fingerprints,
  it calls the matching `request_*` gate once per job and returns the counts and the refused
  fingerprints. It has no stage logic of its own.
- **One route**, `POST /jobs/bulk`, a plain form post (classified in `PLAIN_FORM_ROUTES`), behind the
  cross-site middleware like every unsafe route. It parses the list's state from the form through
  `ListState.parse`, resolves "select all" from that state, keeps ticked fingerprints only when that
  view holds them, refuses an action the view does not offer, and maps the batch result to a 303 back
  to the same list URL with the result in fixed, validated parameters.
- **The result line** is built from fixed words, numbers in range and the skipped jobs' own titles
  read from the database, never from echoed text.

## Left to the builder

- The tick-box and bar mechanics (the page already uses Alpine.js and a small `all_jobs.js`), so long
  as rows that "Show more" adds work the same as the first page and no form is nested in another.
- How the batch handles a locked database part-way through, within the rule that every write still
  goes through a gate and the result line tells the truth. Any new words for it go to the maintainer.
