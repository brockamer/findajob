"""Tests for the #1331 learning-loop harness core.

Every scorer here is a fake. Nothing calls ``score_job`` or ``complete()``.
"""

from __future__ import annotations

import dataclasses
import json
import os
import re
import runpy
import sqlite3
import subprocess
import sys
import threading
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

import pytest

import findajob.llm.openrouter
import findajob.openrouter_models
import findajob.paths
import findajob.scoring
from findajob import audit, config_loader, location_gate, spend_ceiling
from findajob.evals import learning_loop as ll
from findajob.evals import made_up_data as m
from findajob.evals import report
from findajob.llm.openrouter import CompletionResult
from findajob.notifications import ntfy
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


# ------------------------------------------------------------- cost estimate


def _estimate(**over) -> ll.Estimate:
    base = dict(
        calls=3040,
        passes=2,
        jobs=1520,
        input_tokens=5_200_000,
        output_tokens=1_216_000,
        usd=12.3456,
        model="openrouter:vendor/model",
        price_source="the rates given with --rates",
    )
    base.update(over)
    return ll.Estimate(**base)


def test_estimate_text_exact() -> None:
    e2 = _estimate()
    e3 = _estimate(calls=4560, passes=3, input_tokens=7_000_000, output_tokens=1_824_000, usd=17.5)
    assert ll.estimate_text(e2, e3).splitlines() == [
        "Estimate only, not a quote: 3,040 calls to openrouter:vendor/model (2 passes over 1,520 made-up jobs), "
        "about 5,200,000 input and 1,216,000 output tokens, about $12.35 at the rates given with --rates. "
        "Output is assumed at 400 tokens a call, and prompt caching is not counted. No AI call has been made.",
        "With the extra no-history pass (--repeat-arm1): 4,560 calls, about $17.50.",
        "To run it, add --run --max-usd <dollars>.",
    ]


def test_estimate_text_without_a_price() -> None:
    e2 = _estimate(usd=None, price_source="OpenRouter's price list on 2026-11-30")
    e3 = _estimate(calls=4560, passes=3, usd=None)
    lines = ll.estimate_text(e2, e3).splitlines()
    assert lines[0] == (
        "Estimate only, not a quote: 3,040 calls to openrouter:vendor/model (2 passes over 1,520 made-up jobs), "
        "about 5,200,000 input and 1,216,000 output tokens, no price is available for this model. "
        "Output is assumed at 400 tokens a call, and prompt caching is not counted. No AI call has been made."
    )
    assert (
        lines[1] == "With the extra no-history pass (--repeat-arm1): 4,560 calls, no price is available for this model."
    )
    assert lines[2] == "To run it, add --run --max-usd <dollars>."


def test_estimate_counts_the_pieces_of_one_call(data: m.MadeUpData) -> None:
    jobs = _jobs(data, 3)
    est = ll.estimate(
        jobs,
        profile_text="P" * 100,
        hint="H" * 40,
        role_text="R" * 50,
        passes=3,
        model="openrouter:vendor/model",
        prices=(1.0, 2.0),
        price_source="the rates given with --rates",
    )
    assert est.calls == 9 and est.passes == 3 and est.jobs == 3
    assert est.output_tokens == 9 * ll.ASSUMED_OUTPUT_TOKENS
    plain = est.input_tokens
    hinted = ll.estimate(
        jobs,
        profile_text="P" * 100,
        hint="H" * 4000,
        role_text="R" * 50,
        passes=3,
        model="openrouter:vendor/model",
        prices=(1.0, 2.0),
        price_source="x",
    )
    # exactly one of the three passes carries the hint: 3 jobs, 3,960 more characters each
    assert hinted.input_tokens - plain == 3 * (4000 - 40) // ll.CHARS_PER_TOKEN
    assert est.usd == pytest.approx(est.input_tokens * 1.0 / 1e6 + est.output_tokens * 2.0 / 1e6)
    assert (
        ll.estimate(
            jobs, profile_text="", hint="", role_text="", passes=2, model="x", prices=None, price_source="x"
        ).usd
        is None
    )


# ------------------------------------------------------------------ the command


def _point_findajob_at(monkeypatch: pytest.MonkeyPatch, base: Path) -> None:
    """Point every path the guard compares at ``base``, as the shim's JSP_BASE does at import."""
    monkeypatch.setattr(findajob.paths, "BASE", str(base))
    monkeypatch.setattr(findajob.scoring, "DB_PATH", f"{base}/data/pipeline.db")
    monkeypatch.setattr(audit, "LOG_PATH", f"{base}/logs/pipeline.jsonl")
    monkeypatch.setattr(spend_ceiling, "_DB_PATH", base / "data" / "pipeline.db")
    monkeypatch.setattr(ntfy, "DB_PATH", f"{base}/data/pipeline.db")


