"""#1474: the run step. Which calls are made, what is stored, what is logged, and when it stops."""

from __future__ import annotations

import json
import random
import sqlite3
from collections.abc import Callable, Iterator
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from findajob import title_rule_audit as tra
from findajob.llm.model_resolver import ResolvedModel
from findajob.llm.openrouter import CompletionResult, FreeModelsPaused, LLMSpendCeilingExceeded
from tests.conftest import init_test_db

NOW = datetime(2026, 3, 18, 12, 0, tzinfo=UTC)
JD = "A long enough job description. " * 10
GOOD = {
    "score_status": "scored",
    "relevance_score": 8,
    "interview_likelihood": 7,
    "strengths_alignment": "x",
    "industry_sector": "",
    "comp_estimate": "",
    "ai_notes": "Looks right",
    "score_flag_reason": "",
    "remote_status": "Remote",
    "scored_by": "llm",
    "company_tier": "unknown",
}
MANUAL_REVIEW = {**GOOD, "score_status": "manual_review", "relevance_score": None}
PAID = CompletionResult(
    text="{}",
    prompt_tokens=10,
    completion_tokens=5,
    cached_tokens=0,
    cost_usd=0.0005,
    generation_id=None,
    model="openrouter:vendorx/paid-model",
)
FREE = replace(PAID, model="openrouter:vendorx/model-a:free", cost_usd=0.0)
SEVEN = [f"s{i}" for i in range(1, 8)]
RULES = [("operator_added", rf"\bshift{i}\b") for i in range(1, 8)]


class FirstJ1(random.Random):
    """An rng that puts j1 first: the shuffle leaves the order alone and a choice takes the first item."""

    def shuffle(self, x) -> None:  # type: ignore[override]
        return None

    def choice(self, seq):  # type: ignore[override]
        return seq[0]


FIRST_J1 = FirstJ1()


@pytest.fixture
def conn(tmp_path: Path) -> Iterator[sqlite3.Connection]:
    path = tmp_path / "t.db"
    init_test_db(path)
    c = sqlite3.connect(str(path))
    c.row_factory = sqlite3.Row
    yield c
    c.close()


def _seed(conn: sqlite3.Connection, job_id: str, title: str) -> None:
    conn.execute(
        "INSERT INTO jobs (id, fingerprint, url, title, company, location, source, raw_jd_text, relevance_score, "
        "stage, scored_by, synthetic, dupe_of) VALUES (?, ?, ?, ?, 'Example Corp', 'Remote', 'test', ?, 1, "
        "'scored', 'prefilter_stage1', 0, '')",
        (job_id, f"fp-{job_id}", f"https://example.com/{job_id}", title, JD),
    )
    conn.commit()


@pytest.fixture(autouse=True)
def jobs(conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch) -> None:
    """j1 and j2 are each hidden by their own rule; s1..s7 likewise."""
    rules = [("operator_added", r"\bshift\s+one\b"), ("operator_added", r"\bshift\s+two\b")]
    titles = {"j1": "Shift One Lead", "j2": "Shift Two Lead"}
    for i, rule in enumerate(RULES, 1):
        rules.append(rule)
        titles[f"s{i}"] = f"Lead shift{i}"
    for job_id, title in titles.items():
        _seed(conn, job_id, title)
    monkeypatch.setattr(tra.config_loader, "load_hard_reject_patterns", lambda: (rules, []))
    monkeypatch.setattr(
        tra.model_resolver, "resolve", lambda role: ResolvedModel(role, "vendorx/paid-model", "default")
    )


class Scorer:
    def __init__(self) -> None:
        self.calls: list[str] = []
        self.answer: tuple[object, int, CompletionResult | None] = (GOOD, 40, PAID)
        self.raises: dict[str, BaseException] = {}

    def __call__(self, title, company, location, jd, profile="", *, other_locations=""):
        job_id = {"Shift One Lead": "j1", "Shift Two Lead": "j2"}.get(title) or "s" + title.rsplit("shift", 1)[1]
        self.calls.append(job_id)
        if job_id in self.raises:
            raise self.raises[job_id]
        return self.answer


@pytest.fixture
def scorer(monkeypatch: pytest.MonkeyPatch) -> Scorer:
    s = Scorer()
    monkeypatch.setattr(tra, "score_job_llm", s)
    return s


@pytest.fixture
def free_scorer(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        tra.model_resolver, "resolve", lambda role: ResolvedModel(role, "vendorx/model-a:free", "free_mode")
    )


@pytest.fixture
def events(monkeypatch: pytest.MonkeyPatch) -> Callable[[str], list[dict]]:
    seen: list[tuple[str, dict]] = []
    monkeypatch.setattr(tra, "log_event", lambda name, **kw: seen.append((name, kw)))
    return lambda name: [kw for n, kw in seen if n == name]


