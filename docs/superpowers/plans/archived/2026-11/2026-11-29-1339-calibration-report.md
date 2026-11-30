# Plan: a calibration report — do higher scores lead to interviews? (#1339)

**Spec:** [`docs/superpowers/specs/2026-11-29-1337-scorer-learning-loop.md` §5.4 and §11.4](../../../specs/2026-11-29-1337-scorer-learning-loop.md). **Issue:** #1339. **Related:** #1331 (the M2 harness, which imports the pure helper and its params), #1338 (`job_outcomes`, already merged).

## Decisions made in planning (send to the foreman)

These were not covered by the settled decisions. Each one is pinned by a test named in the tasks below.

- **D1. How the applied date is read.**
  - The date is the first stage row into `applied`, with rows replayed in `(changed_at, id)` order, the same way `outcomes.py` replays them.
  - A row that leaves `applied` for a pre-interview stage clears the date. These rows are `old='applied'` with `new ∈ PRE_INTERVIEW − {applied}`: an un-apply, or a Regenerate from applied. `changed_by` is not read.
  - A restore row back into `applied` never re-dates the job. These are rows such as `not_selected→applied` (un-not-selected) or `interview→applied` (un-interview).
  - Timestamps are read with `findajob.timeutil.parse_utc`, so naive values count as UTC.
  - The date only matters for jobs with no outcome.
  - **Alternative not taken:** the board's `MIN(changed_at)` over rows into `applied`/`interview`/`offer` (`board.py:_applied_source`). It differs only when a job is un-applied and then applied again later. MIN would count from the first click; the replay counts from the re-apply.
- **D2. An `applied` job with no `→applied` audit row** (legacy or imported rows).
  - The applied time is `jobs.stage_updated`, falling back to `jobs.updated_at`, both read with `parse_utc`. Each is a latest-possible time, so it can only make a job look newer and keep it waiting longer. It never invents a "no reply".
  - If neither value parses, the job counts as **still waiting**.
- **D3. Which jobs without an outcome count.** Only jobs whose **current stage is `applied`** can be decided as "no reply after 30 days" or counted as waiting.
  - Every other stage with no outcome is left out of both counts. That covers `withdrawn`, `withdrawn_fallback`, an un-applied job back in drafts, a Regenerate from applied, and `rejected`/`waitlisted`. The Applied tab cannot reach the last two (its reject cell is inert), but the routes do not stop them.
  - A job with a **standing outcome** always counts, whatever its stage. For example, Regenerate from `interview` leaves the job at `prep_in_progress` with the interview still standing.
- **D4. One outcome per job.** The highest outcome wins: offer, then interview, then everything else (`no_interview`).
  - A company rejection after an interview counts as an interview.
  - A company rejection before any interview counts as `no_interview`, and so does no reply after 30 days or more.
  - `applied→offer` gives an offer record with no interview record. It still counts as an interview (settled decision 3).
  - The pure layer's outcome words are `offer`, `interview` and `no_interview`.
- **D5. Trend-test details, ported exactly as simulated.**
  - Weights are **0..m−1 over the readable bands only**. If a middle band is too small, the bands are re-indexed and keep no gap.
  - `p` is computed from the readable bands only.
  - The "≥30 decided" and "≥5 interviews" gates are summed over **all four** bands, readable or not.
  - The published error rates hold only for this rule. A worked case pins it: bands of n = 10/3/12/10 jobs with 1/1/3/5 interviews give z = 1.98934, so the verdict is "yes". With the original band indices (0, 2, 3) z would be 1.888, which is "no clear difference".
- **D6. NULL scores.**
  - A decided job with NULL `relevance_score` (or NULL `llm_relevance_score`) is left out of that score's bands. It still appears in the reader's decided list.
  - The would-score is `llm_relevance_score + shadow_adjustment`, or NULL when `llm_relevance_score` is NULL.
  - The waiting count includes every waiting job, whatever its score.
