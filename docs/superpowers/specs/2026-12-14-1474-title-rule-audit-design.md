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
  stops at the first pause.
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
- `spam` is not exempt by name: a spam rule's rejects score low and never flag.

From the candidates, pick at most 5, at most one per rule:

- Rules with the fewest checks in the last 90 days go first; ties are broken at random.
- A rule with 6 or more checks in the window and no good match rests (is not picked).
- Within a rule, the job is picked at random.
- Tests inject the random source.

### When the check runs

After Phase 2 and the null-score retry, under the same `paused` and `offline` flags: no check while
scoring is paused or the network is down. Each check runs one at a time. At the first `FreeModelsPaused`
(any reason) or `LLMSpendCeilingExceeded`, the audit stops for the run and logs
`title_rule_audit_stopped` with the reason. Any other error on one job logs `title_rule_audit_error` and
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
  - `job_id`, `category`, `pattern` (the rule as stored, stripped), `audit_score` (1–10), `checked_at`.
  - Nothing here is read by scoring, the shadow loop, `rescore_all`, the null-score retry, `feedback_log`
    or `findajob.outcomes`.
- `title_rule_decisions`: one row per "Keep hiding them".
  - `category`, `pattern`, `decided_at`, and the rule's good-match count when the user decided.

A rule is identified by `(category, pattern)`. A changed pattern is a new rule and starts clean.

### When a rule is flagged

A rule still present in the file is flagged when, over its checks in the last 90 days:

- at least 2 scored at or above `DASHBOARD_SCORE_MIN`, and
- those good matches are at least a third of its checks, and
- if the user chose "Keep hiding them", at least 2 more good matches have arrived since.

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
  - After the rule is gone, each job with a check at or above the floor for that rule gets its audit
    score, if it still has score 1 from the title prefilter and the user has not acted on it (stage still
    `scored`).
  - Each restore writes an `audit_log` row (`changed_by='title_rule_restore'`).
  - This happens for every removal of a rule that has such checks, including Undo on Learned.
- One `config_changes` row per removal, as today.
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

**Spending.** The checks appear as "Checking your rules".

### Cost

At most 5 scorer calls per triage run, about $0.0025 a run on the default scorer model (about 8¢ a month
for a daily run). A pricier scorer model costs proportionally more, never more than 5 scores a run. The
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

- Narrow a title rule instead of removing it: per-rule exceptions (Low).
