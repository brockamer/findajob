# ruff: noqa: F811 - the imported `scratch` fixture is named again as a test argument
"""The #1331 results page: the summary, the fixed copy, replay and the tracked page."""

from __future__ import annotations

import json
import math
import re
from datetime import UTC, datetime
from pathlib import Path

import pytest

from findajob import calibration
from findajob.evals import learning_loop as ll
from findajob.evals import made_up_data, report, stats
from findajob.evals.report import render_page, summarize
from findajob.profile import target_company_names
from tests.test_eval_learning_loop import DATA_DIR, REPO_ROOT, _no_calls, scratch  # noqa: F401

# ---------------------------------------------------------------- builders


def _job(
    job_id: str,
    family: str,
    *,
    good: bool = True,
    arm1: int | None = 8,
    arm2: int | None = 8,
    arm3: int | None = None,
    derived: int | None = None,
    repeat: int | None = None,
    split: str = "test",
    target: bool = False,
    segment: str = "profile_fit",
    outcome: str = "no_interview",
) -> dict:
    return {
        "id": job_id,
        "family": family,
        "split": split,
        "segment": segment,
        "good_fit": good,
        "outcome": outcome,
        "target": target,
        "arm1": arm1,
        "arm2": arm2,
        "arm1_repeat": repeat,
        "arm3": arm1 if arm3 is None else arm3,
        "derived": arm2 if derived is None else derived,
        "arm3_status": "applied",
        "derived_status": "applied",
    }


def _results(jobs: list[dict], **over) -> dict:
    base = {
        "schema": 1,
        "written_at": "2026-11-30T12:00:00+00:00",
        "run_date": "2026-11-30",
        "llm_run_date": "2026-11-30",
        "replayed": False,
        "complete": True,
        "models": ["openrouter:vendor/model"],
        "role_sha256": "a" * 64,
        "schema_sha256": "b" * 64,
        "data_sha256": "c" * 64,
        "app_version": "9.9.9",
        "loop_version": "outcome-v1",
        "loop_params": {"theta": 0.6, "k": 4.0},
        "corpus_size": 1755,
        "candidate": "a nurse moving into nurse leadership or clinical education",
        "estimate_usd": 3.456,
        "actual_usd": 2.5,
        "calls": 0,
        "failures": 0,
        "repeat_arm1": False,
        "data_counts": {
            "fields": 6,
            "rejects": 205,
            "advances": 30,
            "interviews": 8,
            "offers": 1,
            "employer_rejections": 12,
        },
        "jobs": jobs,
    }
    return {**base, **over}


def _page(results: dict) -> str:
    return render_page(results, summarize(results))


def _many(n_families: int, *, flips: int = 0, **kw) -> list[dict]:
    """``n_families`` one-job families, scored twice with no history; ``flips`` of them change sides."""
    out = []
    for i in range(n_families):
        out.append(_job(f"j{i:04d}", f"f{i:04d}", arm1=8, arm2=8, repeat=6 if i < flips else 8, **kw))
    return out


# ------------------------------------------------------------- fixed text


def test_sentence_sets_are_the_agreed_text() -> None:
    assert report.HINT == {
        "better": "The old hint scored more of the made-up jobs right than no history did.",
        "worse": "The old hint scored fewer of the made-up jobs right than no history did.",
        "no_clear_difference": "The old hint made no clear difference compared with no history.",
        "not_enough": "The old hint changed too few jobs to say whether it helps.",
    }
    assert report.TRIAL_VS_NONE == {
        "better": "The learning trial scored more jobs right than no history did, and more than lowering the same "
        "number of jobs at random would have.",
        "worse": "The learning trial scored fewer jobs right than no history did.",
        "no_clear_difference": "The learning trial made no clear difference compared with no history.",
        "not_beyond_random": "The learning trial scored more jobs right than no history did, but lowering the same "
        "number of jobs at random would have done about as well, so this does not show that it learned anything.",
        "not_enough": "The learning trial changed too few jobs to say whether it helps.",
    }
    assert report.TRIAL_VS_HINT == {
        "better": "The learning trial scored more jobs right than the old hint.",
        "worse": "The old hint scored more jobs right than the learning trial.",
        "no_clear_difference": "Compared with the old hint, the learning trial made no clear difference.",
        "not_beyond_random": "Against the old hint, the learning trial did no better than lowering jobs at random.",
        "not_enough": "Too few jobs differ between the learning trial and the old hint to compare them.",
    }
    assert report.TARGET_NONE == "The learning trial did not push any of the candidate's own target-title jobs below 7."
    assert report.TARGET_SOME == "The learning trial pushed {n} of the candidate's {total} target-title jobs below 7."
    assert report.DROPPED == (
        "{d} of the {n} jobs got no score from the AI in at least one run and are left out of every comparison."
    )
    assert report.SPREAD == (
        "Some poor fits can only be spotted from past rejections. With no history, the AI scored {low:,} of these "
        "{n:,} jobs 6 or below, {mid:,} at 7 or 8, and {high:,} at 9 or 10. The learning trial can only move the "
        "7s and 8s below 7, so that is how much room it had."
    )
    assert report.POWER_ENOUGH == (
        "Scored twice with no history, {flips} of {n} jobs ({pct}%) landed on the other side of 7. At that much "
        "movement, and with {groups} groups of similar jobs, the sample-size check found that a learning trial that "
        "really works on the pattern jobs is called better about 8 times in 10, and one that does nothing is called "
        "better fewer than 3 times in 100."
    )
    assert report.POWER_WEAK == (
        "Scored twice with no history, {flips} of {n} jobs ({pct}%) landed on the other side of 7. That is more "
        "movement, or fewer groups of similar jobs, than the sample-size check allowed for, so a real gain is more "
        "likely to be missed here."
    )
    assert report.POWER_LITTLE_ROOM == (
        "Only {mid:,} of the {n:,} jobs that past rejections should catch started at 7 or 8. The test assumed most "
        "would, so it is less likely than planned to catch a real improvement."
    )
    assert report.POWER_NO_REPEAT == (
        "This run did not score the jobs twice, so how much a score moves from one run to the next was not measured. "
        "The sample-size check assumed that no more than 1 job in 10 changes sides."
    )
    assert report.COMPARISON_LABELS == {
        ("arm2", "arm1"): "The old hint against no history",
        ("arm3", "arm1"): "The learning trial against no history",
        ("arm3", "arm2"): "The learning trial against the old hint",
        ("derived", "arm2"): "Hint plus trial against the old hint",
        ("arm1_repeat", "arm1"): "No history, scored a second time, against the first time",
    }
    assert report.VERDICT_WORDS == {
        "better": "Better",
        "worse": "Worse",
        "no_clear_difference": "No clear difference",
        "not_beyond_random": "No better than lowering jobs at random",
        "not_enough": "Too few differences to say",
    }
    assert report.CALIBRATION_WORDS == {
        "yes": "Higher scores led to more interviews.",
        "no_clear_difference": "No clear difference between score ranges.",
        "opposite": "Higher scores led to fewer interviews.",
        "not_enough": "Not enough made-up outcomes to say.",
    }
    assert report.WAYS == {
        "arm1": "No history",
        "arm2": "The old hint",
        "arm3": "The learning trial",
        "derived": "Hint plus trial",
    }
    assert report.NOISE_WAY == "No history, second time"