@pytest.fixture
def scratch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A base dir that satisfies the guard: findajob is 'pointed at' it."""
    base = tmp_path / "scratch"
    _point_findajob_at(monkeypatch, base)
    # The suite points the config readers at its own fixtures. Point them at the scratch base, as the shim does.
    config = base / "config"
    monkeypatch.setattr(config_loader, "_RULES_PATH", config / "prefilter_rules.yaml")
    monkeypatch.setattr(config_loader, "_IN_DOMAIN_PATH", config / "in_domain_patterns.yaml")
    monkeypatch.setattr(config_loader, "_TARGET_COMPANIES_PATH", config / "target_companies.md")
    monkeypatch.setattr(config_loader, "_EXCLUDED_EMPLOYERS_PATH", config / "excluded_employers.yaml")
    monkeypatch.setattr(config_loader, "_SPEND_CEILING_PATH", config / "spend_ceiling.txt")
    monkeypatch.setattr(location_gate, "_TARGET_LOCATIONS_PATH", config / "target_locations.txt")
    config_loader._reset_cache()
    # A test that forgets a seam must never write into the tracked results folder or docs/evals.md.
    real_main = ll.main

    def main_in_tmp(argv, *, base_dir, results_dir=None, page_path=None, **kw):
        return real_main(
            argv,
            base_dir=base_dir,
            results_dir=results_dir or tmp_path / "results",
            page_path=page_path or tmp_path / "evals.md",
            **kw,
        )

    monkeypatch.setattr(ll, "main", main_in_tmp)
    return base


def _no_calls(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(*a, **k):
        raise AssertionError("a model call was attempted")

    monkeypatch.setattr(findajob.scoring, "complete", boom)
    monkeypatch.setattr(findajob.llm.openrouter, "complete", boom)
    monkeypatch.setattr(ll, "score_job", boom)


def _snapshot(root: Path) -> dict[str, int]:
    return (
        {p.relative_to(root).as_posix(): p.stat().st_mtime_ns for p in sorted(root.rglob("*"))} if root.exists() else {}
    )


def _model_list(model_id: str) -> dict:
    info = findajob.openrouter_models.ModelInfo(
        id=model_id,
        name="Vendor: Model",
        input_per_mtok=3.0,
        output_per_mtok=15.0,
        context_length=None,
        max_completion_tokens=None,
        has_web_search=False,
        web_search_price_per_request=None,
    )
    return {model_id: info}


def test_estimate_calls_nothing(scratch: Path, monkeypatch: pytest.MonkeyPatch, capsys) -> None:
    from findajob.llm import model_resolver

    _no_calls(monkeypatch)
    api_id = model_resolver.resolve("job_scorer", roles_dir=REPO_ROOT / "config" / "roles").api_id
    monkeypatch.setattr(findajob.openrouter_models, "fetch_models", lambda **k: _model_list(api_id))
    assert ll.main([], base_dir=scratch) == 0
    lines = capsys.readouterr().out.splitlines()
    assert len(lines) == 4
    assert lines[2].startswith("Worst case: the spending cap reserves up to $")
    assert lines[0].startswith("Estimate only, not a quote: 3,040 calls to openrouter:")
    assert "(2 passes over 1,520 made-up jobs)" in lines[0]
    assert "OpenRouter's price list on " in lines[0]
    assert lines[1].startswith("With the extra no-history pass (--repeat-arm1): 4,560 calls, about $")
    assert lines[3] == "To run it, add --run --max-usd <dollars>."
    assert not scratch.exists()


def test_estimate_with_rates_never_fetches_the_list(scratch: Path, monkeypatch: pytest.MonkeyPatch, capsys) -> None:
    _no_calls(monkeypatch)

    def boom(**k):
        raise AssertionError("the price list was fetched")

    monkeypatch.setattr(findajob.openrouter_models, "fetch_models", boom)
    assert ll.main(["--rates", "0.30", "0.45"], base_dir=scratch) == 0
    assert "at the rates given with --rates." in capsys.readouterr().out


def test_estimate_without_a_price_still_exits_0(scratch: Path, monkeypatch: pytest.MonkeyPatch, capsys) -> None:
    _no_calls(monkeypatch)
    monkeypatch.setattr(findajob.openrouter_models, "fetch_models", lambda **k: None)
    assert ll.main([], base_dir=scratch) == 0
    assert "no price is available for this model." in capsys.readouterr().out.splitlines()[0]


def test_keep_scratch_keeps_it_and_names_it(scratch: Path, monkeypatch: pytest.MonkeyPatch, capsys) -> None:
    _no_calls(monkeypatch)
    assert ll.main(["--rates", "1", "2", "--keep-scratch"], base_dir=scratch) == 0
    assert (scratch / "config" / "roles" / "job_scorer.md").is_file()
    assert str(scratch) in capsys.readouterr().out


def test_run_needs_max_usd(scratch: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _no_calls(monkeypatch)
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-test")
    assert ll.main(["--run", "--rates", "1", "2"], base_dir=scratch) == 2


def test_flag_combinations_are_refused(scratch: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _no_calls(monkeypatch)
    assert ll.main(["--sample-families", "2", "--rates", "1", "2"], base_dir=scratch) == 2
    assert ll.main(["--jobs-per-family", "2"], base_dir=scratch) == 2


def test_run_refuses_without_key(scratch: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _no_calls(monkeypatch)
    for value in (None, "  "):
        if value is None:
            monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
        else:
            monkeypatch.setenv("OPENROUTER_API_KEY", value)
        assert ll.main(["--run", "--max-usd", "1", "--rates", "1", "2"], base_dir=scratch) == 3


def test_run_refuses_without_a_price(scratch: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _no_calls(monkeypatch)
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-test")
    monkeypatch.setattr(findajob.openrouter_models, "fetch_models", lambda **k: None)
    assert ll.main(["--run", "--max-usd", "1"], base_dir=scratch) == 3


def test_run_refuses_empty_hint(scratch: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _no_calls(monkeypatch)
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-test")
    monkeypatch.setattr(ll, "hint_block", lambda conn: "")
    assert ll.main(["--run", "--max-usd", "1", "--rates", "1", "2"], base_dir=scratch) == 3


def test_run_refuses_a_hint_that_differs_from_the_tracked_file(
    scratch: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    _no_calls(monkeypatch)
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-test")
    monkeypatch.setattr(ll, "hint_block", lambda conn: "A different hint.\n")
    assert ll.main(["--run", "--max-usd", "100", "--rates", "1", "2"], base_dir=scratch) == 3
    assert "hint_block.txt" in capsys.readouterr().err
    assert not scratch.exists()  # refused before any call, and the scratch folder is gone


def test_run_refuses_when_the_tracked_hint_file_is_missing(
    scratch: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    import shutil

    _no_calls(monkeypatch)
    copy = tmp_path / "data"
    shutil.copytree(DATA_DIR, copy)
    (copy / "hint_block.txt").unlink()
    assert ll.main(["--rates", "1", "2"], base_dir=scratch, data_dir=copy) == 3
    assert "hint_block.txt" in capsys.readouterr().err


def test_run_refuses_a_prefilter_hit(scratch: Path, monkeypatch: pytest.MonkeyPatch, capsys) -> None:
    _no_calls(monkeypatch)
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-test")
    monkeypatch.setattr(ll, "prefilter_score", lambda *a, **k: ({"relevance_score": 1}, "title"))
    assert ll.main(["--run", "--max-usd", "1", "--rates", "1", "2"], base_dir=scratch) == 3
    assert "prefilter" in capsys.readouterr().err


def test_missing_data_folder_exits_3(scratch: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys) -> None:
    _no_calls(monkeypatch)
    assert ll.main(["--rates", "1", "2"], base_dir=scratch, data_dir=tmp_path / "nope") == 3
    assert "findajob checkout" in capsys.readouterr().err


def test_main_refuses_when_base_is_not_scratch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys) -> None:
    _no_calls(monkeypatch)
    target = tmp_path / "x"
    before = sorted(tmp_path.rglob("*"))
    assert ll.main([], base_dir=target) == 2
    assert (
        "eval_learning_loop: findajob is not pointed at the scratch folder; "
        "run it through scripts/eval_learning_loop.py" in capsys.readouterr().err
    )
    assert sorted(tmp_path.rglob("*")) == before and not target.exists()


def test_guard_refuses_the_image_root_and_a_foreign_db(scratch: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _no_calls(monkeypatch)
    monkeypatch.setattr(findajob.scoring, "DB_PATH", "/somewhere/else/data/pipeline.db")
    assert ll.main([], base_dir=scratch) == 2
    assert not scratch.exists()
    image_root = Path(findajob.paths.IMAGE_ROOT)
    _point_findajob_at(monkeypatch, image_root)
    before = _snapshot(image_root / "evals")
    assert ll.main([], base_dir=image_root) == 2
    assert _snapshot(image_root / "evals") == before


@pytest.mark.parametrize(
    "name, target, wrong",
    [
        ("audit log", audit, ("LOG_PATH", "/somewhere/else/logs/pipeline.jsonl")),
        ("spend ceiling database", spend_ceiling, ("_DB_PATH", Path("/somewhere/else/data/pipeline.db"))),
        ("notifications database", ntfy, ("DB_PATH", "/somewhere/else/data/pipeline.db")),
    ],
)
def test_guard_refuses_when_another_path_points_elsewhere(
    scratch: Path, monkeypatch: pytest.MonkeyPatch, capsys, name: str, target, wrong: tuple[str, object]
) -> None:
    _no_calls(monkeypatch)
    assert ll._guard_ok(scratch), "the fixture must satisfy the guard before one path is moved"
    monkeypatch.setattr(target, *wrong)
    assert not ll._guard_ok(scratch), name
    assert ll.main(["--rates", "1", "2"], base_dir=scratch) == 2
    assert "not pointed at the scratch folder" in capsys.readouterr().err
    assert not scratch.exists()


def test_sample_run_never_writes_tracked_files(
    scratch: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    _no_calls(monkeypatch)
    monkeypatch.setattr(ll, "score_job", _fake(score=7, cost=0.001))
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-test")
    results_dir = DATA_DIR / "results"
    watched = [results_dir, REPO_ROOT / "docs"]
    before = [_snapshot(w) for w in watched]
    code = ll.main(
        ["--run", "--max-usd", "1", "--sample-families", "2", "--repeat-arm1", "--rates", "0.30", "0.45"],
        base_dir=scratch,
    )
    assert code == 0
    assert [_snapshot(w) for w in watched] == before
    assert not (tmp_path / "evals.md").exists()  # a probe publishes no page
    results = json.loads((scratch / "results.json").read_text())
    assert len(results["jobs"]) == 16
    assert results["complete"] is False and results["repeat_arm1"] is True
    for row in results["jobs"]:
        assert row["arm1"] == 7 and row["arm2"] == 7 and row["arm1_repeat"] == 7
    out = capsys.readouterr().out.splitlines()
    # the estimate and the cap are printed before the first call
    assert out[0].startswith("Run: 48 calls to openrouter:")
    assert out[1].startswith("Spending cap: $1.00 (worst case for this run: $")
    assert out[2].startswith("Probe: 48 calls, $0.0480 reported by the provider ($0.00100 a call).")
    assert out[3] == "Scored twice with no history, 0 of 16 jobs landed on the other side of 7."
    assert out[4] == f"0 calls gave no score. Results: {scratch / 'results.json'}"
    assert scratch.exists()


def test_run_passes_the_profiles_target_companies_to_build_results(
    scratch: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from findajob.profile import target_company_names

    _no_calls(monkeypatch)
    monkeypatch.setattr(ll, "score_job", _fake(score=7, cost=0.001))
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-test")
    seen: dict = {}
    real = ll.build_results

    def spy(*args, **kwargs):
        seen.update(kwargs)
        return real(*args, **kwargs)

    monkeypatch.setattr(ll, "build_results", spy)
    argv = ["--run", "--max-usd", "1", "--sample-families", "2", "--rates", "0.30", "0.45"]
    assert ll.main(argv, base_dir=scratch) == 0
    names = target_company_names(m.load_data().profile_text)
    assert names and list(seen["tier1_companies"]) == names


def test_sample_takes_families_evenly_across_segments(scratch: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _no_calls(monkeypatch)
    monkeypatch.setattr(ll, "score_job", _fake(score=7, cost=0.001))
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-test")
    assert (
        ll.main(
            ["--run", "--max-usd", "1", "--sample-families", "10", "--jobs-per-family", "2", "--rates", "1", "2"],
            base_dir=scratch,
        )
        == 0
    )
    rows = json.loads((scratch / "results.json").read_text())["jobs"]
    assert len(rows) == 20
    assert {r["split"] for r in rows} == {"test"}
    assert len({r["family"] for r in rows}) == 10
    assert len({r["segment"] for r in rows}) == 10


def test_full_fake_run_writes_results_and_page(
    scratch: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    _no_calls(monkeypatch)
    monkeypatch.setattr(ll, "score_job", _fake(score=7, cost=0.001))
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-test")
    results_dir = tmp_path / "results"
    page_path = tmp_path / "docs" / "evals.md"
    argv = ["--run", "--max-usd", "100", "--rates", "0.30", "0.45"]
    assert ll.main(argv, base_dir=scratch, results_dir=results_dir, page_path=page_path) == 0
    today = datetime.now(UTC).date().isoformat()
    path = results_dir / f"{today}.json"
    results = json.loads(path.read_text())
    assert results["complete"] is True and results["repeat_arm1"] is False and results["replayed"] is False
    assert results["schema"] == 1 and results["run_date"] == results["llm_run_date"] == today
    assert len(results["jobs"]) == 1520
    assert [r["id"] for r in results["jobs"]] == sorted(r["id"] for r in results["jobs"])
    assert results["calls"] == 3040 and results["failures"] == 0
    assert results["actual_usd"] == pytest.approx(3.04)
    assert results["loop_version"] == "outcome-v2" and results["loop_params"]["theta"] == 0.6
    assert results["models"] == ["openrouter:fake/model"]
    for key in ("role_sha256", "schema_sha256", "data_sha256", "app_version", "corpus_size", "estimate_usd"):
        assert results[key] not in (None, "")
    assert all(r["arm1_repeat"] is None for r in results["jobs"])
    assert all(r["arm1"] == 7 and r["arm2"] == 7 and r["arm3"] is not None for r in results["jobs"])
    assert path.read_text() == json.dumps(results, sort_keys=True, indent=1) + "\n"
    assert not scratch.exists()
    # the page is the rendering of the results file as it reads back, not of the in-memory dictionary
    assert page_path.read_text(encoding="utf-8") == report.render_page(results, report.summarize(results))
    assert f"_Last run: {today} (UTC)._" in page_path.read_text(encoding="utf-8")
    assert results["data_counts"]["fields"] == 6 and results["data_counts"]["rejects"] > 0
    capsys.readouterr()
    page_before = page_path.read_text(encoding="utf-8")
    assert ll.main(argv, base_dir=scratch, results_dir=results_dir, page_path=page_path) == 2
    assert path.read_text() == json.dumps(results, sort_keys=True, indent=1) + "\n"
    assert page_path.read_text(encoding="utf-8") == page_before


def test_a_page_that_cannot_be_rendered_leaves_no_results_file(
    scratch: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _no_calls(monkeypatch)
    monkeypatch.setattr(ll, "score_job", _fake(score=7, cost=0.001))
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-test")

    def boom(*a, **k):
        raise RuntimeError("cannot render")

    monkeypatch.setattr(report, "render_page", boom)
    results_dir, page_path = tmp_path / "results", tmp_path / "docs" / "evals.md"
    argv = ["--run", "--max-usd", "100", "--rates", "0.30", "0.45"]
    with pytest.raises(RuntimeError, match="cannot render"):
        ll.main(argv, base_dir=scratch, results_dir=results_dir, page_path=page_path)
    assert not results_dir.exists() or not list(results_dir.glob("*.json"))
    assert not page_path.exists()
    assert scratch.is_dir()  # paid scores stay in the scratch folder
    # the assembled results survive too, so the paid scores need no second run to be looked at
    kept = json.loads((scratch / "results.json").read_text())
    assert kept["complete"] is True and len(kept["jobs"]) == 1520
    assert all(r["arm1"] == 7 and r["arm2"] == 7 for r in kept["jobs"])


def test_cap_stop_exits_4(scratch: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys) -> None:
    _no_calls(monkeypatch)
    # Each call really costs $0.05, far above the $0.003 the cap reserves, so the run must stop early.
    monkeypatch.setattr(ll, "score_job", _fake(score=7, cost=0.05))
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-test")
    results_dir = tmp_path / "results"
    code = ll.main(
        ["--run", "--max-usd", "0.2", "--sample-families", "2", "--rates", "0.30", "0.45", "--workers", "1"],
        base_dir=scratch,
        results_dir=results_dir,
    )
    assert code == 4
    assert not results_dir.exists() and not (tmp_path / "evals.md").exists()
    assert scratch.exists()
    partial = json.loads((scratch / "results.json").read_text())
    assert partial["complete"] is False
    assert str(scratch / "results.json") in capsys.readouterr().out


def test_a_stopped_pass_reports_jobs_never_submitted(
    scratch: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    _no_calls(monkeypatch)
    monkeypatch.setattr(ll, "score_job", _fake(score=7, cost=0.05))
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-test")
    code = ll.main(
        ["--run", "--max-usd", "0.2", "--sample-families", "3", "--rates", "0.30", "0.45", "--workers", "1"],
        base_dir=scratch,
        results_dir=tmp_path / "results",
    )
    assert code == 4
    assert "never submitted" in capsys.readouterr().out
    partial = json.loads((scratch / "results.json").read_text())
    ran = [r for r in partial["jobs"] if r["arm1"] is not None]
    idle = [r for r in partial["jobs"] if r["arm1"] is None]
    assert ran and idle
    assert partial["failures"] == 0
    # a job that never ran is "not_run", not "no_score"; one that ran has a real status
    assert {r["arm3_status"] for r in idle} == {"not_run"}
    assert "not_run" not in {r["arm3_status"] for r in ran}
    arm1 = partial["passes"]["arm1"]
    assert arm1["stopped"] is True and arm1["never_submitted"] == len(idle)
    assert partial["passes"]["arm2"]["never_submitted"] == 24 and "arm2" in partial["passes"]
    raw = json.loads((scratch / "pass-arm1.json").read_text())
    assert raw["stopped"] is True and raw["never_submitted"] == len(idle)


# ------------------------------------------------ fix round 1 (Review C)


def _dear(cost: float, record: list | None = None):
    return _fake(score=7, cost=cost, record=record)


def test_cap_holds_when_a_call_costs_ten_times_the_reservation(data: m.MadeUpData) -> None:
    jobs = _jobs(data, 200)
    for workers in (1, 4):
        budget = ll.Budget(max_usd=0.05, per_call_usd=0.001)
        result = ll.run_llm_pass(
            jobs, profile_text="", feedback_block="", budget=budget, scorer=_dear(0.01), workers=workers
        )
        assert result.stopped
        assert result.calls < 200 and result.never_submitted == 200 - len(result.scores) > 0
        # the bound the docstring states: at most `workers` calls are in flight past the cap
        assert budget.spent <= 0.05 + workers * 0.01
        assert result.cost_usd == pytest.approx(budget.spent)


def test_a_zero_reservation_cannot_run_away(data: m.MadeUpData) -> None:
    budget = ll.Budget(max_usd=0.05, per_call_usd=0.0)
    result = ll.run_llm_pass(
        _jobs(data, 200), profile_text="", feedback_block="", budget=budget, scorer=_dear(0.01), workers=4
    )
    assert result.stopped and result.calls < 200
    assert budget.spent <= 0.05 + 4 * 0.01


def test_never_more_than_workers_calls_are_reserved_at_once(data: m.MadeUpData) -> None:
    budget = ll.Budget(max_usd=100.0, per_call_usd=0.01)
    peak = [0]
    lock = threading.Lock()

    def scorer(title, company, location, jd_text, candidate_profile="", feedback_block=""):
        with lock:
            peak[0] = max(peak[0], budget.in_flight)
        return {"relevance_score": 7}, 1, _result(0.01)

    ll.run_llm_pass(_jobs(data, 60), profile_text="", feedback_block="", budget=budget, scorer=scorer, workers=3)
    assert peak[0] <= 3


def test_run_refuses_zero_rates(scratch: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _no_calls(monkeypatch)
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-test")
    assert ll.main(["--run", "--max-usd", "100", "--rates", "0", "0"], base_dir=scratch) == 3
    assert ll.main(["--run", "--max-usd", "100", "--rates", "0.3", "0"], base_dir=scratch) == 3


def test_run_refuses_a_cap_below_the_worst_case_total(scratch: Path, monkeypatch: pytest.MonkeyPatch, capsys) -> None:
    _no_calls(monkeypatch)
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-test")
    code = ll.main(["--run", "--max-usd", "0.50", "--rates", "0.30", "0.45"], base_dir=scratch)
    assert code == 2
    assert "worst case" in capsys.readouterr().err


def test_the_estimate_states_the_worst_case_the_cap_reserves() -> None:
    e2 = _estimate(worst_call_usd=0.0029, max_output_tokens=4096)
    e3 = _estimate(calls=4560, passes=3, usd=17.5, worst_call_usd=0.0029, max_output_tokens=4096)
    lines = ll.estimate_text(e2, e3).splitlines()
    assert len(lines) == 4
    assert lines[2] == (
        "Worst case: the spending cap reserves up to $0.0029 a call (the model may answer up to 4,096 tokens), "
        "so --max-usd must be at least $8.82 for this run, or $13.23 with --repeat-arm1."
    )
    assert lines[3] == "To run it, add --run --max-usd <dollars>."


def test_the_printed_minimum_cap_rounds_up_to_the_cent() -> None:
    assert [ll._cap_minimum(x) for x in (8.816, 13.224, 13.602024, 5.0)] == [8.82, 13.23, 13.61, 5.0]
    e2 = _estimate(worst_call_usd=0.0044746, max_output_tokens=4096)  # 3,040 x = 13.603...
    assert "at least $13.61 for this run" in ll.estimate_text(e2)


def test_the_printed_minimum_cap_is_accepted_and_a_cent_less_is_refused(
    scratch: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    _no_calls(monkeypatch)
    monkeypatch.setattr(ll, "score_job", _fake(score=7, cost=0.0001))
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-test")
    assert ll.main(["--rates", "0.30", "0.45"], base_dir=scratch) == 0
    text = capsys.readouterr().out
    # The worst case depends on the size of config/roles/job_scorer.md, so read the printed
    # minimum rather than pinning a figure that every role-prompt edit would move.
    found = re.search(r"at least \$(\d+\.\d\d) for this run, or \$(\d+\.\d\d) with --repeat-arm1\.", text)
    assert found, text
    two, three = (Decimal(g) for g in found.groups())
    assert Decimal("1") < two < three
    below = f"{three - Decimal('0.01'):.2f}"
    base = ["--run", "--rates", "0.30", "0.45", "--repeat-arm1", "--workers", "1"]
    assert ll.main([*base, "--max-usd", below], base_dir=scratch) == 2
    err = capsys.readouterr().err
    assert f"--max-usd ${below} is below the worst case for this run, ${three}" in err
    assert not scratch.exists()
    assert ll.main([*base, "--max-usd", str(three)], base_dir=scratch, results_dir=tmp_path / "r") == 0
    assert f"Spending cap: ${three} (worst case for this run: ${three})." in capsys.readouterr().out


def test_the_cap_reserves_the_request_output_limit(tmp_path: Path, data: m.MadeUpData) -> None:
    from findajob.llm.openrouter import DEFAULT_MAX_TOKENS

    role = tmp_path / "job_scorer.md"
    role.write_text("---\nmodel: openrouter:v/m\n---\nbody\n")
    assert ll._role_max_tokens(role) == DEFAULT_MAX_TOKENS
    role.write_text("---\nmodel: openrouter:v/m\nmax_tokens: 1000\n---\nbody\n")
    assert ll._role_max_tokens(role) == 1000
    jobs = _jobs(data, 3)
    common = dict(profile_text="", hint="", role_text="", model="x", price_source="x", passes=2)
    low = ll.estimate(jobs, prices=(1.0, 10.0), max_output_tokens=1000, **common)
    high = ll.estimate(jobs, prices=(1.0, 10.0), max_output_tokens=4000, **common)
    assert high.worst_call_usd - low.worst_call_usd == pytest.approx(3000 * 10.0 / 1e6)
    assert low.usd == high.usd  # the expected figure still assumes 400 tokens a call


def test_main_refuses_a_non_empty_folder_and_deletes_nothing(
    scratch: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    _no_calls(monkeypatch)
    scratch.mkdir(parents=True)
    precious = scratch / "precious.txt"
    precious.write_text("instance state")
    assert ll.main(["--rates", "1", "2"], base_dir=scratch) == 2
    assert ll.main(["--run", "--max-usd", "1"], base_dir=scratch) == 2
    assert precious.read_text() == "instance state"
    assert "not empty" in capsys.readouterr().err


def test_guard_compares_resolved_paths(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _no_calls(monkeypatch)
    real = tmp_path / "real"
    link = tmp_path / "link"
    link.symlink_to(real, target_is_directory=True)
    real.mkdir()
    _point_findajob_at(monkeypatch, real)
    assert ll._guard_ok(link)


def test_an_interrupt_cancels_the_queue_and_keeps_the_paid_scores(data: m.MadeUpData) -> None:
    import _thread

    made = []
    lock = threading.Lock()

    def scorer(title, company, location, jd_text, candidate_profile="", feedback_block=""):
        with lock:
            made.append(title)
            n = len(made)
        if n == 5:
            _thread.interrupt_main()
        return {"relevance_score": 7}, 1, _result(0.01)

    saved: list[ll.PassResult] = []
    budget = ll.Budget(max_usd=100.0, per_call_usd=0.01)
    with pytest.raises(KeyboardInterrupt):
        ll.run_llm_pass(
            _jobs(data, 400),
            profile_text="",
            feedback_block="",
            budget=budget,
            scorer=scorer,
            workers=2,
            on_abort=saved.append,
        )
    assert len(made) <= 5 + 2
    assert saved and saved[0].calls == len(made) and saved[0].cost_usd == pytest.approx(0.01 * len(made))
    assert len(saved[0].scores) == len(made)


def test_an_interrupt_in_main_keeps_the_scratch_folder_and_the_paid_scores(
    scratch: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    import _thread

    _no_calls(monkeypatch)
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-test")
    made: list[str] = []
    lock = threading.Lock()

    def scorer(title, company, location, jd_text, candidate_profile="", feedback_block=""):
        with lock:
            made.append(title)
            n = len(made)
        if n == 5:
            _thread.interrupt_main()
        return {"relevance_score": 7}, 1, _result(0.001)

    monkeypatch.setattr(ll, "score_job", scorer)
    results_dir = tmp_path / "results"
    with pytest.raises(KeyboardInterrupt):
        ll.main(
            ["--run", "--max-usd", "100", "--rates", "0.30", "0.45", "--workers", "2"],
            base_dir=scratch,
            results_dir=results_dir,
        )
    assert len(made) <= 5 + 2
    assert scratch.is_dir() and not results_dir.exists()
    raw = json.loads((scratch / "pass-arm1.json").read_text())
    assert len(raw["scores"]) == len(made) and raw["aborted_by"] == "KeyboardInterrupt"
    assert str(scratch) in capsys.readouterr().out


def test_ten_failures_in_a_row_abort_the_pass(data: m.MadeUpData, tmp_path: Path) -> None:
    def scorer(title, company, location, jd_text, candidate_profile="", feedback_block=""):
        raise RuntimeError("secret-looking message sk-123")

    budget = ll.Budget(max_usd=100.0, per_call_usd=0.01)
    result = ll.run_llm_pass(
        _jobs(data, 200), profile_text="", feedback_block="", budget=budget, scorer=scorer, workers=1
    )
    assert ll.MAX_CONSECUTIVE_FAILURES == 10
    assert result.aborted and result.calls == 10 and result.failures == 10
    assert result.never_submitted == 190
    assert set(result.errors.values()) == {"RuntimeError"}
    # only the exception type name is kept: the message may hold a key or a URL
    ll._write_pass(tmp_path, "arm1", result)
    raw_text = (tmp_path / "pass-arm1.json").read_text()
    assert "RuntimeError" in raw_text
    for kept in (raw_text, repr(result)):
        assert "sk-123" not in kept and "secret-looking" not in kept
    result4 = ll.run_llm_pass(
        _jobs(data, 200), profile_text="", feedback_block="", budget=budget, scorer=scorer, workers=4
    )
    assert result4.aborted and result4.calls <= 10 + 3


def test_a_success_resets_the_failure_streak(data: m.MadeUpData) -> None:
    n = [0]

    def scorer(title, company, location, jd_text, candidate_profile="", feedback_block=""):
        n[0] += 1
        return ({"relevance_score": 7} if n[0] % 10 == 0 else {}), 1, _result(0.001)

    result = ll.run_llm_pass(
        _jobs(data, 100),
        profile_text="",
        feedback_block="",
        budget=ll.Budget(max_usd=10.0, per_call_usd=0.01),
        scorer=scorer,
        workers=1,
    )
    assert not result.aborted and result.calls == 100 and result.failures == 90


def test_all_failing_run_publishes_nothing(
    scratch: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    _no_calls(monkeypatch)
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-test")

    def scorer(*a, **k):
        raise RuntimeError("boom")

    monkeypatch.setattr(ll, "score_job", scorer)
    results_dir = tmp_path / "results"
    code = ll.main(
        ["--run", "--max-usd", "100", "--rates", "0.30", "0.45", "--workers", "1"],
        base_dir=scratch,
        results_dir=results_dir,
    )
    assert code == 4
    assert not results_dir.exists() and not (tmp_path / "evals.md").exists()
    assert scratch.is_dir()
    raw = json.loads((scratch / "pass-arm1.json").read_text())
    assert raw["aborted"] is True and raw["failures"] == 10
    assert set(raw["errors"].values()) == {"RuntimeError"}
    assert json.loads((scratch / "results.json").read_text())["complete"] is False
    assert str(scratch / "results.json") in capsys.readouterr().out


def _every_nth_fails(n: int):
    count = [0]
    lock = threading.Lock()

    def scorer(title, company, location, jd_text, candidate_profile="", feedback_block=""):
        with lock:
            count[0] += 1
            fail = count[0] % n == 0
        return ({} if fail else {"relevance_score": 7}), 1, _result(0.001)

    return scorer


def test_two_percent_failures_do_not_publish(
    scratch: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    _no_calls(monkeypatch)
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-test")
    monkeypatch.setattr(ll, "score_job", _every_nth_fails(50))
    results_dir = tmp_path / "results"
    argv = ["--run", "--max-usd", "100", "--rates", "0.30", "0.45", "--workers", "1"]
    assert ll.main(argv, base_dir=scratch, results_dir=results_dir) == 4
    assert not results_dir.exists() and not (tmp_path / "evals.md").exists()
    out = capsys.readouterr().out
    assert "not published" in out and str(scratch) in out
    assert "more than 1% of the planned calls gave no score" in out
    assert json.loads((scratch / "results.json").read_text())["complete"] is False


def test_half_a_percent_failures_publish(scratch: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _no_calls(monkeypatch)
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-test")
    monkeypatch.setattr(ll, "score_job", _every_nth_fails(200))
    results_dir = tmp_path / "results"
    argv = ["--run", "--max-usd", "100", "--rates", "0.30", "0.45", "--workers", "1"]
    assert ll.main(argv, base_dir=scratch, results_dir=results_dir) == 0
    (path,) = list(results_dir.glob("*.json"))
    results = json.loads(path.read_text())
    assert results["complete"] is True and results["failures"] == 15
    assert {k: v["never_submitted"] for k, v in results["passes"].items()} == {"arm1": 0, "arm2": 0}
    assert not scratch.exists()


def test_a_failure_limit_stops_new_calls_once_it_is_passed(data: m.MadeUpData) -> None:
    def every_third_fails(title, company, location, jd_text, candidate_profile="", feedback_block=""):
        every_third_fails.n += 1
        return ({} if every_third_fails.n % 3 == 0 else {"relevance_score": 7}), 1, _result(0.001)

    every_third_fails.n = 0
    result = ll.run_llm_pass(
        _jobs(data, 100),
        profile_text="",
        feedback_block="",
        budget=ll.Budget(max_usd=10.0, per_call_usd=0.01),
        scorer=every_third_fails,
        workers=1,
        failure_limit=5,
    )
    # the 6th failure is call 18: nothing more is started, and the reason is not "10 in a row"
    assert result.too_many_failures and result.aborted and not result.stopped
    assert (result.calls, result.failures, result.never_submitted) == (18, 6, 82)
    # failures of earlier passes count toward the same limit
    every_third_fails.n = 0
    later = ll.run_llm_pass(
        _jobs(data, 100),
        profile_text="",
        feedback_block="",
        budget=ll.Budget(max_usd=10.0, per_call_usd=0.01),
        scorer=every_third_fails,
        workers=1,
        failure_limit=5,
        prior_failures=3,
    )
    assert later.too_many_failures and (later.calls, later.failures) == (9, 3)
    # a failure count at the limit is still within it
    every_third_fails.n = 0
    within = ll.run_llm_pass(
        _jobs(data, 17),
        profile_text="",
        feedback_block="",
        budget=ll.Budget(max_usd=10.0, per_call_usd=0.01),
        scorer=every_third_fails,
        workers=1,
        failure_limit=5,
    )
    assert not within.too_many_failures and not within.aborted and (within.calls, within.failures) == (17, 5)


def test_a_steady_failure_rate_stops_the_paid_run_early(
    scratch: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    _no_calls(monkeypatch)
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-test")
    made = []
    inner = _every_nth_fails(20)  # 5% of calls fail: never 10 in a row, but far past the 1% the gate allows

    def counted(*a, **k):
        made.append(1)
        return inner(*a, **k)

    monkeypatch.setattr(ll, "score_job", counted)
    results_dir = tmp_path / "results"
    argv = ["--run", "--max-usd", "100", "--rates", "0.30", "0.45", "--workers", "1"]
    assert ll.main(argv, base_dir=scratch, results_dir=results_dir) == 4
    # 3,040 planned calls allow 30 failures; the 31st (call 620) ends the run
    assert len(made) == 620
    out = capsys.readouterr().out
    assert "more than 1% of the planned calls gave no score" in out and "10 calls failed in a row" not in out
    assert "2,420 of 3,040 calls were never submitted" in out and str(scratch / "results.json") in out
    assert not results_dir.exists() and not (tmp_path / "evals.md").exists()
    kept = json.loads((scratch / "results.json").read_text())
    assert kept["complete"] is False and kept["failures"] == 31
    assert json.loads((scratch / "pass-arm1.json").read_text())["failures"] == 31


def test_the_failure_limit_is_exactly_the_publish_gate(
    scratch: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    _no_calls(monkeypatch)
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-test")
    argv = ["--run", "--max-usd", "100", "--rates", "0.30", "0.45", "--workers", "1"]
    # every 100th call fails: 30 of 3,040, which the gate allows
    monkeypatch.setattr(ll, "score_job", _every_nth_fails(100))
    assert ll.main(argv, base_dir=scratch, results_dir=tmp_path / "r100") == 0
    # every 98th: 31 of 3,040, one too many; the run ends at call 3,038
    monkeypatch.setattr(ll, "score_job", _every_nth_fails(98))
    capsys.readouterr()
    assert ll.main(argv, base_dir=scratch, results_dir=tmp_path / "r98") == 4
    assert "more than 1% of the planned calls gave no score (31 of 3,040)" in capsys.readouterr().out
    assert not (tmp_path / "r98").exists()


def test_a_probe_does_not_stop_on_failures(scratch: Path, monkeypatch: pytest.MonkeyPatch, capsys) -> None:
    _no_calls(monkeypatch)
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-test")
    monkeypatch.setattr(ll, "score_job", _every_nth_fails(3))  # a probe reports its failure rate; it never publishes
    argv = ["--run", "--max-usd", "10", "--sample-families", "2", "--rates", "0.30", "0.45", "--workers", "1"]
    assert ll.main(argv, base_dir=scratch) == 0
    assert "10 calls gave no score" in capsys.readouterr().out


def test_main_gives_the_hint_to_arm2_only(scratch: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _no_calls(monkeypatch)
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-test")
    record: list = []
    monkeypatch.setattr(ll, "score_job", _dear(0.001, record))
    argv = ["--run", "--max-usd", "10", "--sample-families", "2", "--repeat-arm1", "--rates", "0.30", "0.45"]
    assert ll.main(argv + ["--workers", "1"], base_dir=scratch) == 0
    golden = (DATA_DIR / "hint_block.txt").read_text(encoding="utf-8")
    assert golden
    blocks = [r[5] for r in record]
    assert len(blocks) == 48
    # --workers 1 keeps the passes in order: arm1, arm2, arm1_repeat
    assert blocks[:16] == [""] * 16
    assert blocks[16:32] == [golden] * 16
    assert blocks[32:] == [""] * 16


# ------------------------------------------------------------------------ shim


def test_shim_points_findajob_at_scratch(tmp_path: Path) -> None:
    env = {k: v for k, v in os.environ.items() if k not in ("OPENROUTER_API_KEY", "JSP_BASE")}
    proc = subprocess.run(
        [
            sys.executable,
            str(REPO_ROOT / "scripts" / "eval_learning_loop.py"),
            "--rates",
            "0.30",
            "0.45",
            "--keep-scratch",
        ],
        env=env,
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=300,
    )
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.startswith("Estimate only, not a quote:")
    kept = [line for line in proc.stdout.splitlines() if "findajob-eval-" in line]
    assert len(kept) == 1
    scratch_path = Path(kept[0].split(": ", 1)[1].strip())
    try:
        assert scratch_path.is_dir()
        assert not scratch_path.resolve().is_relative_to(REPO_ROOT)
        assert (scratch_path / "config" / "roles" / "job_scorer.md").is_file()
        assert (scratch_path / "data" / "pipeline.db").is_file()
    finally:
        import shutil

        assert scratch_path.name.startswith("findajob-eval-")
        shutil.rmtree(scratch_path)


def test_shim_refuses_if_findajob_already_imported(capsys) -> None:
    import findajob  # noqa: F401

    ns = runpy.run_path(str(REPO_ROOT / "scripts" / "eval_learning_loop.py"))
    assert ns["main"]() == 2
    assert "before JSP_BASE was set" in capsys.readouterr().err


@pytest.mark.parametrize("rates", [["nan", "0.45"], ["0.30", "nan"], ["inf", "0.45"], ["0.30", "-inf"]])
def test_rates_that_are_not_finite_are_refused_before_any_call(
    scratch: Path, monkeypatch: pytest.MonkeyPatch, rates: list[str]
) -> None:
    """#1409: min() and < <= 0 are all false for NaN, so the cap check used to fail open."""
    _no_calls(monkeypatch)
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-test")
    assert ll.main(["--run", "--max-usd", "1", "--rates", *rates], base_dir=scratch) == 2


def test_code_arm_tier1_floor_holds_at_six(data: m.MadeUpData, loop_history) -> None:
    bases: dict[str, int | None] = dict.fromkeys((j.id for j in data.jobs), 7)
    plain = ll.code_arm(data.jobs, bases, loop_history)
    lowered = [j for j in data.jobs if (plain[j.id].score or 7) < 6]
    assert lowered, "fixture must lower at least one job below 6"
    floored = ll.code_arm(data.jobs, bases, loop_history, tier1_companies=sorted({j.company for j in lowered}))
    for j in lowered:
        assert floored[j.id].score == 6
    for j in data.jobs:
        assert (floored[j.id].score or 0) >= (plain[j.id].score or 0)
