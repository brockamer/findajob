# Plan: #1405, the Learned page and the Spending page (part of #1395, PR 7 of 9)

Branch `feature/1405-feat-web-learned-page-and-a-spending-page`, base `origin/main` at `22a4c581`. The plan follows `docs/superpowers/README.md` § Plan structure. Line references are to `22a4c581`.

It builds on:
- **#1399:** `ui/base.html`, and the `step`, `card`, `chip`, `button`, `sheet`/`sheet_trigger` and `toast` macros in `ui/_components.html`, plus `tests/plain_copy.py`.
- **#1400 and #1401:** `job_story.days_ago` and `format_day`, `return_to`, and the `?done=` / `?action_error=` notice pattern (`job_actions.NOTICES`, `DONE_NOTICES`).
- **#1404:** `next_steps` (the Also group and `setup_steps`), `db.read_snapshot`, and the statement-count guard (`tests/test_web_next_steps.py:719-753`).

**Design source.** The concept C extract (maintainer-private):
- the Learned mockup ("What findajob learned", five cards in a two-column grid, one column on a phone);
- inventory rows G02, G03, H02, C16, J16, T09, L01–L04, W06 and M06;
- the rulings: money only on Spending, plain language, and the new pages unlinked until #1406.

The mockup's names, counts and reason examples are fictional and are not copied. Fixtures use:
- companies "Lakeside Supply" and "Riverbend Goods";
- titles "Operations Coordinator" and "Office Manager";
- hosts `example.org`;
- reject reasons from `config/reject_reasons.yaml.example` ("Skills Mismatch", "Geography", "Compensation").

## Goal + scope

**Goal.**
- **`GET /learned/`** shows what findajob has learned, as five cards:
  1. **Is the match working?** The score-check verdict in plain words.
  2. **Why you passed.** Reject reasons with counts.
  3. **Rules in use.** The applied suggested rules, each with an Undo that calls the existing revert gate.
  4. **Companies found for you.** From the weekly discovery file.
  5. **Emails you confirmed.** Rejection emails confirmed this month.
- **`GET /spending/`** shows, in one place: this week, this month so far, likely this month (against the monthly budget when one is set), credit left, and cost per job.
- **The three existing review pages are restyled in place** on `ui/base.html` with plain copy. Their URLs, routes and POST contracts do not change:
  - `/board/score-check/` becomes the "Is the match working?" details page;
  - `/board/filter-proposals/`;
  - `/board/rejections-review/`.
- **Optional, separable last task:** the "budget nearly used / used up" and "credit running low" cards deferred from #1404 go into the Next steps Also group, worded with no money figures.

**This PR adds:**
- **Pages:** two GET pages, `/learned/` and `/spending/`. Both are mounted behind the onboarding guard and linked from no old page. Like `/jobs/` and `/next/`, they stay unlinked until #1406.
- **No new unsafe route.** Learned's Undo is a plain `<form>` that posts to the existing `POST /board/filter-proposals/{id}/revert`, which is already in `PLAIN_FORM_ROUTES` (`tests/test_web_htmx_guard.py:80`). That route gains one allow-listed form field, `next=learned`, the same pattern as `POST /board/trigger-triage` `next=decide` (`routes/board_actions.py:1152-1182`). Without it, the route answers exactly as today. The restyled review pages keep their HTMX posts to the same routes and need no route change, except that the apply route's error fragment becomes a fixed sentence.
- **No migration.** Every read is from existing tables (`cost_log`, `filter_proposals`, `feedback_log`, `rejection_suggestions`, `jobs`) or existing files (`candidate_context/discovered_companies.json`, `config/spend_ceiling.txt`). Confirmed: there is no schema change and no `migration-required` label.
- **No new job writer.** The only write reachable from a new page is `filter_proposals.revert_proposal` (`filter_proposals.py:236-280`), reached through its existing route. Nothing changes in the gate.

**Architecture.**

