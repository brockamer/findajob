# Scorer learning loop: reject reasons and outcomes feed scoring (#1337)

**Issue:** #1337 (design, and build the reject-reason part). **Milestone:** M2 Measured Loop (Decision 40).
**Builds on this design:** #1338 (outcomes feed scoring), #1339 (calibration report), #1331 (before/after eval on made-up data).
**Labels for the build PR:** `migration-required` (additive schema, one new config key, one new env var).

## 1. Problem and current state

The scorer gets the operator's reject reasons only as a prompt hint. Nothing in code acts on them, nothing records whether they changed a score, and nothing measures the effect.

Current code:

- **History is read in one query.** `scoring._feedback_clusters` reads `feedback_log` joined to `jobs`. It drops three housekeeping reasons and synthetic jobs (`src/findajob/scoring.py:89-96`) and returns `{reason: [titles]}`.
- **The prompt block.** `scoring._build_feedback_block` opens the global `DB_PATH`. On any error it returns `""` without a message (`src/findajob/scoring.py:107-113`), so "no history" and "the read failed" look the same. It lists each reason with up to six titles (`src/findajob/scoring.py:118-124`) and tells the LLM: "If this job closely matches rejected patterns above, reduce your score by 2-3 points" (`src/findajob/scoring.py:126-128`).
- **The block sits in the cached prefix of every LLM scoring call** (`src/findajob/scoring.py:196`). `score_job` takes it as a pre-built string (`src/findajob/scoring.py:154`).
- **It is built once per triage run.** The orchestrator builds it at `src/findajob/triage/orchestrator.py:160` and passes it to every worker (`:534`) and to the null-score retry (`:619`). It is also added to the `log_call` input text (`:594`).
- **`scripts/rescore_all.py` is a second caller.** It builds the block at import (`scripts/rescore_all.py:35`) and passes it positionally (`:127-129`).
- **Three places write scores, and they disagree.** The orchestrator (`src/findajob/triage/orchestrator.py:552-580`) and `rescore_all` (`scripts/rescore_all.py:142-170`) write `scored_by`. The null-score retry's UPDATE does not (`src/findajob/triage/null_score_retry.py:63-75`).
- **Only an operator reject writes `feedback_log`.** `handle_rejection` inserts the row (`src/findajob/actions.py:122-127`). `handle_not_selected` does not (`src/findajob/actions.py:189`), and neither do waitlist, withdraw or fallback. Un-reject deletes the row (`src/findajob/actions.py:621`) and sets `relevance_score=8` (`:615`).
- **The write-side synthetic guard does nothing on the web path.** `handle_rejection` checks `is_synthetic_job(job)` on the row its caller passes (`src/findajob/actions.py:122`). Both web callers select that row without the `synthetic` column (`src/findajob/web/routes/board_actions.py:1231-1237`, `src/findajob/web/routes/materials.py:1149-1153`). On a `sqlite3.Row`, the missing key raises `IndexError`, and `is_synthetic_job` turns that into `False` (`src/findajob/classification.py:116-119`). So a synthetic job rejected from the board does write `feedback_log`.
  - The scorer is still protected, by the read-side filter (`src/findajob/scoring.py:94`).
  - `analyze_feedback.analyze` is not: it reads `feedback_log` with no synthetic filter (`src/findajob/analyze_feedback.py:76-83`, `:95-101`).
- **Changing a reject reason leaves `feedback_log` stale.** `change_reject_reason` updates `jobs.reject_reason` and writes an audit row, but never touches `feedback_log` (`src/findajob/web/routes/board_actions.py:1190`, `:1209-1213`). The transition is also written inline in the route, not as a `findajob.actions` helper.
- **Reject reasons are labels the operator defines.** They come from `config/reject_reasons.yaml`. The field-agnostic defaults are at `src/findajob/config_loader.py:37-48`. The only structured metadata per reason today is the `title_signal` subset (`src/findajob/config_loader.py:49`), edited per reason on the settings page (`src/findajob/web/routes/settings_reject_reasons.py:25-26`, `:59-63`).
- **Filter proposals already mine rejections.** Section 2 counts false positives as `feedback_log.relevance_score >= 8` (`src/findajob/analyze_feedback.py:95-101`). It vetoes n-grams seen in applied titles (`src/findajob/analyze_feedback.py:243-248`). The danger check counts active jobs with `relevance_score >= 7` (`src/findajob/filter_proposals.py:56`, `:162`).
- **Score thresholds.** The dashboard hides scores below 7 by default (`src/findajob/web/routes/board.py:114`, `:134-146`). Two notifications also key on `relevance_score >= 7` (`src/findajob/notifications/apply_reminder.py:37`, `src/findajob/notifications/daily_stats.py:16`).
- **Recorded outcomes are never read for scoring.** Interview and offer are plain stage transitions (`src/findajob/web/routes/board_actions.py:385-401`, `:856`, `:879`). An employer rejection is `stage='not_selected'` (`src/findajob/actions.py:208-211`). Nothing writes `response_received` (no writer in `src/findajob/`).

