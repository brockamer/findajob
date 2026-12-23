# #1537: Narrow a title rule instead of removing it

Suggested file: `docs/superpowers/plans/2026-12-22-1537-narrow-title-rule.md`

## Goal + scope

When findajob flags a title rule that hides good matches (#1474), the user can remove the rule or keep it. This plan adds a third answer: keep the rule, but let through titles like the good matches. The exception belongs to that rule only. The user sees plain words, never a pattern. The checked good matches come back, and the choice can be undone on Learned.

Not in scope:
- Re-scoring other jobs the rule already hid (rejected in #1474, because it spends the user's money on a click).
- An editor for exceptions. `/config/` stays the raw editor.
- Validating raw `/config/` saves and onboarding output, and reporting a broken rule set (#1420).
- Narrowing a rule that is not flagged.
- Onboarding writing exceptions.

## What the code does today (read, not run)

- `config_loader._build_hard_reject_rules` joins all rules into one regex, so a match does not say which rule matched. It raises `ConfigError` on any non-string entry in `hard_rejects`.
- `add_prefilter_title_pattern` and `remove_prefilter_title_pattern` rebuild the file from `hard_rejects` and `context_suppressors` only. Any other top-level key is dropped.
- `scorer_prefilter._hard_reject_match` is the live check. The fallback in `scoring.py` calls it too.
- `title_rule_audit.rules_hiding` and `health_check._prefilter_target_overlap_issues` each repeat the matching logic.
- `title_rule_audit.after_rule_removed` resets the rules cache, restores the checked good matches, then records `removed`.
- A starting rule is listed on Learned only while it is flagged.
- The onboarding injector replaces the whole rules file after a backup. A re-run therefore replaces exceptions together with the rules, as it does today.

## Decisions

**D1. Config shape.** A new optional top-level key:

```yaml
rule_exceptions:
  - category: 'operator_added'
    pattern: '\bdevelopment\s+director\b'
    except:
      - '\bcommunity\b'
```

- The rule is identified by `(category, stripped pattern)`, the same key as `title_rule_audit.rule_key`. Two entries for one rule merge.
- A wrong shape or a pattern that does not compile raises `ConfigError`, as a bad suppressor does.
- An entry whose rule is not in the file is ignored, and the health check reports it.
- Rejected: turning a rule entry into a mapping inside `hard_rejects`. After a rollback, every job would log `score_error` and nothing would be scored.

**D2. Rollback.**
- The older version loads the file, ignores the key, and hides everything the rule matches, as before the narrowing.
- If the older version then adds or removes a rule, the exceptions are lost.
- If it does not, they work again after the next upgrade.
- Jobs already restored keep their scores.

**D3. Matching.**
- Today's joined search and the suppressor check run first, unchanged.
- Only when they say "reject" and the file has exceptions does a second step run. The job stays rejected if any rule without exceptions matches, or if a narrowed rule matches and none of its own exceptions do.
- An exception can therefore only cancel its own rule's hit. A file without exceptions takes today's path.

**D4. Deriving the words.** New module `findajob/title_rule_narrow.py`. For one flagged rule:

1. *Good titles*: jobs whose latest check, newer than the rule's last decision, is at or above `DASHBOARD_SCORE_MIN`. This is the set the restore uses. Skip titles that already pass the rule's current exceptions.
2. *Low titles*: jobs whose latest check for this rule is below that floor, at any date.
3. *Hidden titles*: jobs from the last 90 days (`created_at`) with `scored_by='prefilter_stage1'`, score 1 and not a duplicate, whose title the rule matches and its current exceptions do not.
4. Take whole words of two or more letters (`\b[^\W\d_]{2,}\b`, lowercased) from each good title. Drop:
   - words inside a span the rule matched in any good, low or hidden title (the rule's own words);
   - words found in any low title;
   - words in that job's own company or location;
   - a fixed field-neutral list: seniority, work type (remote, full, part, time, contract) and filler (of, and, the, role, position).
5. The union of what is left is the offer. Each word becomes `\b<word>\b`.

The offer exists only if **all** of these hold, checked with the prefilter's own compile:
- every good title passes;
- no low title passes;
- there are 1 to 8 words;
- fewer than half of the hidden jobs would pass.

*Why it is not too narrow:* it matches a word anywhere in the title, not a whole title. It keeps every distinguishing word instead of guessing one, and every known good match must pass. The narrowed rule is still spot-checked, so a miss can flag it again and add words.

*Why it is not too wide:* it cannot use the rule's own words or any word from a low-rated title, and the rule must keep hiding more than half of its recent jobs. A job let through by mistake is not lost: it goes to the scorer like any other job.

*Worked example (by hand):* the rule is "development director". The good titles are "Community Development Director" and "Community Housing Development Director". The low title is "Development Director, Annual Giving". The offer is "community" or "housing".

*Known limits:*
- An abbreviation such as "NYC" that differs from the job's location text can survive as a word. The user sees it before choosing.
- A word that is also in the job's company name is dropped, which can remove the offer.

**D5. The user gets what they saw.** The form carries `seen`, a 16-hex hash of the offered patterns. The gate derives the offer again under the lock. If the hash differs, nothing changes and a notice says so. A second click also lands here, because the first click's decision clears the offer.

**D6. One gate per action, in `user_rules.py`.**
- `request_narrow_title_rule(conn, rule_id, seen) -> TitleRuleNarrowing(status, restored)`, with status `done`, `gone`, `changed` or `not_saved`.
- `request_clear_title_rule_exceptions(conn, rule_id)` for undo, returning `done`, `gone` or `not_saved`.
- `request_remove_title_rule` stays the only removal gate. Removing a rule, including through `revert_proposal`, also drops its exceptions, so a re-added rule starts clean.

**D7. Order inside the narrow gate.**
1. `BEGIN IMMEDIATE`.
2. Derive the offer and compare `seen`.
3. Write the file.
4. Reset the cache and restore the good matches.
5. Record `kept`, then commit.
6. Write the `config_changes` row.

If step 4 or 5 fails, roll back the database, put the rule's previous exceptions back, log `title_rule_narrow_failed` and answer `not_saved`. If putting them back also fails, log that too.

**D8. Concurrency.**
- *Rule writers:* a module-level `threading.RLock` in `config_loader` covers the read-modify-write in all three writers. Today the two "Hide" routes write without the database lock, so a parallel save could drop an exception. A process lock is enough: every structured writer runs in the single web process (`ops/entrypoint.sh` starts uvicorn without `--workers`). The order is always database lock, then file lock.
- *Raw `/config/` saves and onboarding* still replace the whole file, last writer wins, as today.
- *A triage run in progress* keeps the rules it loaded. A matching job in that run can still be hidden and stays hidden, as with removal today. The audit reads the file fresh, so it does not count that job against the narrowed rule.

**D9. Provenance.** One `config_changes` row on lever `prefilter_rules`, through `record_lever`:
- `changed_by='user_rule_narrow'`, summary naming the rule and the words;
- `changed_by='user_rule_narrow_undo'` for the undo.

Restored jobs get the existing `audit_log` row (`title_rule_restore`).

**D10. Jobs already hidden.**

| Group | On narrowing | On undo |
|---|---|---|
| Checked good matches | Come back with their stored score, at no cost, if nothing else hides them and the user has not acted on them | Stay on the list |
| Unchecked jobs that contain the words | Stay hidden | Stay hidden |
| The rest | Stay hidden | Stay hidden |

For a suggested rule, the proposal stays `applied` and its own Undo keeps working.

**D11. Undo lives on Learned and the rules page.** Every narrowed rule is listed there, including a starting rule that is no longer flagged. Undo clears all of that rule's exceptions.

**D12. HTMX guard.** Both new routes are plain forms, listed in `PLAIN_FORM_ROUTES`:
- `POST /learned/title-rules/{rule_id}/narrow`
- `POST /learned/title-rules/{rule_id}/hide-all`

## User-visible strings: ALL NEED APPROVAL

`{words}` is `“community”`, `“community” or “housing”`, or `“a”, “b” or “c”`.

| # | Where | Text |
|---|---|---|
| 1 | Button on the Next steps card, Learned and the rules page, between the two existing buttons | Show only jobs like the good matches |
| 2 | Added to the end of the Next steps card line, only with string 1 | Or keep the rule and show only the ones with {words} in the title. |
| 3 | Under the flag line on Learned and the rules page, only with string 1 | You can keep the rule and show only the ones with {words} in the title. |
| 4 | Notice, none came back | Done. New jobs like the good matches will show again, and the rule still hides the rest. You can undo this on Learned. |
| 5 | Notice, 1 came back | Done. New jobs like the good match will show again, and it is back on your list. The rule still hides the rest. You can undo this on Learned. |
| 6 | Notice, n came back | Done. New jobs like the {n} good matches will show again, and those are back on your list. The rule still hides the rest. You can undo this on Learned. |
| 7 | Notice, `rule_changed` | That rule, or the jobs it hid, changed since the page loaded, so findajob did nothing. What you see now is up to date. |
| 8 | Notice, `rule_not_saved` | findajob couldn't save that change, so nothing changed. |
| 9 | Under a narrowed rule | Still shows jobs with {words} in the title. |
| 10 | Same, when an exception was written by hand and has no plain words | Still shows some jobs you chose to keep. |
| 11 | Undo button on a narrowed rule | Hide all of them again |
| 12 | Notice after undo | Done. The rule hides all jobs like these again. Jobs already on your list stay there. |
| 13 | Rule already gone | Existing `rule_gone` text, unchanged |
| 14 | Summary card for 4 or more flagged rules | Existing text, unchanged |
| 15 | Daily health check (operator) | WARN: {n} exception(s) in prefilter_rules.yaml name a title rule that is not there, so they do nothing |

## Tasks

Each task: write the failing tests, see them fail, implement, see them pass, run `uv run ruff check`, `uv run ruff format --check` and `uv run mypy src/findajob/`, then commit.

### Task 1: Config shape and writers
**Files:** `src/findajob/config_loader.py`, `config/prefilter_rules.yaml.example`, `tests/test_config_loader.py`, `tests/test_config_loader_remove_prefilter.py`

- [ ] Failing tests:
  - a file without the key gives the same `load_hard_reject_rules()` result and no narrowed rules;
  - each wrong shape and a bad pattern raise `ConfigError`;
  - an orphan entry loads;
  - adding or removing another rule keeps the exceptions; removing the narrowed rule drops them;
  - set, replace and clear round-trip; an empty list removes the entry;
  - the setter refuses an unknown rule and an exception that matches an empty span;
  - a failed `os.replace` leaves the file intact;
  - two threads adding a rule and setting an exception lose neither.
- [ ] Add `load_rule_exceptions() -> dict[tuple[str, str], tuple[str, ...]]`, uncached.
- [ ] Add `load_narrowed_rules()`, returning `None` when there are no exceptions, else the compiled rules without exceptions plus `(rule_re, except_re)` pairs. Fill it in the same file read as `load_hard_reject_rules`, in its own global. Do not change the shape of `_hard_reject_cache`: `tests/test_scoring.py` sets it as a 2-tuple. Clear both in `_reset_cache`.
- [ ] Add `set_title_rule_exceptions(category, pattern, exceptions)`.
- [ ] Move the duplicated emit, read-back and atomic-replace code of the two writers into one private helper that also writes and verifies `rule_exceptions`. All three writers take the lock.
- [ ] Document the key in the example file with a field-neutral example. State that it applies to one rule and `context_suppressors` to all.

**Verify:** `uv run pytest tests/test_config_loader.py tests/test_config_loader_remove_prefilter.py tests/test_filter_proposals_apply.py tests/test_user_rules.py -q` passes.
**Commit:** `feat(rules): let a title rule carry its own exceptions (#1537)`

### Task 2: Every matcher honours exceptions
**Files:** `src/findajob/scorer_prefilter.py`, `src/findajob/title_rule_audit.py` (`rules_hiding`, `find_candidates`, `run_audit`), `src/findajob/notifications/health_check.py`, `tests/test_scorer_prefilter.py`, `tests/test_title_rule_audit_pick.py`, `tests/test_health_check_prefilter_target_overlap.py`

- [ ] Failing tests:
  - an excepted title passes its own rule;
  - another rule that matches still hides it, whether that rule is plain or narrowed;
  - the same pattern in a second category still hides it;
  - `context_suppressors` still override every rule;
  - the reject note still names the matched text;
  - `rules_hiding` leaves out a rule whose exception matches;
  - the overlap warning is silent for an excepted phrase, with the same phrase scope as suppressors;
  - an orphan exception gives string 15.
- [ ] Implement D3 in `_hard_reject_match`. Pass exceptions to `rules_hiding` and `find_candidates` as an optional argument that defaults to none.

**Verify:** `uv run pytest tests/test_scorer_prefilter.py tests/test_scoring.py tests/test_title_rule_audit_pick.py tests/test_title_rule_audit_run.py tests/test_health_check_prefilter_target_overlap.py -q` passes.
**Commit:** `feat(prefilter): apply a title rule's own exceptions before it rejects (#1537)`

### Task 3: Derive the offer
**Files:** new `src/findajob/title_rule_narrow.py`, `src/findajob/title_rule_audit.py` (one new read function, since it owns the SQL for the check tables), new `tests/test_title_rule_narrow.py`

- [ ] Failing tests:
  - the worked example gives "community" and "housing";
  - variants of a good title pass (prefix, suffix, punctuation, case);
  - no offer when a good title is only the rule's words, or only adds a place, the company or a seniority word;
  - a word from a low title is never offered;
  - for a rule with alternatives (`sales|account executive`), a word from either branch is never offered;
  - no offer at exactly half of the hidden jobs or above, or above 8 words;
  - a job whose latest check is low is not a good title;
  - checks before the last decision do not count as good;
  - an already narrowed rule offers only new words;
  - 3 and 60 flagged rules run the same number of statements.
- [ ] `Offer(words, patterns, id)`, and `offers(conn, rules, exceptions, *, now) -> dict[Rule, Offer]`. No web imports, no writes. One statement for the checks and one for the hidden titles.

**Verify:** `uv run pytest tests/test_title_rule_narrow.py tests/test_title_rule_audit_flag.py -q` passes.
**Commit:** `feat(rules): work out which words set a rule's good matches apart (#1537)`

### Task 4: The gates (needs a deep review)
**Files:** `src/findajob/user_rules.py`, `src/findajob/title_rule_audit.py`, new `tests/test_title_rule_narrow_gate.py`, `tests/test_title_rule_restore.py`

- [ ] Failing tests:
  - narrowing writes the exception, restores the good matches, records `kept` and writes one `config_changes` row;
  - a job another rule or an excluded employer hides stays hidden;
  - a job the user acted on is untouched, and `feedback_log` never changes;
  - a stale `seen` and a second click change nothing;
  - a locked database fails before the file changes;
  - a restore error puts the old exceptions back;
  - a write error answers `not_saved`;
  - undo clears the exceptions, hides new matches again and leaves restored jobs alone;
  - narrowing a suggested rule keeps its proposal `applied`, and a later revert removes both the rule and the exceptions.
- [ ] Split the restore out of `after_rule_removed` into a shared helper. Add `after_rule_narrowed`, which records `kept`. The behaviour of `after_rule_removed` does not change.
- [ ] Add the two gates per D6 to D9.

**Verify:** `uv run pytest tests/test_title_rule_narrow_gate.py tests/test_title_rule_restore.py tests/test_user_rules.py tests/test_user_rules_any_category.py tests/test_filter_proposals_apply.py -q` passes.
**Commit:** `feat(rules): narrow a title rule through one gate, with undo (#1537)`

### Task 5: Routes, notices and the Next steps card
**Files:** `src/findajob/web/routes/learned.py`, `src/findajob/web/learned.py`, `src/findajob/web/next_steps.py`, `src/findajob/web/routes/next_steps.py`, `tests/test_web_htmx_guard.py`, `tests/test_web_learned.py` (both route lists), `tests/test_next_steps.py`, `tests/test_web_next_steps_copy.py`, `tests/test_web_title_rule_check.py`

- [ ] Failing tests:
  - each gate status redirects to the right notice, for `next=next` and for Learned;
  - a malformed id is a 404, and a malformed `seen` counts as changed;
  - a cross-site post is refused;
  - the card has three buttons with an offer and the current two without;
  - strings 1, 2, 4 to 8 and 12 match word for word, and no pattern appears in the HTML;
  - the summary card is unchanged and derives nothing;
  - an unreadable rules file still answers 200.
- [ ] Add both POST routes. Add `rule_narrowed` and `rule_widened` to `DONE_CODES` and the two notice functions, and `rule_changed` and `rule_not_saved` to `ERROR_CODES` and the Next steps `NOTICES`.
- [ ] Read the exceptions before the database snapshot. Derive offers only for flagged rules that get their own card; the page can poll every 10 seconds.

**Verify:** `uv run pytest tests/test_web_htmx_guard.py tests/test_web_learned.py tests/test_next_steps.py tests/test_web_next_steps.py tests/test_web_next_steps_copy.py tests/test_web_title_rule_check.py -q` passes.
**Commit:** `feat(next): offer to keep a rule but show jobs like the good matches (#1537)`

### Task 6: Learned and the rules page
**Files:** `src/findajob/web/learned.py` (`rules_card`), `src/findajob/web/routes/learned.py`, `src/findajob/web/routes/filter_proposals.py`, `src/findajob/web/templates/learned/_rule_check.html`, `learned.html`, `rules.html`, `tests/test_web_learned_rule_check.py`, `tests/test_web_user_rule_undo.py`

- [ ] Failing tests:
  - a flagged rule with an offer shows strings 1 and 3 on both pages;
  - a narrowed rule of each kind (suggested, user, starting) shows strings 9 and 11, also when not flagged;
  - a hand-written exception shows string 10;
  - an orphan exception shows nothing;
  - the rule count includes narrowed starting rules;
  - the statement count does not grow with the number of rules.
- [ ] Extend `rules_card` and the shared template macro. The rules page takes its words from the Learned route, as now.

**Verify:** `uv run pytest tests/test_web_learned.py tests/test_web_learned_rule_check.py tests/test_web_user_rule_undo.py tests/test_routes_filter_proposals.py -q` passes.
**Commit:** `feat(learned): list narrowed rules and undo them (#1537)`

### Task 7: Docs
**Files:** see Documentation Impact.
**Verify:** compare the doc text with the merged behaviour and the approved strings; `git diff --check` is clean.
**Commit:** `docs: per-rule title exceptions (#1537)`

### Order
- Task 1 first.
- Tasks 2 and 3 in parallel, in separate worktrees. Both add to `title_rule_audit.py`, in different places, so expect a small merge.
- Then 4, 5, 6, 7 in order. Tasks 5 and 6 share files.

## Documentation Impact

- `config/prefilter_rules.yaml.example`: the new key (Task 1).
- `docs/operations/config-reference.md`: a `prefilter_rules.yaml` section with the three keys, the difference between exceptions and suppressors, and the rollback note.
- `AGENTS.md`: Hard Rejects gains one line on per-rule exceptions. The "Web is the Write Surface" section names the narrow and undo gates beside the removal gate.
- `docs/architecture/board-lifecycle.md`: two route rows, and the restore on narrowing.
- `docs/architecture/web-frontend.md`: the third button, the Learned listing, the new codes and statement counts, and "three plain forms" becomes five.
- `docs/architecture/file-map.md`: the new module and tests, and the changed descriptions.
- `docs/architecture/models-and-paths.md` and `find-prep-learn.md`: the pre-filter row and the title-rule check row.
- `docs/architecture/data-ownership.md`: a `kept` decision also marks a narrowing.
- `docs/usage.md`: the Next steps table row and the Learned "Rules in use" bullet.
- `docs/troubleshooting.md`: the new health-check line, and exceptions in the overlap row.
- `docs/superpowers/specs/2026-12-14-1474-title-rule-audit-design.md`: the Follow-ups line points to this plan.
- `CHANGELOG.md`, `[Unreleased]` → `### Added`: the feature, "No migration is required", and what a rollback does.
- Docstrings: `scorer_prefilter`, `config_loader`, `user_rules`, `title_rule_audit`.
- `README.md` and getting-started: none.

## Verification gate

- All per-task commands pass, then CI's full serial suite.
- On made-up data in a local instance:
  1. Flag a rule and choose the new button.
  2. The good matches are on the list. A new title with the word goes to the scorer, and one without it is still hidden.
  3. A second rule that matches the same title still hides it.
  4. Undo on Learned hides new matches again.
- Rollback check: load a narrowed file with the previous release. It loads, and the rule hides everything it matches.
- No pattern text in the HTML of Next steps or Learned.

## Self-review checklist

| Acceptance criterion | Tasks |
|---|---|
| A rule carries its own exceptions, for that rule only | 1, 2 |
| The user can narrow a flagged rule in plain words | 3, 4, 5, 6 (limited by open question 2) |
| Exceptions apply before the reject; `context_suppressors` unchanged | 2 |
| Shape documented; an existing file loads unchanged | 1, 7 |
| Tests: passes its own rule, another rule still hides it | 2 |

- [ ] Every string on screen is in the approved table.
- [ ] No placeholder text is left.
- [ ] `Rule`, `Offer.id` and the status names agree across Tasks 1 to 6.
- [ ] Examples are field-neutral and name no person, host or instance.

## Open questions

1. **What does an exception let through?**
   - (a) Any title the rule matches that contains a distinguishing word. **Recommended**: variants of a good title get through, and the scorer still judges each one.
   - (b) Only the exact good titles. It never lets through too much, but the next small variation is hidden again without anyone seeing it.
2. **What if no safe exception exists?** For example, a good match is titled only "Development Director", which is the rule itself.
   - (a) Show today's two buttons. **Recommended**: any exception there would either hide similar good jobs or amount to removing the rule.
   - (b) Offer exact titles as a fallback. The button would always be there, with the weakness of 1(b).

   The issue says the user "can choose" this when a rule is flagged, so (a) needs explicit approval and a line in the issue's Decisions.

## Rulings (2026-12-22; these override the sections above)

1. An exception lets through any title with one of the distinguishing words (1a).
2. When no safe word exists, the third button is not shown (2a), and the page says in plain words why it is missing. That sentence is a new string and needs approval.
3. Nothing is built until every string is approved, after the review of this plan.