FIXED_PARAGRAPHS = [
    "# Does findajob score better when it knows what you turned down?",
    "_Last run: 2026-11-30 (UTC)._",
    "findajob learns from the jobs you turn down and from what happened with the ones you applied to. This page "
    "checks whether that makes its scores better. It uses only made-up jobs, a made-up candidate and a made-up "
    "history: no real person's search, and no data from any findajob instance. There is one made-up candidate, a "
    "nurse moving into nurse leadership or clinical education. So this page shows whether the learning can help "
    "when a pattern is there, not that it helps every user.",
    "These results come from made-up data. They switch nothing on: whether the learning trial should ever change "
    "real scores is the operator's decision.",
    "findajob scored the same made-up jobs in four ways.",
    "| Way | What findajob knew |\n|---|---|\n| No history | Nothing about past choices. |\n"
    "| The old hint | The list of turned-down jobs that findajob gave the AI until 2026-11-30, when it was dropped "
    "(#1391). |\n"
    "| The learning trial | The no-history scores, then lowered by code that compares each job with similar past "
    "jobs. findajob runs this alongside its real scores and changes them only on an instance where it has been "
    "switched on. |\n"
    "| Hint plus trial | The old hint's scores, lowered by the same code. |",
    "Hint plus trial counts the history twice: once in the hint the AI read, and again in the code. Its numbers are "
    "shown because they help decide whether the hint should stay if the trial is ever switched on, but they are not "
    "a fair comparison with the other three ways.",
    "Each made-up job has a label written in advance: a good fit for the made-up candidate, or a poor fit. findajob "
    "shows a job on your list when it scores 7 or more. A score counts as right when a good fit scored 7 or more, "
    "or a poor fit scored 6 or less.",
    "| Way | Jobs scored right | Poor fits shown (7 or more) | Good fits hidden (6 or less) |\n|---|---|---|---|",
    "| Comparison | Jobs that changed sides | Net change in jobs scored right | Verdict |\n|---|---|---|---|",
    "- The same jobs go through every way, so each comparison looks only at the jobs that land on different sides "
    "of 7.",
    "- Similar jobs were made from the same template and tend to be scored alike, so they are counted together in "
    "groups of 8. A difference counts only when it holds across many groups, not just a few: a verdict needs at "
    "least 10 groups that differ, and a result that would happen by chance less than 1 time in 20.",
    "- The learning trial can only lower a score, and only a job scored 7 or 8 can drop below 7. Lowering such jobs "
    "at random would already help whenever many of them are poor fits. So the learning trial counts as better only "
    "if the jobs it lowered were poorer fits than the jobs scored 7 or 8 in general, by a margin that would happen "
    "by chance less than 1 time in 200.",
    "- The checks behind these rules are in "
    "[the sample-size note](superpowers/experiments/2026-11-30-1331-eval-power.md).",
    "The made-up candidate's profile names the jobs they are looking for. The made-up history turns some of those "
    "jobs down and moves others forward, which is the hardest case for any learning: a title the candidate wants "
    "but has also passed on. The learning trial's rules never lower such a job for its title once a similar job has "
    "moved forward; a reason about the employer can still lower it.",
    "| Way | Target-title jobs scored 6 or less | Of those, 7 or more before this way | Scored lower (by any amount) "
    "|\n|---|---|---|---|",
    "Each made-up job was also given a made-up outcome, drawn from its label before any scoring: a good fit had a "
    "1 in 4 chance of an interview, a poor fit a 1 in 25 chance, and 1 in 5 interviews became an offer. This runs "
    "findajob's \"Do higher scores lead to interviews?\" check on each way's scores. It shows whether each way's "
    "scores line up with these made-up outcomes; it says nothing about real employers.",
    "| Way | 6 or lower | 7 | 8 | 9–10 | Answer |\n|---|---|---|---|---|---|",
    "- 3 made-up job postings in 3 groups, across 6 fields. About two thirds are in the made-up candidate's own "
    "field, as in a real search. 2 jobs (2 groups) are counted on this page; 1 jobs (1 groups) are kept aside for "
    "any future tuning of the trial's settings and are not counted here.",
    "- A separate made-up history of 205 turned-down jobs with reasons, 30 jobs the candidate moved forward, 8 "
    "interviews, 1 offers and 12 rejections from employers. None of these jobs is among the scored ones.",
    "- Some poor fits look right on paper and are only shown up by the history, for example a kind of job the "
    "candidate keeps turning down. How large any difference is depends on how many such jobs the set holds, so the "
    "numbers say whether each way can use a pattern that is there, not how often real searches have one.",
    "- Some good fits sit next to jobs the history turned down once or twice. If a way pushes one of them below 7, "
    "this page counts it as a good fit hidden.",
    "- The history was written so that the learning trial's rules pick up most of those patterns. The run measures "
    "what that is worth next to what the AI does with the same history.",
    "- The old hint showed the AI up to six turned-down titles for each reason, sorted alphabetically, so the AI saw "
    "only part of the history. The exact text is in `evals/learning_loop/hint_block.txt`.",
    "- All names, employers, places and postings are invented. The files are in `evals/learning_loop/`.",
    "- Date of this run: 2026-11-30",
    "- Scorer model: openrouter:vendor/model, as reported by the AI provider for each call",
    f"- Scorer instructions: `config/roles/job_scorer.md`, SHA-256 `{'a' * 64}`",
    "- A later change to the scorer's model or instructions shows on this page only after the next run.",
    "- Learning trial: version `outcome-v1`, settings: k 4.0, theta 0.6",
    f"- Made-up data: 1,755 titles in all; data SHA-256 `{'c' * 64}`",
    "- findajob version: 9.9.9",
    "- Cost of this run: $2.50, the sum of the AI provider's reported costs for each call. The estimate before the "
    "run was $3.46.",
    "## How and when this is re-run\n\n"
    "Re-run this page when the scorer's model or instructions change, when the learning trial's version changes, "
    "and before anyone decides whether the learning trial should change real scores. Each run replaces this page "
    "and is dated at the top; the results of every run stay in `evals/learning_loop/results/`.\n\n"
    "To see the cost first, run `uv run python scripts/eval_learning_loop.py` from a findajob checkout. It prints "
    "an estimate and makes no AI call. To run it, add `--run --max-usd <dollars>`, with `OPENROUTER_API_KEY` set in "
    "your shell; it stops starting new calls before the spend, as the AI provider reports it, would pass that "
    "amount. It uses only the made-up data in `evals/learning_loop/` and a scratch folder it deletes after a run it "
    "publishes; a run it cannot publish keeps the folder and prints where it is. It records no cost in any "
    "findajob instance. The spend shows on your OpenRouter account, not on findajob's Spending page.\n\n"
    "Changing only the learning trial's settings needs no new AI calls: "
    "`uv run python scripts/eval_learning_loop.py --replay evals/learning_loop/results/<date>.json` recomputes the "
    "trial from the saved scores.",
]


