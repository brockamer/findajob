# Stability of the score-check verdict (#1339)

- **Date:** 2026-11-29
- **Feature:** the calibration report at `/board/score-check/` (`findajob.calibration`), see [spec §5.4](../specs/2026-11-29-1337-scorer-learning-loop.md).
- **Data:** made-up data only, drawn by the script below. No instance data was used.

## Question

The page says whether higher-scored jobs lead to more interviews. With the sample sizes one instance has (tens to a hundred or so decided jobs), how often does a verdict rule give a wrong answer when scores make no difference, and how often does it give the right one when they do?

## Setup

- Decided jobs fall into four score bands, "6 or lower", "7", "8" and "9–10", in the mix 10% / 30% / 35% / 25%.
- N is the number of decided jobs: 20, 40, 80 or 150.
- Each job is an interview with its band's rate. Scenarios (interview rate per band, lowest band first):

  | Scenario | Rates |
  |---|---|
  | null 5% | 5 / 5 / 5 / 5% |
  | null 10% | 10 / 10 / 10 / 10% |
  | null 20% | 20 / 20 / 20 / 20% |
  | moderate | 5 / 8 / 12 / 20% |
  | strong | 3 / 8 / 15 / 30% |
  | inverted | 20 / 12 / 8 / 5% |

- 4,000 trials per cell. Seed 1 for the old rule, seed 7 for the trend rule.
- "Wrong" is a verdict of "yes" or "opposite" when the rates are equal. The null figures for the trend rule are a share of the trials that gave a verdict (not "not enough"); the old-rule figures and every power figure are a share of all trials.

## Rules compared

- **Old rule (rejected).** Compare the top readable band with the bottom readable band. Say "yes" when the top rate is at least 1.5 times the bottom rate and at least 10 points above it, and "opposite" for the mirror case. A band is readable at 5 jobs; the verdict needs 15 decided jobs in all. A stricter variant needs 15 jobs per band and 40 in all.
- **Trend rule (chosen).** A Cochran-Armitage trend test over the readable bands, weights 0..m-1. "Yes" at z of 1.96 or more, "opposite" at -1.96 or less, otherwise "no clear difference". It gives "not enough" unless at least two bands are readable (5 jobs each), the decided jobs total 30 or more and the interviews total 5 or more.
- **Trend rule at 2.24 (alternative).** The same rule with a stricter critical value.

## Results

Wrong = "yes" plus "opposite".

| Rule | Scenario | N=20 | N=40 | N=80 | N=150 |
|---|---|---|---|---|---|
| Old: top vs bottom readable band, 1.5x and +10 points, floor 5, total 15 (rejected) | null 10%, wrong, share of all trials | 53% | 47% | 43% | 29% |
| Old, floor 15 / total 40 | null 10%, wrong, share of all trials | mostly not enough | mostly not enough | 27% | 20% |
| Trend, \|z\| ≥ 1.96, floor 5, total 30, 5 interviews (chosen) | null 5/10/20%, wrong, share of shown verdicts | about 5% wherever verdicts are given (range in the raw output) | | | |
| Trend | moderate 5/8/12/20%, "yes", share of all trials | 0% | 9% | 26% | 47% (never "opposite") |
| Trend | strong 3/8/15/30%, "yes" | 0% | 26% | 60% | 88% |
| Trend | inverted moderate, "opposite" | 0% | 5% | 22% | 40% (never "yes") |
| Trend, \|z\| ≥ 2.24 (alternative) | null wrong 2–3%; moderate "yes" | | | 17% | 35% |

The raw output matches the table to within 1 point in every numbered cell. One cell the table's range wording does not cover: for the trend rule at null 5% and N=40, only about 4% of trials gave a verdict (176 of 4,000), and 8.5% of those were wrong. Every cell where verdicts are common reads 4.9% to 5.6%. At the 2.24 critical value the same rare-verdict cell reads 4.5% and every other null cell 2.2% to 2.7%.

### Raw output

One run of the script below, pasted unedited.

