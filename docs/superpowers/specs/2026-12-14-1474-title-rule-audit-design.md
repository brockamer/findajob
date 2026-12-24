# Check title rules against the jobs they hide (#1474) — design

Status: design approved by the maintainer's coordinator, 2026-12-14. Issue: #1474.

## Intent

A Stage-1 title rule (`config/prefilter_rules.yaml` `hard_rejects`) gives a job score 1 with no LLM call
(`src/findajob/scorer_prefilter.py`). The user never sees those jobs, and nothing ever checks a rule against
them. Rules are written at onboarding from the user's "Not open to" answers, and the wording loses
qualifiers: "Not open to: fundraising roles" becomes `\bdevelopment\s+director\b`, which also hides
"Community Development Director". A rule like that hides wanted jobs silently and for good.

This feature lets the job scorer look at a few of the jobs each rule hides. When a rule keeps hiding jobs
the scorer thinks are good matches, findajob tells the user in plain words, and one click removes the rule
and brings those jobs back.

## Goals

- Every triage run checks a few title-rule rejects with the job scorer, at a small, bounded cost.
- A rule that keeps hiding good matches is shown to the user on Next steps and on Learned.
- One click removes the rule (whatever wrote it) and returns the checked good matches to the list, at no
  extra cost.
- The check never changes a job's score or stage, never writes `feedback_log`, and never reaches the
  board, unless the user removes the rule.

## Non-goals

- Narrowing a rule. Removal only, plus "Keep hiding them". Narrowing is a Low follow-up issue (see
  Follow-ups).
- Re-scoring the other jobs a removed rule hid. That spends the user's money on a click; not now.
- Checking excluded-employer rejects, location-gate rejects (score 2) or Stage-2 defaults. Title rules
  only.
- A setting for the sample size, the threshold or the window.

## Anti-goals

- The check must never take free-mode calls or spend from real scoring. It runs after real scoring and
  stops at the first pause. In free mode it runs on the free model, as real scoring does, and uses at most
  5 calls of the provider's free daily allowance per UTC day, however many runs that day has.
- No score, regex or rule internals in user-facing text.
- No second removal gate. Removing a title rule goes through one gate, from every surface.

## Constraints

- Every LLM call goes through `findajob.llm.openrouter.complete()`; the cost goes to `cost_log` through
  `findajob.cost_tracking.log_call`, with the model the transport reported (`CompletionResult.model`).
- Free mode and the spend ceiling are enforced inside `complete()` (`FreeModelsPaused`,
  `LLMSpendCeilingExceeded`). The audit catches both and stops for the run.
- Migrations are append-only: the new tables are migration `0028`.
- The board's floor is `findajob.actions.DASHBOARD_SCORE_MIN` (7). Import it; do not copy the number.
- Unsafe routes are classified for the HTMX guard (`tests/test_web_htmx_guard.py`).
- The scheduler-driven daily run keeps working when any part of this is missing or fails: an audit error
  is logged and swallowed, never a triage failure.

## Approaches considered (decided 2026-12-14)

Evidence: on a synthetic profile with four qualified "Not open to" lines, the default scorer gave 1 to all
four truly excluded jobs and 7–9 to three of four wanted jobs that an over-broad rule would hide. The
fourth ("Executive Director, Public Policy" against "Not open to: executive director roles at
nonprofits") scored 1: the scorer misread the line the same way the rule did. On a mature instance a
rule set can hold over a hundred rules and hide a few dozen jobs a day; one check costs about $0.0005 on
the default scorer model.

1. **How many to check.**
   - **Chosen: up to 5 checks per run, at most 1 per rule, least-checked rules first.** Every rule that
     fires gets checked within days, and the cost is bounded at 5 scores a run (about 8¢ a month on the
     default model).
   - Rejected: a flat 2% of the run's rejects (the issue's first idea). At a few dozen rejects a day over
     a hundred rules, that is under one check a day, so a narrow bad rule waits many months.
2. **Remove or narrow.**
   - **Chosen: remove only, plus "Keep hiding them".** A user who wants a narrower rule removes this one
     and uses the existing "Hide jobs like this" on a job.
   - Rejected for now: narrowing. The only exception mechanism, `context_suppressors`, applies to every
     rule, so an exception for one rule un-hides jobs other rules meant to drop, and a machine would have
     to write the pattern.
3. **What comes back on removal.**
   - **Chosen: the checked good matches return with the score they already got, at no cost.** New jobs
     stop being hidden from the next run.
   - Rejected: re-scoring the rule's other hidden jobs. It spends the user's money on one click.
4. **The removal gate.**
   - **Chosen: widen the one gate, `findajob.user_rules.request_remove_title_rule`, to remove a title
     rule from any category.**
   - Rejected: a second gate for flagged rules. Two gates for one action drift apart, and AGENTS.md
     forbids it.

