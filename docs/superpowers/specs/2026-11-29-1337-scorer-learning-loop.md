# Scorer learning loop: reject reasons and outcomes feed scoring (#1337)

**Issue:** #1337 (design, and build the reject-reason part, in shadow). **Milestone:** M2 Measured Loop (Decision 40).
**Builds on this design:** #1338 (outcomes feed scoring), #1339 (calibration report), #1331 (before/after eval on made-up data).
**Labels:** PR 1 has none. PR 2 carries `migration-required` (additive schema, one new config key, one new env var).

## 1. Problem and current state

The operator's reject reasons reach the scorer only as a prompt hint. No code acts on them, nothing records whether they changed a score, and nothing measures the effect.

### 1.1 The prompt hint today

- **History is read in one query.** `scoring._feedback_clusters` reads `feedback_log` joined to `jobs`. It drops three housekeeping reasons and synthetic jobs (`src/findajob/scoring.py:89-96`) and returns `{reason: [titles]}`.
- **The block swallows errors.** `scoring._build_feedback_block` opens the global `DB_PATH` and returns `""` on any error, without a message (`src/findajob/scoring.py:107-113`). It lists each reason with up to six titles (`:118-124`) and tells the LLM: "If this job closely matches rejected patterns above, reduce your score by 2-3 points" (`:126-128`).
- **The block sits in the cached prefix of every LLM scoring call** (`src/findajob/scoring.py:196`). `score_job` takes it as a pre-built string (`:154`).
- **It is built once per triage run.** The orchestrator builds it (`src/findajob/triage/orchestrator.py:160`) and passes it to every worker (`:534`) and to the null-score retry (`:619`). It is also added to the `log_call` input text (`:594`).
- **`scripts/rescore_all.py` builds it at import** (`scripts/rescore_all.py:35`) and passes it positionally (`:129-131`).

### 1.2 Score writers

- **Three writers disagree.** The orchestrator (`src/findajob/triage/orchestrator.py:552-580`) and `rescore_all` (`scripts/rescore_all.py:142-170`) write `scored_by`, `company_tier` and `status`. The null-score retry's UPDATE writes none of the three (`src/findajob/triage/null_score_retry.py:63-75`).
- **`rescore_all` selects rows by stage only** (`scripts/rescore_all.py:59-76`). It overwrites a score the operator set.
- **`scripts/backfill_scored_by.py` rewrites `scored_by` on every row** (`scripts/backfill_scored_by.py:30-32`).
- **Operator-set scores leave `scored_by` alone:**

  | Path | Score it sets | Line |
  |---|---|---|
  | `promote_to_scored` | 7 | `src/findajob/actions.py:565` |
  | `un_reject_job` | 8 | `src/findajob/actions.py:615` |
  | `reactivate_from_ingest` | 8 | `src/findajob/actions.py:1056` |
  | `refresh_active_job` | 8, when it raises the score | `src/findajob/actions.py:1107-1108` |

- **Jobs the operator acted on return to `scored` with `scored_by='llm'` intact:**
  - un-waitlist (`src/findajob/actions.py:345`);
  - the prep-failure reset (`:402-403`);
  - the stale-briefing reset (`:482`).
- **`jobs.stage_updated` does not date stage entry.** `handle_rejection` (`src/findajob/actions.py:115`), `un_reject_job` (`:615`) and `un_interview_job` (`:817`) do not write it. It can be NULL (`src/findajob/web/routes/materials.py:307` reads it through `COALESCE`). `rescore_all` rewrites it with no stage change (`scripts/rescore_all.py:149`).

### 1.3 Who writes `feedback_log`

- **Only an operator reject writes it.** `handle_rejection` inserts the row (`src/findajob/actions.py:122-127`). `handle_not_selected` does not (`:189`), and neither do waitlist, withdraw or fallback. Un-reject deletes the row (`:621`).
- **The write-side synthetic guard does nothing on the web path.**
  - `handle_rejection` checks `is_synthetic_job(job)` on the row its caller passes (`src/findajob/actions.py:122`).
  - Both callers select that row without `synthetic` (`src/findajob/web/routes/board_actions.py:1231-1237`, `src/findajob/web/routes/materials.py:1149-1153`).
  - On a `sqlite3.Row`, the missing key raises `IndexError`, and `is_synthetic_job` turns that into `False` (`src/findajob/classification.py:116-119`).
  - The scorer prompt is still protected, by the read filter (`src/findajob/scoring.py:94`).
  - `analyze_feedback.analyze` is not: it reads `feedback_log` with no synthetic filter (`src/findajob/analyze_feedback.py:76-83`, `:95-101`).
- **A changed reject reason leaves `feedback_log` stale.** `change_reject_reason` updates `jobs.reject_reason` and writes an audit row, but never touches `feedback_log` (`src/findajob/web/routes/board_actions.py:1190`, `:1209-1213`). The transition is written inline in the route, not as a `findajob.actions` helper.

### 1.4 Reasons, thresholds and outcomes

- **Reject reasons are labels the operator defines** in `config/reject_reasons.yaml`. The field-agnostic defaults are at `src/findajob/config_loader.py:37-48`.
  - The only per-reason metadata is the `title_signal` subset (`:49`), edited on the settings page (`src/findajob/web/routes/settings_reject_reasons.py:25-26`, `:59-63`).
  - `save_reject_reasons` rewrites the whole file from those two keys (`src/findajob/config_loader.py:623`).
- **Filter proposals mine rejections:**
  - false positives at `feedback_log.relevance_score >= 8` (`src/findajob/analyze_feedback.py:95-101`);
  - an applied-title veto (`:243-248`);
  - a danger check in Python at `relevance_score >= 7` (`src/findajob/filter_proposals.py:56`, `:162`);
  - a guard that skips a regex matching the profile's target-role section (`findajob.profile.target_role_text`, `src/findajob/profile.py:56`).
