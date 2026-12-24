# #1537: Narrow a title rule instead of removing it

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
- Scoring runs on a thread pool, and `load_hard_reject_rules` returns as soon as its cache global is set.
- A rule with 6 or more checks and none good since its last decision is not checked again (`title_rule_audit.is_resting`).
- `jobs` has an index on `scored_by` (`idx_jobs_scored_by`, migration 0017) and none on `created_at`. Every column after `raw_jd_text` costs a walk through the description. And `/next/steps` rebuilds the whole page every 10 seconds while a task is in flight.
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
- A wrong shape (a missing key, a wrong type) or an exception that does not compile raises `ConfigError`, as a bad suppressor does. One validator does this for both loaders and for the writers' read-back, so an unreadable file shows no flagged card rather than a false reason. An empty `except:` counts as no exceptions.
- An unknown key in an entry is ignored, so a file from a later version still loads after a rollback. The matcher logs `rule_exceptions_unknown_key` (key names only) once per load; the uncached readers do not log. The writers write the key back, also on an entry whose exceptions were cleared (`except: []`). Removing the rule, or adding it again, drops its whole entry.
- The setter checks only new patterns. One the rule already has is carried over exactly as written.
- An entry whose rule is not in the file is ignored. It does nothing.
- Adding a rule drops any exceptions already stored for it, so a rule removed by hand in `/config/` and added again starts clean.
- Rejected: turning a rule entry into a mapping inside `hard_rejects`. After a rollback, every job would log `score_error` and nothing would be scored.

**D2. Rollback.**
- The older version loads the file, ignores the key, and hides everything the rule matches, as before the narrowing.
- If the older version then adds or removes a rule, the exceptions are lost.
- If it does not, they work again after the next upgrade.
- Jobs already restored keep their scores.

**D3. Matching.**
- Today's joined search and the suppressor check run first, unchanged. A file without exceptions takes exactly that path.
- Only when they say "reject" and the file has exceptions does a second step run, with each rule compiled on its own.
- A title passes only if at least one narrowed rule matched **and was cancelled by its own exception**, and no other rule matches. Anything else stays rejected, including a title that no rule matches when compiled on its own (a backreference can match in the joined regex and not singly).
- The reject note names the text matched by a rule that still hides the job, never by a cancelled one.
- Rules and exceptions compile through `_compile_patterns([p])`, the prefilter's own compile (`IGNORECASE`).
- *Thread safety:* the rules, the suppressors and the narrowed rules are published as one object (`TitleRules`). Each reset raises a counter, and a load keeps its result only if the counter has not moved since before it read the file. So no thread sees rules without their exceptions, and rules read from an old file never stay in use.

**D4. Deriving the words.** New module `findajob/title_rule_narrow.py`. For one flagged rule:

1. *Good titles*: jobs whose latest check, newer than the rule's last decision, is at or above `DASHBOARD_SCORE_MIN`. This is the set the restore uses. Titles that already pass the rule's current exceptions are skipped. If that skips every one, the answer is "already let through", not "no offer".
2. *Low titles*: jobs whose latest check for this rule is below that floor, at any date. **With no low title there is no offer**: there is nothing to compare against.
3. Take whole words of two or more letters (`\b[^\W\d_]{2,}\b`, lowercased) from each good title. Drop:
   - the rule's own words: every word inside a span the rule matched in a good or low title, and every word written literally in the pattern text (with `\x` escapes removed first);
   - a word that is one of those plus or minus a final "s" or "es", so "sale" goes under a rule that names "sales" (other overlaps stay: "international" under the rule `intern` is a real distinction);
   - a word whose final pattern (step 4) matches any low title, so "grant" goes when a low title says "Grants". The other words of the title can still make an offer;
   - words in that job's own company or location;
   - the always-drop list: `i ii iii iv v vi remote hybrid onsite full part time contract temporary temp permanent of and the for with in at to or an role position job opening hiring now urgent immediate new start non co op pre re us usa by on as from into via per our your their my we you they its is are be this that these those`;
   - seniority words (`senior sr junior jr lead principal staff associate assistant chief head entry mid level`), with or without a final "s", **unless** the good title has no other word left.
