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
   - A reject's age comes from `feedback_log.created_at`. An advance's age comes from its first `audit_log` row into an advanced stage, falling back to `jobs.created_at`; an outcome may re-date it (§11.2).
   - All timestamps are parsed into timezone-aware UTC and compared as datetimes, never as strings. A row with no parseable date is skipped; this is not an error.
   - `now` is passed in.
2. **Reject weight:** `R = Σ decay` over distinct keys of `role`-scope rejected neighbours of J. `n` is the number of those keys.
3. **Advance weight:** `A = Σ w_key · decay` over distinct keys of advanced neighbours of J, weighted per §11.2.
4. **Reject share:** `s = R / (R + k·A)`, with k = 4, and `s = 0` when `R + k·A = 0`. One advance outweighs four rejects of similar titles. A key that was both advanced and rejected (prep, then reject) counts by its latest act.
5. **Role delta:**

   | Role delta | Condition |
   |---|---|
   | −2 | `n >= 3` and `s >= 0.85` and `R >= 2.5` |
   | −1 | `n >= 2` and `s >= 0.75` and `R >= 1.2` |
   | 0 | otherwise |

6. **Target-role cap:** J is a target title when every token of J's title appears in the tokens of one line of `findajob.profile.target_role_text(profile)`. This is containment only: no cosine and no single-token rule, so an exact title written with a qualifier ("Program Manager (hardware)") still counts. For a target title, `role_delta = max(role_delta, −1)`, and `role_delta = 0` when `A > 0`. The rule errs toward not lowering.
7. **Company evidence:** `C = max(0, Σ decay over distinct titles with `company`-scope rejects at J's company − k · Σ w_key · decay over advances at J's company)`, weighted per §11.2. The company delta is −1 when `C >= 0.75` and −2 when `C >= 1.5`. An advance at the same company contradicts a company reject, so it offsets it the way it offsets role evidence.
8. **Total:** `delta = max(−2, role delta + company delta)`.
9. **Would-score:** `would_score = max(b + delta, min(b, 2))`. When `b >= 9`, `would_score >= 7`. This is already implied by the −2 cap; it is kept as an explicit guard so a later `LoopParams` with a wider cap cannot drop a 9 below the dashboard floor, and a test pins it with a wider cap.
10. **Stored delta:** `shadow_adjustment = would_score − b`, the effective value. So `would_score = llm_relevance_score + shadow_adjustment` always holds.

All constants live in one frozen `LoopParams` (θ, half-life, k, thresholds, caps, floors) with `LOOP_VERSION = "reject-v1"` (now `"outcome-v1"`, §11). Changing any constant bumps the version.

**Precedence:**

- **Prefilter, `manual_review` and null-score rows** get no shadow result.
- **The location cap is preserved**, because the delta only lowers.
- **The Tier 1 floor is kept (#1391, decision M1).** The role file promises at least 6 (`config/roles/job_scorer.md`, "TIER 1 COMPANY EXCEPTION"). `LoopParams.tier1_floor = 6` makes the would-score `max(would, min(base, 6))` for a Tier 1 job, so the floor never raises a score and never lowers a job below 6. Tier 1 means a name in the profile's `Target Companies / Organizations` section (`findajob.profile.target_company_names`), matched on word boundaries with a blank guard: the same list the prompt names. `jobs.company_tier` and `config/target_companies.md` are other lists and are not used. A profile with no such section has no floor. `LOOP_VERSION` is `outcome-v2`.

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
- **In `shadow` and `off`, no web request runs it.** A reject, un-reject, reason edit or scope edit is reflected at the next triage run. With `on`, the web hooks of decision (w) re-run it. The shared score writer (§4.2) resets a row's shadow columns whenever it writes a new LLM score, so no row shows a result computed for an older score.

`FINDAJOB_LEARNED_ADJUSTMENT` takes three values (#1391 added `on`; the paragraphs above describe `shadow`):

| Value | Effect |
|---|---|
| `shadow` (default) | The pass records evidence at the end of a run and changes no score. At the start of a run, and in the one-shot command, it puts any lowered score back. |
| `on` | The pass writes the would-score to `relevance_score` at the start and end of a run, with an audit row per change (`changed_by='scorer_loop'`), and the web hooks re-run it (§7.3, D4). |
| `off` | The pass writes no evidence. It puts any lowered score back. The job-page sentence and the weekly sentence are not shown. |

Any other value is treated as `off` and logged. The default stays `shadow`, so an upgrade changes no score (§7.3).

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
- **Filter proposals are unchanged in shadow.** `relevance_score` is never lowered, so false-positive mining and the danger check read the same scores as today. With `on` they read the base score (decision D2): the AI's own score, not a lowered one and not a stale value a rule left behind. The danger check, its preview, the rejection analysis, the target-company mis-score check and `rescore_all.py --min-score` use `findajob.score_basis.base_score` / `BASE_SCORE_SQL`, and `feedback_log.relevance_score` stores the base score at the reject.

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
                "kind": "reject", "age_days": 12, "outcome": null}],
 "corpus_size": 1400, "computed_at": "2026-11-29T00:05:00+00:00"}
