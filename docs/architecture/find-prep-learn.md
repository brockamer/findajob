# Find → prep → learn

findajob runs a loop. Each night it finds and scores job postings. When you pick a job, it prepares the application. When you turn a job down, your reason is recorded. By default it changes a score only through a filter rule you approve; interviews and offers feed a learning trial that only records what it would change unless you switch it on, and so does an employer rejection that comes after an interview or offer; one that comes before either is ignored (see [Learn](#learn)).

This page follows that loop step by step. For each step it names the code that runs it and says whether the step is **code**, which gives the same answer every time, or an **LLM** call, which is a judgment by an AI model. Details of each part are in [`architecture.md`](../architecture.md) and [`board-lifecycle.md`](board-lifecycle.md).

```
  find (nightly)                prep (you choose a job)           learn (from what you do)
  ─────────────                 ───────────────────────           ────────────────────────
  fetch → clean → dedup         Phase A: research, briefing,      reject reasons, advances,
  → prefilter → score           fit analysis                      interviews, offers
  → learning pass               Phase B: resume, cover letter,    → learning trial (records only
  → board                       critique, outreach                  unless on), filter proposals
                                                                    you approve
        ▲                                                                  │
        └──────────────────────────── next night ──────────────────────────┘
```

## Find

Triage runs once a night from the scheduler (`triage` in [`ops/scheduled-jobs.yaml`](../../ops/scheduled-jobs.yaml)). Its entry point is `main()` in [`src/findajob/triage/orchestrator.py`](../../src/findajob/triage/orchestrator.py).

| Step | What happens | Kind | Code |
|---|---|---|---|
| Fetch | Each configured job source returns postings. Every source uses the same adapter contract, so triage has no code for one source alone. | Code | `iter_configured_adapters()` in [`fetchers/adapters/`](../../src/findajob/fetchers/adapters/) |
| Clean | Location, pay and "posted 2 days ago" text is stripped from the title and company fields. | Code | `clean_title()`, `clean_company()` in [`cleaning.py`](../../src/findajob/cleaning.py) |
| Dedup | A posting already stored is skipped. The first check matches title, company and location. If that fails, the URL is tried, and then title and company alone when either location is vague. | Code | `fingerprint()`, `loose_fingerprint()` in [`cleaning.py`](../../src/findajob/cleaning.py) |
| Fetch the description | The job description is fetched once, here, and a web page becomes text in pandoc's safe mode. Prep never fetches it again. | Code | `fetch_jd()`, `fetch_jd_http()` in [`fetchers/`](../../src/findajob/fetchers/) |
| Prefilter | A title that matches a hard-reject rule, or an employer you excluded, scores 1 (a rule can carry its own exceptions, which let a title past that rule only). A posting that names a state or country outside your target locations scores 2 (with no places listed, one outside the US, unless your search country is another one). An in-field title with no usable description scores 5. None of these calls the LLM. | Code | `prefilter_score()` in [`scorer_prefilter.py`](../../src/findajob/scorer_prefilter.py) |
| Score | Every other posting goes to the `job_scorer` role with your profile (which includes your target roles) and your target locations. Your rejection history is not in the prompt (see [Learn](#learn)). The reply is checked and stored as a score from 1 to 10. | **LLM** | `score_job()`, `write_score()` in [`scoring.py`](../../src/findajob/scoring.py); prompt in `config/roles/job_scorer.md` |
| Learning pass | At the start and end of each run, the learning trial works out what each scored job *would* score from your history. By default it only records this and the score you see does not change. On an instance where it is switched on, it lowers the score and the job shows a tag. | Code | `recompute()` in [`scoring_loop.py`](../../src/findajob/scoring_loop.py) |
| Check title rules | After scoring, up to 5 jobs that a title rule hid go to the job scorer (5 a UTC day on a free model). The result is stored and never changes the job. | **LLM** | `run_audit()` in [`title_rule_audit.py`](../../src/findajob/title_rule_audit.py) |
| Lists | The New list in All jobs and the decide deck show jobs that score 7 or more by default. The Fair and Weak chips hold the lower scores. | Code | `_DASHBOARD_DEFAULT_SCORE_MIN` in [`web/routes/board.py`](../../src/findajob/web/routes/board.py) |

Every LLM call, in triage and in prep, goes through one function, `complete()` in [`llm/openrouter.py`](../../src/findajob/llm/openrouter.py). That function also checks the spend limit and returns the cost the provider reports; each caller writes it to `cost_log` with `log_call()`, for example `run_role()` in [`llm/role_runner.py`](../../src/findajob/llm/role_runner.py) and the triage orchestrator. Which model each role uses is chosen on `/settings/models/`.

## Prep

Prep starts when you click **Research it** on a job (**Flag for Prep** on the classic board). The click runs a web handler that claims one of three prep slots and starts [`prep/orchestrator.py`](../../src/findajob/prep/orchestrator.py) in the background (`claim_prep_slot` in [`actions.py`](../../src/findajob/actions.py)). When all three are busy, the job waits in a queue and starts by itself ([The prep queue](board-lifecycle.md#the-prep-queue-1523)). Prep reads the description stored at triage and puts your profile and master resume straight into the prompts that need them, with no search index in between.

| Step | What happens | Kind | Code |
|---|---|---|---|
| Company research | Web research on the employer and the role. | **LLM** | `company_researcher` role, `research_company()` |
| Briefing | A briefing on the company and the role that ends in a recommendation. If the recommendation is missing, this step runs once more. | **LLM** | `briefing_writer` role |
| Fit analysis | A fit matrix and a probability assessment. If either is incomplete, this step runs once more. | **LLM** | `fit_analyst` role; checked by `_fit_analysis_is_complete()` |
| Merge | The fit analysis is placed into the briefing, before its recommendation. If the approved briefing of a cold-outreach job has no recommendation, the end of the job's copy says so. Phase A stops here, and the job waits at `briefing_ready` for you to read the briefing. | Code | `research_company()` and `_run_prep_phase_a()` in [`prep/orchestrator.py`](../../src/findajob/prep/orchestrator.py). Interview prep uses `research_company()` too, for a job applied to without research ([board-lifecycle](board-lifecycle.md#interview-prep-on-a-job-without-research-1585)). |
| Resume | A resume tailored to this job, from your master resume. Sections you marked "not for submitted resumes" are left out, and the result is checked for any text copied from them. | **LLM** + code check | `resume_tailor` role; [`prep/resume_markers.py`](../../src/findajob/prep/resume_markers.py) |
| Change report | Code computes what changed against the master resume. The LLM explains those changes, and code then checks every quote in the explanation. | Code + **LLM** | `resume_change_reviewer` role; [`prep/change_report.py`](../../src/findajob/prep/change_report.py) |
| Cover letter | Written in your voice, from your voice samples. A code check finds sentence shapes that read as machine-written; the letter is rewritten once, and any line left is pointed out on the job page. | **LLM** + code check | `cover_letter_writer` role, `findajob.prep.letter_voice` |
| Critique | A skeptical read by a recruiter persona who sees only the job, the resume and the cover letter. | **LLM** | `recruiter_critic` role |
| Outreach | Code finds your contacts at the company in your LinkedIn export. The LLM drafts a message to each one. | Code + **LLM** | `company_match()` in [`find_contacts.py`](../../src/findajob/find_contacts.py); `outreach_drafter` role |
| Documents | The Markdown files are converted to Word with pandoc, without images or raw formatting. | Code | [`prep/docx_render.py`](../../src/findajob/prep/docx_render.py) |

Phase B starts when you click **Write my application** (**Continue prep** on the classic board). It runs the steps from Resume onward. If Phase A fails, the job returns to `scored`. If Phase B fails, it returns to `briefing_ready` and keeps its briefing, so the briefing is not paid for twice. A job stuck for more than an hour is reset by `scripts/watchdog.py`. The stage-by-stage flow is in [`architecture.md` § Prep Workflow](../architecture.md#prep-workflow).

## Learn

"findajob learns from your rejections" covers the parts below. By default only filter proposals you approve, and a title rule you remove or narrow after the check flags it, change scores. The learning trial changes scores too once it is switched on for an instance.

**What gets recorded.** When you turn a job down, you pick a reason. `handle_rejection()` in [`actions.py`](../../src/findajob/actions.py) stores the job's title, company, score and reason in `feedback_log`. Some events are kept out of that table on purpose: a rejection from an employer, a job you moved to the waitlist, and cold-outreach jobs. Interviews, offers and employer rejections are read separately by `job_outcomes()` in [`outcomes.py`](../../src/findajob/outcomes.py).

| Part | What it does | Kind | Changes scores? | Code |
|---|---|---|---|---|
| The old hint (dropped 2026-11-30) | Grouped the jobs you turned down by reason and added up to six titles per reason to the scorer prompt, with the instruction to score close matches 2–3 points lower. On made-up data it scored fewer jobs right than no history (below), so no live scorer call sends it now ([#1391](https://github.com/brockamer/findajob/issues/1391)). The eval keeps it to measure it. | **LLM** read it | No longer | `_feedback_clusters()`, `format_feedback_block()` in [`scoring.py`](../../src/findajob/scoring.py); `hint_block()` in [`evals/learning_loop.py`](../../src/findajob/evals/learning_loop.py) |
| Learning trial | Each night, compares every LLM-scored job still waiting at `scored` with jobs you turned down or moved forward. It uses title similarity, the company, and the scope you gave each reject reason on `/settings/reject-reasons/`. From that it works out a lower would-score. Interviews and offers make an advance count for more. The trial can lower a score by 2 points at most, and never below 7 when the score was 9 or 10. It lowers one of your own target titles by 1 point at most for its title, and not at all once a similar job has moved forward. It never takes a job at a company in your profile's Target Companies section below 6. | Code | Only when on (`FINDAJOB_LEARNED_ADJUSTMENT=on`, set per instance). By default (`shadow`) it records the would-score and its evidence and changes nothing | `shadow_adjustment()`, `recompute()`, `LoopParams` in [`scoring_loop.py`](../../src/findajob/scoring_loop.py) |
| Filter proposals | Once a week, finds 2–3-word title phrases that appear at least 3 times among jobs you turned down for a title reason after they scored 8 or more, and never in jobs you applied to or prepared materials for. It proposes each one as a hard-reject rule. A rule that would match your own target roles is never proposed. You approve or skip each rule on `/board/filter-proposals/`. Nothing is applied without your click. | Code | Only after you approve: matching jobs score 1 from then on | `_prefilter_candidates()` in [`analyze_feedback.py`](../../src/findajob/analyze_feedback.py); `generate_proposals()`, `apply_proposal()`, `revert_proposal()` in [`filter_proposals.py`](../../src/findajob/filter_proposals.py) |
| Title rule check | Keeps the scorer's answer for each title-rule reject it checked, so a rule that keeps hiding good matches can be shown to you. | **LLM** | Only when you remove or narrow a flagged rule | `run_audit()`, `rule_counts()` in [`title_rule_audit.py`](../../src/findajob/title_rule_audit.py) |

**Checking that higher scores mean more interviews.** The `/board/score-check/` page groups the jobs you applied to by score and shows the interview rate in each group (`score_check()` in [`calibration.py`](../../src/findajob/calibration.py)). The same code also groups the learning trial's would-scores. When the trial is on, a job's score in these groups is the lowered score, not the AI's first score.

## Does the learning help? (M2 results)

The eval in [`docs/evals.md`](../evals.md) (run 2026-12-17, made-up data only, one made-up candidate) scored the same 1,256 jobs four ways:

| Way | Jobs scored right |
|---|---|
| No history | 89% |
| The old hint | 82% |
| The learning trial | 93% |
| Hint plus trial | 84% |

On this data, the learning trial scored more jobs right than no history and than the old hint. It also pushed none of the candidate's own target-title jobs below 7. The old hint scored fewer jobs right than no history, mostly because it pushed good fits below 7 (its good fits hidden went from 76 to 184), so it was dropped. These are results on made-up data. They show the learning *can* help when a pattern is there, not that it helps every search. The trial is switched on per instance (see [`config-reference.md`](../operations/config-reference.md)); an upgrade alone changes no score. The eval applies the Tier 1 floor, and the made-up candidate's Target Companies section lists three companies. The floor cannot change how many jobs each way scores right. The only count on the results page it can change is the target-title "Scored lower (by any amount)" count, and it can only reduce it. The published numbers (2026-12-17) include the floor.

To reproduce the run or check its cost, see [`docs/evals.md` § How and when this is re-run](../evals.md#how-and-when-this-is-re-run). The harness is [`src/findajob/evals/`](../../src/findajob/evals/).