4. The union of what is left is the offer. Each word becomes a pattern with an optional final "s", so that "grants" also lets "Grant ..." through:
   - a word without a final "s": `\bgrants?\b` ("grant" gives the same pattern);
   - a word with one: `\bgrant(?:s)?\b` (the same matching, and the word can be read back as written);
   - a word ending "ss", or one that without its "s" is on the always-drop list or under two letters ("news" is not "new"): `\bword\b`.
   Two words that give the same matching are kept once. A function in `title_rule_narrow.py` reads the plain word back from each of these three forms (`learned.rule_phrase` does not read them).

The offer exists only if **all** of these hold, checked on the final patterns with the prefilter's own compile:
- there is at least one low title and at least one good title still hidden;
- every good title passes;
- no low title passes;
- among the hidden jobs **other than** the checked good ones there is at least one, and fewer than half of them would pass.

*Hidden jobs* are those from the last 90 days (`created_at`) with `scored_by='prefilter_stage1'`, score 1 and not a duplicate, whose title the rule matches and its current exceptions do not. The scan runs **only when the words already pass every other test**, in two statements for all rules:
- the first reads the ids and titles of the newest 20,000 title rejects (by insertion, through `idx_jobs_scored_by`) and takes up to 2,000 matches for each rule, its checked good ones aside;
- the second tests the date, score and duplicate columns of those matches only.

A rule that matches none of them gets no offer. On made-up data (40,000 title rejects with 5,000-character descriptions) this takes 0.3 s of CPU for one rule, 0.7 s for 3 and 2.1 s for 20, where one statement over all columns took 1.2, 1.5 and 3.9 s. What is left is mostly the rules matched against 20,000 titles.

Pages call `page_offers`, which keeps an answer in the process for 5 minutes, keyed on the database, the rules, their exceptions and the newest check and decision. The gate calls `offers`, which always works it out again.

There is no limit on the number of words. All are stored. The first 8 are shown, then "or 1 other word" or "or {k} other words".

*Why it is not too narrow:* it matches a word anywhere in the title, not a whole title. It keeps every distinguishing word instead of guessing one, and every known good match must pass. The narrowed rule is still spot-checked, so a miss can flag it again and add words.

*Why it is not too wide:* it cannot use the rule's own words or any word from a low-rated title, and the rule must keep hiding more than half of its other recent jobs. A job let through by mistake is not lost: it goes to the scorer like any other job.

*Worked example:* the rule is "development director". The good titles are "Community Development Director" and "Community Housing Development Director". The low title is "Development Director, Annual Giving". The offer is "community" or "housing".

**D5. The user gets what they saw.**
- `Offer.id` is a 16-hex hash of the rule's **complete resulting** exception list (the current ones plus the new ones), order ignored. The form carries it as `seen`.
- The gate takes the lock and compares `seen` with the hash of the rule's **current** exceptions first. If the rule has exceptions and they are equal, the file already is what this click asked for. What the good matches checked since the rule's last decision say decides the answer:
  - none passes the exceptions: a double click, answer `done` with 0 restored;
  - all pass: the narrowing was cut off after it wrote the file. Finish it (restore, `kept`, history row) and answer `done` with the number restored;
  - some pass and some do not: answer `changed`. Recording `kept` would retire the new good matches unseen. A new offer, if the page has one, brings the first ones back.
- A page loaded after a cut-off narrowing has no offer, because every good match already passes. A flagged rule in that state keeps button 1, with `seen` set to the hash of its current exceptions, so the click takes the path above.
- Otherwise it derives the offer again. If there is none, or its id differs from `seen`, nothing changes and a notice says so.
- Undo on a rule that has no exceptions answers `done`, not `gone`.