| Layer | What | New or reused |
|---|---|---|
| Cost math | `cost_rollups.likely_this_month`, `recent_job_costs`, `job_breakdowns` (one query for many jobs) and `typical_job_cost` | new helpers inside `cost_rollups.py`, as `AGENTS.md` § Cost Tracking requires |
| Cost math (reused) | `spend_this_month` (`cost_rollups.py:221`), `weekly_spend` (`:113`) | reused |
| Budget and credit | `config_loader.load_spend_ceiling` (`config_loader.py:709`), `openrouter_credits.credit_remaining` (`openrouter_credits.py:144`, `CreditInfo.state` normal, amber or red), threshold `spend_ceiling._WARNING_THRESHOLD = 0.80` (`spend_ceiling.py:49`) | reused |
| Spending rules | `web/spending.py`: `Spending` view model, `budget_state`, operation-to-group words through `model_resolver.role_info(...).cost_operations` | new. Plain Python. |
| Learned rules | `web/learned.py`: `match_summary`, `passed_reasons`, `rules_in_use`, `rule_words`, `companies`, `emails_confirmed`, `NOTICES` | new. It reuses `calibration.score_check` (`calibration.py:343`), `scoring._feedback_clusters` (`scoring.py:83`), `discoveries.load_discoveries_summary` (`discoveries.py:27`) and `job_story.days_ago` / `format_day`. |
| Pages | `routes/learned.py` (`GET /learned/`), `routes/spending.py` (`GET /spending/`), `templates/learned/`, `templates/spending/` | new |
| Undo | `return_to.LEARNED` / `wants_learned` / `learned_url`; `routes/filter_proposals.py` `revert` reads `next` | additive change to an existing route |
| Restyle | new template files under `templates/learned/` for the three review pages; their GET routes switch template names | in place. The old templates stay in the tree for rollback (#1406 AC). |

**Not in scope.**
- **Linking `/learned/` or `/spending/`** from the nav, from `/` or from any old page. #1406 does that:
  - it repoints "Learned" in `ui/base.html:14`, which keeps `/board/score-check/` here, as #1404 kept "Next steps" → `/`;
  - it adds Spending to the Setup menu;
  - it removes the nav spend chips.
- **Removing old money surfaces:** the nav chips (`_nav_credits.html`), the burn-rate widget (`_cost_widget.html`, `routes/landing.py:35-52`), the Applied cost column and the Materials breakdown. They retire at #1406.
- **The refused-action toast (M06)** pointing at Setup › Spending. That is #1406.
- **Undo for the user's own rules** ("Hide jobs like this…" and the board's Exclude write `hard_rejects.operator_added` and profile Excluded Categories). No revert gate exists for them: `remove_prefilter_title_pattern` is called only by `filter_proposals.revert_proposal` (`filter_proposals.py:243`). See Open question 5.
- **Plain words for the suggested-rule card on Next steps** (#1404 Q16). This PR adds `learned.rule_words`; reusing it on `/next/` is a one-line follow-up (Open question 13).
- **Moving rejection-review confirm onto a `request_*` gate** (see Findings, drift 4).
- **Dark mode** (#1408).

## Rulings (foreman, 2026-12-02)

- **Strings:** all approved as written, with two edits: string 3 now starts "findajob's questions…", and string 54a is new for a key with no limit.
- **Open questions 1–14:** every recommendation approved as written.
- **Drift:** fix the `AGENTS.md` notify-stats claim in this PR (Task 11). The rejection-review confirm bypass goes on #1406's list. `per_job_cost` has no caller that avoids one query per job, so Task 1 **deletes it** as dead code with its two tests (foreman follow-up ruling, option A; this replaces "gets its caller").
- **Credit (string 54a):** `_fetch` already tells a no-limit key apart from a failure: the body is valid and `limit_remaining` is null. Task 2 adds `credit_lookup() -> CreditLookup(status: "ok" | "no_limit" | "unknown", info)`, which shares the existing cache. `credit_remaining()` keeps its contract (`None` for both no-limit and unknown) by wrapping it.
- **String 39, singular (foreman, 2026-12-02):** the confirm heading reads "This would also hide 1 good or strong match" for one job (string 39a) and "…{d} good or strong matches" for 2 or more.
- **String 13 (foreman, 2026-12-02):** it is the empty state of "Jobs you passed on" on the rules page.
- **String 5 (foreman, 2026-12-02):** it also appears under the verdict on the match-details page ("Based on {n} applications with an answer."), on purpose.
- **Task 4 budget link:** D7 wins. The budget button shows only with no budget ("Set a budget") or with a nearly-used / used-up notice ("Change budget").
- **Task 9 link (foreman, 2026-12-02):** Next steps may link to `/spending/` only from a money card (button "See spending"), never in its default state. `tests/test_web_spending.py` keeps `/`, the dashboard, Jobs and Learned strictly unlinked, and pins `/next/`'s default state and the link-only-from-a-card cases.

## Global constraints (every task)

- **The repo is public.** Use the fictional data above. The concept's names, counts and reason examples must not appear anywhere.
- **User-facing strings.**
  - Every visible string, including aria labels and `title` attributes, must be in [New user-visible strings](#new-user-visible-strings) and approved before Task 4.
  - If a task needs another string, stop and report. Do not invent copy.
  - Every new or restyled page passes `assert_plain` (`tests/plain_copy.py`). That bans "score", "scored", "scoring", "regex", "stage", "triage", "token", "openrouter" and model names.
- **Setup, once per worktree:** `uv sync --extra dev`. Then check that `uv run python -c "import findajob; print(findajob.__file__)"` prints a path under this worktree. The shared venv's editable install points at another checkout.
- **Testing:**
  - Run focused tests only, `uv run pytest <files> -q -rf`, in the foreground, one process at a time. **Never run the full suite inside a task.**
  - `ruff check`, `ruff format --check` and `mypy` are always fine.
  - Use `tests/job_page_seed.make_base`, `seed_job`, `add_stage`, `seed_cost` (`:129`) and `client_for`, with `tmp_path` bases.
  - Pin `TZ=UTC`. Pass `now=` to cost helpers.
  - Patch `openrouter_credits.credit_remaining` in every web test (and call `reset_cache_for_tests`) so no test reaches the network.
  - Pair every containment assert with a negative assert in the same test.
- **Existing tests.** Only the assertions named in a task may change. If any other assertion fails, report it. Do not rewrite it.
- **Git.**
  - Add files by name only.
  - Before each commit, check that `git branch --show-current` starts with `feature/1405`.
  - Every commit message ends with the session's attribution lines.

## Findings (today's code)

**Where each card and figure gets its data:**

| Item | Source (file:line) | Exists? |
|---|---|---|
| Is the match working? | `calibration.score_check(db)` (`calibration.py:343`) → `ScoreCheck.relevance` (`Bands`: `verdict`, `jobs`, `bands`) and `waiting`. Verdict gates are in `CalibrationParams` (`:61-87`). The page is `routes/score_check.py:67-82` and `templates/board/score_check.html`. The old dashboard links to it at `templates/board/dashboard.html:7`. | yes. The copy is not plain: `TITLE`, `HEADLINES` and `band_line` use "score" and "scored". |
| Band words | `DEFAULT_PARAMS.band_labels = ("6 or lower", "7", "8", "9–10")` (`calibration.py:64`). `match_mark` words: 8–10 Strong, 7 Good, 5–6 Fair, ≤4 Weak (`ui/_components.html:56-64`). The bands do not line up with the words. | Open question 3 |
| Why you passed | `scoring._feedback_clusters(conn)` (`scoring.py:83-104`) gives `{reason: [titles]}`, leaving out housekeeping reasons and synthetic jobs. Unique titles per reason: `routes/filter_proposals.py:44-50` (`_path_a`). The panel is `templates/board/_path_a_panel.html` ("Jobs you turned down"). | yes |
| Rules in use | `filter_proposals WHERE status='applied'` (`routes/filter_proposals.py:62-68`, `LIMIT 20`). The revert gate is `filter_proposals.revert_proposal` (`filter_proposals.py:236-280`): it removes the `auto_added` rule, restores scores, writes `config_changes` with `'auto_tuner_revert'` and sets `status='reverted'`. Route: `POST /board/filter-proposals/{id}/revert` (`routes/filter_proposals.py:143-150`). Without HX it answers 303 to `/board/filter-proposals/`; with HX, an empty 200. | yes |
| Rule in plain words | Generated patterns are `\b` + `\s+`-joined `re.escape`d n-gram tokens + `\b` (`analyze_feedback.py:288-289`). Apply stores the possibly edited final pattern (`filter_proposals.py:203-206`). `support_sample` holds up to 3 example titles. | **new** (`learned.rule_words`, D4) |
| Undo is one-way | `pattern_norm` is UNIQUE and generation uses `INSERT OR IGNORE` (`filter_proposals.py:110-114`), so a reverted rule is never suggested again. | fact for the copy |
| Companies found | `discoveries.load_discoveries_summary(base_root)` (`discoveries.py:27-66`): `count`, `generated_at_date`, `days_since`, `is_stale` (more than 10 days), `top_names` (first 5). Board line: `templates/board/_discoveries_widget.html`. | yes |
| Emails confirmed | `rejection_suggestions.user_action IN ('confirmed','reassigned')` with `user_action_at` (UTC `%Y-%m-%d %H:%M:%S`; `routes/rejections_review.py:190,255`). Pending count: `:279`. | yes. The count is new. |
| This week | `cost_rollups.weekly_spend(conn, weeks=1, tz)` (`cost_rollups.py:113`), weeks starting Sunday in the local zone. | yes |
| This month so far | `cost_rollups.spend_this_month(conn, tz, now=)` (`:221`), used by the nav chip (`web/app.py:81-111`) and the gates. | yes |
| Likely this month | **No calendar-month projection exists.** `projected_monthly` (`:171-193`) is the last 7 days × 30/7 on a rolling UTC window. It is unrelated to month-to-date and can print below "this month so far". | **new helper** (Open question 1) |
| Monthly budget | `config_loader.load_spend_ceiling()` (`config_loader.py:709`); settings page `/settings/spend-ceiling/`. "Nearly used": the chip says 90% (`web/app.py:105`), the ntfy alert says 80% (`spend_ceiling.py:49,110`). | yes. **Two thresholds** (Open question 8). |
| Credit left | `openrouter_credits.credit_remaining()` (`openrouter_credits.py:144-159`): `CreditInfo(remaining_usd, state)`. It is a live HTTP call with a 5 s timeout; the result, `None` included, is cached for 5 minutes. `None` means no key, a failure, or a key with no limit. | yes |
| Cost per job | `per_job_cost` / `per_job_breakdown` (`cost_rollups.py:38-75`) work one job at a time. The board sums inline instead (drift 2). `cost_log.operation` is a role name or `score` / `rescore`; `RoleInfo.cost_operations` and `group` (`model_resolver.py:123-131,243-262`) map an operation to a group. | **new** grouped helpers |
| Money format | `routes/settings_models.format_cost` (`settings_models.py:121-128`): "0.2¢", "12¢", "$1.10". | yes, reused |

**Drift to report:**
1. **The "notify-stats projection" does not exist.** `AGENTS.md` § Cost Tracking and `docs/architecture/models-and-paths.md:162` list it as a `cost_rollups` consumer, but `scripts/notify.py` (47 lines) and `findajob/notifications/` contain no cost code. `projected_monthly` has one caller, `routes/landing.py:35-52`.
2. **`per_job_cost` has no caller.** The "Applied cost cell" sums inline SQL at `web/filters/registry.py:156`, `routes/board.py:395-396` and `routes/board_actions.py:201-202`. The cost surfaces list in `AGENTS.md` and `file-map.md:46` is out of date.
3. **Small inconsistencies in the cost math:**
   - The chip warns at 90% and the alert at 80% (above).
   - The burn widget reads `os.environ["TZ"]` (`landing.py:42`), not `timeutil.local_tz()`. The two have the same value.
   - `weekly_spend` and `projected_monthly` count `rescore` as "prep" (`operation != 'score'`).
4. **Rejection-review confirm and reattribute** call `actions.handle_not_selected` directly (`routes/rejections_review.py:186,250`). They do not go through `request_not_selected` (`actions.py:2290`), as `AGENTS.md` § Web is the Write Surface asks. This PR does not touch those handlers' logic. Flag it as a follow-up for #1406's "Before switch-over" list.
5. **`ui/base.html:14`** points "Learned" at `/board/score-check/`. `tests/test_web_ui_shell.py:185,197` pin it.

**Shell and layout facts.**
- The old layout sets `hx-boost="true"` on `<body>` (`templates/base.html:20`). A boosted click from an old page to a page on `ui/base.html` keeps the old `<head>`. Restyling in place therefore needs `hx-boost="false"` on the old links into the three pages:
  - `templates/board/dashboard.html:7` (score check);
  - `templates/board/_filter_proposals_widget.html:11`;
  - `templates/board/_rejections_widget.html:12`;
  - the notification CTA link (`templates/notifications/_row.html:62`; `cta_url` can be any path).
- The `step` macro is at `ui/_components.html:85-94`, `card` at `:72-74`, `sheet` and `sheet_trigger` at `:99-112`. CSS sections end with `/* --- next steps (#1404) --- */` at `static/ui.css:1362`.
- `htmx_errors.js` shows a toast for an HTMX 4xx. The restyled rejection page keeps that behaviour for its 409s.

## Design decisions

### D1. URLs, mounting and guard classification
- **`GET /learned/`** (`routes/learned.py`) and **`GET /spending/`** (`routes/spending.py`), each `include_router(..., dependencies=_guard)` beside `next_steps` (`routes/__init__.py:118`).
- Both are GET, so they need no `require_htmx` and no `PLAIN_FORM_ROUTES` entry. A new test pins that no route with a method other than GET or HEAD has a path starting with `/learned` or `/spending`.
- **Modified unsafe routes:** only `POST /board/filter-proposals/{proposal_id}/revert`, which gains `next: str = Form("")`. It stays in `PLAIN_FORM_ROUTES` unchanged; `tests/test_web_htmx_guard.py` is not edited.
- `POST .../apply` changes only its `ConfigError` body (D6). It stays classified as it is.
- **Unlinked:** no old page and no restyled page links to `/learned/` or `/spending/`. The restyled pages are reachable from the old dashboard, so linking them to `/learned/` would un-hide it. A test pins this.
- `/learned/` links *to* the restyled pages, and `/spending/` links to `/settings/spend-ceiling/` and job pages. Those are links from a new page to existing pages.

### D2. One snapshot; slow reads outside it
- Each page reads the database inside one `read_snapshot(db)` (`db/__init__.py:102`).
- `credit_remaining()` (HTTP), `load_spend_ceiling()` (file), `load_discoveries_summary` (file) and the role-file reads for group words run **before** the block. The page stays correct when a call lands mid-request.

### D3. Learned cards (`web/learned.py`)

| Card | Rule | Button |
|---|---|---|
| Is the match working? | `score_check(db).relevance`: the verdict sentence (plain map, strings 6–9). "Based on N applications with an answer." where N = `relevance.jobs`, left out when N = 0. | **Details** → `/board/score-check/` |
| Why you passed | `passed_reasons(db)`: the `_path_a` rule moved here (unique titles per reason, most first). `routes/filter_proposals.py` delegates to it. The card shows the top 3 as "{reason}: {n} jobs" joined by " · ". | **See all** → `/board/filter-proposals/#passed` (only when there are more than 3 reasons) |
| Rules in use | `rules_in_use(db)`: every `status='applied'` row, newest `decided_at` first, with no `LIMIT`, so the count equals the list. Each row shows `rule_words(...)`, "Added {day}" (`job_story.format_day`) and an **Undo** `sheet_trigger`. | Undo (D5) |
| Companies found for you | `load_discoveries_summary(base_root)`; `days_ago(generated_at_date)`; stale and never-run variants | none (Open question 6) |
| Emails you confirmed | count `user_action IN ('confirmed','reassigned')` and `user_action_at >= timeutil.day_window_start_utc(today.day)`. That is local midnight on the 1st, so no new month helper is needed. With pending > 0, a second line and a button. | **Answer** → `/board/rejections-review/` (only while some are pending) |

Notices: `?done=rule_undone` and `?action_error=rule_gone` map through `learned.NOTICES`. Any other value shows nothing and is never echoed.

### D4. `rule_words(pattern, support_sample)`
1. If `pattern` fully matches `^\\b(TOK)(\\s\+TOK)*\\b$`, where each TOK is a run of word characters or escaped characters, unescape the tokens and return "Hides titles with “{w1 w2}”".
2. Otherwise, with a non-empty `support_sample`, return "Hides titles like “{first example}”", cut to 60 characters plus "…".
3. Otherwise return "A rule you edited".

The pattern itself is never rendered outside the restyled page's **Advanced** disclosure.

### D5. Undo (reuses the revert gate)
- The `sheet` holds a plain `<form method="post" action="/board/filter-proposals/{id}/revert">` with a hidden `next=learned`.
- **Route:** when the request has no `HX-Request` and `return_to.wants_learned(next)` is true, it answers 303 to `/learned/?done=rule_undone` if `revert_proposal` returned `True`, otherwise to `/learned/?action_error=rule_gone`.
- Any other request answers exactly as today.
- `return_to` gains `LEARNED = "learned"`, `LEARNED_PATH = "/learned/"`, `wants_learned()` and `learned_url(done=None, error=None)`.
- On the restyled `/board/filter-proposals/`, the same sheet partial posts without `next`, so today's non-HX 303 back to that page applies.

### D6. Restyled review pages (in place; Open question 2)
For each page: a new template under `templates/learned/` extends `ui/base.html`, and the route's `name=` switches to it. The old template file stays.

- **`/board/score-check/`** → `learned/score_check.html`.
  - `routes/score_check.py` gets plain `TITLE`, `HEADLINES` and `band_line` (strings 6–9, 15–17). `SCOPE_LINE` and `waiting_line` are already plain and stay.
  - Band rows stay under a collapsed Details.
  - The verdict map lives in `learned.py`, and the route imports it, so the card and the page agree.
- **`/board/filter-proposals/`** → `learned/rules.html`, `learned/_rule_card.html` (pending suggestion) and `learned/_rule_confirm.html`.
  - The `card` GET (`:90-104`) and the needs-confirm reply (`:118-128`) render the new fragments. HTMX `hx-post` / `hx-target="#proposal-{id}"` / `outerHTML` are kept exactly.
  - The `ConfigError` reply (`:116`) becomes a fixed plain sentence (string 33) in a `.notice` element. The exception text, which quotes the pattern, is no longer echoed.
  - The page shows three sections: Suggested, In use (the `rules_in_use` list and the undo sheet without `next`), and "Jobs you passed on" (`passed_reasons`, with up to 3 sample titles, `id="passed"`).
- **`/board/rejections-review/`** → `learned/emails.html`.
  - It keeps HTMX confirm, dismiss and reattribute with `#suggestion-{id}` targets.
  - It drops the sender, confidence, the reason code and the `(stage)` suffixes.
  - The body excerpt goes under "Show the email". Different job… is a `sheet` holding today's `<select name="job_id">` (`_load_legal_reattribute_targets`, `:78-94`), with options "{title} at {company}".
- **Old links into these pages** get `hx-boost="false"` (Findings, shell facts).

### D7. Spending (`web/spending.py`)

| Tile | Rule |
|---|---|
| This week | `weekly_spend(db, weeks=1, tz=local_tz())[-1]`: prep + scoring |
| This month so far | `spend_this_month(db, tz=local_tz())`. Sub-line: "Of your {B} monthly budget." when `load_spend_ceiling()` is set, otherwise "No monthly budget." plus **Set a budget** |
| Likely this month | `cost_rollups.likely_this_month(db, tz, now=)` = month so far + (spend over the last 7×24 h ÷ 7) × days left in the local month. It is never below month so far. |
| Credit left | `openrouter_credits.credit_lookup()` (new, Task 2): `ok` gives the figure, plus the "Running low." pill when the state is not `normal`; `no_limit` (a valid answer whose `limit_remaining` is null) gets string 54a; `unknown` (no key or any failure) gets string 54. |

- **Budget state** (`spending.budget_state(spent, ceiling)` → `"none" | "ok" | "nearly" | "used_up"`): `used_up` at ≥ 1.0, `nearly` at ≥ `spend_ceiling._WARNING_THRESHOLD` (0.80), the alert's number (Open question 8). A `nearly` or `used_up` state shows a notice card with **Change budget** → `/settings/spend-ceiling/`.
- **Cost per job:**
  - `cost_rollups.recent_job_costs(db, limit=20)` returns jobs with any operation other than `score` / `rescore`, newest last spend first, with `JobCost(job_id, total_usd, last_at)`.
  - One `jobs` query (`WHERE id IN (...)`) gives titles and fingerprints; titles go through `job_story.display_title`.
  - `cost_rollups.job_breakdowns(db, ids)` makes one `GROUP BY job_id, operation` query.
  - The web layer maps each operation to a group (`role_info` over `config/roles/*.md`, `podcast_tts` → interview, unknown → other) and to plain group words (string 63).
  - The typical sentence is `cost_rollups.typical_job_cost(db, since_utc=day_window_start_utc(90))`, the median per-job total over those jobs, or `None` (Open question 7).
- **Money format:** `format_cost` from `routes/settings_models`. Every figure is rounded by it; there are no raw floats.

### D8. Next steps money cards (Task 9; separable; Open question 9)
- `next_steps.money_steps(budget_state, credit)` adds up to two Also cards, after suggested rules and before the new-version card:
  - budget used up **or** nearly used;
  - then credit running low (`credit.state != "normal"`).
- The route reads `credit_remaining()` and `load_spend_ceiling()` before `read_snapshot`, then `spend_this_month` inside it. `build` gains `ceiling` and `credit` parameters.
- **No "$" in the card text.** `tests/test_web_next_steps_copy.py` already bans it.
- The poll digest includes the cards. The credit read is cached for 5 minutes, so a 10-second poll does not call out.
- The budget setup reminder ("Set a monthly budget") and these cards are exclusive: no ceiling versus a set ceiling.

### D9. Cost of a request
- **Learned:** score check (three queries; the route computes it once and passes it to `match_summary(check=…)`), feedback clusters (one), applied rules (one), emails (two counts), all inside the snapshot.
- **Spending:** five or six statements.
- **Guard:** both pages use the #1404 statement-count guard. The count is the same for 5 and 60 seeded jobs, rules, costs and emails.

## New user-visible strings

Approval is needed before Task 4.

**Sources:**
- **concept** = the concept C extract (wording kept);
- **shipped** = already in the code;
- **NEW** = written here.

The `{…}` placeholders are filled at render time. "{day}" is a word date ("Mar 10"); "{when}" is "today", "yesterday" or "N days ago".

| # | Where | String | Source |
|---|---|---|---|
| 1 | Learned `<title>` | "What findajob learned - findajob" | NEW |
| 2 | Learned h1 | "What findajob learned" | concept |
| 3 | Learned sub-line | "findajob's questions show up in Next steps. This page keeps the record." | concept (reworded, foreman 12-02) |
| 4 | card title | "Is the match working?" | concept |
| 5 | match basis | "Based on {n} applications with an answer." / "Based on 1 application with an answer." | concept (reworded) |
| 6 | verdict yes | "Yes. Your stronger matches have led to more interviews." | NEW (replaces the shipped "higher-scored") |
| 7 | verdict unclear | "No clear difference yet. Stronger matches haven't clearly led to more interviews than weaker ones." | NEW |
| 8 | verdict opposite | "Not so far. Your weaker matches have led to more interviews." | NEW |
| 9 | verdict not enough | "Not enough answers yet. This fills in as more of your applications get a reply, or go 30 days without one." | shipped (unchanged) |
| 10 | buttons | "Details", "See all", "Answer" | concept / NEW / #1404 |
| 11 | card title | "Why you passed" | concept |
| 12 | reason item | "{reason}: {n} jobs" / "{reason}: 1 job" (joined " · ") | NEW (the concept used "×{n}") |
| 13 | why-passed empty | "You haven't passed on any jobs yet." | NEW |
| 14 | card title | "Rules in use" | concept |
| 15 | rules line | "{n} rules hide jobs. Undo any of them." / "1 rule hides jobs. Undo it if you change your mind." | concept / NEW |
| 16 | rules empty | "No rules hide jobs yet. findajob suggests one when it spots a pattern in the jobs you pass on." | NEW |
| 17 | rule words | "Hides titles with “{words}”" / "Hides titles like “{example}”" / "A rule you edited" | NEW |
| 18 | rule date | "Added {day}" | NEW |
| 19 | undo trigger | "Undo" | NEW |
| 20 | undo sheet title and body | "Undo this rule?"; "Jobs it hid come back as they were. findajob won't suggest this rule again." | NEW |
| 21 | undo submit | "Undo rule" (the sheet's own "Close" is shipped) | NEW |
| 22 | undo notices | "Rule undone. Those jobs are back." / "That rule was already undone." | NEW |
| 23 | card title | "Companies found for you" | concept |
| 24 | companies line | "{n} companies, updated {when}." / "1 company, updated {when}." | concept |
| 25 | companies stale (appended) | " The weekly search for companies may have been skipped." | NEW |
| 26 | companies zero or never run | "No companies in the last search, updated {when}." / "findajob looks for companies once a week. The first list appears after that." | NEW |
| 27 | companies names (Open question 6) | "Including {A}, {B} and {C}." | NEW |
| 28 | card title | "Emails you confirmed" | concept |
| 29 | emails line | "{n} rejections recorded from your inbox this month." / "1 rejection …" / "No rejections recorded from your inbox this month." | concept / NEW |
| 30 | emails pending | "{n} more are waiting for your answer." / "1 more is waiting for your answer." | NEW |
| 31 | match page `<title>` and h1 | "Is the match working? - findajob"; "Is the match working?" | NEW |
| 32 | match page band row | "{Band}: {i} of {n} led to an interview, {o} to an offer." / "{Band}: not enough answers yet." Bands: "Weak or fair matches", "Good matches", "Strong matches", "Very strong matches" (Open question 3) | NEW |
| 32a | match page scope and waiting | the shipped `SCOPE_LINE` and "Still waiting to hear on {n} applications." | shipped |
| 33 | rules page `<title>`, h1 and sub-line | "Rules - findajob"; "Rules that hide jobs"; "findajob suggests a rule when it sees a pattern in the jobs you pass on. Nothing is hidden until you say yes." | NEW |
| 34 | rules section heads | "Suggested", "In use", "Jobs you passed on" | NEW |
| 35 | suggestion line | "Based on {n} jobs you passed on as “{reason}”, such as “{example}”." (the "such as" part is dropped with no example) | NEW |
| 36 | suggestion preview | "When findajob suggested it, it matched {k} jobs in your list." / "… 1 job …" / "… no jobs …"; danger addition " {d} of them are good or strong matches you haven't acted on." | NEW |
| 37 | Advanced | "Advanced"; label "The rule's pattern. Edit with care." | NEW / #1401 "Advanced" |
| 38 | suggestion buttons | "Hide them", "Skip" | #1404 concept |
| 39 | confirm fragment | "This would also hide {d} good or strong matches"; "You haven't acted on them yet:"; "They will leave your list. Hide them only if that's what you want."; buttons "Hide them anyway", "Cancel" | NEW |
| 39a | confirm fragment, one job | "This would also hide 1 good or strong match" (string 39's heading when {d} is 1) | NEW (foreman 2026-12-02) |
| 40 | pattern error | "findajob couldn't use that pattern. Check it under Advanced, or skip this rule." | NEW |
| 41 | suggested empty / in use empty | "No suggestions right now. findajob looks for new ones once a week." / "No rules hide jobs yet." | NEW |
| 42 | passed panel | "Grouped by reason. Nothing here hides a job on its own."; row "{reason}: {n} jobs, such as “{t1}”, “{t2}”" | NEW (replaces "Nothing here changes a score on its own.") |
| 43 | emails page `<title>`, h1 and sub-line | "Rejection emails - findajob"; "Is this a rejection?"; "findajob found these emails in your inbox. Say whether each one is a no. Nothing changes until you answer." | NEW / #1404 |
| 44 | emails count / empty | "{n} waiting." / "No emails waiting. findajob checks your inbox every 30 minutes." | NEW |
| 45 | email card | title "“{subject}”"; "From {company}, about {title}." / "findajob couldn't tell which job this is about."; disclosure "Show the email" | NEW |
| 46 | email buttons | "Yes, it's a rejection", "No", "Different job…" | #1404 concept |
| 47 | different-job sheet | "Which job is this about?"; label "Job"; option "{title} at {company}"; placeholder "Choose…"; submit "Record rejection"; none: "No jobs are waiting on a reply, so there is nothing to choose." | NEW |
| 48 | Spending `<title>`, h1 and sub-line | "Spending - findajob"; "Spending"; "What findajob's AI work has cost. Each figure is what your AI provider charged." | NEW |
| 49 | tile labels | "This week", "This month so far", "Likely this month", "Credit left" | AC |
| 50 | this week sub-line | "Since Sunday." | NEW |
| 51 | month sub-line | "Of your {B} monthly budget." / "No monthly budget." | NEW |
| 52 | likely figure and sub-line | "about {X}"; "If the last seven days' pace keeps up." | NEW |
| 53 | credit pill | "Running low." | NEW |
| 54 | credit unknown (no key, failure) | "Not available for your account right now." | NEW |
| 54a | credit, key has no limit | "No limit set on your AI key." | NEW (foreman 12-02) |
| 55 | budget notices | "Your monthly budget is used up. findajob has paused its AI work until next month, or until you raise the budget." / "Your monthly budget is nearly used." | shipped (`job_actions.py:68`) + NEW |
| 56 | budget buttons | "Change budget" / "Set a budget" | NEW |
| 57 | per-job heading | "Cost per job" | AC |
| 58 | typical | "Researching a job and writing its application usually costs about {X}." | NEW |
| 59 | per-job row | "{Title} at {Company}" and the figure; disclosure "What it paid for" | NEW |
| 60 | per-job note | "Checking each new job costs a little too. That is in the totals above, not in this list." | NEW |
| 61 | per-job cap | "The 20 most recent jobs." | NEW |
| 62 | per-job empty | "Nothing yet. Costs show here once findajob researches a job for you." | NEW |
| 63 | group words | "Checking the match", "Researching the company", "Writing the application", "Interview prep", "Other" | NEW |
| 64 | Next steps (Task 9) | "Your monthly budget is used up" + "findajob has paused its AI work until next month, or until you raise the budget." / "Your monthly budget is nearly used" + "New research may stop before the month ends." / "Your AI credit is running low" + "Add credit with your AI provider so findajob can keep working."; button "See spending" | concept (G02, G03) / NEW |

**Not shown anywhere new:**
- no score number, band digits, regex (outside Advanced), stage code, operation name, model name or provider brand;
- no sender address and no confidence word;
- no money on `/learned/` or `/next/`.

Money appears only on `/spending/`.

## File map

**Create**
- `src/findajob/web/learned.py`
- `src/findajob/web/spending.py`
- `src/findajob/web/routes/learned.py`
- `src/findajob/web/routes/spending.py`
- `src/findajob/web/templates/learned/`: `learned.html`, `_undo_sheet.html`, `score_check.html`, `rules.html`, `_rule_card.html`, `_rule_confirm.html` and `emails.html`
- `src/findajob/web/templates/spending/spending.html`
- `tests/test_learned.py`, `tests/test_spending.py`, `tests/test_cost_rollups_spending.py`, `tests/test_web_learned.py`, `tests/test_web_spending.py` and `tests/test_web_learned_spending_copy.py`

**Modify**
- `cost_rollups.py`: the four helpers.
- `web/return_to.py`: the `LEARNED` names.
- `routes/filter_proposals.py`: `revert` takes `next`; delegate to `learned.passed_reasons` and `rules_in_use`; new template names; the `ConfigError` sentence.
- `routes/score_check.py`: copy and template.
- `routes/rejections_review.py`: template only.
- `routes/__init__.py`: two mounts.
- `static/ui.css`: a `/* --- learned and spending (#1405) --- */` section, tokens only.
- Old templates: `hx-boost="false"` in `board/dashboard.html:7`, `board/_filter_proposals_widget.html:11`, `board/_rejections_widget.html:12` and `notifications/_row.html:62`.
- Task 9 only: `web/next_steps.py`, `routes/next_steps.py`.
- Tests named per task. Docs per Documentation Impact.

## Tasks

Each task runs test first, then code, then the focused run, then the commit.

**Writer review:** Task 5 touches a route that calls a writer (`revert_proposal`). It adds only an answer mapping after the gate's return; the gate itself is unchanged. Tasks 6–8 change templates and copy around writer routes, not their calls. No task adds a transition, a lock or a gate.

**Review tier:** one Opus review per task, and one Opus whole-branch review.

### Task 1. Cost helpers in `cost_rollups`
**Files:** `src/findajob/cost_rollups.py`; create `tests/test_cost_rollups_spending.py`.

**Steps**
- [ ] **Tests first** (in-memory DB with the `cost_log` DDL from `migrations/0001_initial.sql`; tz-aware `now`).
  - **`likely_this_month`:**
    - with spend only today, it equals month-so-far + (today's spend ÷ 7) × days left;
    - with no spend in 7 days, it equals month so far;
    - it is never below `spend_this_month`;
    - month boundaries in `America/Los_Angeles` follow `_month_anchors_utc`;
    - NULL `cost_usd` is ignored.
  - **`recent_job_costs(limit=)`:** a job with only `score` rows is absent; a job with `score` + `resume_tailor` is present with the full total; the order is newest `logged_at` first, ties by `job_id`; the limit holds; a `job_id IS NULL` row is ignored.
  - **`job_breakdowns(conn, ids)`:** one dict keyed by job id, each value an `OpRow` list (operation, total, number of calls); empty ids give `{}`. Use `set_trace_callback` to assert exactly one statement for 10 ids.
  - **`typical_job_cost(since_utc=)`:** the median of qualifying job totals; `None` with none.
- [ ] **Implement.** Pure SQL plus Python, with no env read, as the module docstring requires. Share a private `_last_7_days_total(conn, now)`.
- [ ] **Delete `per_job_cost`** (`cost_rollups.py:38-53`) and its two tests (`tests/test_cost_rollups.py:49-67`). `per_job_breakdown` stays: `routes/materials.py:577` calls it. Task 11 drops the name from `file-map.md:46` and `models-and-paths.md:162`.

**Verification:** `uv run pytest tests/test_cost_rollups_spending.py tests/test_cost_rollups.py -q -rf`

**Commit:** `feat(cost): month-likely, recent per-job and typical per-job helpers in cost_rollups (#1405)`

### Task 2. `web/spending.py` view model
**Files:** create `src/findajob/web/spending.py` and `tests/test_spending.py`; modify `src/findajob/openrouter_credits.py` and extend `tests/test_openrouter_credits.py` (or that module's existing test file).

**Steps**
- [ ] **Tests first:**
  - `budget_state(5.0, None) == "none"`; at 0.79×, 0.80× and 1.0× the results are `ok`, `nearly` and `used_up` (threshold imported from `spend_ceiling`, not retyped).
  - `operation_groups(config_dir)` maps `score` and `rescore` to `scoring`, `resume_tailor` to `application`, `podcast_tts` to `interview` and an unknown name to `other` (a `tmp_path` roles dir with frontmatter).
  - `build(db, now=, tz=, ceiling=, credit=, groups=)` returns `Spending` with the four tiles, `budget_state`, the per-job rows (title through `display_title`, `job_page_url(fp)`, group lines summed per group in the fixed order of string 63) and `typical`. A cost row whose job is gone is skipped.
  - The money text comes from `format_cost`; no raw float appears.
  - `credit_lookup()`: a valid body with `limit_remaining: null` → `no_limit`; a number → `ok` with `CreditInfo`; no key, an HTTP error or a bad body → `unknown`. `credit_remaining()` returns `info` for `ok` and `None` otherwise (existing tests unchanged). One cached call serves both functions.
- [ ] **Implement.** No route imports except `settings_models.format_cost`.

**Verification:** `uv run pytest tests/test_spending.py -q -rf`

**Commit:** `feat(web): Spending figures, budget state and per-job groups (#1405)`

### Task 3. `web/learned.py` rules
**Files:** create `src/findajob/web/learned.py` and `tests/test_learned.py`.

**Steps**
- [ ] **Tests first** (`make_base` + `seed_job`).
  - **`match_summary`:** for each verdict (built by seeding decided jobs, or by patching `score_check`), it gives the plain sentence and `jobs`; no "score" appears in any string.
  - **`passed_reasons`:** two "Skills Mismatch" rejections with the same title count once; housekeeping reasons and synthetic jobs are excluded; the order is most first; it equals `routes/filter_proposals._path_a`'s old output for the same seed (the contract).
  - **`rules_in_use`:** 25 applied rows → 25 items (no cap); `pending` and `reverted` rows are absent; the order is newest `decided_at` first.
  - **`rule_words`:** `\bfleet\s+readiness\b` → "Hides titles with “fleet readiness”"; `\bc\+\+\s+lead\b` → “c++ lead”; an edited pattern `(a|b)` with sample ["Office Manager"] → "Hides titles like “Office Manager”"; with no sample → "A rule you edited"; the output never contains `\b`.
  - **`companies`:** `tmp_path` JSON fixtures for missing, zero, stale (12 days) and fresh, with `today` injected; `days_ago` wording.
  - **`emails_confirmed`:** `confirmed` and `reassigned` this local month count; last month, `dismissed` and `pending` do not. With `TZ=America/Los_Angeles`, a row at 2026-12-01 03:00 UTC (still November locally) is excluded. Pending count is returned separately.
  - **`NOTICES`:** two codes; an unknown code gives "".
- [ ] **Implement.** Move `_path_a`'s body to `passed_reasons(db, sample=6)`. The route keeps a one-line delegate in Task 7.

**Verification:** `uv run pytest tests/test_learned.py tests/test_routes_filter_proposals.py -q -rf`

**Commit:** `feat(web): Learned rules: match verdict, reasons, rules in use in plain words, companies, confirmed emails (#1405)`

### Task 4. `GET /spending/` (needs the strings ruling)
**Files:** create `routes/spending.py` and `templates/spending/spending.html`; modify `routes/__init__.py` and `static/ui.css`; create `tests/test_web_spending.py`.

**Steps**
- [ ] **Tests first** (`client_for`, `assert_plain`, `credit_remaining` patched):
  - **Page:** 200, h1 "Spending", the four tile labels.
  - **Budget variants:**
    - with a ceiling file (patch `config_loader._SPEND_CEILING_PATH`), "Of your $50.00 monthly budget." and `href="/settings/spend-ceiling/"`;
    - without a ceiling, "No monthly budget.";
    - at 85%, the nearly-used notice;
    - at 100%, the used-up notice.
  - **Credit:** `None` → string 54; amber → "Running low.".
  - **Per job:** seeded costs for Lakeside Supply show the row linked to `/jobs/<fp>/`; a score-only job is absent; with no costs, string 62.
  - **No network:** `credit_remaining` is called once, outside the snapshot (patch `read_snapshot` to record order).
  - **Classification:** no unsafe route under `/spending`.
  - **Guard:** without onboarding → 307 to `/onboarding/`.
  - **Unlinked:** `'href="/spending/' not in` the HTML of `/`, `/board/dashboard`, `/next/`, `/jobs/` and `/learned/`.
  - **Statement count:** the same for 5 and 60 seeded cost jobs.
- [ ] **Route, template and CSS.** `card` tiles in a grid (two columns, one at 760 px or less), tokens only, no inline styles.

**Verification:** `uv run pytest tests/test_web_spending.py tests/test_spending.py tests/test_web_htmx_guard.py tests/test_web_ui_shell.py -q -rf`

**Commit:** `feat(web): Spending page at /spending/: this week, this month, likely this month, credit left, cost per job (unlinked) (#1405)`

### Task 5. `GET /learned/` and Undo through the existing revert route
**Files:** create `routes/learned.py`, `templates/learned/learned.html` and `_undo_sheet.html`; modify `web/return_to.py`, `routes/filter_proposals.py` (`revert` only), `routes/__init__.py` and `static/ui.css`; create `tests/test_web_learned.py`.

**Steps**
- [ ] **Tests first:**
  - **Page:** 200, `assert_plain`, the five card titles, `href="/board/score-check/"`. A Geography/Skills Mismatch seed shows "Skills Mismatch: 2 jobs" and not the titles.
  - **Rules card:**
    - one applied rule `\bfleet\s+readiness\b` shows "Hides titles with “fleet readiness”" and a form `action="/board/filter-proposals/{id}/revert"` with hidden `next=learned`, but not the pattern;
    - none → string 16.
  - **Undo:**
    - posting with `next=learned` and no HX → 303 `/learned/?done=rule_undone`, the status is `reverted`, and `config_changes` has `auto_tuner_revert`;
    - posting again → 303 `?action_error=rule_gone`;
    - `next=https://example.org` → 303 `/board/filter-proposals/` (unchanged);
    - with `HX-Request` → empty 200 (unchanged).
  - **Notices:** `/learned/?done=rule_undone` shows string 22; `?done=<script>` shows nothing and `<script>` is absent.
  - **Emails card:** pending > 0 → "Answer" `href="/board/rejections-review/"`.
  - **No money:** "$" and "¢" are absent.
  - **Classification:** no unsafe route under `/learned`. `tests/test_web_htmx_guard.py` and `tests/test_web_cross_site.py` pass unchanged.
  - **Unlinked:** `'href="/learned/' not in` `/`, `/board/dashboard`, `/next/`, `/jobs/`, `/board/score-check/`, `/board/filter-proposals/` or `/board/rejections-review/`.
  - **Guard:** without onboarding → 307. **Statement count:** stable.
- [ ] **Implement** D3, D5 and D2.

**Verification:** `uv run pytest tests/test_web_learned.py tests/test_learned.py tests/test_routes_filter_proposals.py tests/test_web_htmx_guard.py tests/test_web_cross_site.py -q -rf`

**Commit:** `feat(web): Learned page at /learned/ with undo through the existing rule revert (unlinked) (#1405)`

### Task 6. Restyle `/board/score-check/` in place
**Files:** `routes/score_check.py`; create `templates/learned/score_check.html`; `templates/board/dashboard.html:7` (`hx-boost="false"`); update **named** assertions in `tests/test_routes_score_check.py` (`:169-174`, `:181-182`, `:204`, `:220`, `:282-284`; `:248-249` keep the dashboard link and its old text).

**Steps**
- [ ] **Tests first:**
  - the page extends `ui/base.html` (no Tailwind `<script>`) and passes `assert_plain`;
  - each verdict sentence equals `learned`'s;
  - the band rows use string 32 under `<details>`, with no digit band label;
  - the old template file still exists on disk.
- [ ] **Implement.** Import the verdict map from `learned`.

**Verification:** `uv run pytest tests/test_routes_score_check.py tests/test_learned.py -q -rf`

**Commit:** `feat(web): restyle the score check as "Is the match working?" in the new shell (#1405)`

### Task 7. Restyle `/board/filter-proposals/` in place
**Files:**
- `routes/filter_proposals.py`: template names, `ConfigError` sentence, delegates to `learned.passed_reasons` / `rules_in_use`;
- create `learned/rules.html`, `_rule_card.html` and `_rule_confirm.html`;
- `board/_filter_proposals_widget.html:11`;
- named assertions in `tests/test_routes_filter_proposals.py`: `:59-61` → "Jobs you passed on" and the string 42 line; `:95` → "Hide them anyway"; `:136` → "In use" and "Undo"; `:153-154` → the raw `<img` absent, string 40 present, and `&lt;img` absent because the error no longer echoes.

**Steps**
- [ ] **Tests first:**
  - HTMX ids and targets unchanged (`id="proposal-{id}"`, `hx-post` apply and skip);
  - the pattern only inside the Advanced `<details>` textarea;
  - the confirm fragment lists titles without a score;
  - `assert_plain` on the page and both fragments;
  - the in-use list is not capped at 20;
  - the old templates still exist.
- [ ] **Implement** D6.

**Verification:** `uv run pytest tests/test_routes_filter_proposals.py tests/test_filter_proposals_apply.py tests/test_board_filter_proposals_widget.py tests/test_learned.py -q -rf`

**Commit:** `feat(web): restyle suggested rules in the new shell, with plain rule words and the pattern under Advanced (#1405)`

### Task 8. Restyle `/board/rejections-review/` in place
**Files:** `routes/rejections_review.py` (template name only); create `learned/emails.html`; `board/_rejections_widget.html:12`; `notifications/_row.html:62`; named assertions in `tests/test_routes_rejections_review.py` (`:107-108` → string 43 h1 and "1 waiting."; `:119` → string 44; `:167` → string 47 none; `:144-155` keep the `<select name="job_id">` contract).

**Steps**
- [ ] **Tests first:**
  - HTMX targets `#suggestion-{id}` unchanged;
  - no sender, no "high"/"low", no `not_selected`, no `(applied)`;
  - `assert_plain`;
  - confirm and dismiss behaviour unchanged;
  - the old template still exists.

**Verification:** `uv run pytest tests/test_routes_rejections_review.py tests/test_web_notifications*.py -q -rf`

**Commit:** `feat(web): restyle the rejection-email review in the new shell (#1405)`

### Task 9 (separable). Budget and credit cards on Next steps
**Files:** `web/next_steps.py` (`money_steps`, `build` parameters, Also order at `:743`), `routes/next_steps.py` (`_home`), `tests/test_next_steps.py`, `tests/test_web_next_steps.py`, `tests/test_web_next_steps_copy.py` (add the states).

**Steps**
- [ ] **Tests first:**
  - 85% → nearly-used card with `href="/spending/"`;
  - 100% → used-up card only;
  - credit amber → credit card;
  - no ceiling → none of these, while the budget setup reminder still shows;
  - Also order: rules, money, update, setup;
  - no "$" or "¢";
  - the digest changes when the state changes;
  - credit is read once, outside the snapshot.

**Verification:** `uv run pytest tests/test_next_steps.py tests/test_web_next_steps.py tests/test_web_next_steps_copy.py -q -rf`

**Commit:** `feat(web): Next steps tells you when the budget or credit is running out (#1405)`

### Task 10. Copy pin across every state
**Files:** create `tests/test_web_learned_spending_copy.py`.

**Steps**
- [ ] Render each Learned card variant, each Spending budget and credit variant, empty states, and each restyled page and fragment.
- [ ] Each passes `assert_plain` and has its expected table strings, with a negative assert per state.
- [ ] No pattern escape (`\b`), operation name (`resume_tailor`), model id, sender address or "OpenRouter" appears.

**Verification:** `uv run pytest tests/test_web_learned_spending_copy.py -q -rf`

**Commit:** `test(web): pin plain copy on Learned, Spending and the restyled review pages (#1405)`

### Task 11. Documentation
**Files:** see Documentation Impact.

**Verification:** `uv run pytest tests/test_web_docs.py -q -rf`

**Commit:** `docs: Learned and Spending pages, restyled review pages, cost surfaces list (#1405)`

## Documentation Impact
- **`docs/architecture/web-frontend.md`:**
  - **New subsection "Learned and Spending (#1405)"** under Redesign shell, covering:
    - routes, guard and unlinked status;
    - the card table (D3) and `rule_words` (D4);
    - Undo via `next=learned` (D5);
    - the Spending tiles, budget state and threshold, credit fail-open, per-job groups (D7);
    - the snapshot rule (D2).
  - **Rewrite the score-check paragraph (`:219`)** for the restyle, with its new copy and Details rows.
  - **Add the restyle notes** for filter proposals and rejections review: in place, old templates kept, `hx-boost="false"` links.
  - **Next steps (`:141-170`):** with Task 9, the money cards and the Also order.
- **`docs/architecture/file-map.md`:** add the new modules, routes, templates and tests; amend `:46` (`cost_rollups` helpers and actual consumers) and the lines for `routes/filter_proposals.py`, `score_check.py` and `rejections_review.py`.
- **`AGENTS.md` § Cost Tracking Is Native:** the surfaces list becomes the nav spend chip, burn-rate widget, Applied cost cell, Materials breakdown and the Spending page. Drop "notify-stats projection" (drift 1).
- **`docs/architecture/models-and-paths.md:162`:** the same list and the new helper names.
- **`CHANGELOG.md` [Unreleased] → `### Changed`:** one entry. The suggested-rules, rejection-email and match-check pages have a new look and plain wording; a rule's pattern now sits under Advanced; the in-use list shows every rule. No operator step, no migration. Unlike #1404, the restyled pages are reachable today, so the change is user-visible. Learned and Spending themselves are announced at #1406.
- **`docs/architecture/board-lifecycle.md`:** none; there is no transition.
- **README, `docs/getting-started/*`, `config-reference.md`:** none; no env var or config key.
- **Specs:** none exist for #1395 stage 2.
- **Docstrings:** the modules `learned`, `spending`, `routes/learned` and `routes/spending`; the new `cost_rollups` functions; `return_to`'s module docstring (the `learned` name); the `revert` route docstring.
- **Issue hygiene (for the operator; this plan posts nothing):**
  - #1406 "Before switch-over": repoint `ui/base.html` Learned, add Spending to Setup, add undo for the user's own rules (Open question 5), and move rejection confirm to a `request_*` gate (drift 4).
  - #1404 follow-up: use `rule_words` on the Next steps rule card (Open question 13).

## Verification gate
- `uv run ruff check src/ scripts/ tests/`, `uv run ruff format --check src/ scripts/ tests/` and `uv run mypy src/findajob/` are clean.
- Every task's focused run passes.
- **One full-suite run** after Task 11, in a slot the foreman grants.
- **Manual check on a local seeded app:**
  - "This month so far" equals the old nav chip;
  - "Likely this month" is not below it;
  - the budget notice at 80% and 100%;
  - credit shown, and hidden with no key;
  - Undo on `/learned/` brings the rule's jobs back and lands with the notice;
  - every restyled page posts and swaps as before, from the old dashboard links (no stale stylesheet: the `hx-boost` check).
- **Screenshots** at 1280 px and 390 px: Learned (full and empty), Spending (budget set, none, used up), and the three restyled pages.
- **Diff checks:** `git diff origin/main -- src/findajob/web/templates/ui/base.html src/findajob/web/templates/base.html src/findajob/web/templates/_nav.html src/findajob/web/templates/_nav_credits.html src/findajob/web/routes/landing.py tests/test_web_htmx_guard.py src/findajob/filter_proposals.py src/findajob/actions.py` is empty.
- **Old templates still present:** `git diff --diff-filter=D origin/main` is empty.

## Self-review checklist

| Acceptance criterion | Tasks |
|---|---|
| Learned: is the match working | 3, 5, 6 |
| Learned: why you passed | 3, 5, 7 |
| Learned: rules in use, with undo through the existing gate | 3, 5, 7 |
| Learned: companies found | 3, 5 |
| Learned: emails confirmed | 3, 5 |
| The existing review pages restyled | 6, 7, 8 |
| Spending: this week, this month so far, likely this month, cost per job, credit left | 1, 2, 4 |
| Old pages keep working; new pages unlinked | 4, 5, 6–8, gate |
| #1404 deferral (budget and credit steps) | 9 |

- **Placeholder scan:** none. Every string is in the table.
- **Cross-task names:**
  - `likely_this_month`, `recent_job_costs`, `job_breakdowns`, `typical_job_cost` (Task 1 → 2);
  - `spending.build`, `budget_state`, `operation_groups` (Task 2 → 4 and 9);
  - `learned.match_summary`, `passed_reasons`, `rules_in_use`, `rule_words`, `NOTICES` (Task 3 → 5–7);
  - `return_to.wants_learned` (Task 5).

## Open questions (each with a recommendation)
1. **"Likely this month."** No existing figure fits. `projected_monthly` is a rolling 30-day rate, unrelated to month to date. **Recommend: the new `cost_rollups.likely_this_month`** = so far + 7-day daily rate × days left. It is a calendar-month figure comparable with the monthly budget, and the math stays in `cost_rollups`. Alternative: reuse `projected_monthly` worded "At this pace, about {X} a month." Known weakness: on a new install, a rate over fewer than 7 days of history reads low.
2. **How to restyle the review pages.** **Recommend: in place** (same URLs, routes and HTMX contracts; new template files; old files kept for rollback; `hx-boost="false"` on old links). Notification links and Next steps' links keep working with no redirect, and no POST route changes. Alternative: new `/learned/*` URLs that #1406 redirects to, with duplicated GETs. If the PR is too large, split Tasks 6–8 into a follow-up PR.
3. **Band rows on the match page.** The bands (≤6, 7, 8, 9–10) do not match the `match_mark` words. **Recommend: keep the four bands with "Weak or fair matches", "Good matches", "Strong matches", "Very strong matches".** Re-banding would change the verdict math shared with #1331.
4. **"Emails you confirmed": count `reassigned` too?** **Recommend: yes.** Both recorded a rejection from the inbox.
5. **Rules the user added themselves** (Hide jobs like this…, Exclude). There is no revert gate. **Recommend: leave them off the card in this PR, and add undo for them to #1406's list** as a gate-first change. Adding a route here would copy gate logic.
6. **Companies card detail.** **Recommend: show "Including {first 3–5 names}." and no link.** The only existing view is the raw `/config/` file editor, an old page showing markdown.
7. **Cost per job: list, average, or both?** **Recommend: both.** A list of the 20 most recent researched jobs with group breakdowns, plus one "usually costs about" median over 90 days. Scoring-only jobs are left out, with a note.
8. **Which "nearly used" threshold?** The chip says 90% and the ntfy alert 80%. **Recommend: 80% (`spend_ceiling._WARNING_THRESHOLD`)** for both Spending and Next steps, so the page agrees with the phone alert. The old chip retires at #1406.
9. **Budget and low-credit cards on Next steps (deferred by #1404).** **Recommend: include as Task 9, last and separable.** It is small, the copy carries no money, and it links to Spending. Drop it to #1406 if the review load is high.
10. **Spending URL.** **Recommend: `/spending/`** (top level, like `/next/` and `/learned/`). `/settings/*` pages share the old settings sub-nav and layout. #1406 places it in the Setup menu.
11. **Repoint "Learned" in `ui/base.html` now?** **Recommend: no; leave it to #1406**, as #1404 left "Next steps" → `/`. Repointing would also link `/learned/` from the restyled pages, which the old dashboard reaches.
12. **Credit when unknown** (no key, a failure, or a key with no limit, all `None`). **Recommend: show the tile with "Not available for your account right now."** rather than hiding it, so the five AC figures are always present.
13. **Plain rule words on Next steps' rule card** (#1404 Q16). **Recommend: a one-line follow-up after this merges**, to keep #1404's pinned copy untouched here.
14. **Uncapped in-use list** on the restyled rules page (today `LIMIT 20`). **Recommend: uncap**, so the count on Learned equals the list. Applied rules are few.

## Risks
- **Boosted navigation.** An old link to a restyled page without `hx-boost="false"` keeps the old head, and the page renders unstyled. Task 6–8 tests assert the attribute. The manual gate clicks each link.
- **Unlinked rule leak.** The restyled pages are reachable today, so any link from them to `/learned/` or `/spending/` exposes the new pages early. Pinned by tests in Tasks 4 and 5.
- **Undo is irreversible.** A reverted rule is never proposed again. The sheet says so (string 20) and needs a second click.
- **Credit HTTP inside a request.** The 5 s timeout and 5-minute cache, `None` included, bound it. It is called outside `read_snapshot` so the database view is never held across the network call.
- **Statement creep.** The per-job breakdown must stay one grouped query (Task 1 trace test, Task 4 guard).
- **Copy churn in pinned tests.** Only the assertions named in Tasks 6–8 change. Anything else failing means a contract broke.
- **`cost_log` has no `logged_at` index.** Month and week scans are as costly as the nav chip's today. There is no new index and no migration.

### Critical Files for Implementation
- /home/brockamer/Code/findajob-1405/src/findajob/cost_rollups.py
- /home/brockamer/Code/findajob-1405/src/findajob/filter_proposals.py
- /home/brockamer/Code/findajob-1405/src/findajob/web/routes/filter_proposals.py
- /home/brockamer/Code/findajob-1405/src/findajob/web/next_steps.py
- /home/brockamer/Code/findajob-1405/src/findajob/web/templates/ui/_components.html