def test_run_audit_stores_a_check_and_a_cost_row_and_changes_no_job(conn, scorer):
    scorer.answer = (GOOD, 40, PAID)
    assert tra.run_audit(conn, "P", ["j1", "j2"], now=NOW, rng=random.Random(1)) == 2
    rows = conn.execute(
        "SELECT job_id, audit_score, model, audit_result FROM title_rule_checks ORDER BY job_id"
    ).fetchall()
    assert [(r[0], r[1], r[2]) for r in rows] == [("j1", 8, PAID.model), ("j2", 8, PAID.model)]
    assert json.loads(rows[0][3]) == GOOD
    costs = conn.execute(
        "SELECT operation, model, cost_usd, input_tokens, output_tokens, success FROM cost_log"
    ).fetchall()
    assert [tuple(c) for c in costs] == [("title_rule_audit", PAID.model, 0.0005, 10, 5, 1)] * 2
    jobs = conn.execute("SELECT DISTINCT relevance_score, scored_by, stage FROM jobs").fetchall()
    assert [tuple(j) for j in jobs] == [(1, "prefilter_stage1", "scored")]
    assert conn.execute("SELECT COUNT(*) FROM feedback_log").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM audit_log").fetchone()[0] == 0


def test_run_audit_passes_the_rules_exceptions_on(conn, scorer, monkeypatch):
    """A job its rule's exception lets through is not a hidden job, so it is never sent to the scorer."""
    rules = [tra.rule_key(*r) for r in tra.config_loader.load_hard_reject_patterns()[0]]
    exceptions = {rule: (r"\bone\b",) for rule in rules}
    monkeypatch.setattr(tra.config_loader, "load_rule_exceptions", lambda: exceptions)
    assert tra.run_audit(conn, "P", ["j1", "j2"], now=NOW, rng=random.Random(1)) == 1
    assert scorer.calls == ["j2"]


@pytest.mark.parametrize(
    "answer",
    [
        {**GOOD, "score_status": "manual_review"},
        {**GOOD, "relevance_score": None},
        {**GOOD, "relevance_score": True},
        {**GOOD, "relevance_score": 0},
        {**GOOD, "relevance_score": 11},
        {**GOOD, "relevance_score": "8"},
        {**GOOD, "scored_by": "prefilter_stage1"},
        {k: v for k, v in GOOD.items() if k != "relevance_score"},
    ],
)
def test_unusable_answers_store_nothing(conn, scorer, answer):
    assert tra.usable_score(answer) is None
    scorer.answer = (answer, 40, PAID)
    assert tra.run_audit(conn, "P", ["j1"], now=NOW, rng=random.Random(1)) == 0
    assert conn.execute("SELECT COUNT(*) FROM title_rule_checks").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM cost_log WHERE operation='title_rule_audit'").fetchone()[0] == 1


def test_usable_score_returns_the_int():
    assert tra.usable_score(GOOD) == 8
    assert tra.usable_score({**GOOD, "relevance_score": 1}) == 1
    assert tra.usable_score({**GOOD, "relevance_score": 10}) == 10


def test_an_unbilled_error_logs_an_explicit_zero(conn, scorer, monkeypatch):
    scorer.answer = (MANUAL_REVIEW, 3, None)
    monkeypatch.setattr(tra, "role_model", lambda role: "openrouter:vendorx/paid-model")
    tra.run_audit(conn, "P", ["j1"], now=NOW, rng=random.Random(1))
    row = conn.execute("SELECT cost_usd, input_tokens, output_tokens FROM cost_log").fetchone()
    assert tuple(row) == (0.0, 0, 0)


@pytest.mark.parametrize("reason", ["daily_cap", "model_unavailable", "busy", "no_credit"])
def test_any_pause_stops_the_audit(conn, scorer, events, reason):
    scorer.raises = {"j1": FreeModelsPaused(reason=reason, role="job_scorer")}
    tra.run_audit(conn, "P", ["j1", "j2"], now=NOW, rng=FIRST_J1)
    assert scorer.calls == ["j1"]
    [stop] = events("title_rule_audit_stopped")
    assert stop["reason"] == reason and stop["job_id"] == "j1" and stop["checked"] == 0
    assert not ({"error", "exception", "failed"} & stop.keys())
    assert conn.execute("SELECT COUNT(*) FROM cost_log").fetchone()[0] == 0


def test_the_spend_ceiling_stops_the_audit(conn, scorer, events):
    scorer.raises = {"j1": LLMSpendCeilingExceeded(ceiling_usd=10.0, current_sum_usd=10.5)}
    tra.run_audit(conn, "P", ["j1", "j2"], now=NOW, rng=FIRST_J1)
    assert scorer.calls == ["j1"] and events("title_rule_audit_stopped") == [
        {"reason": "spend_ceiling", "job_id": "j1", "checked": 0}
    ]


def test_another_error_moves_on(conn, scorer, events):
    scorer.raises = {"j1": RuntimeError("boom")}
    scorer.answer = (GOOD, 40, PAID)
    assert tra.run_audit(conn, "P", ["j1", "j2"], now=NOW, rng=FIRST_J1) == 1
    assert scorer.calls == ["j1", "j2"] and events("title_rule_audit_error")[0]["job_id"] == "j1"


