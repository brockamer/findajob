"""Tests for the #1331 learning-loop harness core.

Every scorer here is a fake. Nothing calls ``score_job`` or ``complete()``.
"""

from __future__ import annotations

import dataclasses
import sqlite3
import threading
from pathlib import Path

import pytest

from findajob.evals import learning_loop as ll
from findajob.evals import made_up_data as m
from findajob.llm.openrouter import CompletionResult
from findajob.scoring_loop import LoopParams

REPO_ROOT = Path(__file__).resolve().parents[1]
DATA_DIR = REPO_ROOT / "evals" / "learning_loop"
HousekeepingReasons = ("Stale/Closed", "Already Applied", "Other")


@pytest.fixture(scope="module")
def data() -> m.MadeUpData:
    return m.load_data()


@pytest.fixture(scope="module")
def loop_history(data: m.MadeUpData):
    return m.history_for_loop(data)


@pytest.fixture
def base_dir(tmp_path: Path) -> Path:
    target = tmp_path / "base"
    ll.prepare_base(target, data=DATA_DIR, repo_config=REPO_ROOT / "config")
    return target


@pytest.fixture
def seeded(base_dir: Path, data: m.MadeUpData):
    conn = ll.open_scratch_db(base_dir)
    ll.seed_feedback_log(conn, data.history)
    yield conn
    conn.close()


def _files(root: Path) -> set[str]:
    return {p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_file()}


def _result(cost: float | None, model: str = "openrouter:fake/model") -> CompletionResult | None:
    if cost is None:
        return None
    return CompletionResult(
        text="", prompt_tokens=1, completion_tokens=1, cached_tokens=0, cost_usd=cost, generation_id=None, model=model
    )


def _fake(score: int | None = 7, cost: float | None = 0.01, record: list | None = None):
    lock = threading.Lock()

    def scorer(title, company, location, jd_text, candidate_profile="", feedback_block=""):
        if record is not None:
            with lock:
                record.append((title, company, location, jd_text, candidate_profile, feedback_block))
        return {"relevance_score": score}, 1, _result(cost)

    return scorer


def _jobs(data: m.MadeUpData, n: int) -> list[m.EvalJob]:
    return list(data.jobs[:n])


# ---------------------------------------------------------------- scratch base


def test_prepare_base_copies_exactly(tmp_path: Path) -> None:
    target = tmp_path / "base"
    ll.prepare_base(target, data=DATA_DIR, repo_config=REPO_ROOT / "config")
    expected = _files(DATA_DIR / "base") | {"config/roles/job_scorer.md", "config/scoring_schema.json"}
    assert _files(target) == expected
    assert (target / "config/roles/job_scorer.md").read_bytes() == (
        REPO_ROOT / "config/roles/job_scorer.md"
    ).read_bytes()
    assert (target / "config/scoring_schema.json").read_bytes() == (
        REPO_ROOT / "config/scoring_schema.json"
    ).read_bytes()
    assert (target / "data").is_dir()
    assert (target / "logs").is_dir()
    with pytest.raises(ValueError):
        ll.prepare_base(target, data=DATA_DIR, repo_config=REPO_ROOT / "config")


def test_prepare_base_accepts_an_existing_empty_dir(tmp_path: Path) -> None:
    target = tmp_path / "empty"
    target.mkdir()
    ll.prepare_base(target, data=DATA_DIR, repo_config=REPO_ROOT / "config")
    assert (target / "config/scoring_schema.json").is_file()


# ------------------------------------------------------------------- the hint


def test_hint_block_matches_golden(seeded: sqlite3.Connection) -> None:
    block = ll.hint_block(seeded)
    assert block == (DATA_DIR / "hint_block.txt").read_text(encoding="utf-8")
    assert block
    assert block.startswith("\n---\n\nUSER REJECTION HISTORY")
    assert block.endswith("Minimum score is always 1.")


def test_hint_excludes_housekeeping_reasons(seeded: sqlite3.Connection, data: m.MadeUpData) -> None:
    block = ll.hint_block(seeded)
    lines = block.splitlines()
    for reason in HousekeepingReasons:
        assert not any(f'"{reason}"' in line for line in lines), reason
    used = {r.reason for r in data.history.rejects} - set(HousekeepingReasons)
    assert used
    for reason in used:
        assert any(f'"{reason}"' in line for line in lines), reason