## 2. Signals

| Signal | Source of truth today | Reliability and expected volume for one search | Built in |
|---|---|---|---|
| Operator reject with a reason | `feedback_log`: `job_id`, title, company, score at reject, reason, `created_at` as naive UTC `YYYY-MM-DD HH:MM:SS`. An edited reason lives on `jobs.reject_reason` (§1). | High: an explicit operator choice. Tens to low hundreds of rows. The reason vocabulary is set per instance. | #1337 |
| Operator advanced a job (flagged for prep, or applied) | `jobs.stage` in `briefing_ready`, `materials_drafted`, `applied`, `interview`, `offer`, `not_selected`, `withdrawn`, `withdrawn_fallback` | High: an explicit operator choice. Tens of rows. Used in #1337 only as counter-evidence against a reject (§3.4). | #1337 (counter-evidence only) |
| Interview | `jobs.stage='interview'` now, or an `audit_log` row `stage → interview`. Once the job moves on to `not_selected`, `offer` or `withdrawn`, `audit_log` is the only record. `un_interview_job` writes a reversing row (`src/findajob/actions.py:821`). | High when recorded, but sparse: from none to low tens. Depends on the operator recording it. | #1338 |
| Offer | `jobs.stage='offer'`, or `audit_log` `stage → offer` | High but very sparse: 0 to 3. | #1338 |
| Employer rejection | `jobs.stage='not_selected'`. The `audit_log` `changed_by` is `gmail_rejection_detector` for operator-confirmed detector hits (`src/findajob/actions.py:236`) and the default otherwise. The stage before it is in `audit_log`. | Medium. A rejection before any interview says little about fit. Tens of rows. | #1338 |

Outcomes are too sparse for per-feature weights or a fitted model. The mechanism therefore works per job, by nearest neighbours, with fixed priors (§3).

## 3. Mechanism

### 3.1 Options compared

