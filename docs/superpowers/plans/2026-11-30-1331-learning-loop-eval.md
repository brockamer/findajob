# Plan: prove the learning loop on made-up data, before and after (#1331)

> **For agentic workers:** execute this plan with `superpowers:subagent-driven-development`. One implementer subagent per task, then one review per review group. No task runs a paid LLM call. The two paid steps (G1, G2) are run by the worker after Task 7 and the PR's green CI, each only after its own foreman approval. The PR opens after Task 7 and is held: G1 and G2 commit onto it, and it merges after G2 and the final whole-branch review.

**Goal.** Measure, on made-up data only, whether findajob's rejection-and-outcome history makes its scores better, and publish the result as a dated page, `docs/evals.md`. The same made-up jobs are scored four ways:
1. **No history:** the scorer with an empty history block.
2. **Today's hint:** the scorer with today's rejection-history hint.
3. **The learning trial:** the shadow code replayed over way 1's scores.
4. **Hint plus trial:** the shadow code replayed over way 2's scores.

One documented command states its cost before any call, runs the passes and writes the results. M2's core deliverable.

**Architecture.**
- New package `src/findajob/evals/` with four modules:
  - `stats`: pure verdict maths.
  - `made_up_data`: generator and loader for the tracked data.
  - `learning_loop`: the harness.
  - `report`: summary and page renderer.
- An entry-point shim, `scripts/eval_learning_loop.py`. It points `JSP_BASE` at a new scratch folder **before** any `findajob` import.
- Tracked made-up data in `evals/learning_loop/`: templates, generated jobs, scripted history, the golden hint text, a fixture base, and dated results files.
- The LLM passes go through the unchanged `scoring.score_job`. The code passes go through the unchanged `scoring_loop.shadow_adjustment`. Calibration goes through the unchanged `calibration.calibration_bands`.

**Tech stack.** Python 3.12, standard library plus PyYAML (already a dependency). Uses SQLite only for a scratch database. Pytest. No new dependency.

**Spec.** [`docs/superpowers/specs/2026-11-29-1337-scorer-learning-loop.md`](../specs/2026-11-29-1337-scorer-learning-loop.md): §5.1, §5.2, §5.4, §7.3, §8.2 and §11. **Issue:** #1331. **Builds on:** #1337, #1338, #1339 (all merged).

## Drift (spec and docs against the code at HEAD `96ccf3c`)

1. **`complete()` writes no `cost_log` row.**
   - AGENTS.md § Cost Tracking Is Native says `complete()` "writes `cost_log.cost_usd`". The code has no `cost_log` write or `log_call` anywhere in `src/findajob/llm/openrouter.py:188-433`. Callers write the row through `findajob.cost_tracking.log_call`.
   - This harness never calls `log_call`, so no `cost_log` row is written anywhere. It also never reads one.
   - AGENTS.md is left as it is in this PR; that is the foreman's call.
2. **`JSP_BASE` has to be set before the first `findajob` import.**
   - Spec §5.2 step 1 says that setting `JSP_BASE` means "`score_job` then reads no instance config". That holds only if the variable is set before the first `findajob` import.
   - `BASE` is fixed at import (`src/findajob/paths.py:49-51`). These module constants are built from it at import:

     | Module | Constants |
     |---|---|
     | `scoring.py:23-24` | `DB_PATH`, `SCHEMA_PATH` |
     | `config_loader.py:25-34` | every config path |
     | `location_gate.py:58` | `_TARGET_LOCATIONS_PATH` |
     | `audit.py:51` | `LOG_PATH` |
     | `spend_ceiling.py:45` | `_DB_PATH` |
     | `notifications/ntfy.py:29-30` | `DB_PATH`, `LOG_PATH` |

   - The shim therefore sets the variable first, and the harness refuses to run otherwise (Task 4).
3. **The scratch base needs two more files than §5.2 lists.**
   - `score_job` also reads `$BASE/config/scoring_schema.json` (`scoring.py:24`, used at `:273`).
   - `complete()` reads `$BASE/config/roles/job_scorer.md`, through `_load_role` → `roles_dir_for` → `default_config_dir()` (`openrouter.py:869-890`, `model_resolver.py:150-175`).
   - The harness copies both from the tracked `config/` at run time, so the hashed role file is the shipped one.
4. **The hint's exclusions are inline SQL, not a constant.**
   - They are `NOT IN ('Stale/Closed', 'Already Applied', 'Other')` plus the synthetic filter, in `scoring._feedback_clusters` (`scoring.py:96-97`).
   - Spec §3.2 says the harness builds arm 2's block "without touching a database". This plan instead seeds `feedback_log` in the scratch database and calls the real `_feedback_clusters`, so the exclusions are the hint's own and cannot drift (D8).
5. **A model-unavailable failure can send a phone notification.**
   - `complete()` calls `_note_model_unavailable` (`openrouter.py:1012-1066`), which calls `notifications.ntfy.send` (`:1032`, `:1049`).
   - The topic comes from `NTFY_TOPIC` in the environment, or from `data/.env` under `BASE` (`ntfy.py:49-71`).
   - The shim removes `NTFY_TOPIC`, and the scratch base has no `data/.env`. Any notification row lands in the scratch database only.
6. **Minor: §1.1's line citations for `scoring.py` are stale.** For example, "`:89-96`" is now `:92-99`. The text there describes the pre-PR-1 state; no change is needed.

## Global Constraints (verbatim from the spec, or from code where noted)

- **Two LLM passes** (§5.2): arm 1 `feedback_block=""`; arm 2 `feedback_block=format_feedback_block(clusters)`, the clusters from the scripted history "with the hint's own exclusions". Arm 3 makes no LLM call. The derived arm "costs nothing", "counts the history twice by construction, and the results page says so". D9 adds an optional third pass: arm 1 scored again.
- **Cost** (§5.2): "The pre-run figure is labelled an estimate." "The actual figure is the sum of `CompletionResult.cost_usd`." "Only a scratch database is written, never an instance's `cost_log`."
- **Record** (§5.2 step 6): "`LOOP_VERSION`, `LoopParams`, the corpus size, the scorer model and the hash of the role file."
- **Made-up data** (§5.2):
  - "at least 500 made-up titles, skewed toward the made-up candidate's field … covering more than one field";
  - "the scripted history uses jobs separate from the scored set";
  - "it includes a target title with mixed rejects and advances";
  - "any tuning of `LoopParams` uses a held-out part".
- **`LOOP_VERSION = "outcome-v1"`** (`scoring_loop.py:67`).
- **`LoopParams()` defaults** (`scoring_loop.py:172-205`): θ 0.6, half-life 180 days, k 4.0, strong n/share/R 3/0.85/2.5, mild n/share/R 2/0.75/1.2, company mild/strong C 0.75/1.5, max total drop 2, floor 2, high base 9, high floor 7, max neighbours 5, `w_interview` 2.0, `w_offer` 3.0, `w_interview_rejected` 1.5, `date_by_outcome` True.
- **Outcomes** (§11.2 rule 5): "An outcome whose `job_id` has no advance record is ignored … The harness must script an advance next to each outcome."
- **Default scopes** (§3.3; `config_loader.py:473-484`):

  | Labels | Scope |
  |---|---|
  | `Not relevant`, `Skills Mismatch`, `Low Fit Score` | `role` |
  | `Company Not a Fit` | `company` |
  | `Geography`, `Compensation`, `Company passed`, `Stale/Closed`, `Already Applied`, `Other` | `none` |