def test_hint_uses_history_only(seeded: sqlite3.Connection, data: m.MadeUpData) -> None:
    block = ll.hint_block(seeded)
    history_titles = {t[:40] for t in data.history.titles}
    history_titles |= {r.title[:40] for r in data.history.rejects}
    listed: set[str] = set()
    for line in block.splitlines():
        if line.startswith("- ") and '": ' in line:
            listed.update(t.strip() for t in line.split('": ', 1)[1].split(", ") if not t.startswith("..."))
    assert listed
    # A whole listed title is compared, not a substring: a scored title may sit inside a longer history title.
    leaked = [j.title for j in data.jobs if j.title[:40] in listed and j.title[:40] not in history_titles]
    assert not leaked, leaked[:5]


def test_seed_writes_no_jobs_and_naive_utc_times(seeded: sqlite3.Connection, data: m.MadeUpData) -> None:
    assert seeded.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 0
    assert seeded.execute("SELECT COUNT(*) FROM feedback_log").fetchone()[0] == len(data.history.rejects)
    row = seeded.execute("SELECT relevance_score, jd_excerpt, created_at FROM feedback_log LIMIT 1").fetchone()
    assert row[0] is None
    assert row[1] == ""
    assert len(row[2]) == 19 and row[2][10] == " " and "+" not in row[2] and "T" not in row[2]


def test_scratch_db_has_no_cost_rows(seeded: sqlite3.Connection, data: m.MadeUpData) -> None:
    ll.run_llm_pass(
        _jobs(data, 3),
        profile_text=data.profile_text,
        feedback_block="",
        budget=ll.Budget(max_usd=1.0, per_call_usd=0.01),
        scorer=_fake(),
        workers=1,
    )
    assert seeded.execute("SELECT COUNT(*) FROM cost_log").fetchone()[0] == 0


# ------------------------------------------------------------------- code arm


def _bases(data: m.MadeUpData) -> dict[str, int | None]:
    return {j.id: 8 if i % 2 == 0 else 7 for i, j in enumerate(data.jobs)}


def test_code_arm_replays_identically(data: m.MadeUpData, loop_history) -> None:
    bases = _bases(data)
    first = ll.code_arm(data.jobs, bases, loop_history)
    second = ll.code_arm(data.jobs, bases, loop_history)
    assert first == second
    assert set(first) == {j.id for j in data.jobs}
    tuned = ll.code_arm(data.jobs, bases, loop_history, params=LoopParams(theta=0.7))
    assert tuned != first


def test_code_arm_none_base_is_no_score(data: m.MadeUpData, loop_history) -> None:
    bases: dict[str, int | None] = dict.fromkeys((j.id for j in data.jobs), None)
    out = ll.code_arm(data.jobs[:5], bases, loop_history)
    assert set(out.values()) == {ll.CodeScore(None, 0, "no_score")}


def test_code_arm_never_reads_labels(data: m.MadeUpData, loop_history) -> None:
    bases = _bases(data)
    flipped = tuple(dataclasses.replace(j, good_fit=not j.good_fit) for j in data.jobs)
    assert ll.code_arm(flipped, bases, loop_history) == ll.code_arm(data.jobs, bases, loop_history)


# --------------------------------------------------------------------- passes


def test_run_llm_pass_passes_the_block_through(seeded: sqlite3.Connection, data: m.MadeUpData) -> None:
    jobs = _jobs(data, 6)
    block = ll.hint_block(seeded)
    for feedback in ("", block):
        seen: list = []
        res = ll.run_llm_pass(
            jobs,
            profile_text=data.profile_text,
            feedback_block=feedback,
            budget=ll.Budget(max_usd=1.0, per_call_usd=0.01),
            scorer=_fake(record=seen),
            workers=3,
        )
        assert {s[5] for s in seen} == {feedback}
        assert {s[4] for s in seen} == {data.profile_text}
        assert sorted(s[0] for s in seen) == sorted(j.title for j in jobs)
        assert sorted(res.scores) == sorted(j.id for j in jobs)
        assert res.calls == len(jobs)
        assert res.models == frozenset({"openrouter:fake/model"})
        assert not res.stopped


def test_run_llm_pass_passes_each_field_by_position(data: m.MadeUpData) -> None:
    job = data.jobs[0]
    seen: list = []
    ll.run_llm_pass(
        [job],
        profile_text="P",
        feedback_block="F",
        budget=ll.Budget(max_usd=1.0, per_call_usd=0.01),
        scorer=_fake(record=seen),
        workers=1,
    )
    assert seen == [(job.title, job.company, job.location, job.jd, "P", "F")]