```text

## old rule {}
null 10%  N=20  yes 27.0% no_diff 40.6% opposite 25.9% not_enough 6.5% | yes+opposite of shown 56.6%
null 10%  N=40  yes 25.4% no_diff 52.0% opposite 22.5% not_enough 0.0% | yes+opposite of shown 48.0%
null 10%  N=80  yes 21.6% no_diff 57.2% opposite 21.2% not_enough 0.0% | yes+opposite of shown 42.8%
null 10%  N=150 yes 14.5% no_diff 71.0% opposite 14.5% not_enough 0.0% | yes+opposite of shown 29.0%

## old rule {'floor': 15, 'total_min': 40}
null 10%  N=20  yes 0.0% no_diff 0.0% opposite 0.0% not_enough 100.0% | yes+opposite of shown -
null 10%  N=40  yes 0.8% no_diff 2.8% opposite 0.7% not_enough 95.8% | yes+opposite of shown 33.7%
null 10%  N=80  yes 13.8% no_diff 73.5% opposite 12.7% not_enough 0.0% | yes+opposite of shown 26.5%
null 10%  N=150 yes 10.2% no_diff 80.2% opposite 9.6% not_enough 0.0% | yes+opposite of shown 19.8%

## trend rule {}
null 5%   N=20  yes 0.0% no_diff 0.0% opposite 0.0% not_enough 100.0% | yes+opposite of shown -
null 5%   N=40  yes 0.2% no_diff 4.0% opposite 0.1% not_enough 95.6% | yes+opposite of shown 8.5%
null 5%   N=80  yes 0.9% no_diff 34.4% opposite 0.9% not_enough 63.8% | yes+opposite of shown 5.1%
null 5%   N=150 yes 2.0% no_diff 82.4% opposite 2.6% not_enough 13.0% | yes+opposite of shown 5.3%
null 10%  N=20  yes 0.0% no_diff 0.0% opposite 0.0% not_enough 100.0% | yes+opposite of shown -
null 10%  N=40  yes 0.8% no_diff 35.0% opposite 1.1% not_enough 63.1% | yes+opposite of shown 5.2%
null 10%  N=80  yes 2.1% no_diff 86.0% opposite 2.9% not_enough 9.1% | yes+opposite of shown 5.4%
null 10%  N=150 yes 2.6% no_diff 94.4% opposite 2.9% not_enough 0.0% | yes+opposite of shown 5.6%
null 20%  N=20  yes 0.0% no_diff 0.0% opposite 0.0% not_enough 100.0% | yes+opposite of shown -
null 20%  N=40  yes 2.3% no_diff 87.9% opposite 2.3% not_enough 7.5% | yes+opposite of shown 5.0%
null 20%  N=80  yes 2.5% no_diff 95.1% opposite 2.4% not_enough 0.0% | yes+opposite of shown 4.9%
null 20%  N=150 yes 2.6% no_diff 95.0% opposite 2.4% not_enough 0.0% | yes+opposite of shown 5.0%
moderate  N=20  yes 0.0% no_diff 0.0% opposite 0.0% not_enough 100.0% | yes+opposite of shown -
moderate  N=40  yes 9.2% no_diff 44.7% opposite 0.1% not_enough 46.0% | yes+opposite of shown 17.3%
moderate  N=80  yes 26.1% no_diff 71.2% opposite 0.0% not_enough 2.8% | yes+opposite of shown 26.8%
moderate  N=150 yes 47.0% no_diff 53.0% opposite 0.0% not_enough 0.0% | yes+opposite of shown 47.0%
strong    N=20  yes 0.0% no_diff 0.0% opposite 0.0% not_enough 100.0% | yes+opposite of shown -
strong    N=40  yes 26.3% no_diff 50.9% opposite 0.0% not_enough 22.8% | yes+opposite of shown 34.1%
strong    N=80  yes 60.5% no_diff 39.2% opposite 0.0% not_enough 0.3% | yes+opposite of shown 60.7%
strong    N=150 yes 88.5% no_diff 11.5% opposite 0.0% not_enough 0.0% | yes+opposite of shown 88.5%
inverted  N=20  yes 0.0% no_diff 0.0% opposite 0.0% not_enough 100.0% | yes+opposite of shown -
inverted  N=40  yes 0.1% no_diff 27.4% opposite 5.4% not_enough 67.2% | yes+opposite of shown 16.6%
inverted  N=80  yes 0.1% no_diff 66.8% opposite 22.1% not_enough 11.0% | yes+opposite of shown 25.0%
inverted  N=150 yes 0.0% no_diff 59.8% opposite 40.1% not_enough 0.1% | yes+opposite of shown 40.1%

## trend rule {'z_crit': 2.24}
null 5%   N=20  yes 0.0% no_diff 0.0% opposite 0.0% not_enough 100.0% | yes+opposite of shown -
null 5%   N=40  yes 0.1% no_diff 4.2% opposite 0.1% not_enough 95.6% | yes+opposite of shown 4.5%
null 5%   N=80  yes 0.5% no_diff 35.2% opposite 0.5% not_enough 63.8% | yes+opposite of shown 2.7%
null 5%   N=150 yes 0.8% no_diff 85.1% opposite 1.1% not_enough 13.0% | yes+opposite of shown 2.2%
null 10%  N=20  yes 0.0% no_diff 0.0% opposite 0.0% not_enough 100.0% | yes+opposite of shown -
null 10%  N=40  yes 0.4% no_diff 35.9% opposite 0.6% not_enough 63.1% | yes+opposite of shown 2.6%
null 10%  N=80  yes 1.1% no_diff 88.5% opposite 1.3% not_enough 9.1% | yes+opposite of shown 2.6%
null 10%  N=150 yes 1.1% no_diff 97.3% opposite 1.6% not_enough 0.0% | yes+opposite of shown 2.7%
null 20%  N=20  yes 0.0% no_diff 0.0% opposite 0.0% not_enough 100.0% | yes+opposite of shown -
null 20%  N=40  yes 1.1% no_diff 90.3% opposite 1.1% not_enough 7.5% | yes+opposite of shown 2.4%
null 20%  N=80  yes 1.2% no_diff 97.5% opposite 1.2% not_enough 0.0% | yes+opposite of shown 2.5%
null 20%  N=150 yes 1.1% no_diff 97.6% opposite 1.3% not_enough 0.0% | yes+opposite of shown 2.4%
moderate  N=20  yes 0.0% no_diff 0.0% opposite 0.0% not_enough 100.0% | yes+opposite of shown -
moderate  N=40  yes 5.4% no_diff 48.5% opposite 0.1% not_enough 46.0% | yes+opposite of shown 10.1%
moderate  N=80  yes 17.4% no_diff 79.8% opposite 0.0% not_enough 2.8% | yes+opposite of shown 17.9%
moderate  N=150 yes 35.5% no_diff 64.5% opposite 0.0% not_enough 0.0% | yes+opposite of shown 35.5%
strong    N=20  yes 0.0% no_diff 0.0% opposite 0.0% not_enough 100.0% | yes+opposite of shown -
strong    N=40  yes 18.4% no_diff 58.8% opposite 0.0% not_enough 22.8% | yes+opposite of shown 23.9%
strong    N=80  yes 48.5% no_diff 51.2% opposite 0.0% not_enough 0.3% | yes+opposite of shown 48.6%
strong    N=150 yes 82.1% no_diff 17.9% opposite 0.0% not_enough 0.0% | yes+opposite of shown 82.1%
inverted  N=20  yes 0.0% no_diff 0.0% opposite 0.0% not_enough 100.0% | yes+opposite of shown -
inverted  N=40  yes 0.0% no_diff 29.5% opposite 3.4% not_enough 67.2% | yes+opposite of shown 10.3%
inverted  N=80  yes 0.0% no_diff 73.5% opposite 15.6% not_enough 11.0% | yes+opposite of shown 17.5%
inverted  N=150 yes 0.0% no_diff 69.7% opposite 30.2% not_enough 0.1% | yes+opposite of shown 30.2%
```

