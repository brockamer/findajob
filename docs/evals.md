# Does findajob score better when it knows what you turned down?

_Last run: 2026-11-30 (UTC)._

findajob learns from the jobs you turn down and from what happened with the ones you applied to. This page checks whether that makes its scores better. It uses only made-up jobs, a made-up candidate and a made-up history: no real person's search, and no data from any findajob instance. There is one made-up candidate, a nurse moving into nurse leadership or clinical education. So this page shows whether the learning can help when a pattern is there, not that it helps every user.

## The short answer

The old hint scored fewer of the made-up jobs right than no history did. The learning trial scored more jobs right than no history did, and more than lowering the same number of jobs at random would have. The learning trial scored more jobs right than the old hint. The learning trial did not push any of the candidate's own target-title jobs below 7. 1 of the 1,256 jobs got no score from the AI in at least one run and are left out of every comparison.

These results come from made-up data. They switch nothing on: whether the learning trial should ever change real scores is the operator's decision.

## What was compared

findajob scored the same made-up jobs in four ways.

| Way | What findajob knew |
|---|---|
| No history | Nothing about past choices. |
| The old hint | The list of turned-down jobs that findajob gave the AI until 2026-11-30, when it was dropped (#1391). |
| The learning trial | The no-history scores, then lowered by code that compares each job with similar past jobs. findajob runs this alongside its real scores and changes them only on an instance where it has been switched on. |
| Hint plus trial | The old hint's scores, lowered by the same code. |

Hint plus trial counts the history twice: once in the hint the AI read, and again in the code. Its numbers are shown because they help decide whether the hint should stay if the trial is ever switched on, but they are not a fair comparison with the other three ways.

## How the scores were judged

Each made-up job has a label written in advance: a good fit for the made-up candidate, or a poor fit. findajob shows a job on your list when it scores 7 or more. A score counts as right when a good fit scored 7 or more, or a poor fit scored 6 or less.

## Results

| Way | Jobs scored right | Poor fits shown (7 or more) | Good fits hidden (6 or less) |
|---|---|---|---|
| No history | 1,118 of 1,255 (89%) | 58 | 79 |
| The old hint | 1,027 of 1,255 (82%) | 52 | 176 |
| The learning trial | 1,157 of 1,255 (92%) | 16 | 82 |
| Hint plus trial | 1,063 of 1,255 (85%) | 2 | 190 |

## Differences

| Comparison | Jobs that changed sides | Net change in jobs scored right | Verdict |
|---|---|---|---|
| The old hint against no history | 105 | -91 | Worse |
| The learning trial against no history | 45 | +39 | Better |
| The learning trial against the old hint | 138 | +130 | Better |
| Hint plus trial against the old hint | 64 | +36 | No clear difference |
| No history, scored a second time, against the first time | 26 | +0 | No clear difference |

- The same jobs go through every way, so each comparison looks only at the jobs that land on different sides of 7.
- Similar jobs were made from the same template and tend to be scored alike, so they are counted together in groups of 8. A difference counts only when it holds across many groups, not just a few: a verdict needs at least 10 groups that differ, and a result that would happen by chance less than 1 time in 20.
- The learning trial can only lower a score, and only a job scored 7 or 8 can drop below 7. Lowering such jobs at random would already help whenever many of them are poor fits. So the learning trial counts as better only if the jobs it lowered were poorer fits than the jobs scored 7 or 8 in general, by a margin that would happen by chance less than 1 time in 200.
- Some poor fits can only be spotted from past rejections. With no history, the AI scored 126 of these 184 jobs 6 or below, 43 at 7 or 8, and 15 at 9 or 10. The learning trial can only move the 7s and 8s below 7, so that is how much room it had.
- Only 43 of the 184 jobs that past rejections should catch started at 7 or 8. The test assumed most would, so it is less likely than planned to catch a real improvement.
- The checks behind these rules are in [the sample-size note](superpowers/experiments/2026-11-30-1331-eval-power.md).

## The candidate's own target titles

The made-up candidate's profile names the jobs they are looking for. The made-up history turns some of those jobs down and moves others forward, which is the hardest case for any learning: a title the candidate wants but has also passed on. The learning trial's rules never lower such a job for its title once a similar job has moved forward; a reason about the employer can still lower it.

| Way | Target-title jobs scored 6 or less | Of those, 7 or more before this way | Scored lower (by any amount) |
|---|---|---|---|
| No history | 0 of 96 | — | — |
| The old hint | 2 of 96 | 2 | 55 |
| The learning trial | 0 of 96 | 0 | 0 |
| Hint plus trial | 2 of 96 | 0 | 0 |

## Do higher scores lead to interviews? (made-up outcomes)

Each made-up job was also given a made-up outcome, drawn from its label before any scoring: a good fit had a 1 in 4 chance of an interview, a poor fit a 1 in 25 chance, and 1 in 5 interviews became an offer. This runs findajob's "Do higher scores lead to interviews?" check on each way's scores. It shows whether each way's scores line up with these made-up outcomes; it says nothing about real employers.

| Way | 6 or lower | 7 | 8 | 9–10 | Answer |
|---|---|---|---|---|---|
| No history | 764 jobs, 7% interviews | 56 jobs, 30% interviews | 295 jobs, 22% interviews | 140 jobs, 26% interviews | Higher scores led to more interviews. |
| The old hint | 867 jobs, 9% interviews | 162 jobs, 25% interviews | 202 jobs, 25% interviews | 24 jobs, 21% interviews | Higher scores led to more interviews. |
| The learning trial | 809 jobs, 7% interviews | 95 jobs, 29% interviews | 230 jobs, 22% interviews | 121 jobs, 30% interviews | Higher scores led to more interviews. |
| Hint plus trial | 931 jobs, 9% interviews | 140 jobs, 31% interviews | 161 jobs, 26% interviews | 23 jobs, 22% interviews | Higher scores led to more interviews. |

## The made-up data

- 1,520 made-up job postings in 190 groups, across 6 fields. About two thirds are in the made-up candidate's own field, as in a real search. 1,256 jobs (157 groups) are counted on this page; 264 jobs (33 groups) are kept aside for any future tuning of the trial's settings and are not counted here.
- A separate made-up history of 205 turned-down jobs with reasons, 30 jobs the candidate moved forward, 8 interviews, 1 offers and 12 rejections from employers. None of these jobs is among the scored ones.
- Some poor fits look right on paper and are only shown up by the history, for example a kind of job the candidate keeps turning down. How large any difference is depends on how many such jobs the set holds, so the numbers say whether each way can use a pattern that is there, not how often real searches have one.
- Some good fits sit next to jobs the history turned down once or twice. If a way pushes one of them below 7, this page counts it as a good fit hidden.
- The history was written so that the learning trial's rules pick up most of those patterns. The run measures what that is worth next to what the AI does with the same history.
- The old hint showed the AI up to six turned-down titles for each reason, sorted alphabetically, so the AI saw only part of the history. The exact text is in `evals/learning_loop/hint_block.txt`.
- All names, employers, places and postings are invented. The files are in `evals/learning_loop/`.

## Versions

- Date of this run: 2026-11-30
- Scorer model: openrouter:deepseek/deepseek-v3.2, as reported by the AI provider for each call
- Scorer instructions: `config/roles/job_scorer.md`, SHA-256 `cc060e29a4d62957f73d4c4ed504b1d412081a41fa48da413b67a653410e24af`
- A later change to the scorer's model or instructions shows on this page only after the next run.
- Learning trial: version `outcome-v1`, settings: company_mild_c 0.75, company_strong_c 1.5, date_by_outcome True, floor_score 2, half_life_days 180.0, high_base 9, high_floor 7, k 4.0, max_neighbors 5, max_total_drop 2, mild_n 2, mild_r 1.2, mild_share 0.75, strong_n 3, strong_r 2.5, strong_share 0.85, theta 0.6, w_interview 2.0, w_interview_rejected 1.5, w_offer 3.0
- Made-up data: 1,755 titles in all; data SHA-256 `5322595900bc0178d898610d2a6dc7736a073285b84aa752488f5b159c55b5a6`
- findajob version: 0.39.0
- Cost of this run: $1.72, the sum of the AI provider's reported costs for each call. The estimate before the run was $4.77.

## How and when this is re-run

Re-run this page when the scorer's model or instructions change, when the learning trial's version changes, and before anyone decides whether the learning trial should change real scores. Each run replaces this page and is dated at the top; the results of every run stay in `evals/learning_loop/results/`.

To see the cost first, run `uv run python scripts/eval_learning_loop.py` from a findajob checkout. It prints an estimate and makes no AI call. To run it, add `--run --max-usd <dollars>`, with `OPENROUTER_API_KEY` set in your shell; it stops starting new calls before the spend, as the AI provider reports it, would pass that amount. It uses only the made-up data in `evals/learning_loop/` and a scratch folder it deletes after a run it publishes; a run it cannot publish keeps the folder and prints where it is. It records no cost in any findajob instance. The spend shows on your OpenRouter account, not on findajob's Spending page.

Changing only the learning trial's settings needs no new AI calls: `uv run python scripts/eval_learning_loop.py --replay evals/learning_loop/results/<date>.json` recomputes the trial from the saved scores.