**D6. One gate per action, in `user_rules.py`.**
- `request_narrow_title_rule(conn, rule_id, seen) -> TitleRuleNarrowing(status, restored)`, with status `done`, `gone`, `changed` or `not_saved`.
- Both take an optional `now`. A rules file that cannot be read answers `not_saved`, not `gone`: the rule may still be there.
- `request_clear_title_rule_exceptions(conn, rule_id)` for undo, returning `done`, `gone` or `not_saved`. It records a `kept` decision, which restarts the check count: without it a well-narrowed rule would be resting, and after undo it would hide the good titles again with nothing left to flag it.
- A locked database (`sqlite3.OperationalError`) answers `not_saved` from both, not a server error.
- Both refuse a connection with an open transaction (`RuntimeError`), as the gates in `actions.py` do, and leave it as it was.
- Both clear the pages' kept offers on every answer but `not_saved`, so that the page is up to date when the notice says so.
- `request_keep_title_rule(conn, rule_id)`, returning `done`, `gone` or `not_saved`, only records `kept`, for any rule, with or without exceptions. No job changes: the user was asked about the good matches and chose to keep them hidden. `not_saved` is for a rules file that cannot be read or a locked database. It refuses an open transaction like the other two.
- `revert_proposal_count` goes on without the rule only when the rule is not in the file (`RuleNotFound`). Any other `ConfigError` propagates with the proposal and the scores as they were.
- `request_remove_title_rule` stays the only removal gate. Removing a rule, including through `revert_proposal`, also drops its exceptions, so a re-added rule starts clean.
- "Hide jobs like this" (`routes/jobs.py`) with a pattern equal to a narrowed rule clears that rule's exceptions, because it tells the user that jobs like this will be hidden. It calls the gate only when the rule has some, so that a rule without exceptions needs no write lock. The classic board's "Add exclusion rule" (`routes/exclusion_rule.py`) does the same, and still answers "duplicate"; when the exceptions cannot be cleared it says string 8 instead and they stay.

**D7. Order inside the gates.**

Narrow:
1. `BEGIN IMMEDIATE`.
2. Compare `seen` (D5), then derive the offer and compare.
3. Write the file.
4. Reset the cache and restore the good matches.
5. Record `kept`, write the `config_changes` row, then commit.

Undo:
1. `BEGIN IMMEDIATE`.
2. Log the exceptions (`title_rule_exceptions_undo`), then clear them in the file.
3. Reset the cache.
4. Record `kept`, write the `config_changes` row, then commit.

The time of the decision is taken once the locks are held.

If a step after the file write fails, before the commit: roll back the database, put the rule's previous exceptions back, **reset the cache again**, log `title_rule_narrow_failed` and answer `not_saved`. If putting them back also fails, log that too (`title_rule_put_back_failed`, with the exceptions).

A good match that cannot be checked (an unreadable exclusions file) counts as such a failure when narrowing: the `kept` decision would retire its check, and the job could never come back. A removal still goes through, as before.

**D8. Concurrency.**
- *Rule writers:* a module-level `threading.RLock` in `config_loader` covers the read-modify-write in all three writers. Today the two "Hide" routes write without the database lock, so a parallel save could drop an exception. A process lock is enough: every structured writer runs in the single web process (`ops/entrypoint.sh` starts uvicorn without `--workers`). The order is always database lock, then file lock. A gate holds the file lock from its first read to its commit or put-back; the `config_changes` row is part of that same transaction, so no lock is taken twice.
- *Raw `/config/` saves and onboarding* still replace the whole file, last writer wins, as today.
- *A triage run in progress* keeps the rules it loaded. A matching job in that run can still be hidden and stays hidden, as with removal today. The audit reads the file fresh, so it does not count that job against the narrowed rule.

**D9. Provenance.** One `config_changes` row on lever `prefilter_rules`, through `record_lever`:
- `changed_by='user_rule_narrow'`, summary naming the rule and the words;
- `changed_by='user_rule_narrow_undo'` for the undo, summary listing every removed pattern, hand-written ones included, so they can be recovered.