def test_page_fixed_copy() -> None:
    jobs = [_job("a", "f1"), _job("b", "f2", good=False), _job("c", "f3", split="tune")]
    page = _page(_results(jobs))
    for paragraph in FIXED_PARAGRAPHS:
        assert paragraph in page, paragraph
    assert not re.search(r"shadow|would-score|evidence", page, re.I)
    assert page.endswith("\n") and not page.endswith("\n\n")


def _one_in(p: float) -> int:
    """The page's 'N in M' for a probability: whole numbers, tens above 100."""
    value = 1 / p
    return round(value) if value < 100 else int(round(value, -1))


def test_page_figures_are_the_constants_they_state() -> None:
    page = _page(_results([_job("a", "f1")]))
    assert f"in groups of {made_up_data.JOBS_PER_FAMILY}. A difference" in page
    assert f"at least {stats.MIN_FAMILIES} groups that differ" in page
    two_sided = math.erfc(stats.Z_CRITICAL / math.sqrt(2))
    one_sided = math.erfc(stats.CONTROL_Z_CRITICAL / math.sqrt(2)) / 2
    assert f"less than 1 time in {_one_in(two_sided)}." in page and _one_in(two_sided) == 20
    assert f"less than 1 time in {_one_in(one_sided)}." in page and _one_in(one_sided) == 200
    fit, poor = (_one_in(p) for p in (made_up_data.P_INTERVIEW_FIT, made_up_data.P_INTERVIEW_POOR))
    assert (fit, poor) == (4, 25)
    assert f"a good fit had a 1 in {fit} chance of an interview, a poor fit a 1 in {poor} chance" in page
    assert f"and 1 in {_one_in(made_up_data.P_OFFER_GIVEN_INTERVIEW)} interviews became an offer" in page


def test_about_two_thirds_is_the_candidates_own_field_share() -> None:
    data = made_up_data.load_data()
    own = sum(j.field == "nursing" for j in data.jobs) / len(data.jobs)
    assert "About two thirds are in the made-up candidate's own field" in _page(_results([_job("a", "f1")]))
    assert abs(own - 2 / 3) < 0.05, own