| Option | How a reason reaches the score | For | Against |
|---|---|---|---|
| A. Prompt hint (today) | The LLM reads every reason and tells for itself whether the job is "similar". | Semantic matching. No code. | Not measurable or auditable. It cannot be reversed per job. It depends on the model. It is the "prompt instruction alone" pattern AGENTS.md rules out for boolean decisions. |
| B. Structured features in the prompt | Code adds per-job features ("3 similar rejected jobs, reason X"). The LLM folds them in. | More specific than A. | Still LLM-decided and not reproducible. The base score depends on history, so a before/after eval needs two LLM passes and the effect cannot be separated from model noise. |
| C. Retrieval of similar past jobs into the prompt | Code finds the k nearest rejected jobs and puts them in the per-job prompt tail. | Gives the LLM relevant examples. | Same faults as B. Adds tokens to every call. Changes the cached-prefix/tail split. |
| D. Deterministic per-reason adjustment in code | Code finds similar past rejected jobs, weighs the evidence, and applies a bounded, signed change to the LLM's score. | Reproducible and auditable per job. The effect is exactly reversible. The LLM's score stays history-free, so the eval needs one LLM pass. Outcomes (#1338) fit in as more signed evidence. | Similarity is lexical, so it misses synonyms. Wrong adjustments are silent unless they are made visible. |
| E. D plus C | Code adjusts, and the LLM also sees neighbours. | Most signal. | Counts the history twice, and mixes the two effects in measurement. |

### 3.2 Recommendation

**D: a deterministic, bounded adjustment in code. The scorer prompt carries no history.**

- The prompt block and its "reduce your score by 2-3 points" sentence (`src/findajob/scoring.py:118-129`) are removed. The LLM then scores fit against the profile only. That score is stored as the **base** score.
- Code then applies a learned adjustment of at most −2, so `relevance_score = base + adjustment`.
- Keeping the prompt block as well would count the history twice: the LLM subtracts 2-3, then code subtracts again. It would also make the base score depend on history and break the one-pass eval (§5).
- The loop sits between "LLM opinion" and "operator decision". It is not a gate. It never skips the LLM, never sets a score without one, and never runs on a prefilter result.

### 3.3 How each reason maps to a job feature: reason scope

Reason labels belong to the operator, so code never maps a label to a weight. Each reason instead carries a **scope**: which part of a new job the reason is evidence about. The scopes are structural and the same in every field:

| Scope | Meaning | Feature compared |
|---|---|---|
| `role` | The work itself was wrong for the candidate. | Title similarity (§3.4). |
| `company` | The employer was wrong for the candidate. | Normalised company equality. |
| `none` | Housekeeping, or a cause the loop cannot predict from the posting (location, pay, the job is closed). | Not used. |

- **New optional config key:** `scorer_scope:` in `config/reject_reasons.yaml`, a mapping from label to `role`, `company` or `none`.
- **It is edited on `/settings/reject-reasons/`** with a select per reason, next to the existing title-signal checkbox. The same save path writes it (`config_loader.save_reject_reasons`).
- **Defaults for the shipped labels** (`src/findajob/config_loader.py:37-48`):

  | Labels | Scope |
  |---|---|
  | `Not relevant`, `Skills Mismatch`, `Low Fit Score` | `role` |
  | `Company Not a Fit` | `company` |
  | `Geography`, `Compensation`, `Company passed`, `Stale/Closed`, `Already Applied`, `Other` | `none` |

  - `Company passed` is the default employer-rejection label (`src/findajob/web/routes/board_actions.py:1281`), so it is not evidence about fit.
  - `Geography` is left to the location gate and the LLM's location cap.
- **A label with no mapping defaults to `role`.** Today every non-housekeeping reason reaches the scorer, so this keeps that behaviour.
- **The hard-coded housekeeping list** (`src/findajob/scoring.py:93`) becomes those defaults. One shared reader applies scope everywhere (§4.3).

### 3.4 Similarity (domain-neutral)

**Title similarity.** Titles are compared as IDF-weighted token sets, scored by cosine similarity.

- **Tokenising:** case-fold the title and split it into Unicode word tokens (`\w+`), so non-English titles keep their letters. Pure-digit tokens are dropped, and so are the English function words in `analyze_feedback._STOPWORDS`. No title vocabulary is listed anywhere: no seniority words and no field words.
- **IDF from the instance's own corpus:** `idf(t) = ln((N + 1) / (df(t) + 1)) + 1`. The corpus is every non-dupe, non-synthetic job title in the instance, or the made-up job set in the harness. Words common in that search, whatever the field, get low weight without any configuration.
- **A neighbour** is a past job with similarity `sim >= θ`, where θ = 0.6.
  - Worked example on made-up titles: "Senior Data Analyst" against "Data Analyst" scores about 0.95, and "Data Analyst" against "Data Engineer" about 0.46. A clinical title pair and a trades title pair behave the same way, because the weights come from that corpus.
- **Company similarity:** both names are trimmed, case-folded and whitespace-collapsed, then compared for equality. A blank on either side never matches (the `company_match()` blank-string guard). Equality is stricter than the word-boundary matcher, so the substring bug class does not apply.
- **The JD is not used in #1337.** `feedback_log.jd_excerpt` is the first 500 characters, which is mostly company boilerplate. See §8.

### 3.5 Evidence, bounds, recency and minimum evidence

For a new job J with base score `b`:

1. **Decay by age:** `decay(age) = 0.5 ** (age_days / 180)`. Age is `now − feedback_log.created_at` for rejects. For advanced jobs it is `now −` the time of the job's latest stage move into its current stage (`jobs.stage_updated`, for both reads).
   - Timestamps are parsed into timezone-aware UTC datetimes and compared as datetimes, never as strings. `feedback_log` uses a space separator and `jobs` uses ISO `T`, which is the misordering trap described in `src/findajob/triage/null_score_retry.py:26-30`.
   - `now` is passed in, never read inside the function.
2. **Role evidence:** `E_role = Σ sim · decay` over `role`-scope rejected neighbours of J. It counts distinct `job_id`s, and never J's own row.
3. **Counter-evidence:** `P = Σ sim · decay` over advanced neighbours of J, with the same θ. This is the soft version of the applied-title veto that filter proposals already use (`src/findajob/analyze_feedback.py:243-248`).
4. **Net role evidence:** `R = max(0, E_role − P)`. The role delta is −1 when `R >= 1.2` and at least two distinct rejected neighbours exist, and −2 when `R >= 2.5`. Otherwise it is 0.
5. **Company evidence:** `E_company = Σ decay` over `company`-scope rejects at the same company. The delta is −1 when `E_company >= 0.75` (about one recent reject) and −2 when `E_company >= 1.5`.
6. **Total:** `delta = max(−2, role_delta + company_delta)`.
7. **Clamp:** `final = max(b + delta, min(b, 2))`. The loop never lowers a score below 2, and leaves a base of 1 or 2 as it is. A score of 1 stays the hard-reject value.
8. **The loop never raises a score in #1337, and never changes `interview_likelihood`.**

All constants live in one frozen `LoopParams` value (θ, half-life, thresholds, cap, floor) with a version string `LOOP_VERSION = "reject-v1"`. Changing any constant bumps the version.

**Precedence:**

- **Prefilter results** (`scored_by` = `prefilter_stage1`, `prefilter_location` or `prefilter_stage2`) are never adjusted.
- **`manual_review` and null scores** are never adjusted.
- **The location cap** (`src/findajob/scoring.py:70-75`) still holds, because the loop only lowers.
- **The Tier 1 floor** is a prompt rule for the LLM's base score. The adjustment may take a job below it (see §8).

### 3.6 Which rows the loop adjusts, and recompute

A job is **eligible** when all of these hold:

- `stage='scored'`, `score_status='scored'` and `scored_by='llm'`;
- `synthetic=0` and not a dupe;
- `llm_relevance_score` is set;
- the compare-and-set check passes: `relevance_score = clamp(llm_relevance_score + learned_adjustment)`. A score someone else set later fails the check and is left alone.

**Operator-set scores are final.** These paths set `scored_by='operator'` and `learned_adjustment=0`, so the loop never touches the score again:

| Path | Score it sets |
|---|---|
| `promote_to_scored` | 7 (`src/findajob/actions.py:565`) |
| `un_reject_job` | 8 (`:615`) |
| `reactivate_from_ingest` | 8 (`:1056`) |
| `refresh_active_job` | 8, when it raises the score (`:1107-1108`) |

`llm_relevance_score` is kept for calibration.

**`recompute_learned_adjustments(conn, history, *, job_ids=None)`** recomputes eligible rows without any LLM call, at zero cost.

- It writes `relevance_score`, `learned_adjustment` and `learned_evidence`.
- When the score changes, it writes an `audit_log` row (`field_changed='relevance_score'`, `changed_by='scorer_loop'`).
- It never writes `feedback_log`.

When it runs:

- **At the start of each triage run**, over every eligible row, before Phase 2 scoring. New rejects take effect at the next run, as the prompt block does today. A job stops being eligible when it leaves `scored`, so its score is frozen once the operator acts on it.
- **On un-reject**, in the same transaction, for rows whose `learned_evidence` cites the un-rejected job. Removing a reject is the operator correcting a mistake, so it takes effect at once and reverses that evidence exactly.
- **On a reject-reason change**, the same way. The change moves into a new `findajob.actions.change_reject_reason` helper that updates `jobs.reject_reason` and `feedback_log.reject_reason` together.
- **On a scope edit** on the settings page: all eligible rows.

**Off switch:** with `FINDAJOB_LEARNED_ADJUSTMENT=off`, `score_job` applies no adjustment. The next recompute resets every eligible row to its base score and records status `off`. This undoes the loop within one run without an image swap.

### 3.7 Visibility

A wrong adjustment must not be silent, unlike a wrong Stage-1 reject. It is shown in five places:

- **Score cell:** the board score cell (`Kind.SCORE`, `src/findajob/web/filters/registry.py:65`) shows the final score with a marker, for example "6 (−2)". Its tooltip gives the base score, the delta, the reason(s), and up to three neighbour titles with their similarity.
- **Materials page:** `/materials/{fp}/` shows the full evidence.
- **Dashboard notice:** the dashboard shows "N jobs the scorer rated 7+ are below 7 because of your rejection history", with a link to a new filter (`?learned=lowered&relevance_score_min=0`). The default floor of 7 would otherwise hide them (`src/findajob/web/routes/board.py:114`).
- **Filter-proposals panel:** its "Your scorer is already adapting" panel (`src/findajob/web/templates/board/_path_a_panel.html`) is rewritten. It explains the mechanism and shows how many jobs are currently lowered.
- **Events:** each applied adjustment logs `score_learned_adjustment`. `scoring_complete` and a new `learned_recompute` event carry the adjusted and lowered-below-7 counts.

`ai_notes` stays LLM output and is never rewritten.

### 3.8 Why this is ungated, when filter proposals are human-gated

Filter proposals need a click because a Stage-1 rule skips the LLM and sets a score of 1 that nobody sees again. The loop has none of those properties:

- the LLM always runs;
- the change is at most two points, and never below 2;
- every adjusted row carries its evidence and appears on the board;
- un-reject reverses it at once, and the off switch reverses all of it;
- its input is the operator's own explicit reject, the same input the prompt hint uses today without approval.

### 3.9 Interaction with the prefilter and filter proposals

- **Prefilter.** The prefilter runs first, and a hit returns before the loop (`src/findajob/scoring.py:176-180`). Applying a filter proposal sets `scored_by='prefilter_stage1'` (`src/findajob/filter_proposals.py:184`), so the row stops being eligible. Revert puts back the old score and `scored_by`; the learned columns are unchanged, so the compare-and-set check still holds.
- **The two tiers.** The loop is the soft, automatic, reversible tier. Proposals are the hard tier that needs a click. The loop does not generate proposals.
- **Keeping proposals fed.** Lowered scores must not starve proposal mining or hide danger:
  - `feedback_log` gains `llm_relevance_score`.
  - Section 2's false-positive threshold uses `COALESCE(f.llm_relevance_score, f.relevance_score) >= 8`.
  - Section 3's high-score rejected set uses `COALESCE(j.llm_relevance_score, j.relevance_score) >= 7` (`src/findajob/analyze_feedback.py:130-136`).
  - The danger check uses `MAX(llm_relevance_score, relevance_score) >= 7`. An LLM-rated 8 that the loop lowered to 6 is still a job a Stage-1 rule would wrongly kill.
- **The target-role guard (#1264) does not carry over to the loop.** It protects against a permanent kill. Applied to a bounded −2, it would switch the loop off for exactly the in-domain rejects the loop exists for.

## 4. Data and schema (`migration-required`)

### 4.1 Migration `0018_scorer_learning_loop.sql` (additive only)

```sql
ALTER TABLE jobs ADD COLUMN llm_relevance_score INTEGER;
ALTER TABLE jobs ADD COLUMN learned_adjustment INTEGER NOT NULL DEFAULT 0;
ALTER TABLE jobs ADD COLUMN learned_evidence TEXT;
ALTER TABLE feedback_log ADD COLUMN llm_relevance_score INTEGER;
```

- **No CHECK constraints and no backfill.** Code clamps the values. Rows scored before the upgrade keep `llm_relevance_score` NULL, are never adjusted, and count in calibration on their final score only. Their old scores included the prompt hint, so they are not a valid base.
- **Rollback is an image swap.** An older image skips migrations above its version (`src/findajob/db/migrate.py:386`) and ignores the extra columns.
  - Rows that the older image scores get NULL in `llm_relevance_score`, so after a roll-forward the loop leaves them alone.
  - Any future rebuild migration of `jobs` or `feedback_log` must carry these columns.
- **Same change:** regenerate the schema snapshot, pin the new file's hash, and add the CHANGELOG `### Migration required` entry (`src/findajob/migrations/README.md`).

### 4.2 What is stored per scored job

| Column | LLM-scored row | Prefilter or manual_review row | Operator-set row |
|---|---|---|---|
| `llm_relevance_score` | The LLM's score after normalisation and the location cap | NULL | Unchanged |
| `learned_adjustment` | 0, −1 or −2 | 0 | 0 |
| `relevance_score` | `clamp(base + adjustment)` | As today | The operator's value |
| `learned_evidence` | JSON (below) | NULL | Unchanged |
| `scored_by` | `llm` | As today | `operator` (new value; the column has no CHECK) |

`learned_evidence` JSON:

```json
{"v": "reject-v1", "status": "applied", "base": 8, "delta": -2,
 "role": {"E": 2.71, "P": 0.0, "n": 3}, "company": {"E": 0.0, "n": 0},
 "neighbors": [{"job_id": "...", "title": "...", "reason": "Skills Mismatch",
                "scope": "role", "sim": 0.82, "age_days": 12}],
 "computed_at": "2026-11-29T00:05:00+00:00"}
```

- `status` is one of `off`, `no_history`, `no_match`, `below_threshold` or `applied`. "Loop off" and "loop on, no effect" are therefore told apart.
- Up to five neighbours are stored. Titles come from the instance's own `jobs` table and stay in its database.

All three score writers write these fields:

- the orchestrator;
- `rescore_all`;
- `null_score_retry`, which also starts writing `scored_by`.

They write them through one shared helper, so the three cannot drift again.

### 4.3 One history reader

**`load_history(conn, *, now, scopes) -> FeedbackHistory`** is the only reader of the history. It holds:

- **Rejects:** `feedback_log` joined to `jobs`, filtered to `COALESCE(j.synthetic, 0) = 0` and not a dupe.
  - The reason is `j.reject_reason` while the job is still `rejected` (this repairs the drift in §1), and `f.reject_reason` otherwise.
  - Each reject carries its scope; scope `none` is dropped.
- **Advanced jobs:** id, title, company and stage time.
- **The IDF corpus.**

It takes the connection as a parameter. It never opens `DB_PATH` and never swallows errors. A read failure is logged as `score_history_unavailable`, and scoring goes on with status `off`.

Other changes that keep the invariants true:

- `_feedback_clusters`, which backs the filter-proposals panel (`src/findajob/web/routes/filter_proposals.py:44-50`), and `analyze_feedback.analyze` use the same synthetic filter.
- `handle_rejection` reads `synthetic` and `llm_relevance_score` from the database row it already fetches (`src/findajob/actions.py:118`), not from the caller's row. This repairs the write-side guard.
- Existing synthetic rows in `feedback_log` are not deleted; the read filter excludes them.

## 5. Measurement hook

### 5.1 Seams (module `findajob.scoring_loop`)

- **`FeedbackHistory.from_records(rejects, advanced, corpus_titles, scopes, now)`** builds a history from plain records: no database and no config reads. The harness writes a scripted, made-up history this way. `FeedbackHistory.EMPTY` is "loop off".
- **`learned_adjustment(title, company, base_score, history, *, exclude_job_id=None, params=LoopParams()) -> Adjustment`** is a pure function. It returns the delta, the final score, the status and the evidence, and is deterministic for the same inputs.
- **`score_job(..., history: FeedbackHistory | None = None)`** replaces the `feedback_block` string argument. With `None` it applies no adjustment; with a history it applies one. Either way it returns `llm_relevance_score` in the score dict.

### 5.2 What #1331 needs

The harness runs as follows:

1. Set `JSP_BASE` to a tracked, made-up fixture base: profile, prefilter rules, target locations and tiers. `score_job` then reads no instance config. The loop reads config only through the parameters passed to it.
2. Run one LLM pass over the made-up job set with `history=None`. The base scores are the **without loop** result.
3. Replay `learned_adjustment` over the stored base scores with the scripted history. The finals are the **with loop** result. No second LLM call is made: the prompt carries no history, so the base score does not depend on it.
4. Report agreement with the labels for both runs and the difference. Record `LOOP_VERSION`, the `LoopParams` values, the scorer model and the hash of the role file.

The harness may repeat step 2 to measure LLM run-to-run noise. Its cost:

- the pre-run figure is an estimate, labelled as an estimate;
- the actual figure is the sum of `CompletionResult.cost_usd`;
- it writes only to a scratch database and never to an instance's `cost_log`.

The scripted history must use a made-up job set separate from the scored set, so a job is never its own evidence (`exclude_job_id` also guards this).

### 5.3 What #1338 adds to the same seam

- **`FeedbackHistory` gains outcome records:** `(job_id, title, company, kind ∈ {interview, offer, employer_rejection}, at)`. `from_records` accepts them.
- **One outcome helper.** #1338 builds `findajob.outcomes.job_outcomes(conn) -> list[JobOutcome]`, the single place that derives outcomes from `jobs.stage` and `audit_log`. It must treat an `un_interview_job` or `un_not_selected_job` reversal as cancelling the earlier row. It must also mark an employer rejection as before or after an interview, using the prior stage in `audit_log`.
- **Signed evidence.** Outcomes add to `P` (interview, offer) or form their own term. #1338 decides whether positive deltas are allowed and whether outcomes move `interview_likelihood`, and bumps `LOOP_VERSION`.

### 5.4 What #1339 needs

- `llm_relevance_score` and `relevance_score` per job, frozen once the job leaves `scored` (§3.6).
- The same `job_outcomes` helper.
- A pure `calibration_bands(rows)` over `(score, outcome)` pairs, so the harness calls it on made-up data and the web UI calls it on the instance's own data.

Banding both columns shows whether the loop made calibration better or worse within one instance, without that data leaving it.

## 6. Invariants

| Invariant | How the design keeps it |
|---|---|
| Synthetic jobs never feed the scorer | The single history reader filters on `jobs.synthetic` when it reads. The write-side guard is repaired. Synthetic rows are never adjusted. The harness builds histories from records. A route-level test rejects a synthetic job through `/board/jobs/{fp}/reject` and checks that it adds no history. |
| Hard rejects stay deterministic code | The prefilter is unchanged and runs first. The loop never skips the LLM, never sets a score without one, never touches prefilter rows, and never lowers below 2. Promoting the loop to a Stage-1 rule still goes only through the human-gated proposals queue. |
| Cost is only the provider's reported figure | The loop makes no LLM call and writes nothing to `cost_log`. The prompt gets shorter. The harness reports `CompletionResult.cost_usd` and labels its pre-run figure as an estimate. |
| The web is the write surface | No new stage transition. Reject, un-reject and reason change stay web handlers calling `findajob.actions`; the reason change moves into a new helper. Recompute writes scores, not stages, and runs from triage and from those helpers. |
| `feedback_log` holds operator rejections only (AGENTS.md § Board Routes) | Kept. #1338 reads outcomes through `findajob.outcomes`, never through `feedback_log`. Employer rejections stay out of `feedback_log`. #1338 rewrites that AGENTS.md bullet to say how outcomes reach the scorer. |

## 7. Scope split

| Item | Builds |
|---|---|
| #1337 | **Removal and new module:** remove the prompt block; add `findajob.scoring_loop` (history, similarity, adjustment, recompute, `LoopParams`, version). **Schema and config:** migration 0018; the `scorer_scope` config key with defaults and a select per reason on the settings page; the `FINDAJOB_LEARNED_ADJUSTMENT` env var. **Wiring:** pass the history through triage, null retry and `rescore_all`, with a shared score-write helper; recompute at triage start, un-reject, reason change and scope edit; set `scored_by='operator'` on the four operator-set score paths. **Fixes:** the `change_reject_reason` actions helper with `feedback_log` kept in sync; the write-side synthetic repair and the synthetic filter in `analyze_feedback`; filter proposals read the base score. **Visibility:** score-cell marker, materials evidence, dashboard notice and filter, panel copy, events. Tests on the real code path. |
| #1338 | Outcome records in `FeedbackHistory`; `findajob.outcomes.job_outcomes`; outcome evidence terms and any positive delta; the AGENTS.md bullet rewrite. |
| #1339 | `calibration_bands` plus the web report from `job_outcomes`, banding base and final scores, with a floor on sample size per band. |
| #1331 | Made-up job set, labels and scripted history; one command: one LLM pass, replay, report; the dated results page with `LOOP_VERSION` and `LoopParams`. |

## 8. Risks and open questions for the reviewer

1. **Removing the prompt hint loses the LLM's semantic matching.** Synonyms and cross-title patterns, such as rejecting every role at one level, are no longer caught. The loop sees title tokens only. Should a per-job retrieval block (option C) be kept behind a flag, at the cost of a history-dependent base score?
2. **Lexical false neighbours.** Two different roles that share a rare token can match. θ = 0.6 is set by hand-worked examples, not by data.
3. **The constants are guesses until #1331 runs:** θ, the 180-day half-life, the thresholds, and the −2 cap. Tuning them on the made-up set risks fitting the made-up set.
4. **Hiding below the dashboard floor.** −2 takes an 8 to a 6, which the default dashboard hides. The notice and filter make it visible but not unmissable. Should the loop never take a base of 9 or more below 7?
5. **An unmapped reason defaults to `role`.** That suits "Too Senior" and is wrong for "Comp Too Low" until the operator sets the scope.
6. **Recompute timing differs by direction.** A new reject takes effect at the next run; an un-reject reverses at once. Should a new reject also recompute at once, so the operator sees the effect while triaging?
7. **The Tier 1 floor and the target-role guard are not applied to the loop.** Both choices put the operator's explicit rejects above static lists.
8. **Advanced jobs as counter-evidence come from #1337, not #1338.** They are operator choices, not outcomes. Is that line right?
9. **Base scores move on upgrade.** New jobs lose the −2 to −3 prompt nudge at once. The loop restores at most −2, and only with at least two neighbours. Scores for some previously penalised titles will rise until evidence builds up.
10. **`scored_by='operator'` is a new value.** It must not break any reader of `scored_by`, including `scripts/backfill_scored_by.py`.
11. **The JD is not used for similarity.** A future version could use a body section of the JD instead of `jd_excerpt`.
12. **Evidence JSON holds job titles.** These already live in the same database and backups. Nothing new leaves the instance.

## 9. Documentation impact

- `docs/architecture.md`: Daily Triage Pipeline (a learned-adjustment step after the LLM), Data Model (the new `jobs` and `feedback_log` columns, `feedback_log` as an input to code and not to the prompt), Key Design Decisions (why the adjustment is code and has no gate).
- `docs/architecture/board-lifecycle.md`: reject, un-reject and reason-change recompute; the `change_reject_reason` helper; `scored_by='operator'` on promote, un-reject and reactivate; the Reject reasons section gains scope.
- `docs/architecture/models-and-paths.md`: the `job_scorer` prompt no longer carries rejection history. The role file itself is unchanged.
- `docs/architecture/web-frontend.md`: score-cell marker, the `learned` filter, the dashboard notice.
- `docs/architecture/file-map.md`: `src/findajob/scoring_loop.py`.
- `docs/operations/config-reference.md`, `data/.env.example`: `FINDAJOB_LEARNED_ADJUSTMENT`.
- `config/reject_reasons.yaml.example` and the config-reference page: `scorer_scope`.
- `AGENTS.md`:
  - the Synthetic Jobs line becomes true as written once the write side is repaired;
  - add a short rule: learned adjustments are bounded code that never skips the LLM, and the scorer prompt carries no history.
- `CHANGELOG.md`: a `### Migration required` entry for 0018 (rollback by image swap is safe), and a Changed entry for the prompt change and the visible adjustment.

## Critical files for implementation

- `src/findajob/scoring.py`
- `src/findajob/scoring_loop.py` (new)
- `src/findajob/actions.py`
- `src/findajob/triage/orchestrator.py`
- `src/findajob/migrations/0018_scorer_learning_loop.sql` (new)

## 10. Review and decision log

### 10.1 Risk-class review, 2026-11-29

Verdict: approve with changes. Every current-code claim in §1 was checked against the lines it cites, with two corrections (10.2). The write-side synthetic-guard defect was reproduced. The rows below are resolved in this spec, whichever way the open ruling (10.3) goes. A section that conflicts with this log is superseded by it until it is rewritten.

| Finding | Resolution |
|---|---|
| C2: a job the operator acted on returns to `scored` (prep failure `actions.py:402`, stale briefing `:482`, un-waitlist `:345`) and becomes eligible again | A row is ineligible once `audit_log` holds any operator stage move for it. Such rows count as advanced counter-evidence after a reset. `refresh_active_job` sets `scored_by='operator'` on every call. |
| I1: reversal keyed on the five stored neighbours is not exact | Un-reject, reason change and scope edit recompute every eligible row. Triage recomputes at its end as well as its start, with a freshly loaded history. |
| I2: recompute can hold the write lock (the #1236 class) | All evidence is computed in memory before any write. Only rows whose delta, status or neighbour set changed are written, in batches of 100. The compare-and-set check is in the UPDATE's WHERE clause. `age_days` and `computed_at` are not part of the change test. Web handlers load the history before the first write. |
| I3: SQLite's scalar `MAX(NULL, x)` is NULL | The danger check is `max(llm_relevance_score or 0, relevance_score or 0)`, in Python, with a test on a NULL base. |
| I5: `jobs.stage_updated` is not the time of entry into the current stage, and can be NULL | An advance is dated by its first `audit_log` row into an advanced stage, falling back to `jobs.created_at`. A row with no usable date is skipped and is not an error. |
| I6: synthetic jobs could feed counter-evidence | The synthetic filter applies to rejects, advanced jobs and the IDF corpus. `feedback_log` is INNER JOINed to `jobs`, so an orphan row fails closed. A test covers a synthetic applied job. |
| I7: rollback is not only an image swap | The documented rollback is: set the switch to off, run the one-shot recompute command, then swap the image. `rescore_all` skips `scored_by='operator'`. `scripts/backfill_scored_by.py` is retired or guarded. The CHANGELOG entry says an older image's settings save drops `scorer_scope`. |
| I8 (part): an unmapped reason defaulting to `role` fails open | An unmapped reason defaults to `none`. The settings page lists reasons that have no scope. |
| Minor: clamp ambiguity | `learned_adjustment` stores the effective value, `final − base`, so `relevance_score = llm_relevance_score + learned_adjustment` always holds. |
| Minor: score flapping near a threshold | A row is re-evaluated only when its neighbour set or reason scopes change. |
| Minor: harness writes events into the tracked tree | The harness copies the fixture base to a temporary directory and sets `JSP_BASE` there. |
| Minor: shared `Kind.SCORE` | The marker gets its own rendering for `relevance_score` only. |
| Minor: `docs/architecture.md:279` describes `scored_by` as model provenance | Updated for `operator`. Manual ingest and the speculative approver write no `scored_by`, so they stay ineligible. |
| Scope: too large for one PR | Three PRs: (1) precursor fixes with no score change and no migration; (2) migration 0018 and the module in `shadow` mode; (3) switch on. |

### 10.2 Corrections to §1 and §3.4

- `src/findajob/db/migrate.py:386` is `if version <= current: continue`. An older image runs cleanly because it has no 0018 file, not because it skips higher versions. No downgrade guard exists.
- The §3.4 worked similarity figures do not reproduce. With the §3.4 formula on an 8-title made-up corpus: "Senior Data Analyst"/"Data Analyst" 0.74, "Data Analyst"/"Data Engineer" 0.38. On a 1,000-title skewed corpus: 0.89 and 0.42. Two different-role pairs cross θ = 0.6 in one corpus and not the other (I4, open).

### 10.3 Open, waiting on an operator ruling

The operator asked for the rejection history to reach the scorer prompt. Removing it (§3.2) changes that request, so these findings wait on the ruling:

- **C1:** the loop lowers the candidate's own target titles, and the effect reinforces itself under the dashboard floor. The proposed fix: role evidence as a reject rate among decided neighbours, with advances weighted 3 to 5 times a reject; a cap of −1 or 0 for titles matching the profile's target-role section (`findajob.profile.target_role_text`); evidence counted per distinct (normalised title, company); and a #1331 case for a target title with mixed rejects and advances.
- **I4:** the similarity rule: agreement on the highest-IDF token of the shorter title as well as cosine; a realistic harness corpus size; corpus size recorded in the evidence.
- **I8:** a `shadow` value for `FINDAJOB_LEARNED_ADJUSTMENT` that records evidence and shows "would lower" without changing `relevance_score`; a persistent dashboard notice; the lowered count in the daily stats message.
- **I9:** a third #1331 arm that scores with today's prompt hint built from the scripted history.
- **§3.2:** whether the prompt hint stays, alongside a shadow-mode code mechanism, until #1331 compares the two.