- **Score thresholds.** The dashboard hides scores below 7 by default (`src/findajob/web/routes/board.py:114`, `:134-146`). The apply reminder and daily stats count `relevance_score >= 7` (`src/findajob/notifications/apply_reminder.py:37`, `src/findajob/notifications/daily_stats.py:16`).
- **Score rendering.** The four score columns share one renderer, `Kind.SCORE` (`src/findajob/web/filters/registry.py:65-68`). `docs/architecture.md:279` describes `scored_by` as model provenance.
- **Recorded outcomes are never read for scoring.**
  - Interview and offer are plain stage transitions (`src/findajob/web/routes/board_actions.py:385-401`, `:856`, `:879`).
  - An employer rejection is `stage='not_selected'` (`src/findajob/actions.py:208-211`).
  - Nothing writes `response_received`.
- **Migrations.** `apply_pending` runs every numbered file above the stored version (`src/findajob/db/migrate.py:386`, `if version <= current: continue`). An older image has no file for a newer migration, so it applies nothing and starts. No downgrade guard exists.

## 2. Signals

| Signal | Source of truth | Reliability and volume for one search | Built in |
|---|---|---|---|
| Operator reject with a reason | `feedback_log` (`job_id`, title, company, score at reject, reason, naive-UTC `created_at` `YYYY-MM-DD HH:MM:SS`), INNER JOINed to `jobs`. The reason comes from `jobs.reject_reason` while the job is still `rejected`. | High: an explicit choice. Tens to low hundreds of rows. Most fall on titles at or above the dashboard floor, which means the candidate's own target titles. | #1337 (shadow) |
| Operator advance (prep flagged, or applied) | An `audit_log` stage row into `prep_in_progress`, `briefing_ready`, `materials_drafted`, `applied`, `interview` or `offer`, at any time. It is dated by the first such row, falling back to `jobs.created_at`. | High: an explicit choice. Tens of rows. It survives a reset to `scored` (§1.2). | #1337, as counter-evidence |
| Interview | `jobs.stage='interview'`, or an `audit_log` row into `interview` that a later `un_interview_job` row (`src/findajob/actions.py:821`) has not cancelled | High when recorded. None to low tens of rows. | #1338 |
| Offer | `jobs.stage='offer'`, or an `audit_log` row into `offer` | High, very sparse: 0 to 3 rows. | #1338 |
| Employer rejection | `jobs.stage='not_selected'`. The prior stage is in `audit_log`. `changed_by='gmail_rejection_detector'` marks operator-confirmed detector hits (`src/findajob/actions.py:236`). | Medium. Before any interview it says little about fit. Tens of rows. | #1338 |

Every read of every signal excludes `jobs.synthetic=1` and dupes. Outcomes are too sparse for per-feature weights or a fitted model. The mechanism therefore works per job, by nearest neighbours, with fixed priors (§3).

## 3. Mechanism

### 3.1 Options compared