def test_the_candidate_line_comes_from_the_results_not_from_python() -> None:
    page = _page(_results([_job("a", "f1")], candidate="a pilot moving into flight instruction"))
    assert "There is one made-up candidate, a pilot moving into flight instruction. So this page" in page
    assert "nurse" not in page
    assert not re.search(r"nurs|clinical", Path(report.__file__).read_text(encoding="utf-8"), re.I)


def test_the_candidate_line_is_tracked_data_and_reaches_the_results() -> None:
    data = made_up_data.load_data()
    assert data.candidate == "a nurse moving into nurse leadership or clinical education"
    assert (
        ll.build_results(
            {}, jobs=[], data=data, history=made_up_data.history_for_loop(data), arm1={}, arm2={}, repeat={}
        )["candidate"]
        == data.candidate
    )


def test_replay_line_only_on_a_replayed_page() -> None:
    results = _results([_job("a", "f1")], replayed=True, llm_run_date="2026-11-20", run_date="2026-11-30")
    page = _page(results)
    assert (
        "_Last run: 2026-11-30 (UTC)._\n_The AI scores are from 2026-11-20; the learning trial was recomputed on "
        "2026-11-30 (UTC) without new AI calls._"
    ) in page
    assert "recomputed on" not in _page(_results([_job("a", "f1")]))


# ---------------------------------------------------------------- headline


def _stub_verdicts(monkeypatch: pytest.MonkeyPatch, *, paired: str, lowering: str) -> None:
    monkeypatch.setattr(stats, "paired_verdict", lambda diffs: paired)
    monkeypatch.setattr(stats, "lowering_verdict", lambda diffs, excess: lowering)


def _headline(page: str) -> str:
    return page.split("## The short answer\n\n")[1].split("\n\n")[0]


@pytest.mark.parametrize("verdict", ["better", "worse", "no_clear_difference", "not_enough"])
def test_hint_sentence_follows_its_verdict(monkeypatch: pytest.MonkeyPatch, verdict: str) -> None:
    _stub_verdicts(monkeypatch, paired=verdict, lowering="better")
    assert _headline(_page(_results([_job("a", "f1")]))).startswith(report.HINT[verdict] + " ")


@pytest.mark.parametrize("verdict", ["better", "worse", "no_clear_difference", "not_beyond_random", "not_enough"])
def test_trial_sentences_follow_their_verdicts(monkeypatch: pytest.MonkeyPatch, verdict: str) -> None:
    _stub_verdicts(monkeypatch, paired="better", lowering=verdict)
    headline = _headline(_page(_results([_job("a", "f1")])))
    assert f" {report.TRIAL_VS_NONE[verdict]} {report.TRIAL_VS_HINT[verdict]} " in headline


def test_target_sentence_zero_and_n_forms() -> None:
    held = [_job("a", "f1", target=True, arm1=6, arm3=6), _job("b", "f2", target=True, arm1=8, arm3=8)]
    assert report.TARGET_NONE in _headline(_page(_results(held)))
    pushed = [_job("a", "f1", target=True, arm1=8, arm3=6), _job("b", "f2", target=True, arm1=8, arm3=8)]
    headline = _headline(_page(_results(pushed)))
    assert "The learning trial pushed 1 of the candidate's 2 target-title jobs below 7." in headline
    assert report.TARGET_NONE not in headline


def test_dropped_sentence_only_when_jobs_were_dropped() -> None:
    clean = _headline(_page(_results([_job("a", "f1"), _job("b", "f2")])))
    assert "left out of every comparison" not in clean
    jobs = [_job("a", "f1"), _job("b", "f2", arm2=None), _job("c", "f3", split="tune", arm1=None)]
    headline = _headline(_page(_results(jobs)))
    assert headline.endswith(
        "1 of the 2 jobs got no score from the AI in at least one run and are left out of every comparison."
    )


# ------------------------------------------------------------------- power


def _power_line(page: str) -> str:
    (line,) = [ln for ln in page.splitlines() if ln.startswith(("- Scored twice", "- This run did not", "- Only "))]
    return line[2:]


def test_power_sentence_variants() -> None:
    def page_for(n_families: int, flips: int) -> str:
        return _page(_results(_many(n_families, flips=flips), repeat_arm1=True))

    # exactly 10% flips and exactly 150 groups: the first form
    assert _power_line(page_for(150, 15)) == report.POWER_ENOUGH.format(flips=15, n=150, pct=10, groups=150)
    # 157 groups, no flips: the first form
    assert _power_line(page_for(157, 0)) == report.POWER_ENOUGH.format(flips=0, n=157, pct=0, groups=157)
    # 149 groups: the second form
    assert _power_line(page_for(149, 0)) == report.POWER_WEAK.format(flips=0, n=149, pct=0, groups=149)
    # more than 10% flips: the second form
    assert _power_line(page_for(150, 16)) == report.POWER_WEAK.format(flips=16, n=150, pct=11, groups=150)
    # no repeat pass
    assert _power_line(_page(_results(_many(150)))) == report.POWER_NO_REPEAT


def _pattern_jobs(n: int, mid: int, *, flips: int = 0) -> list[dict]:
    """``n`` one-job pattern families; ``mid`` of them scored 8 with no history, the rest 5."""
    return [
        _job(
            f"p{i:04d}",
            f"fp{i:04d}",
            segment="role_pattern",
            arm1=8 if i < mid else 5,
            arm2=8 if i < mid else 5,
            repeat=(5 if i < flips else 8) if i < mid else 5,
        )
        for i in range(n)
    ]