Restored jobs get the existing `audit_log` row (`title_rule_restore`).

**D10. Jobs already hidden.**

| Group | On narrowing | On undo |
|---|---|---|
| Checked good matches | Come back with their stored score, at no cost, if nothing else hides them and the user has not acted on them | Stay on the list |
| Unchecked jobs that contain the words | Stay hidden | Stay hidden |
| The rest | Stay hidden | Stay hidden |

For a suggested rule, the proposal stays `applied` and its own Undo keeps working. Jobs hidden when it was applied keep their old score in the proposal's `affected_jobs`; those with the words stay hidden, and no extra restore is built.

**D11. Undo lives on Learned and the rules page.** Every narrowed rule is listed there, including a starting rule that is no longer flagged. Undo clears all of that rule's exceptions.

**D12. HTMX guard.** Both new routes are plain forms, listed in `PLAIN_FORM_ROUTES`:
- `POST /learned/title-rules/{rule_id}/narrow`
- `POST /learned/title-rules/{rule_id}/hide-all`

## Known limits

- An abbreviation such as "NYC" that differs from the job's location text ("New York") can survive as a word. The user sees it before choosing.
- A word that is also in the job's company name is dropped, which can remove the offer.
- Words with digits ("B2B") are never offered.
- A decomposed accent splits a word.
- A good match titled exactly like a low one removes the offer.
- "on-site" reads as the words "on" and "site"; "site" is not on the always-drop list.
- Only a final "s" is made optional, not other plural forms.
- A rules file that is valid YAML of the wrong shape (`hard_rejects` as a list, say) lists no rules, so a button for a rule answers "gone" (string 13), not "not saved".
- A page drawn while a rule was flagged can still narrow it after it stopped being flagged. The gate compares the offer, not the flag.
- An undo that is cut off between the file write and the commit leaves the rule without exceptions and without the `kept` decision and the history row. Nothing in the file or the database tells that apart from exceptions removed by hand, so a retry answers `done` and records nothing. A rule that was resting then rests on until its checks are 90 days old. The removed exceptions are in the event log.
- After a narrowing that was cut off (the process stopped between the file write and the commit), the narrow button finishes it while the rule is flagged, on the open page or a fresh one, and removing the rule also brings the good jobs back. Once the rule stops being flagged, only removal does. Keep instead leaves those jobs hidden and retires their checks, so removing the rule afterwards does not bring them back.
- After a cut-off narrowing, if new good checks arrive that the exceptions do not cover and no new offer can be made, only removing the rule brings the first jobs back.
- "Hide those jobs too" on a rule whose narrowing was cut off does not bring its good matches back, and its `kept` decision retires their checks. Button 1, shown beside it while the rule is flagged, finishes the narrowing instead.
- After narrowing, a rule that hides good jobs at under 1 in 3 is never flagged, and 6 checks with none good rest it for up to 90 days, as for any rule today.

## User-visible strings

Use them word for word.

`{words}` is `“community”`, `“community” or “housing”`, or `“a”, “b” or “c”`. With more than 8 words: the first 8, then `or 1 other word` or `or {k} other words`.

