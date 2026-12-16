"""The summary and the results page of the #1331 learning-loop eval.

``summarize`` turns a results file (see ``learning_loop``) into counts and verdicts. ``render_page``
turns those into the Markdown page ``docs/evals.md``. Both are pure: they read only the results
dictionary, so the same file always gives the same page. The verdict rules live in ``stats``.

Nothing here opens a database, reads an instance's data or writes a ``cost_log`` row. Only
``latest_results`` reads a folder, and only to find the newest results file.
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from findajob import calibration
from findajob.evals import stats
from findajob.scoring_loop import LoopParams

ARMS = ("arm1", "arm2", "arm3", "derived")
COMPARISONS = (("arm2", "arm1"), ("arm3", "arm1"), ("arm3", "arm2"), ("derived", "arm2"))
_REPEAT = ("arm1_repeat", "arm1")
_BASE_OF = {"arm2": "arm1", "arm3": "arm1", "derived": "arm2"}  # the arm each arm is measured against
_PATTERN_SEGMENTS = frozenset({"role_pattern", "company_pattern"})
_LINE = stats.LINE
_POWER_MAX_FLIP_PERCENT = 10
_POWER_MIN_GROUPS = 150

WAYS = {
    "arm1": "No history",
    "arm2": "The old hint",
    "arm3": "The learning trial",
    "derived": "Hint plus trial",
}
NOISE_WAY = "No history, second time"
COMPARISON_LABELS = {
    ("arm2", "arm1"): "The old hint against no history",
    ("arm3", "arm1"): "The learning trial against no history",
    ("arm3", "arm2"): "The learning trial against the old hint",
    ("derived", "arm2"): "Hint plus trial against the old hint",
    _REPEAT: "No history, scored a second time, against the first time",
}
VERDICT_WORDS = {
    "better": "Better",
    "worse": "Worse",
    "no_clear_difference": "No clear difference",
    "not_beyond_random": "No better than lowering jobs at random",
    "not_enough": "Too few differences to say",
}
CALIBRATION_WORDS = {
    "yes": "Higher scores led to more interviews.",
    "no_clear_difference": "No clear difference between score ranges.",
    "opposite": "Higher scores led to fewer interviews.",
    "not_enough": "Not enough made-up outcomes to say.",
}

HINT = {
    "better": "The old hint scored more of the made-up jobs right than no history did.",
    "worse": "The old hint scored fewer of the made-up jobs right than no history did.",
    "no_clear_difference": "The old hint made no clear difference compared with no history.",
    "not_enough": "The old hint changed too few jobs to say whether it helps.",
}
TRIAL_VS_NONE = {
    "better": (
        "The learning trial scored more jobs right than no history did, and more than lowering the same number "
        "of jobs at random would have."
    ),
    "worse": "The learning trial scored fewer jobs right than no history did.",
    "no_clear_difference": "The learning trial made no clear difference compared with no history.",
    "not_beyond_random": (
        "The learning trial scored more jobs right than no history did, but lowering the same number of jobs at "
        "random would have done about as well, so this does not show that it learned anything."
    ),
    "not_enough": "The learning trial changed too few jobs to say whether it helps.",
}
TRIAL_VS_HINT = {
    "better": "The learning trial scored more jobs right than the old hint.",
    "worse": "The old hint scored more jobs right than the learning trial.",
    "no_clear_difference": "Compared with the old hint, the learning trial made no clear difference.",
    "not_beyond_random": "Against the old hint, the learning trial did no better than lowering jobs at random.",
    "not_enough": "Too few jobs differ between the learning trial and the old hint to compare them.",
}
TARGET_NONE = "The learning trial did not push any of the candidate's own target-title jobs below 7."
TARGET_SOME = "The learning trial pushed {n} of the candidate's {total} target-title jobs below 7."
DROPPED = "{d} of the {n} jobs got no score from the AI in at least one run and are left out of every comparison."
SPREAD = (
    "Some poor fits can only be spotted from past rejections. With no history, the AI scored {low:,} of these "
    "{n:,} jobs 6 or below, {mid:,} at 7 or 8, and {high:,} at 9 or 10. The learning trial can only move the 7s "
    "and 8s below 7, so that is how much room it had."
)
POWER_ENOUGH = (
    "Scored twice with no history, {flips} of {n} jobs ({pct}%) landed on the other side of 7. At that much "
    "movement, and with {groups} groups of similar jobs, the sample-size check found that a learning trial that "
    "really works on the pattern jobs is called better about 8 times in 10, and one that does nothing is called "
    "better fewer than 3 times in 100."
)
POWER_WEAK = (
    "Scored twice with no history, {flips} of {n} jobs ({pct}%) landed on the other side of 7. That is more "
    "movement, or fewer groups of similar jobs, than the sample-size check allowed for, so a real gain is more "
    "likely to be missed here."
)
POWER_LITTLE_ROOM = (
    "Only {mid:,} of the {n:,} jobs that past rejections should catch started at 7 or 8. The test assumed most "
    "would, so it is less likely than planned to catch a real improvement."
)
POWER_NO_REPEAT = (
    "This run did not score the jobs twice, so how much a score moves from one run to the next was not measured. "
    "The sample-size check assumed that no more than 1 job in 10 changes sides."
)

_TOO_FEW = "Too few jobs"


# --------------------------------------------------------------------------
# The summary
# --------------------------------------------------------------------------


def percent(k: int, n: int) -> int:
    """``k`` of ``n`` as a whole percent, rounded half up. 0 when ``n`` is 0."""
    return (200 * k + n) // (2 * n) if n else 0


@dataclass(frozen=True)
class ArmSummary:
    right: int
    poor_shown: int
    good_hidden: int
    target_below: int  # target-title jobs this arm scored 6 or less
    target_pushed: int | None  # of those, scored 7 or more by the base arm (None: no base arm)
    target_lowered: int | None  # target-title jobs this arm scored below the base arm, by any amount (None: no base)


@dataclass(frozen=True)
class Comparison:
    new: str
    base: str
    label: str
    verdict: stats.Verdict
    changed: int  # jobs that land on different sides of 7
    net: int  # net change in jobs scored right


@dataclass(frozen=True)
class Spread:
    n: int
    low: int
    mid: int
    high: int


@dataclass(frozen=True)
class Summary:
    n: int  # jobs in every comparison
    dropped: int
    n_test: int  # test jobs, dropped ones included
    groups: int  # families among the jobs in every comparison
    target_total: int
    arms: Mapping[str, ArmSummary]
    comparisons: tuple[Comparison, ...]
    noise: Comparison | None
    calibration: Mapping[str, calibration.Bands]
    spread: Spread | None


def _loop_params(results: Mapping[str, Any]) -> LoopParams:
    recorded = results.get("loop_params")
    return LoopParams(**recorded) if recorded else LoopParams()


def _comparison(
    new: str, base: str, jobs: Sequence[Mapping[str, Any]], pool: frozenset[int], *, control_base: str | None = None
) -> Comparison:
    """One comparison over ``jobs``. ``control_base`` names the arm whose lowering sets the random control."""

    def pairs(of: str, against: str) -> list[stats.PairRow]:
        return [stats.PairRow(j["family"], j["good_fit"], j[against], j[of]) for j in jobs]

    rows = pairs(new, base)
    diffs = stats.family_diffs(rows)
    if (new, base) == _REPEAT or (new, base) == ("arm2", "arm1"):
        verdict = stats.paired_verdict(list(diffs.values()))
    else:
        control = control_base or base
        excess = stats.lowering_excess(pairs(new, control), pool=pool)
        verdict = stats.lowering_verdict(list(diffs.values()), list(excess.values()))
    changed = sum((r.new >= _LINE) != (r.base >= _LINE) for r in rows)
    return Comparison(new, base, COMPARISON_LABELS[(new, base)], verdict, changed, sum(diffs.values()))


def summarize(results: Mapping[str, Any], *, split: str = "test") -> Summary:
    """Count the ``split`` jobs of a results file and judge each comparison.

    A job is left out of every comparison when its no-history or hint score is missing, or when the
    run scored no-history twice and the second score is missing.
    """
    repeat = bool(results.get("repeat_arm1"))
    in_split = [j for j in results["jobs"] if j["split"] == split]
    jobs = [
        j
        for j in in_split
        if j["arm1"] is not None and j["arm2"] is not None and not (repeat and j["arm1_repeat"] is None)
    ]
    pool = stats.pool_scores(_loop_params(results))

    arms: dict[str, ArmSummary] = {}
    for arm in ARMS:
        base = _BASE_OF.get(arm)
        targets = [j for j in jobs if j["target"]]
        below = [j for j in targets if j[arm] < _LINE]
        arms[arm] = ArmSummary(
            right=sum(stats.is_right(j[arm], j["good_fit"]) for j in jobs),
            poor_shown=sum((not j["good_fit"]) and j[arm] >= _LINE for j in jobs),
            good_hidden=sum(j["good_fit"] and j[arm] < _LINE for j in jobs),
            target_below=len(below),
            target_pushed=None if base is None else sum(j[base] >= _LINE for j in below),
            target_lowered=None if base is None else sum(j[arm] < j[base] for j in targets),
        )

    comparisons = [
        _comparison("arm2", "arm1", jobs, pool),
        _comparison("arm3", "arm1", jobs, pool),
        # The 3-against-2 control is the excess of arm 3 over arm 1: what the trial lowered.
        _comparison("arm3", "arm2", jobs, pool, control_base="arm1"),
        _comparison("derived", "arm2", jobs, pool),
    ]
    noise = _comparison(*_REPEAT, jobs, pool) if repeat else None

    bands = {
        arm: calibration.calibration_bands([(j[arm], j["outcome"]) for j in jobs], calibration.DEFAULT_PARAMS)
        for arm in ARMS
    }
    pattern = [j for j in jobs if j["segment"] in _PATTERN_SEGMENTS]
    spread = (
        Spread(
            n=len(pattern),
            low=sum(j["arm1"] <= _LINE - 1 for j in pattern),
            mid=sum(_LINE <= j["arm1"] <= _LINE + 1 for j in pattern),
            high=sum(j["arm1"] >= _LINE + 2 for j in pattern),
        )
        if pattern
        else None
    )
    return Summary(
        n=len(jobs),
        dropped=len(in_split) - len(jobs),
        n_test=len(in_split),
        groups=len({j["family"] for j in jobs}),
        target_total=sum(j["target"] for j in jobs),
        arms=arms,
        comparisons=tuple(comparisons),
        noise=noise,
        calibration=bands,
        spread=spread,
    )


def latest_results(results_dir: Path) -> Path | None:
    """The results file with the latest ``written_at`` in ``results_dir``, or None when there is none."""
    best: tuple[str, Path] | None = None
    for path in sorted(results_dir.glob("*.json")) if results_dir.is_dir() else []:
        written = json.loads(path.read_text(encoding="utf-8"))["written_at"]
        if best is None or written > best[0]:
            best = (written, path)
    return best[1] if best else None


# --------------------------------------------------------------------------
# The page
# --------------------------------------------------------------------------


def _power_sentence(results: Mapping[str, Any], summary: Summary) -> str:
    spread = summary.spread
    if spread is not None and spread.n > 0 and 2 * spread.mid < spread.n:
        # The sample-size check assumed most pattern jobs start at 7 or 8; here most did not.
        return POWER_LITTLE_ROOM.format(mid=spread.mid, n=spread.n)
    if summary.noise is None:
        return POWER_NO_REPEAT
    flips, n = summary.noise.changed, summary.n
    fields = {"flips": f"{flips:,}", "n": f"{n:,}", "pct": percent(flips, n), "groups": f"{summary.groups:,}"}
    steady = flips * 100 <= _POWER_MAX_FLIP_PERCENT * n and summary.groups >= _POWER_MIN_GROUPS
    return (POWER_ENOUGH if steady else POWER_WEAK).format(**fields)


def _headline(summary: Summary) -> str:
    verdicts = {(c.new, c.base): c.verdict for c in summary.comparisons}
    pushed = summary.arms["arm3"].target_pushed or 0
    target = TARGET_SOME.format(n=f"{pushed:,}", total=f"{summary.target_total:,}") if pushed else TARGET_NONE
    parts = [
        HINT[verdicts[("arm2", "arm1")]],
        TRIAL_VS_NONE[verdicts[("arm3", "arm1")]],
        TRIAL_VS_HINT[verdicts[("arm3", "arm2")]],
        target,
    ]
    if summary.dropped > 0:
        parts.append(DROPPED.format(d=f"{summary.dropped:,}", n=f"{summary.n_test:,}"))
    return " ".join(parts)


def _band_cell(band: calibration.Band) -> str:
    if not band.readable:
        return _TOO_FEW
    return f"{band.jobs:,} jobs, {percent(band.interviews, band.jobs)}% interviews"


def _table(header: Sequence[str], rows: Iterable[Sequence[str]]) -> list[str]:
    lines = ["| " + " | ".join(header) + " |", "|" + "---|" * len(header)]
    lines += ["| " + " | ".join(r) + " |" for r in rows]
    return lines


def _versions(results: Mapping[str, Any]) -> list[str]:
    def money(value: float | None) -> str:
        return f"${value:.2f}" if value is not None else "not known"

    params = ", ".join(f"{k} {v}" for k, v in sorted(results["loop_params"].items()))
    return [
        f"- Date of this run: {results['run_date']}",
        f"- Scorer model: {', '.join(results['models'])}, as reported by the AI provider for each call",
        f"- Scorer instructions: `config/roles/job_scorer.md`, SHA-256 `{results['role_sha256']}`",
        "- A later change to the scorer's model or instructions shows on this page only after the next run.",
        f"- Learning trial: version `{results['loop_version']}`, settings: {params}",
        f"- Made-up data: {results['corpus_size']:,} titles in all; data SHA-256 `{results['data_sha256']}`",
        f"- findajob version: {results['app_version']}",
        f"- Cost of this run: {money(results['actual_usd'])}, the sum of the AI provider's reported costs for each "
        f"call. The estimate before the run was {money(results['estimate_usd'])}.",
    ]


def _data_section(results: Mapping[str, Any]) -> list[str]:
    jobs = results["jobs"]
    test = [j for j in jobs if j["split"] == "test"]
    tune = [j for j in jobs if j["split"] != "test"]
    fam = lambda rows: len({j["family"] for j in rows})  # noqa: E731
    c = results["data_counts"]
    return [
        f"- {len(jobs):,} made-up job postings in {fam(jobs)} groups, across {c['fields']} fields. About two thirds "
        f"are in the made-up candidate's own field, as in a real search. {len(test):,} jobs ({fam(test)} groups) "
        f"are counted on this page; {len(tune):,} jobs ({fam(tune)} groups) are kept aside for any future tuning of "
        "the trial's settings and are not counted here.",
        f"- A separate made-up history of {c['rejects']:,} turned-down jobs with reasons, {c['advances']:,} jobs the "
        f"candidate moved forward, {c['interviews']:,} interviews, {c['offers']:,} offers and "
        f"{c['employer_rejections']:,} rejections from employers. None of these jobs is among the scored ones.",
        "- Some poor fits look right on paper and are only shown up by the history, for example a kind of job the "
        "candidate keeps turning down. How large any difference is depends on how many such jobs the set holds, so "
        "the numbers say whether each way can use a pattern that is there, not how often real searches have one.",
        "- Some good fits sit next to jobs the history turned down once or twice. If a way pushes one of them below "
        "7, this page counts it as a good fit hidden.",
        "- The history was written so that the learning trial's rules pick up most of those patterns. The run "
        "measures what that is worth next to what the AI does with the same history.",
        "- The old hint showed the AI up to six turned-down titles for each reason, sorted alphabetically, so the AI "
        "saw only part of the history. The exact text is in `evals/learning_loop/hint_block.txt`.",
        "- All names, employers, places and postings are invented. The files are in `evals/learning_loop/`.",
    ]


def render_page(results: Mapping[str, Any], summary: Summary) -> str:
    """The results page as Markdown. Only ``results`` and ``summary`` go in, so the same inputs give the same text."""
    s = summary
    out: list[str] = [
        "# Does findajob score better when it knows what you turned down?",
        "",
        f"_Last run: {results['run_date']} (UTC)._",
    ]
    if results["replayed"]:
        out.append(
            f"_The AI scores are from {results['llm_run_date']}; the learning trial was recomputed on "
            f"{results['run_date']} (UTC) without new AI calls._"
        )
    out += [
        "",
        "findajob learns from the jobs you turn down and from what happened with the ones you applied to. This page "
        "checks whether that makes its scores better. It uses only made-up jobs, a made-up candidate and a made-up "
        "history: no real person's search, and no data from any findajob instance. There is one made-up candidate, "
        f"{results['candidate']}. So this page shows whether the learning can "
        "help when a pattern is there, not that it helps every user.",
        "",
        "## The short answer",
        "",
        _headline(s),
        "",
        "These results come from made-up data. They switch nothing on: whether the learning trial should ever change "
        "real scores is the operator's decision.",
        "",
        "## What was compared",
        "",
        "findajob scored the same made-up jobs in four ways.",
        "",
        *_table(
            ("Way", "What findajob knew"),
            [
                ("No history", "Nothing about past choices."),
                (
                    "The old hint",
                    "The list of turned-down jobs that findajob gave the AI until 2026-11-30, when it was dropped "
                    "(#1391).",
                ),
                (
                    "The learning trial",
                    "The no-history scores, then lowered by code that compares each job with similar past jobs. "
                    "findajob runs this alongside its real scores and changes them only on an instance where it has "
                    "been switched on.",
                ),
                ("Hint plus trial", "The old hint's scores, lowered by the same code."),
            ],
        ),
        "",
        "Hint plus trial counts the history twice: once in the hint the AI read, and again in the code. Its numbers "
        "are shown because they help decide whether the hint should stay if the trial is ever switched on, but they "
        "are not a fair comparison with the other three ways.",
        "",
        "## How the scores were judged",
        "",
        "Each made-up job has a label written in advance: a good fit for the made-up candidate, or a poor fit. "
        "findajob shows a job on your list when it scores 7 or more. A score counts as right when a good fit scored "
        "7 or more, or a poor fit scored 6 or less.",
        "",
        "## Results",
        "",
        *_table(
            ("Way", "Jobs scored right", "Poor fits shown (7 or more)", "Good fits hidden (6 or less)"),
            [
                (
                    WAYS[a],
                    f"{s.arms[a].right:,} of {s.n:,} ({percent(s.arms[a].right, s.n)}%)",
                    f"{s.arms[a].poor_shown:,}",
                    f"{s.arms[a].good_hidden:,}",
                )
                for a in ARMS
            ],
        ),
        "",
        "## Differences",
        "",
        *_table(
            ("Comparison", "Jobs that changed sides", "Net change in jobs scored right", "Verdict"),
            [
                (c.label, f"{c.changed:,}", f"{c.net:+,}", VERDICT_WORDS[c.verdict])
                for c in (*s.comparisons, *([s.noise] if s.noise else []))
            ],
        ),
        "",
        "- The same jobs go through every way, so each comparison looks only at the jobs that land on different "
        "sides of 7.",
        "- Similar jobs were made from the same template and tend to be scored alike, so they are counted together "
        "in groups of 8. A difference counts only when it holds across many groups, not just a few: a verdict needs "
        "at least 10 groups that differ, and a result that would happen by chance less than 1 time in 20.",
        "- The learning trial can only lower a score, and only a job scored 7 or 8 can drop below 7. Lowering such "
        "jobs at random would already help whenever many of them are poor fits. So the learning trial counts as "
        "better only if the jobs it lowered were poorer fits than the jobs scored 7 or 8 in general, by a margin "
        "that would happen by chance less than 1 time in 200.",
    ]
    if s.spread is not None:
        out.append("- " + SPREAD.format(low=s.spread.low, n=s.spread.n, mid=s.spread.mid, high=s.spread.high))
    out += [
        "- " + _power_sentence(results, s),
        "- The checks behind these rules are in "
        "[the sample-size note](superpowers/experiments/2026-11-30-1331-eval-power.md).",
        "",
        "## The candidate's own target titles",
        "",
        "The made-up candidate's profile names the jobs they are looking for. The made-up history turns some of "
        "those jobs down and moves others forward, which is the hardest case for any learning: a title the "
        "candidate wants but has also passed on. The learning trial's rules never lower such a job for its title "
        "once a similar job has moved forward; a reason about the employer can still lower it.",
        "",
        *_table(
            (
                "Way",
                "Target-title jobs scored 6 or less",
                "Of those, 7 or more before this way",
                "Scored lower (by any amount)",
            ),
            [
                (
                    WAYS[a],
                    f"{s.arms[a].target_below:,} of {s.target_total:,}",
                    "—" if s.arms[a].target_pushed is None else f"{s.arms[a].target_pushed:,}",
                    "—" if s.arms[a].target_lowered is None else f"{s.arms[a].target_lowered:,}",
                )
                for a in ARMS
            ],
        ),
        "",
        "## Do higher scores lead to interviews? (made-up outcomes)",
        "",
        "Each made-up job was also given a made-up outcome, drawn from its label before any scoring: a good fit had "
        "a 1 in 4 chance of an interview, a poor fit a 1 in 25 chance, and 1 in 5 interviews became an offer. This "
        "runs findajob's \"Do higher scores lead to interviews?\" check on each way's scores. It shows whether each "
        "way's scores line up with these made-up outcomes; it says nothing about real employers.",
        "",
        *_table(
            ("Way", "6 or lower", "7", "8", "9–10", "Answer"),
            [
                (
                    WAYS[a],
                    *(_band_cell(b) for b in s.calibration[a].bands),
                    CALIBRATION_WORDS[s.calibration[a].verdict],
                )
                for a in ARMS
            ],
        ),
        "",
        "## The made-up data",
        "",
        *_data_section(results),
        "",
        "## Versions",
        "",
        *_versions(results),
        "",
        "## How and when this is re-run",
        "",
        "Re-run this page when the scorer's model or instructions change, when the learning trial's version "
        "changes, and before anyone decides whether the learning trial should change real scores. Each run "
        "replaces this page and is dated at the top; the results of every run stay in "
        "`evals/learning_loop/results/`.",
        "",
        "To see the cost first, run `uv run python scripts/eval_learning_loop.py` from a findajob checkout. It "
        "prints an estimate and makes no AI call. To run it, add `--run --max-usd <dollars>`, with "
        "`OPENROUTER_API_KEY` set in your shell; it stops starting new calls before the spend, as the AI provider "
        "reports it, would pass that amount. It uses only the made-up data in `evals/learning_loop/` and a scratch "
        "folder it deletes after a run it publishes; a run it cannot publish keeps the folder and prints where it "
        "is. It records no cost in any findajob instance. The spend shows on your OpenRouter account, not on "
        "findajob's Spending page.",
        "",
        "Changing only the learning trial's settings needs no new AI calls: "
        "`uv run python scripts/eval_learning_loop.py --replay evals/learning_loop/results/<date>.json` "
        "recomputes the trial from the saved scores.",
    ]
    return "\n".join(out) + "\n"