def test_power_sentence_gives_way_when_the_trial_had_little_room() -> None:
    def power(jobs: list[dict], **over) -> str:
        return _power_line(_page(_results(jobs, **over)))

    # exactly half of the pattern jobs at 7 or 8: the usual rules still apply (here: too few groups)
    half = _pattern_jobs(10, 5)
    assert power(half, repeat_arm1=True) == report.POWER_WEAK.format(flips=0, n=10, pct=0, groups=10)
    assert power(half) == report.POWER_NO_REPEAT
    # one fewer than half: the new sentence, whichever of the existing forms would have applied
    short = _pattern_jobs(10, 4)
    little = report.POWER_LITTLE_ROOM.format(mid=4, n=10)
    assert power(short, repeat_arm1=True) == little
    assert power(short) == little
    # and with enough groups and steady scores, which would have been the first form
    many = _pattern_jobs(300, 149)
    assert power(many, repeat_arm1=True) == report.POWER_LITTLE_ROOM.format(mid=149, n=300)
    assert power(_pattern_jobs(300, 150), repeat_arm1=True) == report.POWER_ENOUGH.format(
        flips=0, n=300, pct=0, groups=300
    )
    # no pattern jobs at all: nothing to compare, so the old rules apply
    assert power(_many(150), repeat_arm1=True) == report.POWER_ENOUGH.format(flips=0, n=150, pct=0, groups=150)


def test_power_sentence_counts_carry_thousands_separators() -> None:
    page = _page(_results(_many(1200, flips=120), repeat_arm1=True))
    assert _power_line(page) == report.POWER_ENOUGH.format(flips="120", n="1,200", pct=10, groups="1,200")
    assert "120 of 1,200 jobs (10%)" in _power_line(page) and "with 1,200 groups" in _power_line(page)


# ----------------------------------------------------------------- summary


def test_arm_summary_counts() -> None:
    # 8 jobs. arm1: only the first scores right.
    jobs = [
        _job("a", "f1", good=True, arm1=8, arm2=6),
        _job("b", "f2", good=True, arm1=6, arm2=8),
        _job("c", "f3", good=False, arm1=8, arm2=6),
        _job("d", "f4", good=False, arm1=8, arm2=6),
        _job("e", "f5", good=True, arm1=6, arm2=8),
        _job("f", "f6", good=True, arm1=6, arm2=8),
        _job("g", "f7", good=False, arm1=9, arm2=6),
        _job("h", "f8", good=True, arm1=6, arm2=8),
    ]
    s = summarize(_results(jobs))
    assert s.n == 8 and s.dropped == 0 and s.groups == 8
    arm1 = s.arms["arm1"]
    assert (arm1.right, arm1.poor_shown, arm1.good_hidden) == (1, 3, 4)
    arm2 = s.arms["arm2"]
    assert (arm2.right, arm2.poor_shown, arm2.good_hidden) == (7, 0, 1)
    page = _page(_results(jobs))
    assert "| No history | 1 of 8 (13%) | 3 | 4 |" in page  # 12.5% rounds half up
    assert "| The old hint | 7 of 8 (88%) | 0 | 1 |" in page


def test_percent_rounds_half_up() -> None:
    assert [report.percent(k, 8) for k in range(9)] == [0, 13, 25, 38, 50, 63, 75, 88, 100]
    assert report.percent(0, 0) == 0


def test_target_table_counts_pushed_against_the_base_arm() -> None:
    jobs = [
        _job("a", "f1", target=True, arm1=8, arm2=7, arm3=6, derived=6),
        _job("b", "f2", target=True, arm1=6, arm2=6, arm3=6, derived=6),
        _job("c", "f3", target=True, arm1=8, arm2=8, arm3=8, derived=8),
    ]
    s = summarize(_results(jobs))
    assert s.target_total == 3
    assert (s.arms["arm1"].target_below, s.arms["arm1"].target_pushed) == (1, None)
    assert (s.arms["arm2"].target_below, s.arms["arm2"].target_pushed) == (1, 0)  # 6 against arm 1's 6
    assert (s.arms["arm3"].target_below, s.arms["arm3"].target_pushed) == (2, 1)
    # the derived arm is measured against arm 2, not arm 1
    assert (s.arms["derived"].target_below, s.arms["derived"].target_pushed) == (2, 1)
    page = _page(_results(jobs))
    assert "| No history | 1 of 3 | — | — |" in page
    assert "| The learning trial | 2 of 3 | 1 | 1 |" in page
    assert "| The old hint | 1 of 3 | 0 | 1 |" in page


def test_target_table_counts_jobs_lowered_by_any_amount() -> None:
    jobs = [
        _job("a", "f1", target=True, arm1=9, arm2=9, arm3=8, derived=9),  # 9 to 8: lowered, still above 7
        _job("b", "f2", target=True, arm1=8, arm2=8, arm3=8, derived=7),  # derived lowered from arm 2
        _job("c", "f3", target=True, arm1=7, arm2=8, arm3=6, derived=9),  # arm 2 raised: not lowered
        _job("d", "f4", target=False, arm1=9, arm2=9, arm3=5, derived=5),  # not a target title
    ]
    s = summarize(_results(jobs))
    assert s.arms["arm1"].target_lowered is None
    assert s.arms["arm2"].target_lowered == 0
    assert s.arms["arm3"].target_lowered == 2
    assert s.arms["derived"].target_lowered == 1  # measured against arm 2, like "pushed below 7"
    # nothing crosses 7, so the headline stays "did not push" while the table shows the lowering
    held = _headline(_page(_results(jobs[:2])))
    assert report.TARGET_NONE in held
    assert "| The learning trial | 0 of 2 | 0 | 1 |" in _page(_results(jobs[:2]))