## Design

### Which jobs are checked

During Phase 2 of `findajob.triage.orchestrator`, collect the ids of the jobs this run gave a Stage-1
title reject: `scored_by == "prefilter_stage1"` from the prefilter's title branch. Exclude the
excluded-employer branch and the "LLM validation failed; hard-reject title pattern matched" fallback.
Exclude synthetic jobs.

For each, find the rules that hide it. Test each `(category, pattern)` from
`config_loader.load_hard_reject_patterns()` against the title on its own, and apply the same
`context_suppressors` the prefilter applies.

- Only a job hidden by **exactly one** rule is a candidate: removing that rule is what would un-hide it.
- The job must also reach the LLM once that rule is gone. It must not come from an excluded employer, must
  pass the location gate, and must have a usable JD (`jd_is_usable`). Otherwise removing the rule would
  still leave it hidden, or score it 5 by Stage 2, and the check would measure nothing the user could get
  back.
- `spam` is not exempt by name: a spam rule's rejects score low and never flag.

From the candidates, pick at most one per rule, up to the run's allowance:

- **Paid scorer:** 5 per run.
- **Free scorer** (the scorer's resolved model, `model_resolver.resolve("job_scorer")`, is a `:free` id):
  5 per UTC day, the day the free allowance resets on (`free_mode.next_utc_midnight`). The allowance is 5
  minus the free-model calls the check made since 00:00 UTC, never below 0. Every call counts, whether or
  not its answer was usable, so the count reads the check's `cost_log` rows, not the stored checks. A
  second run on the same day finds fewer, or none.

The picking order:

- Rules with the fewest checks in the last 90 days go first; ties are broken at random.
- A rule with 6 or more checks in the window and no good match rests (is not picked).
- Within a rule, the job is picked at random.
- Tests inject the random source.

### When the check runs

After Phase 2 and the null-score retry, under the same `paused` and `offline` flags: no check while
scoring is paused or the network is down. Each check runs one at a time. At the first `FreeModelsPaused`
(any reason), `LLMSpendCeilingExceeded` or failure to save a call's cost row, the audit stops for the run and logs
`title_rule_audit_stopped` with `reason` (`cost_log_failed` when the cost row did not save), `job_id` and `checked` (the checks stored before the stop). Any other error on one job logs `title_rule_audit_error` and
the audit moves on to the next job. An error that escapes the audit is logged and never fails triage.

### The scorer call

The audit scores a job exactly as real scoring would, with the same candidate profile, target locations
and model resolution, but with neither the prefilter nor the "validation failed + title rule" fallback.
`findajob.scoring` gets one entry point for that (for example, `score_job` split into the prefilter step
and an LLM step the audit can call).

- An answer with no usable `relevance_score` (manual review, validation failure, null score, error)
  records no check result.
- The cost row is `log_call(..., operation="title_rule_audit", model=completion.model, cost_usd_override=…)`,
  on the job's id, success true or false as for a score.
- The Spending page labels the operation "Checking your rules".

### What is stored (migration 0028)

- `title_rule_checks`: one row per completed check.
  - `job_id`, `category`, `pattern` (the rule as stored, stripped), `audit_score` (1–10), `checked_at`
    (naive UTC, like other timestamps), `model` (the model the transport reported, from
    `CompletionResult.model`).
  - `audit_result`: the scorer's whole validated answer as JSON (the dict `write_score` takes). A restore
    writes this answer, so a restored job carries the scorer's real notes, likelihood and "why it matched",
    not the prefilter's "Hard reject" text.
  - Nothing here is read by scoring, the shadow loop, `rescore_all`, the null-score retry, `feedback_log`
    or `findajob.outcomes`.
- `title_rule_decisions`: one row per user decision on a rule.
  - `category`, `pattern`, `decision` (`kept` or `removed`), `decided_at`.

A rule is identified by `(category, pattern)`. A changed pattern is a new rule and starts clean. A rule's
latest decision also starts it clean: only checks after that decision count. So a rule the user kept is
flagged again only by new good matches, and a removed rule that comes back (re-added by "Hide jobs like
this" or a new onboarding run) does not inherit its old checks.

### When a rule is flagged

A rule still present in the file is flagged when, over its checks in the last 90 days that are newer than
its latest decision:

- at least 2 scored at or above `DASHBOARD_SCORE_MIN`, and
- those good matches are at least a third of those checks.

The numbers are module constants, with no setting. The flag is computed when a page reads it; it is never
stored.

### What "Show these jobs again" does

The card and the Learned entry post to routes that call `findajob.user_rules.request_remove_title_rule`,
the one removal gate, widened:

- **Any category.**
  - Rules in `operator_added` keep their current id (a hash of the pattern), so existing Undo links still
    work.
  - A rule in any other category gets an id hashed from its category and pattern.
  - A rule in `auto_added` with an applied `filter_proposals` row is removed through
    `findajob.filter_proposals.revert_proposal`, so that row says reverted and its old scores return.
- **The good matches come back.**
  - After the rule is gone, each job with a check at or above the floor for that rule (counted since the
    rule's latest decision) gets its stored `audit_result`, if:
    - it still has score 1 from the title prefilter;
    - the user has not acted on it (stage still `scored`);
    - `prefilter_score` against the rules and exclusions in force now (cache reset) would send it to the
      LLM. Another rule or an excluded employer added since the check keeps it hidden.
  - Each restore writes an `audit_log` row (`changed_by='title_rule_restore'`).
  - The restore runs inside the function that removes the rule, so every removal path restores:
    - the widened gate, for `operator_added` and setup categories;
    - `revert_proposal`, for `auto_added`. The existing suggested-rule Undo
      (`/board/filter-proposals/{id}/revert`) keeps calling it by proposal id, and the widened gate
      delegates to it.
  - The removal also writes a `removed` decision row.
- One `config_changes` row per removal, as today: `user_rule_undo` from the gate, `auto_tuner_revert` from
  `revert_proposal`.
- The answer to the user counts only the jobs that actually came back.

"Keep hiding them" writes a `title_rule_decisions` row, through its own gate function in
`findajob.user_rules` (for example, `request_keep_title_rule`).

### What the user sees

The rule's words come from `findajob.web.learned.rule_words(pattern, sample)`, with the good-match titles
as the sample: "Hides titles with “development director”" for a plain rule, or "Hides titles like
“Community Development Director”" for a hand-written regex. The pattern is never shown. findajob speaks as
"findajob", never "We".

**Next steps card** (a new kind, up to `PER_KIND_MAX` cards, then one summary card that opens Learned):

| Part | Text |
|---|---|
| Title | A rule may be hiding jobs you'd want |
| Line, n > 1 | {rule words}. findajob checked a few jobs this rule hid, and {n} looked like good matches. |
| Line, n = 1 | {rule words}. findajob checked a few jobs this rule hid, and 1 looked like a good match. |
| Buttons | **Show these jobs again** (primary) · Keep hiding them |
| After Show, n > 1 | Done. New jobs like these will show again, and the {n} good matches are back on your list. |
| After Show, n = 1 | Done. New jobs like these will show again, and the good match is back on your list. |
| After Keep | OK, they stay hidden. findajob will ask again only if more good matches turn up. |

{n} in "After Show" is the number of jobs that actually came back. When none came back (the user had
already acted on them), the second clause is dropped: "Done. New jobs like these will show again."

**Learned › Rules in use.** A flagged rule appears here whatever wrote it. A setup rule appears only while
it is flagged. Under the rule's words:

- n > 1: "May be hiding jobs you'd want: {n} looked like good matches."
- n = 1: "May be hiding jobs you'd want: 1 looked like a good match."

The same two buttons follow.

**Undo on Learned (an existing user rule).** The confirm text (`MY_UNDO_BODY`) and the done notice
(`my_rule_undone`) say jobs the rule hid stay hidden. When the rule has good matches to bring back, they
say so:

| Part | Text |
|---|---|
| Confirm, no good matches (today's text) | findajob will show new jobs like this again. Jobs it already hid stay hidden. |
| Confirm, n > 1 | findajob will show new jobs like this again. Jobs it already hid stay hidden, except the {n} that looked like good matches: those come back unless something else still hides them. |
| Confirm, n = 1 | findajob will show new jobs like this again. Jobs it already hid stay hidden, except the 1 that looked like a good match: it comes back unless something else still hides it. |
| Done, none came back (today's text) | Rule undone. New jobs like this will show again. |
| Done, n > 1 | Rule undone. New jobs like this will show again, and the {n} good matches are back on your list. |
| Done, n = 1 | Rule undone. New jobs like this will show again, and the good match is back on your list. |

The suggested-rule Undo text ("Jobs it hid come back as they were.") stays as it is.

**Spending.** The checks appear as "Checking your rules".

### Cost

At most 5 scorer calls per triage run on a paid scorer, about $0.0025 a run on the default scorer model
(about 8¢ a month for a daily run). On a free scorer, at most 5 free calls per UTC day. A pricier scorer model costs proportionally more, never more than 5 scores a run. The
spend ceiling and free mode apply.

## Known limit

The check finds a rule only when the scorer disagrees with it. A rule whose mistake the scorer shares,
because both read the same "Not open to" line too broadly, is not found.

## Left to the builder

- Module layout. Suggested: `findajob/title_rule_audit.py` holds sampling, the run step and the flag
  query; `findajob/user_rules.py` holds the widened gate and the keep gate.
- The exact `findajob.scoring` split.
- The new Next steps kind constant and icon.
- The Learned template changes and route names. Route shapes follow `/learned/my-rules/{id}/undo`.
- How the summary card reads when more than `PER_KIND_MAX` rules are flagged, in the same voice.
- Which jobs a restored score marks as `scored_by`. Check every reader of `scored_by` first; the
  restored job must look to the board like an LLM-scored job.
- Cost rollups: `title_rule_audit` sits with scoring, not prep (`findajob.cost_rollups`).
- Archived jobs at restore: same "user has not acted" test as above.

## Decisions settled after the builder check (2026-12-14)

1. Candidates must reach the LLM once their one rule is gone: no excluded employer, the location gate
   passes, and a usable JD. The restore re-checks this against the rules in force at click time.
2. The full scorer answer is stored (`audit_result`), so a restored job reads like an LLM-scored job.
3. The restore runs inside each removal function (the gate, and `revert_proposal` for suggested rules), not
   as a second path.
4. Free mode: the check runs on the free model until the first pause, as the issue's acceptance criteria
   say. The cap is 5 per UTC day, not per run (coordinator, 2026-12-14). A stack that scores several times
   a day would otherwise spend up to 5 free calls after each run, and a later run could find the free
   allowance used up by checks. Paid mode keeps 5 per run. Test: two runs in one UTC day in free mode;
   the second does no checks once 5 are used.
5. A rule's latest decision (kept or removed) starts its count over.

## Documentation impact

- `AGENTS.md`:
  - the removal-gate sentence becomes "any title rule";
  - Hard Rejects gains one line on the check.
- `docs/architecture/models-and-paths.md`: the Pre-filter row.
- `docs/architecture/find-prep-learn.md`: the Learn loop.
- `docs/architecture/board-lifecycle.md`: the restore is a score change on rule removal.
- `docs/architecture/web-frontend.md`: the new routes.
- `docs/architecture/file-map.md`: the new module.
- `CHANGELOG.md`: Added, and `### Migration required` for 0028.

## Follow-ups

- #1537: narrow a title rule instead of removing it, with per-rule exceptions (Low). Plan: [`2026-12-22-1537-narrow-title-rule.md`](../plans/2026-12-22-1537-narrow-title-rule.md).

## Decisions made during implementation

- The removal gate returns `TitleRuleRemoval(status, restored)`; `revert_proposal` wraps `revert_proposal_count`.
- The count crosses the redirect as `n` (0 to 1000, `return_to.parse_n`).
- The audit cost row uses `success=True`, as both score sites do.
- Spending shows "Checking your rules" as its own line, which appears for a job that also has prep spend.
- An archived job is restored but not counted as back on your list.
- The summary card reads "{n} rules may be hiding jobs you'd want" with **Have a look**, which opens Learned.
- The routes are `/learned/title-rules/{id}/show` and `/keep`.
- A test-wide guard keeps the audit off in triage tests that do not ask for it.
- The free allowance counts every audit call in `cost_log` since 00:00 UTC, so an unusable free answer, which stores no check, still counts toward the 5.
- The removal gate takes the database write lock (`BEGIN IMMEDIATE`) before the rules file changes; a locked database fails before anything changes.
- A job whose prefilter re-check cannot read the config stays hidden; the removal and its provenance are still written.
- The Undo confirm says "unless something else still hides them/it", because the count is an upper bound.
- The Rules card line for exactly one starting rule and nothing else is "1 rule hides jobs.", with no "Undo it" because a starting rule has no Undo; every other case keeps the existing line.
- The restore uses each job's latest check, and restores only when that latest check is a good match.
- Rule ids: `operator_added` ids are unchanged; other categories hash `len(category):category:pattern` (16 hex), so two rules cannot share an id.
- The cost row is committed before the check row, and a failure to save the cost row stops the audit for the run (`reason="cost_log_failed"`), so the free-day count never misses a paid or free call.
- The stop event `title_rule_audit_stopped` carries `reason`, `job_id` and `checked` (checks stored before the stop).
- The summary card title has no singular form: it shows only when 4 or more rules are flagged.
- Undo on Learned carries `n` in its redirect only when at least one job came back (`n` missing and `n=0` read the same).
- The rules page (`/board/filter-proposals/`) shows the same flag line, Show/Keep buttons and setup rules as Learned; its Show/Keep answers land on Learned.
- Learned and the rules page read the rules file twice per request (the title-rule patterns and the user rules), both before the database snapshot.