def _run_at(conn, moment, seed):
    """Run the audit as of ``moment``. cost_log stamps the wall clock, so its new rows are moved to ``moment``."""
    before = conn.execute("SELECT COALESCE(MAX(id), 0) FROM cost_log").fetchone()[0]
    stored = tra.run_audit(conn, "P", SEVEN, now=moment, rng=random.Random(seed))
    conn.execute("UPDATE cost_log SET logged_at = ? WHERE id > ?", (tra.stamp(moment), before))
    conn.commit()
    return stored


def test_two_free_runs_in_one_utc_day_spend_at_most_five(conn, scorer, free_scorer):
    scorer.answer = (GOOD, 40, FREE)
    assert _run_at(conn, NOW, 1) == 5
    assert _run_at(conn, NOW + timedelta(hours=6), 2) == 0
    assert len(scorer.calls) == 5
    assert _run_at(conn, NOW + timedelta(days=1), 3) == 5
    assert len(scorer.calls) == 10


def test_unusable_free_answers_still_use_the_day_allowance(conn, scorer, free_scorer):
    scorer.answer = (MANUAL_REVIEW, 40, FREE)
    assert _run_at(conn, NOW, 1) == 0
    assert len(scorer.calls) == 5
    assert _run_at(conn, NOW + timedelta(hours=6), 2) == 0
    assert len(scorer.calls) == 5


def test_two_paid_runs_check_five_each(conn, scorer):
    scorer.answer = (GOOD, 40, PAID)
    assert tra.run_audit(conn, "P", SEVEN, now=NOW, rng=random.Random(1)) == 5
    assert tra.run_audit(conn, "P", SEVEN, now=NOW + timedelta(hours=6), rng=random.Random(2)) == 5
    assert len(scorer.calls) == 10


def test_no_ids_reads_nothing(conn, monkeypatch):
    monkeypatch.setattr(tra.config_loader, "load_hard_reject_patterns", lambda: pytest.fail("read"))
    assert tra.run_audit(conn, "P", [], now=NOW) == 0


def test_a_non_dict_mapping_answer_is_stored(conn, scorer):
    from types import MappingProxyType

    scorer.answer = (MappingProxyType(GOOD), 40, PAID)
    assert tra.run_audit(conn, "P", ["j1"], now=NOW, rng=random.Random(1)) == 1


def test_a_pause_after_one_check_keeps_that_check_committed(conn, scorer, events, tmp_path):
    scorer.answer = (GOOD, 40, PAID)
    scorer.raises = {"j2": FreeModelsPaused(reason="daily_cap", role="job_scorer")}
    assert tra.run_audit(conn, "P", ["j1", "j2"], now=NOW, rng=FIRST_J1) == 1
    [stop] = events("title_rule_audit_stopped")
    assert stop == {"reason": "daily_cap", "job_id": "j2", "checked": 1}
    assert not ({"error", "exception", "failed"} & stop.keys())
    other = sqlite3.connect(str(tmp_path / "t.db"))
    try:
        assert other.execute("SELECT job_id FROM title_rule_checks").fetchall() == [("j1",)]
        assert other.execute("SELECT job_id, operation FROM cost_log").fetchall() == [("j1", "title_rule_audit")]
    finally:
        other.close()


def test_a_failing_record_check_keeps_the_cost_row(conn, scorer, events, monkeypatch):
    def boom(*a, **k):
        raise sqlite3.OperationalError("disk full")

    monkeypatch.setattr(tra, "record_check", boom)
    assert tra.run_audit(conn, "P", ["j1"], now=NOW, rng=FIRST_J1) == 0
    assert conn.execute("SELECT COUNT(*) FROM cost_log").fetchone()[0] == 1
    assert events("title_rule_audit_error")[0]["job_id"] == "j1"


def test_a_failing_log_call_stops_the_audit(conn, scorer, events, monkeypatch):
    def boom(*a, **k):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(tra, "log_call", boom)
    assert tra.run_audit(conn, "P", ["j1", "j2"], now=NOW, rng=FIRST_J1) == 0
    assert scorer.calls == ["j1"]
    [stop] = events("title_rule_audit_stopped")
    assert stop["reason"] == "cost_log_failed" and stop["job_id"] == "j1" and stop["checked"] == 0


def test_a_non_object_reply_still_logs_a_cost_row(conn, monkeypatch):
    from unittest.mock import MagicMock

    bad = MagicMock(
        text="[]", model="openrouter:vendorx/paid-model", cost_usd=0.0005, prompt_tokens=10, completion_tokens=5
    )
    monkeypatch.setattr("findajob.scoring.complete", lambda **kw: bad)
    monkeypatch.setattr("findajob.scoring.prefilter_score", lambda *a, **kw: (None, None))
    assert tra.run_audit(conn, "P", ["j1"], now=NOW, rng=FIRST_J1) == 0
    assert conn.execute("SELECT COUNT(*) FROM cost_log").fetchone()[0] == 1
