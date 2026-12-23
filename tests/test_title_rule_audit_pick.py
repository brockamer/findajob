"""#1474: which hidden jobs may be checked, and which few get picked."""

from __future__ import annotations

import random
import sqlite3
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path

import pytest

from findajob import config_loader, location_gate, scorer_prefilter
from findajob import title_rule_audit as tra
from findajob.llm.model_resolver import ResolvedModel
from findajob.scorer_prefilter import prefilter_score
from tests.conftest import init_test_db
from tests.title_rule_seed import seed_cost

NOW = datetime(2026, 3, 18, 12, 0, tzinfo=UTC)
SHIFT = r"\bshift\s+supervisor\b"
DESK = r"\bfront\s+desk\b"
RULES = [("operator_added", SHIFT), ("spam", DESK)]
JD = "A long enough job description. " * 10


@pytest.fixture
def conn(tmp_path: Path) -> Iterator[sqlite3.Connection]:
    path = tmp_path / "t.db"
    init_test_db(path)
    c = sqlite3.connect(str(path))
    c.row_factory = sqlite3.Row
    yield c
    c.close()


def _config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, rules: bool = True) -> None:
    rules_path = tmp_path / "prefilter_rules.yaml"
    pats = f"    - '{SHIFT}'\n  spam:\n    - '{DESK}'\n" if rules else "    - '\\bnever\\s+matches\\b'\n"
    rules_path.write_text(f"hard_rejects:\n  operator_added:\n{pats}")
    monkeypatch.setattr(config_loader, "_RULES_PATH", rules_path)
    excluded = tmp_path / "excluded.yaml"
    excluded.write_text('exact:\n  - "Blocked Co"\n')
    monkeypatch.setattr(config_loader, "_EXCLUDED_EMPLOYERS_PATH", excluded)
    targets = tmp_path / "target_locations.txt"
    targets.write_text("Denver, CO\nRemote\n")
    monkeypatch.setattr(location_gate, "_TARGET_LOCATIONS_PATH", targets)
    config_loader._reset_cache()