def test_summary_uses_test_split_only() -> None:
    test_jobs = [_job("a", "f1", good=True, arm1=8), _job("b", "f2", good=False, arm1=6)]
    tune = [_job("t1", "f3", good=False, arm1=9, arm2=9, split="tune", target=True, segment="role_pattern")]
    plain, with_tune = summarize(_results(test_jobs)), summarize(_results(test_jobs + tune))
    assert with_tune.arms == plain.arms
    assert with_tune.n == plain.n == 2 and with_tune.dropped == 0
    assert with_tune.target_total == 0 and with_tune.spread is None
    assert with_tune.comparisons == plain.comparisons
    assert with_tune.calibration["arm1"].jobs == 2


def test_job_missing_in_any_llm_pass_is_dropped_everywhere() -> None:
    jobs = [_job("a", "f1"), _job("b", "f2", arm2=None, outcome="interview", target=True)]
    s = summarize(_results(jobs))
    assert s.n == 1 and s.dropped == 1 and s.n_test == 2
    assert all(a.right + a.poor_shown + a.good_hidden <= 1 for a in s.arms.values())
    assert s.target_total == 0
    assert all(b.jobs == 1 for b in s.calibration.values())
    assert s.groups == 1
    # a null repeat score drops a job only when the run scored twice
    twice = _results([_job("a", "f1", repeat=8), _job("b", "f2", repeat=None)], repeat_arm1=True)
    assert summarize(twice).n == 1
    assert summarize(_results([_job("a", "f1", repeat=8), _job("b", "f2", repeat=None)])).n == 2


def test_arm1_spread_of_pattern_families() -> None:
    jobs = [
        _job("a", "f1", segment="role_pattern", arm1=3),
        _job("b", "f2", segment="role_pattern", arm1=6),
        _job("c", "f3", segment="company_pattern", arm1=7),
        _job("d", "f4", segment="company_pattern", arm1=8),
        _job("e", "f5", segment="company_pattern", arm1=9),
        _job("f", "f6", segment="profile_fit", arm1=9),
        _job("g", "f7", segment="role_pattern", arm1=9, split="tune"),
        _job("h", "f8", segment="role_pattern", arm1=9, arm2=None),
    ]
    spread = summarize(_results(jobs)).spread
    assert spread == report.Spread(n=5, low=2, mid=2, high=1)
    bullet = report.SPREAD.format(low=2, n=5, mid=2, high=1)
    page = _page(_results(jobs))
    assert f"- {bullet}\n- " in page
    # 2 of 5 started at 7 or 8: the power bullet gives way to the little-room sentence
    assert page.index(f"- {bullet}") < page.index("- Only 2 of the 5 jobs")
    assert "Some poor fits can only be spotted" not in _page(_results([_job("a", "f1")]))


class _Calls:
    def __init__(self) -> None:
        self.paired: list[list[float]] = []
        self.lowering: list[tuple[list[float], list[float]]] = []