- **D7. The 30 days include the boundary.** A job is decided when `now − applied_at ≥ 30 days`. `now` is an aware UTC test seam.
- **D8. Page copy mechanics.**
  - Percentages are integers rounded half-up (1/8 shows 13%, where Python's `round` would give 12%).
  - Singular forms are used for 1 job, 1 interview, 1 offer and 1 application.
  - The "Still waiting" line is hidden when the count is 0, and it sits inside Details.
  - The Details summary text is "Details".
  - Band labels live in `CalibrationParams` (`"9–10"` uses an en dash).
- **D9. Link placement.** The link goes on `/board/dashboard`, the page the nav's "Board" item opens. It is unconditional and sits right after the `board/_tabs.html` include, so it is always visible and not inside a widget that can hide.
- **D10. Null-error test denominator.**
  - Wrong verdicts are counted as a share of trials that **gave a verdict** (not "not enough"), which is the stricter reading. At N=20 almost every trial is "not enough".
  - Cells: rate 10% and 20% × N = 80 and 150, 300 trials each, seed 1339.
  - Measured in planning: 6.9%, 3.7%, 6.0% and 5.3%. Verdicts were given in 274, 298, 300 and 300 trials.
  - Across 40 seeds the worst cell was 9.0%, so the fixed seed matters.
  - A power check on the same generator: the strong scenario at N=150 says "yes" in 86.7% of trials and never "opposite".
  - Runtime is about 1 s.
- **D11. The null-rate figure in the experiments doc.** My re-run of the cleaned script (seed 7, 4,000 trials) gave 5.4% at N=80 and 5.6% at N=150 for null 10%. The brief says "4–5%", so the doc quotes the range the raw output shows ("about 5%") and pastes the raw output.
  - Old-rule figures are a share of **all** trials (that is how `stability.py` printed them; not-enough is about 0 there). My re-run reproduced 53/47/43/29% and 27%/20% for floor 15 / total 40.
  - The chosen-rule null figures are a share of shown verdicts, and the power figures are a share of all trials.
  - The moderate scenario reproduced exactly: 26% at N=80 and 47% at N=150.
- **D12. The worktree path in a public file.** The standing rules quote `<worktree>`. AGENTS.md § PII forbids deployment paths in tracked files, and `docs/superpowers/` is public. I kept the rule text verbatim as instructed. Before you save the plan, replace the path with `<worktree>`, or ask the foreman whether it may stay. The #1338 plan used plain `PYTHONPATH=src`.
- **D13. No error handling on the page.** A database error propagates as a 500, because `job_outcomes` never swallows errors. The page has no cache.
- **D14. Nothing else needs changing for routing.** `/board/*` needs no `config/` change and no prefix change. The nav's Board item already highlights on the `/board/` prefix (`_nav.html` line 9). The router is registered with `_guard` only (no `_htmx`, because the route is GET-only). The HTMX inventory test scans only unsafe methods, so no classification is needed; Task 4 runs it to confirm.

## Rules for every task

- Do NOT run the full test suite, mutation runs or test shards locally; they need a foreman slot. Run focused tests only (`uv run pytest tests/<file>.py -q`), in the foreground. CI's serial suite is the gate.
- Delete nothing except your own named scratch files. No `rm` by glob. No shared scratch. Reviewers are read-only except for their own named scratch.
- Never `git add -A`; add files by name. No client, instance or business names in any text.
- The worktree is `<worktree>` (branch `feature/1339-feat-scoring-a-calibration-report-does-a-higher-sc`). The venv's editable install points at the main checkout's `src`, so tests must run with `PYTHONPATH=<worktree>/src` (or `uv sync --extra dev` inside the worktree first) and assert `findajob.__file__` is under the worktree.

How every test command in this plan runs:
- Run from the worktree root, prefixed with `PYTHONPATH=<worktree>/src`.
- Before the first test of a session, run `PYTHONPATH=<worktree>/src uv run python -c "import findajob; print(findajob.__file__)"`. Expect a path under `<worktree>/src/`. Stop if it is not.
- Commits use conventional messages and end with the attribution lines your session supplies.

## Goal and scope

**Goal.** Answer one question for the job seeker in plain words, from findajob's own records: do the jobs findajob scored higher lead to more interviews?
- A new lower-layer module, `findajob.calibration`, holds two things:
  - A **pure** `calibration_bands(rows, params=CalibrationParams())` over `(score, outcome)` pairs. It does no database or config read. The #1331 harness calls it on made-up data.
  - An in-instance reader, `score_check(conn)`, built on `findajob.outcomes.job_outcomes`. It bands the decided jobs by `relevance_score` (used by the page), and also by `llm_relevance_score` and the frozen would-score (`llm_relevance_score + shadow_adjustment`). The last two are for #1331 and the switch-on check (spec §7.3), never for the page.
- A new read-only page, `GET /board/score-check/`, linked from the board's dashboard. It leads with one sentence and puts the numbers under a collapsed Details.

**Not in scope:**
- Any would-score, LLM-score or learning-trial content on the page (operator ruling: nothing of the trial appears on the board while it is in shadow).
- The #1331 harness itself.
- Any switch-on.
- Any write route, migration, LLM call, `cost_log` row or notification.
- Caching.
- A board-tab entry for the page. It is linked from the dashboard only.

**One PR. No `migration-required` label, no schema, config, crontab, mount or compose change.**

## Code shape (contract shared by all tasks)

`src/findajob/calibration.py`. It imports only `findajob.outcomes` and `findajob.timeutil`. It must never import `scoring_loop`, because the would-score is computed from the two columns.

```python
OFFER = "offer"; INTERVIEW = "interview"; NO_INTERVIEW = "no_interview"
OUTCOMES = frozenset({OFFER, INTERVIEW, NO_INTERVIEW})
Verdict = Literal["yes", "no_clear_difference", "opposite", "not_enough"]

@dataclass(frozen=True)
class CalibrationParams:            # shared with the #1331 harness
    band_labels: tuple[str, ...] = ("6 or lower", "7", "8", "9–10")
    band_starts: tuple[int, ...] = (7, 8, 9)   # <7 → 0, 7 → 1, 8 → 2, ≥9 → 3
    min_band_jobs: int = 5
    min_total_jobs: int = 30
    min_total_interviews: int = 5
    z_critical: float = 1.96
    no_reply_days: int = 30
    # __post_init__: len(labels) == len(starts) + 1; starts strictly increasing;
    # z_critical > 0; the four ints >= 1. ValueError otherwise.

def band_index(score: int, params: CalibrationParams = ...) -> int   # bisect_right(band_starts, score)
def trend_z(bands: Sequence[tuple[int, int]]) -> float              # (jobs, interviews) per readable band; weights 0..m-1

@dataclass(frozen=True)
class Band:
    label: str; index: int; jobs: int; interviews: int; offers: int; readable: bool
    interview_rate: float | None   # property; None when jobs == 0 (interviews include offers)
    offer_rate: float | None       # property

@dataclass(frozen=True)
class Bands:
    bands: tuple[Band, ...]; jobs: int; interviews: int; offers: int
    z: float | None                # None when verdict == "not_enough"
    verdict: Verdict

def calibration_bands(rows: Iterable[tuple[int, str]], params: CalibrationParams = CalibrationParams()) -> Bands

@dataclass(frozen=True)
class DecidedJob:
    job_id: str; outcome: str
    relevance_score: int | None; llm_relevance_score: int | None; would_score: int | None

@dataclass(frozen=True)
class DecidedSet:
    decided: tuple[DecidedJob, ...]  # sorted by job_id
    waiting: tuple[str, ...]         # job ids, sorted

def decided_jobs(conn, *, now: datetime | None = None, params=CalibrationParams()) -> DecidedSet

@dataclass(frozen=True)
class ScoreCheck:
    relevance: Bands; llm_score: Bands; would_score: Bands; waiting: int

def score_check(conn, *, now: datetime | None = None, params=CalibrationParams()) -> ScoreCheck
```

Verdict rule inside `calibration_bands`:
1. Readable bands are the bands with `jobs >= min_band_jobs`.
2. If fewer than 2 bands are readable, or total jobs (all bands) `< min_total_jobs`, or total interviews (all bands) `< min_total_interviews`, the verdict is `not_enough` and `z = None`.
3. Otherwise `z = trend_z([(b.jobs, b.interviews) for b in readable])`. The verdict is `yes` if `z >= z_critical`, `opposite` if `z <= -z_critical`, else `no_clear_difference`.

`trend_z` returns `0.0` when the total is 0, when interviews are 0 or equal the total, or when the variance is ≤ 0. Formula (Cochran-Armitage, as simulated):
- `p = K/N`
- `T = Σ w·(k − n·p)`
- `V = p(1−p)·(Σ w²n − (Σ wn)²/N)`
- `z = T/√V`

## Review groups

- **Review A:** Tasks 1–2 (the pure core and the null-error property).
- **Review B:** Task 3 (the reader).
- **Review C:** Task 4 (the page, the link and the route tests).
- **Review D:** Tasks 5–6 (the experiments doc, the other docs, final verification).

One Opus review per group, after the group's last commit.

## Tasks

### Task 1: the pure core: params, bands, trend test, verdict (Review A)

- **Files:** new `src/findajob/calibration.py` (pure part only: constants, `CalibrationParams`, `band_index`, `trend_z`, `Band`, `Bands`, `calibration_bands`, `__all__`, module docstring); new `tests/test_calibration_bands.py`.
- **Steps (failing tests first):**
  - [ ] `test_params_defaults`: labels `("6 or lower", "7", "8", "9–10")`, starts `(7, 8, 9)`, 5, 30, 5, 1.96, 30.
  - [ ] `test_params_reject_bad_shapes`: three labels with three starts, starts `(7, 7, 9)`, `z_critical=0`, and `min_band_jobs=0` each raise `ValueError`.
  - [ ] `test_band_index_edges`: 1→0, 6→0, 7→1, 8→2, 9→3, 10→3.
  - [ ] `test_offer_counts_as_interview` (settled decision 3 pin):
    - `[(9, "offer")]` gives band 3 `interviews == 1` and `offers == 1`.
    - `[(9, "interview")]` gives `offers == 0`.
    - `[(8, "offer"), (8, "interview"), (8, "no_interview")]` gives `interviews == 2`, `offers == 1`, `interview_rate == 2/3` and `offer_rate == 1/3`.
  - [ ] `test_band_readable_floor`: 4 jobs at score 7 is not readable; 5 jobs is readable.
  - [ ] `test_trend_z_reindexes_over_readable_bands` (D5 pin). Rows:
    - score 5 × 10 (1 interview), score 7 × 3 (1 interview), score 8 × 12 (3 interviews), score 9 × 10 (5 interviews).
    - Assert `jobs == 35` and `interviews == 10`, so the totals include the unreadable band 7.
    - Assert band 7 is not readable.
    - Assert `z == pytest.approx(1.98934, abs=1e-4)` and `verdict == "yes"`.
    - Also assert `trend_z([(10, 1), (12, 3), (10, 5)]) == pytest.approx(1.98934, abs=1e-4)`.
    - A comment notes that original band indices would give 1.888, which is `no_clear_difference`.
  - [ ] `test_trend_z_degenerate`: `[(10, 0), (10, 0)]` gives 0.0; `[(10, 10), (5, 5)]` gives 0.0; `[(10, 3)]` gives 0.0.
  - [ ] `test_not_enough_gates`. Each case gives `not_enough` and `z is None`:
    - 40 jobs all at score 9 with 10 interviews (one readable band).
    - 29 jobs (score 5 × 14 with 0 interviews, score 9 × 15 with 5 interviews).
    - 40 jobs with 4 interviews (score 5 × 20 with 0, score 9 × 20 with 4).
  - [ ] `test_verdict_exactly_at_the_gates`: score 5 × 15 (0 interviews) and score 9 × 15 (5 interviews) give `yes`, `z ≈ 2.44949`.
  - [ ] `test_opposite_and_no_clear_difference`:
    - The mirror case (score 5 × 15 with 5 interviews, score 9 × 15 with 0) gives `opposite`, `z ≈ −2.44949`.
    - Score 5 × 15 with 3 and score 9 × 15 with 3 gives `no_clear_difference`, `z == 0.0`.
  - [ ] `test_z_critical_is_inclusive`: compute `z` for the gates case, then call again with `CalibrationParams(z_critical=z)`. The verdict is `yes`.
  - [ ] `test_rejects_bad_rows`:
    - outcome `"employer_rejection"` raises `ValueError` (that word belongs to the reader, not the pure layer);
    - score `True`, `None` and `7.0` each raise `TypeError`.
  - [ ] `test_empty_rows`: four bands, each with 0 jobs, not readable, rates `None`; verdict `not_enough`.
  - [ ] `test_order_does_not_matter`: shuffled rows (seeded) give an equal `Bands`.
  - [ ] `test_calibration_imports_stay_low`. AST-parse `src/findajob/calibration.py`:
    - its `findajob.*` imports are a subset of `{"findajob.outcomes", "findajob.timeutil"}`;
    - `src/findajob/outcomes.py` does not import `findajob.calibration`, so there is no cycle.
  - [ ] Implement until all pass. The module docstring says: pure core, no database, config or LLM; the harness calls it on made-up data; the reader is the only database part; nothing writes.
- **Verification:** `PYTHONPATH=<worktree>/src uv run pytest tests/test_calibration_bands.py -q` reports all passing. `uv run mypy src/findajob/calibration.py` is clean.
- **Commit:** `feat(scoring): calibration_bands, a pure score-vs-interview trend check (#1339)`. Body: the bands, the Cochran-Armitage trend over readable bands, the gates, and that offers count as interviews.

### Task 2: the null-error property and a power check (Review A)

- **Files:** `tests/test_calibration_bands.py`.
- **Generator** (module-level helper in the test; the RNG must be used in exactly this order, or the measured figures below will not hold):
  ```python
  MIX = (0.10, 0.30, 0.35, 0.25)
  SCORES = (5, 7, 8, 9)
  def _trial(rng, n_jobs, rates):
      rows = []
      for _ in range(n_jobs):
          b = rng.choices(range(4), MIX)[0]
          rows.append((SCORES[b], "interview" if rng.random() < rates[b] else "no_interview"))
      return rows
  ```
  One `random.Random(1339)` per cell. 300 trials per cell.
- **Steps:**
  - [ ] `test_flat_rate_wrong_verdicts_stay_rare` (settled decision 5). The cells are rate `(0.10,)*4` and `(0.20,)*4` × N 80 and 150. For each cell:
    - `shown = trials − not_enough`;
    - assert `shown >= 250`, so the test is never vacuous;
    - assert `(yes + opposite) / shown <= 0.10`.
    - Planning measured 6.9%, 3.7%, 6.0% and 5.3% on 274/298/300/300 shown verdicts.
    - If your numbers differ, the verdict logic differs from the contract above. Fix the code; do not change the seed.
  - [ ] `test_strong_trend_is_found`: rates `(0.03, 0.08, 0.15, 0.30)`, N=150, seed 1339, 300 trials.
    - assert `yes / 300 >= 0.75` (measured 86.7%);
    - assert `opposite == 0`.
    - This proves the null test is not passing because the rule never answers.
  - [ ] Wrap both tests' bodies with `time.perf_counter()` and assert under 10 s. Planning ran them in about 1 s.
- **Verification:** the Task 1 command still reports all passing, in a few seconds.
- **Commit:** `test(scoring): pin the calibration verdict's null error rate on made-up data (#1339)`

### Task 3: the in-instance reader (Review B)

- **Files:** `src/findajob/calibration.py` (add `DecidedJob`, `DecidedSet`, `decided_jobs`, `ScoreCheck`, `score_check`); new `tests/test_calibration_reader.py`.
- **Reader design:**
  1. `outcome_by_job` comes from `job_outcomes(conn)`. Per job it is `offer` if an offer record exists, else `interview` if an interview record exists, else `no_interview` (an employer rejection alone). That is D4.
  2. One SELECT over real jobs (`REAL_JOB_SQL`, alias `j`) returns `j.id, j.stage, j.relevance_score, j.llm_relevance_score, j.shadow_adjustment, j.stage_updated, j.updated_at`.
     - The WHERE clause is: `j.stage = 'applied' OR j.stage IN ('interview','offer','not_selected') OR EXISTS (stage audit row whose old_value or new_value is in ('interview','offer','not_selected'))`. This is the same candidate predicate `outcomes._OUTCOMES_SQL` uses, written out locally because `_OUTCOME_STAGES_SQL` is private.
     - Python then keeps only `id in outcome_by_job` or `stage == 'applied'`.
  3. A second SELECT reads stage audit rows for the `stage == 'applied'` jobs without an outcome: `job_id, old_value, new_value, changed_at`, ordered by `job_id, changed_at, id`. It may use the same WHERE over `jobs` joined to `audit_log`; do not use `json_each`, which the codebase does not use.
  4. Each such job's applied date is replayed per D1:
     - set on the first `new='applied'` row when none stands;
     - cleared on `old='applied' AND new ∈ PRE_INTERVIEW − {"applied"}`;
     - parsed with `parse_utc`.
     - With no `→applied` row at all, fall back to `parse_utc(stage_updated)`, then `parse_utc(updated_at)` (D2).
  5. Classification:
     - a job with an outcome is decided with that outcome;
     - else (stage `applied`) a date with `now − applied_at >= timedelta(days=params.no_reply_days)` is decided `no_interview`;
     - else (a later date, or no date) the job is waiting.
  6. The would-score is `llm + shadow_adjustment` when llm is not NULL, else `None`.
  7. `now` defaults to `datetime.now(UTC)`. A naive `now` raises `ValueError`.
  8. `score_check` runs `calibration_bands` three times:
     - over `(relevance_score, outcome)`;
     - over `(llm_relevance_score, outcome)`;
     - over `(would_score, outcome)`;
     - each skipping `None` scores (D6).
     - `waiting = len(waiting)`.
  9. Docstrings say: reads only; the page uses `relevance` only; `llm_score` and `would_score` are measurement data for #1331 and switch-on, never shown (spec §3.8).
- **Test fixture:**
  - `conn` from `init_test_db`, with `_job(conn, jid, stage, **cols)` and `_stage(conn, jid, old, new, at, by="system")` copied from `tests/test_outcomes.py`.
  - `NOW = datetime(2026, 11, 29, 12, 0, tzinfo=UTC)`.
  - `_ago(days, seconds=0)` returns a naive `"YYYY-MM-DD HH:MM:SS"` string.
  - Every call passes `now=NOW`. Assertions read `decided_jobs(...).decided` as `(job_id, outcome)` pairs, and `.waiting`.
- **Steps (failing tests first):**
  - [ ] `test_interview_is_decided_interview`
  - [ ] `test_offer_from_applied_is_decided_offer`: `applied→offer` only. Outcome is `offer`, and `score_check(...).relevance` counts it as 1 interview and 1 offer.
  - [ ] `test_rejection_after_interview_counts_as_interview`
  - [ ] `test_rejection_before_interview_is_no_interview`
  - [ ] `test_thirty_days_without_reply_is_no_interview`:
    - applied at `_ago(30)` is decided `no_interview`;
    - a second job applied at `_ago(30) + 1 s` (that is, 29 d 23 h 59 m 59 s ago) is waiting only.
  - [ ] `test_in_flight_counts_only_as_waiting`: applied `_ago(10)`.
    - it is not in `decided`, and it is in `waiting`;
    - `score_check` gives `relevance.jobs == 0` and `waiting == 1`.
  - [ ] `test_withdrawn_before_outcome_is_excluded`:
    - `applied` at `_ago(60)`, then `applied→withdrawn`, and a second job with `→withdrawn_fallback`;
    - neither is in `decided` or `waiting`.
  - [ ] `test_withdrawn_after_interview_counts_interview`
  - [ ] `test_synthetic_and_dupe_never_count`:
    - a synthetic job applied `_ago(60)`, a synthetic job at interview, a dupe (`dupe_of='x'`) applied `_ago(60)`, and a synthetic job applied `_ago(5)`;
    - none is in `decided`, and none is in `waiting`.
  - [ ] `test_un_applied_job_is_excluded`:
    - `→applied` at `_ago(60)`, then `applied→materials_drafted` (`by="web_un_apply"`) 30 s later;
    - the stage is `materials_drafted`, and the job is excluded.
  - [ ] `test_reapply_after_un_apply_dates_from_the_reapply` (D1):
    - `→applied` at `_ago(60)`, un-apply 30 s later, then `→applied` at `_ago(10)`, stage `applied`;
    - the job is waiting. A comment notes that the board's MIN would decide it.
  - [ ] `test_restore_into_applied_does_not_redate` (D1):
    - `→applied` at `_ago(60)`, `applied→not_selected` at `_ago(50)`, `not_selected→applied` at `_ago(5)`, stage `applied`;
    - the job is decided `no_interview`, because `job_outcomes` cancels the rejection and the date stays 60 days ago.
  - [ ] `test_applied_without_audit_row_falls_back` (D2):
    - `stage_updated=_ago(40)` is decided;
    - `stage_updated=None` with `updated_at=_ago(40)` is decided;
    - both `None` gives waiting;
    - `stage_updated=_ago(5)` gives waiting.
  - [ ] `test_regenerate_from_interview_still_counts` (D3): `applied→interview`, then `interview→prep_in_progress`, stage `prep_in_progress`. The job is decided `interview`.
  - [ ] `test_other_stage_without_outcome_is_excluded` (D3):
    - stage `rejected` with `→applied` at `_ago(60)`;
    - stage `materials_drafted` after `applied→prep_in_progress→materials_drafted`;
    - both are excluded.
  - [ ] `test_scores_and_would_score` (D6):
    - relevance 8, llm 9, `shadow_adjustment=-2` gives would 7;
    - a second decided job with llm `None` gives would `None`;
    - `score_check`: `relevance.jobs == 2`, `llm_score.jobs == 1`, `would_score.jobs == 1`, and the would job sits in band index 1.
  - [ ] `test_null_relevance_score_is_decided_but_not_banded`
  - [ ] `test_iso_timestamps_parse`: an audit `changed_at` of `"2026-10-01T12:00:00+00:00"` is decided, the same as the naive form.
  - [ ] `test_now_defaults_to_current_time`: applied 60 days before the real now, with no `now` passed, is decided.
  - [ ] `test_naive_now_is_refused`: raises `ValueError`.
  - [ ] `test_reader_writes_nothing`: `conn.total_changes` is the same before and after `score_check(conn, now=NOW)`.
- **Verification:**
  - `PYTHONPATH=<worktree>/src uv run pytest tests/test_calibration_reader.py tests/test_calibration_bands.py tests/test_outcomes.py -q` reports all passing.
  - `uv run mypy src/findajob/` is clean.
- **Commit:** `feat(scoring): score_check reads decided applications from findajob's own records (#1339)`. Body: D1–D4 and D6 in one line each.

### Task 4: the page, the board link and the route tests (Review C)

- **Files:**
  - new `src/findajob/web/routes/score_check.py`;
  - new `src/findajob/web/templates/board/score_check.html`;
  - `src/findajob/web/routes/__init__.py` (import it, and `router.include_router(score_check.router, dependencies=_guard)` next to `filter_proposals`);
  - `src/findajob/web/templates/board/dashboard.html` (the link);
  - new `tests/test_routes_score_check.py`.
- **Route module:**
  - `router = APIRouter()`.
  - Copy constants, exact text:
    - `TITLE = "Do higher scores lead to interviews?"`
    - `HEADLINES: dict[Verdict, str]`, with the four settled sentences.
    - `SCOPE_LINE` = "This counts the jobs you applied to that have an answer: an interview, an offer, a rejection, or no reply after 30 days. It uses only findajob's own records and sends nothing anywhere."
  - Pure helpers:
    - `_pct(k, n) = (200 * k + n) // (2 * n)` (half-up);
    - `band_line(band: Band) -> str`;
    - `waiting_line(n: int) -> str | None`.
  - `band_line` output:
    - for a band that is not readable: `f"Scored {label}: Not enough decided jobs yet"`;
    - otherwise: `f"Scored {label}: {jobs} job[s] with an answer · {i} interview[s] ({pct}%) · {o} offer[s] ({pct}%)"`, singular when the count is 1. Note: "job with an answer", not "jobs".
  - `waiting_line`: `None` for 0, `"Still waiting to hear on 1 application."` for 1, `f"Still waiting to hear on {n} applications."` otherwise.
  - Handler: `@router.get("/board/score-check/", response_class=HTMLResponse)` with `db = Depends(get_db)` (from `findajob.web.routes.materials`).
    - It calls `score_check(db)` and passes **only** `title`, `headline`, `scope_line`, `band_lines` (from `report.relevance.bands`) and `waiting_line` (from `report.waiting`).
    - `report.llm_score` and `report.would_score` are never put in the context.
- **Template:**
  - It `{% extends "base.html" %}`, with `{% block title %}Do higher scores lead to interviews? — findajob{% endblock %}`.
  - The content is wrapped in `<!-- score-check -->` … `<!-- /score-check -->` markers (the slice pattern from `tests/test_materials_learned_note.py`).
  - Inside: `<h1>{{ title }}</h1>`, `<p id="score-check-headline">{{ headline }}</p>`, `<p>{{ scope_line }}</p>`, and `<details><summary>Details</summary><ul>{% for line in band_lines %}<li>{{ line }}</li>{% endfor %}</ul>{% if waiting_line %}<p>{{ waiting_line }}</p>{% endif %}</details>`.
  - Tailwind classes follow `filter_proposals.html`.
  - No `hx-*` attributes, no form, no script. The `<details>` element needs no Alpine.
  - Copy arrives through autoescaped context, so `'` renders as `&#39;`. Tests compare against `html.unescape` of the tag-stripped slice.
- **Dashboard link (D9).** Right after `{% include "board/_tabs.html" %}` in `dashboard.html`, add `<p class="mb-3 text-sm"><a href="/board/score-check/" class="text-sky-800 hover:underline">Do higher scores lead to interviews?</a></p>`. It is unconditional.
- **Test fixture:**
  - `_make_client(tmp_path)` as in `tests/test_routes_filter_proposals.py`: `apply_pending`, a `companies/` dir, `mark_complete`, `create_app`.
  - Seed helpers are relative to `datetime.now(UTC)`.
  - `_page_text(html)` takes the marker slice, removes `class="…"`, strips tags, collapses whitespace and applies `html.unescape`.
  - `_seed_population(conn)` builds 40 decided jobs:
    - relevance 5: 10 jobs, all no reply (`→applied` 60 days ago, stage `applied`);
    - relevance 7: 9 no reply and 1 interview;
    - relevance 8: 9 no reply and 1 interview;
    - relevance 9: 5 no reply, 4 interviews and 1 offer (`applied→offer`).
    - `llm_relevance_score` runs the other way: the 7 interviewed jobs get llm 5, and the 33 no-reply jobs get llm 7, 8 and 9 (11 each). `shadow_adjustment` stays 0.
    - Expected z: relevance about +2.79 (`yes`); llm and would about −4.53 (`opposite`).
- **Steps (failing tests first):**
  - [ ] `test_headlines_are_the_agreed_text`: the four `HEADLINES` values equal the settled sentences character for character (em dashes included). `SCOPE_LINE` and `TITLE` are exact.
  - [ ] `test_band_line_singulars_and_rounding`:
    - `Band(label="8", index=2, jobs=1, interviews=1, offers=1, readable=True)` gives `"Scored 8: 1 job with an answer · 1 interview (100%) · 1 offer (100%)"`;
    - jobs 8, interviews 1, offers 0 gives `"… 8 jobs with an answer · 1 interview (13%) · 0 offers (0%)"` (half-up, D8);
    - 12 jobs, 5 interviews, 1 offer gives `"Scored 9–10: 12 jobs with an answer · 5 interviews (42%) · 1 offer (8%)"`;
    - an unreadable band 7 gives `"Scored 7: Not enough decided jobs yet"`.
  - [ ] `test_waiting_line_forms`: 0 gives `None`; 1 gives `"Still waiting to hear on 1 application."`; 6 gives `"Still waiting to hear on 6 applications."`.
  - [ ] `test_page_on_empty_db_says_not_enough`:
    - status 200;
    - the slice holds the title, the not_enough headline, the scope line, "Details", and four "Not enough decided jobs yet" lines;
    - "Still waiting" is absent.
  - [ ] `test_page_follows_relevance_score_not_the_trial` (the behavioural negative):
    - `_seed_population`;
    - the headline is the `yes` sentence, and the `opposite` sentence ("Not so far") is absent;
    - and, through `score_check(conn)` directly, `llm_score.verdict == "opposite"` and `would_score.verdict == "opposite"`, which proves the hidden data really disagrees.
  - [ ] `test_page_details_rows`: with `_seed_population` plus one job applied 3 days ago, the slice contains exactly:
    - "Scored 6 or lower: 10 jobs with an answer · 0 interviews (0%) · 0 offers (0%)"
    - "Scored 7: 10 jobs with an answer · 1 interview (10%) · 0 offers (0%)"
    - "Scored 8: 10 jobs with an answer · 1 interview (10%) · 0 offers (0%)"
    - "Scored 9–10: 10 jobs with an answer · 5 interviews (50%) · 1 offer (10%)"
    - "Still waiting to hear on 1 application."
  - [ ] `test_page_has_no_trial_words`. On the seeded page's slice, none of these match:
    - `re.compile(r"shadow|would|trial|learn|llm|evidence|adjust|loop", re.I)`;
    - `r"/10"`;
    - `r"\d\.\d"`;
    - `r"(?<![\w])[+\-−]\d"`.
    - The slice is used because `base.html` and `_nav.html` carry `shadow-sm`/`shadow-lg` classes.
  - [ ] `test_page_reads_only_and_calls_no_llm`:
    - monkeypatch `findajob.llm.openrouter.complete` to raise `AssertionError`;
    - record `SELECT COUNT(*)` of `jobs`, `audit_log` and `cost_log`, plus `SELECT group_concat(id||stage, ',') FROM jobs`;
    - GET the page; expect 200, and every value unchanged.
  - [ ] `test_dashboard_links_to_score_check`: GET `/board/dashboard` returns 200 and contains `href="/board/score-check/"` and `Do higher scores lead to interviews?`.
  - [ ] `test_page_needs_onboarding`: an app without `mark_complete` answers GET `/board/score-check/` with 307 and `Location: /onboarding/`.
  - [ ] `test_route_is_get_only`: every route in `findajob.web.routes.router.routes` whose path is `/board/score-check/` has methods `{"GET"}`.
- **Verification:**
  - `PYTHONPATH=<worktree>/src uv run pytest tests/test_routes_score_check.py tests/test_web_htmx_guard.py tests/test_web_board_dashboard.py -q` reports all passing.
  - `test_web_htmx_guard.py` needs no edit: GET routes are not classified.
- **Commit:** `feat(web): a "Do higher scores lead to interviews?" page on the board (#1339)`

### Task 5: the experiments doc and the documentation (Review D)

- **Files:**
  - new `docs/superpowers/experiments/2026-11-29-1339-calibration-stability.md`;
  - `docs/architecture/web-frontend.md`;
  - `docs/architecture/file-map.md`;
  - `docs/architecture.md`;
  - `docs/superpowers/specs/2026-11-29-1337-scorer-learning-loop.md`;
  - `CHANGELOG.md`.
- **Experiments doc sections:**
  - **Question.**
  - **Setup.** The band mix is 10/30/35/25%. N is the number of decided jobs. 4,000 trials per cell. Seed 1 for the old rule, seed 7 for the trend rule. Made-up data only, with no instance data.
  - **Rules compared.**
  - **Results.** The summary table below, then "Raw output" pasted verbatim from one run of the script.
  - **Decision** (the trend rule, |z| ≥ 1.96, floor 5, total 30, ≥5 interviews).
  - **The shipped test** (Task 2's cells and its measured figures, per D10).
  - **Script** (embedded below).
  - **How to run it:** save the block to your own named scratch file outside the repo, run `python3 -I <that file>` in the foreground (about 2–3 minutes), then delete only that file.
  - If the raw output differs from the summary by more than 1 point, stop and report to the foreman. Do not edit the numbers.
- **Summary table** (wrong = yes + opposite; the denominators are stated per D11):

  | Rule | Scenario | N=20 | N=40 | N=80 | N=150 |
  |---|---|---|---|---|---|
  | Old: top vs bottom readable band, ≥1.5× and +10 pts, floor 5, total 15 (**rejected**) | null 10%, wrong, share of all trials | 53% | 47% | 43% | 29% |
  | Old, floor 15 / total 40 | null 10%, wrong, share of all trials | mostly not enough | mostly not enough | 27% | 20% |
  | Trend, \|z\| ≥ 1.96, floor 5, total 30, ≥5 interviews (**chosen**) | null 5/10/20%, wrong, share of shown verdicts | about 5% wherever verdicts are given (range from raw output) | | | |
  | Trend | moderate 5/8/12/20%, "yes", share of all trials | 0% | 9% | 26% | 47% (never "opposite") |
  | Trend | strong 3/8/15/30%, "yes" | 0% | 26% | 60% | 88% |
  | Trend | inverted moderate, "opposite" | 0% | 5% | 22% | 40% (never "yes") |
  | Trend, \|z\| ≥ 2.24 (alternative) | null wrong 2–3%; moderate "yes" | | | 17% | 35% |

- **Script to embed** (cleaned from the planning simulation; it uses the RNG in the same order, so the same seeds reproduce the table):
  ```python
  """Stability of the score-check verdict on made-up data (#1339). Standard library only."""
  import math
  import random
  from collections import Counter

  MIX = (0.10, 0.30, 0.35, 0.25)  # "6 or lower", "7", "8", "9–10"
  SIZES = (20, 40, 80, 150)
  TRIALS = 4000
  SCENARIOS = {
      "null 5%": (0.05,) * 4,
      "null 10%": (0.10,) * 4,
      "null 20%": (0.20,) * 4,
      "moderate": (0.05, 0.08, 0.12, 0.20),
      "strong": (0.03, 0.08, 0.15, 0.30),
      "inverted": (0.20, 0.12, 0.08, 0.05),
  }
  VERDICTS = ("yes", "no_diff", "opposite", "not_enough")


  def draw(rng, n_jobs, rates):
      n, k = [0] * 4, [0] * 4
      for _ in range(n_jobs):
          b = rng.choices(range(4), MIX)[0]
          n[b] += 1
          k[b] += rng.random() < rates[b]
      return n, k


  def trend_z(n, k):
      """Cochran-Armitage z with weights 0..m-1 over the bands given."""
      total, hits = sum(n), sum(k)
      if total == 0 or hits in (0, total):
          return 0.0
      p = hits / total
      w = range(len(n))
      t = sum(wi * (ki - ni * p) for wi, ni, ki in zip(w, n, k))
      swn = sum(wi * ni for wi, ni in zip(w, n))
      v = p * (1 - p) * (sum(wi * wi * ni for wi, ni in zip(w, n)) - swn * swn / total)
      return t / math.sqrt(v) if v > 0 else 0.0


  def trend_rule(n, k, floor=5, total_min=30, min_interviews=5, z_crit=1.96):
      read = [i for i in range(4) if n[i] >= floor]
      if len(read) < 2 or sum(n) < total_min or sum(k) < min_interviews:
          return "not_enough"
      z = trend_z([n[i] for i in read], [k[i] for i in read])
      return "yes" if z >= z_crit else "opposite" if z <= -z_crit else "no_diff"


  def old_rule(n, k, floor=5, total_min=15, ratio=1.5, pts=0.10):
      read = [i for i in range(4) if n[i] >= floor]
      if len(read) < 2 or sum(n) < total_min:
          return "not_enough"
      lo, hi = read[0], read[-1]
      rl, rh = k[lo] / n[lo], k[hi] / n[hi]
      if rh >= max(rl * ratio, rl + pts):
          return "yes"
      if rl >= max(rh * ratio, rh + pts):
          return "opposite"
      return "no_diff"


  def cell(rule, n_jobs, rates, seed, **cfg):
      rng = random.Random(seed)
      return Counter(rule(*draw(rng, n_jobs, rates), **cfg) for _ in range(TRIALS))


  def report(name, rule, seed, scenarios, **cfg):
      print(f"\n## {name} {cfg}")
      for scen in scenarios:
          for n_jobs in SIZES:
              c = cell(rule, n_jobs, SCENARIOS[scen], seed, **cfg)
              shown = TRIALS - c["not_enough"]
              split = " ".join(f"{v} {100 * c[v] / TRIALS:.1f}%" for v in VERDICTS)
              wrong = f"{100 * (c['yes'] + c['opposite']) / shown:.1f}%" if shown else "-"
              print(f"{scen:9} N={n_jobs:<3} {split} | yes+opposite of shown {wrong}")


  report("old rule", old_rule, 1, ["null 10%"])
  report("old rule", old_rule, 1, ["null 10%"], floor=15, total_min=40)
  report("trend rule", trend_rule, 7, list(SCENARIOS))
  report("trend rule", trend_rule, 7, list(SCENARIOS), z_crit=2.24)
  ```
- **The other documentation edits** are listed under Documentation Impact below. Make them in this task.
- **Verification:**
  - `grep -n "score-check" docs/architecture/web-frontend.md docs/architecture/file-map.md docs/architecture.md CHANGELOG.md` finds each file.
  - `grep -rn "/home/" docs/superpowers/experiments/2026-11-29-1339-calibration-stability.md` finds nothing.
  - The PII pre-commit hook passes on commit.
- **Commit:** `docs(scoring): calibration report docs and the verdict stability experiment (#1339)`

### Task 6: final verification (Review D)

- **Steps:**
  - [ ] `uv run ruff check src/ scripts/ tests/`
  - [ ] `uv run ruff format --check src/ scripts/ tests/`
  - [ ] `uv run mypy src/findajob/`
  - [ ] `PYTHONPATH=<worktree>/src uv run pytest tests/test_calibration_bands.py tests/test_calibration_reader.py tests/test_routes_score_check.py tests/test_outcomes.py tests/test_web_htmx_guard.py tests/test_web_board_dashboard.py tests/test_materials_learned_note.py -q`
  - [ ] `git status` shows only the files named in Tasks 1–5. Run `git diff --stat main...` and check the list.
  - [ ] Do not run the full suite. CI's serial suite is the gate.
- **Expected:** every command exits 0.
- **Commit:** none, unless a formatter fix is needed: `style: ruff format (#1339)`.

## Documentation Impact

- `docs/architecture/web-frontend.md`: add a short paragraph after "What findajob is learning from your passes (#1337)", titled **"Do higher scores lead to interviews? (#1339)"**. It covers:
  - `GET /board/score-check/` is read-only and linked from `/board/dashboard`;
  - it bands decided applications by `relevance_score` through `findajob.calibration.score_check`;
  - it leads with one sentence and puts the per-band rows under `<details>`;
  - it shows nothing of the learning trial;
  - its copy is pinned by `tests/test_routes_score_check.py`.
- `docs/architecture/file-map.md`:
  - add lines for `src/findajob/calibration.py` (the pure `calibration_bands` + `CalibrationParams` shared with #1331, and the `decided_jobs`/`score_check` reader; it imports only `outcomes` and `timeutil`), `src/findajob/web/routes/score_check.py` (`GET /board/score-check/`), and `src/findajob/web/templates/board/score_check.html`;
  - change the `outcomes.py` line's "read by … #1339" to "read by `scoring_loop.load_history` and `findajob.calibration`".
- `docs/architecture.md`: after the shadow-pass paragraph (around line 116), add two sentences:
  - the read-only `/board/score-check/` page compares interview rates across score bands for decided applications, using `findajob.outcomes`;
  - the same reader also bands `llm_relevance_score` and the frozen would-score as measurement data for #1331 and switch-on; that data is never shown.
- The spec (`docs/superpowers/specs/2026-11-29-1337-scorer-learning-loop.md`):
  - §5.4: add "**Built (#1339).**" with a short note: module `findajob.calibration`; the decided-jobs denominator; bands; offers count as interviews; the trend verdict and its gates; D1–D5 in one line each; a link to the experiments doc.
  - §7.4 table row #1339: append "built".
  - "Decisions made during implementation": add item (m), the applied-date replay (D1), and item (n), re-indexed trend weights (D5).
- `CHANGELOG.md` `[Unreleased]` → `### Added`, in plain language:
  - **"A new page answers 'Do higher scores lead to interviews?'"** (#1339).
  - The entry says: linked from the board; it counts applications with an answer (an interview, an offer, a rejection, or no reply after 30 days); it says yes, no clear difference, or not so far once there are enough answers, and "not enough answers yet" before that; it uses only findajob's own records and sends nothing anywhere.
  - It ends: "No operator step is required. No migration is required: no schema, config, crontab, mount or compose change."
  - No `### Migration required` entry.
- `docs/architecture/board-lifecycle.md`: none. There is no new transition and no write route.
- `AGENTS.md` / `CLAUDE.local.md`: none.
- `README.md` and `docs/getting-started/*`: none. No user doc covers board pages.
- In-code docstrings: the module docstring of `calibration.py` (pure core vs reader, layering, never shown); the docstrings of `score_check` and `decided_jobs` (D1–D4, D6); the route module docstring (read-only, relevance only). Optionally update `outcomes.py`'s docstring line "the calibration report (#1339) joins them by `job_id`" to name `findajob.calibration`.

## Verification gate

- All Task 6 commands are green.
- Optional manual check, if a local app is available: open `/board/dashboard`, click "Do higher scores lead to interviews?", see the title, one headline, the scope line and a collapsed Details. Opening Details shows four "Scored …" rows.
- PR opens with no `migration-required` label. CI's serial suite is the gate.

## Self-review checklist

- **Spec / settled-decision coverage:**
  - §5.4 pure `calibration_bands` → Task 1.
  - Reader with relevance, llm and would-score → Task 3.
  - Page → Task 4.
  - Decision 1 (denominator) → Task 3 tests 1–15.
  - Decision 2 (bands) → `test_params_defaults`, `test_band_index_edges`.
  - Decision 3 (offers count as interviews) → `test_offer_counts_as_interview`, `test_offer_from_applied_is_decided_offer`.
  - Decision 4 (verdict) → Task 1 verdict tests, and `test_trend_z_reindexes_over_readable_bands`.
  - Decision 5 (null error) → Task 2.
  - Decision 6 (code shape, layering, nothing of the trial on the page) → `test_calibration_imports_stay_low`, `test_page_follows_relevance_score_not_the_trial`, `test_page_has_no_trial_words`.
  - Decision 7 (GET only, no writes, no LLM, linked, user-reachable) → `test_route_is_get_only`, `test_page_reads_only_and_calls_no_llm`, `test_dashboard_links_to_score_check`, `test_page_needs_onboarding`.
  - Decision 8 (copy) → `test_headlines_are_the_agreed_text`, `test_band_line_singulars_and_rounding`, `test_waiting_line_forms`, `test_page_details_rows`.
  - §11.4 (`job_outcomes` shape and the highest outcome) → D4 tests.
  - Spec §3.8 (no trial on the page) → Task 4 negatives.
- **Placeholder scan:** no `TBD`/`TODO`. The `<worktree>` substitution is the caller's choice (D12).
- **Contract consistency:**
  - `Verdict` literals are the same in `calibration.py` and in `HEADLINES` keys.
  - Outcome words `offer`/`interview`/`no_interview` are used only in the pure layer; the reader maps `employer_rejection` → `no_interview`.
  - `CalibrationParams` field names match between the module, its tests and the experiments doc.
  - Band labels come only from params.

### Critical Files for Implementation

- <worktree>/src/findajob/calibration.py (new)
- <worktree>/src/findajob/outcomes.py (read-only dependency: `job_outcomes`, `REAL_JOB_SQL`, `PRE_INTERVIEW`)
- <worktree>/src/findajob/web/routes/score_check.py (new) and <worktree>/src/findajob/web/templates/board/score_check.html (new)
- <worktree>/src/findajob/web/routes/__init__.py and <worktree>/src/findajob/web/templates/board/dashboard.html
- <worktree>/tests/test_outcomes.py (fixture helpers to copy) and <worktree>/tests/test_materials_learned_note.py (the marker-slice pattern)