| # | Where and when | Text |
|---|---|---|
| 1 | Button between the two existing ones, on the Next steps card, Learned and the rules page. Only when there is an offer, or when a flagged rule already lets every good match through (D5). | Show only the ones like the good matches |
| 2 | End of the Next steps card line, and under the flag line on Learned and the rules page. Only when there is an offer. | You can also keep the rule but stop it hiding new jobs with {words} in the title. |
| 3 | Same places as 2, when the rule is flagged and there is no offer. Not on the summary card. | findajob can't show only the good ones, because no words in their titles clearly set them apart from the rest. |
| 4 | Notice after button 1, no job came back (also a second click) | Done. The rule no longer hides new jobs like the good matches, and still hides the rest. You can undo this on Learned. |
| 5 | Same, 1 job came back | Done. The rule no longer hides new jobs like the good matches, and still hides the rest. 1 good match is back on your list. You can undo this on Learned. |
| 6 | Same, n jobs came back | Done. The rule no longer hides new jobs like the good matches, and still hides the rest. {n} good matches are back on your list. You can undo this on Learned. |
| 7 | Notice, the rule or its jobs changed after the page opened (`rule_changed`) | That rule, or the jobs it hid, changed after you opened this page, so findajob left the rule as it was. This page is up to date now. |
| 8 | Notice, narrowing or undo could not be saved (`rule_not_saved`); also the older board's "Add exclusion rule" when it cannot clear a rule's exceptions | findajob couldn't save that change. Please try again. |
| 9 | Under a narrowed rule on Learned and the rules page, flagged or not. Also replaces 3 when the rule already lets every good match through. | This rule doesn't hide jobs with {words} in the title. |
| 10 | Same place, when none of the exceptions is a plain word (added by hand) | This rule doesn't hide some jobs, because of a setting added by hand. |
| 11 | Undo button beside 9 or 10, on Learned and the rules page | Hide those jobs too |
| 12 | Notice after 11 | Done. The rule hides new jobs like those again. Jobs already on your list stay there. |
| 13 | Notice, the rule is already gone | That rule was already undone. *(existing, unchanged)* |
| 14 | Next steps, 4 or more flagged rules | {n} rules may be hiding jobs you'd want *(existing, unchanged; no new button or sentence)* |

## Tasks

Each task: write the failing tests, see them fail, implement, see them pass, run `uv run ruff check`, `uv run ruff format --check` and `uv run mypy src/findajob/`, then commit.

### Task 1: Config shape and writers
**Files:** `src/findajob/config_loader.py`, `config/prefilter_rules.yaml.example`, `tests/test_config_loader.py`, `tests/test_config_loader_remove_prefilter.py`

- [ ] Failing tests:
  - a file without the key gives the same `load_hard_reject_rules()` result and no narrowed rules;
  - each wrong shape and a bad pattern raise `ConfigError`, from both loaders;
  - an orphan entry loads;
  - a reset before any line of a load does not lose the exceptions, and a load of the old file is not kept after a reset;
  - adding or removing another rule keeps the exceptions; removing the narrowed rule drops them;
  - adding a rule drops exceptions already stored for it;
  - set, replace and clear round-trip; an empty list removes the entry;
  - the setter refuses an unknown rule and an exception that matches an empty span;
  - a failed `os.replace` leaves the file intact;
  - two threads adding a rule and setting an exception lose neither.
- [ ] Add `load_rule_exceptions() -> dict[tuple[str, str], tuple[str, ...]]`, uncached.
- [ ] Add `load_title_rules()`, returning `TitleRules(reject_re, suppressor_re, narrowed)` per D3, cached whole in `_hard_reject_cache`. `narrowed` is `None` when there are no exceptions, else the rules compiled singly: those without exceptions, and `(rule_re, except_res)` pairs, matched to their entries by stripped pattern. `load_hard_reject_rules` returns the first two.
- [ ] Add `set_title_rule_exceptions(category, pattern, exceptions)`.
- [ ] Move the duplicated emit, read-back and atomic-replace code of the two writers into one private helper that also writes and verifies `rule_exceptions`. All three writers take the lock.
- [ ] Document the key in the example file, commented out, with a field-neutral example. State that it applies to one rule and `context_suppressors` to all.

**Verify:** `uv run pytest tests/test_config_loader.py tests/test_config_loader_remove_prefilter.py tests/test_filter_proposals_apply.py tests/test_user_rules.py -q` passes.
**Commit:** `feat(rules): let a title rule carry its own exceptions (#1537)`