@pytest.fixture
def cfg(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _config(tmp_path, monkeypatch)


def seed(conn: sqlite3.Connection, job_id: str, **over: object) -> str:
    row: dict[str, object] = {
        "id": job_id,
        "fingerprint": f"fp-{job_id}",
        "url": f"https://example.com/{job_id}",
        "title": "Night Shift Supervisor",
        "company": "Example Corp",
        "location": "Denver, CO",
        "source": "test",
        "raw_jd_text": JD,
        "relevance_score": 1,
        "stage": "scored",
        "scored_by": "prefilter_stage1",
        "synthetic": 0,
        "dupe_of": "",
    }
    row.update(over)
    cols = ",".join(row)
    conn.execute(f"INSERT INTO jobs ({cols}) VALUES ({','.join('?' * len(row))})", tuple(row.values()))
    conn.commit()
    return job_id


def cand(job_id: str, rule: tra.Rule) -> tra.Candidate:
    return tra.Candidate(job_id, "Night Shift Supervisor", "Example Corp", "Denver, CO", JD, rule)


def test_is_title_reject_only_for_the_title_branch(cfg: None) -> None:
    title_hit, _ = prefilter_score("Night Shift Supervisor", "Example Corp", True)
    assert title_hit is not None
    assert tra.is_title_reject(title_hit, None)
    assert not tra.is_title_reject(
        {**title_hit, "ai_notes": 'Pre-filter excluded employer: "X"', "score_flag_reason": "excluded_employer"}, None
    )
    fallback = {
        "scored_by": "prefilter_stage1",
        "relevance_score": 1,
        "ai_notes": "LLM validation failed; hard-reject title pattern matched",
    }
    assert not tra.is_title_reject(fallback, object())
    assert not tra.is_title_reject({"scored_by": "llm", "relevance_score": 1, "ai_notes": ""}, object())


def test_rules_hiding_identity_cases(cfg: None) -> None:
    assert tra.rules_hiding("Night Shift Supervisor", RULES, []) == [("operator_added", SHIFT)]
    assert tra.rules_hiding("Night Shift Supervisor", RULES + [("auto_added", SHIFT)], []) == [
        ("operator_added", SHIFT),
        ("auto_added", SHIFT),
    ]
    assert tra.rules_hiding(
        "Night Shift Supervisor", [("operator_added", f"  {SHIFT} "), ("operator_added", SHIFT)], []
    ) == [("operator_added", SHIFT)]
    assert tra.rules_hiding("Night Shift Supervisor", RULES, [r"\bnight\b"]) == []
    assert tra.rules_hiding("Front Desk Shift Supervisor", [("spam", DESK), ("operator_added", "  " + SHIFT)], []) == [
        ("spam", DESK)
    ]
    assert tra.rules_hiding("Front Desk Shift Supervisor", RULES, []) == [("operator_added", SHIFT), ("spam", DESK)]


def test_find_candidates_drops_every_row_that_cannot_come_back(cfg: None, conn: sqlite3.Connection) -> None:
    seed(conn, "ok")
    seed(conn, "synthetic", synthetic=1)
    seed(conn, "dupe", dupe_of="ok")
    seed(conn, "short_jd", raw_jd_text="tiny")
    seed(conn, "excluded", company="Blocked Co")
    seed(conn, "abroad", location="Seoul, South Korea")
    seed(conn, "two_rules", title="Front Desk Shift Supervisor")
    seed(conn, "acted", stage="rejected")
    seed(conn, "rescored", relevance_score=8, scored_by="llm")
    ids = ["ok", "synthetic", "dupe", "short_jd", "excluded", "abroad", "two_rules", "acted", "rescored", "missing"]
    found = tra.find_candidates(conn, ids, RULES, [])
    assert [c.job_id for c in found] == ["ok"] and found[0].rule == ("operator_added", SHIFT)


def test_passes_after_title_agrees_with_prefilter_score(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _config(tmp_path, monkeypatch, rules=False)
    for company, location in [
        ("Example Corp", "Denver, CO"),
        ("Blocked Co", "Denver, CO"),
        ("Example Corp", "Seoul, South Korea"),
        ("Example Corp", ""),
    ]:
        decided = prefilter_score("Night Shift Supervisor", company, True, location=location)[0]
        assert (decided is None) == scorer_prefilter.passes_after_title(company, location)


def test_paid_allowance_is_five_per_run(conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        tra.model_resolver, "resolve", lambda role: ResolvedModel(role, "vendorx/paid-model", "default")
    )
    for _ in range(5):
        seed_cost(conn, "title_rule_audit", "openrouter:vendorx/model-a:free", NOW)
    seed_cost(conn, "title_rule_audit", "openrouter:vendorx/paid-model", NOW)
    assert tra.allowance(conn, now=NOW) == 5


def test_free_allowance_counts_only_todays_free_checks(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        tra.model_resolver, "resolve", lambda role: ResolvedModel(role, "vendorx/model-a:free", "free_mode")
    )
    for at in [datetime(2026, 3, 17, 23, 59, 59, tzinfo=UTC)] + [NOW] * 3:
        seed_cost(conn, "title_rule_audit", "openrouter:vendorx/model-a:free", at)
    seed_cost(conn, "title_rule_audit", "openrouter:vendorx/paid-model", NOW)
    assert tra.allowance(conn, now=NOW) == 2
    for _ in range(4):
        seed_cost(conn, "title_rule_audit", "openrouter:vendorx/model-a:free", NOW)
    assert tra.allowance(conn, now=NOW) == 0


def test_pick_least_checked_first_one_per_rule_resting_skipped() -> None:
    rng = random.Random(7)
    a, b, c, d = (("operator_added", rf"\brule{i}\b") for i in range(4))
    cands = [cand("a1", a), cand("a2", a), cand("b1", b), cand("c1", c), cand("d1", d)]
    counts = {a: tra.RuleCounts(1, 0), b: tra.RuleCounts(0, 0), c: tra.RuleCounts(6, 0), d: tra.RuleCounts(6, 1)}
    picked = tra.pick(cands, counts, 5, rng)
    assert [p.rule for p in picked] == [b, a, d]
    assert picked[1].job_id in {"a1", "a2"}
    assert len(tra.pick(cands, counts, 1, random.Random(7))) == 1


def test_pick_breaks_ties_with_the_injected_rng() -> None:
    rules = [("operator_added", rf"\brule{i}\b") for i in range(6)]
    cands = [cand(f"j{i}", r) for i, r in enumerate(rules)]
    first = [p.rule for p in tra.pick(cands, {}, 6, random.Random(3))]
    again = [p.rule for p in tra.pick(cands, {}, 6, random.Random(3))]
    assert first == again
    assert sorted(first) == sorted(rules)


def test_pick_ties_and_jobs_are_random_across_seeds() -> None:
    rules = [("operator_added", rf"\brule{i}\b") for i in range(4)]
    cands = [cand(f"j{i}", r) for i, r in enumerate(rules)]
    orders = {tuple(p.rule for p in tra.pick(cands, {}, 4, random.Random(s))) for s in range(20)}
    assert len(orders) > 1
    a = rules[0]
    two = [cand("a1", a), cand("a2", a)]
    assert {tra.pick(two, {}, 1, random.Random(s))[0].job_id for s in range(20)} == {"a1", "a2"}


def test_rules_hiding_leaves_out_a_rule_whose_own_exception_matches(cfg: None) -> None:
    rules = [("operator_added", f" {SHIFT}"), ("spam", DESK), ("auto_added", SHIFT)]
    exceptions = {("operator_added", SHIFT): (r"\bnights?\b",)}
    title = "Night Front Desk Shift Supervisor"
    assert tra.rules_hiding(title, rules, [], exceptions) == [("spam", DESK), ("auto_added", SHIFT)]
    assert tra.rules_hiding("Day Shift Supervisor", rules[:1], [], exceptions) == [("operator_added", SHIFT)]


def test_find_candidates_honours_exceptions(cfg: None, conn: sqlite3.Connection) -> None:
    seed(conn, "excepted", title="Night Shift Supervisor")
    seed(conn, "hidden", title="Day Shift Supervisor")
    seed(conn, "other_rule", title="Night Front Desk Shift Supervisor")
    exceptions = {("operator_added", SHIFT): (r"\bnights?\b",)}
    found = tra.find_candidates(conn, ["excepted", "hidden", "other_rule"], RULES, [], exceptions)
    assert [(c.job_id, c.rule) for c in found] == [
        ("hidden", ("operator_added", SHIFT)),
        ("other_rule", ("spam", DESK)),
    ]