- **Target-role cap** (§3.5 step 6; `scoring_loop.py:512-516`): for a target title, `role_delta = max(role_delta, −1)`, and 0 when `A > 0`. The company delta still applies (`:537`).
- **Dashboard floor: 7** (§1.4). Only a base of 7 or 8 can fall below 7 under the defaults, because `would >= 7` when `base >= 9` (`scoring_loop.py:537-541`).
- **Calibration** (`calibration.py:61-87`): `DEFAULT_PARAMS`, band labels `("6 or lower", "7", "8", "9–10")`, a band readable at 5 jobs, gates at 30 jobs and 5 interviews, z 1.96.
- **Switch-on entry** (§7.3): "#1331 has published results where arm 3 (or the hint-plus-code arm) beats arms 1 and 2 on label agreement, and does not lower the target-title case." This plan publishes numbers only. It switches nothing on.
- **No instance data anywhere** (issue #1331): no instance database, `cost_log`, config, `data/.env` or logs are read or written. In particular, `cost_rollups.role_use_estimate` (`cost_rollups.py:288`) reads `cost_log` and is not used.

## Review Focus (the five untested failure modes most likely to bite)

1. **The scratch folder is not really used.**
   - A `findajob` import runs before `JSP_BASE` is set, so events, config, notifications or the spend gate point at the checkout or an instance.
   - Tests (Task 4): `test_shim_points_findajob_at_scratch` (subprocess); `test_main_refuses_when_base_is_not_scratch`; `test_shim_refuses_if_findajob_already_imported`.
2. **Arm 2 silently equals arm 1.**
   - The hint block is empty, or built from the wrong rows (scored jobs, employer rejections, the housekeeping reasons).
   - Tests (Task 3): `test_hint_block_matches_golden`; `test_hint_excludes_housekeeping_reasons`; `test_run_refuses_empty_hint`.
3. **Arm 3 is not reproducible, or it leaks.**
   - It might use the wall clock instead of the history's fixed `now`, read labels, or count scored jobs as history.
   - Tests (Tasks 2 and 3): `test_history_jobs_are_separate`; `test_code_arm_uses_history_now`; `test_code_arm_replays_identically`; `test_code_arm_never_reads_labels`.
4. **A paid call happens outside the gate, or the cap is overrun.**
   - Tests (Task 4): `test_estimate_calls_nothing`; `test_run_needs_max_usd`; `test_budget_never_starts_a_call_past_the_cap`; `test_sample_run_never_writes_tracked_files`.
5. **A null difference reads as a win.**
   - Two ways it happens: similar templated jobs are counted as independent; or blind lowering of a pool of mostly poor fits is counted as learning.
   - Tests (Task 1): `test_null_false_win_rates`; `test_control_matters_on_a_poor_pool`; `test_lowering_verdict_needs_the_control`.

## Decisions made in planning (send to the foreman)

The spec did not settle these. Each is pinned by the named test.

- **D1. Metric: agreement at the 7 line.**
  - A score is right when a good-fit job scores 7 or more, or a poor-fit job scores 6 or less.
  - The page also shows two error counts: poor fits shown (7 or more) and good fits hidden (6 or less). Lowering can only fix the first and only cause the second.
  - Why the 7 line:
    - It is what the user sees: the dashboard floor.
    - The code's change is bounded at −2, so it matters only where it crosses the line.
    - It reads in plain words.
  - Rejected:
    - A rank metric such as AUC: not what the user sees.
    - Error against a target score: labels are fit / poor, not numbers.
  - Pinned by `test_is_right_at_the_line` and `test_arm_summary_counts`.
- **D2. Paired test: a sign test on family totals (a McNemar test adjusted for groups).**
  - Every arm scores the same jobs, so only jobs that change sides count.
  - Templated jobs from one family are scored alike, so the unit is the family. Per family, `d_f = Σ(right in new) − Σ(right in base)`.
  - Over families with `d_f ≠ 0`, `z = Σ d_f / √Σ d_f²`.
  - Verdict:
    - "better" at z ≥ 1.96;
    - "worse" at z ≤ −1.96;
    - "not_enough" with fewer than 10 differing families.
  - Row-level exact McNemar is rejected because it assumes independent jobs.
  - Pinned by `test_family_z_examples` and `test_null_false_win_rates`.
- **D3. A random-lowering control for the code arms.**
  - A code arm counts as "better" against its base only if two things hold:
    - the D2 test says better;
    - the jobs it moved below 7 were poorer fits than the base's 7-and-8 pool, with z ≥ 2.58 one-sided on the per-family excess `Σ_moved (poor − q)`. `q` is the poor share of the pool.
  - Otherwise the verdict is "not_beyond_random".
  - The same control applies to "trial against today's hint", using the trial-against-no-history excess.
  - The sample-size check (Task 1) shows why the control is needed: without it, blind lowering of a poor-heavy pool is called "better" in about 10% of trials. With the control at 1.96 it is about 5.8%; at 2.58 it is about 1.6%, with almost no loss of power in the standard scenario.
  - Pinned by `test_control_matters_on_a_poor_pool` and `test_lowering_verdict_needs_the_control`.
- **D4. Corpus size rule.**
  - Take the smallest number of test families at which "code helps" gives "trial better than both" in at least 80% of trials at run-to-run spread 0.5 (about 9.5% of jobs change sides between two runs). Every null cell must stay at or below 3%.
  - Planning measured 84% at 150 families. 500 titles is a floor, not the size.
  - Built: 190 families × 8 jobs = 1,520 scored jobs. 157 test families (1,256 jobs) and 33 tune families (264 jobs). Plus about 194 history jobs, so the title corpus holds about 1,714.
  - **These figures are planning estimates** from the plan-drafting run, not yet on record. Task 1's experiments doc must reproduce them with the embedded script. If a measured figure misses its test threshold, stop and report to the foreman before Task 2 starts; Task 2's family count follows the doc, not this line.
  - Pinned by `test_split_sizes` and `test_corpus_title_count`.
- **D5. Labels: one per family, from its segment.**
  - The segments are frozen in `templates.yaml` before any paid run.
  - "Fit" means: the made-up candidate, knowing what their history shows, would want this job on their list.
  - Some poor fits look right on paper and only the history reveals them. The page says the size of any difference reflects that mix.
  - Calibration outcomes are drawn once from the labels with seed 1331 and tracked: interview 0.25 for a fit, 0.04 for a poor fit, offer 0.20 of interviews. They are separate from the history's outcomes.
  - Pinned by `test_labels_follow_segments` and `test_outcome_rates`.
- **D6. Generator.**
  - Deterministic from a hand-written `evals/learning_loop/templates.yaml`, seed 1331. Families are role type × specialty, plus a few base titles in other fields.
  - The JDs are assembled from tracked parts.
  - The output is tracked, and a test regenerates it byte-for-byte.
  - Pinned by `test_tracked_data_is_regenerated_exactly`.
- **D7. Where the command lives.**
  - `scripts/eval_learning_loop.py` is a shim over `findajob.evals.learning_loop.main`. Data and results live under `evals/learning_loop/`.
  - That folder is not copied into the image (`Dockerfile:117-126` copies only `src/`, `scripts/`, `config/` and `docs/`), so the command runs from a checkout, not in the container. It exits 3 with a message when the data is missing.
  - The shim is listed as not wrapped in the restore gate's inventory.
  - Pinned by `test_shim_points_findajob_at_scratch` and `tests/test_restore_gate.py`.
- **D8. The hint goes through the scratch database.**
  - The scripted rejects go into the scratch `feedback_log`. Arm 2's block is `format_feedback_block(_feedback_clusters(conn))`, which reuses the hint's own exclusions (Drift 4).
  - The block shows at most six titles per reason, in alphabetical order, each cut to 40 characters (`scoring.py:98`, `:116-121`). So it is golden-tested, and the page says the AI saw only part of the history.
  - Pinned by `test_hint_block_matches_golden`.
- **D9. An optional third pass, `--repeat-arm1`: way 1 scored again.**
  - It measures how far scores move between two runs of the same prompt. The power claim on the page depends on that figure.
  - The probe always uses it. It is recommended for the full run, at +50% cost; the estimate shows both figures.
  - Without it, the page says the movement was not measured.
  - Pinned by `test_power_sentence_variants`.
- **D10. Cost cap.**
  - `--run` requires `--max-usd`. A new call starts only while `spent + in_flight × estimate_per_call + estimate_per_call ≤ max_usd`.
  - The instance's monthly ceiling does not apply: the scratch base has no `config/spend_ceiling.txt`, so `check_call_gate` returns at once (`spend_ceiling.py:153-155`, `config_loader.py:657-671`).
  - The spend appears on the OpenRouter account only.
  - Pinned by `test_budget_never_starts_a_call_past_the_cap`.
- **D11. One made-up candidate.**
  - A registered nurse moving into nurse leadership or clinical education.
  - The corpus covers six fields: nursing 65%, allied health 10%, and education, skilled trades, data and analytics, and nonprofit programs 25% together.
  - All field vocabulary lives in `templates.yaml` and the fixture profile; the Python code carries none. The one-phrase candidate line is the `candidate:` key in `templates.yaml`; `load_data` reads it and the results file carries it, so the page quotes it from there. The generator ignores the key, so it does not move the data hash.
  - Pinned by `test_no_family_title_in_code`.
- **D12. Fixed `now`.** The history's `now` is `2026-11-01T00:00:00+00:00`, stored in `history.json`. Arm 3 and the derived arm never read the wall clock. Pinned by `test_code_arm_uses_history_now`.
- **D13. Page lifecycle.**
  - `docs/evals.md` does not exist until the gated full run.
  - A test ties the page to the latest tracked results file: if no results file exists, the page must be absent.
  - Pinned by `test_tracked_page_matches_latest_results`.
- **D14. The page counts the test split only.**
  - The tune split is scored in the same passes, so a later `LoopParams` tuning experiment replays free.
  - A job with no LLM score in any LLM pass is dropped from every comparison, and the count is reported.
  - Pinned by `test_summary_uses_test_split_only` and `test_job_missing_in_any_llm_pass_is_dropped_everywhere`.
- **D16. A segment where the code can be wrong (`near_miss`).**
  - Without it, every history neighbour of a scored job points the right way by construction, so arm 3 can only win. `near_miss` gives 12 fit families with 2 role-scope rejects on their neighbours and no advance, the way one-off operator rejects look.
  - It takes 12 families from `profile_fit` (38 → 26), so the totals, the split and the nursing share are unchanged.
  - Pinned by `test_code_arm_reaches_the_pattern_jobs` (its `near_miss` line) and `test_segment_counts_and_fields`.
- **D17. The probe samples wide, not deep, and its stop rule is written first.** 1 job from each of 40 families, not 8 from 5, at the same 120 calls. The G2 stop rule is written into the experiments doc before the probe runs. Pinned by G1's steps.
- **D15. Paths in this public plan.** The worktree path is written `<worktree>`, per AGENTS.md § PII.

## Rules for every task

- **No task runs a paid call.** Never pass `--run` to the command, never call `score_job` or `complete()` against the network, and never export an API key in a task. Tests use fake scorers. `--rates` keeps the estimate offline.
- **Tests:** do not run the full test suite, mutation runs or shards locally; they need a foreman slot. Run focused tests only (`uv run pytest tests/<file>.py -q`), in the foreground. CI's serial suite is the gate.
- **Deleting and staging:**
  - Reviewers delete nothing, except their own named scratch files.
  - Implementers use no glob `rm` and no shared scratch.
  - Never `git add -A`; add files by name.
- **Text:** no real names, employers, cities, client, instance or business names in any text.
- **The worktree** is `<worktree>`, branch `feature/1331-eval-prove-the-learning-loop-before-and-after-on-m`.
  - The venv's editable install points at the main checkout's `src`. Run every test with `PYTHONPATH=<worktree>/src`, from the worktree root.
  - Before a session's first test, run `PYTHONPATH=<worktree>/src uv run python -c "import findajob; print(findajob.__file__)"`. Expect a path under `<worktree>/src/`, and stop if it is not.
- **Commits:** conventional messages, ending with the attribution lines your session supplies.
- **The pre-commit PII hook** (`.git/hooks/pre-commit`, untracked) runs on every commit. If it flags a made-up word, replace the word in `templates.yaml` and regenerate. Never use `--no-verify`.

## Review groups

- **Review A:** Task 1 (verdict maths, the sample-size check, the experiments doc).
- **Review B:** Task 2 (templates, generator, tracked data, fixture base). The reviewer reads the full company-stem and city lists by eye for real names.
- **Review C:** Tasks 3–4 (the harness, cost, the CLI and the shim).
- **Review D:** Tasks 5–7 (summary, page, docs, final verification).

One Opus review per group, after the group's last commit.

## Code shape (contract shared by all tasks)

```python
# src/findajob/evals/stats.py — pure, standard library + scoring_loop.LoopParams
Verdict = Literal["better", "worse", "no_clear_difference", "not_beyond_random", "not_enough"]
LINE = 7
Z_CRITICAL = 1.96
CONTROL_Z_CRITICAL = 2.58
MIN_FAMILIES = 10

@dataclass(frozen=True)
class PairRow:
    family: str
    good_fit: bool
    base: int
    new: int

def is_right(score: int, good_fit: bool, *, line: int = LINE) -> bool
def family_diffs(rows: Iterable[PairRow]) -> dict[str, int]               # sorted by family
def family_z(values: Iterable[float], *, min_families: int = MIN_FAMILIES) -> float | None
def paired_verdict(diffs: Iterable[float]) -> Verdict
def pool_scores(params: LoopParams = LoopParams(), *, line: int = LINE) -> frozenset[int]   # {7, 8} at defaults
def lowering_excess(rows: Iterable[PairRow], *, pool: frozenset[int]) -> dict[str, float]
def lowering_verdict(diffs: Iterable[float], excess: Iterable[float]) -> Verdict

# src/findajob/evals/made_up_data.py
SEED = 1331
JOBS_PER_FAMILY = 8
TUNE_EVERY = 5                       # positions 4, 9, 14, … in each segment's seeded family order
EVAL_NOW = datetime(2026, 11, 1, tzinfo=UTC)
P_INTERVIEW_FIT = 0.25
P_INTERVIEW_POOR = 0.04
P_OFFER_GIVEN_INTERVIEW = 0.20
Segment = Literal["profile_fit", "profile_poor", "adjacent", "other_field", "role_pattern",
                  "company_pattern", "near_miss", "counter", "decoy", "target"]
FIT_SEGMENTS = frozenset({"profile_fit", "near_miss", "counter", "decoy", "target"})

@dataclass(frozen=True)
class EvalJob:
    id: str; family: str; title: str; company: str; location: str; jd: str
    field: str; segment: Segment; split: Literal["test", "tune"]
    good_fit: bool; outcome: Literal["offer", "interview", "no_interview"]; target: bool

@dataclass(frozen=True)
class ScriptedHistory:
    now: datetime
    rejects: tuple[RejectRecord, ...]
    advances: tuple[AdvanceRecord, ...]
    outcomes: tuple[OutcomeRecord, ...]
    scopes: Mapping[str, str]
    titles: tuple[str, ...]           # one per distinct history job

@dataclass(frozen=True)
class MadeUpData:
    jobs: tuple[EvalJob, ...]; history: ScriptedHistory; profile_text: str

def data_dir() -> Path                                  # Path(IMAGE_ROOT) / "evals" / "learning_loop"
def generate(templates: Mapping[str, Any], *, seed: int = SEED) -> tuple[tuple[EvalJob, ...], ScriptedHistory]
def write_data(jobs, history, out_dir: Path) -> None   # jobs.jsonl (sorted by id, sort_keys) + history.json (sort_keys, indent=1)
def load_data(src_dir: Path | None = None) -> MadeUpData
def history_for_loop(data: MadeUpData) -> FeedbackHistory
    # FeedbackHistory.from_records(rejects, advances, corpus_titles=[j.title for j in data.jobs] + list(history.titles),
    #     scopes=history.scopes, target_role_text=profile.target_role_text(data.profile_text),
    #     now=history.now, outcomes=history.outcomes)
def data_sha256(src_dir: Path | None = None) -> str     # jobs.jsonl, history.json, hint_block.txt, base/** in sorted path order
def main(argv: Sequence[str] | None = None) -> int      # python -m findajob.evals.made_up_data [--check]

# src/findajob/evals/learning_loop.py
Scorer = Callable[..., tuple[dict[str, object], int, CompletionResult | None]]   # score_job's shape
CHARS_PER_TOKEN = 4
ASSUMED_OUTPUT_TOKENS = 400

def prepare_base(base_dir: Path, *, data: Path, repo_config: Path) -> None
def open_scratch_db(base_dir: Path) -> sqlite3.Connection           # base_dir/data/pipeline.db, apply_pending
def seed_feedback_log(conn: sqlite3.Connection, history: ScriptedHistory) -> int
def hint_block(conn: sqlite3.Connection) -> str                     # format_feedback_block(_feedback_clusters(conn))

@dataclass(frozen=True)
class CodeScore:
    score: int | None; delta: int; status: str

def code_arm(jobs: Sequence[EvalJob], base: Mapping[str, int | None], history: FeedbackHistory,
             *, params: LoopParams = LoopParams()) -> dict[str, CodeScore]

class Budget:
    def __init__(self, *, max_usd: float, per_call_usd: float) -> None
    def reserve(self) -> bool
    def settle(self, cost_usd: float | None) -> None
    @property
    def spent(self) -> float

@dataclass(frozen=True)
class PassResult:
    scores: dict[str, int | None]; models: frozenset[str]; cost_usd: float
    calls: int; failures: int; stopped: bool

def run_llm_pass(jobs: Sequence[EvalJob], *, profile_text: str, feedback_block: str, budget: Budget,
                 scorer: Scorer = score_job, workers: int = 4) -> PassResult

@dataclass(frozen=True)
class Estimate:
    calls: int; passes: int; jobs: int; input_tokens: int; output_tokens: int
    usd: float | None; model: str; price_source: str

def estimate(jobs, *, profile_text: str, hint: str, role_text: str, passes: int, model: str,
             prices: tuple[float, float] | None, price_source: str) -> Estimate
def estimate_text(e: Estimate) -> str
def main(argv: Sequence[str], *, base_dir: Path) -> int

# src/findajob/evals/report.py
ARMS = ("arm1", "arm2", "arm3", "derived")
COMPARISONS = (("arm2", "arm1"), ("arm3", "arm1"), ("arm3", "arm2"), ("derived", "arm2"))
def summarize(results: Mapping[str, Any], *, split: str = "test") -> Summary
def render_page(results: Mapping[str, Any], summary: Summary) -> str
def latest_results(results_dir: Path) -> Path | None    # max over files by results["written_at"]
```

**Results file** (`evals/learning_loop/results/<YYYY-MM-DD>.json`, or `<YYYY-MM-DD>-replay.json`). One JSON object, `sort_keys=True`, `indent=1`, with these keys:
- `schema` (1), `written_at` (aware ISO), `run_date`, `llm_run_date`, `replayed` (bool), `complete` (bool).
- `models` (sorted list of `CompletionResult.model` values), `role_sha256`, `schema_sha256`, `data_sha256`, `app_version` (`findajob.version.findajob_version()`).
- `loop_version`, `loop_params` (`dataclasses.asdict`), `corpus_size` (`FeedbackHistory.corpus_size`).
- `estimate_usd`, `actual_usd`, `calls`, `failures`, `repeat_arm1` (bool).
- `jobs`: a list, sorted by id, of objects with `id, family, split, segment, good_fit, outcome, target, arm1, arm2, arm1_repeat, arm3, derived, arm3_status, derived_status`. Each score is an int or null.

Per-job titles, JDs and labels stay in `jobs.jsonl`; the results file carries ids and scores only.

## Tasks

### Task 1: verdict maths, the sample-size check and its experiments doc (Review A)

- **Files:**
  - new `src/findajob/evals/__init__.py` (docstring only);
  - new `src/findajob/evals/stats.py`;
  - new `tests/test_eval_stats.py`;
  - new `docs/superpowers/experiments/2026-11-30-1331-eval-power.md`.
- **Interfaces:**
  - Consumes: `scoring_loop.LoopParams` (`scoring_loop.py:172-205`).
  - Produces: everything in `stats` above.
- **Algorithm the tests do not fully determine:**
  - `family_z`:
    - drop zero values;
    - return `None` if fewer than `min_families` remain;
    - else return `sum / sqrt(sum of squares)`.
  - `paired_verdict`:
    - `None` gives `not_enough`;
    - `z ≥ 1.96` gives `better`;
    - `z ≤ −1.96` gives `worse`;
    - else `no_clear_difference`.
  - `lowering_verdict`:
    - if `paired_verdict(diffs)` is not `better`, return it;
    - else `family_z(excess) ≥ 2.58` gives `better`, and otherwise (including `None`) `not_beyond_random`.
  - `pool_scores`: the base scores `s` in 7..10 whose lowest would-score is below `line`. The lowest would-score is `max(s − max_total_drop, min(s, floor_score))`, raised to `high_floor` when `s ≥ high_base`.
  - `lowering_excess`:
    - `q` = the poor share of rows whose base is in the pool;
    - per family, the sum over moved rows (`base ≥ 7` and `new < 7`) of `(not good_fit) − q`;
    - `q = 0.0` when the pool is empty.
- **Steps (failing tests first):**
  - [ ] `test_is_right_at_the_line`: (7, fit) and (6, poor) are right; (6, fit) and (7, poor) are wrong.
  - [ ] `test_family_diffs_sums_per_family`: hand-built rows across 3 families give the expected dict, sorted by key.
  - [ ] `test_family_z_examples`:
    - `[1] * 10` gives `z == pytest.approx(math.sqrt(10))`;
    - nine nonzero values give `None`;
    - `[1, -1] * 5` gives `0.0`;
    - zeros are ignored.
  - [ ] `test_paired_verdict_edges`:
    - z exactly 1.96 is `better` (build values whose z is 1.96 by scaling);
    - −1.96 is `worse`;
    - fewer than 10 families is `not_enough`.
  - [ ] `test_pool_scores_defaults`: `LoopParams()` gives `{7, 8}`; `LoopParams(max_total_drop=3)` gives `{7, 8, 9}` minus the high-base guard, which is `{7, 8}`; `LoopParams(max_total_drop=3, high_floor=6)` gives `{7, 8, 9}`, and `LoopParams(max_total_drop=4, high_floor=6)` gives `{7, 8, 9, 10}` (with the default drop of 2, a base of 9 can only fall to 7, so `high_floor=6` alone adds nothing; `scoring_loop.py:537-540`).
  - [ ] `test_lowering_verdict_needs_the_control`:
    - diffs `[2] * 12` (paired `better`) with excess `[0.1, -0.1] * 6` gives `not_beyond_random`;
    - with excess `[1.0] * 12` it gives `better`;
    - with diffs `[-2] * 12` it gives `worse`, whatever the excess.
  - [ ] Copy the sample-size script's generator (below) into the test module as helpers. They build `PairRow`s and call the production `family_diffs`, `lowering_excess`, `paired_verdict` and `lowering_verdict`.
    - Arm 3 is compared with arm 2 using the arm-3-against-arm-1 excess (D3).
    - One `random.Random(1331)` per cell; 150 families; `run_sd` 0.5; 200 trials.
    - The RNG must be used in exactly the script's order, or the figures below will not hold.
  - [ ] `test_null_false_win_rates`. Scenario `null` (hint no help, code blind, poor mean 5.0) and scenario `null, poor pool` (poor mean 7.3). Each of these is "better" in at most 10 of 200 trials:
    - hint against none;
    - trial against none;
    - trial against hint;
    - "wins" (trial better than both).
    - Planning measured: `null` 2 / 0 / 0 / 0; `null, poor pool` 2 / 5 / 4 / 4.
  - [ ] `test_control_matters_on_a_poor_pool`: in `null, poor pool`, the raw paired verdict for trial against none (no control) is `better` in at least 15 of 200 trials. Planning measured 20, so the null test is not passing by accident.
  - [ ] Add one scenario to the script, after the existing five so their cells and RNG order do not change: `"code helps, hurts near misses"`. It is `code helps`, plus a −2 delta on a further 10% of the fit `plain` families, drawn with `rng.random() < 0.10` after the existing delta draw. It models the `near_miss` segment (Task 2). The experiments doc reports its row; no test pins a threshold on it, but the doc says in one line what share of good fits it hides.
  - [ ] `test_power_at_the_chosen_size`: scenario `code helps` gives trial `better` against none in at least 160 of 200 trials, and "wins" in at least 150. Planning measured 187 and 176.
  - [ ] Wrap the three property tests in `time.perf_counter()` and assert under 30 s each. Planning ran all three cells in about 7 s.
  - [ ] Implement `stats.py` until all pass. Module docstring: pure, no database, config or LLM; the family is the unit; the control, and why it exists; a pointer to the experiments doc.
  - [ ] Run the experiments script below in the foreground (about 2–3 minutes): save it to your own named scratch file outside the repo, run it with `python3 -I <file>`, then delete only that file. Write the experiments doc with these sections:
    - **Question**;
    - **Setup** (the constants below, made-up data only, no LLM, no instance data);
    - **Rules compared**:
      - row-level exact McNemar: rejected, because it assumes independent jobs;
      - family test with no control: rejected (raw column);
      - control at 1.96: rejected, because alone it gives about 5.8% false wins on a poor pool, against 1.6% at 2.58;
      - chosen: family test at 1.96 with the control at 2.58;
    - **Results** (the summary table below, then "Raw output" pasted unedited);
    - **Decision** (D4: 150 test families, built 157, with 1,520 jobs in all);
    - **The shipped test** (the cells and figures above);
    - **Probe** (left with the single line "Filled in after the gated probe (G1).");
    - **Script**;
    - **How to run it**.
  - [ ] If any raw-output cell differs from the summary table by more than 1 point, stop and report to the foreman. Do not edit the numbers.
- **Summary table** (run_sd 0.5; share of 300 trials that say "better"; planning measured):

  | Families (test) | Scenario | Hint > none | Trial > none | Trial > none, no control | Trial > hint | Trial wins both |
  |---|---|---|---|---|---|---|
  | 60 | code helps | 1.3% | 9.0% | 14.0% | 9.0% | 9.0% |
  | 100 | code helps | 1.0% | 60.7% | 66.7% | 55.7% | 55.7% |
  | 150 | null | 1.0% | 0.3% | 1.0% | 0.3% | 0.3% |
  | 150 | null, poor pool | 1.7% | 2.3% | 10.0% | 2.0% | 2.0% |
  | 150 | hint helps | 62.7% | 0.3% | 0.7% | 0.0% | 0.0% |
  | 150 | code helps | 0.7% | 90.0% | 90.3% | 84.7% | 83.7% |
  | 150 | both help | 63.3% | 89.7% | 91.0% | 27.0% | 27.0% |
  | 200 | null, poor pool | 1.0% | 1.7% | 12.0% | 1.7% | 1.7% |
  | 200 | code helps | 0.3% | 96.3% | 96.7% | 95.0% | 93.7% |

  - At run_sd 0.3, every null cell is at or below 2.7%, and "code helps, wins" is 84.3% at 150 families.
  - A run_sd of 0.5 means about 9.5% of jobs land on the other side of 7 when scored twice; 0.3 means about 5.5%.
  - "Hint > none" counts "better" only. A hint that moves scores at random really does make agreement worse, so "worse" there is not a false verdict.
- **Script to embed** (standard library only; the planning run produced the table above):

  ```python
  """Power of the #1331 eval verdicts on made-up scores. No LLM; standard library only."""
  import math
  import random
  from collections import Counter

  Z = 1.96  # paired test: two-sided 5%
  CONTROL_Z = 2.58  # random-lowering control: one-sided
  MIN_FAMILIES = 10  # fewer families with any difference gives "not_enough"
  JOBS_PER_FAMILY = 8
  PATTERN_SHARE = 0.14  # families whose poor fit only the history shows
  TARGET_SHARE = 0.08  # the candidate's own target titles: always a good fit
  PLAIN_FIT = 0.42  # good-fit share of the other families
  HINT_SD = 0.4  # the hint moves each family by this much at random
  TRIALS = 300
  FAMILIES = (60, 100, 150, 200)
  RUN_SD = (0.3, 0.5)  # how far one job moves between two runs of the same prompt
  SCENARIOS = {  # name: (hint helps, code helps, mean score of poor-fit families)
      "null": (False, False, 5.0),
      "null, poor pool": (False, False, 7.3),
      "hint helps": (True, False, 5.0),
      "code helps": (False, True, 5.0),
      "both help": (True, True, 5.0),
  }


  def family_z(values):
      nz = [v for v in values if v]
      if len(nz) < MIN_FAMILIES:
          return None
      return sum(nz) / math.sqrt(sum(v * v for v in nz))


  def paired_verdict(diffs):
      z = family_z(diffs)
      if z is None:
          return "not_enough"
      return "better" if z >= Z else "worse" if z <= -Z else "no_clear_difference"


  def lowering_verdict(diffs, excess):
      v = paired_verdict(diffs)
      if v != "better":
          return v
      z = family_z(excess)
      return "better" if z is not None and z >= CONTROL_Z else "not_beyond_random"


  def clamp(x):
      return max(1, min(10, round(x)))


  def draw_corpus(rng, n_fam, poor_mu):
      fams = []
      for _ in range(n_fam):
          r = rng.random()
          kind = "pattern" if r < PATTERN_SHARE else "target" if r < PATTERN_SHARE + TARGET_SHARE else "plain"
          fit = kind == "target" or (kind == "plain" and rng.random() < PLAIN_FIT)
          mu = rng.gauss(7.8, 0.8) if (fit or kind == "pattern") else rng.gauss(poor_mu, 1.5)
          fams.append((kind, fit, [mu + rng.gauss(0, 0.5) for _ in range(JOBS_PER_FAMILY)]))
      return fams


  def score_pass(rng, fams, run_sd, shifts):
      return [[clamp(x + s + rng.gauss(0, run_sd)) for x in jobs] for (_, _, jobs), s in zip(fams, shifts)]


  def lower(scores, deltas):
      out = []
      for fam, d in zip(scores, deltas):
          row = []
          for s in fam:
              w = max(s + d, min(s, 2))
              row.append(max(w, 7) if s >= 9 else w)
          out.append(row)
      return out


  def right(s, fit):
      return (s >= 7) == fit


  def diffs(fams, new, base):
      return [sum(right(n, fit) - right(b, fit) for n, b in zip(nr, br)) for (_, fit, _), nr, br in zip(fams, new, base)]


  def excess(fams, new, base):
      pool = [not fit for (_, fit, _), br in zip(fams, base) for b in br if b in (7, 8)]
      q = sum(pool) / len(pool) if pool else 0.0
      return [
          sum(1 for n, b in zip(nr, br) if b >= 7 and n < 7) * ((not fit) - q)
          for (_, fit, _), nr, br in zip(fams, new, base)
      ]


  def trial(rng, n_fam, run_sd, hint_helps, code_helps, poor_mu):
      fams = draw_corpus(rng, n_fam, poor_mu)
      shifts = [-1.2 if (hint_helps and k == "pattern") else rng.gauss(0, HINT_SD) for k, _, _ in fams]
      if code_helps:
          deltas = [
              (-2 if rng.random() < 0.8 else 0) if k == "pattern" else (-2 if k == "plain" and rng.random() < 0.05 else 0)
              for k, _, _ in fams
          ]
      else:
          n_pattern = sum(1 for k, _, _ in fams if k == "pattern")
          pickable = [i for i, (k, _, _) in enumerate(fams) if k != "target"]
          fire = set(rng.sample(pickable, min(n_pattern, len(pickable))))
          deltas = [-2 if i in fire else 0 for i in range(len(fams))]
      a1 = score_pass(rng, fams, run_sd, [0.0] * len(fams))
      a2 = score_pass(rng, fams, run_sd, shifts)
      a3 = lower(a1, deltas)
      control = excess(fams, a3, a1)
      return (
          paired_verdict(diffs(fams, a2, a1)),
          lowering_verdict(diffs(fams, a3, a1), control),
          paired_verdict(diffs(fams, a3, a1)),
          lowering_verdict(diffs(fams, a3, a2), control),
      )


  print("Share of trials that say better. trial>none (raw) leaves out the random-lowering control.")
  print("wins = the trial is better than both no history and the hint.")
  for run_sd in RUN_SD:
      for n_fam in FAMILIES:
          for name, args in SCENARIOS.items():
              rng = random.Random(1331)
              c = Counter()
              for _ in range(TRIALS):
                  v21, v31, v31_raw, v32 = trial(rng, n_fam, run_sd, *args)
                  c["hint"] += v21 == "better"
                  c["trial"] += v31 == "better"
                  c["raw"] += v31_raw == "better"
                  c["vs_hint"] += v32 == "better"
                  c["wins"] += v31 == "better" and v32 == "better"
              p = {k: 100 * c[k] / TRIALS for k in ("hint", "trial", "raw", "vs_hint", "wins")}
              print(
                  "run_sd %.1f families %-3d %-15s hint>none %5.1f%%  trial>none %5.1f%% (raw %5.1f%%)  trial>hint %5.1f%%  wins %5.1f%%"
                  % (run_sd, n_fam, name, p["hint"], p["trial"], p["raw"], p["vs_hint"], p["wins"])
              )
  ```

- **Verification:**
  - `PYTHONPATH=<worktree>/src uv run pytest tests/test_eval_stats.py -q` reports all passing, in under a minute.
  - `uv run mypy src/findajob/evals/stats.py` is clean.
  - `grep -n "/home/" docs/superpowers/experiments/2026-11-30-1331-eval-power.md` finds nothing.
- **Commit:** `feat(evals): family-level verdict maths and the sample-size check for the learning-loop eval (#1331)`. Body: D2, D3 and D4 in one line each.

### Task 2: the made-up data — templates, generator, tracked output, fixture base (Review B)

- **Files:**
  - new `evals/learning_loop/README.md`;
  - new `evals/learning_loop/templates.yaml`;
  - new `evals/learning_loop/base/candidate_context/profile.md`;
  - new `evals/learning_loop/base/config/prefilter_rules.yaml`;
  - new `evals/learning_loop/base/config/target_locations.txt`;
  - new `evals/learning_loop/base/config/companies_of_interest.txt`;
  - generated and tracked: `evals/learning_loop/jobs.jsonl`, `evals/learning_loop/history.json`, `evals/learning_loop/hint_block.txt` (written in Task 3, once `hint_block` exists);
  - new `src/findajob/evals/made_up_data.py`;
  - new `tests/test_eval_made_up_data.py`.
- **Interfaces:**
  - Consumes:
    - `scoring_loop.RejectRecord`, `AdvanceRecord`, `FeedbackHistory.from_records` (`scoring_loop.py:208-262`), `shadow_adjustment` (`:415`), `is_target_title`, `tokenize_title`;
    - `outcomes.OutcomeRecord` (`outcomes.py:78-94`);
    - `profile.target_role_text` (`profile.py:56-66`);
    - `scorer_prefilter.prefilter_score`; `config_loader._DEFAULT_SCORER_SCOPE` (`:473`); `paths.IMAGE_ROOT` (`paths.py:45`).
  - Produces: everything in `made_up_data` above.
- **Content rules:**
  - **Candidate.** "Alex Example (fictional)", a registered nurse with ICU and ED experience, charge and precepting experience, and a BSN, moving into nurse leadership or clinical education.
    - The profile has a `## Target Role` section. Each line contains every token of a target title, for example "Nurse Manager (ICU, ED or Med/Surg)", "Clinical Nurse Educator (ICU, ED or Med/Surg)" and "Charge Nurse (ICU, ED or Med/Surg)".
    - A `Not open to:` line names one excluded category that no family uses.
    - The profile says nothing about the role-pattern or company-pattern preferences.
    - Shape follows `candidate_context/profile.md.example`: Identity with no real contact data, Target Role, Core Competencies, Career Summary, Excluded Categories.
  - **Fixture config:**
    - `prefilter_rules.yaml` is a valid file with one `hard_rejects` category whose patterns no title matches.
    - `target_locations.txt` holds `United States` and `Remote`.
    - `companies_of_interest.txt` lists three made-up companies used by profile-fit families.
    - No `spend_ceiling.txt`, no `model_overrides.yaml`, no `data/.env`.
  - **Names:**
    - Companies are an invented stem plus a generic suffix, from `companies.stems` (about 60 invented non-dictionary words) and `companies.suffixes` (per field, for example "Health", "Medical Center", "Schools", "Builders").
    - Locations are `"<invented city>, <US state code>"` from `cities`, or `"Remote (US)"`.
    - The JD names only its own company.
  - **Families: 190 in all, 8 jobs each, each job at a different company.** A family is a role type × specialty, or a base title in another field.

    | Segment | Families | Label | Rule |
    |---|---|---|---|
    | `profile_fit` | 26 | fit | Nursing, the right level, requirements the profile meets |
    | `near_miss` | 12 | fit | Nursing titles that are neighbours of role-rejected history titles. The history holds 2 role-scope rejects on their neighbours and no advance, as an operator's one-off rejects would. This is the segment where the code can hide a good job; the page counts that as good fits hidden. |
    | `profile_poor` | 19 | poor | Nursing, but too senior or junior, or needs a licence the profile lacks |
    | `adjacent` | 19 | poor | Allied health |
    | `other_field` | 47 | poor | Education, skilled trades, data and analytics, nonprofit programs (about 12 each) |
    | `role_pattern` | 19 | poor | Fit on paper; the history turns this role type down for role reasons |
    | `company_pattern` | 8 | poor | Fit-looking nursing titles at the 2 made-up companies the history turns down as "Company Not a Fit" |
    | `counter` | 14 | fit | Nursing titles the profile is lukewarm on; the history moved similar jobs forward, with interviews |
    | `decoy` | 11 | fit | Share a word with a role-pattern title but are not neighbours of any history title |
    | `target` | 15 | fit | Titles inside a target line; the history has mixed rejects and advances on them |

  - **Split.** In each segment the families are shuffled with `random.Random(SEED)`. Positions 4, 9, 14, … go to `tune`. That gives 33 tune and 157 test families (264 and 1,256 jobs).
  - **JDs.** 1,200 to 6,000 characters, so the 6,000-character cut at `scoring.py:215` never fires. Each has a company blurb, a summary, 5–7 duties drawn from the role's pool, 4–6 requirements, schedule, pay range, benefits and an equal-opportunity line. No emails, URLs or phone numbers.
  - **Outcomes.** Per scored job, `rng.random() < P_INTERVIEW_FIT` (or `_POOR`) gives an interview. A second draw `< P_OFFER_GIVEN_INTERVIEW` turns it into an offer. Use a separate `random.Random(SEED + 1)` in job-id order.
  - **History.** Separate jobs `hist-001`… with `EVAL_NOW` fixed. Ages are 3–300 days before `EVAL_NOW`.
    - Rejects (about 194), all with reasons from the default ten labels:
      - 4 per role-pattern family title, mixing exact and shorter neighbour titles, plus 2–3 deliberately reworded ones that are not neighbours (§8.2 question 4);
      - 6 "Company Not a Fit" at the 2 pattern companies, on 3 distinct titles each;
      - 10 on target titles ("Skills Mismatch" and "Low Fit Score");
      - 5 on counter titles;
      - about 43 with `none`-scope reasons (`Stale/Closed`, `Already Applied`, `Other`, `Geography`, `Compensation`);
      - about 30 "Not relevant" on other-field titles;
      - about 8 "Low Fit Score" on profile-poor titles;
      - 24 "Skills Mismatch" for the near-miss families: 2 per family, on neighbour titles, with no advance.
    - At least 20 of the `none`-scope rejects sit on exact neighbours of `profile_fit` and `near_miss` titles, so the test that scope `none` moves nothing is a real test.
    - Advances (about 30): 6 on target titles, each a neighbour of a target family title; 8 on counter titles; 16 on profile-fit-like titles.
    - Outcomes, each on a job with an advance:
      - 8 interviews (3 target, 3 counter, 2 other);
      - 1 offer (target);
      - 12 employer rejections: 8 before interview; 4 after, each on a job with an interview record.
    - `scopes` equals `config_loader._DEFAULT_SCORER_SCOPE`.
- **Steps (failing tests first; every test loads the tracked files via `load_data()`):**
  - [ ] `test_tracked_data_is_regenerated_exactly`: `generate(yaml.safe_load(templates))` written to `tmp_path` is byte-equal to the tracked `jobs.jsonl` and `history.json`. `python -m findajob.evals.made_up_data --check` exits 0.
  - [ ] `test_split_sizes`: 190 families, 1,520 jobs, 8 per family. 157 test families with 1,256 jobs, and 33 tune families with 264 jobs. Every segment has at least one family in each split. A family never spans both splits.
  - [ ] `test_segment_counts_and_fields`: the family counts per segment match the table. Nursing holds 124 of 190 families. Six fields are present.
  - [ ] `test_labels_follow_segments`: `good_fit == (segment in FIT_SEGMENTS)` for every job.
  - [ ] `test_outcome_rates`: among fit jobs the interview share is 0.20–0.30, among poor jobs 0.02–0.07, and offers are a subset of interviews.
  - [ ] `test_corpus_title_count`: `history_for_loop(data).corpus_size >= 1520 + len(history.titles)`, at least 500 distinct scored title strings, and at least 400 distinct tokenised titles (`len({tokenize_title(j.title) for j in jobs})`). Every family has at least 2 distinct titles (`test_distinct_titles`).
  - [ ] `test_history_jobs_are_separate`: history job ids and scored ids are disjoint. No history (title, company) pair equals a scored job's pair.
  - [ ] `test_every_outcome_has_an_advance`: for each outcome record, an advance with the same `job_id` exists. Each `after_interview=True` rejection's job also has an interview record.
  - [ ] `test_scopes_are_the_shipped_defaults`.
  - [ ] `test_target_titles`: `is_target_title` is true for every `target`-segment job and false for every other job. `EvalJob.target` matches.
  - [ ] `test_code_arm_reaches_the_pattern_jobs`. No LLM: `shadow_adjustment(title, company, base_score=base, history=history_for_loop(data), exclude_job_id=id)` over all jobs, at bases 8 and 7, gives:
    - `role_pattern`: a nonzero delta for at least 55% of jobs, and delta −2 for at least 35%;
    - `company_pattern`: delta −2 for at least 95%;
    - `target`: delta 0 for every job at base 7 and at base 8;
    - `decoy` and `counter`: delta 0 for at least 98%;
    - `profile_fit`: delta 0 for at least 98% (meaningful because `none`-scope rejects sit next to them);
    - `near_miss`: a nonzero delta for at least 45% of jobs. The segment must really tempt the code, or it tests nothing. The real share is reported, not tuned.
  - [ ] `test_code_arm_uses_history_now`: `history_for_loop(data).now == EVAL_NOW`. Monkeypatching `datetime` in `scoring_loop` has no effect on the results (the function reads only `history.now`).
  - [ ] `test_no_scored_job_hits_the_prefilter`:
    - point `config_loader._RULES_PATH` and `location_gate._TARGET_LOCATIONS_PATH` at the fixture base files (monkeypatch), then `config_loader._reset_cache()`;
    - `prefilter_score(title, company, True, location=location)` is `(None, None)` for every job.
  - [ ] `test_made_up_names_only`:
    - every company is a stem from `templates.yaml` plus a listed suffix;
    - every location is a listed city with a state code, or `Remote (US)`;
    - no JD matches `[\w.]+@\w`, `https?://` or `\(\d{3}\)\s?\d{3}`;
    - the profile's name line is "Alex Example (fictional)".
  - [ ] `test_jd_lengths`: every JD is 1,200 to 6,000 characters and contains its own title and company.
  - [ ] `test_no_family_title_in_code`: no family title from `templates.yaml` appears in any `src/findajob/evals/*.py` file (D11).
  - [ ] `test_tracked_files_are_not_ignored`: `git check-ignore` (run with `subprocess`, `cwd` the repo root) reports none of the tracked data or base files.
  - [ ] Implement `made_up_data.py`, write `templates.yaml` and the base files, run `PYTHONPATH=<worktree>/src uv run python -m findajob.evals.made_up_data` to write `jobs.jsonl` and `history.json`, and iterate until all pass.
  - [ ] `README.md` (about 15 lines): everything here is made up; what each file is; how to regenerate (`python -m findajob.evals.made_up_data`, then `--check`); that the results are rendered to `docs/evals.md`; that editing `templates.yaml` changes the data hash and needs a fresh paid run.
- **Verification:**
  - `PYTHONPATH=<worktree>/src uv run pytest tests/test_eval_made_up_data.py -q` reports all passing.
  - `uv run mypy src/findajob/evals/` is clean.
  - The PII hook passes on commit.
- **Commit:** `feat(evals): tracked made-up jobs, labels and scripted history for the learning-loop eval (#1331)`. Body: the segment table in one line, the split, the fixed `now`, and "all names are invented".

### Task 3: the harness core — scratch base, hint, code arms, LLM pass (Review C)

- **Files:**
  - new `src/findajob/evals/learning_loop.py` (everything except `estimate*` and `main`);
  - `evals/learning_loop/hint_block.txt` (generated now; `made_up_data.main` gains writing it through `seed_feedback_log` + `hint_block` on an in-memory database with `apply_pending`);
  - new `tests/test_eval_learning_loop.py`.
- **Interfaces:**
  - Consumes:
    - `scoring._feedback_clusters` (`scoring.py:83-104`), `format_feedback_block` (`:107-127`), `score_job` (`:161-319`, signature `:161-168`);
    - `scoring_loop.shadow_adjustment` (`:415`);
    - `db.connect` (`db/__init__.py:47`), `db.migrate.apply_pending`;
    - `CompletionResult` (`openrouter.py:77-102`).
  - Produces: `prepare_base`, `open_scratch_db`, `seed_feedback_log`, `hint_block`, `code_arm`, `CodeScore`, `Budget`, `PassResult`, `run_llm_pass`.
- **Rules:**
  - **`prepare_base`:**
    - refuses a non-empty `base_dir` (`ValueError`);
    - copies `data/base/**`, then `repo_config/roles/job_scorer.md` → `config/roles/` and `repo_config/scoring_schema.json` → `config/`;
    - creates `data/` and `logs/`;
    - copies nothing else.
  - **`seed_feedback_log`:** inserts one row per scripted reject: `job_id`, `title`, `company`, `relevance_score` NULL, `reject_reason`, `jd_excerpt` `''`, and `created_at` as naive UTC `YYYY-MM-DD HH:MM:SS`. It inserts no `jobs` rows (`_feedback_clusters` LEFT JOINs, `scoring.py:95`) and never writes employer rejections.
  - **`code_arm`:** for each job with a non-None base, calls `shadow_adjustment(job.title, job.company, base, history, exclude_job_id=job.id, params=params)` and gives `CodeScore(r.would_score, r.delta, r.status)`. A None base gives `CodeScore(None, 0, "no_score")`.
  - **`run_llm_pass`:**
    - Calls `scorer(job.title, job.company, job.location, job.jd, candidate_profile=profile_text, feedback_block=feedback_block)` in a `ThreadPoolExecutor(workers)`.
    - Reserves before each submit and settles with `result.cost_usd` when the third tuple item is not None.
    - A `relevance_score` that is not an int (manual review, or a failure) is recorded as None and counted in `failures`.
    - Once `reserve()` is False it submits nothing more and sets `stopped=True`.
    - Scores are keyed by job id, so the outcome does not depend on order.
- **Steps (failing tests first; every scorer is a fake, never `score_job`):**
  - [ ] `test_prepare_base_copies_exactly`: the file list under `tmp_path` after `prepare_base` is exactly the base files plus the two config files. The copied role file is byte-equal to `config/roles/job_scorer.md`. A non-empty target raises.
  - [ ] `test_hint_block_matches_golden`: `hint_block(open_scratch_db(base))` after `seed_feedback_log` equals the tracked `hint_block.txt`. It is non-empty, starts with "\n---\n\nUSER REJECTION HISTORY", and ends with the "Minimum score is always 1." sentence (`scoring.py:123-126`).
  - [ ] `test_hint_excludes_housekeeping_reasons`: no line of the block names `Stale/Closed`, `Already Applied` or `Other`, and every other reason used in the history appears.
  - [ ] `test_hint_uses_history_only`: no scored-job title (cut to 40 characters) appears in the block unless the same title is also a history title.
  - [ ] `test_scratch_db_has_no_cost_rows`: after seeding and one fake pass, `SELECT COUNT(*) FROM cost_log` is 0 on the scratch database.
  - [ ] `test_code_arm_replays_identically`: two calls on the same inputs give equal dicts. A tuned `LoopParams(theta=0.7)` changes at least one job, so the replay really reads `params`.
  - [ ] `test_code_arm_never_reads_labels`: flipping every `good_fit` (`dataclasses.replace`) leaves `code_arm` output unchanged.
  - [ ] `test_run_llm_pass_passes_the_block_through`: a recording fake sees `feedback_block == ""` for arm 1 and the golden block for arm 2. It sees `candidate_profile` equal to the fixture profile text, and every job exactly once.
  - [ ] `test_failures_become_none`: a fake that returns `relevance_score=None` for one job gives that job None and `failures == 1`.
  - [ ] `test_budget_never_starts_a_call_past_the_cap`:
    - `Budget(max_usd=0.05, per_call_usd=0.01)`, a fake costing 0.01, `workers=1`: exactly 5 calls, then `stopped`, and `spent == pytest.approx(0.05)`;
    - with `workers=4`, no submission happens while `spent + in_flight·0.01 + 0.01 > 0.05`, and `calls <= 5`;
    - a fake that returns `None` as the third item (unbilled) settles 0.
  - [ ] `test_cost_is_the_sum_of_reported_costs`: costs 0.001, 0.002 and 0.004 give `PassResult.cost_usd == pytest.approx(0.007)`.
  - [ ] Implement until all pass. Regenerate `hint_block.txt`, and `--check` stays green.
- **Verification:**
  - `PYTHONPATH=<worktree>/src uv run pytest tests/test_eval_learning_loop.py tests/test_eval_made_up_data.py -q` reports all passing.
  - `uv run mypy src/findajob/evals/` is clean.
- **Commit:** `feat(evals): learning-loop harness — scratch base, today's hint from the scripted history, replayed trial (#1331)`

### Task 4: cost estimate, the command and the shim (Review C)

- **Files:**
  - `src/findajob/evals/learning_loop.py` (adds `Estimate`, `estimate`, `estimate_text`, `main`);
  - new `scripts/eval_learning_loop.py`;
  - `tests/test_restore_gate.py`: add `"eval_learning_loop.py": "manual command; made-up data in its own scratch folder"` to `_NOT_WRAPPED` (`tests/test_restore_gate.py:622-641`);
  - `tests/test_eval_learning_loop.py`.
- **Interfaces:**
  - Consumes:
    - `model_resolver.resolve(role, roles_dir=...)` (`model_resolver.py:375`) and `ResolvedModel.log_id` (`:82-90`);
    - `openrouter_models.fetch_models()` (`openrouter_models.py:167`; public, no key, never raises) and `ModelInfo.input_per_mtok` / `.output_per_mtok`;
    - `findajob.paths.BASE` and `IMAGE_ROOT`.
  - Produces: `main`, the CLI and the shim.
- **CLI** (`uv run python scripts/eval_learning_loop.py [flags]`):

  | Flags | Effect |
  |---|---|
  | none | Estimate only. Prints `estimate_text`, makes no AI call, removes the scratch folder, exits 0. |
  | `--rates IN OUT` | USD per million input / output tokens, instead of OpenRouter's list (offline). |
  | `--repeat-arm1` | Adds the third pass (D9). The estimate always prints both the two-pass and the three-pass figure. |
  | `--run --max-usd D` | Calls the LLM. Without `--max-usd`, exit 2. |
  | `--jobs-per-family J` | With `--sample-families`, only the first J jobs of each sampled family. Default: all. |
  | `--sample-families K` | Only K test families, taken evenly across segments in file order. Needs `--run`. Writes `<scratch>/results.json` only, keeps the scratch folder, prints the probe summary, and never writes under `evals/` or `docs/`. |
  | `--replay PATH` | No LLM, no estimate. Recomputes arm 3, the derived arm and the page from a saved results file. Exclusive with `--run`. |
  | `--workers N` | Default 4. |
  | `--keep-scratch` | Keeps the scratch folder. |

- **Pre-run checks** (exit 3, before any call):
  - the data folder is missing ("run this from a findajob checkout");
  - any prefilter hit;
  - an empty hint block;
  - `OPENROUTER_API_KEY` is unset or blank (only with `--run`);
  - no price is available with `--run`;
  - a results file for today already exists (exit 2, no overwrite).
- **Exit codes:** 0 done; 2 refused (guard or flags); 3 pre-run check failed; 4 stopped at the spending cap. On exit 4 the partial results stay in the scratch folder and the path is printed.
- **Guard** (exit 2, before anything else in `main`):
  - `Path(findajob.paths.BASE).resolve() != base_dir.resolve()`;
  - or `BASE == IMAGE_ROOT`;
  - or `findajob.scoring.DB_PATH != f"{base_dir}/data/pipeline.db"`.
  - Message: `eval_learning_loop: findajob is not pointed at the scratch folder; run it through scripts/eval_learning_loop.py`.
- **Shim** (the exact order matters):

  ```python
  def main() -> int:
      if any(m == "findajob" or m.startswith("findajob.") for m in sys.modules):
          print("eval_learning_loop: findajob was imported before JSP_BASE was set; refusing", file=sys.stderr)
          return 2
      base = Path(tempfile.mkdtemp(prefix="findajob-eval-"))
      os.environ["JSP_BASE"] = str(base)
      os.environ.pop("NTFY_TOPIC", None)
      os.environ.pop("FINDAJOB_LOCATION_GATE", None)
      from findajob.evals.learning_loop import main as run  # noqa: E402, PLC0415 - must follow JSP_BASE
      return run(sys.argv[1:], base_dir=base)
  ```

  - `learning_loop.main` removes only `base_dir`, in a `finally`, with `shutil.rmtree(base_dir)`. It does not remove it for `--keep-scratch`, `--sample-families` or exit 4.
  - It never calls `load_env()`, so the API key is read only from the process environment (`openrouter.py:282`).
- **Estimate:**
  - Per call: input tokens are `ceil((len(role_text) + len(cached_prefix) + len(job_tail)) / CHARS_PER_TOKEN)`, with `cached_prefix` and `job_tail` built exactly as `score_job` builds them (`scoring.py:205-216`). Output tokens are `ASSUMED_OUTPUT_TOKENS`.
  - The model is `resolve("job_scorer", roles_dir=base/config/roles)`; with no override file in the scratch base, that is the role-file default.
  - `price_source` is `"OpenRouter's price list on <YYYY-MM-DD>"` or `"the rates given with --rates"`.
  - `estimate_text` prints exactly:
    - `Estimate only, not a quote: {calls:,} calls to {model} ({passes} passes over {jobs:,} made-up jobs), about {input_tokens:,} input and {output_tokens:,} output tokens, about ${usd:.2f} at {price_source}. Output is assumed at 400 tokens a call, and prompt caching is not counted. No AI call has been made.`
    - `With the extra no-history pass (--repeat-arm1): {calls3:,} calls, about ${usd3:.2f}.`
    - `To run it, add --run --max-usd <dollars>.`
  - With no price, `about ${usd:.2f} at {price_source}` becomes `no price is available for this model`, and `--run` exits 3.
- **Probe summary**, printed exactly:
  - `Probe: {calls} calls, ${actual:.4f} reported by the provider (${per_call:.5f} a call).`
  - `Scored twice with no history, {flips} of {n} jobs landed on the other side of 7.`
  - `{failures} calls gave no score. Results: {path}`
- **Steps (failing tests first):**
  - [ ] `test_estimate_calls_nothing`:
    - monkeypatch `findajob.scoring.complete` and `findajob.llm.openrouter.complete` to raise `AssertionError`, and `fetch_models` to return a one-model list;
    - `main([], base_dir=tmp)` (guard satisfied by monkeypatching `findajob.paths.BASE` and `findajob.scoring.DB_PATH` to `tmp`) exits 0;
    - it prints the three lines, with "Estimate only, not a quote:" first;
    - `tmp` no longer exists.
  - [ ] `test_estimate_text_exact`: a fixed `Estimate` renders the exact strings above, including the no-price variant.
  - [ ] `test_run_needs_max_usd`: `--run` alone exits 2 and calls nothing.
  - [ ] `test_run_refuses_without_key`: `--run --max-usd 1` with the key unset exits 3 and calls nothing.
  - [ ] `test_run_refuses_empty_hint`: with `hint_block` monkeypatched to `""`, `--run --max-usd 1` exits 3.
  - [ ] `test_main_refuses_when_base_is_not_scratch`: with no monkeypatching, `main([], base_dir=tmp_path / "x")` exits 2 with the guard message and creates nothing under `tmp_path`.
  - [ ] `test_sample_run_never_writes_tracked_files`:
    - fake scorer (monkeypatch `learning_loop.score_job`), `--run --max-usd 1 --sample-families 2 --repeat-arm1`;
    - exit 0; `<scratch>/results.json` exists with 16 jobs, each with `arm1`, `arm2` and `arm1_repeat`;
    - the mtimes and the listing of `evals/learning_loop/results/` and `docs/` are unchanged.
  - [ ] `test_full_fake_run_writes_results_and_page`: fake scorer, `--run --max-usd 100`, with `data_dir`, `results_dir` and `page_path` redirected to `tmp_path` (`main` takes them as keyword-only test seams with production defaults). Writes `results/<today>.json` (`complete: true`, 1,520 jobs, `repeat_arm1: false`) and the page. A second run the same day exits 2.
  - [ ] `test_cap_stop_exits_4`: `--max-usd` below one fake call's cost exits 4. No tracked file is written, and the scratch folder is kept.
  - [ ] `test_shim_points_findajob_at_scratch` (subprocess):
    - `subprocess.run([sys.executable, "scripts/eval_learning_loop.py", "--rates", "0.30", "0.45", "--keep-scratch"], env=…)`, with `PYTHONPATH` kept and `OPENROUTER_API_KEY` and `JSP_BASE` removed;
    - exit 0; stdout starts with "Estimate only, not a quote:" and names a scratch path outside the repo;
    - `<scratch>/config/roles/job_scorer.md` exists;
    - the test then removes only that one named scratch path.
  - [ ] `test_shim_refuses_if_findajob_already_imported`: import the shim module with `runpy` after `import findajob`; `main()` returns 2.
  - [ ] Implement until all pass. Run `tests/test_restore_gate.py`.
- **Verification:**
  - `PYTHONPATH=<worktree>/src uv run pytest tests/test_eval_learning_loop.py tests/test_restore_gate.py -q` reports all passing.
  - `PYTHONPATH=<worktree>/src uv run python scripts/eval_learning_loop.py --rates 0.30 0.45` prints the estimate and exits 0. That is offline, with no call.
- **Commit:** `feat(evals): one command for the learning-loop eval, with a cost estimate first and a hard spending cap (#1331)`

### Task 5: the summary, the results page and replay (Review D)

- **Files:**
  - new `src/findajob/evals/report.py`;
  - `src/findajob/evals/learning_loop.py` (`main` calls `summarize` and `render_page`; `--replay`);
  - new `tests/test_eval_report.py`.
- **Interfaces:**
  - Consumes: `stats`; `calibration.calibration_bands` and `DEFAULT_PARAMS` (`calibration.py:87`, `:151`).
  - Produces: `summarize`, `render_page`, `latest_results`, `Summary`.
- **Summary rules:**
  - Only `split == "test"` jobs count.
  - A job is dropped from every comparison when `arm1` or `arm2` is null, or when `repeat_arm1` is true and `arm1_repeat` is null.
  - Per arm: right count, poor fits shown, good fits hidden, target jobs at 6 or less, and target jobs pushed below 7 against the base. The base is arm 1 for arms 2 and 3, and arm 2 for the derived arm.
  - Comparisons:
    - `("arm2","arm1")` uses `paired_verdict`;
    - `("arm3","arm1")` uses `lowering_verdict` with its own excess;
    - `("arm3","arm2")` uses `lowering_verdict(diffs(arm3, arm2), excess(arm3, arm1))`;
    - `("derived","arm2")` uses `lowering_verdict` with its own excess.
    - With a repeat: `("arm1_repeat","arm1")` uses `paired_verdict`, shown as the noise row.
  - Each comparison also carries "jobs that changed sides" and the net change.
  - Calibration runs `calibration_bands` per arm over `(score, outcome)`.
  - Percentages are `(200·k + n) // (2·n)` (half-up), and numbers use `{:,}`.
  - Replay keeps `llm_run_date`, sets `replayed: true`, recomputes `arm3`, `derived` and the statuses with `LoopParams()` and the tracked history, and writes `results/<today>-replay.json`.
- **The page** (`render_page` output). The fixed copy below is verbatim. `{…}` are filled values; lines in *[brackets]* say which variant is used and are not printed.

  ```markdown
  # Does findajob score better when it knows what you turned down?

  _Last run: {run_date}._
  [replay only] _The AI scores are from {llm_run_date}; the learning trial was recomputed on {run_date} without new AI calls._

  findajob learns from the jobs you turn down and from what happened with the ones you applied to. This page checks whether that makes its scores better. It uses only made-up jobs, a made-up candidate and a made-up history: no real person's search, and no data from any findajob instance. There is one made-up candidate, {candidate} (a phrase from `templates.yaml`). So this page shows whether the learning can help when a pattern is there, not that it helps every user.

  ## The short answer

  {HINT sentence} {TRIAL_VS_NONE sentence} {TRIAL_VS_HINT sentence} {TARGET sentence} [if dropped > 0] {DROPPED sentence}

  These results come from made-up data. They switch nothing on: whether the learning trial should ever change real scores is the operator's decision.

  ## What was compared

  findajob scored the same made-up jobs in four ways.

  | Way | What findajob knew |
  |---|---|
  | No history | Nothing about past choices. |
  | Today's hint | The list of turned-down jobs that findajob gives the AI today. |
  | The learning trial | The no-history scores, then lowered by code that compares each job with similar past jobs. findajob runs this alongside its real scores today without changing any of them. |
  | Hint plus trial | Today's hint's scores, lowered by the same code. |

  Hint plus trial counts the history twice: once in the hint the AI read, and again in the code. Its numbers are shown because they help decide whether the hint should stay if the trial is ever switched on, but they are not a fair comparison with the other three ways.

  ## How the scores were judged

  Each made-up job has a label written in advance: a good fit for the made-up candidate, or a poor fit. findajob shows a job on your list when it scores 7 or more. A score counts as right when a good fit scored 7 or more, or a poor fit scored 6 or less.

  ## Results

  | Way | Jobs scored right | Poor fits shown (7 or more) | Good fits hidden (6 or less) |
  |---|---|---|---|
  | {way} | {right:,} of {n:,} ({pct}%) | {poor_shown:,} | {good_hidden:,} |

  ## Differences

  | Comparison | Jobs that changed sides | Net change in jobs scored right | Verdict |
  |---|---|---|---|
  | {comparison label} | {changed:,} | {net:+,} | {verdict words} |

  - The same jobs go through every way, so each comparison looks only at the jobs that land on different sides of 7.
  - Similar jobs were made from the same template and tend to be scored alike, so they are counted together in groups of 8. A difference counts only when it holds across many groups, not just a few: a verdict needs at least 10 groups that differ, and a result that would happen by chance less than 1 time in 20.
  - The learning trial can only lower a score, and only a job scored 7 or 8 can drop below 7. Lowering such jobs at random would already help whenever many of them are poor fits. So the learning trial counts as better only if the jobs it lowered were poorer fits than the jobs scored 7 or 8 in general, by a margin that would happen by chance less than 1 time in 200.
  - {POWER sentence}
  - The checks behind these rules are in [the sample-size note](superpowers/experiments/2026-11-30-1331-eval-power.md).

  ## The candidate's own target titles

  The made-up candidate's profile names the jobs they are looking for. The made-up history turns some of those jobs down and moves others forward, which is the hardest case for any learning: a title the candidate wants but has also passed on. The learning trial's rules never lower such a job for its title once a similar job has moved forward; a reason about the employer can still lower it.

  | Way | Target-title jobs scored 6 or less | Of those, 7 or more before this way | Scored lower (by any amount) |
  |---|---|---|---|
  | {way} | {below:,} of {n:,} | {pushed:,} [No history: —] | {lowered:,} [No history: —] |

  ## Do higher scores lead to interviews? (made-up outcomes)

  Each made-up job was also given a made-up outcome, drawn from its label before any scoring: a good fit had a 1 in 4 chance of an interview, a poor fit a 1 in 25 chance, and 1 in 5 interviews became an offer. This runs findajob's "Do higher scores lead to interviews?" check on each way's scores. It shows whether each way's scores line up with these made-up outcomes; it says nothing about real employers.

  | Way | 6 or lower | 7 | 8 | 9–10 | Answer |
  |---|---|---|---|---|---|
  | {way} | {jobs:,} jobs, {pct}% interviews [unreadable band: Too few jobs] | … | … | … | {calibration words} |

  ## The made-up data

  - {n_jobs:,} made-up job postings in {n_families} groups, across 6 fields. About two thirds are in the made-up candidate's own field, as in a real search. {n_test:,} jobs ({test_families} groups) are counted on this page; {n_tune:,} jobs ({tune_families} groups) are kept aside for any future tuning of the trial's settings and are not counted here.
  - A separate made-up history of {n_rejects} turned-down jobs with reasons, {n_advances} jobs the candidate moved forward, {n_interviews} interviews, {n_offers} offers and {n_employer_rejections} rejections from employers. None of these jobs is among the scored ones.
  - Some poor fits look right on paper and are only shown up by the history, for example a kind of job the candidate keeps turning down. How large any difference is depends on how many such jobs the set holds, so the numbers say whether each way can use a pattern that is there, not how often real searches have one.
  - Some good fits sit next to jobs the history turned down once or twice. If a way pushes one of them below 7, this page counts it as a good fit hidden.
  - The history was written so that the learning trial's rules pick up most of those patterns. The run measures what that is worth next to what the AI does with the same history.
  - Today's hint shows the AI up to six turned-down titles for each reason, sorted alphabetically, so the AI saw only part of the history. The exact text is in `evals/learning_loop/hint_block.txt`.
  - All names, employers, places and postings are invented. The files are in `evals/learning_loop/`.

  ## Versions

  - Date of this run: {run_date}
  - Scorer model: {models}, as reported by the AI provider for each call
  - Scorer instructions: `config/roles/job_scorer.md`, SHA-256 `{role_sha256}`
  - Learning trial: version `{loop_version}`, settings: {loop_params}
  - Made-up data: {corpus_size:,} titles in all; data SHA-256 `{data_sha256}`
  - findajob version: {app_version}
  - Cost of this run: ${actual_usd:.2f}, the sum of the AI provider's reported costs for each call. The estimate before the run was ${estimate_usd:.2f}.

  ## How and when this is re-run

  Re-run this page when the scorer's model or instructions change, when the learning trial's version changes, and before anyone decides whether the learning trial should change real scores. Each run replaces this page and is dated at the top; the results of every run stay in `evals/learning_loop/results/`.

  To see the cost first, run `uv run python scripts/eval_learning_loop.py` from a findajob checkout. It prints an estimate and makes no AI call. To run it, add `--run --max-usd <dollars>`, with `OPENROUTER_API_KEY` set in your shell; it stops starting new calls before the spend, as the AI provider reports it, would pass that amount. It uses only the made-up data in `evals/learning_loop/` and a scratch folder it deletes after a run it publishes; a run it cannot publish keeps the folder and prints where it is. It records no cost in any findajob instance. The spend shows on your OpenRouter account, not on findajob's spend chip.

  Changing only the learning trial's settings needs no new AI calls: `uv run python scripts/eval_learning_loop.py --replay evals/learning_loop/results/<date>.json` recomputes the trial from the saved scores.
  ```

- **Sentence sets** (verbatim; `report.py` constants):
  - `HINT`:
    - better: "Today's hint scored more of the made-up jobs right than no history did."
    - worse: "Today's hint scored fewer of the made-up jobs right than no history did."
    - no_clear_difference: "Today's hint made no clear difference compared with no history."
    - not_enough: "Today's hint changed too few jobs to say whether it helps."
  - `TRIAL_VS_NONE`:
    - better: "The learning trial scored more jobs right than no history did, and more than lowering the same number of jobs at random would have."
    - worse: "The learning trial scored fewer jobs right than no history did."
    - no_clear_difference: "The learning trial made no clear difference compared with no history."
    - not_beyond_random: "The learning trial scored more jobs right than no history did, but lowering the same number of jobs at random would have done about as well, so this does not show that it learned anything."
    - not_enough: "The learning trial changed too few jobs to say whether it helps."
  - `TRIAL_VS_HINT`:
    - better: "The learning trial scored more jobs right than today's hint."
    - worse: "Today's hint scored more jobs right than the learning trial."
    - no_clear_difference: "Compared with today's hint, the learning trial made no clear difference."
    - not_beyond_random: "Against today's hint, the learning trial did no better than lowering jobs at random."
    - not_enough: "Too few jobs differ between the learning trial and today's hint to compare them."
  - `TARGET`:
    - 0: "The learning trial did not push any of the candidate's own target-title jobs below 7."
    - n > 0: "The learning trial pushed {n} of the candidate's {total} target-title jobs below 7."
  - `DROPPED`: "{d} of the {n} jobs got no score from the AI in at least one run and are left out of every comparison."
  - `POWER`:
    - Repeat present, flip share ≤ 10% and test groups ≥ 150: "Scored twice with no history, {flips} of {n} jobs ({pct}%) landed on the other side of 7. At that much movement, and with {groups} groups of similar jobs, the sample-size check found that a learning trial that really works on the pattern jobs is called better about 8 times in 10, and one that does nothing is called better fewer than 3 times in 100."
    - Repeat present, otherwise: "Scored twice with no history, {flips} of {n} jobs ({pct}%) landed on the other side of 7. That is more movement, or fewer groups of similar jobs, than the sample-size check allowed for, so a real gain is more likely to be missed here."
    - Little room (checked first): when the arm-1 pattern spread has `n > 0` and `2 × mid < n`: "Only {mid:,} of the {n:,} jobs that past rejections should catch started at 7 or 8. The test assumed most would, so it is less likely than planned to catch a real improvement."
    - No repeat: "This run did not score the jobs twice, so how much a score moves from one run to the next was not measured. The sample-size check assumed that no more than 1 job in 10 changes sides."
  - Comparison labels:
    - "Today's hint against no history"
    - "The learning trial against no history"
    - "The learning trial against today's hint"
    - "Hint plus trial against today's hint"
    - Noise row: "No history, scored a second time, against the first time"
  - Verdict words: better "Better", worse "Worse", no_clear_difference "No clear difference", not_beyond_random "No better than lowering jobs at random", not_enough "Too few differences to say".
  - Calibration words: yes "Higher scores led to more interviews.", no_clear_difference "No clear difference between score ranges.", opposite "Higher scores led to fewer interviews.", not_enough "Not enough made-up outcomes to say."
  - Way names: "No history", "Today's hint", "The learning trial", "Hint plus trial". The noise row's way is "No history, second time" and appears in the Differences table only.
- **Steps (failing tests first; results are hand-built dicts with a few families):**
  - [ ] `test_sentence_sets_are_the_agreed_text`: every constant equals the text above, character for character.
  - [ ] `test_page_fixed_copy`:
    - the rendered page contains every fixed paragraph above verbatim, including the double-count paragraph, "_Last run: {date}._" and the whole re-run section;
    - it contains none of the words shadow, would-score or evidence (`re.I`).
  - [ ] `test_headline_variants`: each verdict state of each comparison picks its sentence. The TARGET sentence uses its 0 and n forms. DROPPED appears only when `dropped > 0`.
  - [ ] `test_power_sentence_variants`: the three POWER forms are picked at the thresholds (flip 10% exactly is the first form; 157 groups is the first form; 149 groups is the second).
  - [ ] `test_arm_summary_counts`: a hand-built set gives the expected right counts, poor-shown and good-hidden counts, and percentages (half-up: 1 of 8 is 13%).
  - [ ] `test_summary_uses_test_split_only`: tune jobs change no count.
  - [ ] `test_job_missing_in_any_llm_pass_is_dropped_everywhere`: a job with `arm2: null` is absent from every arm's counts and every comparison.
  - [ ] `test_comparisons_use_the_right_verdicts`: monkeypatch `stats.lowering_verdict` and `stats.paired_verdict` to record their calls. `("arm3","arm2")` is passed the arm-3-against-arm-1 excess.
  - [ ] `test_calibration_rows`: per-arm bands come from `calibration_bands`, unreadable bands print "Too few jobs", and the answer words map from the verdict.
  - [ ] `test_replay_needs_no_llm_and_matches`: with `complete` and `score_job` monkeypatched to raise, `--replay` of a fake full-run results file recomputes the same `arm3` and `derived`, keeps `llm_run_date`, sets `replayed`, and renders the replay line.
  - [ ] `test_tracked_page_matches_latest_results`:
    - if `evals/learning_loop/results/` has a `*.json`, `docs/evals.md` equals `render_page(latest, summarize(latest))`;
    - otherwise `docs/evals.md` does not exist (D13).
  - [ ] Implement until all pass.
- **Verification:** `PYTHONPATH=<worktree>/src uv run pytest tests/test_eval_report.py tests/test_eval_learning_loop.py -q` reports all passing; mypy is clean.
- **Commit:** `feat(evals): the dated learning-loop results page, in plain words, and a free replay (#1331)`

### Task 6: documentation (Review D)

- **Files:**
  - `docs/architecture/scripts.md`;
  - `docs/architecture/file-map.md`;
  - `docs/architecture.md`;
  - `docs/superpowers/specs/2026-11-29-1337-scorer-learning-loop.md`;
  - `CHANGELOG.md`;
  - `src/findajob/evals/*.py` docstrings.
- **Steps:** make every edit listed under Documentation Impact.
- **Verification:**
  - `grep -n "eval_learning_loop" docs/architecture/scripts.md docs/architecture/file-map.md CHANGELOG.md` finds each file.
  - `grep -n "Built (#1331)" docs/superpowers/specs/2026-11-29-1337-scorer-learning-loop.md` finds one line.
  - `grep -rn "/home/" docs/ evals/` finds nothing new.
  - The PII hook passes.
- **Commit:** `docs(evals): the learning-loop eval in the scripts reference, file map, architecture, spec and changelog (#1331)`

### Task 7: final verification, no paid call (Review D)

- **Steps:**
  - [ ] `uv run ruff check src/ scripts/ tests/`
  - [ ] `uv run ruff format --check src/ scripts/ tests/`
  - [ ] `uv run mypy src/findajob/`
  - [ ] `PYTHONPATH=<worktree>/src uv run pytest tests/test_eval_stats.py tests/test_eval_made_up_data.py tests/test_eval_learning_loop.py tests/test_eval_report.py tests/test_restore_gate.py tests/test_scoring.py tests/test_scoring_loop_evidence.py tests/test_scoring_loop_outcomes.py tests/test_calibration_bands.py -q`
  - [ ] `PYTHONPATH=<worktree>/src uv run python -m findajob.evals.made_up_data --check` exits 0.
  - [ ] `PYTHONPATH=<worktree>/src uv run python scripts/eval_learning_loop.py --rates 0.30 0.45` prints the estimate. Record the two-pass and three-pass token totals for G1.
  - [ ] `git status` shows only the files named in Tasks 1–6; check `git diff --stat origin/main...`. `docs/evals.md` does not exist yet.
  - [ ] Do not run the full suite. CI's serial suite is the gate.
  - [ ] Push and open the PR, held: no merge until G2 and the final review. CI's full suite must be green before G1 is asked for.
- **Expected:** every command exits 0.
- **Commit:** none, unless a formatter fix is needed: `style: ruff format (#1331)`.

### Gated step G1: the cost probe (the worker runs it after the maintainer approves the spend; about $1 or less)

- **Precondition:** Reviews A–D are approved, and Task 7 is green.
- **Steps:**
  - [ ] The worker runs the estimate with the live price list (`uv run python scripts/eval_learning_loop.py`, no flags) and asks the maintainer to approve the spend. Before the ask, the worker writes the G2 stop rule below into the experiments doc's **Probe** section, so it is fixed before any result exists.
  - [ ] On approval: load `OPENROUTER_API_KEY` from the maintainer's secrets store into this one command's environment without printing it (no key on the command line, no `echo`, no `env` dump), then `uv run python scripts/eval_learning_loop.py --run --max-usd 1 --sample-families 40 --jobs-per-family 1 --repeat-arm1`. That is 40 jobs, one from each of 40 families spread across the segments, × 3 passes = 120 calls. One job per family gives 40 independent families, at the same cost as 5 × 8.
  - [ ] **G2 stop rule (written before the probe).** Report to the maintainer and do not ask for G2 if any of these holds: more than 1 call failed; the flip share is above 10%; fewer than 3 of the probe's `role_pattern` and `company_pattern` jobs scored 7 or 8 in arm 1 (the code then has almost nothing to fix, and the full run would mostly measure noise); or the probe-scaled full-run cost exceeds the command's estimate by more than 25%.
  - [ ] Record in the experiments doc's **Probe** section, replacing its placeholder line:
    - date, model and calls;
    - actual cost and cost per call;
    - flips out of 40;
    - arm 1's scores by label: for fit and for poor jobs, the count at each score, and the poor share of the 7–8 pool;
    - failures and prefilter hits (expected 0);
    - the full-run estimate scaled from the probe's per-call cost, next to the command's estimate.
  - [ ] Apply the G2 stop rule. If it fires, tell the maintainer which line fired. A high flip share means a real gain is more likely to be missed at the built size; the options are to accept that or to add families, which means regenerating the data and re-running Task 2.
- **Commit:** `docs(evals): record the learning-loop eval cost probe (#1331)`. The probe's results file stays in the scratch folder and is not committed.

### Gated step G2: the full run (the worker runs it after the maintainer approves the spend)

- **Steps:**
  - [ ] The worker asks the maintainer to approve the spend, in two lines, so the operator can take or drop the third pass: (1) the two-pass cost (3,040 calls), with the command's estimate and the probe-scaled figure; (2) the third pass (`--repeat-arm1`, +1,520 calls) as its own extra cost.
  - [ ] On approval: load `OPENROUTER_API_KEY` as in G1, without printing it, then `uv run python scripts/eval_learning_loop.py --run --max-usd <approved> --repeat-arm1` (drop `--repeat-arm1` if the maintainer chose 2 passes, per D9).
    To stop the run early, press Ctrl-C once, then wait: shutdown waits for in-flight calls and their retries, up to about four minutes.
  - [ ] On exit 0: `evals/learning_loop/results/<date>.json` and `docs/evals.md` exist. Run `PYTHONPATH=<worktree>/src uv run pytest tests/test_eval_report.py -q`; `test_tracked_page_matches_latest_results` now compares the page with that file.
  - [ ] On exit 4 or 3: commit nothing and report to the maintainer with the printed scratch path.
  - [ ] Add the two files by name. Add the spec §8.2 status lines and the CHANGELOG sentence that need the numbers (see Documentation Impact).
- **Commit:** `docs(evals): learning-loop results on made-up data, {date} (#1331)`.
- The PR is already open (after Task 7). Push these commits to it, then request the final whole-branch review. No `migration-required` label.

## Documentation Impact

- **`docs/evals.md` (new, written in G2):** the dated results page, exactly as rendered by `report.render_page` from the latest results file.
- **`docs/superpowers/experiments/2026-11-30-1331-eval-power.md` (new, Task 1; Probe section in G1):** the sample-size check and the probe.
- **`evals/learning_loop/README.md` (new, Task 2):** what the made-up files are and how to regenerate them.
- **`AGENTS.md` § Cost Tracking Is Native (already done in commit `docs(agents): callers write cost_log, not complete()`):** the first sentence now says callers write `cost_log` through `findajob.cost_tracking.log_call`, with the cost from `CompletionResult.cost_usd` (Drift 1, approved by the foreman).
- **`docs/architecture/scripts.md`:** a new `## Measurement scripts` section after the core scripts, with `### eval_learning_loop.py`. It covers:
  - run by hand from a checkout, not in the container;
  - the flags and exit codes;
  - that it sets `JSP_BASE` to its own scratch folder before importing findajob, so it is the one script that does not take `BASE` from the environment;
  - that it writes no instance data and no `cost_log` row, that the instance spend ceiling does not apply, and that `--max-usd` is the cap;
  - the outputs: `evals/learning_loop/results/<date>.json` and `docs/evals.md`.

  Also add one line to the intro paragraph: the restore-gate inventory lists it as not wrapped.
- **`docs/architecture/file-map.md`:** lines for:
  - `src/findajob/evals/` (`stats`, `made_up_data`, `learning_loop`, `report`), one line each;
  - `scripts/eval_learning_loop.py` (entry-point shim; sets `JSP_BASE` to a scratch folder first);
  - `evals/learning_loop/` (tracked made-up data, the fixture base, the golden hint text, dated results);
  - `docs/evals.md`.

  Change the `calibration.py` line's "(shared with #1331 …)" to "(used by `findajob.evals.report` on made-up data)".
- **`docs/architecture.md`:**
  - After the score-check paragraph (`:135`), add one sentence: the #1331 harness (`findajob.evals`) runs the scorer with and without the hint on made-up data and replays the shadow code over both, and the results are in `docs/evals.md`.
  - In the Key Design Decisions row "Learning loop runs in shadow first" (`:395`), change "Switching it on needs the #1331 results" to "Switching it on needs the #1331 results (`docs/evals.md`)".
- **The spec:**
  - §5.2: add a "**Built (#1331).**" note, one line each, covering:
    - the package and the command;
    - the tracked data (190 families × 8, the split, the fixed `now`);
    - the family-level paired test and the random-lowering control;
    - the scratch-database hint (D8, a deviation from §3.2's "without touching a database");
    - the optional third pass (D9, a deviation from "two LLM passes" when used);
    - the cost cap;
    - links to the experiments doc and `docs/evals.md`.
  - §7.4: append "built" to row #1331.
  - "Decisions made during implementation": add (o) D2, (p) D3, (q) D8, (r) D9, (s) D12.
  - §8.2, written in G2 with the run's numbers:
    - Question 1: "Measured once on made-up data with the shipped `LoopParams` (see `docs/evals.md`); not tuned. The tune split is held out."
    - Question 4: one sentence on how many role-pattern jobs the trial missed (status `no_match`), including the deliberately reworded history titles.
    - Question 5: one sentence on the derived arm's verdict against today's hint, saying that it counts the history twice.
    - Questions 2 and 3: "Not addressed by #1331."
- **`CHANGELOG.md` `[Unreleased]` → `### Added`:**
  - "**A dated results page shows whether findajob scores better when it knows what you turned down** (#1331). `docs/evals.md` compares four ways of scoring the same made-up jobs: with no history, with today's hint, with the learning trial, and with both. It uses only made-up jobs, a made-up candidate and a made-up history, tracked in `evals/learning_loop/`. One command, `scripts/eval_learning_loop.py`, prints a cost estimate first and runs only with `--run --max-usd`; its AI spend shows on your OpenRouter account but is not recorded in any findajob instance. No operator step is required. No migration is required: no schema, config, crontab, mount or compose change."
  - G2 adds one sentence with the headline result.
- **In-code docstrings:**
  - Each `findajob.evals` module: pure versus database parts; no instance data; no cost-log rows.
  - The shim's module docstring: why `JSP_BASE` is set first, and that this is a manual command.
- **`tests/test_restore_gate.py`:** the `_NOT_WRAPPED` entry (Task 4).
- **`README.md`:** none. `docs/status.md` § Showcase gates publishing the M2 numbers on a front page behind a pending review, so the README does not link the page yet.
- **`docs/status.md`:** none. Marking M2 done is the foreman's call, after switch-on is decided.
- **`AGENTS.md` / `CLAUDE.local.md`:** none. Drift 1 is raised with the foreman, not edited here.
- **`docs/getting-started/*`, `docs/operations/config-reference.md`, `data/.env.example`:** none. There is no new env var, config key or user step.
- **`docs/architecture/board-lifecycle.md`, `web-frontend.md`:** none. No transition and no UI.

## Verification gate

- Task 7 is green: ruff, format, mypy, the focused tests, `--check`, and the offline estimate.
- Reviews A–D are approved. Reviewer B confirms the stem and city lists contain no real employer or city.
- G1 is done with the foreman's approval, and the Probe section is committed.
- G2 is done with the maintainer's approval of the spend. The results file and `docs/evals.md` are committed, and `test_tracked_page_matches_latest_results` passes.
- The page shows the date, all four ways, the differences with verdicts, the method, the model, the role-file hash, `LOOP_VERSION` and `LoopParams`, the double-count paragraph, and the re-run section.
- No `cost_log` row was written anywhere. This is checked by `test_scratch_db_has_no_cost_rows`, and by the fact that no `log_call` is imported in `findajob.evals` (grep).
- The full local suite needs a foreman slot. Implementers run focused tests only, and CI's serial suite is the gate.
- Every subagent brief that executes this plan says:
  - reviewers delete nothing, except their own named scratch;
  - implementers use no glob `rm` and no shared scratch;
  - no `git add -A`;
  - no task runs `--run` or any paid call.

## Self-review checklist

- **Spec coverage map:**

  | Spec item | Where |
  |---|---|
  | §5.2 step 1 (fixture base, `JSP_BASE`) | Task 2 (base), Task 3 (`prepare_base`), Task 4 (shim and guard), Drift 2 and 3 |
  | §5.2 steps 2–3 (arms 1 and 2) | Task 3 `run_llm_pass`, the hint tests |
  | §5.2 step 4 (arm 3) | Task 3 `code_arm`, Task 2 `history_for_loop` |
  | §5.2 step 5 (derived arm, double count) | Task 5 comparisons and the page's double-count paragraph |
  | §5.2 step 6 (agreement, differences, recorded versions) | Task 5 summary and Versions section; results-file keys |
  | Made-up data requirements | Task 2 tests: corpus size, separate history, target case, tune split, six fields |
  | Cost rules | Task 4 estimate text and `Budget`; Task 3 cost-sum test; D10 |
  | §5.4 (calibration on made-up data) | Task 5 calibration rows; D5 outcomes |
  | §7.3 (switch-on reading) | The page's headline sentences and target table; the closing sentence |
  | §8.2 | Documentation Impact, spec edits in G2 |
  | §11.2 rule 5 (advance next to outcome) | `test_every_outcome_has_an_advance` |
  | Issue: the power check before any paid run | Task 1, before Tasks 2–7; G1 and G2 last |
  | Issue: one command, cost stated first | Task 4 |
  | Issue: a dated page with how and when to re-run | Task 5 page and re-run section; D13 |
  | Issue: no instance data | Drift 1, 2 and 5; Task 4 guard; D10; the Global Constraints bullet |

- **Placeholder scan:**
  - No `TBD`/`TODO`.
  - The `{…}` fields in the page copy and the CLI strings are intentional format fields.
  - `<worktree>`, `<key>`, `<approved>` and `<date>` are substitutions for the foreman (D15).
- **Contract consistency:**
  - `Verdict` literals match between `stats`, the report's sentence-set keys and the verdict-word map.
  - Arm keys `arm1`, `arm2`, `arm3`, `derived` and `arm1_repeat` are the same in the results file, `summarize`, `COMPARISONS` and the tests.
  - `EvalJob` field names match `jobs.jsonl` keys.
  - `pool_scores(LoopParams())` is `{7, 8}`, the same pool the experiments script hard-codes.
  - `JOBS_PER_FAMILY = 8`, `MIN_FAMILIES = 10`, `Z_CRITICAL = 1.96` and `CONTROL_Z_CRITICAL = 2.58` agree in `stats`, the test generator, the experiments script and the page's method bullets ("groups of 8", "at least 10 groups", "1 time in 20", "1 time in 200").
  - The POWER sentence's "150 groups", "10%", "8 times in 10" and "fewer than 3 times in 100" match the Task 1 table (150 families, run_sd 0.5 ≈ 9.5% flips, 83.7% wins, every null cell ≤ 2.7%). If Task 1's raw output changes any of these, update the sentence, its test and D4 in the same commit, and tell the foreman.

### Critical Files for Implementation

- `<worktree>/src/findajob/scoring.py`: `_feedback_clusters` `:83-104`, `format_feedback_block` `:107-127`, `score_job` `:161-319`, `DB_PATH`/`SCHEMA_PATH` `:23-24`.
- `<worktree>/src/findajob/scoring_loop.py`: `LOOP_VERSION` `:67`, `LoopParams` `:172-205`, `FeedbackHistory.from_records` `:238-262`, `shadow_adjustment` `:415-596`.
- `<worktree>/src/findajob/llm/openrouter.py`: `complete` `:188-433`, gate `:62-65`/`:295`, `_note_model_unavailable` `:1012-1066`. Read with `<worktree>/src/findajob/spend_ceiling.py:144-165` and `<worktree>/src/findajob/paths.py:45-51`.
- `<worktree>/src/findajob/calibration.py`: `CalibrationParams`/`DEFAULT_PARAMS` `:61-87`, `calibration_bands` `:151`.
- `<worktree>/src/findajob/evals/` (new: `stats.py`, `made_up_data.py`, `learning_loop.py`, `report.py`), `<worktree>/scripts/eval_learning_loop.py` (new) and `<worktree>/evals/learning_loop/` (new).