def test_comparisons_use_the_right_verdicts(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _Calls()

    def paired(diffs):
        calls.paired.append(list(diffs))
        return "no_clear_difference"

    def lowering(diffs, excess):
        calls.lowering.append((list(diffs), list(excess)))
        return "better"

    monkeypatch.setattr(stats, "paired_verdict", paired)
    monkeypatch.setattr(stats, "lowering_verdict", lowering)
    # one family. base 8,8,8 (poor, poor, good). arm2: 8,7,6. arm3: 6,8,8. derived: 6,7,6. repeat: 8,8,6.
    jobs = [
        _job("a", "f1", good=False, arm1=8, arm2=8, arm3=6, derived=6, repeat=8),
        _job("b", "f1", good=False, arm1=8, arm2=7, arm3=8, derived=7, repeat=8),
        _job("c", "f1", good=True, arm1=8, arm2=6, arm3=8, derived=6, repeat=6),
    ]
    s = summarize(_results(jobs, repeat_arm1=True))
    by = {(c.new, c.base): c for c in s.comparisons}
    assert list(by) == list(report.COMPARISONS)
    assert s.noise is not None and (s.noise.new, s.noise.base) == ("arm1_repeat", "arm1")
    # paired_verdict: arm 2 against arm 1 and the noise row, nothing else
    assert calls.paired == [[-1], [-1]]  # job c turns wrong in arm 2 and in the second no-history pass
    # lowering_verdict: arm3/arm1, arm3/arm2, derived/arm2, in that order
    assert len(calls.lowering) == 3
    q = 2 / 3  # poor share of the three rows whose base is 8
    excess_arm3_over_arm1 = [(1 - q)]  # job a was moved below 7 and is a poor fit
    assert calls.lowering[0][1] == pytest.approx(excess_arm3_over_arm1)
    # arm 3 against arm 2 is judged against what arm 3 lowered from arm 1, not from arm 2
    assert calls.lowering[1][1] == pytest.approx(excess_arm3_over_arm1)
    assert calls.lowering[1][0] == [2]  # a and c become right against arm 2's scores
    # derived against arm 2 carries its own excess: derived lowered job a from arm 2's 8 (pool is 7 and 8)
    assert calls.lowering[2][1] != calls.lowering[1][1]
    assert all(c.verdict == "better" for c in s.comparisons[1:])
    assert by[("arm2", "arm1")].verdict == "no_clear_difference"


def test_changed_sides_and_net_change() -> None:
    jobs = [
        _job("a", "f1", good=False, arm1=8, arm2=8, arm3=6),  # good move
        _job("b", "f1", good=True, arm1=8, arm2=8, arm3=6),  # bad move
        _job("c", "f2", good=False, arm1=8, arm2=8, arm3=6),  # good move
        _job("d", "f2", good=True, arm1=8, arm2=8, arm3=8),  # same side
    ]
    c = {(c.new, c.base): c for c in summarize(_results(jobs)).comparisons}[("arm3", "arm1")]
    assert (c.changed, c.net) == (3, 1)
    page = _page(_results(jobs))
    assert "| The learning trial against no history | 3 | +1 | Too few differences to say |" in page
    assert "| The old hint against no history | 0 | +0 | Too few differences to say |" in page


def test_noise_row_only_with_a_repeat() -> None:
    plain = _page(_results(_many(12, flips=3)))
    assert "No history, scored a second time" not in plain
    twice = _page(_results(_many(12, flips=3), repeat_arm1=True))
    assert "| No history, scored a second time, against the first time | 3 |" in twice


# ------------------------------------------------------------- calibration


def test_calibration_rows(monkeypatch: pytest.MonkeyPatch) -> None:
    jobs = []
    for i in range(40):  # 40 jobs scored 8 by every arm; 10 interviews
        jobs.append(_job(f"a{i:02d}", f"fa{i}", arm1=8, arm2=8, outcome="interview" if i < 10 else "no_interview"))
    for i in range(10):  # 10 jobs scored 5 with no interviews
        jobs.append(_job(f"b{i:02d}", f"fb{i}", arm1=5, arm2=5, outcome="no_interview"))
    jobs.append(_job("c", "fc", arm1=9, arm2=9, outcome="offer"))
    results = _results(jobs)
    seen = []

    real = calibration.calibration_bands

    def spy(rows, params=calibration.DEFAULT_PARAMS):
        rows = list(rows)
        seen.append(rows)
        return real(rows, params)

    monkeypatch.setattr(calibration, "calibration_bands", spy)
    s = summarize(results)
    assert len(seen) == 4 and sorted(seen[0]) == sorted((j["arm1"], j["outcome"]) for j in jobs)
    bands = s.calibration["arm1"]
    assert [b.jobs for b in bands.bands] == [10, 0, 40, 1]
    page = _page(results)
    # 6 or lower readable, 7 unreadable, 8 readable (25%), 9-10 unreadable (1 job)
    assert "| No history | 10 jobs, 0% interviews | Too few jobs | 40 jobs, 25% interviews | Too few jobs |" in page
    assert page.count("Too few jobs |") >= 8
    verdict_words = report.CALIBRATION_WORDS[bands.verdict]
    assert f"| {verdict_words} |" in page


def test_calibration_answer_words_follow_the_verdict() -> None:
    # low scores with no interviews, high scores with many: higher scores led to more interviews
    jobs = [_job(f"l{i}", f"fl{i}", arm1=5, arm2=5, outcome="no_interview") for i in range(30)]
    jobs += [
        _job(f"h{i}", f"fh{i}", arm1=9, arm2=9, outcome="interview" if i < 15 else "no_interview") for i in range(30)
    ]
    page = _page(_results(jobs))
    assert (
        "| 30 jobs, 0% interviews | Too few jobs | Too few jobs | 30 jobs, 50% interviews "
        "| Higher scores led to more interviews. |" in page
    )


# ----------------------------------------------------------- latest results


def test_latest_results_picks_the_latest_written_at(tmp_path: Path) -> None:
    assert report.latest_results(tmp_path / "missing") is None
    assert report.latest_results(tmp_path) is None
    (tmp_path / "2026-11-30.json").write_text(json.dumps({"written_at": "2026-11-30T09:00:00+00:00"}))
    (tmp_path / "2026-11-30-replay.json").write_text(json.dumps({"written_at": "2026-11-30T10:00:00+00:00"}))
    (tmp_path / "2026-11-29.json").write_text(json.dumps({"written_at": "2026-11-29T23:00:00+00:00"}))
    (tmp_path / "notes.txt").write_text("x")
    assert report.latest_results(tmp_path) == tmp_path / "2026-11-30-replay.json"


def test_tracked_page_matches_latest_results() -> None:
    page = REPO_ROOT / "docs" / "evals.md"
    latest = report.latest_results(DATA_DIR / "results")
    if latest is None:
        assert not page.exists(), "docs/evals.md exists but there is no published run to render it from"
        return
    results = json.loads(latest.read_text(encoding="utf-8"))
    assert page.read_text(encoding="utf-8") == render_page(results, summarize(results))


# ------------------------------------------------------------------ replay


@pytest.fixture(scope="module")
def saved_run() -> dict:
    """A fake full run: every tracked job scored, built the way ``--run`` builds its results."""
    data = made_up_data.load_data()
    jobs = list(data.jobs)
    arm1 = {j.id: 5 + i % 5 for i, j in enumerate(jobs)}
    arm2 = {j.id: 5 + (i * 3) % 5 for i, j in enumerate(jobs)}
    repeat = {j.id: 5 + (i * 7) % 5 for i, j in enumerate(jobs)}
    header = {
        k: v
        for k, v in _results([]).items()
        if k not in ("jobs", "loop_params", "corpus_size", "data_counts", "candidate")
    }
    header.update(
        data_sha256=made_up_data.data_sha256(),
        repeat_arm1=True,
        run_date="2026-11-01",
        llm_run_date="2026-11-01",
        estimate_usd=3.0,
        actual_usd=2.5,
    )
    results = ll.build_results(
        header, jobs=jobs, data=data, history=made_up_data.history_for_loop(data), arm1=arm1, arm2=arm2, repeat=repeat
    )
    return json.loads(json.dumps(results, sort_keys=True))  # as it reads back from the file


def _write(path: Path, results: dict) -> Path:
    path.write_text(json.dumps(results, sort_keys=True, indent=1) + "\n", encoding="utf-8")
    return path


def test_replay_needs_no_llm_and_matches(
    scratch: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, saved_run: dict, capsys
) -> None:
    _no_calls(monkeypatch)
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    old = _write(tmp_path / "old-run.json", saved_run)
    page = tmp_path / "replay-page.md"
    argv = ["--replay", str(old)]
    assert ll.main(argv, base_dir=scratch, results_dir=tmp_path / "results", page_path=page) == 0
    today = datetime.now(UTC).date().isoformat()
    replay = json.loads((tmp_path / "results" / f"{today}-replay.json").read_text())
    assert replay["replayed"] is True and replay["llm_run_date"] == "2026-11-01" and replay["run_date"] == today
    assert replay["complete"] is True and replay["actual_usd"] == 2.5 and replay["repeat_arm1"] is True
    # the same trial settings and history: every row, the code arms included, comes back the same
    assert replay["jobs"] == saved_run["jobs"]
    assert replay["loop_params"] == saved_run["loop_params"] and replay["loop_version"] == saved_run["loop_version"]
    text = page.read_text()
    assert (
        f"_The AI scores are from 2026-11-01; the learning trial was recomputed on {today} (UTC) without new AI calls._"
    ) in text
    assert text == render_page(replay, summarize(replay))
    assert not scratch.exists()
    # a second replay on the same day never overwrites
    capsys.readouterr()
    assert ll.main(argv, base_dir=scratch, results_dir=tmp_path / "results", page_path=page) == 2
    assert "already exists" in capsys.readouterr().err


def test_replay_passes_the_profiles_target_companies_to_build_results(
    scratch: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, saved_run: dict
) -> None:
    _no_calls(monkeypatch)
    seen: dict = {}
    real = ll.build_results

    def spy(*args, **kwargs):
        seen.update(kwargs)
        return real(*args, **kwargs)

    monkeypatch.setattr(ll, "build_results", spy)
    path = _write(tmp_path / "run.json", saved_run)
    assert ll.main(["--replay", str(path)], base_dir=scratch, page_path=tmp_path / "p.md") == 0
    assert list(seen["tier1_companies"]) == target_company_names(made_up_data.load_data().profile_text)
    assert list(seen["tier1_companies"])


def test_replay_recomputes_the_trial_from_the_saved_scores(
    scratch: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, saved_run: dict
) -> None:
    _no_calls(monkeypatch)
    stale = json.loads(json.dumps(saved_run))
    stale["loop_params"]["theta"] = 99.0
    for row in stale["jobs"]:
        row["arm3"], row["derived"], row["arm3_status"] = 1, 1, "stale"
    path = _write(tmp_path / "stale.json", stale)
    assert ll.main(["--replay", str(path)], base_dir=scratch, page_path=tmp_path / "p.md") == 0
    today = datetime.now(UTC).date().isoformat()
    replay = json.loads((tmp_path / "results" / f"{today}-replay.json").read_text())
    assert replay["jobs"] == saved_run["jobs"]
    assert replay["loop_params"]["theta"] == 0.6


def test_replay_flags_and_inputs_are_refused(
    scratch: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, saved_run: dict, capsys
) -> None:
    _no_calls(monkeypatch)
    unpublished = _write(tmp_path / "x.json", {**saved_run, "complete": False})
    assert ll.main(["--replay", str(unpublished), "--run", "--max-usd", "1"], base_dir=scratch) == 2
    assert ll.main(["--replay", str(unpublished), "--repeat-arm1"], base_dir=scratch) == 2
    assert ll.main(["--replay", str(tmp_path / "missing.json")], base_dir=scratch) == 3
    assert "is not a file" in capsys.readouterr().err
    assert ll.main(["--replay", str(unpublished)], base_dir=scratch) == 3
    assert "not a published full run" in capsys.readouterr().err
    other_data = _write(tmp_path / "other.json", {**saved_run, "data_sha256": "0" * 64})
    assert ll.main(["--replay", str(other_data)], base_dir=scratch) == 3
    assert "other made-up data" in capsys.readouterr().err
    assert not (tmp_path / "results").exists() and not (tmp_path / "evals.md").exists()


def test_replay_refuses_jobs_that_are_not_in_the_tracked_data(
    scratch: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, saved_run: dict, capsys
) -> None:
    _no_calls(monkeypatch)
    extra = {**saved_run["jobs"][0], "id": "not-in-the-tracked-data"}
    path = _write(tmp_path / "extra.json", {**saved_run, "jobs": [*saved_run["jobs"], extra]})
    assert ll.main(["--replay", str(path)], base_dir=scratch, page_path=tmp_path / "p.md") == 3
    assert "names jobs that are not in the tracked made-up data" in capsys.readouterr().err
    assert not (tmp_path / "results").exists() and not (tmp_path / "p.md").exists()