| Option | How a reason reaches the score | For | Against |
|---|---|---|---|
| A. Prompt hint (today) | The LLM reads every reason and decides on "similar" itself. | Matches by meaning. Already live. | Not auditable per job. Its effect cannot be told apart from model noise. It relies on a prompt instruction alone. |
| B. Structured features in the prompt | Code adds per-job counts, and the LLM folds them in. | More specific than A. | Still decided by the LLM, and not reproducible. |
| C. Similar past jobs retrieved into the prompt | Code puts the k nearest rejected jobs in the per-job tail. | Relevant examples. | Same faults as B, plus more tokens on every call. |
| D. Deterministic adjustment in code | Code finds similar past jobs, weighs the evidence, and computes a bounded, signed change. | Reproducible and auditable. Its effect can be replayed without an LLM call. Outcomes (#1338) fit in as more signed evidence. | Similarity is lexical. A wrong change is silent unless shown. |

### 3.2 Recommendation: D, built in shadow

- **The prompt hint (A) stays exactly as it is.** `_build_feedback_block` and its wording are not changed.
- **D is built alongside it, in shadow.** For each eligible job, code computes the score it *would* give (`would_score`) and records it with the evidence.
- **Shadow never changes `relevance_score`, and never changes `interview_likelihood`.**
- **Switching it on is a later issue** (§7.3), decided from #1331's numbers and an operator call. Switch-on means changing scores, and possibly dropping the hint.

What this means for measurement:

- **The stored LLM score is not history-free.** It was produced with the hint in the prompt. An in-instance shadow delta therefore sits on top of a score the hint may already have lowered. In-instance shadow figures are for the operator to inspect, not to measure.
- **The measurement is #1331's, on made-up data, in three arms** (§5.2). Arm 1 runs the scorer with an empty block. Arm 2 runs it with the block built from the scripted history. Arm 3 replays the shadow computation over arm 1's base scores.
- **That is two LLM passes.** Arm 3 makes no LLM call.
- **The seam already exists.** `score_job(..., feedback_block=...)` takes the block as an explicit string. PR 1 splits the formatting out of `_build_feedback_block` into a pure `format_feedback_block(clusters)`, so the harness builds arm 2's block from records without touching a database.

### 3.3 Reason scope

Reason labels belong to the operator, so code never maps a label to a weight. Each reason instead carries a **scope**: which part of a new job the reason is evidence about. The scopes are structural and the same in every field:

| Scope | Meaning | Feature compared |
|---|---|---|
| `role` | The work itself was wrong for the candidate. | Title similarity (§3.4) |
| `company` | The employer was wrong for the candidate. | Normalised company equality |
| `none` | Housekeeping, or a cause the loop cannot predict from the posting. | Not used |

- **New optional config key:** `scorer_scope:` in `config/reject_reasons.yaml`, mapping each label to a scope.
- **Defaults for the shipped labels** (`src/findajob/config_loader.py:37-48`):

  | Labels | Scope |
  |---|---|
  | `Not relevant`, `Skills Mismatch`, `Low Fit Score` | `role` |
  | `Company Not a Fit` | `company` |
  | `Geography`, `Compensation`, `Company passed`, `Stale/Closed`, `Already Applied`, `Other` | `none` |

- **Any other label defaults to `none`.** The shadow loop ignores a reason until the operator gives it a scope.
- **Settings page:** `/settings/reject-reasons/` asks, for each reason, what the user was saying no to (§3.8), next to the title-signal checkbox. An unanswered reason carries a one-line prompt to answer it.
- **Level reasons.** A reason about level (for example a custom "Too Senior") should be `none`. Title similarity cannot tell a level apart (§3.4).
- **The hint is unaffected.** Scopes apply only to the shadow loop. The hint keeps its own housekeeping exclusion (`src/findajob/scoring.py:93`).

### 3.4 Similarity (domain-neutral)

**Tokens.** A title is case-folded and split into Unicode word tokens (`\w+`), so non-English titles keep their letters. Pure-digit tokens are dropped, and so are the English function words in `analyze_feedback._STOPWORDS`. No field or seniority vocabulary is listed.

**IDF weights:** `idf(t) = ln((N + 1) / (df(t) + 1)) + 1`. The corpus is every non-synthetic, non-dupe job title in the instance (or in the harness). Its size `N` is recorded in the evidence.

**Neighbours.** Two titles are neighbours only when all of these hold:

1. Every token of the title with fewer tokens appears in the other. This is containment. It is a stricter form of the head-token rule, which only requires the shorter title's highest-IDF token to appear in the other.
2. If the shorter title has one token, the two token sets are equal.
3. The cosine of the IDF-weighted token sets is at least θ = 0.6.

**Worked example.** All figures below are computed with this formula on the following made-up 28-title corpus:

> Data Analyst; Senior Data Analyst; Data Engineer; Analytics Engineer; Business Analyst; Financial Analyst; Technical Program Manager; Technical Product Manager; Program Manager; Product Manager; Project Manager; Operations Manager; Nurse Manager; Charge Nurse; Registered Nurse; Nurse Practitioner; Clinical Educator; Electrician; Master Electrician; Maintenance Technician; Field Service Technician; HVAC Technician; Teacher; Special Education Teacher; School Counselor; Grant Writer; Program Coordinator; Operations Coordinator

| Pair | Cosine | Head token shared | Contained | Neighbour |
|---|---|---|---|---|
| Senior Data Analyst / Data Analyst | 0.74 | yes | yes | yes |
| Program Manager / Technical Program Manager | 0.75 | yes | yes | yes |
| Technical Program Manager / Technical Product Manager | 0.62 | yes | no | no |
| Data Analyst / Data Engineer | 0.49 | yes | no | no |
| Nurse Manager / Charge Nurse | 0.46 | yes | no | no |
| Manager / Nurse Manager | 0.64 | yes | yes | no (one token, rule 2) |
| Electrician / Master Electrician | 0.66 | yes | yes | no (one token, rule 2) |

Why each rule is there:

- **Cosine alone is not enough.** The two different program-management roles pass both the cosine threshold and the head-token rule. Only containment separates them.
- **Rule 2 stops a bare one-word title from matching everything.** It costs a missed match on pairs like the electrician one.
- **Cosine depends on the corpus**, which is why the harness uses a realistic corpus (§5.2) and records its size. Containment does not.

**Company.** Both names are trimmed, case-folded and whitespace-collapsed, then compared for equality. A blank on either side never matches (the `company_match()` blank-string guard).

**The JD is not used.** `feedback_log.jd_excerpt` is the first 500 characters, which is mostly boilerplate.

### 3.5 Evidence and the would-score

**Evidence is counted per distinct key** `(normalised title, normalised company)`, not per `job_id`. A repost rejected three times is one opinion, dated by its latest reject. A job is never its own evidence.

For a job J with base score `b` (the stored LLM score):

1. **Decay by age:** `decay = 0.5 ** (age_days / 180)`.
   - A reject's age comes from `feedback_log.created_at`. An advance's age comes from its first `audit_log` row into an advanced stage, falling back to `jobs.created_at`.
   - All timestamps are parsed into timezone-aware UTC and compared as datetimes, never as strings. A row with no parseable date is skipped; this is not an error.
   - `now` is passed in.
2. **Reject weight:** `R = Σ decay` over distinct keys of `role`-scope rejected neighbours of J. `n` is the number of those keys.
3. **Advance weight:** `A = Σ decay` over distinct keys of advanced neighbours of J.
4. **Reject share:** `s = R / (R + k·A)`, with k = 4, and `s = 0` when `R + k·A = 0`. One advance outweighs four rejects of similar titles. A key that was both advanced and rejected (prep, then reject) counts by its latest act.
5. **Role delta:**

   | Role delta | Condition |
   |---|---|
   | −2 | `n >= 3` and `s >= 0.85` and `R >= 2.5` |
   | −1 | `n >= 2` and `s >= 0.75` and `R >= 1.2` |
   | 0 | otherwise |

6. **Target-role cap:** J is a target title when every token of J's title appears in the tokens of one line of `findajob.profile.target_role_text(profile)`. This is containment only: no cosine and no single-token rule, so an exact title written with a qualifier ("Program Manager (hardware)") still counts. For a target title, `role_delta = max(role_delta, −1)`, and `role_delta = 0` when `A > 0`. The rule errs toward not lowering.
7. **Company evidence:** `C = max(0, Σ decay over distinct titles with `company`-scope rejects at J's company − k · Σ decay over advances at J's company)`. The company delta is −1 when `C >= 0.75` and −2 when `C >= 1.5`. An advance at the same company contradicts a company reject, so it offsets it the way it offsets role evidence.
8. **Total:** `delta = max(−2, role delta + company delta)`.
9. **Would-score:** `would_score = max(b + delta, min(b, 2))`. When `b >= 9`, `would_score >= 7`. This is already implied by the −2 cap; it is kept as an explicit guard so a later `LoopParams` with a wider cap cannot drop a 9 below the dashboard floor, and a test pins it with a wider cap.
10. **Stored delta:** `shadow_adjustment = would_score − b`, the effective value. So `would_score = llm_relevance_score + shadow_adjustment` always holds.

All constants live in one frozen `LoopParams` (θ, half-life, k, thresholds, caps, floors) with `LOOP_VERSION = "reject-v1"`. Changing any constant bumps the version.

**Precedence:**

- **Prefilter, `manual_review` and null-score rows** get no shadow result.
- **The location cap is preserved**, because the delta only lowers.
- **The Tier 1 floor is not.** The role file promises at least 6 (`config/roles/job_scorer.md:86-88`), and a would-score may fall below it. Switch-on must decide this (§7.3).

### 3.6 Eligibility

A job is **eligible** for a shadow result when all of these hold:

- `stage='scored'`, `score_status='scored'` and `scored_by='llm'`;
- `synthetic=0`, not a dupe, and `llm_relevance_score` is set;
- `audit_log` holds no stage row for it with `new_value` outside `discovered`, `enriched`, `scored` and `manual_review`. Any trip to another stage is an operator act or ends in a terminal state, and that row stays ineligible after a reset back to `scored`.

Rows that are never eligible:

- Rows whose score the operator set carry `scored_by='operator'` (§7.1) and are excluded.
- Manual ingest and the speculative approver write no `scored_by`, so their rows are excluded too.

### 3.7 The shadow pass

`run_shadow_pass(conn, history)` runs at the **end** of a triage run that reaches the scoring phase. It is called in `orchestrator.main` after `score_null_manual_review_rows` and before `conn.close()`, with a history loaded fresh at that point, inside `try/except Exception`. On a failure it logs `shadow_pass_failed` and triage continues, so the pass can never turn a run into `pipeline_crash`. It does not run on the zero-fetch early return or the not-onboarded return; a reject made on such a day is reflected at the next run that fetches jobs.

- **Compute before writing.** It computes every eligible row in memory before its first write.
- **Write only what changed.** It writes only rows whose delta, status or neighbour-key set changed; `age_days` and `computed_at` are not part of the change test. It commits in batches of 100.
- **Eligibility in the WHERE clause.** Each UPDATE carries `stage='scored' AND scored_by='llm' AND llm_relevance_score=?`, so an operator act or a re-score between compute and write leaves the row alone.
- **No audit rows.** It writes no `audit_log` row, because the score does not change.
- **No `feedback_log` writes, no LLM call, no cost.**
- **No web request runs it.** A reject, un-reject, reason edit or scope edit is reflected at the next triage run. The shared score writer (§4.2) resets a row's shadow columns whenever it writes a new LLM score, so no row shows a result computed for an older score.

`FINDAJOB_LEARNED_ADJUSTMENT` takes two values:

| Value | Effect |
|---|---|
| `shadow` (default) | The pass runs. |
| `off` | The pass does not run. The job-page sentence and the weekly sentence are not shown. |

Any other value is treated as `off` and logged. No `on` value exists until switch-on.

### 3.8 Visibility in shadow

**Rule: the user sees what findajob learned, in their own words, never how it computed it.** The web UI is built for a job seeker with no technical background (`docs/status.md`). The scores, deltas, shares, similarities and corpus size are measurement data. They live in `shadow_evidence` and the events, for the #1331 eval and for debugging, and they never appear on a page or in a notification. No user-facing text says "shadow", "would-score", "loop", "evidence" or a signed number.

This is the whole UI scope for shadow:

- **The board and job rows show nothing.** Shadow changes no ranking, so there is nothing for the user to act on.
- **One weekly sentence** goes in the Sunday feedback push (`notify-feedback`, `src/findajob/notifications/feedback_review.py`). It is sent only when the latest shadow pass has at least one `would_lower` row, and it names the reason that accounts for the most of them:
  > findajob is learning from the jobs you turn down. This week it would have ranked 4 new jobs lower because they look like ones you passed on for "Skills Mismatch". It isn't acting on this yet.
- **One sentence on a job's page** (`/materials/{fp}/`), only when that job's status is `would_lower`, with a "Why?" disclosure listing up to three similar jobs by title and company:
  > Similar to 3 jobs you turned down.
  It shows no number or score.
- **Settings.** `/settings/reject-reasons/` asks a question for each reason, in place of a "scope" picker:
  > When you pick "Skills Mismatch", what are you saying no to?
  The options are **The kind of job** (`role`), **The company** (`company`) and **Just this posting** (`none`). The shipped reasons come pre-answered (§3.3). A reason with no answer shows the question with no option selected and, under it only, "Answer this so findajob knows what to learn from it." Pre-answered reasons never show that line. The copy never says findajob ignores a reason, because today's prompt hint still reads every reason. The word "scope" appears only in the YAML.
- **Events (not user-facing):** the pass logs `shadow_pass_complete` with the eligible, would-lower and would-drop-below-7 counts, `LOOP_VERSION`, the corpus size and `duration_ms` (the pass's wall time).

Not in shadow scope: anything on the board, the filter-proposals panel (its copy is unchanged), a dashboard notice and a filter. The visible parts of switch-on are in §7.3.

### 3.9 Gating, the prefilter and filter proposals

- **No gate is needed in shadow:** it changes no score and is visible on the materials page and in the counts.
- **Prefilter.** The prefilter runs first and returns before the LLM (`src/findajob/scoring.py:176-180`). Prefilter rows are never eligible. Applying a filter proposal sets `scored_by='prefilter_stage1'` (`src/findajob/filter_proposals.py:184`), so those rows stop being eligible.
- **Filter proposals are unchanged in shadow.** `relevance_score` is never lowered, so false-positive mining and the danger check read the same scores as today. Switch-on must re-read them from the base score (§7.3).

## 4. Data and schema

### 4.1 Migration `0018_scorer_shadow_loop.sql` (PR 2, additive, `migration-required`)

```sql
ALTER TABLE jobs ADD COLUMN llm_relevance_score INTEGER;
ALTER TABLE jobs ADD COLUMN shadow_adjustment INTEGER NOT NULL DEFAULT 0;
ALTER TABLE jobs ADD COLUMN shadow_evidence TEXT;
```

- **`llm_relevance_score`** keeps the LLM's own score after an operator override (§1.2) has replaced `relevance_score`. #1339 calibrates on it, the shadow pass uses it as the base, and switch-on will need it.
- **`shadow_adjustment`** stores the effective would-delta (§3.5, step 10).
- **`shadow_evidence`** stores the JSON in §4.3.
- **No CHECK constraints and no backfill.** Rows scored before the upgrade keep `llm_relevance_score` NULL and never get a shadow result.
- **`feedback_log` is unchanged.**
- **Rollback is an image swap.** `relevance_score` is untouched, so the older image sees correct scores and ignores the extra columns.
  - Saving the reject-reasons settings page on the older image drops `scorer_scope` from the YAML (§1.4). The CHANGELOG entry says so.
  - Any later rebuild migration of `jobs` must carry these columns.
- **Same change:** regenerate the schema snapshot, pin the file's hash, and add a CHANGELOG `### Migration required` entry.

### 4.2 Per-job storage

One shared writer, `findajob.scoring.write_score(conn, job_id, scored)`, persists every scorer result. It owns only the UPDATE: it does not commit, write `audit_log` or call `log_call`. Callers keep their own commit, audit and cost lines. It sets:

- `scored_by`, `company_tier` and `status`;
- from PR 2, `llm_relevance_score` (the LLM's score for an LLM row, NULL otherwise), plus `shadow_adjustment = 0` and `shadow_evidence = NULL`.

| Row kind | `relevance_score` | `llm_relevance_score` | Shadow columns |
|---|---|---|---|
| LLM-scored | LLM score, as today | Same value | Filled by the shadow pass while eligible |
| Prefilter or manual_review | As today | NULL | 0 / NULL |
| Operator-set | The operator's value | Unchanged | Unchanged; no longer eligible |

Shadow columns freeze once a row stops being eligible, so they hold the would-score at the moment the operator decided. `rescore_all` skips audit-ineligible rows (§3.6) as well as `scored_by='operator'` rows, so a manual re-score does not clear a frozen value.

### 4.3 Evidence JSON

```json
{"v": "reject-v1", "mode": "shadow", "status": "would_lower", "base": 8,
 "would_score": 7, "delta": -1,
 "role": {"R": 1.6, "A": 0.0, "share": 1.0, "n": 2, "target_role_cap": true},
 "company": {"C": 0.0, "n": 0},
 "neighbors": [{"title": "...", "company": "...", "reason": "Skills Mismatch",
                "kind": "reject", "age_days": 12}],
 "corpus_size": 1400, "computed_at": "2026-11-29T00:05:00+00:00"}
```

- `status` is one of `no_history`, `no_match`, `below_threshold` or `would_lower`.
- At most five neighbours are kept, rejects and advances mixed.
- Titles come from the instance's own `jobs` table and stay in its database.

### 4.4 The history reader

`load_history(conn, *, now, scopes, profile_text) -> FeedbackHistory` is the only reader for the shadow loop. It reads three sets, each INNER JOINed to `jobs` with `synthetic=0` and not a dupe, so an orphan `feedback_log` row fails closed:

- **rejects:** the reason from `jobs.reject_reason` while the job is still `rejected`, else from `feedback_log`;
- **advances:** the dated rows from §2;
- **the IDF corpus.**

It takes the connection as a parameter, never opens `DB_PATH`, and never swallows errors. On a read failure it logs `shadow_history_unavailable` and the pass is skipped.

## 5. Measurement hook

### 5.1 Seams

- **`scoring.format_feedback_block(clusters)`** is pure and returns exactly today's block text (PR 1). `_build_feedback_block` becomes `format_feedback_block(_feedback_clusters(conn))`, with unchanged output, pinned by a test. On a read failure it now also logs `feedback_block_unavailable`; it still returns `""`.
- **`score_job(..., feedback_block=...)`** is unchanged. It reads no history.
- **`scoring_loop.FeedbackHistory.from_records(rejects, advances, corpus_titles, scopes, target_role_text, now)`** builds a history with no database and no config reads.
- **`scoring_loop.shadow_adjustment(title, company, base_score, history, *, exclude_job_id=None, params=LoopParams()) -> ShadowResult`** is pure and deterministic.
- **`scoring_loop.run_shadow_pass(conn, history)`** is the database wrapper (§3.7).

### 5.2 What #1331 runs

1. Copy a tracked, made-up fixture base (profile, prefilter rules, target locations, tiers) to a temporary directory and set `JSP_BASE` there. `score_job` then reads no instance config, and its events land outside the tracked tree.
2. **Arm 1, no history:** score the made-up set with `feedback_block=""`.
3. **Arm 2, today's hint:** score it again with `feedback_block=format_feedback_block(clusters)`. The clusters come from the scripted history, with the hint's own exclusions.
4. **Arm 3, code (replayed):** run `shadow_adjustment` over arm 1's base scores with `FeedbackHistory.from_records(...)` built from the same scripted history.
5. **Optional derived arm, hint plus code:** `shadow_adjustment` over arm 2's scores. It costs nothing and informs whether switch-on keeps the hint. It counts the history twice by construction, and the results page says so.
6. Report agreement with the labels for each arm and the differences. Record `LOOP_VERSION`, `LoopParams`, the corpus size, the scorer model and the hash of the role file.

Requirements on the made-up data:

- **Corpus size:** at least 500 made-up titles, skewed toward the made-up candidate's field the way a real search is, and covering more than one field.
- **Separate history:** the scripted history uses jobs separate from the scored set.
- **The target-title case:** it includes a target title with mixed rejects and advances.
- **Tuning:** any tuning of `LoopParams` uses a held-out part.

Cost:

- **Two LLM passes.**
- The pre-run figure is labelled an estimate.
- The actual figure is the sum of `CompletionResult.cost_usd`.
- Only a scratch database is written, never an instance's `cost_log`.

### 5.3 What #1338 adds

- **Outcome records in `FeedbackHistory`:** `(job_id, title, company, kind ∈ {interview, offer, employer_rejection}, at)`.
- **One outcome helper.** #1338 builds `findajob.outcomes.job_outcomes(conn)`, the single place that derives outcomes from `jobs.stage` and `audit_log`. A reversal (`un_interview_job`, `un_not_selected_job`) cancels the row it reverses. An employer rejection is marked as before or after an interview.
- **Outcome evidence.** Outcomes join the advance weight `A`, or form their own term, and #1338 bumps `LOOP_VERSION`. Positive deltas and any effect on `interview_likelihood` are decided there, still in shadow.

### 5.4 What #1339 needs

- `llm_relevance_score`, `relevance_score` and the frozen shadow would-score (`llm_relevance_score + shadow_adjustment`).
- The `job_outcomes` helper.
- A pure `calibration_bands(rows)` over `(score, outcome)` pairs, called by the harness on made-up data and by the web UI on the instance's own data.

Banding the would-score next to the live score is in-instance evidence for the switch-on decision. That data never leaves the instance.

## 6. Invariants

| Invariant | How the design keeps it |
|---|---|
| Synthetic jobs never feed the scorer | PR 1 makes `handle_rejection` read `synthetic` from its own database row, and adds the synthetic filter to `analyze_feedback`. The shadow reader filters rejects, advances and the corpus by INNER JOIN. Synthetic rows are never eligible. Tests: a synthetic reject through `/board/jobs/{fp}/reject` writes no `feedback_log` row; a synthetic applied job never counts as an advance. |
| Hard rejects stay deterministic code | The prefilter is unchanged and runs first. Shadow changes no score. |
| Cost is only the provider's reported figure | The loop makes no LLM call and writes no `cost_log` row. The harness reports `CompletionResult.cost_usd` and labels its pre-run figure an estimate. The `null_score_retry` work in PR 1 is limited to its score-writing UPDATE; its scorer call and cost lines are not touched. |
| The web is the write surface | No new stage transition. The reason edit moves into a `findajob.actions.change_reject_reason` helper called by the existing route. The shadow pass writes only shadow columns, and only from triage. |
| `feedback_log` holds operator rejections only | Kept. #1338 reads outcomes through `findajob.outcomes`, never through `feedback_log`, and employer rejections stay out of it. |

## 7. Scope

### 7.1 PR 1: precursor fixes (#1337; no score change, no migration)

- `handle_rejection` reads `synthetic` from the row it fetches (`src/findajob/actions.py:118`).
- `analyze_feedback` reads `feedback_log` INNER JOINed to `jobs` with `synthetic=0`.
- Add `findajob.actions.change_reject_reason`. It updates `jobs.reject_reason` and `feedback_log.reject_reason` in one transaction, with its audit row, and the route calls it.
- Add `findajob.scoring.write_score` (UPDATE only; §4.2), used by the orchestrator, `rescore_all` and `null_score_retry`. In `null_score_retry` only the UPDATE is replaced; its scorer call, commit, audit and cost lines stay as they are. It now also writes `scored_by`, `company_tier` and `status`, so a retried row shows the retry's tier. No reader uses `jobs.status`. The CHANGELOG entry lists this.
- `promote_to_scored`, `un_reject_job`, `reactivate_from_ingest` and `refresh_active_job` (on every call) set `scored_by='operator'`.
- `rescore_all` skips `scored_by='operator'` rows unless `--include-operator` is given. This is a deliberate behaviour change to a manual script. Scores the operator set before PR 1 still carry `'llm'` and are not protected; `docs/architecture/scripts.md` says so. `scripts/backfill_scored_by.py` leaves `'operator'` rows alone.
- Split out `format_feedback_block` and log `feedback_block_unavailable`. The prompt template does not change, and a test pins its output for fixed clusters.
- **The one live effect of PR 1:** `change_reject_reason` keeps `feedback_log.reject_reason` in step with `jobs.reject_reason`, so the hint's inputs now follow reason edits. An edited reject moves between hint buckets (for example from `Other`, which the hint excludes, into a role reason, which it includes), and later LLM scores can change because of it. That fixes a stale hint and matches the ruling ("today's AI reading of your reasons"). Rows that are already stale get no backfill, because the shadow reader takes the reason from `jobs.reject_reason` (§4.4). The CHANGELOG Fixed entry says so.
- Tests on the real code paths. Docs per §9.

### 7.2 PR 2: shadow (#1337; `migration-required`)

- Migration 0018.
- `src/findajob/scoring_loop.py`: history, similarity, evidence, `LoopParams`, `run_shadow_pass`.
- The `scorer_scope` key with defaults, a per-reason question on the settings page with three choices, and a one-line prompt only under a reason that has no answer yet (§3.8).
- `FINDAJOB_LEARNED_ADJUSTMENT` (`off` or `shadow`, default `shadow`).
- `write_score` sets `llm_relevance_score` and resets the shadow columns.
- The pass at the end of triage.
- The shadow visibility in §3.8 (one task, last in PR 2).
- Docs.

### 7.3 Switch-on: a future issue, not numbered yet

**Entry criteria, all required:**

- #1331 has published results where arm 3 (or the hint-plus-code arm) beats arms 1 and 2 on label agreement, and does not lower the target-title case.
- The operator has reviewed the in-instance shadow evidence and the would-lower counts.
- Where #1339 has readable bands, the would-score is calibrated no worse than the live score.
- The operator decides to switch on, and whether to drop the hint.

**What it must add:**

- an `on` value;
- writing `relevance_score`, with `audit_log` rows (`changed_by='scorer_loop'`);
- recomputing every eligible row on un-reject, reason edit and scope edit, with the history loaded before the first write, and at triage start and end;
- the compare-and-set in the UPDATE's WHERE clause;
- a one-shot recompute command, and the rollback order: off, then recompute, then image swap;
- `feedback_log` keeping the base score for false-positive mining;
- a danger check of `max(llm_relevance_score or 0, relevance_score or 0)` in Python, with a test on a NULL base;
- a plain tag on a lowered job, "Ranked lower: looks like jobs you passed on", with its own renderer (`Kind.SCORE` is shared), and no number on it;
- a one-tap **"No, this one's fine"** on that tag. It puts the job back at its LLM score, makes it ineligible, and records the job as counter-evidence for its neighbours, as an advance does. It is a web handler calling a `findajob.actions` helper, and it writes no `feedback_log` row. This is the user's main control over the loop and its most direct correction signal;
- the Tier 1 decision.

### 7.4 Related issues

| Issue | Builds |
|---|---|
| #1338 | Outcome records; `findajob.outcomes.job_outcomes`; outcome evidence in shadow; the AGENTS.md bullet on how outcomes reach the scorer. |
| #1339 | `calibration_bands` and the web report over `llm_relevance_score`, `relevance_score` and the shadow would-score, with a sample-size floor per band. |
| #1331 | The made-up set, labels, scripted history and realistic corpus; one command for arms 1 to 3 plus the derived arm; the dated results page. |

## 8. Decisions and open questions

### 8.1 Settled

1. **The hint stays, and D runs in shadow.** This is the operator's ruling (§10). The code loop changes no score until #1331 and the operator decide. The hint's template is unchanged; its inputs follow reason edits from PR 1 on (§7.1).
2. **The base score is not history-free; measurement uses two LLM passes.** This is the cost of keeping the hint. It is paid once per #1331 run.
3. **Role evidence is a reject share with advances weighted ×4, counted per distinct (title, company) key, with a target-role cap.** A normal search rejects more than it advances, and its rejects fall on target titles (C1).
4. **Neighbours need containment and the single-token rule as well as cosine.** Computed figures show that cosine and the head-token rule alone match different roles (§3.4).
5. **An unmapped reason means `none`, and the settings page names it.** A wrong scope must fail closed.
6. **A row the operator moved is never eligible.** An operator act is a decision; a reset must not undo it (C2).
7. **Advances are dated from `audit_log`.** `stage_updated` does not record stage entry (§1.2).
8. **Shadow runs only at the end of a triage run that reaches scoring, in batches, writing only changed rows, and it cannot crash the run.** No web request holds the write lock for it, and unchanged rows do not churn.
9. **The filter-proposals base-score reads and the danger-check change are deferred to switch-on.** Shadow lowers no score, so today's reads stay correct.
10. **The shadow UI is one weekly sentence, one job-page sentence and a plain settings question, with no numbers.** The operator, 2026-11-29 (§10): the earlier draft read as too technical for its users. Evidence stays in the database for measurement.

### 8.2 Open

1. **Are the constants right?** θ, the half-life, k, the thresholds and the caps are untested until #1331 runs.
2. **Should a would-score below the Tier 1 floor stay possible at switch-on?**
3. **Does the operator need a `level` scope?** Reasons such as "Too Senior" stay `none` until one exists.
4. **Is containment too strict?** It misses reworded titles. Shadow evidence will show how often.
5. **Should switch-on keep the hint and stack code on top, or drop the hint?** The derived arm (§5.2) informs this.

## 9. Documentation impact

**PR 1:**
- `docs/architecture/board-lifecycle.md`: the reason-change helper and `feedback_log` sync; `scored_by='operator'` on promote, un-reject, reactivate and refresh.
- `docs/architecture.md`: `scored_by` (`:279`) gains `operator`.
- `docs/architecture/scripts.md`: the `rescore_all` and `backfill_scored_by` guards.
- `AGENTS.md`: the Synthetic Jobs line becomes true as written.
- `CHANGELOG.md`: a Fixed entry.

**PR 2:**
- `docs/architecture.md`: Daily Triage (the shadow pass after scoring); Data Model (the three columns); Key Design Decisions (shadow first, switch-on criteria).
- `docs/architecture/board-lifecycle.md`: Reject reasons gains scope.
- `docs/architecture/models-and-paths.md`: the scorer prompt still carries the hint, unchanged.
- `docs/architecture/web-frontend.md`: the job-page sentence and the settings question.
- `docs/architecture/scripts.md` or the notifications reference: the weekly sentence in the Sunday feedback push.
- `docs/architecture/file-map.md`: `scoring_loop.py`.
- `docs/operations/config-reference.md` and `data/.env.example`: `FINDAJOB_LEARNED_ADJUSTMENT`.
- `config/reject_reasons.yaml.example`: `scorer_scope`.
- `CHANGELOG.md`: a `### Migration required` entry for 0018, covering image-swap rollback and the loss of `scorer_scope` when an older image saves the settings page.

## 10. Decision log

- **Risk-class review, 2026-11-29.** Verdict: approve with changes. Two current-code claims were corrected in place (§1.4 on `migrate.py:386`; §3.4's worked figures, now computed on a shown corpus).
- **Maintainer ruling, option A:** "keep today's AI reading of your reasons, and run the new code alongside in "shadow" mode". Switch-on is a later issue (§7.3).
- **Operator, 2026-11-29, in the F2 pane, on the UI.** Asked whether the design could show its effect in a more understandable way, or show less: "All this sounds good, but it sounds a little bit too techy and not very understandable when you're looking at it. Can you not think of a better way in the user interface to represent the impact of these rankings or even reconsider how much of it does need to be exposed to the user?" To the plain-language proposal (one weekly sentence, one job-page sentence, the settings question, and the one-tap correction moved into switch-on): "Yes all". Resolved in §3.8 and §7.3.

| Finding | Resolved in |
|---|---|
| C1: lowering the candidate's own target titles; self-reinforcement | §3.5 (share, k = 4, distinct keys, target-role cap); §5.2 (target-title case); shadow changes no score (§3.2) |
| C2: operator-acted rows becoming eligible again after a reset | §3.6 (audit-based ineligibility); §2 (advances survive a reset); §7.1 (`refresh_active_job` on every call) |
| I1: reversal not exact | §3.7 (full pass at triage end, with a fresh history); §7.3 (recompute all at switch-on) |
| I2: write-lock discipline | §3.7; §7.3 |
| I3: `MAX(NULL, x)` in the danger check | §3.9 (deferred); §7.3 (Python `max`, with a test) |
| I4: θ unstable; worked example wrong | §3.4 (containment, single-token rule, computed table); §5.2 (corpus at least 500, size recorded) |
| I5: `stage_updated` misused for decay | §2; §3.5 (step 1) |
| I6: synthetic jobs in counter-evidence | §4.4; §6 |
| I7: rollback incomplete | §4.1 (shadow: a clean swap, plus the `scorer_scope` note); §7.1 (`rescore_all` and backfill guards); §7.3 (switch-on rollback order) |
| I8: ungated argument; unmapped reasons; shadow mode | §3.2; §3.3; §3.7 (`off` and `shadow`); §3.8 |
| I9: no arm for today's hint | §5.2 (arm 2, plus the derived arm) |
| Minor: clamp ambiguity | §3.5 (step 10) |
| Minor: flapping | §3.7 (write on change; no audit rows) |
| Minor: harness writing into the tracked tree | §5.2 (step 1) |
| Minor: Tier 1 floor | §3.5 (precedence); §8.2 (question 2) |
| Minor: `scored_by` readers and documentation | §3.6; §9 |
| Minor: shared `Kind.SCORE` | §3.8; §7.3 |
| Scope: too large for one PR | §7 |

- **Scoped re-look of the revision (Opus), 2026-11-29.** Verdict: fix first. Resolved in this revision:

| Finding | Resolved in |
|---|---|
| The target-role cap almost never fired (cosine against prose lines) | §3.5 step 6 (containment only; explicit `max(role_delta, −1)`) |
| PR 1 changes the hint's inputs through the `feedback_log.reject_reason` sync | §7.1 (stated as PR 1's one live effect; no backfill); §8.1 item 1 |
| The end-of-triage pass skipped early returns and could crash the run | §3.7 (call site, `try/except`, `shadow_pass_failed`) |
| Minor: the `b >= 9` rule never fires | §3.5 step 9 (kept as a guard, with a test) |
| Minor: division by zero; a key both advanced and rejected | §3.5 step 4 |
| Minor: advances did not offset company evidence | §3.5 step 7 |
| Minor: a race between compute and write | §3.7 (eligibility in the WHERE clause) |
| Minor: `rescore_all` cleared frozen shadow values | §4.2 |
| Minor: `write_score`'s boundary | §4.2; §7.1 |

## Critical files for implementation

- `src/findajob/scoring.py`
- `src/findajob/scoring_loop.py` (new)
- `src/findajob/actions.py`
- `src/findajob/triage/orchestrator.py`
- `src/findajob/migrations/0018_scorer_shadow_loop.sql` (new)

## Decisions made during implementation

- (a) `write_score(conn, job_id, scored, *, now=None) -> str` returns the stage it wrote.
- (b) The reject-reason helper is `change_reject_reason(conn, job, new_reason, *, changed_by="user") -> bool`, imported into the route as `change_reject_reason_action`.
- (c) The evidence JSON gains `key_digest`, which the write-on-change test compares. It hashes each contributing key's kind, title key and company key, and for a reject also its reason, so an edited reason rewrites the stored evidence.
- (d) The job-page sentence appears only on rows with frozen evidence, because eligible rows have no prep folder. Live results reach the user only through the weekly sentence.
- (e) All user-visible copy is one task, the last in PR 2.
- (f) "New jobs this week" in the weekly sentence means eligible `would_lower` rows created in the last 7 days.
- (g) The two sentences keep the job counts that §3.8 gives. The no-numbers rule is enforced as: no signed numbers, no scores, no decimals, and none of the words shadow, would-score, loop, evidence or scope.