### Task 2: Every matcher honours exceptions
**Files:** `src/findajob/scorer_prefilter.py`, `src/findajob/title_rule_audit.py` (`rules_hiding`, `find_candidates`, `run_audit`), `src/findajob/notifications/health_check.py`, `tests/test_scorer_prefilter.py`, `tests/test_title_rule_audit_pick.py`, `tests/test_health_check_prefilter_target_overlap.py`

- [ ] Failing tests:
  - an excepted title passes its own rule;
  - another rule that matches still hides it, whether that rule is plain or narrowed, and the reject note names that rule's matched text;
  - the same pattern in a second category still hides it;
  - `context_suppressors` still override every rule;
  - a title the joined regex rejects and no single rule matches stays rejected;
  - a file without exceptions never reaches the second step;
  - `rules_hiding` leaves out a rule whose exception matches;
  - the overlap warning is silent for an excepted phrase, with the same phrase scope as suppressors.
- [ ] Implement D3 in `_hard_reject_match`. Pass exceptions to `rules_hiding` and `find_candidates` as an optional argument that defaults to none; `run_audit` reads them fresh.

**Verify:** `uv run pytest tests/test_scorer_prefilter.py tests/test_scoring.py tests/test_title_rule_audit_pick.py tests/test_title_rule_audit_run.py tests/test_health_check_prefilter_target_overlap.py -q` passes.
**Commit:** `feat(prefilter): apply a title rule's own exceptions before it rejects (#1537)`

### Task 3: Derive the offer
**Files:** new `src/findajob/title_rule_narrow.py`, `src/findajob/title_rule_audit.py` (one new read function, since it owns the SQL for the check tables), new `tests/test_title_rule_narrow.py`

- [ ] Failing tests:
  - the worked example gives "community" and "housing";
  - variants of a good title pass (prefix, suffix, punctuation, case, final "s");
  - no offer when a good title is only the rule's words, or only adds a place or the company;
  - a seniority word is offered only for a good title with no other word left;
  - a word on the always-drop list is never offered;
  - for a rule with alternatives (`sales|account executive`), a word from a branch no sampled title hit is never offered;
  - a rule's word plus "s" or "es" is never offered;
  - a word from a low title is never offered, and no offer when a final pattern lets a low title through;
  - no offer without a low title;
  - no offer when there is no other hidden job, or at exactly half of the other hidden jobs or above;
  - more than 8 words still give an offer;
  - a job whose latest check is low is not a good title;
  - checks before the last decision do not count as good;
  - an already narrowed rule offers only new words, and one that already lets every good title through says so;
  - the hidden jobs are not read when the words already fail;
  - 3 and 60 flagged rules run the same number of statements;
  - a page reuses its answer until a check, a decision, an exception or the clock changes it.
- [ ] `Offer(words, patterns, id)` (`patterns` are the new ones; `id` per D5) and `NoOffer(already_let_through)`. `offers(conn, rules, exceptions, *, now) -> dict[Rule, Offer | NoOffer]`, one entry for each rule passed in. No web imports, no writes, no user-visible text. One statement for the checks and at most two for the hidden jobs.

**Verify:** `uv run pytest tests/test_title_rule_narrow.py tests/test_title_rule_audit_flag.py -q` passes.
**Commit:** `feat(rules): work out which words set a rule's good matches apart (#1537)`