```

- `status` is one of `no_history`, `no_match`, `below_threshold` or `would_lower`.
- At most five neighbours are kept, rejects and advances mixed.
- `outcome` is `null`, `"interview"`, `"offer"` or `"interview_rejected"` (§11.5 decision 6). For a weighted advance, `age_days` is the age of its re-dated outcome date, not of the first advance row: measurement readers (#1339) must not read it as the application date.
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

**Built (#1331).**

- **Package and command:** `findajob.evals` (`stats`, `made_up_data`, `learning_loop`, `report`), run by `scripts/eval_learning_loop.py`. It prints an estimate and calls the AI only with `--run --max-usd`.
- **Tracked data:** `evals/learning_loop/` holds 190 families of 8 jobs, 157 test families and 33 tune families, and a scripted history whose `now` is fixed at `2026-11-01T00:00:00+00:00`.
- **Verdicts:** a family-level paired test, and a random-lowering control that a code arm must also pass to count as better (decisions (o) and (p)).
- **Scratch database:** arm 2's hint is rendered through a scratch `feedback_log`, which departs from §3.2's "without touching a database" (decision (q)).
- **Third pass:** `--repeat-arm1` scores arm 1 again to measure run-to-run movement, so a run that uses it makes three LLM passes, not two (decision (r)).
- **Cost cap:** `--run` needs `--max-usd`, and a new call starts only while the spend, the calls in flight and the new call stay within it. The instance spend ceiling does not apply.
- **Records:** the sample-size check is `docs/superpowers/experiments/2026-11-30-1331-eval-power.md`; a published run writes the dated results page, `docs/evals.md`.

### 5.3 What #1338 adds

- **Built; see §11.** **Outcome records in `FeedbackHistory`:** `(job_id, title, company, kind ∈ {interview, offer, employer_rejection}, at)`.
- **One outcome helper.** #1338 builds `findajob.outcomes.job_outcomes(conn)`, the single place that derives outcomes from `jobs.stage` and `audit_log`. A reversal (`un_interview_job`, `un_not_selected_job`) cancels the row it reverses. An employer rejection is marked as before or after an interview.
- **Outcome evidence.** Outcomes join the advance weight `A`, or form their own term, and #1338 bumps `LOOP_VERSION`. Positive deltas and any effect on `interview_likelihood` are decided there, still in shadow.

### 5.4 What #1339 needs

- `llm_relevance_score`, `relevance_score` and the frozen shadow would-score (`llm_relevance_score + shadow_adjustment`).
- The `job_outcomes` helper.
- A pure `calibration_bands(rows)` over `(score, outcome)` pairs, called by the harness on made-up data and by the web UI on the instance's own data.

Banding the would-score next to the live score is in-instance evidence for the switch-on decision. That data never leaves the instance.

**Built (#1339).** Module `findajob.calibration`; experiments doc [`2026-11-29-1339-calibration-stability.md`](../experiments/2026-11-29-1339-calibration-stability.md).

- **Denominator.** The decided applications: a job with a standing outcome (any stage), or a job still in `applied` with no reply 30 days or more after it was applied to. Every other stage with no outcome is left out; synthetic rows and duplicates never count.
- **Bands.** `<7`, `7`, `8`, `9–10`, labelled "6 or lower", "7", "8" and "9–10". The edges, labels and gates live in `CalibrationParams` (`DEFAULT_PARAMS`), shared with #1331. A band is readable at 5 jobs or more.
- **Outcome.** One per job, the highest: offer, then interview, then no interview. An offer counts as an interview. A company rejection after an interview counts as an interview; one before any interview, and no reply after 30 days, count as no interview.
- **Verdict.** A Cochran-Armitage trend test over the readable bands, "yes" at z of 1.96 or more and "opposite" at -1.96 or less. It gives "not enough" unless at least two bands are readable, the decided jobs total 30 or more and the interviews total 5 or more (the totals are over all four bands). The null error rate and the rule it replaced are in the experiments doc.
- **Page.** `GET /board/score-check/` bands by `relevance_score` only. The LLM score and the would-score are banded by the same reader and never shown.
- **D1, applied date.** Rows replay in `(changed_at, id)` order. The first row into `applied` dates the job. A row into any other pre-interview stage clears the date, whatever the old stage was, so a job withdrawn or turned down, rebuilt with Regenerate, then applied to again counts from the re-apply. A restore straight back into `applied` never re-dates. `changed_by` is not read.
- **D2, no `→applied` row.** The date is `jobs.stage_updated`, else `jobs.updated_at`. An unparseable `→applied` timestamp falls back the same way. Each is a latest-possible time, so it can only keep a job waiting longer. If neither parses, the job is still waiting.
- **D3, which jobs.** Only a job whose current stage is `applied` can be decided as "no reply".
- **D4, one outcome.** The highest outcome wins (see Outcome above).
- **D5, trend weights.** Weights run 0..m-1 over the readable bands only, so an unreadable middle band leaves no gap. The "30 decided" and "5 interviews" gates sum all four bands.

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

### 7.3 Switch-on: built (#1391)

**Built (#1391).** Rulings of 2026-12-16: build it; never lower a Tier 1 job below 6 (§8.2 item 2, resolved); the default stays `shadow`, with `on` set per instance; the old prompt hint stays dropped (#1394). The list below is the scope the build followed.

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
| #1339 | `calibration_bands` and the web report over `llm_relevance_score`, `relevance_score` and the shadow would-score, with a sample-size floor per band. Built. |
| #1331 | The made-up set, labels, scripted history and realistic corpus; one command for arms 1 to 3 plus the derived arm; the dated results page. Built. |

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

Item 2 is resolved (#1391): a would-score never takes a Tier 1 job below 6 (§3.5).

1. **Are the constants right?** θ, the half-life, k, the thresholds and the caps are untested until #1331 runs. Measured once on made-up data with the shipped `LoopParams` (see `docs/evals.md`); not tuned. The tune split is held out.
2. **Should a would-score below the Tier 1 floor stay possible at switch-on?** Resolved (#1391): no. The floor is 6 (§3.5).
3. **Does the operator need a `level` scope?** Reasons such as "Too Senior" stay `none` until one exists. Not addressed by #1331.
4. **Is containment too strict?** It misses reworded titles. Shadow evidence will show how often. On the made-up data the trial matched no history for 50 of the 128 role-pattern test jobs (status `no_match`), where half of the history titles are deliberately reworded (2026-11-30 run).
5. **Should switch-on keep the hint and stack code on top, or drop the hint?** The derived arm (§5.2) informs this. On the made-up data, hint plus code showed no clear difference from today's hint alone (+36 jobs scored right, below the verdict bar); the derived arm counts the history twice, so this is a hint, not a fair comparison (2026-11-30 run).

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
- (h) Rule 9 reads the target stage, not `changed_by` (review finding I1). `un_interview_job` restores the previous stage of the latest `→interview` row, so after a restore it lands on `withdrawn`, `not_selected` or `offer` and reverses the restore, not the interview (restores via #1362).
- (i) Regenerate (`→prep_in_progress`) cancels no outcome, from `interview` or `offer`.
- (j) The neighbour cap keeps rejects first (youngest first), then advances (youngest first).
- (k) Repeated `(job_id, kind)` outcome records keep the earliest dated one; an undated record loses to a dated one.
- (l) `_latest_per_key` carries the max `(weight, level)` among a key's advance acts onto the winning advance.
- (m) The applied date for a job with no outcome (#1339) is the first `→applied` stage row, replayed in `(changed_at, id)` order. A row into any other pre-interview stage clears it, whatever the old stage was, so a re-apply after a withdrawal, a rejection or a Regenerate dates from the re-apply. A restore straight back into `applied` (for example `not_selected→applied`) never re-dates.
- (n) The trend test (#1339) gives weights 0..m-1 over the readable bands only, so a too-small middle band leaves no gap. The published error rates hold for this rule only; the "30 decided" and "5 interviews" gates are summed over all four bands.
- (o) The paired test (#1331) is a sign test on family totals, a McNemar test adjusted for groups. Templated jobs from one family score alike, so the family is the unit: per family `d_f` is the change in right answers, and `z = Σ d_f / √Σ d_f²` over families with `d_f ≠ 0`. "Better" needs z ≥ 1.96, "worse" z ≤ −1.96, and fewer than 10 differing families gives "not enough".
- (p) A code arm counts as better only when it also beats a random-lowering control (#1331). The jobs it moved below 7 must be poorer fits than the base's 7-and-8 pool, at z ≥ 2.58 one-sided. Without the control, blind lowering of a poor-heavy pool is called better in about 10% of trials.
- (q) Arm 2's hint is rendered through a scratch `feedback_log` (#1331), so it reuses the hint's own exclusions. This departs from §3.2's "without touching a database". The block shows at most six titles per reason, so a golden test pins it and the page says the AI saw only part of the history.
- (r) `--repeat-arm1` is an optional third LLM pass (#1331), arm 1 scored again, which measures how far scores move between two runs of one prompt. It departs from "two LLM passes" when used. The probe always uses it, and without it the page says the movement was not measured.
- (s) The history's `now` is fixed at `2026-11-01T00:00:00+00:00` and stored in `history.json` (#1331). Arm 3 and the derived arm never read the wall clock, so a replay gives the same answer on any day.

- (t) **D1, the "No, this one's fine" mark needs no migration (#1391).** The tap writes `jobs.scored_by='operator'` and two `audit_log` rows with `changed_by='user'` (`relevance_score`, and `learned_adjustment` from `lowered` to `kept`). `audit_log` has no CHECK on `field_changed`, and every web reader of `audit_log` filters `field_changed='stage'`. The `learned_adjustment` row is the durable mark, because `write_score` resets `scored_by` to `llm` on a re-score; the mark excludes the job from eligibility and counts it as counter-evidence for its neighbours.
- (u) **D2, the base score (#1391).** `base_score = max(llm_relevance_score or 0, relevance_score or 0)` when `scored_by='llm'`, otherwise `relevance_score`, and `None` when both are NULL. A plain max would be wrong after a filter proposal applies: it sets `relevance_score=1, scored_by='prefilter_stage1'` and leaves a stale `llm_relevance_score`. `BASE_SCORE_SQL` returns NULL when both are NULL.
- (v) **D3, the tag and the undo follow row state, not the env (#1391).** "Lowered" means `scored_by='llm' AND llm_relevance_score IS NOT NULL AND relevance_score < llm_relevance_score`. The web process reads `data/.env` only at start, while cron jobs and scripts read it on every run.
- (w) **D4, extra recompute triggers (#1391).** Besides un-reject, reason edit, scope edit and triage start and end, the recompute runs after "fine" (it adds counter-evidence) and after the ingest un-reject, and after a reject-reasons settings save. A new reject waits for the next triage run: it can only lower further. The web hooks do nothing unless the web process's mode is `on`; they never raise and log `learned_recompute_failed` on a failure.
- (x) **D5, writes by mode and caller (#1391).** `off`: restore at triage start and end and in the command. `shadow`: restore at start; restore, then evidence at end; the command does restore, then evidence. `on`: apply at start, end, in the web hooks and in the command. Restore puts `relevance_score` back at `llm_relevance_score`; apply writes `relevance_score`, `shadow_adjustment` and `shadow_evidence` when the evidence changed or the score differs from the would-score. Every write is one conditional `UPDATE` (stage, `scored_by`, `llm_relevance_score`, the read `relevance_score`, no operator stage act, no kept mark) with its audit row in the same transaction. The loop's writes never touch `updated_at` or `stage_updated`, because `daily_stats` counts "new today" by `updated_at`.
- (y) **D6, events (#1391).** `shadow_pass_complete` keeps its name and gains `mode`, `at` (`start`, `end`, `web` or `command`), `lowered`, `score_writes`, `moved_down` and `moved_up`. A new `learned_recompute_complete` event carries the per-call totals. A web-hook failure logs `learned_recompute_failed`; a triage failure keeps `shadow_pass_failed` and rolls back.
- (z) **A5 and A6 (#1391).** The tag shows on All jobs rows, the Next steps deck card and the job page; the button is on the job page only, because a row is one link. A job lowered below 7 leaves Next steps and the deck (they read the live score); it shows in All jobs under 5–6 or below 5 and on its own page. After "fine", the job page still shows "Similar to N jobs you passed on."
- (aa) **M1, the Tier 1 source (#1391).** See §3.5. The eval passes the made-up profile's Target Companies section the same way; that section lists three made-up companies. The floor never lifts a score above 6, so it cannot change how many jobs each way scores right. The 2026-12-17 run includes the floor: the learning trial scored 1,169 of 1,256 jobs right (93%), against 1,122 (89%) with no history and 1,024 (82%) with the old hint.

## 11. Outcomes (#1338)

**Scope.** Interviews, offers and employer rejections reach the shadow loop. Shadow only: `relevance_score` and `interview_likelihood` never change. No schema change and no new config key. `LOOP_VERSION` becomes `"outcome-v1"`.

### 11.1 Why an outcome cannot be a new record kind

- **Every outcome job is already an advance.** `_ADVANCE_STAGES` includes `interview` and `offer`, and `_ADVANCES_SQL` counts any job with an audit row into an advance stage.
- **That includes rejected applications.** A job that went `applied→not_selected` or `applied→interview→not_selected` is already a full advance at weight 1, dated by its first advance-stage row.
- **So an outcome can only re-weight or re-date the advance the job already has.** It never adds a record and never removes one.

### 11.2 Mechanism: a weight per outcome level on the job's advance

1. **Outcome level of a job,** from its outcome records (§11.4), first match wins:

   | Level | Condition | Weight `w` (new `LoopParams` field) |
   |---|---|---|
   | `interview_rejected` | an employer rejection that stands, marked after interview | `w_interview_rejected = 1.5` |
   | `offer` | an offer that stands | `w_offer = 3.0` |
   | `interview` | an interview that stands | `w_interview = 2.0` |
   | plain | none of the above, including an employer rejection before any interview | 1.0 |

2. **Date of a weighted advance:** `at = max(advance.at, d)`.
   - `d` is the offer row's date for `offer`, the interview row's date for `interview`, and for `interview_rejected` the interview row's date, else the offer row's.
   - If `d` is undated, the advance keeps its own date.
   - New `LoopParams.date_by_outcome = True`. When it is `False`, the advance keeps `advance.at`.
3. **Role advance weight:** `A = Σ w_key · decay(at_key)` over advance keys. `R`, `n`, the share `s = R / (R + k·A)`, the thresholds and the target cap are unchanged.
4. **Company evidence:** `C = max(0, Σ reject decay − k · Σ w_key · decay(at_key))` over advances at J's company. An interview at the company offsets "company not a fit" more than a plain advance does.
5. **Outcomes alone count for nothing.** An outcome whose `job_id` has no advance record is ignored. In a database this cannot happen for interview or offer, because both are advance stages. A pre-interview employer rejection on a job that never advanced adds nothing, which is the rule anyway. The harness must script an advance next to each outcome.
6. **Weights are at least 1.** `LoopParams.__post_init__` raises `ValueError` if any of the three is below 1.
7. **Never lowers more than reject-v1.** Weights are ≥ 1, and dates only move later. So `A` never shrinks, a key's winner can only flip from reject to advance, and `R` and `n` never grow. Hence `delta(outcome-v1) ≥ delta(reject-v1)` on the same records, always.
8. **Parity with reject-v1.** `V1_EQUIVALENT = LoopParams(w_interview=1, w_offer=1, w_interview_rejected=1, date_by_outcome=False)` reproduces reject-v1 exactly. This is a test fixture, not a shipped mode.

### 11.3 Options compared (decision 1, "is it inert?")

**Setting.** Constant k = 4, and the corpus contains "Widget Program Lead". J is "Widget Program Lead" at Globex, with base score 8. The rejects are fresh `role`-scope rejects of "Widget Program Lead" at distinct companies. Neighbour status was confirmed on the real code.

**When an outcome can change a delta at all.** With k = 4, a −1 needs `R ≥ 12·A`. On a target title any `A > 0` already forces 0. So an outcome changes a result only on a non-target title, and only when the advance is old or there are many rejects.

| Case | Records | reject-v1 | (a) weight per level (chosen) | (b) interview half-life 365 | (c) separate term |
|---|---|---|---|---|---|
| A | 4 rejects; advance and interview at 360 d | s 0.800, −1 would_lower | A 0.50, s 0.667, **0 below_threshold** | s 0.665, 0 | same as (a) |
| B | 13 rejects; fresh advance and interview | s 0.765, −1 | s 0.619, **0** (offer: s 0.52, 0) | **−1, unchanged** | same as (a) |
| C | 4 rejects; applied at 540 d, interview at 180 d | s 0.889, −2 | weight only: s 0.80, −1; with re-dating: s 0.50, **0** | depends on date | same as (a) |
| D (company) | J "Data Analyst" at Acme; 2 fresh "Company Not a Fit" rejects at Acme on other titles; advance "Field Service Technician" at Acme, 360 d | C 1.0, −1 | interview: C 0.0, **0**; interview_rejected: C 0.5, 0; pre-interview rejection: C 1.0, −1 | — | — |
| E | Case A, then an employer rejection after the interview | −1 | A 0.375, s 0.727, **0** | — | — |
| F | Case A without the interview, plus an employer rejection before interview | −1 | −1, unchanged | — | — |
| F′ | Case F with no advance at all | −2 | — | — | — |
| G | Case A, with J a target title | 0 (A > 0) | 0: inert | 0 | 0 |

- **Case F against F′:** a pre-interview rejection keeps the operator's advance; with no advance at all the result would be −2.
- **(b) is rejected.** It does nothing on fresh records (case B), and its effect only appears through age, which is hard to reason about.
- **(c) is rejected.** `s = R / (R + k·A + k_o·O)`, with the job already inside `A`, is algebraically (a) with `w = 1 + k_o/k`. It adds a second accounting of the same job and new evidence fields.
- **Gated variant (c′), also rejected.** "Any outcome neighbour with `O ≥ 0.5` forces role delta 0" leaves case A at −1, sets case B to 0 whatever the reject count, and switches on and off at the gate. Too blunt for outcome volumes of 0 to 30.
- **Expected live effect is small.** It is mostly visible on the #1331 scripted history. The would-lower count can only fall.

### 11.4 `findajob.outcomes.job_outcomes(conn)` (decisions 3, 7 and 9)

**Return shape.** `job_outcomes(conn) -> tuple[OutcomeRecord, ...]`.

- `OutcomeRecord(job_id, title, company, kind, at, after_interview=False)`, with `kind ∈ {"interview", "offer", "employer_rejection"}` and `at` an aware UTC datetime or `None`.
- At most one record per `(job_id, kind)`, sorted by `(job_id, kind)`.
- Only jobs with at least one standing outcome appear. #1339 takes its denominator from the jobs it bands and joins outcomes by `job_id`.
- For #1339, a job's highest outcome is `offer > interview > employer_rejection`, from this one tuple. Nothing is built for #1339.

**Which jobs are read.** `REAL_JOB_SQL` (synthetic = 0, not a dupe), restricted to jobs whose current stage, or any stage audit row, involves `interview`, `offer` or `not_selected`.

**Replay.** Stage audit rows are replayed per job in `(changed_at, id)` order. `changed_at` is second-resolution, so `id` does the real ordering when two rows share a second. Define `PRE_INTERVIEW = {discovered, enriched, scored, manual_review, prep_in_progress, briefing_ready, materials_drafted, applied}`. For each row:

9. **Un-interview** (`old='interview'` and `new ∈ UNDO_TARGETS`, where `UNDO_TARGETS = PRE_INTERVIEW − {prep_in_progress}`) cancels the interview. `changed_by` is not read. The row's `new` side still goes through rules 12 and 13.
   - **Why not `changed_by='user'`.** `un_interview_job` restores the `old_value` of the latest `→interview` row (#1362). After a restore or an offer correction, that value is `withdrawn`, `withdrawn_fallback`, `not_selected` or `offer`. Undo Interview there reverses the restore and not the employer's interview, so the interview stands. In order: a `→not_selected` row records a rejection after interview (rule 13), a `→offer` row re-enters the offer (rule 12), and a `→withdrawn` row cancels nothing (rule 15). All three were reproduced on the real routes in review.
   - **Why not `prep_in_progress`.** The Materials Regenerate action claims a job from any stage, so `interview→prep_in_progress` is a rebuild of the materials and not an undo.
10. **Leaving `not_selected`** (`old='not_selected'`) cancels the standing employer rejection. `un_not_selected_job` is the only way out of that stage.
11. **Offer correction** (`old='offer'` and `new ∈ UNDO_TARGETS ∪ {interview}`) cancels the offer. `offer→prep_in_progress` (Regenerate) cancels nothing. After a misclicked Interviewing on an offer row, Undo Interview writes `interview→offer`, which re-enters the offer, dated at the undo (rule 12).
12. **Entries.** `new='interview'` sets the interview only if none stands. `new='offer'` does the same for the offer. A restore into interview or offer (from un-not-selected, un-withdraw or promote-from-fallback) therefore never re-dates. Repeated interview / un-interview cycles leave the latest uncancelled entry.
13. **Employer rejection.** `new='not_selected'` sets the standing rejection, with `after_interview` = an interview or offer stands at that row.
14. **No audit history.** After the replay, `stage='interview'` or `'offer'` with nothing standing adds that outcome with `at=None`. `stage='not_selected'` with nothing standing adds a rejection with `after_interview` from the replay. An unknown prior stage means before interview, which is no evidence.
15. **Withdrawal** (`withdrawn`, `withdrawn_fallback`) cancels nothing: the employer's interview or offer still happened.

**`changed_by` rule.** It is ignored for employer rejections. All three writers are operator clicks: the manual route (stored as `'system'`), the detector confirm or reattribute (`'gmail_rejection_detector'`), and the archive reattribute (`'archive_reattribute'`). The detector itself only writes `rejection_suggestions`, so it is the only automatic source and every hit is confirmed by the operator. A guard test pins the caller set.

**Errors.** It never swallows them. `load_history` calls it inside its existing `try`, so a failure logs `shadow_history_unavailable` and the pass is skipped.

**Module layering (decision 8).** `outcomes.py` is the lower layer and imports only `findajob.timeutil`.

- `parse_utc` moves to `findajob.timeutil`. `scoring_loop` re-exports it, so `sl.parse_utc` keeps working.
- `scoring_loop` imports `OutcomeRecord`, `REAL_JOB_SQL` and `job_outcomes` from `outcomes`, with `_REAL_JOB = REAL_JOB_SQL`. No import cycle.

### 11.5 Decisions

1. **Mechanism:** (a), per §11.2 and §11.3.
2. **Dating:** the outcome row, never earlier than the first advance row.
   - The weight describes the employer's act, which happened at that row.
   - Re-dating only freshens `A`, so it is monotone safe.
   - Case C shows it matters: weight alone gives −1, weight plus re-dating gives 0, against −2 in reject-v1.
3. **Reversals:** the replay in §11.4, rules 9 to 15.
4. **`_latest_per_key`:**
   - The act order becomes `(at, is_advance, weight, level, reason)`, which is deterministic for same-time advances.
   - When a key's winner is an advance, the key carries the highest weight, and its level, among that key's advance acts. A newer plain repost advance therefore does not hide an older interview.
   - **Re-dating can flip precedence.** Take a plain advance at 30 d, an operator `role` reject of a repost on the same key at 20 d, and an interview at 10 d. Reject-v1: the reject wins. Outcome-v1: the advance wins.
   - **The operator's later word still wins.** An operator reject at 5 d, after the 10 d interview, wins in both versions.
   - **An employer rejection is never an act.** It only sets a weight of at least 1, is never dated by the `not_selected` row, and never enters `feedback_log`.
5. **Digest, change test and version:**
   - An advance's digest entry becomes `advance|title|company|level` when the level is set; the plain form is unchanged. An applied→interview change therefore rewrites stored evidence even when the delta stays the same.
   - `LOOP_VERSION = "outcome-v1"`. `"v"` is already compared in `_evidence_changed`, so the first pass rewrites every eligible row once: at most the eligible count, batches of 100, shadow columns only. That is acceptable.
   - Frozen (ineligible) rows keep `reject-v1` forever. Mixed versions are expected, and #1339 reads the would-score, not `v`.
6. **Neighbour kind:** stays {"reject", "advance"}, with no new user text.
   - Each neighbour in the evidence JSON gains `"outcome"`: `null`, `"interview"`, `"offer"` or `"interview_rejected"`. This is measurement data only (§3.8).
   - The stored neighbour list puts rejects first (youngest first), then advances (youngest first), before the `max_neighbors` cap. An advance, which an outcome may re-date to a young age, never displaces a reject. This also applies with no outcomes, so against reject-v1 the "Why?" list can show more turned-down examples and the weekly sentence can name a different reason; the strings are unchanged. With five or more contributing rejects no advance is stored, so measurement reads `role.A`, not the neighbours. The digest still covers every contributing act.
   - For a weighted advance, `Neighbor.age_days` is the age of its re-dated outcome date, not of the first advance row. Measurement readers (#1339) must not read it as the application date (§4.3).
   - The job-page sentence and the weekly sentence read only reject neighbours; their strings are unchanged.
   - Flagged, not designed: telling the user "jobs like this one got you interviews" would need new copy and maintainer approval first.
7. **`job_outcomes`:** §11.4.
8. **API:**
   - `FeedbackHistory` gains `outcomes: tuple[OutcomeRecord, ...] = ()` as its last field.
   - `from_records(rejects, advances, corpus_titles, scopes, target_role_text, now, *, outcomes=())`.
   - `AdvanceRecord(job_id, title, company, at)` keeps working positionally.
   - `_Act` and `Neighbor` gain trailing defaulted fields (`weight=1.0`, `level=""`; `outcome=None`).
9. **Synthetic jobs:** an interview, offer or employer rejection on a synthetic or dupe job is never read (`REAL_JOB_SQL`). There is a test on the route path.
10. **`interview_likelihood`:** no effect.
11. **`scored_by`:** no change. #1338 widens history, not eligibility, so nothing is built. Manual ingest and speculative-approver rows stay ineligible.
12. **Events:** `shadow_pass_complete` gains `outcome_records` (the number of outcome records read).

**Spec edits that go with §11:**

- §3.5 step 3 and §3.5 step 7: add "weighted per §11.2".
- §3.5 closing line: `LOOP_VERSION` is now `"outcome-v1"`.
- §4.3: the neighbour `outcome` field.
- §5.3: "built; see §11".
- Decisions made during implementation: items (h) to (l), added when #1338 was built; items (m) and (n), added when #1339 was built; items (o) to (s), added when #1331 was built.
