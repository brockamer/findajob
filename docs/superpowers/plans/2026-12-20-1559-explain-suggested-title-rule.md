# #1559 — Explain what a suggested hide-title rule does, and how to undo it

## Goal + scope

The suggested-rule card on Next steps ("findajob suggests a rule / Hides titles with “…”") does not say what
accepting does, where hidden jobs go, how to undo it, or what it is based on, so a user cannot safely answer it.
This plan rewrites the card in plain words, adds a confirmation with Undo after "Hide them", makes "No, keep
showing them" clear the card until more passes like it appear, retires suggestions that no longer have enough
passes behind them, stops reasons the user explicitly said are not about the job kind from feeding title
rules, and makes the reject-reasons setting that feeds title rules unambiguous. It also corrects the Undo
text, which claimed every hidden job comes back.

Not in scope: narrowing a rule instead of removing it (#1537); changing which jobs Undo restores (the text is
corrected to match today's behaviour instead); any change to a running instance's config.

All user-visible strings below were approved before building. Use them word for word.

## Decisions (settled before building)

- D1. Jobs waiting in Check (`manual_review`) are not touched by a rule: they stay until the user decides them.
  A rule re-scores only `stage='scored'` jobs (`filter_proposals._ACTIVE_STAGES = ("scored",)`), and preview /
  danger counts follow.
- D2. The confirmation names no number (the apply count includes jobs that were already weak matches).
- D3. Location / pay / company: a reason whose explicit `scorer_scope` answer is `company` or `none` never feeds
  a title rule, even when ticked as title-signal. Unanswered reasons are unchanged (no effect without an answer).
- D4. A skipped suggestion comes back (to `pending`) only when its pass count is higher than the count stored on
  the row when it was skipped. Pending rows are refreshed each run (count, sample, reason, preview); a pending row
  that is no longer a candidate becomes `status='retired'`. A retired row that qualifies again returns to
  `pending`. `applied` and `reverted` rows are never touched (Undo promises a reverted rule is not suggested again).
- D5. No migration: `filter_proposals.status` has no CHECK constraint (migration 0011).

## Approved strings

`<w>` is the rule's words (e.g. `program manager`), `<n>` the pass count, `<examples>` up to 3 example titles
each in “curly quotes”, joined `“A”`, `“A” and “B”`, `“A”, “B” and “C”`.

| Where | Text |
|---|---|
| Card title | `Hide jobs with “<w>” in the title?` (fallback when the pattern is not a generated one: `findajob suggests a rule`) |
| Card line, sentence 1 | `You passed on <n> jobs like these, such as <examples>.` — `<n>`=1: `You passed on 1 job like this, such as <examples>.` — no examples: drop `, such as <examples>`. — `<n>` 0/NULL: `Based on jobs you passed on.` |
| Card line, sentence 2 | `Hide them and findajob hides these in your list now, and new ones it finds. You can still see them under Weak matches on All jobs, and undo this any time on Learned.` |
| Buttons | `Hide them` / `No, keep showing them` (`rule_button_words.SKIP`; the rules page uses the same constant) |
| After Hide them (Next steps notice) | `Done. findajob hides jobs with “<w>” in the title now and any new ones it finds.` + an `Undo` button. Fallback without words: `Done. findajob hides jobs like these now and any new ones it finds.` |
| After Undo from that notice | `Rule undone. Those jobs are back.` (existing `learned.NOTICES["rule_undone"]`) |
| After No, keep showing them | `OK, findajob will keep showing them. It will ask again only if you pass on more jobs like these.` |
| Undo sheet body (Learned + rules page, `learned_route.UNDO_BODY`) | `Jobs this rule hid when you turned it on come back. findajob won't suggest this rule again.` |
| Settings → Reject reasons, checkbox label | `The title itself was the problem. findajob learns to hide titles like it.` |
| Settings → Reject reasons, hint under the intro | `Not for location, pay or company.` |

The summary card (more than `PER_KIND_MAX` rules) is unchanged. A card with danger keeps its single
"Have a look" button, with the new title and line.

## Tasks

### Task 1 — Mining guard and suggestion lifecycle (backend)

**Files:** `src/findajob/analyze_feedback.py`, `src/findajob/config_loader.py`, `src/findajob/filter_proposals.py`,
tests `tests/test_analyze_feedback*.py` / `tests/test_filter_proposals*.py` (extend the existing files).

- [ ] `config_loader`: expose the explicit scopes publicly (`explicit_scorer_scopes()`; keep the private name as an
      alias or update callers). In `_prefilter_candidates`, drop from `title_signal_reasons` every reason whose
      explicit scope is `company` or `none`; a legacy label (`REJECT_REASON_ALIASES`) follows its new label.
- [ ] Test: a ticked reason answered `none` contributes no candidate; ticked + unanswered still does; ticked +
      `role` still does.
- [ ] `_ACTIVE_STAGES = ("scored",)` (D1). Test: apply leaves a matching `manual_review` job's score untouched and
      out of `affected_jobs`; danger counts ignore it.
- [ ] `generate_proposals`: implement D4. No early return before the retire step when there are no candidates.
      Log `filter_proposal_retired` / `filter_proposal_resurfaced` with `proposal_id`. Return value: rows that
      became pending (new + resurfaced). Tests: refresh of a pending row's count/sample; retire when no longer a
      candidate (including the empty-candidates case and the target-role guard); skipped returns only on a
      higher count; equal count stays skipped; retired returns when it qualifies; applied and reverted untouched.
- [ ] `skip_proposal` unchanged (the row's `support_count` at skip time is the bar, kept fresh by the refresh).

**Verification:** `uv run pytest tests/test_filter_proposals*.py tests/test_analyze_feedback*.py -q` passes.
**Commit:** `fix(rules): retire stale rule suggestions, bring a skipped one back only on more passes (#1559)`

### Task 2 — The card in plain words (Next steps + shared words)

**Files:** `src/findajob/web/next_steps.py` (`_rule_card`, `rule_steps` select `support_count`),
`src/findajob/web/learned.py` (a `rule_phrase(pattern) -> str | None` beside `rule_words`, returning the bare
words of a generated pattern), `src/findajob/web/rule_button_words.py`, tests `tests/test_next_steps.py`,
`tests/test_web_next_steps_copy.py`, `tests/test_web_next_steps_in_place.py`, `tests/test_routes_filter_proposals.py`
and any other test pinning `"Skip"` for the rule buttons (do not touch `decide.SKIP`).

- [ ] Card title/line per the table. The line is sentence 1 + space + sentence 2.
- [ ] No pattern syntax ever (existing `test_the_card_never_carries_the_pattern` keeps passing).
- [ ] Copy tests pin each new string word for word, including the singular and no-example forms.

**Commit:** `fix(next): say what hiding a title does, where hidden jobs go and how to undo it (#1559)`

### Task 3 — Confirmation with Undo, skip notice, Undo text

**Files:** `src/findajob/web/return_to.py` (`next_url(..., rule: int | None)` kept only with `done`, only a
positive int ≤ `MAX_N`-style bound), `src/findajob/web/routes/filter_proposals.py` (apply / skip / revert with
`next=next`), `src/findajob/web/routes/next_steps.py` (read `rule`), `src/findajob/web/next_steps.py`
(`DONE_NOTICES` gains `rule_undone`, `rule_skipped`; a `rule_result(db, done, raw_rule)` returning the notice
text and the Undo action, or `None`), `src/findajob/web/templates/next_steps/next.html`,
`src/findajob/web/routes/learned.py` (`UNDO_BODY`), tests.

- [ ] Apply, non-HTMX, `next=next`, result `applied` → 303 `/next/?done=rule_hidden&rule=<id>`. `noop` → `/next/`.
      `needs_confirm` unchanged.
- [ ] `rule_result` shows only when `done == "rule_hidden"` and the row's status is `applied` now (a reload after
      Undo, a stale or crafted id show nothing; nothing from the request is echoed). Words come from the DB row.
- [ ] The notice's Undo is a plain `<form method="post">` to `/board/filter-proposals/<id>/revert` with hidden
      `next=next` (the route is already in `PLAIN_FORM_ROUTES`; confirm `tests/test_web_htmx_guard.py` passes).
- [ ] Revert with `next=next` → `/next/?done=rule_undone`, or `action_error=rule_gone` (add its sentence to the
      Next steps notices from learned's, if not there).
- [ ] Skip with `next=next` → `/next/?done=rule_skipped`.
- [ ] `UNDO_BODY` per the table; grep for other copies of "come back as they were" and fix them the same way.
- [ ] Tests: each redirect; the notice and Undo form render; reload after Undo shows no notice; unknown id /
      non-applied id / non-numeric `rule` show nothing.

**Commit:** `fix(next): confirm a hidden title with an Undo, and say what Undo really restores (#1559)`

### Task 4 — Reject-reasons setting wording

**Files:** `src/findajob/web/templates/settings/reject_reasons.html`, `tests/test_settings_reject_reasons.py`.

- [ ] Checkbox label and hint per the table. Rewrite the intro paragraph's "Tick **title-signal** …" sentence to
      use the new label words; the tooltip says the same thing in plain words (no "title-signal" jargon).
- [ ] Copy test pins both strings.

**Commit:** `fix(settings): make the reason that teaches title rules say what it means (#1559)`

### Task 5 — Docs

See Documentation Impact. **Commit:** `docs: suggested title rules — lifecycle and card (#1559)`

## Documentation Impact

- `AGENTS.md` § Rejection-Driven Filter Proposals Are Human-Gated: add that each refresh updates pending
  suggestions, retires ones that no longer qualify, brings a skipped one back only on more passes, never touches
  applied/reverted, and that a reason explicitly answered company / just-this-posting never feeds a rule; a rule
  never touches jobs waiting in Check.
- `docs/architecture/web-frontend.md`: the Next steps rule card, its confirmation/Undo notice and the
  `done=rule_hidden&rule=` / `rule_skipped` / `rule_undone` codes, where the doc lists Next steps notices.
- `CHANGELOG.md` `[Unreleased]` → `### Changed`: one entry, no migration required.
- Docstrings of `_rule_card`, `generate_proposals`, `_prefilter_candidates`, the three routes.
- README / getting-started: none (no install or quick-start change).

## Verification gate

- Focused: `uv run pytest tests/ -q -k "filter_proposal or next_steps or analyze_feedback or reject_reasons or learned or htmx_guard or rules"`.
- `uv run ruff check src/ scripts/ tests/`, `uv run ruff format --check src/ scripts/ tests/`, `uv run mypy src/findajob/`.
- Full suite: CI (serial) is the gate; a local full run needs a foreman slot.

## Self-review checklist

- AC1 (what is hidden, now and new) → Task 2 sentence 2. AC2 (where to see, how to undo, place works) → Task 2
  + Task 3 (Weak matches holds `scored` score-1 jobs; Undo on Learned exists). AC3 (count, which jobs, non-title
  passes excluded) → Task 2 sentence 1 + Task 1 guard + Task 4. AC4 (confirmation with undo) → Task 3. AC5
  (decline clears, returns only on new evidence) → Task 1 D4 + Task 3 skip. AC6 (no pattern syntax) → Task 2.
- No `TBD`/`TODO`. Strings identical between this table, code and tests.