### Task 4: The gates
**Files:** `src/findajob/user_rules.py`, `src/findajob/title_rule_audit.py`, `src/findajob/config_loader.py` (the setter's `known`), `src/findajob/web/routes/jobs.py`, new `tests/test_title_rule_narrow_gate.py`, `tests/test_title_rule_restore.py`

- [ ] Failing tests:
  - narrowing writes the exception, restores the good matches, records `kept` and writes one `config_changes` row;
  - a job another rule or an excluded employer hides stays hidden;
  - a job the user acted on is untouched, and `feedback_log` never changes;
  - a stale `seen` answers `changed` and changes nothing;
  - a second click answers `done` with 0 restored, and undo on a rule with no exceptions answers `done`;
  - a locked database answers `not_saved` from both gates, with the file unchanged;
  - a restore error puts the old exceptions back, and the loaded rules match the file again;
  - a write error answers `not_saved`;
  - undo clears the exceptions, hides new matches again and leaves restored jobs alone, and lists the removed patterns in its history row;
  - narrow, store 6 low checks, undo: the rule is picked for checks again;
  - "Hide jobs like this" with the text of a narrowed rule clears its exceptions;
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
  - the card has three buttons with an offer, and when the rule already lets every good match through; without either it has two buttons. Without an offer it also has the reason sentence at the end of the line (string 3, or string 9 when the rule already lets every good match through);
  - strings 1 to 9 and 12 match word for word, and no pattern appears in the HTML;
  - the summary card is unchanged, shows neither new button nor sentence, and derives nothing;
  - an unreadable rules file still answers 200.
- [ ] Add both POST routes. Add `rule_narrowed` and `rule_widened` to `DONE_CODES` and the two notice functions, and `rule_changed` and `rule_not_saved` to `ERROR_CODES` and the Next steps `NOTICES`.
- [ ] Read the exceptions before the database snapshot. Derive offers with `page_offers`, only for flagged rules that get their own card; the page can poll every 10 seconds.

**Verify:** `uv run pytest tests/test_web_htmx_guard.py tests/test_web_learned.py tests/test_next_steps.py tests/test_web_next_steps.py tests/test_web_next_steps_copy.py tests/test_web_title_rule_check.py -q` passes.
**Commit:** `feat(next): offer to keep a rule but show jobs like the good matches (#1537)`

### Task 6: Learned and the rules page
**Files:** `src/findajob/web/learned.py` (`rules_card`), `src/findajob/web/routes/learned.py`, `src/findajob/web/routes/filter_proposals.py`, `src/findajob/web/templates/learned/_rule_check.html`, `learned.html`, `rules.html`, `tests/test_web_learned_rule_check.py`, `tests/test_web_user_rule_undo.py`

- [ ] Failing tests:
  - a flagged rule with an offer shows strings 1 and 2 under the flag line on both pages;
  - a flagged rule without one shows string 3 there, or string 9 when it already lets every good match through;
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
**Verify:** compare the doc text with the merged behaviour and the strings above; `git diff --check` is clean.
**Commit:** `docs: per-rule title exceptions (#1537)`

### Order
- Tasks 1 to 7 in order. Tasks 2 and 3 are independent of each other. Tasks 5 and 6 share files.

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
- `docs/troubleshooting.md`: exceptions in the overlap row.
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
| The user can narrow a flagged rule in plain words, when a safe set of words exists | 3, 4, 5, 6 |
| Exceptions apply before the reject; `context_suppressors` unchanged | 2 |
| Shape documented; an existing file loads unchanged | 1, 7 |
| Tests: passes its own rule, another rule still hides it | 2 |

- [ ] Every string on screen is in the table above.
- [ ] No placeholder text is left.
- [ ] `Rule`, `Offer.id` and the status names agree across Tasks 1 to 6.
- [ ] Examples are field-neutral and name no person, host or instance.

## Settled while building

- Pages call `page_offers()`. It and `offers()` can raise `ConfigError`, and a page then shows no offer.
- Narrowing answers `done`, `gone`, `changed` or `not_saved`. Undo and Keep answer `done`, `gone` or `not_saved`.
- The classic board's "Add exclusion rule" clears a narrowed rule's exceptions too, and says string 8 when it cannot (D6).
- The rules page's title-rule buttons answer on Learned, as Show and Keep do.
- A rules file that cannot be read (bad YAML, text that is not UTF-8, or one that cannot be opened) answers `not_saved` (string 8) from the Show, Keep, narrow, hide-again and Undo gates, never "already undone". Narrow and hide-again also answer it for a `rule_exceptions` entry that cannot be read; Keep reads only the list of rules. The suggested-rule revert answers it for a YAML or rules error, not for text that is not UTF-8.