## Decision

Ship the trend rule: |z| ≥ 1.96, a floor of 5 jobs per readable band, 30 decided jobs and 5 interviews in all. The old top-versus-bottom rule gave a wrong verdict in 29% to 53% of trials when scores made no difference, and a stricter floor only moved the problem into "not enough". The trend rule's wrong verdicts hold near 5% (4.9% to 5.6%) wherever it gives verdicts in numbers; only a cell where verdicts are rare, such as N=40 with a 5% interview rate, strays above that. The cost is power: with a moderate real effect it says "yes" in about a quarter of trials at 80 decided jobs and in under half at 150, and it never says "opposite" when the effect runs the right way. The stricter 2.24 critical value cuts the null error to 2–3% and loses a quarter to a third of that power, so it was not chosen.

## The shipped test

`tests/test_calibration_bands.py` pins the null error rate on the same kind of generator: interview rates of 10% and 20% at N = 80 and 150, 300 trials each, seed 1339. Wrong verdicts are counted as a share of trials that gave a verdict, which is the stricter reading, because at small N almost every trial is "not enough". It measured 6.9%, 3.7%, 6.0% and 5.3%, with verdicts given in 274, 298, 300 and 300 trials. Across 40 seeds the worst cell was 9.0%, so the fixed seed matters. A power check on the same generator: the strong scenario at N = 150 says "yes" in 86.7% of trials and never "opposite".

## Script

Standard library only.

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

## How to run it

Save the script to a file outside the repo, run it with `python3 -I <file>` in the foreground (about 2 to 3 minutes), and delete the file afterwards.