def test_failures_become_none(data: m.MadeUpData) -> None:
    jobs = _jobs(data, 4)
    bad = jobs[2].id

    def scorer(title, company, location, jd_text, candidate_profile="", feedback_block=""):
        failed = title == jobs[2].title
        return {"relevance_score": None if failed else 7}, 1, _result(0.01)

    # the four first titles are distinct, so the title picks out the one job
    assert len({j.title for j in jobs}) == 4
    res = ll.run_llm_pass(
        jobs,
        profile_text="",
        feedback_block="",
        budget=ll.Budget(max_usd=1.0, per_call_usd=0.01),
        scorer=scorer,
        workers=2,
    )
    assert res.scores[bad] is None
    assert res.failures == 1
    assert sum(v == 7 for v in res.scores.values()) == 3


def test_a_raising_scorer_is_a_failure(data: m.MadeUpData) -> None:
    def scorer(*args, **kwargs):
        raise RuntimeError("boom")

    res = ll.run_llm_pass(
        _jobs(data, 2),
        profile_text="",
        feedback_block="",
        budget=ll.Budget(max_usd=1.0, per_call_usd=0.01),
        scorer=scorer,
        workers=1,
    )
    assert res.failures == 2
    assert set(res.scores.values()) == {None}


def test_budget_never_starts_a_call_past_the_cap(data: m.MadeUpData) -> None:
    jobs = _jobs(data, 20)
    budget = ll.Budget(max_usd=0.05, per_call_usd=0.01)
    res = ll.run_llm_pass(jobs, profile_text="", feedback_block="", budget=budget, scorer=_fake(cost=0.01), workers=1)
    assert res.calls == 5
    assert res.stopped
    assert budget.spent == pytest.approx(0.05)
    assert res.cost_usd == pytest.approx(0.05)
    assert len(res.scores) == 5


def test_budget_with_workers_never_oversubscribes(data: m.MadeUpData) -> None:
    class Watching(ll.Budget):
        def __init__(self) -> None:
            super().__init__(max_usd=0.05, per_call_usd=0.01)
            self.violations: list[float] = []

        def reserve(self) -> bool:
            ok = super().reserve()
            if ok and self.spent + self.in_flight * 0.01 > 0.05 + 1e-9:
                self.violations.append(self.spent + self.in_flight * 0.01)
            return ok

    budget = Watching()
    res = ll.run_llm_pass(
        _jobs(data, 30), profile_text="", feedback_block="", budget=budget, scorer=_fake(cost=0.01), workers=4
    )
    assert not budget.violations
    assert res.calls <= 5
    assert res.stopped


def test_an_unbilled_call_settles_zero(data: m.MadeUpData) -> None:
    budget = ll.Budget(max_usd=1.0, per_call_usd=0.01)
    res = ll.run_llm_pass(
        _jobs(data, 6), profile_text="", feedback_block="", budget=budget, scorer=_fake(cost=None), workers=1
    )
    assert budget.spent == 0
    assert res.cost_usd == 0
    assert res.calls == 6
    assert not res.stopped
    assert res.models == frozenset()


def test_cost_is_the_sum_of_reported_costs(data: m.MadeUpData) -> None:
    costs = {j.id: c for j, c in zip(_jobs(data, 3), (0.001, 0.002, 0.004), strict=True)}
    by_title = {j.title: costs[j.id] for j in _jobs(data, 3)}

    def scorer(title, company, location, jd_text, candidate_profile="", feedback_block=""):
        return {"relevance_score": 8}, 1, _result(by_title[title])

    res = ll.run_llm_pass(
        _jobs(data, 3),
        profile_text="",
        feedback_block="",
        budget=ll.Budget(max_usd=1.0, per_call_usd=0.01),
        scorer=scorer,
        workers=2,
    )
    assert res.cost_usd == pytest.approx(0.007)
    assert res.failures == 0


def test_scores_do_not_depend_on_worker_count(data: m.MadeUpData) -> None:
    jobs = _jobs(data, 12)

    def scorer(title, company, location, jd_text, candidate_profile="", feedback_block=""):
        return {"relevance_score": len(title) % 9 + 1}, 1, _result(0.001)

    runs = [
        ll.run_llm_pass(
            jobs,
            profile_text="",
            feedback_block="",
            budget=ll.Budget(max_usd=1.0, per_call_usd=0.01),
            scorer=scorer,
            workers=w,
        ).scores
        for w in (1, 4)
    ]
    assert runs[0] == runs[1]
